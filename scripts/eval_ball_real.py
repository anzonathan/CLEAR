#!/usr/bin/env python3
"""Evaluate ball detection on real labelled frames and break the failures down by cause.

Ground truth, one file per clip (``--labels``, repeatable):

* CVAT "CVAT for images 1.1" XML. A ball is a ``points`` (centre), ``box`` or ``ellipse``
  shape labelled ``ball``. Box / ellipse size gives the diameter; on points, add a numeric
  ``diameter`` attribute if you have it. An image with no ball shape means the ball is not
  visible (pass ``--skip-empty`` if some images were simply not labelled). An optional
  ``half`` attribute (near / far) overrides the computed court half.
* CSV with a header: ``frame,u,v,diameter,visible[,half]`` (``visible`` 0/1; u, v empty when
  not visible). ``frame`` is the source video frame index.

Frame index comes from the digits in the image name (``000315.jpg``, ``frame_000315.png``),
so frames exported by the CLEAR annotator ("ZIP with frames") or by CVAT both work.

Frames come from ``--frames`` (a folder of those images) or ``--video`` (the source video).
With ``--video`` each labelled frame gets its real previous frames, so the motion part of
the classical detector sees what it sees in the pipeline. With ``--frames`` the previous
images in the folder are used, which are ``step`` frames apart.

Variants (``--variants``), all on the same frames:

* ``classical``         HSV colour + 3-frame motion (src/detect/detector.py), no YOLO
* ``yolo@640``          YOLO "sports ball" (COCO 32) only, at that input size
* ``yolo-tiled@640``    the same on 2x2 overlapping tiles (about twice the resolution)
* ``hybrid@640``        YOLO + classical merged exactly as the pipeline merges them

Each frame uses the most confident ball, as the tracker does. A hit is within ``--tol``
pixels (default 10) of the labelled centre. Reported per variant: precision, recall, F1
(with bootstrap 95% CIs), recall of *any* candidate within tolerance (detection vs.
ranking), and recall by ball size, ball speed, court half and condition (day / night).

Usage:
    python scripts/eval_ball_real.py --labels day1.xml --frames day1/frames --condition day \\
        --labels night1.xml --frames night1/frames --condition night
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.detect.detector import HybridTennisDetector  # noqa: E402

DEFAULT_VARIANTS = "classical,yolo@640,hybrid@640,yolo@1280,yolo-tiled@640"
SIZE_BINS = [("<4 px", 0.0, 4.0), ("4-8 px", 4.0, 8.0), (">8 px", 8.0, float("inf"))]
SPEED_BINS = [("slow <5 px/f", 0.0, 5.0), ("medium 5-15 px/f", 5.0, 15.0), ("fast >15 px/f", 15.0, float("inf"))]
MERGE_PX = 15.0  # the pipeline drops a classical ball within 15 px of a YOLO ball
BALL_CLASS = 32


# ------------------------------------------------------------------ ground truth
@dataclass
class GT:
    frame: int
    visible: bool
    u: Optional[float] = None
    v: Optional[float] = None
    diameter: Optional[float] = None
    half: Optional[str] = None
    image: Optional[str] = None
    speed: Optional[float] = None  # px per source frame, from neighbouring labels


@dataclass
class Clip:
    name: str
    condition: str
    gt: List[GT]
    read: Callable[[int], Optional[np.ndarray]]
    context: Callable[[int, int], List[np.ndarray]]
    calibrator: object = None
    notes: List[str] = field(default_factory=list)


def frame_from_name(name: str) -> Optional[int]:
    nums = re.findall(r"\d+", Path(name).stem)
    return int(nums[-1]) if nums else None


def _attr(el, name: str) -> Optional[str]:
    for a in el.findall("attribute"):
        if a.get("name", "").lower() == name:
            return (a.text or "").strip()
    return None


def parse_cvat(path: Path, skip_empty: bool = False, label: str = "ball") -> List[GT]:
    out: List[GT] = []
    for img in ET.parse(path).getroot().iter("image"):
        name = img.get("name", "")
        idx = frame_from_name(name)
        if idx is None:
            continue
        ball = None
        for el in img:
            if el.get("label", "").lower() != label:
                continue
            if el.tag == "points":
                pts = [tuple(map(float, p.split(","))) for p in el.get("points", "").split(";") if p]
                if pts:
                    d = _attr(el, "diameter")
                    ball = (pts[0][0], pts[0][1], float(d) if d else None, el)
            elif el.tag == "box":
                x1, y1, x2, y2 = (float(el.get(k)) for k in ("xtl", "ytl", "xbr", "ybr"))
                ball = ((x1 + x2) / 2, (y1 + y2) / 2, ((x2 - x1) + (y2 - y1)) / 2, el)
            elif el.tag == "ellipse":
                cx, cy, rx, ry = (float(el.get(k)) for k in ("cx", "cy", "rx", "ry"))
                ball = (cx, cy, rx + ry, el)
            if ball:
                break
        if ball is None:
            if not skip_empty:
                out.append(GT(frame=idx, visible=False, image=name))
            continue
        u, v, d, el = ball
        half = (_attr(el, "half") or "").lower() or None
        out.append(GT(frame=idx, visible=True, u=u, v=v, diameter=d, half=half if half in ("near", "far") else None, image=name))
    return sorted(out, key=lambda g: g.frame)


def parse_csv(path: Path) -> List[GT]:
    out = []
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            vis = str(row.get("visible", "1")).strip().lower() in ("1", "true", "yes", "y")
            u, v = row.get("u") or "", row.get("v") or ""
            vis = vis and u != "" and v != ""
            d = row.get("diameter") or ""
            half = (row.get("half") or "").strip().lower() or None
            out.append(GT(frame=int(float(row["frame"])), visible=vis, u=float(u) if vis else None, v=float(v) if vis else None,
                          diameter=float(d) if d else None, half=half if half in ("near", "far") else None))
    return sorted(out, key=lambda g: g.frame)


def load_labels(path: Path, skip_empty: bool = False) -> List[GT]:
    path = Path(path)
    if path.suffix.lower() == ".xml":
        return parse_cvat(path, skip_empty)
    if path.suffix.lower() == ".csv":
        return parse_csv(path)
    raise ValueError(f"{path}: labels must be CVAT XML or CSV")


def add_speeds(gt: List[GT], max_gap: int = 10) -> None:
    """Ball speed in px per source frame, from the nearest labelled neighbour within ``max_gap``."""
    vis = [g for g in gt if g.visible]
    for i, g in enumerate(vis):
        best = None
        for j in (i - 1, i + 1):
            if 0 <= j < len(vis):
                o = vis[j]
                gap = abs(o.frame - g.frame)
                if 0 < gap <= max_gap:
                    s = float(np.hypot(o.u - g.u, o.v - g.v)) / gap
                    best = s if best is None else min(best, s)
        g.speed = best


def assign_halves(gt: List[GT], img_h: int, calibrator=None) -> None:
    for g in gt:
        if g.visible and g.half is None:
            h = HybridTennisDetector._classify_half(g.u, g.v, img_h, calibrator)
            g.half = h if h in ("near", "far") else ("far" if g.v < img_h * 0.48 else "near")


# ------------------------------------------------------------------ frames
def video_source(video: Path):
    import cv2

    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise ValueError(f"cannot open {video}")
    pos = {"next": 0}

    def read(idx: int) -> Optional[np.ndarray]:
        if idx < 0:
            return None
        if idx != pos["next"]:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, img = cap.read()
        pos["next"] = idx + 1
        return img if ok else None

    def context(idx: int, n: int) -> List[np.ndarray]:
        frames = [read(i) for i in range(idx - n, idx)]
        return [f for f in frames if f is not None]

    return read, context


def folder_source(folder: Path, gt: List[GT]):
    import cv2

    folder = Path(folder)
    files = {}
    for p in folder.iterdir():
        if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".bmp"):
            idx = frame_from_name(p.name)
            if idx is not None:
                files[idx] = p
    by_name = {g.frame: g.image for g in gt if g.image}
    order = sorted(files)

    def read(idx: int) -> Optional[np.ndarray]:
        p = files.get(idx)
        if p is None and by_name.get(idx):
            p = folder / by_name[idx]
        return cv2.imread(str(p)) if p is not None and p.exists() else None

    def context(idx: int, n: int) -> List[np.ndarray]:
        k = int(np.searchsorted(order, idx))
        prev = order[max(0, k - n):k]
        return [img for img in (cv2.imread(str(files[i])) for i in prev) if img is not None]

    return read, context


# ------------------------------------------------------------------ detectors
@dataclass
class Ball:
    u: float
    v: float
    r: float
    conf: float
    source: str


def parse_variant(spec: str) -> Tuple[str, int]:
    kind, _, size = spec.partition("@")
    if kind not in ("classical", "yolo", "yolo-tiled", "hybrid"):
        raise ValueError(f"unknown variant {spec!r}")
    return kind, int(size or 640)


class Detectors:
    def __init__(self, weights: str, yolo_conf: float, device: Optional[str], tiles: int = 2) -> None:
        self.weights = weights
        self.yolo_conf = yolo_conf
        self.device = device
        self.tiles = tiles
        self._model = None

    def model(self):
        if self._model is None:
            from ultralytics import YOLO

            self._model = YOLO(self.weights)
        return self._model

    def yolo(self, img: np.ndarray, imgsz: int, offset=(0, 0)) -> List[Ball]:
        res = self.model().predict(img, classes=[BALL_CLASS], conf=self.yolo_conf, imgsz=imgsz, device=self.device, verbose=False)[0]
        out = []
        for (x1, y1, x2, y2), c in zip(res.boxes.xyxy.cpu().numpy(), res.boxes.conf.cpu().numpy()):
            out.append(Ball(u=float(x1 + x2) / 2 + offset[0], v=float(y1 + y2) / 2 + offset[1],
                            r=float((x2 - x1) + (y2 - y1)) / 4, conf=float(c), source="yolo"))
        return out

    def yolo_tiled(self, img: np.ndarray, imgsz: int) -> List[Ball]:
        h, w = img.shape[:2]
        n = self.tiles
        tw, th = int(np.ceil(w / n * 1.1)), int(np.ceil(h / n * 1.1))  # 10% overlap
        found: List[Ball] = []
        for i in range(n):
            for j in range(n):
                x0 = min(max(0, int(i * w / n - 0.05 * w / n)), max(0, w - tw))
                y0 = min(max(0, int(j * h / n - 0.05 * h / n)), max(0, h - th))
                found += self.yolo(img[y0:y0 + th, x0:x0 + tw], imgsz, offset=(x0, y0))
        out: List[Ball] = []  # a ball seen by two overlapping tiles counts once, at its best score
        for b in sorted(found, key=lambda x: x.conf, reverse=True):
            if all(np.hypot(b.u - o.u, b.v - o.v) >= MERGE_PX for o in out):
                out.append(b)
        return out

    @staticmethod
    def classical(img: np.ndarray, context: Sequence[np.ndarray], calibrator=None) -> List[Ball]:
        det = HybridTennisDetector(mode="classical")
        for prev in context:  # warm the 3-frame buffer and background model with the frames before
            det._detect_classical(prev, calibrator)
        balls, _ = det._detect_classical(img, calibrator)
        return [Ball(b.u, b.v, b.radius, b.conf, b.source) for b in balls]

    @staticmethod
    def merge(yolo: List[Ball], classical: List[Ball]) -> List[Ball]:
        out = list(yolo)
        for c in classical:
            if not any(np.hypot(c.u - b.u, c.v - b.v) < MERGE_PX for b in yolo):
                out.append(c)
        return out


def run_variants(clip: Clip, variants: Sequence[str], dets: Detectors, context_n: int = 2) -> Dict[str, Dict[int, List[Ball]]]:
    kinds = [parse_variant(v) for v in variants]
    out: Dict[str, Dict[int, List[Ball]]] = {v: {} for v in variants}
    need_classical = any(k in ("classical", "hybrid") for k, _ in kinds)
    for i, g in enumerate(clip.gt):
        img = clip.read(g.frame)
        if img is None:
            clip.notes.append(f"frame {g.frame} could not be read")
            continue
        classical = Detectors.classical(img, clip.context(g.frame, context_n), clip.calibrator) if need_classical else []
        yolo_cache: Dict[int, List[Ball]] = {}
        for spec, (kind, size) in zip(variants, kinds):
            if kind == "classical":
                balls = classical
            elif kind == "yolo-tiled":
                balls = dets.yolo_tiled(img, size)
            else:
                if size not in yolo_cache:
                    yolo_cache[size] = dets.yolo(img, size)
                balls = yolo_cache[size] if kind == "yolo" else Detectors.merge(yolo_cache[size], classical)
            out[spec][g.frame] = sorted(balls, key=lambda b: b.conf, reverse=True)
        if (i + 1) % 25 == 0:
            print(f"  {clip.name}: {i + 1}/{len(clip.gt)} frames", flush=True)
    return out


# ------------------------------------------------------------------ scoring
def score_frame(g: GT, balls: List[Ball], tol: float) -> Dict[str, int]:
    """Counts for one frame: the top ball is what the tracker uses."""
    top = balls[0] if balls else None
    hit = bool(g.visible and top is not None and np.hypot(top.u - g.u, top.v - g.v) <= tol)
    any_hit = bool(g.visible and any(np.hypot(b.u - g.u, b.v - g.v) <= tol for b in balls))
    return {
        "tp": int(hit),
        "fp": int(top is not None and not hit),
        "fn": int(g.visible and not hit),
        "visible": int(g.visible),
        "any_hit": int(any_hit),
        "candidates": len(balls),
    }


def prf(rows: List[Dict[str, int]]) -> Dict[str, float]:
    tp, fp, fn = (sum(r[k] for r in rows) for k in ("tp", "fp", "fn"))
    vis = sum(r["visible"] for r in rows)
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {
        "frames": len(rows), "visible": vis, "tp": tp, "fp": fp, "fn": fn,
        "precision": round(p, 4), "recall": round(r, 4), "f1": round(2 * p * r / (p + r), 4) if p + r else 0.0,
        "any_candidate_recall": round(sum(r_["any_hit"] for r_ in rows) / vis, 4) if vis else 0.0,
        "candidates_per_frame": round(float(np.mean([r_["candidates"] for r_ in rows])), 2) if rows else 0.0,
    }


def bootstrap(rows: List[Dict[str, int]], n: int = 1000, seed: int = 0) -> Dict[str, List[float]]:
    if not rows:
        return {}
    rng = np.random.default_rng(seed)
    arr = np.array([[r["tp"], r["fp"], r["fn"]] for r in rows], dtype=float)
    stats = {"precision": [], "recall": [], "f1": []}
    for _ in range(n):
        tp, fp, fn = arr[rng.integers(0, len(arr), len(arr))].sum(axis=0)
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        stats["precision"].append(p)
        stats["recall"].append(r)
        stats["f1"].append(2 * p * r / (p + r) if p + r else 0.0)
    return {k: [round(float(np.percentile(v, 2.5)), 4), round(float(np.percentile(v, 97.5)), 4)] for k, v in stats.items()}


def _bin(value: Optional[float], bins) -> str:
    if value is None:
        return "unknown"
    for name, lo, hi in bins:
        if lo <= value < hi:
            return name
    return "unknown"


def recall_by(items: List[Tuple[GT, Dict[str, int]]], key: Callable[[GT], str]) -> Dict[str, dict]:
    groups: Dict[str, List[Dict[str, int]]] = {}
    for g, r in items:
        if g.visible:
            groups.setdefault(key(g), []).append(r)
    return {k: {"visible": len(v), "recall": round(sum(x["tp"] for x in v) / len(v), 4),
                "any_candidate_recall": round(sum(x["any_hit"] for x in v) / len(v), 4)}
            for k, v in sorted(groups.items())}


def evaluate(clips: List[Clip], preds: Dict[str, Dict[str, Dict[int, List[Ball]]]], variants: Sequence[str], tol: float,
             n_boot: int = 1000) -> dict:
    out = {}
    for spec in variants:
        items: List[Tuple[GT, Dict[str, int], str]] = []
        per_clip = {}
        for clip in clips:
            pc = preds[clip.name][spec]
            rows = [(g, score_frame(g, pc[g.frame], tol)) for g in clip.gt if g.frame in pc]
            per_clip[clip.name] = prf([r for _, r in rows])
            items += [(g, r, clip.condition) for g, r in rows]
        rows_only = [r for _, r, _ in items]
        pairs = [(g, r) for g, r, _ in items]
        cond = {}
        for c in sorted({x[2] for x in items}):
            cond[c] = prf([r for _, r, cc in items if cc == c])
        neg = [r for g, r in pairs if not g.visible]
        out[spec] = {
            "overall": prf(rows_only),
            "ci95": bootstrap(rows_only, n_boot),
            "per_clip": per_clip,
            "by_condition": cond,
            "recall_by_size": recall_by(pairs, lambda g: _bin(g.diameter, SIZE_BINS)),
            "recall_by_speed": recall_by(pairs, lambda g: _bin(g.speed, SPEED_BINS)),
            "recall_by_half": recall_by(pairs, lambda g: g.half or "unknown"),
            "false_positive_rate_no_ball": round(sum(r["fp"] for r in neg) / len(neg), 4) if neg else None,
        }
    return out


# ------------------------------------------------------------------ outputs
def table_md(res: dict, synthetic_f1: Optional[float]) -> str:
    lines = ["| Variant | Precision | Recall | F1 | F1 95% CI | Any-candidate recall | FP rate (no ball) |",
             "|---|---|---|---|---|---|---|"]
    for spec, m in res.items():
        o, ci = m["overall"], m["ci95"].get("f1", [None, None])
        fpr = m["false_positive_rate_no_ball"]
        lines.append(f"| {spec} | {o['precision']:.3f} | {o['recall']:.3f} | {o['f1']:.3f} | "
                     f"{ci[0]:.3f}–{ci[1]:.3f} | {o['any_candidate_recall']:.3f} | {'' if fpr is None else f'{fpr:.3f}'} |"
                     if ci[0] is not None else f"| {spec} | {o['precision']:.3f} | {o['recall']:.3f} | {o['f1']:.3f} | | | |")
    if synthetic_f1 is not None:
        lines.append(f"| synthetic rally (reported, 5 px tolerance) | | | {synthetic_f1:.3f} | | | |")
    lines += ["", "Recall by ball size (diameter):", "", "| Variant | " + " | ".join(n for n, _, _ in SIZE_BINS) + " |",
              "|---|" + "---|" * len(SIZE_BINS)]
    for spec, m in res.items():
        cells = [m["recall_by_size"].get(n, {}) for n, _, _ in SIZE_BINS]
        lines.append(f"| {spec} | " + " | ".join(f"{c['recall']:.3f} (n={c['visible']})" if c else "–" for c in cells) + " |")
    lines += ["", "Recall by ball speed:", "", "| Variant | " + " | ".join(n for n, _, _ in SPEED_BINS) + " |",
              "|---|" + "---|" * len(SPEED_BINS)]
    for spec, m in res.items():
        cells = [m["recall_by_speed"].get(n, {}) for n, _, _ in SPEED_BINS]
        lines.append(f"| {spec} | " + " | ".join(f"{c['recall']:.3f} (n={c['visible']})" if c else "–" for c in cells) + " |")
    return "\n".join(lines) + "\n"


def plot_size(res: dict, path: Path) -> bool:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return False
    names = [n for n, _, _ in SIZE_BINS]
    fig, ax = plt.subplots(figsize=(7, 4))
    width = 0.8 / max(1, len(res))
    for i, (spec, m) in enumerate(res.items()):
        vals = [m["recall_by_size"].get(n, {}).get("recall", 0.0) for n in names]
        ax.bar(np.arange(len(names)) + i * width, vals, width, label=spec)
    ax.set_xticks(np.arange(len(names)) + width * (len(res) - 1) / 2)
    ax.set_xticklabels(names)
    ax.set_ylim(0, 1)
    ax.set_ylabel("Recall")
    ax.set_xlabel("Labelled ball diameter")
    ax.set_title("Ball recall by size")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return True


def write_gallery(clips: List[Clip], preds, spec: str, tol: float, out: Path, per_kind: int = 12) -> Dict[str, int]:
    """Crops of misses and false positives for the failure gallery (GT green, prediction red)."""
    import cv2

    counts = {"miss": 0, "false_positive": 0}
    for clip in clips:
        pc = preds[clip.name][spec]
        for g in clip.gt:
            balls = pc.get(g.frame)
            if balls is None:
                continue
            r = score_frame(g, balls, tol)
            kind = "miss" if r["fn"] else "false_positive" if r["fp"] else None
            if kind is None or counts[kind] >= per_kind:
                continue
            img = clip.read(g.frame)
            if img is None:
                continue
            top = balls[0] if balls else None
            cx, cy = (g.u, g.v) if g.visible else (top.u, top.v)
            h, w = img.shape[:2]
            x0, y0 = int(max(0, min(w - 320, cx - 160))), int(max(0, min(h - 240, cy - 120)))
            crop = img[y0:y0 + 240, x0:x0 + 320].copy()
            if g.visible:
                cv2.circle(crop, (int(g.u - x0), int(g.v - y0)), max(6, int((g.diameter or 8) / 2) + 4), (0, 200, 0), 1)
            if top is not None:
                cv2.circle(crop, (int(top.u - x0), int(top.v - y0)), max(5, int(top.r) + 3), (0, 0, 255), 1)
            crop = cv2.resize(crop, (640, 480), interpolation=cv2.INTER_NEAREST)
            tag = f"{_bin(g.diameter, SIZE_BINS)}_{_bin(g.speed, SPEED_BINS)}_{clip.condition}".replace(" ", "").replace("/", "")
            d = out / kind
            d.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(d / f"{clip.name}_{g.frame:06d}_{tag}.jpg"), crop)
            counts[kind] += 1
    return counts


def synthetic_f1() -> Optional[float]:
    """The synthetic-rally ball F1 reported in results/eval (5 px tolerance there)."""
    p = ROOT / "results" / "eval" / "evaluation_metrics.json"
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    for block in (data.get("final_CLEAR"), data):
        if isinstance(block, dict) and isinstance(block.get("ball_f1_5px"), (int, float)):
            return float(block["ball_f1_5px"])
    return None


def _slug(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in s)[:60] or "clip"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--labels", type=Path, action="append", required=True, help="CVAT XML or CSV per clip (repeat)")
    ap.add_argument("--frames", type=Path, action="append", help="frames folder per --labels")
    ap.add_argument("--video", type=Path, action="append", help="source video per --labels (better motion context)")
    ap.add_argument("--condition", action="append", help="day / night (or any tag) per --labels")
    ap.add_argument("--calibration", type=Path, action="append", help="calibration JSON per --labels, for near/far")
    ap.add_argument("--skip-empty", action="store_true", help="CVAT images without a ball were not labelled, not empty")
    ap.add_argument("--variants", default=DEFAULT_VARIANTS)
    ap.add_argument("--weights", default="yolov8n.pt")
    ap.add_argument("--yolo-conf", type=float, default=0.20, help="the pipeline's ball_conf_thresh")
    ap.add_argument("--tiles", type=int, default=2)
    ap.add_argument("--tol", type=float, default=10.0, help="hit distance in pixels")
    ap.add_argument("--device", default=None)
    ap.add_argument("--bootstrap", type=int, default=1000)
    ap.add_argument("--gallery", default="hybrid@640", help="variant whose failures go in the gallery ('' = none)")
    ap.add_argument("--out", type=Path, default=ROOT / "results" / "eval" / "real" / "ball")
    a = ap.parse_args(argv)

    n = len(a.labels)
    for opt in ("frames", "video", "condition", "calibration"):
        vals = getattr(a, opt)
        if vals and len(vals) != n:
            ap.error(f"give one --{opt} per --labels")
    if not a.frames and not a.video:
        ap.error("give --frames or --video for each --labels")
    variants = [v.strip() for v in a.variants.split(",") if v.strip()]
    for v in variants:
        try:
            parse_variant(v)
        except ValueError as exc:
            ap.error(str(exc))
    a.out.mkdir(parents=True, exist_ok=True)

    from src.calibration.homography import CourtCalibrator

    clips: List[Clip] = []
    for i, lp in enumerate(a.labels):
        gt = load_labels(lp, a.skip_empty)
        if not gt:
            print(f"{lp}: no labelled frames, skipped", file=sys.stderr)
            continue
        add_speeds(gt)
        if a.video:
            read, context = video_source(a.video[i])
        else:
            read, context = folder_source(a.frames[i], gt)
        cal = None
        if a.calibration:
            raw = json.loads(Path(a.calibration[i]).read_text())
            anchors = raw.get("anchors_px") or {}
            if len(anchors) >= 4:
                cal = CourtCalibrator(anchors_px={k: (float(u), float(v)) for k, (u, v) in anchors.items()})
        first = next((read(g.frame) for g in gt), None)
        assign_halves(gt, first.shape[0] if first is not None else 1080, cal)
        name = _slug(lp.stem)
        if any(c.name == name for c in clips):
            name = f"{name}_{i + 1}"
        clips.append(Clip(name=name, condition=(a.condition[i] if a.condition else "all"), gt=gt, read=read,
                          context=context, calibrator=cal))
    if not clips:
        print("No labelled clips.", file=sys.stderr)
        return 1

    dets = Detectors(a.weights, a.yolo_conf, a.device, a.tiles)
    preds = {}
    for clip in clips:
        print(f"{clip.name}: {len(clip.gt)} labelled frames ({sum(g.visible for g in clip.gt)} with a visible ball)", flush=True)
        preds[clip.name] = run_variants(clip, variants, dets)
        dump = {spec: {str(f): [b.__dict__ for b in bs] for f, bs in p.items()} for spec, p in preds[clip.name].items()}
        (a.out / f"pred_{clip.name}.json").write_text(json.dumps(dump))

    res = evaluate(clips, preds, variants, a.tol, a.bootstrap)
    syn = synthetic_f1()
    report = {
        "metrics": res,
        "config": {"variants": variants, "weights": a.weights, "yolo_conf": a.yolo_conf, "tiles": a.tiles, "tol_px": a.tol,
                   "context": "video" if a.video else "frames folder",
                   "clips": {c.name: {"condition": c.condition, "frames": len(c.gt), "visible": sum(g.visible for g in c.gt),
                                      "with_diameter": sum(1 for g in c.gt if g.visible and g.diameter),
                                      "notes": sorted(set(c.notes))[:20]} for c in clips}},
        "synthetic_f1": syn,
    }
    if a.gallery and a.gallery in variants:
        report["gallery"] = write_gallery(clips, preds, a.gallery, a.tol, a.out / "gallery")
    if plot_size(res, a.out / "recall_by_size.png"):
        report["figure"] = str(a.out / "recall_by_size.png")
    (a.out / "metrics.json").write_text(json.dumps(report, indent=1))
    md = table_md(res, syn)
    (a.out / "table.md").write_text(md)
    print(md)
    print(f"Wrote {a.out / 'metrics.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
