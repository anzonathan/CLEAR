#!/usr/bin/env python3
"""Evaluate player tracking against annotator ground truth (MOTA, IDF1, ID switches).

Ground truth is an annotator labels ZIP ("ZIP with frames" from /dev/annotate), the same
files unzipped, or a dataset export's ``clips/<id>/labels`` folder. ``gt.txt`` is MOT 1.1
(frame = source frame index + 1); ``manifest.json`` lists the job frames and done frames.

Frames come from the ZIP's ``frames/`` folder, a ``--frames`` folder, or ``--video``.

The detector runs once per clip (YOLO person class, low confidence) and is cached. All
three trackers then see the same detections, so differences come from tracking alone:

* ``iou``       baseline: greedy IoU matching to the previous frame, new id when unmatched
* ``clear``     ``src/track/player_tracker.py``: one near and one far slot, court-side assignment
* ``bytetrack`` ultralytics BYTETracker (needs the ``lap`` package)

Trackers run over every job frame (the annotator's sampling step); metrics use only the
frames marked done. Matching is IoU >= 0.5.

Usage:
    python scripts/eval_players_mot.py --labels labels_clip1.zip --labels labels_clip2.zip
    python scripts/eval_players_mot.py --labels exp/clips/c1/labels --video c1_raw.mp4 --imgsz 960
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.detect.detector import HybridTennisDetector, PlayerDetection  # noqa: E402
from src.track.player_tracker import PlayerTracker  # noqa: E402

Box = Tuple[float, float, float, float]  # x1, y1, x2, y2
Dets = Dict[int, np.ndarray]  # frame index -> (N, 5) x1, y1, x2, y2, conf
Tracks = Dict[int, List[Tuple[int, Box]]]  # frame index -> [(track id, box)]

TRACKERS = ("iou", "clear", "bytetrack")
METRICS = [
    "num_frames", "num_objects", "mota", "motp", "idf1", "idp", "idr", "precision", "recall",
    "num_switches", "num_fragmentations", "num_false_positives", "num_misses",
    "mostly_tracked", "partially_tracked", "mostly_lost",
]


# ------------------------------------------------------------------ ground truth
@dataclass
class Clip:
    name: str
    manifest: dict
    gt: Tracks
    calibration: dict
    frames: List[int]
    done: List[int]
    read_frame: Optional[Callable[[int], np.ndarray]] = None
    img_h: int = 0
    notes: List[str] = field(default_factory=list)


def parse_gt(text: str) -> Tracks:
    """MOT 1.1 rows -> {source frame index: [(id, (x1, y1, x2, y2))]}."""
    out: Tracks = {}
    for line in text.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 6:
            continue
        frame, tid = int(float(parts[0])) - 1, int(float(parts[1]))
        x, y, w, h = (float(v) for v in parts[2:6])
        out.setdefault(frame, []).append((tid, (x, y, x + w, y + h)))
    return out


def _decode(data: bytes) -> np.ndarray:
    import cv2

    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("unreadable frame image")
    return img


def load_clip(path: Path, frames_dir: Optional[Path] = None, video: Optional[Path] = None) -> Clip:
    path = Path(path)
    if path.is_file() and zipfile.is_zipfile(path):
        zf = zipfile.ZipFile(path)
        names = set(zf.namelist())
        prefix = ""
        if "manifest.json" not in names:  # a ZIP holding one folder
            hits = [n for n in names if n.endswith("manifest.json")]
            if not hits:
                raise ValueError(f"{path}: no manifest.json")
            prefix = hits[0][: -len("manifest.json")]

        def read(name: str) -> Optional[bytes]:
            return zf.read(prefix + name) if prefix + name in names else None

        def zip_frame(idx: int) -> Optional[np.ndarray]:
            data = read(f"frames/{idx:06d}.jpg")
            return _decode(data) if data is not None else None

        source_frame = zip_frame if any(n.startswith(prefix + "frames/") for n in names) else None
    elif path.is_dir():

        def read(name: str) -> Optional[bytes]:
            p = path / name
            return p.read_bytes() if p.exists() else None

        def dir_frame(idx: int) -> Optional[np.ndarray]:
            p = path / "frames" / f"{idx:06d}.jpg"
            return _decode(p.read_bytes()) if p.exists() else None

        source_frame = dir_frame if (path / "frames").is_dir() else None
    else:
        raise ValueError(f"{path}: not a labels ZIP or folder")

    manifest = json.loads(read("manifest.json") or b"{}")
    gt = parse_gt((read("gt.txt") or b"").decode())
    calibration = json.loads(read("calibration.json") or b"{}") or {}
    frames = sorted(int(f) for f in manifest.get("frames") or [])
    done = sorted(int(f) for f in manifest.get("done_frames") or gt.keys())
    if not frames:
        frames = sorted(gt)
    name = manifest.get("name") or path.stem
    clip = Clip(name=str(name), manifest=manifest, gt=gt, calibration=calibration, frames=frames, done=done,
                img_h=int(manifest.get("height") or 0))

    if frames_dir is not None:
        fdir = Path(frames_dir)
        clip.read_frame = lambda i: _decode((fdir / f"{i:06d}.jpg").read_bytes())
    elif video is not None:
        clip.read_frame = _video_reader(Path(video))
    else:
        clip.read_frame = source_frame
    return clip


def _video_reader(video: Path) -> Callable[[int], Optional[np.ndarray]]:
    import cv2

    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise ValueError(f"cannot open {video}")
    state = {"next": 0}

    def read(idx: int) -> Optional[np.ndarray]:
        if idx != state["next"]:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, img = cap.read()
        state["next"] = idx + 1
        return img if ok else None

    return read


def calibrator_for(clip: Clip, override: Optional[Path] = None):
    from src.calibration.homography import CourtCalibrator

    if override is not None:
        return CourtCalibrator.load(override)
    anchors = (clip.calibration or {}).get("anchors_px") or {}
    if (clip.calibration or {}).get("ok") and len(anchors) >= 4:
        return CourtCalibrator(anchors_px={k: (float(v[0]), float(v[1])) for k, v in anchors.items()})
    return None


# ------------------------------------------------------------------ detection
def detect(clip: Clip, weights: str, imgsz: int, conf: float, device: Optional[str]) -> Dets:
    """YOLO person boxes on every job frame, kept down to ``conf`` (ByteTrack uses low scores)."""
    if clip.read_frame is None:
        raise ValueError(f"{clip.name}: no frames. Download the 'ZIP with frames', or pass --frames / --video.")
    from ultralytics import YOLO

    model = YOLO(weights)
    out: Dets = {}
    missing = 0
    for i, idx in enumerate(clip.frames):
        img = clip.read_frame(idx)
        if img is None:
            missing += 1
            continue
        clip.img_h = clip.img_h or img.shape[0]
        res = model.predict(img, classes=[0], conf=conf, imgsz=imgsz, device=device, verbose=False)[0]
        b = res.boxes
        out[idx] = np.concatenate([b.xyxy.cpu().numpy(), b.conf.cpu().numpy()[:, None]], axis=1) if len(b) else np.zeros((0, 5))
        if (i + 1) % 100 == 0:
            print(f"  {clip.name}: detected {i + 1}/{len(clip.frames)} frames", flush=True)
    if missing:
        clip.notes.append(f"{missing} job frame(s) could not be read and were skipped")
    return out


def save_dets(path: Path, dets: Dets) -> None:
    np.savez_compressed(path, **{str(k): v for k, v in dets.items()})


def load_dets(path: Path) -> Dets:
    with np.load(path) as z:
        return {int(k): z[k] for k in z.files}


# ------------------------------------------------------------------ trackers
def _iou(a: Box, b: Box) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def track_iou(dets: Dets, frames: Sequence[int], conf: float = 0.35, min_iou: float = 0.3, max_age: int = 5) -> Tracks:
    """Baseline: greedy IoU to each track's last box; unmatched detections start new ids."""
    active: Dict[int, Tuple[Box, int]] = {}  # id -> (box, frames since seen)
    next_id, out = 1, {}
    for idx in frames:
        boxes = [tuple(map(float, d[:4])) for d in dets.get(idx, np.zeros((0, 5))) if d[4] >= conf]
        pairs = sorted(((_iou(tb, db), tid, j) for tid, (tb, _) in active.items() for j, db in enumerate(boxes)), reverse=True)
        used_t, used_d, rows = set(), set(), []
        for s, tid, j in pairs:
            if s < min_iou:
                break
            if tid in used_t or j in used_d:
                continue
            used_t.add(tid)
            used_d.add(j)
            active[tid] = (boxes[j], 0)
            rows.append((tid, boxes[j]))
        for j, db in enumerate(boxes):
            if j not in used_d:
                active[next_id] = (db, 0)
                rows.append((next_id, db))
                next_id += 1
        for tid in list(active):
            if tid not in used_t and all(r[0] != tid for r in rows):
                box, age = active[tid]
                if age + 1 > max_age:
                    del active[tid]
                else:
                    active[tid] = (box, age + 1)
        out[idx] = rows
    return out


