import json

import cv2
import numpy as np

from src.capture.recorder import RecordingSession


def test_pause_drops_frames_and_resume_writes_into_same_file(tmp_path):
    session = RecordingSession("rec_t", "test", tmp_path, fps=10)
    rec = session.add_camera("cam1")
    frame = np.zeros((120, 160, 3), dtype=np.uint8)

    for _ in range(5):
        rec.write(frame, frame)
    session.set_paused(True)
    for _ in range(7):
        rec.write(frame, frame)  # dropped
    session.set_paused(False)
    for _ in range(3):
        rec.write(frame, frame)

    assert rec.frame_count == 8
    meta = session.finalize()
    assert json.loads((tmp_path / "recordings" / "rec_t" / "meta.json").read_text())["cameras"][0]["frames"] == 8
    cap = cv2.VideoCapture(str(rec.raw_path))
    assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == 8
    cap.release()
    assert meta["cameras"][0]["camera_id"] == "cam1"


def test_pause_applies_to_cameras_added_before_it(tmp_path):
    session = RecordingSession("rec_u", "test", tmp_path, fps=10)
    a, b = session.add_camera("a"), session.add_camera("b")
    session.set_paused(True)
    assert a.paused and b.paused and session.paused


def test_frame_timestamps_show_pause_gap_and_drift(tmp_path):
    from src.capture.recorder import read_frame_times

    session = RecordingSession("rec_ts", "test", tmp_path, fps=10)
    rec = session.add_camera("cam1")
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    t0 = 1_800_000_000.0
    for i in range(10):  # 10 frames at a real 8 fps, written as 10 fps video
        rec.write(frame, frame, t=t0 + i / 8)
    session.set_paused(True)
    rec.write(frame, frame, t=t0 + 5)  # dropped while paused: no timestamp either
    session.set_paused(False)
    for i in range(5):
        rec.write(frame, frame, t=t0 + 30 + i / 8)

    cam = session.finalize()["cameras"][0]
    assert read_frame_times(rec.times_path)[:2] == [t0, t0 + 0.125]
    assert len(read_frame_times(rec.times_path)) == 15
    assert {"name": "timestamps", "filename": "cam1_frames.csv", "bytes": rec.times_path.stat().st_size} in cam["files"]
    assert cam["first_frame_at"].startswith("2027-01-15")
    assert cam["gap_count"] == 1 and cam["gaps"][0]["after_frame"] == 9
    assert cam["measured_fps"] == 8.0
    assert cam["video_minus_wall_s"] == -0.325  # 13 steps: 1.3 s as 10 fps video, 1.625 s of wall time
