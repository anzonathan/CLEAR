"""ByteTrack-inspired two-player tracker with court-plane foot projection and distance stats."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Tuple
import numpy as np

from src.calibration.homography import CourtCalibrator
from src.detect.detector import PlayerDetection


@dataclass
class PlayerState:
    player_id: int  # 1 = Near Player, 2 = Far Player
    label: str
    court_half: Literal["near", "far"]
    bbox: Tuple[float, float, float, float]
    foot_uv: Tuple[float, float]
    court_xy_m: Tuple[float, float]
    speed_kmh: float = 0.0
    max_speed_kmh: float = 0.0
    distance_m: float = 0.0
    conf: float = 0.9
    coast_frames: int = 0
    court_history_m: List[Tuple[float, float]] = field(default_factory=list)
    frame_history: List[int] = field(default_factory=list)  # frame index of each court_history_m sample


class PlayerTracker:
    """Maintains persistent tracks for Player 1 (Near) and Player 2 (Far) across a rally."""

    def __init__(
        self,
        fps: float = 60.0,
        smoothing_alpha: float = 0.45,
        max_coast_frames: int = 20,
    ) -> None:
        self.fps = max(1.0, float(fps))
        self.smoothing_alpha = smoothing_alpha
        self.max_coast_frames = max_coast_frames
        self.tracks: Dict[int, PlayerState] = {}

    def update(
        self,
        frame_idx: int,
        detections: List[PlayerDetection],
        calibrator: Optional[CourtCalibrator] = None,
    ) -> Dict[int, PlayerState]:
        near_dets = [d for d in detections if d.court_half == "near"]
        far_dets = [d for d in detections if d.court_half == "far"]

        self._update_slot(
            player_id=1,
            label="P1 (NEAR)",
            court_half="near",
            candidates=near_dets,
            frame_idx=frame_idx,
            calibrator=calibrator,
        )
        self._update_slot(
            player_id=2,
            label="P2 (FAR)",
            court_half="far",
            candidates=far_dets,
            frame_idx=frame_idx,
            calibrator=calibrator,
        )

        return {
            pid: st
            for pid, st in self.tracks.items()
            if st.coast_frames <= self.max_coast_frames
        }

    def _update_slot(
        self,
        player_id: int,
        label: str,
        court_half: Literal["near", "far"],
        candidates: List[PlayerDetection],
        calibrator: Optional[CourtCalibrator],
        frame_idx: int,
    ) -> None:
        existing = self.tracks.get(player_id)
        best_det: Optional[PlayerDetection] = None

        if candidates:
            if existing is None:
                best_det = max(candidates, key=lambda d: d.conf)
            else:
                # ByteTrack-style association: prioritize close foot-point + high confidence
                ex_u, ex_v = existing.foot_uv
                best_det = min(
                    candidates,
                    key=lambda d: np.hypot(d.foot_uv[0] - ex_u, d.foot_uv[1] - ex_v) - 35.0 * d.conf,
                )

        if best_det is None:
            if existing is not None:
                existing.coast_frames += 1
                existing.speed_kmh = round(existing.speed_kmh * 0.85, 1)
            return

        if existing is None:
            cx_m, cy_m = self._project_foot(best_det.foot_uv, court_half, calibrator)
            state = PlayerState(
                player_id=player_id,
                label=label,
                court_half=court_half,
                bbox=best_det.bbox,
                foot_uv=best_det.foot_uv,
                court_xy_m=(cx_m, cy_m),
                conf=best_det.conf,
                coast_frames=0,
                court_history_m=[(cx_m, cy_m)],
                frame_history=[int(frame_idx)],
            )
            self.tracks[player_id] = state
            return

        # Smooth bounding box & foot point
        a = self.smoothing_alpha
        old_b = existing.bbox
        new_b = best_det.bbox
        sm_bbox = (
            (1 - a) * old_b[0] + a * new_b[0],
            (1 - a) * old_b[1] + a * new_b[1],
            (1 - a) * old_b[2] + a * new_b[2],
            (1 - a) * old_b[3] + a * new_b[3],
        )
        sm_foot = (0.5 * (sm_bbox[0] + sm_bbox[2]), sm_bbox[3])

        cx_m, cy_m = self._project_foot(sm_foot, court_half, calibrator)
        prev_x, prev_y = existing.court_xy_m
        step_m = float(np.hypot(cx_m - prev_x, cy_m - prev_y))

        dt_s = max(1, existing.coast_frames + 1) / self.fps
        inst_kmh = (step_m / dt_s) * 3.6
        if step_m < 1.2:  # Ignore teleports/glitches
            existing.distance_m = round(existing.distance_m + step_m, 2)
            existing.speed_kmh = round(0.65 * existing.speed_kmh + 0.35 * min(34.0, inst_kmh), 1)
            existing.max_speed_kmh = round(max(existing.max_speed_kmh, existing.speed_kmh), 1)

        existing.bbox = sm_bbox
        existing.foot_uv = sm_foot
        existing.court_xy_m = (cx_m, cy_m)
        existing.conf = best_det.conf
        existing.coast_frames = 0
        existing.court_history_m.append((cx_m, cy_m))
        existing.frame_history.append(int(frame_idx))

    @staticmethod
    def _project_foot(
        foot_uv: Tuple[float, float],
        court_half: Literal["near", "far"],
        calibrator: Optional[CourtCalibrator],
    ) -> Tuple[float, float]:
        if calibrator is not None and calibrator.H_img_to_court is not None:
            x_m, y_m = calibrator.point_image_to_court(foot_uv[0], foot_uv[1])
            x_m = float(np.clip(x_m, -2.0, 12.97))
            y_m = float(np.clip(y_m, -3.5, 27.5))
            return round(x_m, 3), round(y_m, 3)
        return (5.485, 22.0 if court_half == "near" else 1.8)

    def get_summary_stats(self) -> Dict[str, Dict[str, object]]:
        summary: Dict[str, Dict[str, object]] = {}
        for pid, st in self.tracks.items():
            pts = np.array(st.court_history_m, dtype=np.float64) if st.court_history_m else np.zeros((1, 2))
            # Zone breakdown: Baseline vs Transition (No-Man's-Land) vs Net
            if st.court_half == "near":
                baseline_pct = float(np.mean(pts[:, 1] >= 21.5) * 100.0)
                net_pct = float(np.mean(pts[:, 1] <= 16.5) * 100.0)
            else:
                baseline_pct = float(np.mean(pts[:, 1] <= 2.3) * 100.0)
                net_pct = float(np.mean(pts[:, 1] >= 7.3) * 100.0)
            trans_pct = max(0.0, 100.0 - baseline_pct - net_pct)

            summary[st.label] = {
                "player_id": pid,
                "court_half": st.court_half,
                "distance_m": round(st.distance_m, 2),
                "max_speed_kmh": round(st.max_speed_kmh, 1),
                "zone_baseline_pct": round(baseline_pct, 1),
                "zone_transition_pct": round(trans_pct, 1),
                "zone_net_pct": round(net_pct, 1),
                "samples": len(st.court_history_m),
            }
            summary[st.label].update(
                movement_stats(st.frame_history, st.court_history_m, self.fps)
            )
        return summary


# --------------------------------------------------------------------------- movement analytics

# Court extent used for the position heatmap (metres, same frame as _project_foot clipping).
HEATMAP_X_EDGES_M = np.arange(-2.0, 13.0 + 1e-9, 1.0)
HEATMAP_Y_EDGES_M = np.arange(-3.5, 27.5 + 1e-9, 1.0)


def _smooth(values: np.ndarray, k: int) -> np.ndarray:
    """Centred moving average over about k samples.

    Near the ends the window shrinks symmetrically, so steady motion is not
    biased towards zero speed at the start and end of a track.
    """
    n = len(values)
    half = k // 2
    if half < 1 or n < 3:
        return values
    idx = np.arange(n)
    h = np.minimum(half, np.minimum(idx, n - 1 - idx))
    csum = np.concatenate([[0.0], np.cumsum(values)])
    return (csum[idx + h + 1] - csum[idx - h]) / (2 * h + 1)


def _runs(mask: np.ndarray) -> List[Tuple[int, int]]:
    """(start, end_exclusive) index pairs of consecutive True values."""
    runs: List[Tuple[int, int]] = []
    start = None
    for i, m in enumerate(mask):
        if m and start is None:
            start = i
        elif not m and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(mask)))
    return runs


def movement_stats(
    frames: List[int],
    xy_m: List[Tuple[float, float]],
    fps: float,
    smooth_s: float = 0.3,
    max_gap_s: float = 0.5,
    max_valid_kmh: float = 34.0,
    moving_kmh: float = 1.0,
    sprint_kmh: float = 12.0,
    min_sprint_s: float = 0.3,
    window_s: float = 120.0,
) -> Dict[str, object]:
    """Player movement analytics from court-plane foot positions.

    Positions are smoothed over ``smooth_s`` before differencing, because foot-point
    jitter of a few pixels otherwise dominates the speed estimate. Steps across a
    detection gap longer than ``max_gap_s`` or faster than ``max_valid_kmh`` are
    treated as glitches and excluded from every statistic.
    """
    fps = max(1.0, float(fps))
    empty: Dict[str, object] = {
        "duration_s": 0.0,
        "smoothed_distance_m": 0.0,
        "peak_speed_kmh": 0.0,
        "avg_moving_speed_kmh": 0.0,
        "moving_s": 0.0,
        "rest_s": 0.0,
        "work_rest_ratio": None,
        "lateral_m": 0.0,
        "forward_back_m": 0.0,
        "lateral_pct": 0.0,
        "sprint_count": 0,
        "sprint_total_s": 0.0,
        "longest_sprint_s": 0.0,
        "stamina_windows": [],
        "fatigue_slope_kmh_per_min": None,
        "heatmap": None,
    }
    n = min(len(frames), len(xy_m))
    if n < 2:
        return empty

    order = np.argsort(np.asarray(frames[:n]), kind="stable")
    t = np.asarray(frames[:n], dtype=np.float64)[order] / fps
    pts = np.asarray(xy_m[:n], dtype=np.float64)[order]

    k = max(1, int(round(smooth_s * fps)))
    x = _smooth(pts[:, 0], k)
    y = _smooth(pts[:, 1], k)

    dt = np.diff(t)
    dx = np.diff(x)
    dy = np.diff(y)
    step = np.hypot(dx, dy)
    with np.errstate(divide="ignore", invalid="ignore"):
        kmh = np.where(dt > 0, step / dt * 3.6, 0.0)
    valid = (dt > 0) & (dt <= max_gap_s) & (kmh <= max_valid_kmh)

    moving = valid & (kmh >= moving_kmh)
    resting = valid & (kmh < moving_kmh)
    moving_s = float(dt[moving].sum())
    rest_s = float(dt[resting].sum())
    moving_dist = float(step[moving].sum())

    lateral = float(np.abs(dx[valid]).sum())
    fwd = float(np.abs(dy[valid]).sum())

    # Sprints: runs of valid steps at or above sprint speed, lasting at least min_sprint_s.
    sprints = []
    for a, b in _runs(valid & (kmh >= sprint_kmh)):
        dur = float(dt[a:b].sum())
        if dur >= min_sprint_s:
            sprints.append((dur, float(kmh[a:b].max())))

    # Stamina: per-window speed profile; a negative slope of moving speed suggests fatigue.
    windows = []
    t0 = t[0]
    step_t = t[1:]  # each step is attributed to the time it ends
    n_win = int(np.floor((t[-1] - t0) / window_s)) + 1
    for w in range(n_win):
        lo, hi = t0 + w * window_s, t0 + (w + 1) * window_s
        in_w = (step_t > lo) & (step_t <= hi) if w else (step_t >= lo) & (step_t <= hi)
        mv = in_w & moving
        mv_s = float(dt[mv].sum())
        windows.append(
            {
                "start_s": round(lo - t0, 1),
                "distance_m": round(float(step[in_w & valid].sum()), 2),
                "avg_moving_speed_kmh": round(float(step[mv].sum()) / mv_s * 3.6, 2) if mv_s > 0 else 0.0,
                "peak_speed_kmh": round(float(kmh[in_w & valid].max()), 1) if np.any(in_w & valid) else 0.0,
                "moving_s": round(mv_s, 1),
            }
        )
    slope = None
    fit = [(wd["start_s"] / 60.0, wd["avg_moving_speed_kmh"]) for wd in windows if wd["moving_s"] > 0]
    if len(fit) >= 2:
        fx, fy = np.array(fit).T
        slope = round(float(np.polyfit(fx, fy, 1)[0]), 3)

    hist, _, _ = np.histogram2d(x, y, bins=[HEATMAP_X_EDGES_M, HEATMAP_Y_EDGES_M])
    hist_pct = hist / max(1.0, hist.sum()) * 100.0

    return {
        "duration_s": round(float(t[-1] - t[0]), 1),
        "smoothed_distance_m": round(float(step[valid].sum()), 2),
        "peak_speed_kmh": round(float(kmh[valid].max()), 1) if np.any(valid) else 0.0,
        "avg_moving_speed_kmh": round(moving_dist / moving_s * 3.6, 2) if moving_s > 0 else 0.0,
        "moving_s": round(moving_s, 1),
        "rest_s": round(rest_s, 1),
        "work_rest_ratio": round(moving_s / rest_s, 2) if rest_s > 0 else None,
        "lateral_m": round(lateral, 2),
        "forward_back_m": round(fwd, 2),
        "lateral_pct": round(lateral / (lateral + fwd) * 100.0, 1) if lateral + fwd > 0 else 0.0,
        "sprint_count": len(sprints),
        "sprint_total_s": round(sum(d for d, _ in sprints), 2),
        "longest_sprint_s": round(max((d for d, _ in sprints), default=0.0), 2),
        "stamina_windows": windows,
        "fatigue_slope_kmh_per_min": slope,
        "heatmap": {
            "cell_m": 1.0,
            "x_edges_m": [round(v, 2) for v in HEATMAP_X_EDGES_M.tolist()],
            "y_edges_m": [round(v, 2) for v in HEATMAP_Y_EDGES_M.tolist()],
            "pct": np.round(hist_pct, 2).tolist(),  # pct[x_bin][y_bin], sums to 100
        },
    }