def track_clear(dets: Dets, frames: Sequence[int], fps: float, img_h: int, calibrator=None, conf: float = 0.35) -> Tracks:
    """CLEAR's PlayerTracker: one near slot (id 1) and one far slot (id 2). Coasting tracks are not output."""
    tracker = PlayerTracker(fps=fps)
    out: Tracks = {}
    for idx in frames:
        players = []
        for d in dets.get(idx, np.zeros((0, 5))):
            if d[4] < conf:
                continue
            x1, y1, x2, y2 = map(float, d[:4])
            foot = (0.5 * (x1 + x2), y2)
            half = HybridTennisDetector._classify_half(foot[0], foot[1], img_h, calibrator)
            players.append(PlayerDetection(bbox=(x1, y1, x2, y2), conf=float(d[4]), foot_uv=foot, court_half=half))
        states = tracker.update(idx, players, calibrator)
        out[idx] = [(pid, tuple(st.bbox)) for pid, st in sorted(states.items()) if st.coast_frames == 0]
    return out


class _Dets:
    """The slice of ultralytics ``Boxes`` that BYTETracker reads."""

    def __init__(self, arr: np.ndarray) -> None:
        self.arr = arr.reshape(-1, 5)

    def __len__(self) -> int:
        return len(self.arr)

    def __getitem__(self, idx) -> "_Dets":
        return _Dets(self.arr[idx])

    @property
    def conf(self) -> np.ndarray:
        return self.arr[:, 4]

    @property
    def cls(self) -> np.ndarray:
        return np.zeros(len(self.arr))

    @property
    def xyxy(self) -> np.ndarray:
        return self.arr[:, :4]

    @property
    def xywh(self) -> np.ndarray:
        b = self.arr[:, :4]
        return np.stack([(b[:, 0] + b[:, 2]) / 2, (b[:, 1] + b[:, 3]) / 2, b[:, 2] - b[:, 0], b[:, 3] - b[:, 1]], axis=1)


