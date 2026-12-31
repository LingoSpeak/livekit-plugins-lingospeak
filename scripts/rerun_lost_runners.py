"""Rerun, once, runs whose only failed jobs never got a runner.

Hosted macOS jobs are sometimes cancelled with zero steps after about
15 minutes queued because no runner was ever assigned (the job carries
GitHub's "not acquired" annotation). Such a cancellation says nothing
about the code, but it leaves the run red and the job unrun. This
script backs the queue-retry workflow: on a schedule it looks at
recent completed runs of one workflow and reruns the failed jobs of a
run only when every job that did not pass is a lost-runner job in that
sense. A run that gets a second attempt is never rerun again here, so
the retry happens at most once and cannot loop; any real job failure
also blocks the rerun, so a genuine failure is never masked by
re-rolling the jobs around it. Anything uninspectable (API error,
missing annotation) fails closed: no rerun.
"""

import datetime
import json
import os
import subprocess
import sys

LOST_RUNNER_WAIT_SECONDS = 14 * 60
ANNOTATION_MARKER = "not acquired"
PASSING = ("success", "skipped", "neutral")


def _parse(value):
    if not value:
        return None
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def is_lost_runner(job, annotations):
    """True when a job was cancelled without ever getting a runner."""
    if job.get("conclusion") != "cancelled":
        return False
    if job.get("runner_id") != 0:
        return False
    if any(step.get("started_at") for step in job.get("steps") or []):
        return False
    created = _parse(job.get("created_at"))
    completed = _parse(job.get("completed_at"))
    if created is None or completed is None:
        return False
    if (completed - created).total_seconds() < LOST_RUNNER_WAIT_SECONDS:
        return False
    return any(
        ANNOTATION_MARKER in (note.get("message") or "") for note in annotations
    )


def decide(run, jobs, annotations_by_job):
    """Decide whether rerunning a run's failed jobs is safe and useful.

    `annotations_by_job` maps job id to its check-run annotations.
    Returns (rerun, reason); rerun is True only when the run is on its
    first attempt, completed as failure or cancelled, and every job
    that did not pass is a lost-runner job.
    """
    if run.get("run_attempt") != 1:
        return False, "not the first attempt"
    if run.get("status") != "completed":
        return False, "run not completed"
    if run.get("conclusion") not in ("failure", "cancelled"):
        return False, f"run conclusion is {run.get('conclusion')!r}"
    if not jobs:
        return False, "no jobs read"
    lost = []
    for job in jobs:
        if job.get("conclusion") in PASSING:
            continue
        if is_lost_runner(job, annotations_by_job.get(job.get("id"), [])):
            lost.append(job)
            continue
        return False, f"job {job.get('name')!r} is not a lost runner"
    if not lost:
        return False, "no lost-runner job"
    names = ", ".join(str(job.get("name")) for job in lost)
    return True, f"lost-runner job(s): {names}"


def _gh_api(path, write=False):
    cmd = ["gh", "api", path]
    if write:
        cmd += ["-X", "POST"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"gh api {path} failed: {result.stderr.strip()[:300]}", file=sys.stderr)
        return None
    if write:
        return {}
    return json.loads(result.stdout) if result.stdout.strip() else {}


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    workflow = os.environ.get("QUEUE_RETRY_WORKFLOW", "ci.yml")
    # Scheduled ticks can arrive many hours late (or not at all), so the
    # lookback must span well over a day: a 6-hour window expires before
    # the next delivered tick and the lost run is never revisited.
    window_hours = float(os.environ.get("QUEUE_RETRY_WINDOW_HOURS", "48"))
    max_reruns = int(os.environ.get("QUEUE_RETRY_MAX_PER_TICK", "3"))

    listing = _gh_api(
        f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=100"
    )
    if listing is None:
        return 1
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=window_hours
    )
    candidates = []
    for run in listing.get("workflow_runs", []):
        created = _parse(run.get("created_at"))
        if created is None or created < cutoff:
            continue
        if run.get("conclusion") not in ("failure", "cancelled"):
            continue
        candidates.append(run)
    # Freshest first: a lost run someone is waiting on (usually a pull
    # request) must not sit behind older lost runs when the per-tick
    # rerun cap is reached. Older lost runs stay inside the lookback
    # window and are picked up by later ticks.
    candidates.sort(key=lambda run: run.get("created_at") or "", reverse=True)

    reruns = 0
    for run in candidates:
        if reruns >= max_reruns:
            print(f"run {run['id']}: not considered (per-tick cap reached)")
            continue
        jobs_data = _gh_api(
            f"repos/{repo}/actions/runs/{run['id']}"
            f"/attempts/{run.get('run_attempt', 1)}/jobs?per_page=100"
        )
        if jobs_data is None:
            print(f"run {run['id']}: jobs unreadable, not rerun")
            continue
        jobs = jobs_data.get("jobs", [])
        annotations = {}
        readable = True
        for job in jobs:
            if job.get("conclusion") != "cancelled":
                continue
            notes = _gh_api(
                f"repos/{repo}/check-runs/{job['id']}/annotations?per_page=100"
            )
            if notes is None:
                readable = False
                break
            annotations[job["id"]] = notes if isinstance(notes, list) else []
        if not readable:
            print(f"run {run['id']}: annotations unreadable, not rerun")
            continue
        rerun, reason = decide(run, jobs, annotations)
        print(f"run {run['id']}: rerun={rerun} ({reason})")
        if not rerun:
            continue
        if _gh_api(f"repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs", write=True) is None:
            print(f"run {run['id']}: rerun request failed")
            continue
        reruns += 1
        print(f"run {run['id']}: rerun requested")
    print(f"done: {reruns} rerun(s) requested")
    return 0


if __name__ == "__main__":
    sys.exit(main())
