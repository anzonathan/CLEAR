#!/usr/bin/env python3
"""Evaluate swing detection and forehand / backhand / overhead classification.

Predictions come from a pipeline run (``strokes.json``), or are re-computed from the saved
keypoints (``pose_keypoints.npz``) so thresholds can be tuned without re-running pose.

Labels file (hand-labelled, one entry per swing):

    {"fps": 60, "strokes": [{"frame": 1234, "player": 1, "type": "forehand"}, ...]}

``player`` is 1 (near) or 2 (far); ``type`` is forehand, backhand or overhead.

Usage:
    python scripts/eval_strokes.py --run results/clip1 --labels data/labels/strokes_clip1.json
    python scripts/eval_strokes.py --run results/clip1 --labels ... --from-keypoints --speed-thresh 5
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.strokes.stroke_detector import StrokeDetector  # noqa: E402

TYPES = ["forehand", "backhand", "overhead"]


def match(preds: List[dict], gts: List[dict], tol_frames: int) -> List[tuple]:
    """Greedy one-to-one matching by frame distance, same player only. Returns (pred_i, gt_i) pairs."""
    pairs = []
    for pi, p in enumerate(preds):
        for gi, g in enumerate(gts):
            if p["player_id"] == g["player"]:
                d = abs(p["frame"] - g["frame"])
                if d <= tol_frames:
                    pairs.append((d, pi, gi))
    pairs.sort()
    used_p, used_g, out = set(), set(), []
    for _, pi, gi in pairs:
        if pi not in used_p and gi not in used_g:
            used_p.add(pi)
            used_g.add(gi)
            out.append((pi, gi))
    return out


def scores(preds: List[dict], gts: List[dict], tol_frames: int) -> Dict[str, object]:
    m = match(preds, gts, tol_frames)
    tp = len(m)
    prec = tp / len(preds) if preds else 0.0
    rec = tp / len(gts) if gts else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    conf = {g: {p: 0 for p in TYPES} for g in TYPES}
    correct = 0
    for pi, gi in m:
        gt_t, pr_t = gts[gi]["type"], preds[pi]["stroke"]
        if gt_t in conf and pr_t in conf[gt_t]:
            conf[gt_t][pr_t] += 1
        correct += gt_t == pr_t
    return {
        "n_pred": len(preds),
        "n_gt": len(gts),
        "matched": tp,
        "precision": round(prec, 3),
        "recall": round(rec, 3),
        "f1": round(f1, 3),
        "type_accuracy": round(correct / tp, 3) if tp else None,
        "confusion_gt_rows_pred_cols": conf,
        "_matched_correct": [gts[gi]["type"] == preds[pi]["stroke"] for pi, gi in m],
    }


def bootstrap(preds: List[dict], gts: List[dict], tol_frames: int, n: int = 1000, seed: int = 0) -> Dict[str, list]:
    """95% CIs by resampling time blocks of 10 s (swings close in time are not independent)."""
    if not gts:
        return {}
    rng = np.random.default_rng(seed)
    block = 600
    blocks = sorted({g["frame"] // block for g in gts} | {p["frame"] // block for p in preds})
    f1s, accs = [], []
    for _ in range(n):
        pick = rng.choice(blocks, size=len(blocks), replace=True)
        bp, bg = [], []
        for rep, b in enumerate(pick):
            off = rep * block * 10_000  # keep resampled copies of a block from matching each other
            bp += [{**p, "frame": p["frame"] + off} for p in preds if p["frame"] // block == b]
            bg += [{**g, "frame": g["frame"] + off} for g in gts if g["frame"] // block == b]
        s = scores(bp, bg, tol_frames)
        f1s.append(s["f1"])
        if s["type_accuracy"] is not None:
            accs.append(s["type_accuracy"])
    ci = lambda v: [round(float(np.percentile(v, 2.5)), 3), round(float(np.percentile(v, 97.5)), 3)] if v else None
    return {"f1_ci95": ci(f1s), "type_accuracy_ci95": ci(accs)}


def evaluate(preds: List[dict], gts: List[dict], fps: float, tol_s: float) -> Dict[str, object]:
    tol = max(1, int(round(tol_s * fps)))
    out: Dict[str, object] = {"tolerance_s": tol_s}
    for name, pid in (("all", None), ("near_p1", 1), ("far_p2", 2)):
        p = [x for x in preds if pid is None or x["player_id"] == pid]
        g = [x for x in gts if pid is None or x["player"] == pid]
        s = scores(p, g, tol)
        s.pop("_matched_correct")
        s.update(bootstrap(p, g, tol))
        out[name] = s
    return out


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", required=True, help="Pipeline output dir (strokes.json / pose_keypoints.npz)")
    ap.add_argument("--labels", required=True)
    ap.add_argument("--out", default=None, help="Output JSON (default results/eval/real/strokes_<run>.json)")
    ap.add_argument("--tol-s", type=float, default=0.25, help="Max time offset for a match")
    ap.add_argument("--from-keypoints", action="store_true", help="Re-detect from pose_keypoints.npz")
    ap.add_argument("--speed-thresh", type=float, default=6.0)
    ap.add_argument("--min-gap-s", type=float, default=0.8)
    ap.add_argument("--takeback-s", type=float, default=0.4)
    ap.add_argument("--handedness", default="", help='e.g. "1=right,2=left" (default right)')
    args = ap.parse_args(argv)

    run = Path(args.run)
    labels = json.loads(Path(args.labels).read_text())
    gts = labels["strokes"]
    hand = {int(k): v for k, v in (kv.split("=") for kv in args.handedness.split(",") if kv)}

    if args.from_keypoints:
        det = StrokeDetector.load(run / "pose_keypoints.npz", handedness=hand,
                                  speed_thresh=args.speed_thresh, min_gap_s=args.min_gap_s,
                                  takeback_s=args.takeback_s)
        preds = [s.to_dict() for s in det.detect()]
        fps = det.fps
    else:
        preds = json.loads((run / "strokes.json").read_text())
        fps = float(json.loads((run / "summary.json").read_text()).get("fps", labels.get("fps", 60)))

    report = evaluate(preds, gts, fps, args.tol_s)
    report["params"] = {k: v for k, v in vars(args).items() if k not in ("run", "labels", "out")}
    report["run"] = str(run)
    out = Path(args.out) if args.out else ROOT / "results" / "eval" / "real" / f"strokes_{run.name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2))
    for k in ("all", "near_p1", "far_p2"):
        r = report[k]
        print(f"{k:8s} P={r['precision']:.2f} R={r['recall']:.2f} F1={r['f1']:.2f} "
              f"CI={r.get('f1_ci95')} type_acc={r['type_accuracy']} (gt={r['n_gt']}, pred={r['n_pred']})")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
