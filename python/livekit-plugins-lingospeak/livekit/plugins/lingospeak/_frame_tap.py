"""Dev-only, off-by-default debug tap for frames handed to the publisher (P1).

When ``LSW_DEBUG_FRAME_TAP_DIR`` is set, the generator copies each video and
audio frame it is about to yield to a background writer thread, which stores
them losslessly under a fresh per-generator subfolder of that directory:

- ``video.bin``: zlib-compressed I420 payloads concatenated in yield order.
- ``audio.pcm``: raw little-endian int16 audio concatenated in yield order.
- ``index.jsonl``: one JSON object per stored frame, in yield order, with the
  per-stream sequence, capture wall/monotonic timestamps (the moment the
  generator handed the frame on; these frames carry no capture timestamp of
  their own), offsets and lengths into the payload files, dimensions/rate,
  the SHA-256 of the uncompressed payload, and the generator segment/seq it
  belongs to where known.
- ``manifest.json``: tap format/version, start/end times, counts, drops and
  whether the size cap stopped the tap.

The tap never blocks or fails publishing: the handoff only copies the frame
bytes and enqueues them on a bounded queue; a full queue, a full disk or the
hard size cap drops tap records (counted in the manifest) and logs once.
When the env flag is unset the generator holds no tap object at all.

``LSW_DEBUG_FRAME_TAP_MAX_BYTES`` overrides the hard cap on bytes written to
``video.bin`` + ``audio.pcm`` + ``index.jsonl`` per subfolder (default
2 GiB, roughly seven minutes of 512x512 frames at observed compression).
A record is written only if it fits whole, so nothing is ever partially
recorded.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import queue
import threading
import time
import zlib
from pathlib import Path
from typing import Any

from livekit import rtc

from .version import __version__

log = logging.getLogger("livekit.plugins.lingospeak")

FRAME_TAP_ENV_VAR = "LSW_DEBUG_FRAME_TAP_DIR"
FRAME_TAP_MAX_BYTES_ENV_VAR = "LSW_DEBUG_FRAME_TAP_MAX_BYTES"
FRAME_TAP_FORMAT = "lingospeak-frame-tap.v1"
DEFAULT_MAX_BYTES = 2 << 30
_QUEUE_SIZE = 64

_counter = itertools.count()


def frame_tap_dir_from_env() -> str | None:
    """The tap root from the environment, or None when the tap is off."""
    value = os.environ.get(FRAME_TAP_ENV_VAR, "").strip()
    return value or None


def frame_tap_max_bytes_from_env() -> int:
    """The per-session hard cap from the environment, defaulting when unset/bad."""
    raw = os.environ.get(FRAME_TAP_MAX_BYTES_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_BYTES
    return value if value > 0 else DEFAULT_MAX_BYTES


def _frame_type_name(value) -> str:
    try:
        # The rtc stub types VideoBufferType as a plain class, so route the
        # construction through Any; at runtime it is an enum whose member
        # for `value` carries the name.
        buffer_type: Any = rtc.VideoBufferType
        return str(buffer_type(value).name)
    except Exception:
        return str(value)


class FrameTap:
    """Copies frames handed to the publisher to disk on a writer thread."""

    def __init__(self, root: str | Path, *, max_bytes: int | None = None) -> None:
        self._max_bytes = (
            max_bytes if max_bytes and max_bytes > 0 else frame_tap_max_bytes_from_env()
        )
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        seq = next(_counter)
        self.dir = Path(root) / f"{stamp}-{os.getpid()}-{seq}"
        self._queue: queue.Queue = queue.Queue(maxsize=_QUEUE_SIZE)
        self._closed = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._failed = False
        self._start_wall = time.time()
        self._start_mono = time.monotonic()
        self.counts = {"video": 0, "audio": 0, "dropped_queue": 0, "dropped_cap": 0, "skipped": 0}
        self.capped = False
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._video_file = open(self.dir / "video.bin", "wb")
            self._audio_file = open(self.dir / "audio.pcm", "wb")
            self._index_file = open(self.dir / "index.jsonl", "wb")
        except OSError as exc:
            self._failed = True
            log.warning("frame tap disabled, cannot open %s: %s", self.dir, exc)
            return
        self._thread = threading.Thread(target=self._run, name="lingospeak-frame-tap", daemon=True)
        self._thread.start()
        log.warning("frame tap writing to %s (cap %d bytes)", self.dir, self._max_bytes)

    @property
    def enabled(self) -> bool:
        return self._thread is not None and not self._failed

    # -- producer side (event-loop thread) ---------------------------------

    def video(self, frame: rtc.VideoFrame, *, idle: bool, segment_seq: int | None) -> None:
        """Enqueues one video frame exactly as handed to the publisher."""
        if self._thread is None or self._closed.is_set():
            return
        record = {
            "kind": "video",
            "wall_s": time.time(),
            "mono_s": time.monotonic(),
            "width": frame.width,
            "height": frame.height,
            "format": "I420",
            "source_format": _frame_type_name(frame.type),
            "idle": bool(idle),
            "segment_seq": segment_seq,
            "pixels": bytes(frame.data),
            "pixel_type": frame.type,
        }
        self._put(record)

    def audio(self, frame: rtc.AudioFrame, *, segment_seq: int | None) -> None:
        """Enqueues one audio frame exactly as handed to the publisher."""
        if self._thread is None or self._closed.is_set():
            return
        record = {
            "kind": "audio",
            "wall_s": time.time(),
            "mono_s": time.monotonic(),
            "sample_rate": frame.sample_rate,
            "num_channels": frame.num_channels,
            "samples_per_channel": frame.samples_per_channel,
            "segment_seq": segment_seq,
            "pixels": bytes(frame.data),
        }
        self._put(record)

    def _put(self, record: dict) -> None:
        if self._failed or self.capped:
            return
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            with self._lock:
                self.counts["dropped_queue"] += 1
            if self.counts["dropped_queue"] == 1:
                log.warning("frame tap queue full, dropping tap records")

    # -- writer side --------------------------------------------------------

    def _run(self) -> None:
        written = 0
        video_offset = 0
        audio_offset = 0
        index_offset = 0
        video_seq = 0
        audio_seq = 0
        try:
            while True:
                record = self._queue.get()
                if record is None:
                    break
                try:
                    payload, meta = self._prepare(record)
                except Exception as exc:
                    with self._lock:
                        self.counts["skipped"] += 1
                    if self.counts["skipped"] == 1:
                        log.warning("frame tap skipping a frame it cannot store: %s", exc)
                    continue
                if record["kind"] == "video":
                    seq, offset = video_seq, video_offset
                else:
                    seq, offset = audio_seq, audio_offset
                entry = {
                    "format": FRAME_TAP_FORMAT,
                    "seq": seq,
                    "offset": offset,
                    "stored_len": len(payload),
                    **meta,
                }
                line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
                total = written + len(payload) + len(line)
                if total > self._max_bytes:
                    with self._lock:
                        self.capped = True
                        self.counts["dropped_cap"] += 1
                    log.warning("frame tap reached its %d byte cap, stopping", self._max_bytes)
                    break
                target = self._video_file if record["kind"] == "video" else self._audio_file
                target.write(payload)
                self._index_file.write(line)
                written = total
                index_offset += len(line)
                if record["kind"] == "video":
                    video_offset += len(payload)
                    video_seq += 1
                else:
                    audio_offset += len(payload)
                    audio_seq += 1
                with self._lock:
                    self.counts[record["kind"]] += 1
                    self.counts["_written"] = written
        except Exception as exc:  # never let the tap take the process down paths silently
            log.warning("frame tap writer stopped: %s", exc)
        finally:
            for fh in (self._video_file, self._audio_file, self._index_file):
                try:
                    fh.close()
                except Exception:
                    pass
            self._write_manifest(written, video_seq, audio_seq)

    def _prepare(self, record: dict) -> tuple[bytes, dict]:
        raw = record["pixels"]
        meta = {k: v for k, v in record.items() if k not in ("pixels", "pixel_type")}
        meta["t_rel_s"] = record["mono_s"] - self._start_mono
        meta["sha256"] = hashlib.sha256(raw).hexdigest()
        if record["kind"] == "video":
            if record["pixel_type"] != rtc.VideoBufferType.I420:
                frame = rtc.VideoFrame(record["width"], record["height"], record["pixel_type"], raw)
                raw = bytes(frame.convert(rtc.VideoBufferType.I420).data)
                meta["sha256"] = hashlib.sha256(raw).hexdigest()
            expected = record["width"] * record["height"] * 3 // 2
            if len(raw) != expected:
                raise ValueError(f"I420 payload {len(raw)} bytes, expected {expected}")
            meta["raw_len"] = len(raw)
            meta["codec"] = "zlib"
            return zlib.compress(raw, level=1), meta
        meta["raw_len"] = len(raw)
        meta["codec"] = "raw"
        return raw, meta

    def _write_manifest(self, written: int, video_seq: int, audio_seq: int) -> None:
        with self._lock:
            counts = dict(self.counts)
        manifest = {
            "format": FRAME_TAP_FORMAT,
            "plugin_version": __version__,
            "started_wall_s": self._start_wall,
            "ended_wall_s": time.time(),
            "max_bytes": self._max_bytes,
            "bytes_written": written,
            "video_frames": video_seq,
            "audio_frames": audio_seq,
            "dropped_queue": counts.get("dropped_queue", 0),
            "dropped_cap": counts.get("dropped_cap", 0),
            "skipped": counts.get("skipped", 0),
            "capped": self.capped,
            "timestamps": "wall_s is time.time() and mono_s is time.monotonic() at handoff; t_rel_s is mono_s minus the tap start",
        }
        try:
            (self.dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            log.warning("frame tap cannot write manifest: %s", exc)

    def close(self) -> None:
        """Flushes queued records and stops the writer. Idempotent."""
        if self._closed.is_set():
            return
        self._closed.set()
        thread = self._thread
        if thread is None:
            return
        while thread.is_alive():
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                time.sleep(0.01)
        thread.join(timeout=30)


def iter_tap_records(tap_dir: str | Path):
    """Yields index entries with their decompressed payload under ``payload``."""
    tap_dir = Path(tap_dir)
    video = (tap_dir / "video.bin").read_bytes()
    audio = (tap_dir / "audio.pcm").read_bytes()
    for line in (tap_dir / "index.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        blob = video if entry["kind"] == "video" else audio
        stored = blob[entry["offset"] : entry["offset"] + entry["stored_len"]]
        entry["payload"] = zlib.decompress(stored) if entry.get("codec") == "zlib" else stored
        yield entry