def bytetrack_available() -> Optional[str]:
    try:
        from ultralytics.trackers.byte_tracker import BYTETracker  # noqa: F401
    except Exception as exc:  # ultralytics missing, or its 'lap' dependency
        return f"{type(exc).__name__}: {exc}"
    return None


def track_bytetrack(dets: Dets, frames: Sequence[int], fps: float) -> Tracks:
    """ultralytics BYTETracker with its default bytetrack.yaml settings."""
    from ultralytics.trackers.byte_tracker import BYTETracker

    args = SimpleNamespace(tracker_type="bytetrack", track_high_thresh=0.25, track_low_thresh=0.1,
                           new_track_thresh=0.25, track_buffer=30, match_thresh=0.8, fuse_score=True)
    try:
        tracker = BYTETracker(args, frame_rate=int(round(fps)))
    except TypeError:  # newer ultralytics dropped frame_rate
        tracker = BYTETracker(args)
    out: Tracks = {}
    for idx in frames:
        res = tracker.update(_Dets(dets.get(idx, np.zeros((0, 5)))), None)
        out[idx] = [(int(r[4]), (float(r[0]), float(r[1]), float(r[2]), float(r[3]))) for r in res]
    return out


# ------------------------------------------------------------------ metrics
def accumulate(gt: Tracks, hyp: Tracks, frames: Sequence[int], max_iou: float = 0.5):
    import motmetrics as mm

    acc = mm.MOTAccumulator(auto_id=False)
    for idx in frames:
        g = gt.get(idx, [])
        h = hyp.get(idx, [])
        gb = np.array([[b[0], b[1], b[2] - b[0], b[3] - b[1]] for _, b in g]).reshape(-1, 4)
        hb = np.array([[b[0], b[1], b[2] - b[0], b[3] - b[1]] for _, b in h]).reshape(-1, 4)
        acc.update([t for t, _ in g], [t for t, _ in h], mm.distances.iou_matrix(gb, hb, max_iou=max_iou), frameid=idx)
    return acc


