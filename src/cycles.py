"""Improvement cycles: every analysis run is filed under the code version that produced it.

Layout under the data volume::

    <data>/cycles/<cycle_id>/cycle.json            commit, fingerprint, first/last seen, label, notes
    <data>/cycles/<cycle_id>/runs/<stamp>_<game>_<run>.json   stages.json + where it came from

A cycle id is the vision-code fingerprint (``src.stages.code_version``), so a redeploy of
the same code adds runs to the same cycle and any change to ``src/`` starts a new one.
Nothing is overwritten: re-analysing a clip under the same code adds another run file.
``report`` aggregates cycles into rows for the write-up (JSON, Markdown or CSV).
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

SAFE = re.compile(r"[^A-Za-z0-9_.-]+")

# (label, path in stages.json, how to combine runs)
METRICS = [
    ("Runs", None, "count"),
    ("Video (min)", "seconds_of_video", "sum_min"),
    ("Processing fps", "timing.processing_fps", "mean"),
    ("Detect ms/frame", "timing.per_stage_ms_per_frame.detect", "mean"),
    ("Pose ms/frame", "timing.per_stage_ms_per_frame.pose_strokes", "mean"),
    ("Calib error (cm)", "calibration.reproj_error_cm", "mean"),
    ("Calib leave-one-out (cm)", "calibration.loo_error_cm", "mean"),
    ("Ball candidates / frame", "detection.ball_candidates_per_frame", "mean"),
    ("Frames with >1 ball cand. %", "detection.frames_with_multiple_ball_candidates_pct", "mean"),
    ("Ball detected %", "ball_tracking.detected_frames_pct", "mean"),
    ("Ball coverage %", "ball_tracking.coverage_pct", "mean"),
    ("Ball track segments", "ball_tracking.track_segments", "sum"),
    ("P1 coverage %", "player_tracking.1.coverage_pct", "mean"),
    ("P2 coverage %", "player_tracking.2.coverage_pct", "mean"),
    ("Bounces", "bounces.total", "sum"),
    ("Bounces / min", "bounces.per_minute", "mean"),
    ("Doubt-zone calls", "bounces.doubt_zone", "sum"),
    ("Strokes", "strokes.total", "sum"),
    ("Serves", "serves.serves", "sum"),
    ("1st serve in %", "serves.first_in_pct", "mean"),
    ("Double faults", "serves.double_faults", "sum"),
    ("Serves uncertain", "serves.uncertain", "sum"),
    ("Avg between points (s)", "serves.avg_between_points_s", "mean"),
    ("Over 25 s", "serves.over_shot_clock", "sum"),
    ("Serve recall vs GT %", "serves.vs_ground_truth.recall_pct", "mean"),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _get(d: dict, path: str):
    cur = d
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def root(data_dir: Path | str) -> Path:
    return Path(data_dir) / "cycles"


def record_run(data_dir: Path | str, stages: dict, source: dict) -> Path:
    """File one run's stages under its cycle; returns the run file."""
    code = stages.get("code") or {}
    cid = SAFE.sub("_", code.get("fingerprint") or "unknown")
    cdir = root(data_dir) / cid
    (cdir / "runs").mkdir(parents=True, exist_ok=True)
    meta_path = cdir / "cycle.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {
        "id": cid, "fingerprint": code.get("fingerprint"), "commits": [], "first_seen": _now(),
        "label": "", "notes": "",
    }
    if code.get("commit") and code["commit"] not in meta["commits"]:
        meta["commits"].append(code["commit"])
    meta["last_seen"] = _now()
    meta_path.write_text(json.dumps(meta, indent=2))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    name = SAFE.sub("_", f"{stamp}_{source.get('game_id', 'x')}_{source.get('run_id', 'run')}") + ".json"
    path = cdir / "runs" / name
    path.write_text(json.dumps({"source": source, "recorded_at": _now(), "stages": stages}, indent=2))
    return path


def _load_runs(cdir: Path) -> List[dict]:
    out = []
    for p in sorted((cdir / "runs").glob("*.json")):
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return out


def list_cycles(data_dir: Path | str) -> List[dict]:
    r = root(data_dir)
    if not r.exists():
        return []
    out = []
    for cdir in r.iterdir():
        meta_path = cdir / "cycle.json"
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text())
        meta["runs"] = len(list((cdir / "runs").glob("*.json")))
        out.append(meta)
    out.sort(key=lambda m: m.get("first_seen", ""))
    return out


def update_cycle(data_dir: Path | str, cycle_id: str, label: Optional[str] = None, notes: Optional[str] = None) -> dict:
    meta_path = root(data_dir) / SAFE.sub("_", cycle_id) / "cycle.json"
    if not meta_path.is_file():
        raise KeyError(cycle_id)
    meta = json.loads(meta_path.read_text())
    if label is not None:
        meta["label"] = str(label)[:120]
    if notes is not None:
        meta["notes"] = str(notes)[:2000]
    meta_path.write_text(json.dumps(meta, indent=2))
    return meta


def runs(data_dir: Path | str, cycle_id: str) -> List[dict]:
    return _load_runs(root(data_dir) / SAFE.sub("_", cycle_id))


def _combine(values: List[float], how: str):
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    if how == "count":
        return len(values)
    if not vals:
        return None
    if how == "sum":
        return round(sum(vals), 2)
    if how == "sum_min":
        return round(sum(vals) / 60.0, 2)
    return round(sum(vals) / len(vals), 2)


def report(data_dir: Path | str, cycle_ids: Optional[Iterable[str]] = None,
           game_ids: Optional[Iterable[str]] = None) -> dict:
    """One column per cycle, one row per metric. ``game_ids`` keeps only runs of those games,
    so cycles are compared on the same clips."""
    cycles = list_cycles(data_dir)
    if cycle_ids:
        wanted = list(cycle_ids)
        cycles = sorted([c for c in cycles if c["id"] in wanted], key=lambda c: wanted.index(c["id"]))
    games = set(game_ids or [])
    cols = []
    for c in cycles:
        rs = [r for r in runs(data_dir, c["id"]) if not games or r.get("source", {}).get("game_id") in games]
        values = {}
        for label, path, how in METRICS:
            values[label] = _combine([None] * len(rs) if path is None else [_get(r["stages"], path) for r in rs], how)
        cols.append({"cycle": c, "values": values, "runs": len(rs)})
    return {"metrics": [m[0] for m in METRICS], "columns": cols}


def _name(c: dict) -> str:
    label = c.get("label") or ""
    commit = (c.get("commits") or [None])[-1]
    tag = commit[:7] if commit else c["id"][:7]
    return f"{label} ({tag})" if label else tag


def to_markdown(rep: dict) -> str:
    cols = rep["columns"]
    head = "| Metric | " + " | ".join(_name(c["cycle"]) for c in cols) + " |"
    sep = "|---|" + "---|" * len(cols)
    lines = [head, sep]
    for m in rep["metrics"]:
        cells = ["—" if c["values"].get(m) is None else f"{c['values'][m]:g}" for c in cols]
        lines.append(f"| {m} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def to_csv(rep: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["metric"] + [_name(c["cycle"]) for c in rep["columns"]])
    for m in rep["metrics"]:
        w.writerow([m] + ["" if c["values"].get(m) is None else c["values"][m] for c in rep["columns"]])
    return buf.getvalue()
