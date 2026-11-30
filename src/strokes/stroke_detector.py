"""Swing detection and forehand / backhand / overhead classification from pose keypoints.

Works on COCO-17 keypoints (as produced by YOLOv8-pose), one sequence per tracked player.
No ball information is used.

Method
------
1. Wrist positions are expressed relative to the hip centre and divided by torso length,
   so the signal is the same for the near player (large) and the far player (small), and
   running across the court does not look like a swing.
2. A swing is a peak in wrist speed (torso lengths per second) above ``speed_thresh``,
   with at least ``min_gap_s`` between swings.
3. The stroke type is read from the take-back and forward swing (``takeback_s`` before
   the peak):
   * hitting wrist above the shoulders by half a torso length -> ``overhead`` (serve/smash)
   * hitting wrist mostly on the player's dominant side -> ``forehand``
   * otherwise -> ``backhand``; both wrists close together -> two-handed.

Facing direction comes from the court half, not from the pose model's left/right labels,
which are unreliable for a player seen from behind:
* near player (back to the camera): player's right = image right
* far player (facing the camera):   player's right = image left
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Literal, Optional, Tuple

import numpy as np

NOSE, L_SH, R_SH, L_EL, R_EL, L_WR, R_WR, L_HIP, R_HIP = 0, 5, 6, 7, 8, 9, 10, 11, 12
COURT_CENTRE_X_M = 5.485

StrokeType = Literal["forehand", "backhand", "overhead"]


@dataclass
class Stroke:
    player_id: int
    frame: int
    time_s: float
    stroke: StrokeType
    two_handed: bool
    side_score: float  # > 0 = dominant side, in torso lengths
    peak_speed: float  # torso lengths per second
    confidence: float  # 0..1
    court_half: str
    court_xy_m: Optional[Tuple[float, float]] = None
    run_around_forehand: Optional[bool] = None  # forehand hit from the backhand side of the court

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Series:
    frames: List[int] = field(default_factory=list)
    kps: List[Optional[np.ndarray]] = field(default_factory=list)
    halves: List[str] = field(default_factory=list)
    xy: List[Optional[Tuple[float, float]]] = field(default_factory=list)


def _interp_gaps(a: np.ndarray, max_gap: int) -> np.ndarray:
    """Linearly fill NaN runs of at most ``max_gap`` samples in a 1-D array."""
    out = a.copy()
    isn = np.isnan(out)
    if not isn.any() or isn.all():
        return out
    idx = np.arange(len(out))
    good = ~isn
    filled = np.interp(idx, idx[good], out[good])
    # only accept fills inside short gaps bounded on both sides
    run_start = None
    for i in range(len(out) + 1):
        missing = i < len(out) and isn[i]
        if missing and run_start is None:
            run_start = i
        elif not missing and run_start is not None:
            bounded = run_start > 0 and i < len(out)
            if bounded and (i - run_start) <= max_gap:
                out[run_start:i] = filled[run_start:i]
            run_start = None
    return out


def _smooth_nan(a: np.ndarray, k: int) -> np.ndarray:
    """Centred moving average that ignores NaNs (NaN where the whole window is NaN)."""
    if k <= 1:
        return a
    kernel = np.ones(k)
    valid = (~np.isnan(a)).astype(float)
    num = np.convolve(np.nan_to_num(a), kernel, mode="same")
    den = np.convolve(valid, kernel, mode="same")
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den
    out[den == 0] = np.nan
    return out


class StrokeDetector:
    """Collects per-player keypoint sequences, then detects and classifies swings offline."""

    def __init__(
        self,
        fps: float,
        handedness: Optional[Dict[int, str]] = None,
        kp_conf: float = 0.3,
        speed_thresh: float = 6.0,
        min_gap_s: float = 0.8,
        takeback_s: float = 0.4,
        smooth_frames: int = 3,
        max_gap_frames: int = 5,
        two_hand_dist: float = 0.35,
        overhead_margin: float = 0.5,
        run_around_margin_m: float = 1.0,
    ) -> None:
        self.fps = max(1.0, float(fps))
        self.handedness = handedness or {}
        self.kp_conf = kp_conf
        self.speed_thresh = speed_thresh
        self.min_gap_s = min_gap_s
        self.takeback_s = takeback_s
        self.smooth_frames = smooth_frames
        self.max_gap_frames = max_gap_frames
        self.two_hand_dist = two_hand_dist
        self.overhead_margin = overhead_margin
        self.run_around_margin_m = run_around_margin_m
        self.series: Dict[int, _Series] = {}

    # ------------------------------------------------------------------ input

    def add(
        self,
        player_id: int,
        frame_idx: int,
        keypoints: Optional[np.ndarray],
        court_half: str,
        court_xy_m: Optional[Tuple[float, float]] = None,
    ) -> None:
        """Add one frame for one player. ``keypoints`` is (17, 3) as (x, y, conf) or None."""
        s = self.series.setdefault(player_id, _Series())
        s.frames.append(int(frame_idx))
        s.kps.append(None if keypoints is None else np.asarray(keypoints, dtype=np.float64).reshape(17, 3))
        s.halves.append(court_half)
        s.xy.append(court_xy_m)

    # ------------------------------------------------------------------ persistence

    def save(self, path) -> None:
        """Write the raw keypoint sequences to a compressed .npz (re-classify without re-running pose)."""
        arrays = {"fps": np.array(self.fps)}
        for pid, s in self.series.items():
            kps = np.stack([np.full((17, 3), np.nan) if k is None else k for k in s.kps]) if s.kps else np.zeros((0, 17, 3))
            xy = np.array([(np.nan, np.nan) if v is None else v for v in s.xy], dtype=np.float64).reshape(-1, 2)
            arrays[f"p{pid}_frames"] = np.asarray(s.frames, dtype=np.int64)
            arrays[f"p{pid}_kps"] = kps
            arrays[f"p{pid}_halves"] = np.asarray(s.halves, dtype="U8")
            arrays[f"p{pid}_xy"] = xy
        np.savez_compressed(path, **arrays)

    @classmethod
    def load(cls, path, **kwargs) -> "StrokeDetector":
        data = np.load(path)
        det = cls(fps=float(data["fps"]), **kwargs)
        pids = sorted({int(k[1:].split("_")[0]) for k in data.files if k.startswith("p") and k.endswith("_frames")})
        for pid in pids:
            frames, kps = data[f"p{pid}_frames"], data[f"p{pid}_kps"]
            halves, xy = data[f"p{pid}_halves"], data[f"p{pid}_xy"]
            for i in range(len(frames)):
                k = None if np.all(np.isnan(kps[i])) else kps[i]
                v = None if np.any(np.isnan(xy[i])) else (float(xy[i][0]), float(xy[i][1]))
                det.add(pid, int(frames[i]), k, str(halves[i]), v)
        return det

    # ------------------------------------------------------------------ analysis

    def _dense(self, s: _Series):
        order = np.argsort(s.frames, kind="stable")
        frames = np.asarray(s.frames)[order]
        f0, f1 = int(frames[0]), int(frames[-1])
        T = f1 - f0 + 1
        kp = np.full((T, 17, 2), np.nan)
        halves: List[Optional[str]] = [None] * T
        xy: List[Optional[Tuple[float, float]]] = [None] * T
        for i in order:
            t = s.frames[i] - f0
            halves[t] = s.halves[i]
            xy[t] = s.xy[i]
            k = s.kps[i]
            if k is None:
                continue
            ok = k[:, 2] >= self.kp_conf
            kp[t, ok] = k[ok, :2]
        return f0, kp, halves, xy

    def _player_half(self, halves: List[Optional[str]], lo: int, hi: int) -> str:
        vals = [h for h in halves[lo:hi + 1] if h in ("near", "far")]
        if not vals:
            vals = [h for h in halves if h in ("near", "far")]
        if not vals:
            return "near"
        return max(set(vals), key=vals.count)

    def detect(self) -> List[Stroke]:
        strokes: List[Stroke] = []
        for pid, s in self.series.items():
            if len(s.frames) >= 3:
                strokes.extend(self._detect_player(pid, s))
        strokes.sort(key=lambda st: (st.frame, st.player_id))
        return strokes

    def _detect_player(self, pid: int, s: _Series) -> List[Stroke]:
        f0, kp, halves, xy = self._dense(s)
        T = kp.shape[0]

        sh_mid = 0.5 * (kp[:, L_SH] + kp[:, R_SH])
        hip_mid = 0.5 * (kp[:, L_HIP] + kp[:, R_HIP])
        centre = np.where(np.isnan(hip_mid), sh_mid, hip_mid)
        torso = np.linalg.norm(sh_mid - hip_mid, axis=1)
        scale_ref = np.nanmedian(torso) if np.any(~np.isnan(torso)) else np.nan
        if not np.isfinite(scale_ref) or scale_ref <= 1e-6:
            return []
        # torso length changes slowly; use a robust local value and fall back to the median
        scale = np.where(np.isnan(torso), scale_ref, torso)
        scale = np.clip(scale, 0.6 * scale_ref, 1.5 * scale_ref)

        def rel(j: int) -> np.ndarray:
            r = (kp[:, j] - centre) / scale[:, None]
            for c in range(2):
                r[:, c] = _interp_gaps(r[:, c], self.max_gap_frames)
                r[:, c] = _smooth_nan(r[:, c], self.smooth_frames)
            return r

        wr = {L_WR: rel(L_WR), R_WR: rel(R_WR)}
        sh_rel = (sh_mid - centre) / scale[:, None]
        sh_rel_y = _smooth_nan(_interp_gaps(sh_rel[:, 1], self.max_gap_frames), self.smooth_frames)

        speeds = {}
        for j, r in wr.items():
            d = np.linalg.norm(np.diff(r, axis=0), axis=1) * self.fps
            speeds[j] = np.concatenate([[np.nan], d])
        speed = np.fmax(speeds[L_WR], speeds[R_WR])

        # peak picking: highest first, suppress neighbours within min_gap
        gap = max(1, int(round(self.min_gap_s * self.fps)))
        cand = [i for i in range(1, T - 1)
                if np.isfinite(speed[i]) and speed[i] >= self.speed_thresh
                and speed[i] >= np.nan_to_num(speed[i - 1]) and speed[i] >= np.nan_to_num(speed[i + 1])]
        cand.sort(key=lambda i: -speed[i])
        peaks: List[int] = []
        for i in cand:
            if all(abs(i - p) >= gap for p in peaks):
                peaks.append(i)
        peaks.sort()

        tb = max(1, int(round(self.takeback_s * self.fps)))
        hand = self.handedness.get(pid, "right")
        out: List[Stroke] = []
        for p in peaks:
            lo = max(0, p - tb)
            half = self._player_half(halves, lo, p)
            facing = 1.0 if half == "near" else -1.0
            dom = facing if hand == "right" else -facing

            j = L_WR if np.nan_to_num(speeds[L_WR][p]) > np.nan_to_num(speeds[R_WR][p]) else R_WR
            hx = wr[j][lo:p + 1, 0]
            side_vals = hx * dom
            valid_frac = float(np.mean(np.isfinite(side_vals))) if len(side_vals) else 0.0
            side_score = float(np.nanmean(side_vals)) if np.any(np.isfinite(side_vals)) else 0.0

            hi_o = min(T, p + max(1, int(round(0.1 * self.fps))) + 1)
            lo_o = max(0, p - max(1, int(round(0.2 * self.fps))))
            above = wr[j][lo_o:hi_o, 1] - sh_rel_y[lo_o:hi_o]  # image y grows downwards
            overhead = bool(np.any(above < -self.overhead_margin))

            wd = np.linalg.norm(wr[L_WR][lo:p + 1] - wr[R_WR][lo:p + 1], axis=1)
            two_handed = bool(np.any(np.isfinite(wd)) and np.nanmedian(wd) < self.two_hand_dist)

            if overhead:
                stroke: StrokeType = "overhead"
                conf = valid_frac
            else:
                if two_handed and abs(side_score) < 0.2:
                    stroke = "backhand"
                else:
                    stroke = "forehand" if side_score > 0 else "backhand"
                conf = min(1.0, abs(side_score) / 0.5) * valid_frac

            xy_p = next((xy[t] for t in [p] + [p - d for d in range(1, tb)] if 0 <= t < T and xy[t] is not None), None)
            run_around = None
            if stroke == "forehand" and xy_p is not None:
                # court x is assumed to increase towards the near camera's image right,
                # so the backhand side of the court is the -dom side
                run_around = bool((xy_p[0] - COURT_CENTRE_X_M) * (-dom) > self.run_around_margin_m)

            out.append(
                Stroke(
                    player_id=pid,
                    frame=f0 + p,
                    time_s=round((f0 + p) / self.fps, 3),
                    stroke=stroke,
                    two_handed=two_handed,
                    side_score=round(side_score, 3),
                    peak_speed=round(float(speed[p]), 2),
                    confidence=round(conf, 3),
                    court_half=half,
                    court_xy_m=None if xy_p is None else (round(float(xy_p[0]), 2), round(float(xy_p[1]), 2)),
                    run_around_forehand=run_around,
                )
            )
        return out


def stroke_summary(strokes: List[Stroke]) -> Dict[int, dict]:
    """Per-player stroke mix."""
    out: Dict[int, dict] = {}
    for st in strokes:
        d = out.setdefault(st.player_id, {"forehand": 0, "backhand": 0, "overhead": 0,
                                          "two_handed_backhand": 0, "run_around_forehand": 0})
        d[st.stroke] += 1
        if st.stroke == "backhand" and st.two_handed:
            d["two_handed_backhand"] += 1
        if st.run_around_forehand:
            d["run_around_forehand"] += 1
    for d in out.values():
        ground = d["forehand"] + d["backhand"]
        d["forehand_pct"] = round(d["forehand"] / ground * 100.0, 1) if ground else 0.0
    return out
