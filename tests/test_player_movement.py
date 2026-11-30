"""Player movement analytics: speed, sprints, work/rest, stamina windows, heatmap."""

from __future__ import annotations

import numpy as np

from src.track.player_tracker import PlayerTracker, movement_stats

FPS = 60.0


def _track(speeds_mps, fps=FPS, axis=0, start=(2.0, 20.0)):
    """Positions for a player moving along one axis with the given per-frame speeds (m/s)."""
    pos = np.array(start, dtype=float)
    frames, xy = [], []
    for i, v in enumerate(speeds_mps):
        frames.append(i)
        xy.append((float(pos[0]), float(pos[1])))
        pos[axis] += v / fps
    return frames, xy


def test_constant_lateral_run():
    frames, xy = _track([5.0] * int(2 * FPS))  # 18 km/h for 2 s along the baseline
    s = movement_stats(frames, xy, FPS)
    assert abs(s["avg_moving_speed_kmh"] - 18.0) < 0.5
    assert s["sprint_count"] == 1
    assert s["longest_sprint_s"] > 1.5
    assert s["lateral_pct"] > 99.0
    assert s["rest_s"] == 0.0
    assert abs(sum(map(sum, s["heatmap"]["pct"])) - 100.0) < 0.1


def test_standing_with_jitter_is_rest():
    rng = np.random.default_rng(0)
    n = int(5 * FPS)
    frames = list(range(n))
    xy = [(5.0 + rng.normal(0, 0.003), 22.0 + rng.normal(0, 0.003)) for _ in range(n)]
    s = movement_stats(frames, xy, FPS)
    assert s["sprint_count"] == 0
    assert s["rest_s"] > 4.0
    assert s["moving_s"] < 0.5


def test_fatigue_slope_negative_when_slowing():
    # Three 10 s windows: 4, 3, then 2 m/s.
    speeds = [4.0] * int(10 * FPS) + [3.0] * int(10 * FPS) + [2.0] * int(10 * FPS)
    frames, xy = _track(speeds, axis=1, start=(5.0, -3.0))
    s = movement_stats(frames, xy, FPS, window_s=10.0)
    assert len(s["stamina_windows"]) >= 3
    assert s["fatigue_slope_kmh_per_min"] < 0


def test_gap_and_teleport_excluded():
    frames, xy = _track([2.0] * 60)
    frames += [200, 201]  # 2.3 s detection gap, then 3 m jump
    xy += [(xy[-1][0] + 3.0, xy[-1][1]), (xy[-1][0] + 3.03, xy[-1][1])]
    s = movement_stats(frames, xy, FPS, smooth_s=0.0)
    assert s["sprint_count"] == 0
    assert s["avg_moving_speed_kmh"] < 8.0


def test_too_few_samples():
    s = movement_stats([0], [(1.0, 1.0)], FPS)
    assert s["sprint_count"] == 0 and s["heatmap"] is None


def test_summary_includes_movement_keys():
    tracker = PlayerTracker(fps=FPS)
    from src.detect.detector import PlayerDetection
    import inspect

    params = inspect.signature(PlayerDetection).parameters
    for i in range(30):
        u = 500.0 + 4.0 * i
        kw = {"bbox": (u - 20, 600.0, u + 20, 700.0), "conf": 0.9, "court_half": "near"}
        if "foot_uv" in params:
            kw["foot_uv"] = (u, 700.0)
        det = PlayerDetection(**{k: v for k, v in kw.items() if k in params})
        tracker.update(i, [det], None)
    stats = tracker.get_summary_stats()["P1 (NEAR)"]
    for key in ("sprint_count", "work_rest_ratio", "stamina_windows", "heatmap", "lateral_pct"):
        assert key in stats
    assert len(tracker.tracks[1].frame_history) == len(tracker.tracks[1].court_history_m)
