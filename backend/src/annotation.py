"""Ground-truth annotation helpers shared by the local annotator and the web platform.

- ``fit_calibration``: fit an image-to-court homography from clicked court points and
  report honest accuracy: fit residuals, leave-one-out error and held-out check-point error.
- ``mot_rows``: player boxes as MOT 1.1 ground-truth rows (``gt.txt``) for py-motmetrics.

Court coordinates follow ``src.calibration.court_geometry``: metres, origin at the far-left
doubles corner, x across the court (0..10.97), y towards the near baseline (0..23.77).
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Mapping, Sequence

import cv2
import numpy as np

from src.calibration.court_geometry import ANCHOR_COORDS_M

Point = Sequence[float]


def _err_cm(H: np.ndarray, name: str, uv: Point) -> float:
    x, y = cv2.perspectiveTransform(np.array([[uv]], dtype=np.float64), H)[0, 0]
    gx, gy = ANCHOR_COORDS_M[name]
    return float(np.hypot(x - gx, y - gy) * 100.0)


def _fit(names: List[str], anchors_px: Mapping[str, Point]) -> np.ndarray | None:
    src = np.array([anchors_px[n] for n in names], dtype=np.float64)
    dst = np.array([ANCHOR_COORDS_M[n] for n in names], dtype=np.float64)
    H, _ = cv2.findHomography(src, dst, 0)  # plain least squares: every click counts
    return H


def _summary(errors: Dict[str, float]):
    if not errors:
        return None
    v = list(errors.values())
    return {"mean_cm": round(float(np.mean(v)), 1), "max_cm": round(float(np.max(v)), 1), "n": len(v)}


def clean_points(raw) -> Dict[str, List[float]]:
    """Keep only known court point names with two finite numbers."""
    out: Dict[str, List[float]] = {}
    if not isinstance(raw, dict):
        return out
    for name, uv in raw.items():
        if name not in ANCHOR_COORDS_M or not isinstance(uv, (list, tuple)) or len(uv) != 2:
            continue
        try:
            u, v = float(uv[0]), float(uv[1])
        except (TypeError, ValueError):
            continue
        if np.isfinite(u) and np.isfinite(v):
            out[name] = [round(u, 1), round(v, 1)]
    return out


def fit_calibration(anchors_px, checks_px) -> dict:
    """Fit H (image px -> court m) from >= 4 anchors and measure its error in cm.

    ``residual_cm`` is the error on the fitting points (optimistic). ``leave_one_out_cm``
    refits without each anchor in turn (needs >= 5). ``check_cm`` uses points never used
    for fitting. Report the last two.
    """
    anchors = clean_points(anchors_px)
    checks = {k: v for k, v in clean_points(checks_px).items() if k not in anchors}
    result: dict = {"anchors_px": anchors, "checks_px": checks, "ok": False}
    names = list(anchors)
    if len(names) < 4:
        result["message"] = f"Need at least 4 fit points, have {len(names)}."
        return result

    H = _fit(names, anchors)
    if H is None or not np.all(np.isfinite(H)):
        result["message"] = "Could not fit a homography: check that the points are not all on one line."
        return result

    residual = {n: round(_err_cm(H, n, anchors[n]), 1) for n in names}
    loo: Dict[str, float] = {}
    if len(names) >= 5:
        for leave in names:
            H_l = _fit([n for n in names if n != leave], anchors)
            if H_l is not None:
                loo[leave] = round(_err_cm(H_l, leave, anchors[leave]), 1)
    check = {n: round(_err_cm(H, n, uv), 1) for n, uv in checks.items()}

    result.update(
        ok=True,
        H_img_to_court=H.tolist(),
        H_court_to_img=np.linalg.inv(H).tolist(),
        num_anchors=len(names),
        residual_cm=residual,
        residual_summary=_summary(residual),
        leave_one_out_cm=loo,
        leave_one_out_summary=_summary(loo),
        check_cm=check,
        check_summary=_summary(check),
    )
    return result


def mot_rows(boxes_by_frame: Mapping[str, Iterable[dict]], done: Iterable[int]) -> List[str]:
    """MOT 1.1 rows ``frame,id,left,top,width,height,conf,class,visibility`` for done frames.

    ``frame`` is the source frame index + 1 (MOT is 1-based).
    """
    rows: List[str] = []
    for idx in sorted({int(f) for f in done}):
        for box in boxes_by_frame.get(str(idx), []) or []:
            x1, y1, x2, y2 = box["bbox"]
            rows.append(f"{idx + 1},{int(box['id'])},{x1:.1f},{y1:.1f},{x2 - x1:.1f},{y2 - y1:.1f},1,1,1")
    return rows
