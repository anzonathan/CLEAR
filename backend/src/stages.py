"""Per-stage figures for one analysis run, so every improvement cycle can be compared.

``build_stages`` turns what a run already knows (per-frame counters, timings, the report,
the track rows) into one small JSON document: what each stage produced and how long it
took. The pipeline writes it to ``stages.json`` next to the run's other outputs; the
backend also files a copy per code version (see ``src.cycles``).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Sequence

SRC_DIR = Path(__file__).resolve().parent
STAGE_ORDER = ("decode", "detect", "ball_track", "player_track", "pose_strokes", "bounce", "faults", "render", "write")


def code_version() -> dict:
    """Commit (from the build, or git when run from a checkout) and a hash of the vision code.

    The fingerprint changes whenever any ``src/**/*.py`` file changes, so runs made by the
    same code share a cycle even when no commit id is available.
    """
    h = hashlib.sha1()
    for p in sorted(SRC_DIR.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        h.update(str(p.relative_to(SRC_DIR)).encode())
        h.update(p.read_bytes())
    commit = os.environ.get("CLEAR_COMMIT") or os.environ.get("SOURCE_COMMIT") or None
    if not commit:
        try:
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=SRC_DIR, capture_output=True, text=True, timeout=3
            ).stdout.strip() or None
        except Exception:
            commit = None
    return {"commit": commit[:12] if commit else None, "fingerprint": h.hexdigest()[:12]}


def _runs(flags: Sequence[bool]) -> List[int]:
    out, n = [], 0
    for v in flags:
        if v:
            n += 1
        elif n:
            out.append(n)
            n = 0
    if n:
        out.append(n)
    return out


def _pct(a: float, b: float) -> Optional[float]:
    return round(100.0 * a / b, 1) if b else None


def build_stages(
    *,
    frames: int,
    fps: float,
    timings_s: Dict[str, float],
    counts: Dict[str, int],
    rows: Sequence[dict],
    report: dict,
    serves: Optional[dict] = None,
    serve_gt: Optional[List[int]] = None,
) -> dict:
    total_s = sum(timings_s.values())
    ball_states = [r.get("ball_state") for r in rows]
    detected = sum(1 for s in ball_states if s == "detected")
    predicted = sum(1 for s in ball_states if s == "predicted")
    track_runs = _runs([s != "none" for s in ball_states])

    players = {}
    for slot in (1, 2):
        seen = [r.get(f"p{slot}_x_m") not in (None, "") for r in rows]
        gaps = _runs([not v for v in seen])
        players[str(slot)] = {
            "coverage_pct": _pct(sum(seen), frames),
            "gaps": len(gaps),
            "longest_gap_s": round(max(gaps) / fps, 2) if gaps else 0.0,
        }

    lc = report.get("line_calling", {}) or {}
    strokes = report.get("strokes", {}) or {}
    by_type: Dict[str, int] = {}
    for p in (strokes.get("by_player") or {}).values():
        for k in ("forehand", "backhand", "overhead"):
            by_type[k] = by_type.get(k, 0) + int(p.get(k, 0))
    cal = report.get("calibration", {}) or {}

    serve_block: dict = {"enabled": serves is not None}
    if serves is not None:
        s_all = (serves.get("summary") or {}).get("all", {})
        serve_block.update({k: s_all.get(k) for k in (
            "serves", "first_in_pct", "second_in_pct", "double_faults", "faults", "uncertain",
            "avg_between_points_s", "over_shot_clock")})
        if serve_gt is not None:
            tol = int(round(0.5 * fps))
            found = [int(s["frame"]) for s in serves.get("serves", [])]
            hit = sum(1 for g in serve_gt if any(abs(g - f) <= tol for f in found))
            tp = sum(1 for f in found if any(abs(g - f) <= tol for g in serve_gt))
            serve_block["vs_ground_truth"] = {
                "gt_serves": len(serve_gt),
                "recall_pct": _pct(hit, len(serve_gt)),
                "precision_pct": _pct(tp, len(found)),
            }

    return {
        "version": 1,
        "code": code_version(),
        "frames": frames,
        "fps": round(fps, 2),
        "seconds_of_video": round(frames / fps, 2) if fps else None,
        "timing": {
            "total_s": round(total_s, 2),
            "processing_fps": round(frames / total_s, 2) if total_s else None,
            "per_stage_s": {k: round(timings_s.get(k, 0.0), 3) for k in STAGE_ORDER if k in timings_s},
            "per_stage_ms_per_frame": {
                k: round(1000.0 * timings_s.get(k, 0.0) / frames, 2) for k in STAGE_ORDER if k in timings_s and frames
            },
        },
        "calibration": {
            "method": cal.get("method"),
            "reproj_error_cm": cal.get("reproj_error_cm"),
            "loo_error_cm": cal.get("loo_error_cm"),
        },
        "detection": {
            "ball_candidates": counts.get("ball_candidates", 0),
            "frames_with_ball_candidate_pct": _pct(counts.get("frames_with_ball", 0), frames),
            "frames_with_multiple_ball_candidates_pct": _pct(counts.get("frames_multi_ball", 0), frames),
            "ball_candidates_per_frame": round(counts.get("ball_candidates", 0) / frames, 3) if frames else None,
            "person_detections_per_frame": round(counts.get("people", 0) / frames, 3) if frames else None,
        },
        "ball_tracking": {
            "detected_frames_pct": _pct(detected, frames),
            "predicted_frames_pct": _pct(predicted, frames),
            "coverage_pct": _pct(detected + predicted, frames),
            "track_segments": len(track_runs),
            "median_segment_frames": sorted(track_runs)[len(track_runs) // 2] if track_runs else 0,
            "max_speed_kmh": (report.get("ball_tracking") or {}).get("max_speed_kmh"),
            "ball_hits": (report.get("ball_tracking") or {}).get("rally_strokes"),
        },
        "player_tracking": players,
        "bounces": {
            "total": lc.get("total_bounces", 0),
            "in": lc.get("in_calls", 0),
            "out": lc.get("out_calls", 0),
            "doubt_zone": lc.get("doubt_zone_calls", 0),
            "per_minute": round(lc.get("total_bounces", 0) / (frames / fps / 60.0), 2) if frames and fps else None,
        },
        "strokes": {"enabled": bool(strokes.get("enabled")), "total": strokes.get("count", 0), **by_type},
        "serves": serve_block,
        "faults": {
            "service_faults": sum(1 for e in report.get("service_faults", []) if e.get("status") == "fault"),
            "foot_faults": sum(1 for e in report.get("foot_faults", []) if e.get("status") == "fault"),
        },
    }
