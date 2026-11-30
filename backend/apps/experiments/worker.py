"""GPU work for the Training tab, run as a child process so it can be stopped and resumed.

    python -m apps.experiments.worker train <spec.json>
    python -m apps.experiments.worker eval  <spec.json>

No Django here: the runner (apps.experiments.training) writes a spec, starts this, reads
the files it leaves (Ultralytics' results.csv while training, ``out`` JSON after eval) and
kills it when the GPU is needed for a live game.

*train* spec: {data, model, imgsz, epochs, freeze, lr0, batch, project, name, resume, seed, patience}
*eval* spec:  {weights, imgsz, splits: {split: {images: [path], labels: [path|null]}}, out,
               ball_conf, f1_px}

Scoring is the same for every model, pretrained or fine-tuned: predictions are mapped to
CLEAR's classes by name (COCO "sports ball" -> ball, "person" -> player), then

* ``ball_f1``/``ball_p``/``ball_r``: the top ball prediction per image (conf >= ball_conf)
  is a hit when its centre is within ``f1_px`` pixels of a labelled ball (README: 5 px),
  as in scripts/evaluate.py;
* ``ball_map50``/``player_map50``: average precision at IoU 0.5 over the split;
* ``fps``: predictions per second on this machine; ``size_mb``: the weights file.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

CLASSES = ['ball', 'player']
BALL, PLAYER = 0, 1
NAME_MAP = {
    'ball': BALL, 'sports ball': BALL, 'tennis ball': BALL, 'tennis-ball': BALL, 'tennisball': BALL,
    'player': PLAYER, 'person': PLAYER, 'players': PLAYER, 'tennis player': PLAYER,
}


def map_class(name: str) -> Optional[int]:
    n = str(name).strip().lower().replace('_', ' ')
    if n in NAME_MAP:
        return NAME_MAP[n]
    if 'ball' in n:
        return BALL
    if 'player' in n or 'person' in n:
        return PLAYER
    return None


# ------------------------------------------------------------------ scoring (pure)
def iou(a: Sequence[float], b: Sequence[float]) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def ap50(preds: List[Tuple[int, float, Sequence[float]]], gts: Dict[int, List[Sequence[float]]]) -> Optional[float]:
    """Average precision at IoU 0.5 (all-point interpolation).

    ``preds``: (image index, confidence, xyxy) for one class across the split.
    ``gts``: image index -> labelled xyxy boxes of that class. None when nothing is labelled.
    """
    n_gt = sum(len(v) for v in gts.values())
    if n_gt == 0:
        return None
    used = {k: [False] * len(v) for k, v in gts.items()}
    tp = []
    for img, _, box in sorted(preds, key=lambda p: -p[1]):
        best, best_j = 0.5, -1
        for j, g in enumerate(gts.get(img, [])):
            if not used[img][j]:
                o = iou(box, g)
                if o >= best:
                    best, best_j = o, j
        if best_j >= 0:
            used[img][best_j] = True
            tp.append(1)
        else:
            tp.append(0)
    if not tp:
        return 0.0
    tp_c = np.cumsum(tp)
    fp_c = np.cumsum(1 - np.asarray(tp))
    recall = tp_c / n_gt
    precision = tp_c / np.maximum(tp_c + fp_c, 1e-9)
    mrec = np.concatenate([[0.0], recall, [1.0]])
    mpre = np.concatenate([[1.0], precision, [0.0]])
    mpre = np.flip(np.maximum.accumulate(np.flip(mpre)))
    idx = np.where(mrec[1:] != mrec[:-1])[0]
    return float(np.sum((mrec[idx + 1] - mrec[idx]) * mpre[idx + 1]))


def ball_f1(top: Dict[int, Optional[Sequence[float]]], gts: Dict[int, List[Sequence[float]]], px: float) -> Optional[Dict[str, float]]:
    """Centre-distance F1 for the ball, one prediction per image (scripts/evaluate.py rules).

    ``top``: image index -> the most confident ball box, or None. Images with a labelled
    ball count as TP (within ``px``), FP (too far) or FN (no prediction); a prediction on
    an image without a labelled ball is an FP.
    """
    if not any(gts.get(i) for i in top):
        return None
    tp = fp = fn = 0
    for i, box in top.items():
        g = gts.get(i) or []
        if not g:
            fp += box is not None
            continue
        if box is None:
            fn += 1
            continue
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        d = min(np.hypot(cx - (b[0] + b[2]) / 2, cy - (b[1] + b[3]) / 2) for b in g)
        if d <= px:
            tp += 1
        else:
            fp += 1
    p = tp / max(1, tp + fp)
    r = tp / max(1, tp + fn)
    return {'ball_f1': round(2 * p * r / max(1e-9, p + r), 4), 'ball_p': round(p, 4), 'ball_r': round(r, 4)}


def read_yolo_labels(path: Optional[str], w: int, h: int) -> Dict[int, List[List[float]]]:
    """YOLO txt (cls cx cy bw bh, normalised) -> {cls: [xyxy px]} for CLEAR's class ids."""
    out: Dict[int, List[List[float]]] = {BALL: [], PLAYER: []}
    if not path or not Path(path).exists():
        return out
    for line in Path(path).read_text().splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        c, cx, cy, bw, bh = int(float(parts[0])), *map(float, parts[1:5])
        if c in out:
            out[c].append([(cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h])
    return out


# ------------------------------------------------------------------ modes
def _device():
    try:
        import torch

        return 0 if torch.cuda.is_available() else 'cpu'
    except Exception:  # noqa: BLE001
        return 'cpu'


def run_train(spec: dict) -> None:
    from ultralytics import YOLO

    last = Path(spec['project']) / spec['name'] / 'weights' / 'last.pt'
    if spec.get('resume') and last.exists():
        print(f'[worker] resuming {last}', flush=True)
        YOLO(str(last)).train(resume=True)
        return
    YOLO(spec['model']).train(
        data=spec['data'], epochs=int(spec['epochs']), imgsz=int(spec['imgsz']), freeze=int(spec.get('freeze') or 0) or None,
        lr0=float(spec['lr0']), batch=int(spec.get('batch') or 16), project=spec['project'], name=spec['name'],
        exist_ok=True, seed=int(spec.get('seed') or 0), patience=int(spec.get('patience') or 50),
        device=_device(), plots=False, verbose=False,
    )


def run_eval(spec: dict) -> None:
    import cv2
    from ultralytics import YOLO

    weights = spec['weights']
    model = YOLO(weights)
    names = model.names if isinstance(model.names, dict) else dict(enumerate(model.names))
    cls_map = {int(k): map_class(v) for k, v in names.items()}
    imgsz, device = int(spec.get('imgsz') or 640), _device()
    ball_conf, px = float(spec.get('ball_conf', 0.2)), float(spec.get('f1_px', 5.0))

    result: Dict[str, Dict[str, float]] = {}
    speed_n, speed_t = 0, 0.0
    for split, data in spec['splits'].items():
        images, labels = data['images'], data['labels']
        preds = {BALL: [], PLAYER: []}
        gts = {BALL: {}, PLAYER: {}}
        top: Dict[int, Optional[List[float]]] = {}
        for i, (img_path, lab_path) in enumerate(zip(images, labels)):
            img = cv2.imread(img_path)
            if img is None:
                continue
            h, w = img.shape[:2]
            g = read_yolo_labels(lab_path, w, h)
            gts[BALL][i], gts[PLAYER][i] = g[BALL], g[PLAYER]
            t0 = time.perf_counter()
            r = model.predict(img, imgsz=imgsz, conf=0.001, device=device, verbose=False)[0]
            speed_t += time.perf_counter() - t0
            speed_n += 1
            best = None
            for box, conf, c in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist(), r.boxes.cls.tolist()):
                k = cls_map.get(int(c))
                if k is None:
                    continue
                preds[k].append((i, float(conf), box))
                if k == BALL and conf >= ball_conf and (best is None or conf > best[0]):
                    best = (conf, box)
            top[i] = best[1] if best else None
            if i % 50 == 0:
                print(f'[worker] eval {split} {i + 1}/{len(images)}', flush=True)
        scores: Dict[str, float] = {}
        f1 = ball_f1(top, gts[BALL], px)
        if f1:
            scores.update(f1)
        for key, k in (('ball_map50', BALL), ('player_map50', PLAYER)):
            ap = ap50(preds[k], gts[k])
            if ap is not None:
                scores[key] = round(ap, 4)
        result[split] = scores

    size = Path(weights).stat().st_size / 1e6 if Path(weights).exists() else None
    run = {'fps': round(speed_n / speed_t, 2)} if speed_t > 0 else {}
    if size is not None:
        run['size_mb'] = round(size, 2)
    out = {'splits': result, 'run': run, 'classes': {str(k): names[k] for k in names if cls_map.get(k) is not None}}
    Path(spec['out']).write_text(json.dumps(out, indent=1))
    print('[worker] eval done', flush=True)


def main(argv: List[str]) -> int:
    if len(argv) != 3 or argv[1] not in ('train', 'eval'):
        print(__doc__)
        return 2
    spec = json.loads(Path(argv[2]).read_text())
    (run_train if argv[1] == 'train' else run_eval)(spec)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
