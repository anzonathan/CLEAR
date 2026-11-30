"""Find serves in an analysed run, judge each serve bounce against the rules, and time the gaps.

Works after the per-frame pass, on the same data the run writes out (track rows, bounces,
pose strokes, ball hits), so it runs inside the pipeline and on old runs alike.

Serve contact
-------------
A serve is a contact by a player standing behind their own baseline that starts a point:

* evidence of contact: an ``overhead`` pose stroke by that player, or a ball hit
  (direction change) attributed to them, while their feet are behind the baseline;
* start of a point: no bounce inside the court for ``dead_gap_s`` before the contact.
  Bounces behind the server's baseline do not count, so bouncing the ball before
  serving does not hide the serve.

Rules applied to the serve bounce
---------------------------------
* The server stands on one side of the centre mark; the ball must land in the
  diagonally opposite service box (singles box, lines are in).
* The first bounce after contact (within ``max_flight_s``) is judged. A bounce on the
  server's own half means the ball did not clear the net: fault.
* No bounce seen: ``uncertain``, never assumed in.
* A fault followed by another serve from the same player within ``second_serve_s``
  makes that one the second serve; two faults are a double fault.
* Serve side should alternate between points (deuce, ad, deuce...). A first serve from
  the same side as the previous point's serve is flagged ``same_side_as_last_point``
  (a scoring or side error, or a missed serve in between).

Timer
-----
``since_point_end_s`` runs from the last in-court bounce or hit of the previous point
to the serve contact. ITF rule: at most 25 s between points (``shot_clock_s``).
``since_first_serve_s`` is the gap between a fault and the second serve.

Court frame: metres, origin at the far-left doubles corner, x across (0..10.97), y along
(0..23.77, near baseline at 23.77). Player slot 1 is the near half, slot 2 the far half.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence

from src.calibration.court_geometry import SPEC
from src.faults.service_faults import ServiceFaultJudge

NEAR_BASELINE_Y = SPEC.length_m
FAR_BASELINE_Y = 0.0
CENTRE_X = SPEC.center_x_m
NET_Y = SPEC.net_y_m


@dataclass
class Serve:
    index: int
    frame: int
    time_s: float
    slot: int  # tracker slot of the server (1 near, 2 far)
    serving_end: str  # "near" | "far"
    side: str  # "deuce" | "ad" (from the server's own view)
    court_side: str  # "right" | "left" as court x above / below the centre mark
    server_xy_m: List[float]
    evidence: List[str]
    serve_number: int  # 1 or 2
    status: str  # "in" | "fault" | "let" | "uncertain"
    reason: str
    target_box: str
    bounce_frame: Optional[int] = None
    bounce_xy_m: Optional[List[float]] = None
    margin_cm: Optional[float] = None
    closest_line: Optional[str] = None
    speed_kmh: Optional[float] = None
    confidence: float = 0.0
    double_fault: bool = False
    since_point_end_s: Optional[float] = None
    since_first_serve_s: Optional[float] = None
    over_shot_clock: bool = False
    same_side_as_last_point: bool = False
    flags: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _f(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None  # drop NaN


def _in_court(x: float, y: float, margin: float = 0.5) -> bool:
    return -margin <= x <= SPEC.doubles_width_m + margin and -margin <= y <= SPEC.length_m + margin


class ServeDetector:
    def __init__(
        self,
        fps: float,
        court_mode: str = "singles",
        doubt_zone_cm: float = 15.0,
        reproj_uncertainty_cm: float = 3.5,
        baseline_tol_m: float = 0.6,
        dead_gap_s: float = 2.5,
        max_flight_s: float = 1.6,
        merge_s: float = 0.6,
        second_serve_s: float = 35.0,
        shot_clock_s: float = 25.0,
        lateral_margin_m: float = 1.5,
    ) -> None:
        self.fps = max(1.0, float(fps))
        self.court_mode = court_mode
        self.doubt_zone_cm = doubt_zone_cm
        self.reproj_uncertainty_cm = reproj_uncertainty_cm
        self.baseline_tol_m = baseline_tol_m
        self.dead_gap_s = dead_gap_s
        self.max_flight_s = max_flight_s
        self.merge_s = merge_s
        self.second_serve_s = second_serve_s
        self.shot_clock_s = shot_clock_s
        self.lateral_margin_m = lateral_margin_m
        self.judge = ServiceFaultJudge(court_mode="singles")

    # -------------------------------------------------------------- positions
    def _positions(self, rows: Iterable[dict]) -> Dict[int, Dict[int, tuple]]:
        pos: Dict[int, Dict[int, tuple]] = {1: {}, 2: {}}
        for r in rows:
            fi = int(r["frame_idx"])
            for s in (1, 2):
                x, y = _f(r.get(f"p{s}_x_m")), _f(r.get(f"p{s}_y_m"))
                if x is not None and y is not None:
                    pos[s][fi] = (x, y)
        return pos

    @staticmethod
    def _near(pos: Dict[int, tuple], frame: int, window: int) -> Optional[tuple]:
        for d in range(window + 1):
            for f in (frame - d, frame + d):
                if f in pos:
                    return pos[f]
        return None

    def _behind_baseline(self, slot: int, xy: tuple) -> bool:
        x, y = xy
        if not (-self.lateral_margin_m <= x <= SPEC.doubles_width_m + self.lateral_margin_m):
            return False
        if slot == 1:
            return y >= NEAR_BASELINE_Y - self.baseline_tol_m
        return y <= FAR_BASELINE_Y + self.baseline_tol_m

    # -------------------------------------------------------------- main
    def detect(
        self,
        rows: Sequence[dict],
        bounces: Sequence[dict],
        pose_strokes: Sequence[dict] = (),
        ball_hits: Sequence[dict] = (),
    ) -> List[Serve]:
        pos = self._positions(rows)
        win = max(1, int(round(0.25 * self.fps)))
        bounces = sorted(bounces, key=lambda b: int(b["frame_idx"]))

        # 1. contact candidates: (frame, slot, evidence)
        cands: List[tuple] = []
        for st in pose_strokes:
            if st.get("stroke") == "overhead" and int(st.get("player_id", 0)) in (1, 2):
                cands.append((int(st["frame"]), int(st["player_id"]), "overhead_pose"))
        for h in ball_hits:
            pid = int(h.get("player_id", 0))
            if pid in (1, 2):
                cands.append((int(h["frame_idx"]), pid, "ball_hit"))
        cands.sort()

        # With pose available, a serve needs the overhead swing: a ball hit alone from behind
        # the baseline is usually a groundstroke. Without pose, the ball hit is all there is.
        need_pose = any(ev == "overhead_pose" for _, _, ev in cands) or bool(pose_strokes)

        merged: List[dict] = []
        gap = int(round(self.merge_s * self.fps))
        for frame, slot, ev in cands:
            xy = self._near(pos[slot], frame, win)
            if xy is None or not self._behind_baseline(slot, xy):
                continue
            last = merged[-1] if merged else None
            if last and last["slot"] == slot and frame - last["frame"] <= gap:
                if ev not in last["evidence"]:
                    last["evidence"].append(ev)
                if ev == "ball_hit":  # the ball hit marks the contact frame best
                    last["frame"], last["xy"] = frame, xy
                continue
            merged.append({"frame": frame, "slot": slot, "xy": xy, "evidence": [ev]})

        # in-court activity (bounces + hits) marks the rally; the dead gap must precede a serve
        def server_side_behind(b: dict, slot: int) -> bool:
            y = float(b["y_m"])
            return y > NEAR_BASELINE_Y if slot == 1 else y < FAR_BASELINE_Y

        activity = sorted(
            [int(b["frame_idx"]) for b in bounces if _in_court(float(b["x_m"]), float(b["y_m"]))]
            + [int(h["frame_idx"]) for h in ball_hits]
        )
        dead = int(round(self.dead_gap_s * self.fps))
        flight = int(round(self.max_flight_s * self.fps))

        serves: List[Serve] = []
        last_point_side: Optional[str] = None
        if need_pose:
            merged = [c for c in merged if "overhead_pose" in c["evidence"]]
        for c in merged:
            f0, slot = c["frame"], c["slot"]
            prior = [b for b in bounces if f0 - dead <= int(b["frame_idx"]) < f0
                     and _in_court(float(b["x_m"]), float(b["y_m"]))
                     and not server_side_behind(b, slot)]
            prior_hits = [h for h in ball_hits if f0 - dead <= int(h["frame_idx"]) < f0 - gap]
            if prior or prior_hits:
                continue  # mid-rally overhead or hit: not a serve
            if serves and f0 - serves[-1].frame <= dead:
                continue  # the same serve seen twice

            serving_end = "near" if slot == 1 else "far"
            x = c["xy"][0]
            court_side = "right" if x > CENTRE_X else "left"
            deuce = (serving_end == "near" and x > CENTRE_X) or (serving_end == "far" and x < CENTRE_X)
            side = "deuce" if deuce else "ad"

            bounce = next((b for b in bounces if f0 < int(b["frame_idx"]) <= f0 + flight), None)
            s = self._judge(len(serves), f0, slot, serving_end, side, court_side, c, bounce)

            prev = serves[-1] if serves else None
            if (prev and prev.slot == slot and prev.serve_number == 1 and prev.status == "fault"
                    and (f0 - prev.frame) / self.fps <= self.second_serve_s):
                s.serve_number = 2
                s.since_first_serve_s = round((f0 - prev.frame) / self.fps, 2)
                if s.side != prev.side:
                    s.flags.append("second_serve_from_other_side")
                if s.status == "fault":
                    s.double_fault = True
            else:
                before = [a for a in activity if a < f0 - gap]
                if before:
                    s.since_point_end_s = round((f0 - before[-1]) / self.fps, 2)
                    s.over_shot_clock = s.since_point_end_s > self.shot_clock_s
                if last_point_side is not None and last_point_side == side and prev and prev.slot == slot:
                    s.same_side_as_last_point = True
                last_point_side = side
            serves.append(s)
        return serves

    def _judge(self, index, f0, slot, serving_end, side, court_side, c, bounce) -> Serve:
        # ServiceFaultJudge picks the diagonal box from the court side of the server
        from src.faults.service_faults import _service_mode

        box = _service_mode(serving_end, court_side)
        s = Serve(
            index=index,
            frame=f0,
            time_s=round(f0 / self.fps, 3),
            slot=slot,
            serving_end=serving_end,
            side=side,
            court_side=court_side,
            server_xy_m=[round(c["xy"][0], 2), round(c["xy"][1], 2)],
            evidence=list(c["evidence"]),
            serve_number=1,
            status="uncertain",
            reason="No bounce seen after the serve",
            target_box=box,
        )
        if bounce is None:
            return s
        bx, by = float(bounce["x_m"]), float(bounce["y_m"])
        s.bounce_frame = int(bounce["frame_idx"])
        s.bounce_xy_m = [round(bx, 3), round(by, 3)]
        s.speed_kmh = _f(bounce.get("speed_kmh"))
        own_half = by > NET_Y if serving_end == "near" else by < NET_Y
        conf = float(bounce.get("confidence", 1.0) or 0.0)
        if own_half:
            s.status, s.reason, s.confidence = "fault", "Ball did not clear the net (bounced on the server's half)", conf
            return s
        ev = self.judge.evaluate(
            frame_idx=s.bounce_frame,
            bounce_xy_m=(bx, by),
            serving_end=serving_end,  # type: ignore[arg-type]
            service_side=court_side,  # type: ignore[arg-type]
            is_serve=True,
            player_id=slot,
            observation_confidence=max(0.0, min(1.0, conf)),
            doubt_zone_cm=self.doubt_zone_cm,
            reproj_uncertainty_cm=self.reproj_uncertainty_cm,
        )
        from src.calibration.court_geometry import evaluate_court_point

        res = evaluate_court_point(x_m=bx, y_m=by, mode=box, target_half="full",  # type: ignore[arg-type]
                                   doubt_zone_cm=self.doubt_zone_cm,
                                   reproj_uncertainty_cm=self.reproj_uncertainty_cm)
        s.margin_cm = float(res["signed_margin_cm"])
        s.closest_line = str(res["closest_line"])
        s.confidence = float(ev.confidence)
        s.reason = ev.reason
        s.status = {"fault": "fault", "no_fault": "in"}.get(ev.status, "uncertain")
        if ev.fault_type == "let":
            s.status = "let"
        if res.get("in_doubt_zone"):
            s.flags.append("close_call")
        return s


def serve_summary(serves: Sequence[Serve], shot_clock_s: float = 25.0) -> dict:
    def pct(a, b):
        return round(100.0 * a / b, 1) if b else None

    out: Dict[str, dict] = {}
    for slot in ("all", "1", "2"):
        ss = [s for s in serves if slot == "all" or str(s.slot) == slot]
        first = [s for s in ss if s.serve_number == 1 and s.status in ("in", "fault")]
        second = [s for s in ss if s.serve_number == 2 and s.status in ("in", "fault")]
        gaps = [s.since_point_end_s for s in ss if s.since_point_end_s is not None]
        speeds = [s.speed_kmh for s in ss if s.speed_kmh]
        out[slot] = {
            "serves": len(ss),
            "first_serves": len([s for s in ss if s.serve_number == 1]),
            "first_in": sum(1 for s in first if s.status == "in"),
            "first_in_pct": pct(sum(1 for s in first if s.status == "in"), len(first)),
            "second_serves": len([s for s in ss if s.serve_number == 2]),
            "second_in_pct": pct(sum(1 for s in second if s.status == "in"), len(second)),
            "double_faults": sum(1 for s in ss if s.double_fault),
            "faults": sum(1 for s in ss if s.status == "fault"),
            "uncertain": sum(1 for s in ss if s.status == "uncertain"),
            "lets": sum(1 for s in ss if s.status == "let"),
            "deuce": sum(1 for s in ss if s.side == "deuce"),
            "ad": sum(1 for s in ss if s.side == "ad"),
            "avg_between_points_s": round(sum(gaps) / len(gaps), 1) if gaps else None,
            "max_between_points_s": max(gaps) if gaps else None,
            "over_shot_clock": sum(1 for s in ss if s.over_shot_clock),
            "max_bounce_speed_kmh": max(speeds) if speeds else None,
        }
    out["shot_clock_s"] = shot_clock_s
    return out


def detect_serves(rows, bounces, pose_strokes=(), ball_hits=(), fps=30.0, **kw) -> dict:
    """Serves plus summary as plain dicts (what the pipeline writes to ``serves.json``)."""
    det = ServeDetector(fps=fps, **kw)
    serves = det.detect(rows, bounces, pose_strokes, ball_hits)
    return {
        "experimental": True,
        "method": "overhead pose or ball hit behind the baseline, after a dead ball",
        "serves": [s.to_dict() for s in serves],
        "summary": serve_summary(serves, det.shot_clock_s),
    }
