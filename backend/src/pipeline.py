"""End-to-end CLEAR video processing pipeline (Detection -> Tracking -> Bounce Judge -> Score -> HUD)."""

from __future__ import annotations

import csv
import json
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Dict, List, Literal, Optional, Tuple
import cv2
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from src.calibration.court_geometry import COURT_LINES_M, SPEC
from src.calibration.homography import CameraDriftMonitor, CourtCalibrator
from src.calibration.virtual_court import VirtualCourtRenderer
from src.detect.detector import HybridTennisDetector
from src.faults.fault_events import FaultEvent
from src.faults.foot_faults import FootFaultJudge
from src.faults.service_faults import ServiceFaultJudge
from src.judge.bounce_judge import BounceJudge
from src.judge.hud_renderer import BroadcastHUDRenderer
from src.orientation import ensure_landscape, landscape_size
from src.score.score_engine import TennisScoreEngine
from src.track.ball_tracker import BallState, KalmanBallTracker
from src.track.player_tracker import PlayerTracker
from src.strokes.stroke_detector import StrokeDetector, stroke_summary
from src.serve.serve_detector import detect_serves
from src.stages import build_stages


TRACK_BALL_FIELDS = (
    ("ball_u", "u"),
    ("ball_v", "v"),
    ("ball_x_m", "court_x_m"),
    ("ball_y_m", "court_y_m"),
    ("ball_speed_kmh", "speed_kmh"),
    ("ball_conf", "conf"),
)
TRACK_COLUMNS = (
    ["frame_idx", "t_s", "ball_state"]
    + [k for k, _ in TRACK_BALL_FIELDS]
    + [f"p{pid}_{f}" for pid in (1, 2) for f in ("u", "v", "x_m", "y_m", "speed_kmh", "conf")]
)


def write_tracks_csv(path: Path, rows: List[Dict[str, object]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=TRACK_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in TRACK_COLUMNS})