def recall_by_gt_id(acc) -> Dict[str, float]:
    ev = acc.mot_events
    ev = ev[ev["Type"].isin(["MATCH", "SWITCH", "MISS"])]
    out = {}
    for oid, grp in ev.groupby("OId"):
        hit = int(grp["Type"].isin(["MATCH", "SWITCH"]).sum())
        out[str(int(oid))] = round(hit / len(grp), 4) if len(grp) else 0.0
    return out


def summarise(accs: Dict[str, object]) -> Dict[str, dict]:
    import motmetrics as mm

    names = list(accs)
    df = mm.metrics.create().compute_many([accs[n] for n in names], metrics=METRICS, names=names,
                                          generate_overall=len(names) > 1)
    out = {}
    for name, row in df.iterrows():
        out[str(name)] = {k: (round(float(v), 4) if isinstance(v, (float, np.floating)) else int(v)) for k, v in row.items()}
    return out


def write_mot(path: Path, tracks: Tracks) -> None:
    lines = [f"{idx + 1},{tid},{b[0]:.1f},{b[1]:.1f},{b[2] - b[0]:.1f},{b[3] - b[1]:.1f},1,-1,-1,-1"
             for idx in sorted(tracks) for tid, b in tracks[idx]]
    path.write_text("\n".join(lines) + ("\n" if lines else ""))


def table_md(results: Dict[str, Dict[str, dict]]) -> str:
    cols = [("mota", "MOTA"), ("idf1", "IDF1"), ("num_switches", "ID sw."), ("precision", "Prec."),
            ("recall", "Recall"), ("num_false_positives", "FP"), ("num_misses", "FN"), ("num_frames", "Frames")]
    lines = ["| Tracker | Clip | " + " | ".join(c for _, c in cols) + " |", "|" + "---|" * (len(cols) + 2)]
    for tracker, per_clip in results.items():
        for clip, m in per_clip.items():
            cells = [f"{m[k]:.3f}" if isinstance(m[k], float) else str(m[k]) for k, _ in cols]
            lines.append(f"| {tracker} | {clip} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def evaluate(clips: List[Clip], dets_by_clip: Dict[str, Dets], trackers: Sequence[str], calibrators: Dict[str, object],
             out_dir: Optional[Path] = None) -> dict:
    results, per_id, skipped = {}, {}, {}
    for name in trackers:
        if name == "bytetrack":
            why = bytetrack_available()
            if why:
                skipped[name] = why
                continue
        accs = {}
        per_id[name] = {}
        for clip in clips:
            dets = dets_by_clip[clip.name]
            frames = [f for f in clip.frames if f in dets]
            fps = float(clip.manifest.get("fps") or 30.0) / max(1, int(clip.manifest.get("step") or 1))
            if name == "iou":
                hyp = track_iou(dets, frames)
            elif name == "clear":
                hyp = track_clear(dets, frames, fps, clip.img_h or 1080, calibrators.get(clip.name))
            else:
                hyp = track_bytetrack(dets, frames, fps)
            done = [f for f in clip.done if f in dets]
            accs[clip.name] = accumulate(clip.gt, hyp, done)
            per_id[name][clip.name] = recall_by_gt_id(accs[clip.name])
            if out_dir is not None:
                write_mot(out_dir / f"hyp_{name}_{_slug(clip.name)}.txt", hyp)
        results[name] = summarise(accs)
    return {"metrics": results, "recall_by_gt_id": per_id, "skipped": skipped}


