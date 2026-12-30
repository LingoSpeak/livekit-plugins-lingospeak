"""The queue-retry decision: only lost-runner jobs may trigger a rerun."""

import importlib.util
import pathlib

_SCRIPT = (
    pathlib.Path(__file__).resolve().parents[3]
    / "scripts"
    / "rerun_lost_runners.py"
)
_spec = importlib.util.spec_from_file_location("rerun_lost_runners", _SCRIPT)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

LOST_ANNOTATION = [
    {"message": "The job was not acquired by Runner of type hosted even after multiple attempts."}
]


def _job(name="Python 3.13 (macos-latest)", **over):
    job = {
        "id": 1,
        "name": name,
        "conclusion": "cancelled",
        "runner_id": 0,
        "steps": [],
        "created_at": "2026-12-30T10:00:00Z",
        "completed_at": "2026-12-30T10:15:02Z",
    }
    job.update(over)
    return job


def _run(**over):
    run = {"run_attempt": 1, "status": "completed", "conclusion": "failure"}
    run.update(over)
    return run


def _decide(jobs, annotations=None, **run_over):
    if annotations is None:
        annotations = {1: LOST_ANNOTATION}
    return mod.decide(_run(**run_over), jobs, annotations)


def test_lost_runner_only_failure_reruns():
    jobs = [_job(), _job("Node 22 (macos-latest)", id=2, conclusion="success", runner_id=7)]
    rerun, _ = _decide(jobs)
    assert rerun


def test_real_failure_blocks_rerun():
    real = _job(
        "Python test suite failed",
        conclusion="failure",
        runner_id=7,
        steps=[{"started_at": "2026-12-30T10:01:00Z"}],
    )
    rerun, reason = _decide([_job(), real])
    assert not rerun
    assert "not a lost runner" in reason


def test_second_attempt_never_reruns():
    rerun, _ = _decide([_job()], run_attempt=2)
    assert not rerun


def test_cancelled_with_runner_is_not_lost():
    rerun, _ = _decide([_job(runner_id=42)])
    assert not rerun


def test_short_queue_cancel_is_not_lost():
    rerun, _ = _decide([_job(completed_at="2026-12-30T10:06:00Z")])
    assert not rerun


def test_missing_annotation_is_not_lost():
    rerun, _ = _decide([_job()], annotations={1: []})
    assert not rerun
    rerun, _ = _decide(
        [_job()], annotations={1: [{"message": "cancelled by a newer workflow run"}]}
    )
    assert not rerun


def test_started_step_is_not_lost():
    job = _job(steps=[{"started_at": "2026-12-30T10:01:00Z"}])
    rerun, _ = _decide([job])
    assert not rerun


def test_all_passing_run_is_not_rerun():
    rerun, _ = _decide([_job(conclusion="success", runner_id=7)])
    assert not rerun
