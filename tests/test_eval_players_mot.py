"""Player MOT evaluation (scripts/eval_players_mot.py) on synthetic tracks."""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("motmetrics")

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("eval_players_mot", ROOT / "scripts" / "eval_players_mot.py")
mot = importlib.util.module_from_spec(spec)
sys.modules["eval_players_mot"] = mot  # dataclasses look the module up
spec.loader.exec_module(mot)

FRAMES = list(range(0, 120, 2))


def _gt_box(pid, idx):
    if pid == 1:  # near player, bottom of a 1080p frame, moving right
        x = 600 + 3 * idx
        return (x, 700.0, x + 120.0, 1000.0)
    x = 900 - 2 * idx  # far player, top half, moving left
    return (x, 250.0, x + 60.0, 400.0)


def _labels_zip(tmp_path):
    rows = []
    for idx in FRAMES:
        for pid in (1, 2):
            x1, y1, x2, y2 = _gt_box(pid, idx)
            rows.append(f"{idx + 1},{pid},{x1:.1f},{y1:.1f},{x2 - x1:.1f},{y2 - y1:.1f},1,1,1")
    manifest = {"name": "synthetic", "fps": 30.0, "step": 2, "width": 1920, "height": 1080,
                "frames": FRAMES, "done_frames": FRAMES}
    z = tmp_path / "labels.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("gt.txt", "\n".join(rows) + "\n")
        zf.writestr("calibration.json", "{}")
    return z


def _dets(spectator=True):
    out = {}
    for idx in FRAMES:
        rows = [[*_gt_box(1, idx), 0.9], [*_gt_box(2, idx), 0.8]]
        if spectator:  # someone standing still at the side of the near half
            rows.append([50.0, 600.0, 150.0, 900.0, 0.7])
        out[idx] = np.array(rows)
    return out


def test_parse_gt_is_zero_based(tmp_path):
    clip = mot.load_clip(_labels_zip(tmp_path))
    assert clip.frames == FRAMES and clip.done == FRAMES
    assert clip.gt[0][0] == (1, _gt_box(1, 0))
    assert clip.read_frame is None  # no frames/ in this ZIP


def test_perfect_hypothesis_scores_one(tmp_path):
    clip = mot.load_clip(_labels_zip(tmp_path))
    acc = mot.accumulate(clip.gt, clip.gt, clip.done)
    m = mot.summarise({"c": acc})["c"]
    assert m["mota"] == 1.0 and m["idf1"] == 1.0 and m["num_switches"] == 0


def test_trackers_on_same_detections(tmp_path):
    clip = mot.load_clip(_labels_zip(tmp_path))
    clip.img_h = 1080
    names = ["iou", "clear"] + (["bytetrack"] if mot.bytetrack_available() is None else [])
    res = mot.evaluate([clip], {clip.name: _dets()}, names, {clip.name: None}, tmp_path)
    m = {t: res["metrics"][t]["synthetic"] for t in names}
    # The spectator is a false positive for the IoU baseline every frame; CLEAR keeps one per half.
    assert m["iou"]["num_false_positives"] == len(FRAMES)
    assert m["clear"]["num_false_positives"] < m["iou"]["num_false_positives"]
    assert m["clear"]["recall"] > 0.9 and m["clear"]["num_switches"] == 0
    assert set(res["recall_by_gt_id"]["clear"]["synthetic"]) == {"1", "2"}
    assert (tmp_path / "hyp_clear_synthetic.txt").exists()
    if "bytetrack" in names:
        assert m["bytetrack"]["recall"] > 0.9


def test_main_uses_cached_detections(tmp_path):
    z = _labels_zip(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    mot.save_dets(out / "dets_synthetic_yolov8n_640.npz", _dets(spectator=False))
    assert mot.main(["--labels", str(z), "--out", str(out), "--trackers", "iou,clear"]) == 0
    res = json.loads((out / "metrics.json").read_text())
    assert res["metrics"]["iou"]["synthetic"]["mota"] == 1.0
    assert "| clear | synthetic |" in (out / "table.md").read_text()