def _slug(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in s)[:60] or "clip"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--labels", type=Path, action="append", required=True, help="labels ZIP or folder (repeat per clip)")
    ap.add_argument("--frames", type=Path, action="append", help="frames folder per --labels (NNNNNN.jpg)")
    ap.add_argument("--video", type=Path, action="append", help="source video per --labels")
    ap.add_argument("--calibration", type=Path, help="calib.json to use instead of the job's own homography")
    ap.add_argument("--weights", default="yolov8n.pt")
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--conf", type=float, default=0.1, help="lowest detection score kept (ByteTrack's low stage)")
    ap.add_argument("--device", default=None)
    ap.add_argument("--trackers", default=",".join(TRACKERS))
    ap.add_argument("--out", type=Path, default=ROOT / "results" / "eval" / "real" / "players")
    ap.add_argument("--redetect", action="store_true", help="ignore cached detections")
    a = ap.parse_args(argv)

    trackers = [t.strip() for t in a.trackers.split(",") if t.strip()]
    bad = [t for t in trackers if t not in TRACKERS]
    if bad:
        ap.error(f"unknown tracker(s) {bad}; choose from {TRACKERS}")
    for opt in ("frames", "video"):
        vals = getattr(a, opt)
        if vals and len(vals) != len(a.labels):
            ap.error(f"give one --{opt} per --labels")
    a.out.mkdir(parents=True, exist_ok=True)

    clips, dets_by_clip, calibrators = [], {}, {}
    for i, lp in enumerate(a.labels):
        clip = load_clip(lp, a.frames[i] if a.frames else None, a.video[i] if a.video else None)
        if any(c.name == clip.name for c in clips):
            clip.name = f"{clip.name}_{i + 1}"
        if not clip.done:
            print(f"{clip.name}: no frames marked done, skipped", file=sys.stderr)
            continue
        cache = a.out / f"dets_{_slug(clip.name)}_{Path(a.weights).stem}_{a.imgsz}.npz"
        if cache.exists() and not a.redetect:
            dets = load_dets(cache)
        else:
            print(f"{clip.name}: detecting on {len(clip.frames)} frames", flush=True)
            dets = detect(clip, a.weights, a.imgsz, a.conf, a.device)
            save_dets(cache, dets)
        if not clip.img_h:
            clip.img_h = int(clip.manifest.get("height") or 1080)
        calibrators[clip.name] = calibrator_for(clip, a.calibration)
        if calibrators[clip.name] is None:
            clip.notes.append("no homography: near/far split falls back to image height (48%)")
        clips.append(clip)
        dets_by_clip[clip.name] = dets
    if not clips:
        print("No clips with done frames.", file=sys.stderr)
        return 1

    res = evaluate(clips, dets_by_clip, trackers, calibrators, a.out)
    res["config"] = {"weights": a.weights, "imgsz": a.imgsz, "conf": a.conf, "iou_match": 0.5,
                     "clips": {c.name: {"frames": len(c.frames), "done": len(c.done), "step": c.manifest.get("step"),
                                        "fps": c.manifest.get("fps"), "notes": c.notes} for c in clips}}
    (a.out / "metrics.json").write_text(json.dumps(res, indent=1))
    md = table_md(res["metrics"])
    (a.out / "table.md").write_text(md)
    print(md)
    for name, why in res["skipped"].items():
        print(f"{name} skipped: {why}", file=sys.stderr)
    for c in clips:
        for n in c.notes:
            print(f"{c.name}: {n}", file=sys.stderr)
    print(f"Wrote {a.out / 'metrics.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
