"""Re-analysis of exported runs with new settings (src.reanalysis)."""

from __future__ import annotations

import csv
import io
import json
import zipfile

import numpy as np
import pytest

from src import reanalysis as ra
from src.analysis_export import add_run
from src.strokes.stroke_detector import StrokeDetector

from tests.test_strokes import feed, swing_path

FPS = 60.0


def _run_dir(path, speeds_mps, swings):
    """A fake pipeline run: summary.json, tracks.csv (P1 runs along x), pose_keypoints.npz."""
    path.mkdir(parents=True)
    (path / "summary.json").write_text(json.dumps({"fps": FPS, "total_frames": len(speeds_mps)}))
    x = 1.0
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["frame_idx", "t_s", "p1_x_m", "p1_y_m", "p2_x_m", "p2_y_m"])
    w.writeheader()
    for i, v in enumerate(speeds_mps):
        w.writerow({"frame_idx": i, "t_s": i / FPS, "p1_x_m": round(x, 4), "p1_y_m": 23.0, "p2_x_m": "", "p2_y_m": ""})
        x += v / FPS
    (path / "tracks.csv").write_text(buf.getvalue())
    det = StrokeDetector(fps=FPS)
    for start, side in swings:
        feed(det, 1, "near", swing_path(side), start=start, xy=(5.0, 23.0))
    det.save(path / "pose_keypoints.npz")
    return path


@pytest.fixture
def export_zip(tmp_path):
    a = _run_dir(tmp_path / "a", [3.0] * 300 + [0.0] * 300, [(0, +1.0), (200, -1.0)])
    b = _run_dir(tmp_path / "b", [2.5] * 600, [(0, +1.0)])
    z = tmp_path / "export.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for name, d in (("clipA", a), ("clipB", b)):
            add_run(zf, d, f"clips/{name}/analysis", {"label": f"Clip {name}", "game_id": "g1", "end": "end_a"})
            zf.writestr(f"clips/{name}/meta.json", json.dumps({"label": f"Clip {name}"}))
    return z


def test_export_includes_pose_files(export_zip):
    names = zipfile.ZipFile(export_zip).namelist()
    assert "clips/clipA/analysis/pose_keypoints.npz" in names
    runs = ra.list_runs(export_zip)
    assert [r.run_id for r in runs] == ["clipA", "clipB"]
    assert all(ra.describe_run(r)["has_keypoints"] and ra.describe_run(r)["has_tracks"] for r in runs)


def test_default_settings_give_no_change(export_zip):
    res = ra.analyse_dataset(ra.list_runs(export_zip), None)
    assert res["counts"] == {"runs": 2, "failed": 0, "with_tracks": 2, "with_keypoints": 2}
    assert res["changed"] == {}
    assert all(r["delta"] in (0, 0.0, None) for run in res["runs"] for r in run["comparison"])


def test_new_settings_change_results(export_zip):
    runs = ra.select(ra.list_runs(export_zip), ["clipA"])
    # 3 m/s = 10.8 km/h: not a sprint at 12 km/h, a sprint at 10 km/h
    s = ra.with_settings(ra.default_settings(), movement={"sprint_kmh": 10.0}, strokes={"speed_thresh": 50 - 21})
    res = ra.analyse_dataset(runs, s)
    run = res["runs"][0]
    assert run["default"]["players"]["1"]["sprint_count"] == 0
    assert run["new"]["players"]["1"]["sprint_count"] == 1
    assert run["default"]["strokes"]["count"] == 2
    assert run["new"]["strokes"]["count"] == 0  # threshold too high to find the swings
    assert res["changed"] == {"movement": {"sprint_kmh": 10.0}, "strokes": {"speed_thresh": 29.0}}
    tot = {(r["player"], r["metric"]): r for r in res["totals"]}
    assert tot[("1", "strokes")]["default"] == 2 and tot[("1", "strokes")]["new"] == 0


def test_handedness_flips_strokes(export_zip):
    runs = ra.select(ra.list_runs(export_zip), ["clipB"])
    res = ra.analyse_dataset(runs, {"handedness": {"1": "left"}})
    st = {r["metric"]: r for r in res["runs"][0]["comparison"] if r["group"] == "strokes" and r["player"] == "1"}
    assert st["forehand"]["default"] == 1 and st["forehand"]["new"] == 0
    assert st["backhand"]["new"] == 1


def test_bad_settings_rejected():
    with pytest.raises(ra.SettingsError):
        ra.clean_settings({"movement": {"sprint_kmh": 500}})
    with pytest.raises(ra.SettingsError):
        ra.clean_settings({"strokes": {"nope": 1}})
    with pytest.raises(ra.SettingsError):
        ra.clean_settings({"handedness": {"3": "right"}})


def test_unknown_run_id(export_zip):
    with pytest.raises(KeyError):
        ra.select(ra.list_runs(export_zip), ["missing"])


def test_save_and_load_selection(tmp_path, export_zip):
    doc = ra.save_selection(tmp_path / "ds.json", export_zip, ["clipB"], "B only", {"strokes": {"takeback_s": 0.3}})
    again = ra.load_selection(tmp_path / "ds.json")
    assert again["run_ids"] == ["clipB"] and again["settings"] == doc["settings"]
    runs = ra.select(ra.list_runs(again["source"]), again["run_ids"])
    assert ra.analyse_dataset(runs, again["settings"])["counts"]["runs"] == 1


def test_folder_source(tmp_path):
    _run_dir(tmp_path / "runs" / "r1", [1.0] * 120, [])
    runs = ra.list_runs(tmp_path / "runs")
    assert [r.run_id for r in runs] == ["r1"]
    res = ra.analyse_dataset(runs)
    assert res["runs"][0]["new"]["strokes"]["count"] == 0
