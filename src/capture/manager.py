"""Live field-camera runtime: one active channel at a time.

Design constraints:
- A Coolify VPS/GPU tower should not decode and infer every configured camera.
- Activating a channel stops the previous capture + inference worker.
- Frames are latest-value only. Stale frames are dropped, never queued.
- The same annotated JPEG is shared by every viewer of the active channel.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

import cv2
import numpy as np

from src.calibration.auto_court import anchors_from_quad, detect_court_quad
from src.calibration.court_geometry import COURT_LINES_M, SPEC
from src.calibration.court_seg import detect_court_with_segmentation
from src.calibration.homography import CourtCalibrator
from src.capture.registry import CameraRegistry
from src.capture.recorder import CameraRecorder, RecordingSession, get_recording, list_recordings
from src.detect.detector import FrameDetections, HybridTennisDetector
from src.orientation import ensure_landscape
from src.track.match_fuser import FusedCameraInput, MatchFuser, project_fused_to_image
from src.track.player_tracker import PlayerState, PlayerTracker

PLAYER_COLORS = {1: (255, 190, 40), 2: (200, 130, 255)}  # BGR, same as the fused markers
# COCO-17 skeleton edges (keypoint index pairs)
SKELETON = [(5, 6), (5, 7), (7, 9), (6, 8), (8, 10), (5, 11), (6, 12), (11, 12),
            (11, 13), (13, 15), (12, 14), (14, 16), (0, 5), (0, 6)]
STROKE_TEXT = {"forehand": "FOREHAND", "backhand": "BACKHAND", "overhead": "OVERHEAD"}


ROOT = Path(__file__).resolve().parents[2]


class FieldCameraRuntime:
    def __init__(self, camera: Dict[str, object], data_dir: Path) -> None:
        self.camera = camera
        self.camera_id = str(camera["id"])
        self.data_dir = data_dir
        self.name = str(camera["name"])
        self.source = str(camera["source"])
        self.rtsp_url = str(camera.get("rtsp_url") or "")
        self.max_width = int(os.getenv("CLEAR_FIELD_MAX_WIDTH", "960"))
        self.target_fps = max(1.0, float(os.getenv("CLEAR_FIELD_TARGET_FPS", "15")))
        self.jpeg_quality = int(os.getenv("CLEAR_FIELD_JPEG_QUALITY", "72"))
        self.weights = os.getenv("CLEAR_YOLO_WEIGHTS", "models/yolov8n.pt")
        if not Path(self.weights).exists():
            self.weights = "yolov8n.pt"
        self.imgsz = int(os.getenv("CLEAR_YOLO_IMGSZ", "640"))
        self.device = os.getenv("CLEAR_DEVICE", "auto")
        self.detector_mode = os.getenv("CLEAR_DETECTOR_MODE", "hybrid")
        self.seg_weights = os.getenv("CLEAR_COURT_SEG_WEIGHTS", "")

        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.raw_frame: Optional[np.ndarray] = None
        self.raw_seq = 0
        self.processed_seq = -1
        self.latest_jpeg: Optional[bytes] = None
        self.frame_index = 0
        self.ball_trail: Deque[Tuple[float, float]] = deque(maxlen=24)
        self.calibrator: Optional[CourtCalibrator] = None
        self.detector: Optional[HybridTennisDetector] = None
        self.reader_thread: Optional[threading.Thread] = None
        self.process_thread: Optional[threading.Thread] = None
        self.last_frame_ts = 0.0
        self.last_ingest_ts = 0.0
        self.ingest_connected = False
        self.fps = 0.0
        self.inference_ms = 0.0
        self.detections = {"person": 0, "racket": 0, "ball": 0}
        self.last_detections: Optional[FrameDetections] = None
        self.fused_overlay: Dict[str, object] = {}
        self.recorder: Optional[CameraRecorder] = None
        self.viewers = 0
        self.started_at = time.time()
        self.last_log_ts = 0.0
        # Player layers (see _update_players)
        self.player_tracker = PlayerTracker(fps=self.target_fps)
        self.players: Dict[int, PlayerState] = {}
        self.keypoints: Dict[int, Optional[np.ndarray]] = {}
        self.pose = None
        self.pose_failed = False
        self.live_strokes = None
        self.stroke_flash: Dict[int, Tuple[str, float]] = {}  # pid -> (stroke type, shown until time)
        self.stroke_counts: Dict[int, Dict[str, int]] = {}

    # ------------------------------------------------------------------ setup
    def start(self) -> None:
        calib_path = self.data_dir / "cameras" / self.camera_id / "calib.json"
        if calib_path.exists():
            try:
                self.calibrator = CourtCalibrator.load(calib_path)
            except Exception:
                self.calibrator = None

        self.detector = HybridTennisDetector(
            mode=self.detector_mode,  # type: ignore[arg-type]
            yolo_weights=self.weights,
            ball_conf_thresh=float(self.camera["detector"]["ball"]),  # type: ignore[index]
            player_conf_thresh=float(self.camera["detector"]["person"]),  # type: ignore[index]
            racket_conf_thresh=float(self.camera["detector"]["racket"]),  # type: ignore[index]
            use_3frame_temporal=True,
            device=self.device,
            imgsz=self.imgsz,
        )
        self.device = self.detector.device
        self.stop_event.clear()
        if self.source == "rtsp":
            self.reader_thread = threading.Thread(target=self._rtsp_loop, name=f"rtsp-{self.camera_id}", daemon=True)
            self.reader_thread.start()
        self.process_thread = threading.Thread(target=self._process_loop, name=f"infer-{self.camera_id}", daemon=True)
        self.process_thread.start()
        self._log_event("activate", {"source": self.source})

    def stop(self) -> None:
        self.stop_event.set()
        for thread in (self.reader_thread, self.process_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        self.reader_thread = None
        self.process_thread = None
        self._log_event("deactivate", {})

    # ------------------------------------------------------------------ ingest
    def submit_frame(self, frame_bgr: np.ndarray) -> None:
        frame = _resize_max_width(ensure_landscape(frame_bgr), self.max_width)
        with self.lock:
            self.raw_frame = frame
            self.raw_seq += 1
            self.last_ingest_ts = time.time()
            self.last_frame_ts = self.last_ingest_ts

    def submit_jpeg(self, payload: bytes) -> bool:
        arr = np.frombuffer(payload, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return False
        self.submit_frame(frame)
        return True

    def heartbeat(self) -> None:
        with self.lock:
            self.last_ingest_ts = time.time()
            self.ingest_connected = True

    def set_ingest_connected(self, connected: bool) -> None:
        with self.lock:
            self.ingest_connected = bool(connected)
            if connected:
                self.last_ingest_ts = time.time()

    def set_calibrator(self, calibrator: Optional[CourtCalibrator]) -> None:
        with self.lock:
            self.calibrator = calibrator

    # ------------------------------------------------------------------ capture
    def _rtsp_loop(self) -> None:
        if not self.rtsp_url:
            return
        cap: Optional[cv2.VideoCapture] = None
        while not self.stop_event.is_set():
            if cap is None or not cap.isOpened():
                try:
                    cap = cv2.VideoCapture(self.rtsp_url, cv2.CAP_FFMPEG)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    cap = None
                if cap is None or not cap.isOpened():
                    time.sleep(1.0)
                    continue
            ret, frame = cap.read()
            if not ret or frame is None:
                cap.release()
                cap = None
                time.sleep(0.5)
                continue
            self.submit_frame(frame)
            # Keep the capture side from racing ahead of inference.
            time.sleep(0.005)
        if cap is not None:
            cap.release()

    # ------------------------------------------------------------------ inference
    def _process_loop(self) -> None:
        last_tick = time.perf_counter()
        while not self.stop_event.is_set():
            with self.lock:
                frame = None if self.raw_frame is None else self.raw_frame.copy()
                seq = self.raw_seq
                ingest_t = self.last_ingest_ts  # arrival time: what the timestamp sidecar records
                cal = self.calibrator
                camera = dict(self.camera)
            if frame is None or seq == self.processed_seq:
                time.sleep(0.010)
                continue

            start = time.perf_counter()
            dets = FrameDetections(frame_idx=self.frame_index)
            try:
                if self.detector is not None:
                    dets = self.detector.detect(frame, frame_idx=self.frame_index, calibrator=cal)
            except Exception:
                dets = FrameDetections(frame_idx=self.frame_index)
            try:
                self._update_players(frame, dets, camera, cal)
            except Exception as exc:  # player layers must never stop the live feed
                self._log_event("player_layers_error", {"error": str(exc)[:200]})
            self.frame_index += 1
            self.processed_seq = seq
            annotated = self._render(frame, dets, camera, cal)
            if self.recorder is not None:
                try:
                    self.recorder.write(frame, annotated, t=ingest_t or None)
                except Exception:
                    pass
            ok, buf = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
            jpeg = buf.tobytes() if ok else None
            elapsed_ms = (time.perf_counter() - start) * 1000.0

            now = time.perf_counter()
            dt = max(1e-6, now - last_tick)
            last_tick = now
            inst_fps = 1.0 / dt
            with self.lock:
                self.latest_jpeg = jpeg
                self.inference_ms = round(0.85 * self.inference_ms + 0.15 * elapsed_ms, 1)
                self.fps = round(0.85 * self.fps + 0.15 * inst_fps, 1) if self.fps else round(inst_fps, 1)
                self.detections = {
                    "person": len(dets.players),
                    "racket": len(dets.rackets),
                    "ball": len(dets.balls),
                }
                self.last_detections = dets
                if dets.balls:
                    self.ball_trail.append((dets.balls[0].u, dets.balls[0].v))
                else:
                    self.ball_trail.clear()

            if time.time() - self.last_log_ts > 5.0 and self.frame_index % 5 == 0:
                self.last_log_ts = time.time()
                self._log_event(
                    "detections",
                    {
                        "frame_index": self.frame_index,
                        "counts": self.detections,
                        "fps": self.fps,
                        "inference_ms": self.inference_ms,
                    },
                )

            # Bound the loop to target FPS without building a backlog.
            if elapsed_ms < (1000.0 / self.target_fps):
                time.sleep(max(0.0, (1000.0 / self.target_fps - elapsed_ms) / 1000.0))

    # ------------------------------------------------------------------ players
    def _update_players(
        self,
        frame: np.ndarray,
        dets: FrameDetections,
        camera: Dict[str, object],
        cal: Optional[CourtCalibrator],
    ) -> None:
        """Track this camera's two players; add pose and live strokes when those layers are on."""
        overlays = camera.get("overlays", {}) if isinstance(camera.get("overlays"), dict) else {}
        # Speeds use the measured loop rate, not the target, so they stay right when inference is slow.
        self.player_tracker.fps = max(1.0, self.fps or self.target_fps)
        self.players = self.player_tracker.update(self.frame_index, dets.players, cal)
        want_pose = bool(overlays.get("pose")) or bool(overlays.get("strokes"))
        if not want_pose:
            self.keypoints = {}
            if self.live_strokes is not None:
                self.live_strokes.reset()
            return
        if self.pose is None and not self.pose_failed:
            from src.strokes.pose import load_pose_estimator

            self.pose = load_pose_estimator(self.device)
            self.pose_failed = self.pose is None
        if self.pose is None:
            self.keypoints = {}
            return
        live = {pid: st for pid, st in self.players.items() if st.coast_frames == 0}
        self.keypoints = self.pose.estimate(frame, {pid: st.bbox for pid, st in live.items()}) if live else {}
        if not overlays.get("strokes"):
            return
        if self.live_strokes is None:
            from src.strokes.live import LiveStrokes

            self.live_strokes = LiveStrokes(fps=self.player_tracker.fps)
        self.live_strokes.fps = self.player_tracker.fps
        for pid, st in live.items():
            self.live_strokes.add(pid, self.frame_index, self.keypoints.get(pid), st.court_half)
        for stroke in self.live_strokes.poll(self.frame_index):
            self.stroke_flash[stroke.player_id] = (stroke.stroke, time.time() + 1.2)
            counts = self.stroke_counts.setdefault(stroke.player_id, {})
            counts[stroke.stroke] = counts.get(stroke.stroke, 0) + 1
            self._log_event("stroke", {"player_id": stroke.player_id, "stroke": stroke.stroke,
                                       "frame_index": stroke.frame, "confidence": stroke.confidence})

    def _draw_players(self, out: np.ndarray, dets: FrameDetections, overlays: Dict[str, object], calibrated: bool) -> None:
        tracked = {pid: st for pid, st in self.players.items() if st.coast_frames == 0}
        if overlays.get("person", True):
            # Everyone else (spectators, the next court) stays visible but faint.
            for p in dets.players:
                if any(_iou(p.bbox, st.bbox) > 0.5 for st in tracked.values()):
                    continue
                _draw_box(out, p.bbox, (150, 150, 150), f"person {p.conf:.2f}", 1)
        now = time.time()
        for pid, st in tracked.items():
            color = PLAYER_COLORS.get(pid, (255, 255, 255))
            label = "P1 NEAR" if pid == 1 else "P2 FAR"
            if overlays.get("stats", True):
                label += f"  {st.speed_kmh:.0f} km/h  {st.distance_m:.0f} m" if calibrated else "  (calibrate for speed)"
            _draw_box(out, st.bbox, color, label, 3)
            fu, fv = int(round(st.foot_uv[0])), int(round(st.foot_uv[1]))
            cv2.ellipse(out, (fu, fv), (14, 5), 0, 0, 360, color, 2, cv2.LINE_AA)
            flash = self.stroke_flash.get(pid)
            if overlays.get("strokes") and flash and flash[1] > now:
                text = STROKE_TEXT.get(flash[0], flash[0].upper())
                x1, y1 = int(st.bbox[0]), int(st.bbox[1])
                (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.8, 2)
                ty = max(th + 34, y1 - 30)
                cv2.rectangle(out, (x1, ty - th - 8), (x1 + tw + 12, ty + 6), color, -1)
                cv2.putText(out, text, (x1 + 6, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (18, 22, 28), 2, cv2.LINE_AA)

    def _draw_pose(self, out: np.ndarray) -> None:
        for pid, k in self.keypoints.items():
            if k is None:
                continue
            color = PLAYER_COLORS.get(pid, (255, 255, 255))
            ok = k[:, 2] >= 0.3
            for a, b in SKELETON:
                if ok[a] and ok[b]:
                    cv2.line(out, (int(k[a, 0]), int(k[a, 1])), (int(k[b, 0]), int(k[b, 1])), color, 2, cv2.LINE_AA)
            for j in np.flatnonzero(ok):
                cv2.circle(out, (int(k[j, 0]), int(k[j, 1])), 3, (255, 255, 255), -1, cv2.LINE_AA)

    # ------------------------------------------------------------------ render
    def _render(
        self,
        frame: np.ndarray,
        dets: FrameDetections,
        camera: Dict[str, object],
        cal: Optional[CourtCalibrator],
    ) -> np.ndarray:
        out = frame.copy()
        overlays = camera.get("overlays", {}) if isinstance(camera.get("overlays"), dict) else {}
        court_mode = str(camera.get("court_mode") or "singles")

        if overlays.get("court", True) and cal is not None and cal.H_court_to_img is not None:
            out = self._draw_court(out, cal, court_mode, bool(overlays.get("anchors", False)))

        calibrated = cal is not None and cal.H_court_to_img is not None
        if overlays.get("tracked", True):
            self._draw_players(out, dets, overlays, calibrated)
        elif overlays.get("person", True):
            for p in dets.players:
                _draw_box(out, p.bbox, (255, 190, 40), f"PLAYER {p.conf:.2f}", 2)
                fu, fv = int(round(p.foot_uv[0])), int(round(p.foot_uv[1]))
                cv2.circle(out, (fu, fv), 4, (255, 190, 40), -1, cv2.LINE_AA)
        if overlays.get("pose"):
            self._draw_pose(out)

        if overlays.get("racket", True):
            for r in dets.rackets:
                _draw_box(out, r.bbox, (210, 95, 255), f"RACKET {r.conf:.2f}", 2)

        if overlays.get("ball", True):
            pts = list(self.ball_trail)
            for i in range(1, len(pts)):
                alpha = i / max(1, len(pts))
                cv2.line(
                    out,
                    (int(pts[i - 1][0]), int(pts[i - 1][1])),
                    (int(pts[i][0]), int(pts[i][1])),
                    (0, int(170 * alpha), int(230 * alpha)),
                    max(1, int(3 * alpha)),
                    cv2.LINE_AA,
                )
            for b in dets.balls:
                radius = max(4, int(round(b.radius + 3)))
                cv2.circle(out, (int(b.u), int(b.v)), radius, (40, 245, 255), 2, cv2.LINE_AA)
                cv2.circle(out, (int(b.u), int(b.v)), 2, (255, 255, 255), -1, cv2.LINE_AA)

        self._draw_fused_overlay(out, cal)

        self._draw_hud(out, camera, cal, dets)
        return out

    def _draw_fused_overlay(self, out: np.ndarray, cal: Optional[CourtCalibrator]) -> None:
        overlay = self.fused_overlay
        if not overlay:
            return
        trail = overlay.get("trail") or []
        for i in range(1, len(trail)):
            p0 = trail[i - 1]
            p1 = trail[i]
            cv2.line(
                out,
                (int(round(p0[0])), int(round(p0[1]))),
                (int(round(p1[0])), int(round(p1[1]))),
                (0, 255, 128),
                2,
                cv2.LINE_AA,
            )
        ball = overlay.get("ball")
        if ball is not None:
            u, v, speed_kmh, is_pred = ball
            cu, cv2v = int(round(u)), int(round(v))
            cv2.drawMarker(out, (cu, cv2v), (60, 255, 160), cv2.MARKER_CROSS, 14, 2, cv2.LINE_AA)
            cv2.circle(out, (cu, cv2v), 6, (60, 255, 160), 2, cv2.LINE_AA)
            cv2.putText(
                out,
                f"FUSED {speed_kmh:.0f}kmh",
                (cu + 10, cv2v - 6),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.42,
                (60, 255, 160),
                1,
                cv2.LINE_AA,
            )
        for pid, label, u, v in overlay.get("players", []):
            pu, pv = int(round(u)), int(round(v))
            color = (255, 190, 40) if pid == 1 else (200, 130, 255)
            cv2.drawMarker(out, (pu, pv), color, cv2.MARKER_TILTED_CROSS, 12, 2, cv2.LINE_AA)
            cv2.putText(out, label, (pu + 8, pv - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.42, color, 1, cv2.LINE_AA)

    def _draw_court(
        self,
        frame: np.ndarray,
        cal: CourtCalibrator,
        court_mode: str,
        show_anchors: bool,
    ) -> np.ndarray:
        out = frame
        # Subtle active-court tint.
        if court_mode == "doubles":
            x1, x2 = 0.0, SPEC.doubles_width_m
        else:
            x1, x2 = SPEC.alley_width_m, SPEC.doubles_width_m - SPEC.alley_width_m
        poly_m = [[x1, 0.0], [x2, 0.0], [x2, SPEC.length_m], [x1, SPEC.length_m]]
        poly_px = np.round(cal.court_to_image(poly_m)).astype(np.int32)
        overlay = out.copy()
        cv2.fillPoly(overlay, [poly_px], (40, 80, 160))
        out = cv2.addWeighted(overlay, 0.08, out, 0.92, 0)

        for name, p1_m, p2_m, category in COURT_LINES_M:
            pts = cal.court_to_image([p1_m, p2_m])
            pt1 = (int(round(pts[0, 0])), int(round(pts[0, 1])))
            pt2 = (int(round(pts[1, 0])), int(round(pts[1, 1])))
            if category == "net":
                color, thickness = (255, 220, 110), 2
            elif category == "doubles" and court_mode == "singles":
                color, thickness = (155, 175, 190), 1
            else:
                color, thickness = (245, 250, 250), 2
            cv2.line(out, pt1, pt2, color, thickness, cv2.LINE_AA)

        if show_anchors:
            for point in cal.anchors_px.values():
                cv2.circle(out, (int(point[0]), int(point[1])), 7, (0, 210, 255), 2, cv2.LINE_AA)
                cv2.circle(out, (int(point[0]), int(point[1])), 2, (255, 255, 255), -1, cv2.LINE_AA)
        return out

    def _draw_hud(
        self,
        frame: np.ndarray,
        camera: Dict[str, object],
        cal: Optional[CourtCalibrator],
        dets: FrameDetections,
    ) -> None:
        h, w = frame.shape[:2]
        band = frame.copy()
        cv2.rectangle(band, (0, 0), (w, 38), (10, 15, 23), -1)
        cv2.addWeighted(band, 0.72, frame, 0.28, 0, frame)

        cv2.circle(frame, (18, 19), 6, (60, 70, 255), -1, cv2.LINE_AA)
        cv2.putText(frame, "LIVE", (32, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (245, 248, 252), 1, cv2.LINE_AA)
        title = str(camera.get("name", self.name))[:36]
        cv2.putText(frame, title, (88, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (245, 248, 252), 1, cv2.LINE_AA)

        status = f"{self.fps:.1f} FPS  |  {self.inference_ms:.0f} ms  |  {self.device.upper()}"
        (tw, _), _ = cv2.getTextSize(status, cv2.FONT_HERSHEY_SIMPLEX, 0.46, 1)
        cv2.putText(
            frame,
            status,
            (w - tw - 14, 25),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (210, 225, 240),
            1,
            cv2.LINE_AA,
        )

        counts = f"P {len(dets.players)}   R {len(dets.rackets)}   B {len(dets.balls)}"
        (cw, _), _ = cv2.getTextSize(counts, cv2.FONT_HERSHEY_SIMPLEX, 0.46, 1)
        cv2.putText(
            frame,
            counts,
            (w - cw - 14, 58),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.46,
            (40, 245, 255),
            1,
            cv2.LINE_AA,
        )

        if cal is None or cal.H_court_to_img is None:
            text = "NO COURT CALIBRATION - open Calibration"
            (tw2, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.48, 1)
            cv2.rectangle(frame, (12, h - 38), (tw2 + 24, h - 10), (18, 22, 28), -1)
            cv2.putText(
                frame,
                text,
                (18, h - 18),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.48,
                (0, 215, 255),
                1,
                cv2.LINE_AA,
            )

        stamp = datetime.now().strftime("%H:%M:%S")
        (sw, _), _ = cv2.getTextSize(stamp, cv2.FONT_HERSHEY_SIMPLEX, 0.44, 1)
        cv2.putText(
            frame,
            stamp,
            (w - sw - 14, h - 14),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.44,
            (220, 230, 240),
            1,
            cv2.LINE_AA,
        )

    # ------------------------------------------------------------------ logs
    def _log_event(self, event: str, payload: Dict[str, object]) -> None:
        try:
            session_dir = self.data_dir / "sessions" / self.camera_id
            session_dir.mkdir(parents=True, exist_ok=True)
            line = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "camera_id": self.camera_id,
                "camera_name": self.name,
                "event": event,
                **payload,
            }
            with (session_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------------ stats
    def snapshot_jpeg(self, raw: bool = False) -> Optional[bytes]:
        with self.lock:
            if raw:
                if self.raw_frame is None:
                    return None
                ok, buf = cv2.imencode(".jpg", self.raw_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
                return buf.tobytes() if ok else None
            return self.latest_jpeg

    def stats(self) -> Dict[str, object]:
        with self.lock:
            cal_ready = self.calibrator is not None and self.calibrator.H_court_to_img is not None
            resolution = None
            if self.raw_frame is not None:
                resolution = [int(self.raw_frame.shape[1]), int(self.raw_frame.shape[0])]
            return {
                "id": self.camera_id,
                "name": self.name,
                "source": self.source,
                "active": True,
                "online": self._is_online(),
                "fps": self.fps,
                "inference_ms": self.inference_ms,
                "device": self.device,
                "detector_mode": self.detector_mode,
                "resolution": resolution,
                "detections": dict(self.detections),
                "players": {
                    str(pid): {"speed_kmh": st.speed_kmh, "max_speed_kmh": st.max_speed_kmh,
                               "distance_m": st.distance_m, "strokes": dict(self.stroke_counts.get(pid, {}))}
                    for pid, st in self.players.items()
                },
                "pose": "on" if self.pose is not None else ("unavailable" if self.pose_failed else "off"),
                "frame_index": self.frame_index,
                "viewers": self.viewers,
                "last_frame_age_s": round(max(0.0, time.time() - self.last_frame_ts), 2) if self.last_frame_ts else None,
                "calibration": {
                    "ready": cal_ready,
                    "method": self.calibrator.method if self.calibrator else None,
                    "reproj_error_cm": round(self.calibrator.reproj_error_cm, 2) if self.calibrator else None,
                },
                "started_at": self.started_at,
            }

    def _is_online(self) -> bool:
        if self.source == "browser":
            return bool(self.ingest_connected and time.time() - self.last_ingest_ts < 12.0)
        return bool(self.last_frame_ts and time.time() - self.last_frame_ts < 5.0)


class MatchRuntime:
    """Two opposite-end field cameras active simultaneously, fused into one shared court track."""

    def __init__(self, match_id: str, cameras: List[Dict[str, object]], data_dir: Path) -> None:
        self.match_id = match_id
        self.data_dir = data_dir
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.runtimes: Dict[str, FieldCameraRuntime] = {}
        for camera in cameras:
            self.runtimes[str(camera["id"])] = FieldCameraRuntime(camera, data_dir)
        self.camera_ids = list(self.runtimes.keys())
        self.fps = max(1.0, float(os.getenv("CLEAR_FIELD_TARGET_FPS", "15")))
        self.fuser = MatchFuser(fps=self.fps)
        self.fusion_thread: Optional[threading.Thread] = None
        self.started_at = time.time()

    def start(self) -> None:
        self.stop_event.clear()
        for runtime in self.runtimes.values():
            runtime.start()
        self.fusion_thread = threading.Thread(target=self._fusion_loop, name=f"fuse-{self.match_id}", daemon=True)
        self.fusion_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        for runtime in self.runtimes.values():
            runtime.stop()
        if self.fusion_thread is not None and self.fusion_thread.is_alive():
            self.fusion_thread.join(timeout=2.0)
        self.fusion_thread = None

    def _fusion_loop(self) -> None:
        last_seen: Dict[str, int] = {cid: -1 for cid in self.camera_ids}
        while not self.stop_event.is_set():
            changed = False
            for cid, rt in self.runtimes.items():
                with rt.lock:
                    idx = rt.frame_index
                if idx != last_seen[cid]:
                    last_seen[cid] = idx
                    changed = True
            if changed:
                inputs: List[FusedCameraInput] = []
                for cid, rt in self.runtimes.items():
                    with rt.lock:
                        dets = rt.last_detections
                        cal = rt.calibrator
                    if dets is not None:
                        inputs.append(FusedCameraInput(camera_id=cid, dets=dets, calibrator=cal))
                if inputs:
                    self.fuser.update(inputs)
                    for cid, rt in self.runtimes.items():
                        with rt.lock:
                            cal = rt.calibrator
                        overlay = project_fused_to_image(self.fuser.latest, cal)
                        with rt.lock:
                            rt.fused_overlay = overlay
            time.sleep(0.02)

    def fused_snapshot(self) -> Dict[str, object]:
        return self.fuser.snapshot()

    def submit_jpeg(self, camera_id: str, payload: bytes) -> bool:
        runtime = self.runtimes.get(camera_id)
        if runtime is None:
            return False
        return runtime.submit_jpeg(payload)

    def heartbeat(self, camera_id: str) -> None:
        runtime = self.runtimes.get(camera_id)
        if runtime is not None:
            runtime.heartbeat()

    def set_ingest_connected(self, camera_id: str, connected: bool) -> None:
        runtime = self.runtimes.get(camera_id)
        if runtime is not None:
            runtime.set_ingest_connected(connected)

    def snapshot_jpeg(self, camera_id: str, raw: bool = False) -> Optional[bytes]:
        runtime = self.runtimes.get(camera_id)
        if runtime is None:
            return None
        return runtime.snapshot_jpeg(raw=raw)

    def viewer_count(self, camera_id: str, delta: int) -> int:
        runtime = self.runtimes.get(camera_id)
        if runtime is None:
            return 0
        with runtime.lock:
            runtime.viewers = max(0, runtime.viewers + delta)
            return runtime.viewers

    def stats(self) -> Dict[str, object]:
        return {
            "match_id": self.match_id,
            "camera_ids": self.camera_ids,
            "cameras": {cid: rt.stats() for cid, rt in self.runtimes.items()},
            "fused": self.fuser.snapshot(),
        }


class FieldManager:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.registry = CameraRegistry(self.data_dir)
        self._lock = threading.RLock()
        self._switch_lock = threading.Lock()
        self.active_id: Optional[str] = None
        self.runtime: Optional[FieldCameraRuntime] = None
        self.match_runtime: Optional[MatchRuntime] = None
        self.match_id: Optional[str] = None
        # True while a match runtime only exists so a developer can calibrate the
        # cameras before a game: frames flow, but nothing is recorded or announced.
        self.match_preview: bool = False
        self.recording: Optional[RecordingSession] = None
        self._record_lock = threading.Lock()
        self._heartbeats: Dict[str, float] = {}
        self._ingest_connected: Dict[str, bool] = {}

    # ------------------------------------------------------------------ routing
    def _runtime_for(self, camera_id: str) -> Optional[FieldCameraRuntime]:
        if self.match_runtime is not None:
            rt = self.match_runtime.runtimes.get(camera_id)
            if rt is not None:
                return rt
        if self.active_id == camera_id and self.runtime is not None:
            return self.runtime
        return None

    # ------------------------------------------------------------------ cameras
    def list_cameras(self) -> List[Dict[str, object]]:
        cameras = self.registry.list()
        result: List[Dict[str, object]] = []
        for camera in cameras:
            camera = dict(camera)
            camera["phone_path"] = f"/camera/{camera['token']}"
            runtime = self._runtime_for(str(camera["id"]))
            if runtime is not None:
                camera.update(runtime.stats())
            else:
                camera.update(
                    {
                        "active": False,
                        "online": self._inactive_online(str(camera["id"])),
                        "fps": 0.0,
                        "inference_ms": 0.0,
                        "device": os.getenv("CLEAR_DEVICE", "auto"),
                        "resolution": None,
                        "detections": {"person": 0, "racket": 0, "ball": 0},
                        "viewers": 0,
                        "calibration": self._calibration_stats(str(camera["id"])),
                    }
                )
            result.append(camera)
        return result

    def get_camera(self, camera_id: str) -> Optional[Dict[str, object]]:
        camera = self.registry.get(camera_id)
        if camera is None:
            return None
        camera = dict(camera)
        camera["phone_path"] = f"/camera/{camera['token']}"
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            camera.update(runtime.stats())
        else:
            camera.update(
                {
                    "active": False,
                    "online": self._inactive_online(camera_id),
                    "fps": 0.0,
                    "inference_ms": 0.0,
                    "resolution": None,
                    "detections": {"person": 0, "racket": 0, "ball": 0},
                    "calibration": self._calibration_stats(camera_id),
                }
            )
        return camera

    def get_camera_by_token(self, token: str) -> Optional[Dict[str, object]]:
        if not token:
            return None
        for camera in self.registry.list():
            if camera.get("token") == token:
                return self.get_camera(str(camera["id"]))
        return None

    def get_calibration(self, camera_id: str) -> Optional[Dict[str, object]]:
        path = self.registry.calibration_path(camera_id)
        if not path.exists():
            return None
        try:
            cal = CourtCalibrator.load(path)
        except Exception:
            return None
        return {
            "method": cal.method,
            "anchors_px": {k: list(v) for k, v in cal.anchors_px.items()},
            "reproj_error_px": round(cal.reproj_error_px, 2),
            "reproj_error_cm": round(cal.reproj_error_cm, 2),
            "loo_error_cm": cal.loo_error_cm,
        }

    def _calibration_stats(self, camera_id: str) -> Dict[str, object]:
        path = self.registry.calibration_path(camera_id)
        if not path.exists():
            return {"ready": False, "method": None, "reproj_error_cm": None}
        try:
            cal = CourtCalibrator.load(path)
            return {
                "ready": cal.H_court_to_img is not None,
                "method": cal.method,
                "reproj_error_cm": round(cal.reproj_error_cm, 2),
            }
        except Exception:
            return {"ready": False, "method": None, "reproj_error_cm": None}

    def create_camera(self, name: str, source: str, rtsp_url: str = "") -> Dict[str, object]:
        return self.registry.create(name, source, rtsp_url)

    def update_camera(self, camera_id: str, **changes: object) -> Optional[Dict[str, object]]:
        updated = self.registry.update(camera_id, **changes)
        if updated is None:
            return None
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            with runtime.lock:
                runtime.camera.update(updated)
                if "court_mode" in changes or "overlays" in changes:
                    runtime.camera["court_mode"] = updated["court_mode"]
                    runtime.camera["overlays"] = updated["overlays"]
                if "detector" in changes and runtime.detector is not None:
                    det_cfg = updated.get("detector", {})
                    if isinstance(det_cfg, dict):
                        runtime.detector.player_conf_thresh = float(det_cfg.get("person", 0.35))
                        runtime.detector.racket_conf_thresh = float(det_cfg.get("racket", 0.25))
                        runtime.detector.ball_conf_thresh = float(det_cfg.get("ball", 0.18))
        return self.get_camera(camera_id)

    def delete_camera(self, camera_id: str) -> bool:
        if self.active_id == camera_id:
            self.deactivate()
        if self.match_runtime is not None and camera_id in self.match_runtime.camera_ids:
            self.stop_match()
        return self.registry.delete(camera_id)

    # ------------------------------------------------------------------ active channel
    def activate(self, camera_id: str) -> Optional[Dict[str, object]]:
        camera = self.registry.get(camera_id)
        if camera is None:
            return None
        with self._switch_lock:
            if self.active_id == camera_id and self.runtime is not None:
                return self.get_camera(camera_id)
            self._stop_runtime()
            self._stop_match()
            runtime = FieldCameraRuntime(camera, self.data_dir)
            with self._lock:
                self.active_id = camera_id
                self.runtime = runtime
            runtime.start()
            return self.get_camera(camera_id)

    def _stop_runtime(self) -> None:
        old: Optional[FieldCameraRuntime]
        with self._lock:
            old = self.runtime
            self.runtime = None
            self.active_id = None
        if old is not None:
            old.stop()

    def deactivate(self) -> None:
        with self._switch_lock:
            self._stop_runtime()
            self._stop_match()

    def shutdown(self) -> None:
        with self._switch_lock:
            self._stop_runtime()
            self._stop_match()
            if self.recording is not None:
                session = self.recording
                self.recording = None
                for recorder in session.recorders.values():
                    recorder.finalize()
                session.finalize()

    # ------------------------------------------------------------------ match
    def start_match(self, camera_a_id: str, camera_b_id: str, preview: bool = False) -> Optional[Dict[str, object]]:
        if camera_a_id == camera_b_id:
            raise ValueError("A match needs two different cameras.")
        cameras: List[Dict[str, object]] = []
        for camera_id in (camera_a_id, camera_b_id):
            camera = self.registry.get(camera_id)
            if camera is None:
                raise ValueError(f"Camera not found: {camera_id}")
            cameras.append(camera)
        with self._switch_lock:
            self._stop_runtime()
            self._stop_match()
            match_id = f"match_{secrets.token_hex(4)}"
            runtime = MatchRuntime(match_id, cameras, self.data_dir)
            with self._lock:
                self.match_id = match_id
                self.match_runtime = runtime
                self.match_preview = preview
            runtime.start()
            return runtime.stats()

    def stop_match(self) -> None:
        with self._switch_lock:
            self._stop_match()

    def _stop_match(self) -> None:
        old: Optional[MatchRuntime]
        with self._lock:
            old = self.match_runtime
            self.match_runtime = None
            self.match_id = None
            self.match_preview = False
        if old is not None:
            old.stop()

    def in_preview(self, camera_id: str) -> bool:
        rt = self.match_runtime
        return bool(self.match_preview and rt is not None and camera_id in rt.camera_ids)

    def match_stats(self) -> Optional[Dict[str, object]]:
        if self.match_runtime is None:
            return None
        return self.match_runtime.stats()

    def fused_snapshot(self) -> Optional[Dict[str, object]]:
        if self.match_runtime is None:
            return None
        return self.match_runtime.fused_snapshot()

    # ------------------------------------------------------------------ recording
    def start_recording(self, camera_ids: List[str], name: str = "") -> Dict[str, object]:
        with self._record_lock:
            if self.recording is not None:
                raise ValueError("A recording is already in progress.")
            if not camera_ids:
                raise ValueError("At least one camera is required.")
            runtimes: Dict[str, FieldCameraRuntime] = {}
            for camera_id in camera_ids:
                runtime = self._runtime_for(camera_id)
                if runtime is None:
                    raise ValueError(f"Camera not active: {camera_id}")
                runtimes[camera_id] = runtime
            session_id = f"rec_{secrets.token_hex(4)}"
            session_name = name.strip() or f"Recording {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            session = RecordingSession(session_id, session_name, self.data_dir, fps=self._target_fps())
            for camera_id, runtime in runtimes.items():
                recorder = session.add_camera(camera_id)
                runtime.recorder = recorder
            self.recording = session
            return self.recording_status()

    def stop_recording(self) -> Dict[str, object]:
        with self._record_lock:
            if self.recording is None:
                raise ValueError("No recording in progress.")
            session = self.recording
            self.recording = None
            for camera_id, recorder in session.recorders.items():
                runtime = self._runtime_for(camera_id)
                if runtime is not None:
                    runtime.recorder = None
        meta = session.finalize()
        return self.get_recording(session.id) or meta

    def pause_recording(self) -> Dict[str, object]:
        """Stop writing frames but keep the recording's files open, to resume into them."""
        with self._record_lock:
            if self.recording is None:
                raise ValueError("No recording in progress.")
            self.recording.set_paused(True)
            return self.recording_status()

    def resume_recording(self) -> Dict[str, object]:
        with self._record_lock:
            if self.recording is None:
                raise ValueError("No recording in progress.")
            self.recording.set_paused(False)
            return self.recording_status()

    def recording_status(self) -> Dict[str, object]:
        if self.recording is None:
            return {"recording": False}
        return {
            "recording": True,
            "paused": bool(self.recording.paused),
            "id": self.recording.id,
            "name": self.recording.name,
            "cameras": list(self.recording.recorders.keys()),
            "frames": {cid: r.frame_count for cid, r in self.recording.recorders.items()},
        }

    def list_recordings(self) -> List[Dict[str, object]]:
        return list_recordings(self.data_dir)

    def get_recording(self, session_id: str) -> Optional[Dict[str, object]]:
        return get_recording(self.data_dir, session_id)

    def delete_recording(self, session_id: str) -> bool:
        meta = get_recording(self.data_dir, session_id)
        if meta is None:
            return False
        session = RecordingSession(session_id, meta.get("name", ""), self.data_dir, fps=float(meta.get("fps", 15)))
        session.delete()
        return True

    def _target_fps(self) -> float:
        return max(1.0, float(os.getenv("CLEAR_FIELD_TARGET_FPS", "15")))

    def _recording_detail(self, session_id: str) -> Optional[Dict[str, object]]:
        return self.get_recording(session_id)

    # ------------------------------------------------------------------ ingest
    def heartbeat(self, camera_id: str) -> None:
        self._heartbeats[camera_id] = time.time()
        self._ingest_connected[camera_id] = True
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            runtime.heartbeat()

    def set_ingest_connected(self, camera_id: str, connected: bool) -> None:
        self._ingest_connected[camera_id] = bool(connected)
        if connected:
            self._heartbeats[camera_id] = time.time()
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            runtime.set_ingest_connected(connected)

    def submit_jpeg(self, camera_id: str, payload: bytes) -> bool:
        runtime = self._runtime_for(camera_id)
        if runtime is None:
            return False
        self._heartbeats[camera_id] = time.time()
        self._ingest_connected[camera_id] = True
        return runtime.submit_jpeg(payload)

    def _inactive_online(self, camera_id: str) -> bool:
        if self._ingest_connected.get(camera_id):
            return time.time() - self._heartbeats.get(camera_id, 0.0) < 12.0
        return False

    # ------------------------------------------------------------------ calibration
    def save_calibration(
        self,
        camera_id: str,
        anchors_px: Dict[str, List[float]],
        method: str = "manual",
    ) -> Optional[CourtCalibrator]:
        camera = self.registry.get(camera_id)
        if camera is None:
            return None
        clean = {
            name: (float(point[0]), float(point[1]))
            for name, point in anchors_px.items()
            if isinstance(point, (list, tuple)) and len(point) == 2
        }
        if len(clean) < 4:
            raise ValueError("At least 4 valid court anchors are required.")
        cal = CourtCalibrator(anchors_px=clean)
        cal.method = method
        path = self.registry.calibration_path(camera_id)
        cal.save(path)
        self.registry.update(camera_id, calib_method=method)
        # Apply to whichever runtime owns the camera, single-channel or match.
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            runtime.set_calibrator(cal)
        return cal

    def auto_calibrate(self, camera_id: str) -> Dict[str, object]:
        runtime = self._require_active_runtime(camera_id)
        frame = self._raw_frame(runtime)
        if frame is None:
            raise ValueError("No frame available. Activate the camera and wait for video.")
        quad, confidence, note = detect_court_quad(frame)
        if quad is None:
            raise ValueError(note)
        cal = self.save_calibration(camera_id, anchors_from_quad(quad), method="auto")
        return {
            "ok": True,
            "method": "auto",
            "confidence": confidence,
            "note": note,
            "anchors_px": anchors_from_quad(quad),
            "reproj_error_cm": round(cal.reproj_error_cm, 2) if cal else None,
        }

    def segment_calibrate(self, camera_id: str) -> Dict[str, object]:
        runtime = self._require_active_runtime(camera_id)
        weights = os.getenv("CLEAR_COURT_SEG_WEIGHTS", "")
        if not weights:
            raise ValueError("Court segmentation is not configured. Set CLEAR_COURT_SEG_WEIGHTS.")
        frame = self._raw_frame(runtime)
        if frame is None:
            raise ValueError("No frame available. Activate the camera and wait for video.")
        quad, confidence, note = detect_court_with_segmentation(frame, weights)
        if quad is None:
            raise ValueError(note)
        cal = self.save_calibration(camera_id, anchors_from_quad(quad), method="segmentation")
        return {
            "ok": True,
            "method": "segmentation",
            "confidence": confidence,
            "note": note,
            "anchors_px": anchors_from_quad(quad),
            "reproj_error_cm": round(cal.reproj_error_cm, 2) if cal else None,
        }

    def _require_active_runtime(self, camera_id: str) -> FieldCameraRuntime:
        runtime = self._runtime_for(camera_id)
        if runtime is None:
            raise ValueError("Camera is not active.")
        return runtime

    def _raw_frame(self, runtime: FieldCameraRuntime) -> Optional[np.ndarray]:
        with runtime.lock:
            return None if runtime.raw_frame is None else runtime.raw_frame.copy()

    # ------------------------------------------------------------------ snapshots
    def snapshot_jpeg(self, camera_id: str, raw: bool = False) -> Optional[bytes]:
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            return runtime.snapshot_jpeg(raw=raw)
        return None

    def save_snapshot(self, camera_id: str, raw: bool = False) -> Optional[Path]:
        jpeg = self.snapshot_jpeg(camera_id, raw=raw)
        if jpeg is None:
            return None
        session_dir = self.registry.session_dir(camera_id)
        shots = session_dir / "snapshots"
        shots.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        path = shots / f"{stamp}{'_raw' if raw else ''}.jpg"
        path.write_bytes(jpeg)
        runtime = self._runtime_for(camera_id)
        detections = dict(runtime.detections) if runtime is not None else {}
        line = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "camera_id": camera_id,
            "event": "snapshot",
            "raw": raw,
            "path": str(path),
            "detections": detections,
        }
        with (session_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
        return path

    # ------------------------------------------------------------------ stats
    def viewer_count(self, camera_id: str, delta: int) -> int:
        runtime = self._runtime_for(camera_id)
        if runtime is not None:
            with runtime.lock:
                runtime.viewers = max(0, runtime.viewers + delta)
                return runtime.viewers
        return 0

    def active_stats(self) -> Optional[Dict[str, object]]:
        if self.active_id is None:
            return None
        return self.get_camera(self.active_id)


def _resize_max_width(frame: np.ndarray, max_width: int) -> np.ndarray:
    h, w = frame.shape[:2]
    if w <= max_width:
        return frame
    scale = max_width / float(w)
    return cv2.resize(frame, (max_width, max(1, int(round(h * scale)))), interpolation=cv2.INTER_AREA)


def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _draw_box(
    frame: np.ndarray,
    bbox: Tuple[float, float, float, float],
    color: Tuple[int, int, int],
    label: str,
    thickness: int = 2,
) -> None:
    x1, y1, x2, y2 = [int(round(v)) for v in bbox]
    cv2.rectangle(frame, (x1, y1), (x2, y2), color, thickness, cv2.LINE_AA)
    (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.44, 1)
    ty = max(th + 6, y1 - 6)
    cv2.rectangle(frame, (x1, ty - th - 5), (x1 + tw + 8, ty + 4), (18, 22, 28), -1)
    cv2.putText(frame, label, (x1 + 4, ty - 2), cv2.FONT_HERSHEY_SIMPLEX, 0.44, color, 1, cv2.LINE_AA)
