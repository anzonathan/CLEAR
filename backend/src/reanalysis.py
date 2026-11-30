"""Re-analyse exported runs with new settings, without re-processing video.

Player movement is recomputed from ``tracks.csv`` (per-frame court positions) and strokes
from ``pose_keypoints.npz`` (per-frame pose keypoints). Both are written by
``ClearPipeline.run_video`` and copied into exports by ``src.analysis_export.add_run``.

Every run is analysed twice, with the default settings and with the requested ones, by the
same code, so the comparison isolates the effect of the settings.

Sources can be a dataset export ZIP (``clips/<clip_id>/analysis/``), an analysis bundle ZIP
(``<run_id>/``), or a folder holding run directories. Used by the backend
(``apps.games.dataset_analysis``) and by ``notebooks/post_analysis.ipynb``.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import numpy as np

from src.strokes.stroke_detector import StrokeDetector, stroke_summary
from src.track.player_tracker import movement_stats

REANALYSIS_VERSION = 1

# (default, min, max) for every tunable setting.
MOVEMENT_SETTINGS = {
    "smooth_s": (0.3, 0.0, 2.0),
    "max_gap_s": (0.5, 0.05, 5.0),
    "max_valid_kmh": (34.0, 10.0, 60.0),
    "moving_kmh": (1.0, 0.0, 10.0),
    "sprint_kmh": (12.0, 3.0, 40.0),
    "min_sprint_s": (0.3, 0.0, 5.0),
    "window_s": (120.0, 10.0, 1800.0),
}
STROKE_SETTINGS = {
    "speed_thresh": (6.0, 1.0, 30.0),
    "min_gap_s": (0.8, 0.1, 5.0),
    "takeback_s": (0.4, 0.05, 2.0),
    "two_hand_dist": (0.35, 0.05, 2.0),
    "overhead_margin": (0.5, 0.0, 3.0),
    "run_around_margin_m": (1.0, 0.0, 5.0),
}
PLAYERS = ("1", "2")
HANDS = ("right", "left")

MOVEMENT_METRICS = [
    "smoothed_distance_m", "avg_moving_speed_kmh", "peak_speed_kmh", "sprint_count",
    "sprint_total_s", "moving_s", "rest_s", "work_rest_ratio", "lateral_pct",
    "fatigue_slope_kmh_per_min",
]
STROKE_METRICS = ["strokes", "forehand", "backhand", "overhead", "two_handed_backhand", "run_around_forehand", "forehand_pct"]


class SettingsError(ValueError):
    pass


def default_settings() -> dict:
    return {
        "movement": {k: v[0] for k, v in MOVEMENT_SETTINGS.items()},
        "strokes": {k: v[0] for k, v in STROKE_SETTINGS.items()},
        "handedness": {p: "right" for p in PLAYERS},
    }


def settings_schema() -> dict:
    """Defaults and limits, for forms."""
    lim = lambda spec: {k: {"default": d, "min": lo, "max": hi} for k, (d, lo, hi) in spec.items()}
    return {"movement": lim(MOVEMENT_SETTINGS), "strokes": lim(STROKE_SETTINGS),
            "handedness": {"players": list(PLAYERS), "values": list(HANDS)}}


def clean_settings(raw: Optional[dict]) -> dict:
    """Merge ``raw`` over the defaults; reject unknown keys and out-of-range values."""
    out = default_settings()
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise SettingsError("Settings must be an object.")
    for group, spec in (("movement", MOVEMENT_SETTINGS), ("strokes", STROKE_SETTINGS)):
        vals = raw.get(group) or {}
        if not isinstance(vals, dict):
            raise SettingsError(f"{group} must be an object.")
        for k, v in vals.items():
            if k not in spec:
                raise SettingsError(f"Unknown {group} setting: {k}")
            _, lo, hi = spec[k]
            try:
                fv = float(v)
            except (TypeError, ValueError):
                raise SettingsError(f"{group}.{k} must be a number.") from None
            if not (lo <= fv <= hi):
                raise SettingsError(f"{group}.{k} must be between {lo} and {hi}.")
            out[group][k] = fv
    hands = raw.get("handedness") or {}
    if not isinstance(hands, dict):
        raise SettingsError("handedness must be an object.")
    for p, h in hands.items():
        if str(p) not in PLAYERS or h not in HANDS:
            raise SettingsError(f"handedness: player must be 1 or 2 and value right or left (got {p}={h}).")
        out["handedness"][str(p)] = h
    unknown = set(raw) - {"movement", "strokes", "handedness"}
    if unknown:
        raise SettingsError(f"Unknown settings group(s): {', '.join(sorted(unknown))}")
    return out


def changed_settings(settings: dict) -> dict:
    """Only the values that differ from the defaults (for labels and reports)."""
    d = default_settings()
    out = {}
    for g in ("movement", "strokes", "handedness"):
        diff = {k: v for k, v in settings[g].items() if d[g].get(k) != v}
        if diff:
            out[g] = diff
    return out


# ------------------------------------------------------------------ sources

Reader = Callable[[str], Optional[bytes]]


@dataclass
class RunSource:
    run_id: str
    label: str
    read: Reader  # file name inside the run (e.g. "tracks.csv") -> bytes, or None if absent
    meta: dict

    def has(self, name: str) -> bool:
        return self.read(name) is not None


def _zip_runs(path: Path) -> List[RunSource]:
    zf = zipfile.ZipFile(path)
    names = set(zf.namelist())
    roots = sorted(n[: -len("/summary.json")] for n in names if n.endswith("/summary.json"))
    out = []
    for root in roots:
        def read(name, _root=root):
            key = f"{_root}/{name}"
            return zf.read(key) if key in names else None

        meta = json.loads(read("manifest.json") or b"{}")
        if root.startswith("clips/") and root.endswith("/analysis"):
            run_id = root.split("/")[1]  # dataset export: clip id
            clip_meta = json.loads(zf.read(f"clips/{run_id}/meta.json")) if f"clips/{run_id}/meta.json" in names else {}
            meta = {**clip_meta, **meta}
        else:
            run_id = root
        out.append(RunSource(run_id, str(meta.get("label") or run_id), read, meta))
    return out


def _dir_runs(path: Path) -> List[RunSource]:
    out = []
    for summary in sorted(path.rglob("summary.json")):
        root = summary.parent

        def read(name, _root=root):
            f = _root / name
            return f.read_bytes() if f.exists() else None

        rid = str(root.relative_to(path)) if root != path else root.name
        meta = json.loads(read("manifest.json") or b"{}")
        out.append(RunSource(rid, str(meta.get("label") or rid), read, meta))
    return out


def list_runs(source: str | Path) -> List[RunSource]:
    """All runs in an export ZIP, an analysis bundle ZIP, or a folder."""
    p = Path(source)
    if p.is_file() and p.suffix.lower() == ".zip":
        return _zip_runs(p)
    if p.is_dir():
        return _dir_runs(p)
    raise FileNotFoundError(f"Not a ZIP or folder: {p}")


def describe_run(run: RunSource) -> dict:
    return {
        "run_id": run.run_id,
        "label": run.label,
        "game_id": run.meta.get("game_id"),
        "end": run.meta.get("end"),
        "segment_id": run.meta.get("segment_id"),
        "has_tracks": run.has("tracks.csv"),
        "has_keypoints": run.has("pose_keypoints.npz"),
    }


# ------------------------------------------------------------------ analysis

def _player_tracks(tracks_csv: bytes) -> Dict[str, dict]:
    rows = csv.DictReader(io.StringIO(tracks_csv.decode("utf-8")))
    out = {p: {"frames": [], "xy": []} for p in PLAYERS}
    for r in rows:
        for p in PLAYERS:
            x, y = r.get(f"p{p}_x_m"), r.get(f"p{p}_y_m")
            if x not in (None, "") and y not in (None, ""):
                out[p]["frames"].append(int(float(r["frame_idx"])))
                out[p]["xy"].append((float(x), float(y)))
    return out


def analyse_run(run: RunSource, settings: dict) -> dict:
    """Movement and stroke metrics for one run with the given (clean) settings."""
    summary = json.loads(run.read("summary.json") or b"{}")
    fps = float(summary.get("fps") or 60.0)
    result: dict = {"fps": fps, "players": {}, "strokes": {"available": False}}

    tracks = run.read("tracks.csv")
    result["movement_available"] = tracks is not None
    if tracks is not None:
        for p, tr in _player_tracks(tracks).items():
            if len(tr["frames"]) >= 2:
                stats = movement_stats(tr["frames"], tr["xy"], fps, **settings["movement"])
                stats.pop("heatmap", None)  # large; the notebook draws its own from tracks.csv
                result["players"][p] = stats

    kp = run.read("pose_keypoints.npz")
    if kp is not None:
        hand = {int(p): h for p, h in settings["handedness"].items()}
        det = StrokeDetector.load(io.BytesIO(kp), handedness=hand, **settings["strokes"])
        strokes = det.detect()
        by = stroke_summary(strokes)
        result["strokes"] = {
            "available": True,
            "count": len(strokes),
            "by_player": {str(k): {**v, "strokes": v["forehand"] + v["backhand"] + v["overhead"]} for k, v in by.items()},
            "list": [s.to_dict() for s in strokes],
        }
    return result


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def compare(base: dict, new: dict) -> List[dict]:
    """Flat rows: one per (player, metric) with default value, new value and change."""
    rows = []
    for p in PLAYERS:
        b, n = base["players"].get(p) or {}, new["players"].get(p) or {}
        if b or n:
            for m in MOVEMENT_METRICS:
                rows.append(_row(p, "movement", m, b.get(m), n.get(m)))
        bs = (base["strokes"].get("by_player") or {}).get(p) or {}
        ns = (new["strokes"].get("by_player") or {}).get(p) or {}
        if base["strokes"].get("available") or new["strokes"].get("available"):
            for m in STROKE_METRICS:
                rows.append(_row(p, "strokes", m, bs.get(m, 0), ns.get(m, 0)))
    return rows


def _row(player, group, metric, a, b):
    a_, b_ = _num(a), _num(b)
    delta = round(b_ - a_, 3) if a_ is not None and b_ is not None else None
    pct = round(delta / abs(a_) * 100.0, 1) if delta is not None and a_ else None
    return {"player": player, "group": group, "metric": metric, "default": a, "new": b, "delta": delta, "delta_pct": pct}


def _totals(runs: List[dict], key: str) -> Dict[str, dict]:
    """Dataset-level totals per player: sums for counts and durations, time-weighted speed."""
    tot: Dict[str, dict] = {}
    for r in runs:
        res = r.get(key) or {}
        for p, st in (res.get("players") or {}).items():
            t = tot.setdefault(p, {"runs": 0, "smoothed_distance_m": 0.0, "moving_s": 0.0, "rest_s": 0.0,
                                   "sprint_count": 0, "peak_speed_kmh": 0.0, "strokes": 0, "forehand": 0,
                                   "backhand": 0, "overhead": 0, "run_around_forehand": 0})
            t["runs"] += 1
            for k in ("smoothed_distance_m", "moving_s", "rest_s", "sprint_count"):
                t[k] += st.get(k) or 0
            t["peak_speed_kmh"] = max(t["peak_speed_kmh"], st.get("peak_speed_kmh") or 0)
        for p, sm in ((res.get("strokes") or {}).get("by_player") or {}).items():
            t = tot.setdefault(p, {"runs": 0, "strokes": 0, "forehand": 0, "backhand": 0, "overhead": 0, "run_around_forehand": 0})
            for k in ("strokes", "forehand", "backhand", "overhead", "run_around_forehand"):
                t[k] = t.get(k, 0) + (sm.get(k) or 0)
    for t in tot.values():
        mv = t.get("moving_s") or 0
        t["avg_moving_speed_kmh"] = round(t.get("smoothed_distance_m", 0) / mv * 3.6, 2) if mv else 0.0
        ground = t.get("forehand", 0) + t.get("backhand", 0)
        t["forehand_pct"] = round(t.get("forehand", 0) / ground * 100.0, 1) if ground else 0.0
        for k, v in list(t.items()):
            if isinstance(v, float):
                t[k] = round(v, 2)
    return tot


def analyse_dataset(
    runs: Iterable[RunSource],
    settings: Optional[dict] = None,
    progress: Callable[[str], None] = lambda msg: None,
    include_stroke_lists: bool = True,
) -> dict:
    """Analyse every run with default and with ``settings``; return per-run and total comparisons."""
    settings = clean_settings(settings)
    defaults = default_settings()
    runs = list(runs)
    out_runs = []
    for i, run in enumerate(runs, 1):
        progress(f"Run {i}/{len(runs)}: {run.label}"[:200])
        entry = describe_run(run)
        try:
            base = analyse_run(run, defaults)
            new = base if settings == defaults else analyse_run(run, settings)
            if not include_stroke_lists:
                for r in (base, new):
                    r["strokes"].pop("list", None)
            entry.update(default=base, new=new, comparison=compare(base, new))
        except Exception as exc:  # one bad run must not sink the dataset
            entry["error"] = str(exc)
        out_runs.append(entry)
    ok = [r for r in out_runs if "error" not in r]
    tot_base, tot_new = _totals(ok, "default"), _totals(ok, "new")
    totals = []
    for p in sorted(set(tot_base) | set(tot_new)):
        b, n = tot_base.get(p, {}), tot_new.get(p, {})
        for m in sorted(set(b) | set(n)):
            if m != "runs":
                totals.append(_row(p, "total", m, b.get(m), n.get(m)))
    return {
        "version": REANALYSIS_VERSION,
        "settings": settings,
        "changed": changed_settings(settings),
        "runs": out_runs,
        "totals": totals,
        "counts": {"runs": len(out_runs), "failed": len(out_runs) - len(ok),
                   "with_tracks": sum(r["has_tracks"] for r in out_runs),
                   "with_keypoints": sum(r["has_keypoints"] for r in out_runs)},
    }


def select(runs: List[RunSource], run_ids: Optional[Iterable[str]]) -> List[RunSource]:
    """Keep only ``run_ids`` (in that order). None keeps all. Unknown ids raise."""
    if run_ids is None:
        return list(runs)
    by = {r.run_id: r for r in runs}
    ids = list(dict.fromkeys(run_ids))
    missing = [i for i in ids if i not in by]
    if missing:
        raise KeyError(f"Not in this export: {', '.join(missing)}")
    return [by[i] for i in ids]


def save_selection(path: str | Path, source: str | Path, run_ids: List[str], name: str, settings: Optional[dict] = None) -> dict:
    """Write a named dataset (export + chosen runs + settings) to JSON for later re-analysis."""
    doc = {"name": name, "source": str(source), "run_ids": list(run_ids),
           "settings": clean_settings(settings) if settings else default_settings()}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(doc, indent=2))
    return doc


def load_selection(path: str | Path) -> dict:
    doc = json.loads(Path(path).read_text())
    doc["settings"] = clean_settings(doc.get("settings"))
    return doc


def with_settings(settings: dict, **groups) -> dict:
    """Copy of ``settings`` with groups overridden, e.g. ``with_settings(s, strokes={"speed_thresh": 5})``."""
    s = copy.deepcopy(settings)
    for g, vals in groups.items():
        s.setdefault(g, {}).update(vals)
    return clean_settings(s)