class ClearPipeline:
    """Runs complete CLEAR pipeline on frames or video files."""

    def __init__(
        self,
        calibrator: Optional[CourtCalibrator] = None,
        court_mode: Literal["singles", "doubles"] = "singles",
        detector_mode: Literal["hybrid", "yolo", "classical"] = "hybrid",
        fps: float = 60.0,
        doubt_zone_cm: float = 15.0,
        use_3frame_temporal: bool = True,
        use_parabolic_refinement: bool = True,
    ) -> None:
        self.fps = max(1.0, float(fps))
        self.court_mode: Literal["singles", "doubles"] = court_mode
        self.doubt_zone_cm = doubt_zone_cm
        self.calibrator = calibrator or CourtCalibrator.from_default_camera_geometry()
        self.virtual_court = VirtualCourtRenderer(
            calibrator=self.calibrator,
            court_mode=court_mode,
            doubt_zone_cm=doubt_zone_cm,
        )
        self.detector = HybridTennisDetector(
            mode=detector_mode,
            use_3frame_temporal=use_3frame_temporal,
        )
        self.ball_tracker = KalmanBallTracker(fps=self.fps)
        self.player_tracker = PlayerTracker(fps=self.fps)
        self.bounce_judge = BounceJudge(
            court_mode=court_mode,
            doubt_zone_cm=doubt_zone_cm,
            use_parabolic_refinement=use_parabolic_refinement,
        )
        self.score_engine = TennisScoreEngine()
        self.drift_monitor = CameraDriftMonitor()
        self.hud = BroadcastHUDRenderer(
            calibrator=self.calibrator,
            virtual_court=self.virtual_court,
        )
        self.foot_fault_judge = FootFaultJudge(court_mode=court_mode)
        self.service_fault_judge = ServiceFaultJudge(court_mode=court_mode)
        self.fault_events: List[FaultEvent] = []
        self._gt_by_frame: Dict[int, dict] = {}
        # Serve windows from GT (contact/end frames + side). Used only to know WHEN a
        # serve is happening; the bounce position judged comes from the tracker.
        self._serves: List[dict] = []
        self._serves_done: set[int] = set()
        self._serving_end: str = "near"
        # Pose-based stroke analysis; only active inside run_video (offline analysis).
        self.pose_estimator = None
        self.stroke_detector: Optional[StrokeDetector] = None
        # Per-stage wall time and counters for stages.json (reset by run_video).
        self._timing: Dict[str, float] = {}
        self._counts: Dict[str, int] = {}

    def _tick(self, stage: str, t0: float) -> float:
        t1 = time.perf_counter()
        self._timing[stage] = self._timing.get(stage, 0.0) + (t1 - t0)
        return t1

    def process_frame(
        self,
        frame_bgr: np.ndarray,
        frame_idx: int,
    ) -> Tuple[np.ndarray, Optional[BallState]]:
        """Process single video frame and return annotated BGR frame + current BallState."""
        t = time.perf_counter()
        drift_px, is_drifted = self.drift_monitor.update(frame_bgr)
        dets = self.detector.detect(frame_bgr, frame_idx=frame_idx, calibrator=self.calibrator)
        t = self._tick("detect", t)
        n_balls = len(dets.balls)
        c = self._counts
        c["ball_candidates"] = c.get("ball_candidates", 0) + n_balls
        c["frames_with_ball"] = c.get("frames_with_ball", 0) + (n_balls > 0)
        c["frames_multi_ball"] = c.get("frames_multi_ball", 0) + (n_balls > 1)
        c["people"] = c.get("people", 0) + len(dets.players)

        ball_state = self.ball_tracker.update(
            frame_idx=frame_idx,
            candidates=dets.balls,
            calibrator=self.calibrator,
        )
        t = self._tick("ball_track", t)
        players = self.player_tracker.update(
            frame_idx=frame_idx,
            detections=dets.players,
            calibrator=self.calibrator,
        )
        self.last_players = players
        t = self._tick("player_track", t)
        self._update_strokes(frame_bgr, frame_idx, players)
        t = self._tick("pose_strokes", t)

        new_bounce = self.bounce_judge.update(
            ball_history=self.ball_tracker.history,
            players=players,
            calibrator=self.calibrator,
        )
        if new_bounce is not None:
            self.score_engine.register_bounce(
                is_in=new_bounce.is_in,
                court_half=new_bounce.court_half,
                frame_idx=new_bounce.frame_idx,
            )
            t = self._tick("bounce", t)
            self._evaluate_service_fault(new_bounce)
        else:
            t = self._tick("bounce", t)

        self._evaluate_foot_faults(frame_idx)
        t = self._tick("faults", t)

        annotated = self.hud.render(
            frame_bgr=frame_bgr,
            frame_idx=frame_idx,
            ball_state=ball_state,
            ball_trail=self.ball_tracker.trail,
            players=players,
            bounces=self.bounce_judge.bounces,
            strokes=self.bounce_judge.strokes,
            score_engine=self.score_engine,
            drift_px=drift_px,
            is_drifted=is_drifted,
        )
        self._tick("render", t)
        return annotated, ball_state

    def _load_gt(self, video_path: Path) -> None:
        """Load synthetic GT if present (same stem + _gt.json).

        There is deliberately NO fallback to the demo GT: an unrelated uploaded
        video must not inherit the synthetic clip's serve/fault events.
        """
        self._gt_by_frame = {}
        self._serves = []
        self._serves_done = set()
        self._serving_end = "near"
        gt_file = video_path.with_name(video_path.stem + "_gt.json")
        if not gt_file.exists():
            return
        data = json.loads(gt_file.read_text(encoding="utf-8"))
        self._gt_by_frame = {int(f["frame_idx"]): f for f in data.get("frames", [])}
        serve = data.get("serve") or {}
        self._serving_end = serve.get("serving_end") or "near"
        self._serves = [
            s for s in serve.get("serve_segments", []) if s.get("is_serve")
        ]

    def _evaluate_service_fault(self, bounce) -> None:
        """Judge the first tracked bounce inside each serve window against its service box."""
        for seg in self._serves:
            idx = int(seg["serve_idx"])
            if idx in self._serves_done:
                continue
            if not (int(seg["f_contact"]) <= int(bounce.frame_idx) <= int(seg["f_end"])):
                continue

            event = self.service_fault_judge.evaluate(
                frame_idx=int(bounce.frame_idx),
                bounce_xy_m=(float(bounce.x_m), float(bounce.y_m)),
                serving_end=self._serving_end,
                service_side=seg["service_side"],
                is_serve=True,
                # Net-cord contact cannot be detected from video yet; the synthetic GT
                # supplies it so lets can be rendered/tested.
                net_cord=seg.get("net_touch_frame") is not None,
                player_id=int(seg.get("hitter_id", 1)),
                observation_confidence=1.0,
                doubt_zone_cm=self.doubt_zone_cm,
                reproj_uncertainty_cm=float(self.calibrator.reproj_error_cm),
            )
            self.fault_events.append(event)
            self._serves_done.add(idx)
            return

    def _finalize_service_faults(self) -> None:
        """Any serve with no tracked bounce is reported as uncertain, never assumed legal."""
        for seg in self._serves:
            idx = int(seg["serve_idx"])
            if idx in self._serves_done:
                continue
            self.fault_events.append(
                FaultEvent(
                    fault_type="service_fault",
                    status="uncertain",
                    frame_idx=int(seg["f_bounce"]),
                    reason="Serve bounce was not tracked; cannot judge service box",
                    confidence=0.0,
                    player_id=int(seg.get("hitter_id", 1)),
                )
            )
            self._serves_done.add(idx)

    def _evaluate_foot_faults(self, frame_idx: int) -> None:
        """Call FootFaultJudge when GT marks a pre-contact serve."""
        gt = self._gt_by_frame.get(frame_idx)
        if not gt:
            return
        if not gt.get("service_motion_active") or not gt.get("pre_contact"):
            return

        server_id = gt.get("server_id")
        if server_id is None:
            return

        if int(server_id) == 1:
            left = gt.get("p1_left_foot_xy_m")
            right = gt.get("p1_right_foot_xy_m")
        else:
            left = gt.get("p2_left_foot_xy_m")
            right = gt.get("p2_right_foot_xy_m")

        if not left or not right:
            return

        event = self.foot_fault_judge.evaluate(
            frame_idx=frame_idx,
            serving_end=gt["serving_end"],
            left_foot_xy_m=(float(left[0]), float(left[1])),
            right_foot_xy_m=(float(right[0]), float(right[1])),
            service_motion_active=True,
            pre_contact=True,
            service_side=gt.get("service_side"),
            player_id=int(server_id),
            observation_confidence=1.0,
        )
        self.fault_events.append(event)

    def run_video(
        self,
        video_path: str | Path,
        out_dir: str | Path,
        max_frames: Optional[int] = None,
        start_frame: int = 0,
        end_frame: Optional[int] = None,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, object]:
        """Run pipeline on a video file and write annotated video, JSON logs, tracks and court chart.

        ``progress(done, total)`` is called every few frames; raising from it stops the run
        (used to cancel analysis jobs).

        ``start_frame``/``end_frame`` (end exclusive) restrict analysis to one segment of the
        video. Frame indices in every output stay absolute to the source video, so bounces and
        tracks line up with the original timeline.
        """
        in_path = Path(video_path)
        if not in_path.exists():
            raise FileNotFoundError(f"Video file not found: {in_path}")

        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)

        self._load_gt(in_path)
        self.fault_events = []
        self._timing = {}
        self._counts = {}
        self._start_strokes()

        cap = cv2.VideoCapture(str(in_path))
        if not cap.isOpened():
            raise RuntimeError(f"Could not open video: {in_path}")

        fps = cap.get(cv2.CAP_PROP_FPS) or 60.0
        self.fps = float(fps)
        self.ball_tracker.fps = self.fps
        self.player_tracker.fps = self.fps
        if self.stroke_detector is not None:
            self.stroke_detector.fps = self.fps

        w, h = landscape_size(
            int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
            int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
        )

        video_out_file = out_path / "annotated_rally.mp4"
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(video_out_file), fourcc, self.fps, (w, h))

        n_source = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        start_frame = max(0, int(start_frame))
        if start_frame > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

        track_rows: List[Dict[str, object]] = []
        self.last_players = {}
        frame_idx = start_frame
        processed = 0
        stop = n_source if end_frame is None else (min(end_frame, n_source) if n_source else end_frame)
        total = max(0, (stop or 0) - start_frame)
        if max_frames is not None:
            total = min(total, max_frames) if total else max_frames
        try:
            if progress is not None:
                progress(0, total)
            while True:
                if end_frame is not None and frame_idx >= end_frame:
                    break
                if max_frames is not None and processed >= max_frames:
                    break
                t = time.perf_counter()
                ret, frame = cap.read()
                if not ret:
                    break

                frame = ensure_landscape(frame)
                self._tick("decode", t)
                annotated, ball_state = self.process_frame(frame, frame_idx=frame_idx)
                t = time.perf_counter()
                writer.write(annotated)
                self._tick("write", t)
                track_rows.append(self._track_row(frame_idx, ball_state))
                frame_idx += 1
                processed += 1
                if progress is not None and processed % 15 == 0:
                    progress(processed, total)
        finally:
            cap.release()
            writer.release()
        if progress is not None:
            progress(processed, total)
        self._finalize_service_faults()

        report = self.build_report(total_frames=processed, video_out_path=str(video_out_file))
        report["segment"] = {
            "start_frame": start_frame,
            "end_frame": frame_idx,
            "start_s": round(start_frame / self.fps, 3),
            "end_s": round(frame_idx / self.fps, 3),
            "source_frames": n_source,
            "source": in_path.name,
        }
        serves = self._detect_serves(track_rows, report)
        (out_path / "serves.json").write_text(json.dumps(serves, indent=2), encoding="utf-8")
        report["stages"] = build_stages(
            frames=processed,
            fps=self.fps,
            timings_s=self._timing,
            counts=self._counts,
            rows=track_rows,
            report=report,
            serves=serves,
            serve_gt=[int(sg["f_contact"]) for sg in self._serves] if self._serves else None,
        )
        (out_path / "stages.json").write_text(json.dumps(report["stages"], indent=2), encoding="utf-8")
        write_tracks_csv(out_path / "tracks.csv", track_rows)
        (out_path / "bounces.json").write_text(
            json.dumps([b.to_dict() for b in self.bounce_judge.bounces], indent=2),
            encoding="utf-8",
        )
        if self.stroke_detector is not None:
            self.stroke_detector.save(out_path / "pose_keypoints.npz")
        (out_path / "strokes.json").write_text(
            json.dumps(self._strokes_list, indent=2),
            encoding="utf-8",
        )
        (out_path / "summary.json").write_text(
            json.dumps(report, indent=2),
            encoding="utf-8",
        )
        self.save_court_chart(out_path / "court_analytics.png")
        return report

    # ------------------------------------------------------------------ serves

    def _detect_serves(self, track_rows: List[Dict[str, object]], report: Dict[str, object]) -> dict:
        """Find serves and judge their bounces (``src.serve``); adds the calls to the report.

        With synthetic ground truth the GT serve windows keep driving the service-fault
        events (so existing benchmarks are unchanged) and the detected serves are only
        scored against them in stages.json.
        """
        try:
            serves = detect_serves(
                track_rows,
                [b.to_dict() for b in self.bounce_judge.bounces],
                getattr(self, "_strokes_list", []),
                [asdict(s) for s in self.bounce_judge.strokes],
                fps=self.fps,
                court_mode=self.court_mode,
                doubt_zone_cm=self.doubt_zone_cm,
                reproj_uncertainty_cm=float(self.calibrator.reproj_error_cm),
            )
        except Exception as exc:  # serve detection is extra; never fail the run on it
            print(f"[CLEAR] WARNING: serve detection failed ({exc}).", flush=True)
            return {"experimental": True, "error": str(exc), "serves": [], "summary": {}}
        if not self._serves:
            status = {"in": "no_fault", "fault": "fault", "let": "no_fault", "uncertain": "uncertain"}
            events = [
                FaultEvent(
                    fault_type="let" if s["status"] == "let" else "service_fault",
                    status=status[s["status"]],  # type: ignore[arg-type]
                    frame_idx=int(s["bounce_frame"] if s["bounce_frame"] is not None else s["frame"]),
                    reason=f"Serve {s['serve_number']} ({s['side']}): {s['reason']}",
                    confidence=float(s["confidence"]),
                    player_id=int(s["slot"]),
                ).to_dict()
                for s in serves["serves"]
            ]
            report["fault_events"] = list(report.get("fault_events", [])) + events
            report["service_faults"] = list(report.get("service_faults", [])) + events
        report["serves"] = {"count": len(serves["serves"]), "summary": serves["summary"], "experimental": True}
        return serves

    # ------------------------------------------------------------------ strokes

    def _start_strokes(self) -> None:
        from src.strokes.pose import load_pose_estimator

        self._strokes_list: List[dict] = []
        self.pose_estimator = load_pose_estimator(self.detector.device)
        self.stroke_detector = StrokeDetector(fps=self.fps) if self.pose_estimator is not None else None

    def _update_strokes(self, frame_bgr: np.ndarray, frame_idx: int, players) -> None:
        if self.pose_estimator is None or self.stroke_detector is None:
            return
        live = {pid: st for pid, st in players.items() if st.coast_frames == 0}
        if not live:
            return
        try:
            kps = self.pose_estimator.estimate(frame_bgr, {pid: st.bbox for pid, st in live.items()})
        except Exception as exc:  # never let pose failures break line calling
            print(f"[CLEAR] WARNING: pose estimation failed ({exc}); stroke analysis disabled.", flush=True)
            self.pose_estimator = None
            return
        for pid, st in live.items():
            self.stroke_detector.add(pid, frame_idx, kps.get(pid), st.court_half, st.court_xy_m)

    def _strokes_report(self) -> Dict[str, object]:
        if self.stroke_detector is None:
            self._strokes_list = getattr(self, "_strokes_list", [])
            return {"enabled": False, "count": 0, "by_player": {}}
        strokes = self.stroke_detector.detect()
        self._strokes_list = [st.to_dict() for st in strokes]
        return {
            "enabled": True,
            "experimental": True,
            "count": len(strokes),
            "by_player": {str(k): v for k, v in stroke_summary(strokes).items()},
        }

    def _track_row(self, frame_idx: int, ball: Optional[BallState]) -> Dict[str, object]:
        """One per-frame record of ball and player state for tracks.csv."""
        row: Dict[str, object] = {
            "frame_idx": frame_idx,
            "t_s": round(frame_idx / self.fps, 4),
            "ball_state": "none" if ball is None else ("predicted" if ball.is_predicted else "detected"),
        }
        for key, attr in TRACK_BALL_FIELDS:
            val = getattr(ball, attr) if ball is not None else None
            row[key] = None if val is None else round(float(val), 4)
        players = getattr(self, "last_players", {}) or {}
        for pid in (1, 2):
            p = players.get(pid)
            row[f"p{pid}_u"] = round(float(p.foot_uv[0]), 2) if p else None
            row[f"p{pid}_v"] = round(float(p.foot_uv[1]), 2) if p else None
            row[f"p{pid}_x_m"] = round(float(p.court_xy_m[0]), 4) if p else None
            row[f"p{pid}_y_m"] = round(float(p.court_xy_m[1]), 4) if p else None
            row[f"p{pid}_speed_kmh"] = round(float(p.speed_kmh), 2) if p else None
            row[f"p{pid}_conf"] = round(float(p.conf), 3) if p else None
        return row

    def build_report(
        self,
        total_frames: int,
        video_out_path: Optional[str] = None,
    ) -> Dict[str, object]:
        bounces = [b.to_dict() for b in self.bounce_judge.bounces]
        in_count = sum(1 for b in self.bounce_judge.bounces if b.is_in)
        out_count = len(bounces) - in_count
        doubt_count = sum(1 for b in self.bounce_judge.bounces if b.in_doubt_zone)
        speeds = [s.speed_kmh for s in self.ball_tracker.history if s.speed_kmh > 5.0]
        fault_dicts = [e.to_dict() for e in self.fault_events]
        strokes_report = self._strokes_report()

        return {
            "total_frames": total_frames,
            "fps": round(self.fps, 2),
            "court_mode": self.court_mode,
            "calibration": {
                "method": self.calibrator.method,
                "reproj_error_px": round(self.calibrator.reproj_error_px, 2),
                "reproj_error_cm": round(self.calibrator.reproj_error_cm, 2),
                "loo_error_cm": getattr(self.calibrator, "loo_error_cm", None),
                "anchors_px": {k: list(v) for k, v in self.calibrator.anchors_px.items()},
            },
            "ball_tracking": {
                "tracked_frames": len(self.ball_tracker.history),
                "coverage_pct": round(100.0 * len(self.ball_tracker.history) / max(1, total_frames), 1),
                "avg_speed_kmh": round(float(np.mean(speeds)), 1) if speeds else 0.0,
                "max_speed_kmh": round(float(np.max(speeds)), 1) if speeds else 0.0,
                "rally_strokes": len(self.bounce_judge.strokes),
            },
            "line_calling": {
                "total_bounces": len(bounces),
                "in_calls": in_count,
                "out_calls": out_count,
                "doubt_zone_calls": doubt_count,
                "bounces": bounces,
            },
            "fault_events": fault_dicts,
            "foot_faults": [
                e for e in fault_dicts
                if e.get("fault_type") == "foot_fault"
                and e.get("status") in ("fault", "no_fault")
            ],
            "service_faults": [
                e for e in fault_dicts
                if e.get("fault_type") in ("service_fault", "let")
            ],
            "players": self.player_tracker.get_summary_stats(),
            "strokes": strokes_report,
            "score": self.score_engine.to_dict(),
            "annotated_video": video_out_path,
        }

    def save_court_chart(self, out_file: str | Path) -> None:
        """Render publication-quality 2D court analytics chart (bounces, trajectories, player heatmaps)."""
        fig, axes = plt.subplots(1, 2, figsize=(11, 7.5), facecolor="#11161d")

        for ax in axes:
            ax.set_facecolor("#2b4c7e")
            rect = plt.Rectangle(
                (0, 0),
                SPEC.doubles_width_m,
                SPEC.length_m,
                facecolor="#b55435",
                alpha=0.88,
                zorder=1,
            )
            ax.add_patch(rect)
            for name, p1, p2, cat in COURT_LINES_M:
                lw = 2.2 if cat == "net" else 1.4
                ls = "--" if cat == "net" else "-"
                col = "#ffe066" if cat == "net" else "#ffffff"
                ax.plot([p1[0], p2[0]], [p1[1], p2[1]], color=col, linewidth=lw, linestyle=ls, zorder=2)

            ax.set_xlim(-1.5, SPEC.doubles_width_m + 1.5)
            ax.set_ylim(SPEC.length_m + 2.5, -2.5)
            ax.set_aspect("equal")
            ax.tick_params(colors="#cbd5e1", labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#475569")

        ax1 = axes[0]
        ax1.set_title("Ball Trajectory & Bounce Line Calls", color="#f8fafc", fontsize=11, pad=10)
        if self.ball_tracker.history:
            bx = [s.court_x_m for s in self.ball_tracker.history]
            by = [s.court_y_m for s in self.ball_tracker.history]
            ax1.plot(bx, by, color="#fde047", alpha=0.65, linewidth=1.5, zorder=3, label="Ball Flight")

        for b in self.bounce_judge.bounces:
            col = "#22c55e" if b.is_in else "#ef4444"
            edge = "#facc15" if b.in_doubt_zone else "#ffffff"
            ax1.scatter(
                [b.x_m],
                [b.y_m],
                s=95,
                c=col,
                edgecolors=edge,
                linewidths=1.8,
                zorder=5,
            )
            ax1.annotate(
                f"{b.call} ({b.signed_margin_cm:+.1f}cm)",
                (b.x_m, b.y_m),
                textcoords="offset points",
                xytext=(6, -6),
                color="#ffffff",
                fontsize=7.5,
                weight="bold",
                zorder=6,
            )

        ax2 = axes[1]
        ax2.set_title("Player Movement & Court Coverage", color="#f8fafc", fontsize=11, pad=10)
        for pid, p in self.player_tracker.tracks.items():
            if not p.court_history_m:
                continue
            pts = np.array(p.court_history_m)
            col = "#38bdf8" if pid == 1 else "#c084fc"
            ax2.plot(pts[:, 0], pts[:, 1], color=col, linewidth=2.0, alpha=0.85, zorder=4, label=p.label)
            ax2.scatter(pts[-1, 0], pts[-1, 1], s=80, color=col, edgecolors="#ffffff", zorder=5)
        ax2.legend(loc="upper right", facecolor="#1e293b", edgecolor="#475569", labelcolor="#f8fafc", fontsize=8)

        plt.tight_layout()
        Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(str(out_file), dpi=160, facecolor=fig.get_facecolor())
        plt.close(fig)