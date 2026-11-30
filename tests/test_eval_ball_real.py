"""Ball evaluation on real labels (scripts/eval_ball_real.py), with synthetic clay frames."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("eval_ball_real", ROOT / "scripts" / "eval_ball_real.py")
ev = importlib.util.module_from_spec(spec)
sys.modules["eval_ball_real"] = ev
spec.loader.exec_module(ev)

CLAY = (60, 90, 190)  # BGR orange-brown
BALL = (40, 230, 220)  # BGR optic yellow
FRAMES = list(range(10, 40, 2))


def ball_at(idx):
    """A big ball moving right on the near half, a tiny one on the far half from frame 30."""
    return (200 + 12 * (idx - 10), 300) if idx < 30 else (400, 60)


def write_frames(folder: Path):
    folder.mkdir(parents=True)
    for idx in range(0, 40):
        img = np.full((360, 640, 3), CLAY, np.uint8)
        u, v = ball_at(idx)
        if idx < 30:
            cv2.circle(img, (u, v), 6, BALL, -1)
        else:  # far and blurred into the clay: labelled, but too faint for the colour mask
            cv2.circle(img, (u, v), 1, (55, 110, 185), -1)
        cv2.imwrite(str(folder / f"{idx:06d}.png"), img)


def write_csv(path: Path):
    rows = ["frame,u,v,diameter,visible"]
    for idx in FRAMES:
        u, v = ball_at(idx)
        rows.append(f"{idx},{u},{v},{12 if idx < 30 else 3},1")
    rows.append("38,,,,0")  # no ball labelled: any detection is a false positive
    path.write_text("\n".join(rows) + "\n")


def test_cvat_parser_points_boxes_and_empty(tmp_path):
    xml = tmp_path / "t.xml"
    xml.write_text("""<annotations>
      <image id="0" name="frame_000010.png" width="640" height="360">
        <points label="ball" points="210.5,300.0" occluded="0"><attribute name="diameter">6</attribute></points>
      </image>
      <image id="1" name="frame_000012.png" width="640" height="360">
        <box label="ball" xtl="10" ytl="20" xbr="18" ybr="26"><attribute name="half">far</attribute></box>
      </image>
      <image id="2" name="frame_000014.png" width="640" height="360"></image>
      <image id="3" name="frame_000016.png" width="640" height="360">
        <box label="player" xtl="0" ytl="0" xbr="50" ybr="90"/>
      </image>
    </annotations>""")
    gt = ev.parse_cvat(xml)
    assert [(g.frame, g.visible) for g in gt] == [(10, True), (12, True), (14, False), (16, False)]
    assert (gt[0].u, gt[0].diameter) == (210.5, 6.0)
    assert (gt[1].u, gt[1].v, gt[1].diameter, gt[1].half) == (14.0, 23.0, 7.0, "far")
    assert [g.frame for g in ev.parse_cvat(xml, skip_empty=True)] == [10, 12]


def test_scoring_uses_top_ball():
    g = ev.GT(frame=1, visible=True, u=100, v=100)
    near, far = ev.Ball(104, 100, 3, 0.4, "hsv"), ev.Ball(300, 50, 3, 0.9, "yolo")
    assert ev.score_frame(g, [far, near], 10) == {"tp": 0, "fp": 1, "fn": 1, "visible": 1, "any_hit": 1, "candidates": 2}
    assert ev.score_frame(g, [near], 10)["tp"] == 1
    none = ev.GT(frame=2, visible=False)
    assert ev.score_frame(none, [], 10) == {"tp": 0, "fp": 0, "fn": 0, "visible": 0, "any_hit": 0, "candidates": 0}


def test_classical_variant_end_to_end(tmp_path):
    write_frames(tmp_path / "frames")
    write_csv(tmp_path / "clip.csv")
    out = tmp_path / "out"
    rc = ev.main(["--labels", str(tmp_path / "clip.csv"), "--frames", str(tmp_path / "frames"), "--condition", "day",
                  "--variants", "classical", "--gallery", "classical", "--bootstrap", "50", "--out", str(out)])
    assert rc == 0
    m = json.loads((out / "metrics.json").read_text())["metrics"]["classical"]
    size = m["recall_by_size"]
    assert size[">8 px"]["recall"] == 1.0 and size[">8 px"]["visible"] == 10
    assert size["<4 px"]["recall"] == 0.0
    assert m["recall_by_half"]["near"]["recall"] == 1.0 and m["recall_by_half"]["far"]["recall"] == 0.0
    assert m["recall_by_speed"]["medium 5-15 px/f"]["visible"] >= 9  # 12 px per frame
    assert m["overall"]["recall"] == round(10 / 15, 4)
    assert m["by_condition"]["day"]["frames"] == 16
    assert (out / "gallery" / "miss").is_dir()
    assert "| classical |" in (out / "table.md").read_text()
