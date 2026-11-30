"""Swing detection and forehand / backhand / overhead classification on synthetic skeletons."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from src.strokes.stroke_detector import (
    L_HIP, L_SH, L_WR, NOSE, R_HIP, R_SH, R_WR, StrokeDetector, stroke_summary,
)

FPS = 60.0
L = 100.0  # torso length in px


def skeleton(hip=(500.0, 600.0), hit=(0.5, -0.3), other=(-0.5, -0.3), scale=1.0):
    """COCO-17 keypoints (x, y, conf). Wrist offsets are in torso lengths from the hip centre."""
    s = L * scale
    hx, hy = hip
    k = np.zeros((17, 3))
    k[:, 2] = 0.9
    k[:, 0], k[:, 1] = hx, hy - 0.5 * s
    k[NOSE, :2] = (hx, hy - 1.4 * s)
    k[L_SH, :2] = (hx - 0.4 * s, hy - s)
    k[R_SH, :2] = (hx + 0.4 * s, hy - s)
    k[L_HIP, :2] = (hx - 0.3 * s, hy)
    k[R_HIP, :2] = (hx + 0.3 * s, hy)
    k[R_WR, :2] = (hx + hit[0] * s, hy + hit[1] * s)
    k[L_WR, :2] = (hx + other[0] * s, hy + other[1] * s)
    return k


def swing_path(side: float, overhead: bool = False):
    """Hitting-wrist offsets for one swing: rest, slow take-back, fast forward swing, follow-through."""
    rest = [(0.5 * side, -0.3)] * 20
    if overhead:
        back = list(zip(np.linspace(0.5, 0.3, 30), np.linspace(-0.3, -2.0, 30)))
        fwd = list(zip(np.linspace(0.3, 0.2, 9), np.linspace(-2.0, 0.0, 9)))
    else:
        back = list(zip(np.linspace(0.5 * side, 1.0 * side, 30), np.full(30, -0.5)))
        fwd = list(zip(np.linspace(1.0 * side, -0.6 * side, 9), np.full(9, -0.5)))
    follow = [fwd[-1]] * 30
    return rest + back + fwd + follow


def feed(det, pid, half, path, start=0, hip=(500.0, 600.0), xy=None):
    for i, w in enumerate(path):
        det.add(pid, start + i, skeleton(hip=hip, hit=w), half, xy)


def test_near_forehand_and_backhand():
    det = StrokeDetector(fps=FPS)
    feed(det, 1, "near", swing_path(+1.0), start=0)  # dominant (right) side = image right
    feed(det, 1, "near", swing_path(-1.0), start=200)
    strokes = det.detect()
    assert [s.stroke for s in strokes] == ["forehand", "backhand"]
    assert all(s.confidence > 0.5 for s in strokes)


def test_far_player_is_mirrored():
    det = StrokeDetector(fps=FPS)
    feed(det, 2, "far", swing_path(-1.0), start=0)  # far player faces camera: right = image left
    strokes = det.detect()
    assert len(strokes) == 1 and strokes[0].stroke == "forehand"


def test_left_handed():
    det = StrokeDetector(fps=FPS, handedness={1: "left"})
    feed(det, 1, "near", swing_path(+1.0))
    assert det.detect()[0].stroke == "backhand"


def test_overhead():
    det = StrokeDetector(fps=FPS)
    feed(det, 1, "near", swing_path(+1.0, overhead=True))
    strokes = det.detect()
    assert len(strokes) == 1 and strokes[0].stroke == "overhead"


def test_running_is_not_a_swing():
    det = StrokeDetector(fps=FPS)
    for i in range(120):
        det.add(1, i, skeleton(hip=(300.0 + 15.0 * i, 600.0)), "near")  # 9 torso lengths/s
    assert det.detect() == []


def test_missing_keypoints_do_not_crash():
    det = StrokeDetector(fps=FPS)
    path = swing_path(+1.0)
    for i, w in enumerate(path):
        det.add(1, i, None if i % 7 == 0 else skeleton(hit=w), "near")
    strokes = det.detect()
    assert len(strokes) == 1 and strokes[0].stroke == "forehand"


def test_run_around_forehand_and_summary():
    det = StrokeDetector(fps=FPS)
    # near right-hander, forehand from the backhand (-x) side of the court
    feed(det, 1, "near", swing_path(+1.0), xy=(2.0, 23.0))
    strokes = det.detect()
    assert strokes[0].run_around_forehand is True
    summ = stroke_summary(strokes)[1]
    assert summ["forehand"] == 1 and summ["run_around_forehand"] == 1 and summ["forehand_pct"] == 100.0


def test_save_load_roundtrip(tmp_path):
    det = StrokeDetector(fps=FPS)
    feed(det, 1, "near", swing_path(-1.0), xy=(6.0, 23.0))
    det.save(tmp_path / "k.npz")
    again = StrokeDetector.load(tmp_path / "k.npz")
    assert [s.to_dict() for s in again.detect()] == [s.to_dict() for s in det.detect()]


def test_eval_script(tmp_path):
    from scripts.eval_strokes import evaluate

    preds = [{"player_id": 1, "frame": 100, "stroke": "forehand"},
             {"player_id": 1, "frame": 400, "stroke": "forehand"},
             {"player_id": 2, "frame": 700, "stroke": "backhand"}]
    gts = [{"player": 1, "frame": 105, "type": "forehand"},
           {"player": 1, "frame": 402, "type": "backhand"},
           {"player": 2, "frame": 1500, "type": "backhand"}]
    r = evaluate(preds, gts, FPS, 0.25)
    assert r["all"]["matched"] == 2
    assert r["all"]["type_accuracy"] == 0.5
    assert r["all"]["confusion_gt_rows_pred_cols"]["backhand"]["forehand"] == 1
    assert r["far_p2"]["recall"] == 0.0


def test_pipeline_reports_strokes(tmp_path, monkeypatch):
    video = Path("data/demo/ucu_clay_rally.mp4")
    if not video.exists():
        pytest.skip("demo video missing")
    import src.strokes.pose as pose
    from src.pipeline import ClearPipeline

    class FakePose:
        def estimate(self, frame, bboxes):
            return {pid: skeleton(hip=((b[0] + b[2]) / 2, b[3])) for pid, b in bboxes.items()}

    monkeypatch.setattr(pose, "load_pose_estimator", lambda device="cpu": FakePose())
    report = ClearPipeline().run_video(video, tmp_path, max_frames=40)
    assert report["strokes"]["enabled"] is True
    assert (tmp_path / "pose_keypoints.npz").exists()
    assert isinstance(json.loads((tmp_path / "strokes.json").read_text()), list)
