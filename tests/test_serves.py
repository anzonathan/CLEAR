"""Serve detection and service-box rules on synthetic run data."""

from src.serve import detect_serves

FPS = 30.0


def rows_with(server_slot, xy, frames, other=(5.5, 6.0)):
    out = []
    for f in frames:
        r = {"frame_idx": f}
        for s in (1, 2):
            x, y = xy if s == server_slot else other
            r[f"p{s}_x_m"], r[f"p{s}_y_m"] = x, y
        out.append(r)
    return out


def bounce(frame, x, y, conf=0.9):
    return {"frame_idx": frame, "x_m": x, "y_m": y, "confidence": conf, "speed_kmh": 120.0}


def overhead(frame, pid):
    return {"frame": frame, "player_id": pid, "stroke": "overhead"}


def test_near_deuce_serve_in_far_left_box():
    # near server right of the centre mark (deuce), ball lands in the far-left service box
    rows = rows_with(1, (7.0, 24.2), range(0, 200), other=(4.0, -0.5))
    out = detect_serves(rows, [bounce(130, 3.5, 9.0)], [overhead(110, 1)], fps=FPS)
    (s,) = out["serves"]
    assert s["side"] == "deuce" and s["serving_end"] == "near"
    assert s["target_box"] == "service_far_left"
    assert s["status"] == "in" and s["serve_number"] == 1
    assert out["summary"]["all"]["first_in_pct"] == 100.0


def test_wrong_box_then_double_fault_and_timer():
    rows = rows_with(1, (7.0, 24.2), range(0, 1500), other=(4.0, -0.5))
    bounces = [
        bounce(30, 5.0, 20.0),     # end of the previous point, in court
        bounce(330, 8.0, 9.0),     # first serve lands in the wrong (far-right) box
        bounce(630, 3.5, 3.0),     # second serve long, behind the service line
    ]
    out = detect_serves(rows, bounces, [overhead(310, 1), overhead(610, 1)], fps=FPS)
    first, second = out["serves"]
    assert first["status"] == "fault" and first["serve_number"] == 1
    assert first["since_point_end_s"] == round((310 - 30) / FPS, 2)
    assert second["serve_number"] == 2 and second["status"] == "fault" and second["double_fault"]
    assert second["since_first_serve_s"] == 10.0
    assert out["summary"]["all"]["double_faults"] == 1


def test_mid_rally_overhead_is_not_a_serve_and_net_fault():
    rows = rows_with(2, (3.0, -0.3), range(0, 900), other=(5.0, 24.0))
    bounces = [
        bounce(95, 4.0, 2.0),     # rally ball bounced in the far half just before the overhead
        bounce(640, 6.0, 8.0),    # serve from the far end dumped on its own half: net
    ]
    pose = [overhead(110, 2), overhead(620, 2)]
    out = detect_serves(rows, bounces, pose, fps=FPS)
    (s,) = out["serves"]
    assert s["frame"] == 620 and s["serving_end"] == "far" and s["side"] == "deuce"
    assert s["status"] == "fault" and "clear the net" in s["reason"]


def test_far_ad_serve_lands_near_left_box_and_no_bounce_uncertain():
    rows = rows_with(2, (7.5, -0.4), range(0, 900), other=(5.0, 24.0))
    out = detect_serves(rows, [bounce(130, 3.0, 15.0)], [overhead(110, 2), overhead(700, 2)], fps=FPS)
    first, later = out["serves"]
    assert first["side"] == "ad" and first["target_box"] == "service_near_left" and first["status"] == "in"
    assert later["status"] == "uncertain"


def test_shot_clock_flag_and_ball_hits_without_pose():
    rows = rows_with(1, (4.0, 24.0), range(0, 1500), other=(6.0, -0.5))
    bounces = [bounce(10, 5.0, 5.0), bounce(1000, 8.0, 9.0)]
    hits = [{"frame_idx": 985, "player_id": 1}]
    out = detect_serves(rows, bounces, [], hits, fps=FPS)
    (s,) = out["serves"]
    assert s["evidence"] == ["ball_hit"] and s["side"] == "ad" and s["status"] == "in"
    assert s["over_shot_clock"] and s["since_point_end_s"] > 25
