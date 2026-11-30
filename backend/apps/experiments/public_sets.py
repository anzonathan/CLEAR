"""Public datasets as sweep batches: upload a ZIP (or give an https URL) and it becomes a batch.

Two layouts are understood:

* **YOLO** (Roboflow export, or any ``data.yaml`` + ``images/`` + ``labels/``): classes are
  mapped to CLEAR's by name ("ball", "tennis ball", "sports ball" -> ball; "player",
  "person" -> player). Other classes are dropped.
* **TrackNet** (``Label.csv`` beside the frames, columns ``file name, visibility,
  x-coordinate, y-coordinate``): each visible ball becomes a square box of
  ``TRACKNET_BOX_PX`` pixels around its centre. Frames with no visible ball stay as
  negatives.

Files land in <data dir>/sweep/sets/<batch id>/. ``manifest.json`` lists every image with
its label file in CLEAR's class ids (0 ball, 1 player).
"""

from __future__ import annotations

import csv
import json
import logging
import shutil
import threading
import urllib.request
import zipfile
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections

from .models import DataBatch
from .worker import BALL, PLAYER, map_class

log = logging.getLogger(__name__)

IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}
TRACKNET_BOX_PX = 16
MAX_IMAGES = 200_000
MAX_DOWNLOAD_BYTES = 20 * 1024 ** 3
_lock = threading.Lock()


def sweep_root() -> Path:
    return Path(settings.CLEAR_DATA_DIR) / 'sweep'


def set_dir(batch_id: str) -> Path:
    return sweep_root() / 'sets' / batch_id


def manifest(batch_id: str):
    p = set_dir(batch_id) / 'manifest.json'
    return json.loads(p.read_text()) if p.exists() else None


# ------------------------------------------------------------------ parsing
def _safe_extract(zip_path: Path, dest: Path) -> None:
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if dest not in target.parents and target != dest:
                raise ValueError(f'Unsafe path in ZIP: {info.filename}')
        zf.extractall(dest)


def _names(yaml_path: Path):
    import yaml

    data = yaml.safe_load(yaml_path.read_text()) or {}
    names = data.get('names') or []
    return {int(k): v for k, v in names.items()} if isinstance(names, dict) else dict(enumerate(names))


def _image_size(path: Path):
    from PIL import Image

    with Image.open(path) as im:
        return im.size


def parse_yolo(raw: Path, out: Path):
    yamls = sorted(raw.rglob('data.yaml'), key=lambda p: len(p.parts))
    if not yamls:
        return None
    cls_map = {k: map_class(v) for k, v in _names(yamls[0]).items()}
    labels_dir = out / 'labels'
    labels_dir.mkdir(parents=True, exist_ok=True)
    samples, seen = [], set()
    for img in sorted(raw.rglob('*')):
        if img.suffix.lower() not in IMAGE_EXT or '/images/' not in img.as_posix():
            continue
        lab = Path(img.as_posix().replace('/images/', '/labels/')).with_suffix('.txt')
        lines = []
        if lab.exists():
            for line in lab.read_text().splitlines():
                parts = line.split()
                if len(parts) >= 5:
                    c = cls_map.get(int(float(parts[0])))
                    if c is not None:
                        lines.append(' '.join([str(c), *parts[1:5]]))
        name = f'{len(samples):07d}'
        (labels_dir / f'{name}.txt').write_text('\n'.join(lines) + ('\n' if lines else ''))
        samples.append({'image': str(img.resolve()), 'labels': str((labels_dir / f'{name}.txt').resolve()),
                        'ball': any(x.startswith(f'{BALL} ') for x in lines),
                        'player': any(x.startswith(f'{PLAYER} ') for x in lines)})
        seen.update(int(x.split()[0]) for x in lines)
        if len(samples) > MAX_IMAGES:
            raise ValueError(f'More than {MAX_IMAGES} images. Split the set into smaller uploads.')
    labelled = [c for c, k in (('ball', BALL), ('player', PLAYER)) if k in set(cls_map.values())]
    return {'format': 'yolo', 'classes': {str(k): v for k, v in _names(yamls[0]).items()}, 'labelled': labelled, 'samples': samples}


