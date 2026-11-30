"""Camera recorder: writes raw + annotated MP4s per camera, plus recording sessions."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import cv2
import numpy as np


TIMESTAMPS_SUFFIX = "_frames.csv"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


def read_frame_times(path: Path) -> List[float]:
    """Wall-clock time (unix seconds) of each written frame, from a ``*_frames.csv`` sidecar."""
    times: List[float] = []
    try:
        with open(path, encoding="utf-8") as fh:
            next(fh, None)  # header
            for line in fh:
                parts = line.strip().split(",")
                if len(parts) >= 2:
                    times.append(float(parts[1]))
    except (OSError, ValueError):
        return []
    return times


def timing_summary(times: List[float], nominal_fps: float) -> Dict[str, object]:
    """First/last frame time, measured fps and gaps (pauses or dropped stretches) of a recording."""
    if not times:
        return {}
    out: Dict[str, object] = {"first_frame_at": _iso(times[0]), "last_frame_at": _iso(times[-1])}
    if len(times) < 2:
        return out
    dts = np.diff(np.asarray(times, dtype=np.float64))
    med = float(np.median(dts)) or 1.0 / max(1.0, nominal_fps)
    gap_mask = dts > max(1.0, 5 * med)
    gaps = [{"after_frame": int(i), "gap_s": round(float(dts[i]), 3)} for i in np.flatnonzero(gap_mask)]
    active_s = float(dts[~gap_mask].sum())
    out.update(
        measured_fps=round((len(dts) - len(gaps)) / active_s, 3) if active_s > 0 else None,
        wall_span_s=round(times[-1] - times[0], 3),
        # Drift: video time (frames / nominal fps) minus wall time, gaps left out. Negative means
        # the camera delivered fewer frames than the nominal rate, so the video plays fast.
        video_minus_wall_s=round((len(dts) - len(gaps)) / max(1.0, nominal_fps) - active_s, 3),
        gaps=gaps[:100],
        gap_count=len(gaps),
    )
    return out


class CameraRecorder:
    """Writes one raw and one annotated MP4 for a single camera, plus a per-frame timestamp sidecar.

    ``<camera>_frames.csv`` holds ``frame,t_unix`` for every frame written: the server's wall
    clock when the frame was recorded. It shows pause gaps and frame-rate drift, and lines up
    two cameras of one recording on real time.
    """

    def __init__(self, camera_id: str, out_dir: Path, fps: float) -> None:
        self.camera_id = camera_id
        self.out_dir = out_dir
        self.fps = max(1.0, float(fps))
        self.raw_path = out_dir / f"{camera_id}_raw.mp4"
        self.annot_path = out_dir / f"{camera_id}_annot.mp4"
        self.times_path = out_dir / f"{camera_id}{TIMESTAMPS_SUFFIX}"
        self._times_fh = None
        self._first_t: Optional[float] = None
        self._raw_writer: Optional[cv2.VideoWriter] = None
        self._annot_writer: Optional[cv2.VideoWriter] = None
        self._size: Optional[tuple[int, int]] = None
        self.frame_count = 0
        # Paused: frames are dropped, the files stay open and resume writing in place.
        self.paused = False
        self.lock = threading.Lock()

    def _ensure_writer(self, frame: np.ndarray) -> None:
        h, w = frame.shape[:2]
        size = (w, h)
        if self._raw_writer is not None and size == self._size:
            return
        self._size = size
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._raw_writer = cv2.VideoWriter(str(self.raw_path), fourcc, self.fps, size)
        self._annot_writer = cv2.VideoWriter(str(self.annot_path), fourcc, self.fps, size)

    def write(self, raw_frame: np.ndarray, annotated: np.ndarray, t: Optional[float] = None) -> None:
        with self.lock:
            if self.paused:
                return
            self._ensure_writer(raw_frame)
            if self._raw_writer is not None and self._raw_writer.isOpened():
                self._raw_writer.write(raw_frame)
            if self._annot_writer is not None and self._annot_writer.isOpened():
                self._annot_writer.write(annotated)
            self._log_time(time.time() if t is None else float(t))
            self.frame_count += 1

    def _log_time(self, t: float) -> None:
        try:
            if self._times_fh is None:
                self._times_fh = open(self.times_path, "w", encoding="utf-8", buffering=1 << 16)
                self._times_fh.write("frame,t_unix\n")
            self._times_fh.write(f"{self.frame_count},{t:.4f}\n")
        except OSError:
            self._times_fh = None  # timestamps are best effort; never stop the video
        if self._first_t is None:
            self._first_t = t

    def finalize(self) -> Dict[str, object]:
        with self.lock:
            if self._raw_writer is not None:
                self._raw_writer.release()
                self._raw_writer = None
            if self._annot_writer is not None:
                self._annot_writer.release()
                self._annot_writer = None
            if self._times_fh is not None:
                self._times_fh.close()
                self._times_fh = None
        files = []
        for name, path in (("raw", self.raw_path), ("annotated", self.annot_path), ("timestamps", self.times_path)):
            if path.exists():
                files.append({"name": name, "filename": path.name, "bytes": path.stat().st_size})
        out: Dict[str, object] = {
            "camera_id": self.camera_id,
            "frames": self.frame_count,
            "files": files,
        }
        out.update(timing_summary(read_frame_times(self.times_path), self.fps))
        return out


class RecordingSession:
    """A named recording spanning one or more cameras."""

    def __init__(self, session_id: str, name: str, data_dir: Path, fps: float) -> None:
        self.id = session_id
        self.name = name
        self.data_dir = data_dir
        self.dir = data_dir / "recordings" / session_id
        self.fps = fps
        self.dir.mkdir(parents=True, exist_ok=True)
        self.recorders: Dict[str, CameraRecorder] = {}
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.meta_path = self.dir / "meta.json"
        self.paused = False

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        for recorder in self.recorders.values():
            with recorder.lock:
                recorder.paused = paused

    def add_camera(self, camera_id: str) -> CameraRecorder:
        recorder = CameraRecorder(camera_id, self.dir, self.fps)
        self.recorders[camera_id] = recorder
        return recorder

    def finalize(self) -> Dict[str, object]:
        cameras = []
        for camera_id, recorder in self.recorders.items():
            cameras.append(recorder.finalize())
        meta = {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "fps": self.fps,
            "cameras": cameras,
        }
        self.meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta

    def load_meta(self) -> Dict[str, object]:
        if self.meta_path.exists():
            try:
                return json.loads(self.meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        return {"id": self.id, "name": self.name, "cameras": []}

    def save_meta(self, meta: Dict[str, object]) -> None:
        self.meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def delete(self) -> None:
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)


def list_recordings(data_dir: Path) -> List[Dict[str, object]]:
    recordings: List[Dict[str, object]] = []
    root = data_dir / "recordings"
    if not root.exists():
        return recordings
    for meta_file in sorted(root.glob("*/meta.json"), reverse=True):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        recordings.append(meta)
    return recordings


def get_recording(data_dir: Path, session_id: str) -> Optional[Dict[str, object]]:
    meta_file = data_dir / "recordings" / session_id / "meta.json"
    if not meta_file.exists():
        return None
    try:
        return json.loads(meta_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
