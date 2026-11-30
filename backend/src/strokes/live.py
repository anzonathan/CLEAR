"""Live stroke detection: run the offline StrokeDetector over a short rolling window.

A swing is only known once its wrist-speed peak has passed, so labels appear a few
frames after contact. Each swing is reported once.
"""

from __future__ import annotations

from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

import numpy as np

from src.strokes.stroke_detector import Stroke, StrokeDetector


class LiveStrokes:
    def __init__(self, fps: float, window_s: float = 3.0, every_n: int = 3, settle_frames: int = 2, **detector_kwargs) -> None:
        self.fps = max(1.0, float(fps))
        self.window_s = window_s
        self.every_n = max(1, every_n)
        self.settle_frames = settle_frames  # a peak needs a frame after it before it counts
        self.detector_kwargs = detector_kwargs
        self.buf: Dict[int, Deque[Tuple[int, Optional[np.ndarray], str]]] = {}
        self.last_emitted: Dict[int, int] = {}
        self._n = 0

    def add(self, player_id: int, frame_idx: int, keypoints: Optional[np.ndarray], court_half: str) -> None:
        maxlen = max(8, int(self.window_s * self.fps))
        q = self.buf.setdefault(player_id, deque(maxlen=maxlen))
        if q.maxlen != maxlen:
            q = self.buf[player_id] = deque(q, maxlen=maxlen)
        q.append((int(frame_idx), keypoints, court_half))

    def poll(self, frame_idx: int) -> List[Stroke]:
        """New strokes since the last call (checked every ``every_n`` calls)."""
        self._n += 1
        if self._n % self.every_n:
            return []
        det = StrokeDetector(fps=self.fps, **self.detector_kwargs)
        for pid, q in self.buf.items():
            for f, k, half in q:
                det.add(pid, f, k, half)
        gap = max(1, int(round(det.min_gap_s * self.fps)))
        out = []
        for st in det.detect():
            if st.frame > frame_idx - self.settle_frames:
                continue
            last = self.last_emitted.get(st.player_id)
            if last is not None and st.frame <= last + gap:
                continue
            self.last_emitted[st.player_id] = st.frame
            out.append(st)
        return out

    def reset(self) -> None:
        self.buf.clear()
        self.last_emitted.clear()