def parse_tracknet(raw: Path, out: Path):
    csvs = sorted(raw.rglob('Label.csv'))
    if not csvs:
        return None
    labels_dir = out / 'labels'
    labels_dir.mkdir(parents=True, exist_ok=True)
    samples = []
    for c in csvs:
        with c.open(newline='') as fh:
            for row in csv.DictReader(fh):
                row = {k.strip().lower(): (v or '').strip() for k, v in row.items() if k}
                img = c.parent / row.get('file name', '')
                if not row.get('file name') or not img.exists():
                    continue
                w, h = _image_size(img)
                lines = []
                if row.get('visibility', '0') not in ('0', '') and row.get('x-coordinate') and row.get('y-coordinate'):
                    x, y, s = float(row['x-coordinate']), float(row['y-coordinate']), TRACKNET_BOX_PX
                    lines.append(f'{BALL} {x / w:.6f} {y / h:.6f} {s / w:.6f} {s / h:.6f}')
                name = f'{len(samples):07d}'
                (labels_dir / f'{name}.txt').write_text('\n'.join(lines) + ('\n' if lines else ''))
                samples.append({'image': str(img.resolve()), 'labels': str((labels_dir / f'{name}.txt').resolve()),
                                'ball': bool(lines), 'player': False})
                if len(samples) > MAX_IMAGES:
                    raise ValueError(f'More than {MAX_IMAGES} images. Split the set into smaller uploads.')
    return {'format': 'tracknet', 'box_px': TRACKNET_BOX_PX, 'labelled': ['ball'], 'samples': samples}


def build(batch_id: str, zip_path: Path) -> dict:
    """Extract and index one upload. Returns the manifest (also written to disk)."""
    out = set_dir(batch_id)
    if out.exists():
        shutil.rmtree(out)
    raw = out / 'raw'
    raw.mkdir(parents=True)
    _safe_extract(zip_path, raw)
    man = parse_yolo(raw, out) or parse_tracknet(raw, out)
    if man is None:
        raise ValueError('No data.yaml (YOLO / Roboflow) or Label.csv (TrackNet) found in the ZIP.')
    if not man['samples']:
        raise ValueError('The ZIP has no labelled images.')
    (out / 'manifest.json').write_text(json.dumps(man))
    return man


# ------------------------------------------------------------------ background jobs
def _set(batch_id, **fields):
    DataBatch.objects.filter(pk=batch_id).update(**fields)


def _process(batch_id: str, zip_path: Path, url: str = '', cleanup: bool = True) -> None:
    close_old_connections()
    try:
        with _lock:
            if url:
                _set(batch_id, set_status='downloading')
                zip_path.parent.mkdir(parents=True, exist_ok=True)
                req = urllib.request.Request(url, headers={'User-Agent': 'clear-sweep/1.0'})
                with urllib.request.urlopen(req, timeout=60) as resp, zip_path.open('wb') as fh:  # noqa: S310 (https only, checked)
                    total = 0
                    while chunk := resp.read(1 << 20):
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            raise ValueError('The download is larger than 20 GB.')
                        fh.write(chunk)
            _set(batch_id, set_status='processing')
            man = build(batch_id, zip_path)
            s = man['samples']
            _set(batch_id, set_status='ready', set_error='', labelled=man['labelled'],
                 ball_frames=sum(1 for x in s if x['ball']), player_frames=sum(1 for x in s if x['player']))
    except Exception as exc:  # noqa: BLE001
        log.exception('public set %s failed', batch_id)
        _set(batch_id, set_status='failed', set_error=str(exc)[:500])
    finally:
        if cleanup:
            zip_path.unlink(missing_ok=True)
        close_old_connections()


def start(batch_id: str, zip_path: Path, url: str = '') -> None:
    threading.Thread(target=_process, args=(batch_id, zip_path, url), daemon=True).start()


def upload_path(batch_id: str) -> Path:
    p = sweep_root() / 'uploads'
    p.mkdir(parents=True, exist_ok=True)
    return p / f'{batch_id}.zip'
