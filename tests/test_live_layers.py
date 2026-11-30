"""Live player layers: online stroke detection and the camera runtime's player overlay."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from src.detect.detector import FrameDetections, PlayerDetection
from src.strokes.live import LiveStrokes
from tests.test_strokes import skeleton, swing_path

FPS = 60.0


def test_live_strokes_reports_each_swing_once():
    live = LiveStrokes(fps=FPS, every_n=1)
    found = []
    path = swing_path(+1.0) + swing_path(-1.0)
    for i, w in enumerate(path):
        live.add(1, i, skeleton(hit=w), "near")
        found += live.poll(i)
    assert [s.stroke for s in found] == ["forehand", "backhand"]
    assert len({s.frame for s in found}) == 2


def test_runtime_draws_tracked_players_and_pose(tmp_path: Path, monkeypatch):
    from src.capture import manager as mgr

    cam = {"id": "c1", "name": "End A", "source": "browser",
           "overlays": {"tracked": True, "stats": True, "pose": True, "strokes": True, "person": True},
           "detector": {"ball": 0.2, "person": 0.35, "racket": 0.25}}
    rt = mgr.FieldCameraRuntime(cam, tmp_path)

    class FakePose:
        def estimate(self, frame, bboxes):
            return {pid: skeleton(hip=((b[0] + b[2]) / 2, b[3] - 40)) for pid, b in bboxes.items()}

    import src.strokes.pose as pose
    monkeypatch.setattr(pose, "load_pose_estimator", lambda device="cpu": FakePose())
    frame = np.zeros((480, 640, 3), np.uint8)
    for i in range(5):
        dets = FrameDetections(frame_idx=i, players=[
            PlayerDetection(bbox=(300, 300, 360, 460), conf=0.9, foot_uv=(330, 460), court_half="near"),
            PlayerDetection(bbox=(310, 60, 330, 110), conf=0.8, foot_uv=(320, 110), court_half="far"),
            PlayerDetection(bbox=(20, 200, 50, 260), conf=0.6, foot_uv=(35, 260), court_half="near"),
        ])
        rt._update_players(frame, dets, cam, None)
        rt.frame_index += 1
        out = rt._render(frame, dets, cam, None)
    assert set(rt.players) == {1, 2}
    assert set(rt.keypoints) == {1, 2}
    assert out.any() and not np.array_equal(out, frame)
    stats = rt.stats()
    assert set(stats["players"]) == {"1", "2"} and stats["pose"] == "on"


def test_runtime_skips_pose_when_layers_off(tmp_path: Path):
    from src.capture import manager as mgr

    cam = {"id": "c1", "name": "End A", "source": "browser", "overlays": {"pose": False, "strokes": False},
           "detector": {"ball": 0.2, "person": 0.35, "racket": 0.25}}
    rt = mgr.FieldCameraRuntime(cam, tmp_path)
    dets = FrameDetections(frame_idx=0, players=[
        PlayerDetection(bbox=(300, 300, 360, 460), conf=0.9, foot_uv=(330, 460), court_half="near")])
    rt._update_players(np.zeros((480, 640, 3), np.uint8), dets, cam, None)
    assert rt.pose is None and rt.keypoints == {} and set(rt.players) == {1}


def test_registry_defaults_and_updates_new_layers(tmp_path: Path):
    from src.capture.registry import CameraRegistry

    reg = CameraRegistry(tmp_path)
    cam = reg.create("End A", "browser")
    ov = cam["overlays"]
    assert (ov["tracked"], ov["stats"], ov["pose"], ov["strokes"]) == (True, True, False, False)
    upd = reg.update(cam["id"], overlays={"pose": True})
    assert upd["overlays"]["pose"] is True and upd["overlays"]["tracked"] is True
