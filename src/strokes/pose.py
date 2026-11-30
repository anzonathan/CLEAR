"""YOLOv8-pose keypoints for tracked players.

Each tracked player box is cropped with padding and upscaled before pose estimation,
because the far player is often under 100 px tall in a 1080p frame.
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

import cv2
import numpy as np

BBox = Tuple[float, float, float, float]


class PoseEstimator:
    def __init__(
        self,
        weights: str = "yolov8n-pose.pt",
        device: str = "cpu",
        pad: float = 0.25,
        min_crop_h: int = 256,
        imgsz: int = 320,
        conf: float = 0.25,
    ) -> None:
        from ultralytics import YOLO  # lazy: keeps the stroke logic importable without torch

        self.model = YOLO(weights)
        self.device = device
        self.pad = pad
        self.min_crop_h = min_crop_h
        self.imgsz = imgsz
        self.conf = conf

    def _crop(self, frame: np.ndarray, bbox: BBox):
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = bbox
        bw, bh = x2 - x1, y2 - y1
        cx1 = int(max(0, x1 - self.pad * bw))
        cy1 = int(max(0, y1 - self.pad * bh))
        cx2 = int(min(w, x2 + self.pad * bw))
        cy2 = int(min(h, y2 + self.pad * bh))
        if cx2 - cx1 < 4 or cy2 - cy1 < 4:
            return None
        crop = frame[cy1:cy2, cx1:cx2]
        s = max(1.0, self.min_crop_h / crop.shape[0])
        if s > 1.0:
            crop = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
        return crop, (cx1, cy1), s

    def estimate(self, frame_bgr: np.ndarray, bboxes: Dict[int, BBox]) -> Dict[int, Optional[np.ndarray]]:
        """Return {player_id: (17, 3) keypoints in frame pixels as (x, y, conf), or None}."""
        ids, crops, meta = [], [], []
        out: Dict[int, Optional[np.ndarray]] = {pid: None for pid in bboxes}
        for pid, bb in bboxes.items():
            c = self._crop(frame_bgr, bb)
            if c is None:
                continue
            ids.append(pid)
            crops.append(c[0])
            meta.append(c[1:])
        if not crops:
            return out

        results = self.model.predict(crops, imgsz=self.imgsz, conf=self.conf, device=self.device, verbose=False)
        for pid, res, (offset, s), crop in zip(ids, results, meta, crops):
            if res.keypoints is None or res.boxes is None or len(res.boxes) == 0:
                continue
            # choose the person nearest the crop centre, weighted by confidence
            ch, cw = crop.shape[:2]
            boxes = res.boxes.xyxy.cpu().numpy()
            confs = res.boxes.conf.cpu().numpy()
            centres = np.stack([(boxes[:, 0] + boxes[:, 2]) / 2, (boxes[:, 1] + boxes[:, 3]) / 2], axis=1)
            dist = np.hypot(centres[:, 0] - cw / 2, centres[:, 1] - ch / 2) / max(cw, ch)
            best = int(np.argmin(dist - 0.5 * confs))
            k = res.keypoints.data[best].cpu().numpy().astype(np.float64)  # (17, 3)
            k[:, 0] = k[:, 0] / s + offset[0]
            k[:, 1] = k[:, 1] / s + offset[1]
            out[pid] = k
        return out


_POSE_CACHE: Dict[Tuple[str, str], "PoseEstimator"] = {}
_WARNED = False


def load_pose_estimator(device: str = "cpu") -> Optional["PoseEstimator"]:
    """Shared pose model for offline analysis, or None when disabled or unavailable.

    ``CLEAR_STROKES=0`` turns stroke analysis off. ``CLEAR_POSE_WEIGHTS`` points at the
    weights file (default ``models/yolov8n-pose.pt``, falling back to ``yolov8n-pose.pt``).
    """
    global _WARNED
    import os
    from pathlib import Path

    if os.getenv("CLEAR_STROKES", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    weights = os.getenv("CLEAR_POSE_WEIGHTS", "models/yolov8n-pose.pt")
    if not Path(weights).exists():
        weights = "yolov8n-pose.pt"
    key = (weights, device)
    if key in _POSE_CACHE:
        return _POSE_CACHE[key]
    try:
        est = PoseEstimator(weights=weights, device=device)
    except Exception as exc:
        if not _WARNED:
            print(f"[CLEAR] WARNING: pose model unavailable ({exc}); stroke analysis skipped.", flush=True)
            _WARNED = True
        return None
    _POSE_CACHE[key] = est
    return est
