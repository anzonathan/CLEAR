"""Ground-truth annotation jobs: player boxes (MOT) and court homography points.

A job is one video range. Sources:
  - recorded clips ``{game_id, end, segment_id|null}``, picked directly or taken from a dataset
    export (one job per clip), with the camera's saved calibration as starting fit points;
  - an uploaded video, sent in chunks (the proxy and Cloudflare cap one request at 100 MB).

Frames are extracted in a background thread, one job at a time, to
<field data dir>/annotations/<job id>/frames/<frame:06d>.jpg, then YOLO person boxes are
added as suggestions. Labels are merged per frame so several people can share a job.
"""

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from . import datasets, services
from .models import AnnotationJob, DatasetExport, Game
from .services import GameError

log = logging.getLogger(__name__)

DEFAULT_STEP = 2
MAX_FRAMES_DEFAULT = 600
MAX_FRAMES_LIMIT = 3000
MAX_IDS = 4
MAX_UPLOAD_BYTES = 20 * 1024 ** 3  # long phone recordings run to several GB
MAX_CHUNK_BYTES = 64 * 1024 ** 2
VIDEO_EXTS = {'.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm'}
UPLOAD_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,40}$')
PRELABEL_IMGSZ = 1280

_run_lock = threading.Lock()
_active: set[str] = set()
_active_lock = threading.Lock()


# ------------------------------------------------------------------ paths
def root_dir():
    return Path(services.require_manager().data_dir) / 'annotations'


def job_dir(job):
    return root_dir() / job.id


def frame_path(job, idx):
    return job_dir(job) / 'frames' / f'{int(idx):06d}.jpg'


def uploads_dir():
    d = root_dir() / 'uploads'
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ options
def clean_options(raw):
    raw = raw if isinstance(raw, dict) else {}
    try:
        step = int(raw.get('step', DEFAULT_STEP))
        max_frames = int(raw.get('max_frames', MAX_FRAMES_DEFAULT))
    except (TypeError, ValueError):
        raise GameError('step and max_frames must be whole numbers.')
    if not 1 <= step <= 60:
        raise GameError('step must be between 1 and 60.')
    if not 10 <= max_frames <= MAX_FRAMES_LIMIT:
        raise GameError(f'max_frames must be between 10 and {MAX_FRAMES_LIMIT}.')
    return {'step': step, 'max_frames': max_frames, 'prelabel': bool(raw.get('prelabel', True))}


def _video_meta(path):
    from .media import video_info

    info = video_info(Path(path))
    if not info['frames'] or not info['width']:
        raise GameError('The video could not be read. Is it a supported format?')
    return info


def _range(info, start_s, end_s, opts):
    fps = info['fps']
    first = max(0, int(round((start_s or 0) * fps)))
    last = info['frames'] - 1 if end_s is None else min(info['frames'] - 1, int(round(end_s * fps)) - 1)
    if first > last:
        raise GameError('The chosen range is empty or past the end of the video.')
    # Cap the number of frames; the cap trims the end of the range, never the step.
    last = min(last, first + opts['step'] * opts['max_frames'] - 1)
    return first, last


def _seed_calibration(calibration_path):
    """Start from the camera's saved anchor clicks, if any. They still count as fit points."""
    if not calibration_path or not Path(calibration_path).exists():
        return {}
    try:
        data = json.loads(Path(calibration_path).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    from src.annotation import fit_calibration

    res = fit_calibration(data.get('anchors_px') or {}, {})
    res['seeded_from'] = 'camera calibration'
    return res


# ------------------------------------------------------------------ create
def _start(job_ids):
    with _active_lock:
        _active.update(job_ids)
    threading.Thread(target=_run_queue, args=(list(job_ids),), daemon=True).start()


def create_from_clips(user, raw_selection, raw_options, export=None):
    opts = clean_options(raw_options)
    selection = datasets.clean_selection(raw_selection)
    games = datasets._games_for(selection)
    manager = services.require_manager()
    jobs = []
    for sel in selection:
        game = games[sel['game_id']]
        spec = datasets._clip_spec(game, sel, manager)
        if not spec['raw_path']:
            raise GameError(f'"{spec["label"]}" has no raw recording on the server.')
        info = _video_meta(spec['raw_path'])
        first, last = _range(info, spec['start_s'], spec['end_s'], opts)
        source = {'kind': 'clip', **sel, 'label': spec['label'], 'clip_id': spec['clip_id']}
        if export is not None:
            source.update(export_id=export.id, export_name=export.name)
        jobs.append(AnnotationJob(
            name=spec['label'][:160], created_by=user, source=source, video_path=str(spec['raw_path']),
            start_frame=first, end_frame=last, step=opts['step'], prelabel=opts['prelabel'],
            fps=info['fps'], width=info['width'], height=info['height'],
            calibration=_seed_calibration(spec['calibration_path']),
        ))
    AnnotationJob.objects.bulk_create(jobs)
    _start([j.id for j in jobs])
    return jobs


def create_from_export(user, export_id, raw_options, clips=None):
    """Jobs for an export's clips; ``clips`` limits it to some of them (e.g. the unlabelled ones)."""
    export = DatasetExport.objects.filter(id=export_id).first()
    if export is None:
        raise GameError('Export not found.', status=404)
    wanted = export.clips
    if clips is not None:
        keys = {(c['game_id'], c['end'], c['segment_id']) for c in datasets.clean_selection(clips)}
        wanted = [c for c in export.clips if (c['game_id'], c['end'], c['segment_id']) in keys]
        if len(wanted) != len(keys):
            raise GameError('Some of those clips are not in this export.')
    wanted = [c for c in wanted if Game.objects.filter(id=c['game_id']).exists()]
    if not wanted:
        raise GameError('None of the clips in this export still exist.')
    return create_from_clips(user, wanted, raw_options, export=export)


def jobs_for_clip(sel, jobs=None):
    """Annotation jobs made from this clip ({game_id, end, segment_id}), best first.

    Best = most frames done, then most stroke labels, then newest.
    """
    if jobs is None:
        jobs = AnnotationJob.objects.filter(status='ready')
    out = [
        j for j in jobs
        if (j.source or {}).get('kind') == 'clip'
        and j.source.get('game_id') == sel['game_id']
        and j.source.get('end') == sel['end']
        and (j.source.get('segment_id') or None) == (sel.get('segment_id') or None)
    ]

    def score(j):
        done = sum(1 for v in (j.labels or {}).values() if v.get('done'))
        st = j.strokes or {}
        return (done, bool(st.get('done')), len(st.get('items') or []), j.created_at)

    return sorted(out, key=score, reverse=True)


STROKE_TYPES = ('forehand', 'backhand', 'overhead')


def save_strokes(job, body, user):
    """Replace the job's swing labels: ``{items: [{frame, player, type}], done: bool}``."""
    body = body if isinstance(body, dict) else {}
    raw = body.get('items')
    if not isinstance(raw, list) or len(raw) > 5000:
        raise GameError('Send items as a list (at most 5000).')
    lo, hi = job.start_frame, job.end_frame if job.end_frame is not None else 10**9
    items, seen = [], set()
    for i, it in enumerate(raw):
        try:
            frame, player, kind = int(it['frame']), int(it['player']), str(it['type'])
        except (KeyError, TypeError, ValueError):
            raise GameError(f'Stroke {i + 1} needs frame, player and type.') from None
        if player not in (1, 2) or kind not in STROKE_TYPES:
            raise GameError(f'Stroke {i + 1}: player must be 1 or 2 and type one of {", ".join(STROKE_TYPES)}.')
        if not lo <= frame <= hi:
            raise GameError(f'Stroke {i + 1}: frame {frame} is outside this clip ({lo}-{hi}).')
        if (frame, player) not in seen:
            seen.add((frame, player))
            items.append({'frame': frame, 'player': player, 'type': kind})
    items.sort(key=lambda x: (x['frame'], x['player']))
    job.strokes = {'items': items, 'done': bool(body.get('done')), 'by': user.name or user.email}
    job.save(update_fields=['strokes', 'updated_at'])
    return job.strokes


def label_files(job):
    """Ground-truth files for one job, as {file name: text}. Used by job ZIPs and dataset exports.

    strokes.json uses the format scripts/eval_strokes.py reads.
    """
    from src.annotation import mot_rows

    boxes = {k: v.get('boxes', []) for k, v in (job.labels or {}).items()}
    done = sorted(int(k) for k, v in (job.labels or {}).items() if v.get('done'))
    rows = mot_rows(boxes, done)
    st = job.strokes or {}
    manifest = {
        'job_id': job.id, 'name': job.name, 'source': job.source, 'video_file': Path(job.video_path).name,
        'fps': job.fps, 'width': job.width, 'height': job.height,
        'start_frame': job.start_frame, 'end_frame': job.end_frame, 'step': job.step,
        'frames': job.frames, 'done_frames': done,
        'strokes_done': bool(st.get('done')), 'stroke_count': len(st.get('items') or []),
        'mot_frame_numbering': 'source frame index + 1',
        'exported_at': timezone.now().isoformat(),
    }
    return {
        'manifest.json': json.dumps(manifest, indent=1),
        'gt.txt': '\n'.join(rows) + ('\n' if rows else ''),
        'labels.json': json.dumps(job.labels, indent=1),
        'calibration.json': json.dumps(job.calibration, indent=1),
        'probes.json': json.dumps(job.probes, indent=1),
        'strokes.json': json.dumps({'fps': job.fps, 'done': bool(st.get('done')), 'strokes': st.get('items') or []}, indent=1),
    }


# ------------------------------------------------------------------ chunked upload
def _upload_meta_path(upload_id):
    return uploads_dir() / f'{upload_id}.json'


def _load_upload(upload_id, user):
    if not UPLOAD_ID_RE.fullmatch(upload_id or ''):
        raise GameError('Unknown upload.', status=404)
    try:
        meta = json.loads(_upload_meta_path(upload_id).read_text())
    except (OSError, json.JSONDecodeError):
        raise GameError('Unknown upload.', status=404)
    if meta['user_id'] != user.id:
        raise GameError('Unknown upload.', status=404)
    return meta


def init_upload(user, file_name, size):
    from .models import generate_id

    name = Path(str(file_name or 'video.mp4')).name[:200]
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_EXTS:
        raise GameError(f'Unsupported file type "{ext or "none"}". Use one of: {", ".join(sorted(VIDEO_EXTS))}.')
    try:
        size = int(size)
    except (TypeError, ValueError):
        raise GameError('size must be the file size in bytes.')
    if not 0 < size <= MAX_UPLOAD_BYTES:
        raise GameError(f'Files up to {MAX_UPLOAD_BYTES // 1024 ** 3} GB are supported.')
    # Same user, same file name and size, not finished: resume it instead of starting over.
    # The client then gets a 409 with the offset to continue from.
    for mp in uploads_dir().glob('*.json'):
        try:
            old = json.loads(mp.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if (old.get('user_id') == user.id and old.get('file_name') == name and old.get('size') == size
                and old.get('received', 0) < size and (uploads_dir() / f'{old["id"]}{old["ext"]}').exists()):
            return {'upload_id': old['id'], 'chunk_bytes': 16 * 1024 ** 2, 'received': old.get('received', 0)}
    upload_id = generate_id()
    meta = {'id': upload_id, 'user_id': user.id, 'file_name': name, 'ext': ext, 'size': size,
            'received': 0, 'created_at': timezone.now().isoformat()}
    (uploads_dir() / f'{upload_id}{ext}').write_bytes(b'')
    _upload_meta_path(upload_id).write_text(json.dumps(meta))
    return {'upload_id': upload_id, 'chunk_bytes': 16 * 1024 ** 2, 'received': 0}


def list_uploads(user):
    """The user's uploads still waiting on the server (finished or not), newest first."""
    out = []
    for mp in uploads_dir().glob('*.json'):
        try:
            meta = json.loads(mp.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get('user_id') != user.id:
            continue
        path = uploads_dir() / f'{meta["id"]}{meta.get("ext", "")}'
        if not path.exists():
            continue
        out.append({
            'id': meta['id'], 'file_name': meta.get('file_name'), 'size': meta.get('size'),
            'received': meta.get('received', 0), 'complete': meta.get('received') == meta.get('size'),
            'created_at': meta.get('created_at'),
        })
    out.sort(key=lambda m: m.get('created_at') or '', reverse=True)
    return out


def discard_upload(user, upload_id):
    meta = _load_upload(upload_id, user)
    (uploads_dir() / f'{upload_id}{meta["ext"]}').unlink(missing_ok=True)
    _upload_meta_path(upload_id).unlink(missing_ok=True)


def append_chunk(user, upload_id, offset, stream, length):
    meta = _load_upload(upload_id, user)
    try:
        offset, length = int(offset), int(length)
    except (TypeError, ValueError):
        raise GameError('offset and Content-Length are required.')
    if offset != meta['received']:
        # Tell the client where to resume rather than corrupting the file.
        raise GameError(f'Expected offset {meta["received"]}.', status=409)
    if not 0 < length <= MAX_CHUNK_BYTES or offset + length > meta['size']:
        raise GameError('Chunk size is out of range.')
    path = uploads_dir() / f'{upload_id}{meta["ext"]}'
    written = 0
    with path.open('ab') as fh:
        while written < length:
            buf = stream.read(min(1024 ** 2, length - written))
            if not buf:
                break
            fh.write(buf)
            written += len(buf)
    if written != length:
        with path.open('ab') as fh:
            fh.truncate(offset)
        raise GameError('The chunk arrived incomplete. Send it again.', status=409)
    meta['received'] = offset + written
    _upload_meta_path(upload_id).write_text(json.dumps(meta))
    return {'received': meta['received'], 'size': meta['size']}


def finish_upload(user, upload_id, body):
    meta = _load_upload(upload_id, user)
    if meta['received'] != meta['size']:
        raise GameError(f'Upload incomplete: {meta["received"]} of {meta["size"]} bytes.', status=409)
    opts = clean_options(body.get('options'))
    try:
        start_s = float(body.get('start_s') or 0)
        end_s = None if body.get('end_s') in (None, '') else float(body['end_s'])
    except (TypeError, ValueError):
        raise GameError('start_s and end_s must be numbers of seconds.')
    path = uploads_dir() / f'{upload_id}{meta["ext"]}'
    info = _video_meta(path)
    first, last = _range(info, start_s, end_s, opts)
    job = AnnotationJob.objects.create(
        name=(str(body.get('name') or '').strip() or meta['file_name'])[:160], created_by=user,
        source={'kind': 'upload', 'file_name': meta['file_name'], 'upload_id': upload_id},
        video_path=str(path), start_frame=first, end_frame=last, step=opts['step'], prelabel=opts['prelabel'],
        fps=info['fps'], width=info['width'], height=info['height'],
    )
    _upload_meta_path(upload_id).unlink(missing_ok=True)
    _start([job.id])
    return job


# ------------------------------------------------------------------ background work
def _set(job_id, **fields):
    AnnotationJob.objects.filter(id=job_id).update(**fields)


def _run_queue(job_ids):
    close_old_connections()
    try:
        for job_id in job_ids:
            with _run_lock:
                _run_job(job_id)
    finally:
        with _active_lock:
            _active.difference_update(job_ids)
        close_old_connections()


def _run_job(job_id):
    import cv2

    try:
        job = AnnotationJob.objects.get(id=job_id)
    except AnnotationJob.DoesNotExist:
        return
    try:
        _set(job_id, status='running', progress='Extracting frames', error='')
        out = job_dir(job) / 'frames'
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        cap = cv2.VideoCapture(job.video_path)
        if not cap.isOpened():
            raise RuntimeError(f'Cannot open {Path(job.video_path).name}')
        cap.set(cv2.CAP_PROP_POS_FRAMES, job.start_frame)
        frames, idx = [], job.start_frame
        total = (job.end_frame - job.start_frame) // job.step + 1
        while idx <= job.end_frame:
            ok, img = cap.read()
            if not ok:
                break
            if (idx - job.start_frame) % job.step == 0:
                cv2.imwrite(str(out / f'{idx:06d}.jpg'), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
                frames.append(idx)
                if len(frames) % 50 == 0:
                    _set(job_id, progress=f'Extracting frames {len(frames)}/{total}')
            idx += 1
        cap.release()
        if not frames:
            raise RuntimeError('No frames could be read from the video.')
        _set(job_id, frames=frames)

        prelabels = {}
        if job.prelabel:
            prelabels = _prelabel(job_id, out, frames)
        _set(job_id, status='ready', progress='', prelabels=prelabels)
    except Exception as exc:
        log.exception('Annotation job %s failed', job_id)
        _set(job_id, status='failed', progress='', error=str(exc)[:2000])


def _prelabel(job_id, frames_dir, frames):
    """YOLO person boxes as suggestions. Failure here is not fatal: annotate by hand."""
    try:
        from ultralytics import YOLO
        from src.detect.detector import HybridTennisDetector

        weights = getattr(settings, 'CLEAR_YOLO_WEIGHTS', '') or 'yolov8n.pt'
        device = HybridTennisDetector._resolve_device(os.getenv('CLEAR_DEVICE', 'auto'))
        model = YOLO(weights)
        out = {}
        batch = 16
        for i in range(0, len(frames), batch):
            chunk = frames[i:i + batch]
            results = model.predict(
                [str(frames_dir / f'{f:06d}.jpg') for f in chunk], classes=[0], conf=0.25,
                imgsz=PRELABEL_IMGSZ, device=device, half=device.startswith('cuda'), verbose=False,
            )
            for f, res in zip(chunk, results):
                out[str(f)] = [
                    {'bbox': [round(v, 1) for v in b.xyxy[0].tolist()], 'conf': round(float(b.conf[0]), 3)}
                    for b in res.boxes
                ]
            _set(job_id, progress=f'Suggesting player boxes {min(i + batch, len(frames))}/{len(frames)}')
        return out
    except Exception:
        log.exception('Annotation job %s: prelabels failed', job_id)
        return {}


def reap_orphans():
    with _active_lock:
        active = set(_active)
    AnnotationJob.objects.filter(status__in=['queued', 'running']).exclude(id__in=active).update(
        status='failed', error='The server restarted while this job was being prepared. Use Retry.', progress='',
    )


def retry(job):
    if job.status in ('queued', 'running'):
        raise GameError('This job is still being prepared.', status=409)
    if not Path(job.video_path).exists():
        raise GameError('The source video is no longer on the server.', status=410)
    _set(job.id, status='queued', error='', progress='')
    _start([job.id])


def delete_job(job):
    if job.status in ('queued', 'running'):
        raise GameError('This job is still being prepared.', status=409)
    try:
        shutil.rmtree(job_dir(job), ignore_errors=True)
        if job.source.get('kind') == 'upload' and not AnnotationJob.objects.filter(
            video_path=job.video_path
        ).exclude(id=job.id).exists():
            Path(job.video_path).unlink(missing_ok=True)
    except GameError:
        pass  # camera service down: drop the record anyway
    job.delete()


# ------------------------------------------------------------------ labels
def _clean_box(raw, width, height):
    if not isinstance(raw, dict):
        return None
    try:
        pid = int(raw.get('id'))
        x1, y1, x2, y2 = (float(v) for v in raw.get('bbox'))
    except (TypeError, ValueError):
        return None
    if not 1 <= pid <= MAX_IDS:
        return None
    x1, x2 = sorted((max(0.0, min(width, x1)), max(0.0, min(width, x2))))
    y1, y2 = sorted((max(0.0, min(height, y1)), max(0.0, min(height, y2))))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return None
    return {'id': pid, 'bbox': [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)]}


def merge_labels(job_id, raw_frames, user):
    """``{frame: {boxes: [{id, bbox}], done: bool}}`` -> replace those frames only."""
    if not isinstance(raw_frames, dict) or not raw_frames:
        raise GameError('Send frames as {frame: {boxes, done}}.')
    with transaction.atomic():
        job = AnnotationJob.objects.select_for_update().get(id=job_id)
        allowed = {str(f) for f in job.frames}
        labels = dict(job.labels or {})
        for key, entry in raw_frames.items():
            key = str(key)
            if key not in allowed or not isinstance(entry, dict):
                continue
            boxes, seen = [], set()
            for b in entry.get('boxes') or []:
                c = _clean_box(b, job.width, job.height)
                if c and c['id'] not in seen:
                    seen.add(c['id'])
                    boxes.append(c)
            labels[key] = {'boxes': boxes, 'done': bool(entry.get('done')), 'by': user.name or user.email}
        job.labels = labels
        job.save(update_fields=['labels', 'updated_at'])
    done = sum(1 for v in labels.values() if v.get('done'))
    return {'done': done, 'frames': len(job.frames)}


def save_calibration(job, body):
    from src.annotation import fit_calibration

    body = body if isinstance(body, dict) else {}
    res = fit_calibration(body.get('anchors_px') or {}, body.get('checks_px') or {})
    res['frame'] = body.get('frame')
    if (job.calibration or {}).get('applied'):
        res['applied'] = job.calibration['applied']  # history of cameras it was sent to
    job.calibration = res
    job.save(update_fields=['calibration', 'updated_at'])
    return res


def _target_size(manager, game, camera_id):
    """(width, height) of the frames this camera's calibration is used on."""
    from . import media

    raw = media.recording_path(manager, game.recording_id, camera_id, 'raw') if game.recording_id else None
    if raw is not None:
        info = media.video_info(raw)
        if info['width']:
            return info['width'], info['height'], 'recording'
    runtime = manager._runtime_for(camera_id) if hasattr(manager, '_runtime_for') else None
    frame = getattr(runtime, 'raw_frame', None) if runtime is not None else None
    if frame is not None:
        return frame.shape[1], frame.shape[0], 'live camera'
    return None


def apply_calibration(job, body, user):
    """Save this job's fitted court points as a game end's camera calibration.

    The points are rescaled from the job's frames to the camera's frames (the server
    stores recordings and live frames at stream size, uploads keep full size). The live
    feed picks it up at once if the camera is streaming; analysis uses it from the next
    run, which ``reanalyse`` starts now.
    """
    body = body if isinstance(body, dict) else {}
    cal = job.calibration or {}
    anchors = cal.get('anchors_px') or {}
    if not cal.get('ok') or len(anchors) < 4:
        raise GameError('Fit a homography first: at least 4 fit points.')
    src = job.source or {}
    game_id = str(body.get('game_id') or (src.get('game_id') if src.get('kind') == 'clip' else '') or '')
    end = body.get('end') or (src.get('end') if src.get('kind') == 'clip' else None)
    if not game_id or end not in services.END_LABEL:
        raise GameError('Choose the game and end (End A or End B) to calibrate.')
    game = Game.objects.filter(id=game_id).first()
    if game is None:
        raise GameError('Game not found.', status=404)
    camera_id = services.camera_for_end(game, end)
    if not camera_id:
        raise GameError(f'{services.END_LABEL[end]} of this game has no camera.')
    manager = services.require_manager()
    size = _target_size(manager, game, camera_id)
    if size is None:
        raise GameError('This end has no recording and its camera is not streaming, so the frame size is unknown.')
    tw, th, size_from = size
    sx, sy = tw / float(job.width), th / float(job.height)
    if abs(sx - sy) > 0.02 * max(sx, sy):
        raise GameError(
            f'The frames have a different shape ({job.width}x{job.height} here, {tw}x{th} on the camera), '
            'so these points do not fit that camera.'
        )
    scaled = {k: [round(u * sx, 2), round(v * sy, 2)] for k, (u, v) in anchors.items()}
    from .uploads import is_upload_camera, save_calibration as save_upload_calibration

    try:
        if is_upload_camera(camera_id):
            saved = save_upload_calibration(manager, camera_id, scaled)
        else:
            saved = manager.save_calibration(camera_id, scaled, method='annotator')
    except ValueError as exc:
        raise GameError(str(exc))
    if saved is None:
        raise GameError('That camera no longer exists on the server.', status=404)

    entry = {
        'game_id': game.id, 'end': end, 'camera_id': camera_id, 'scale': round(sx, 4),
        'size_from': size_from, 'by': user.name or user.email, 'at': timezone.now().isoformat(),
    }
    job.calibration = {**cal, 'applied': [*(cal.get('applied') or []), entry]}
    job.save(update_fields=['calibration', 'updated_at'])

    out = {
        'applied': entry,
        'camera_reproj_error_cm': round(saved.reproj_error_cm, 2),
        'camera_loo_error_cm': saved.loo_error_cm,
        'reanalysing': False,
    }
    if body.get('reanalyse'):
        segs = [sid for sid in ((game.analysis or {}).get('segments') or {})
                if any(s['id'] == sid for s in (game.segments or []))]
        try:
            services.start_analysis(game, segment_ids=segs or None, full=True)
            out['reanalysing'] = True
        except GameError as exc:
            out['reanalyse_error'] = str(exc)
    return out


def save_probes(job, raw):
    if not isinstance(raw, list) or len(raw) > 5000:
        raise GameError('Send probes as a list (at most 5000).')
    out = []
    for p in raw:
        try:
            out.append({'frame': int(p['frame']), 'u': float(p['u']), 'v': float(p['v']),
                        'x_m': float(p['x_m']), 'y_m': float(p['y_m']), 'label': str(p.get('label') or '')[:60]})
        except (KeyError, TypeError, ValueError):
            continue
    job.probes = out
    job.save(update_fields=['probes', 'updated_at'])
    return out


# ------------------------------------------------------------------ export
def build_zip(job, with_frames=False):
    """Write the job's ground truth (and optionally its frames) to a temp ZIP; caller deletes it."""
    fd, tmp = tempfile.mkstemp(suffix='.zip', dir=str(root_dir()))
    os.close(fd)
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, text in label_files(job).items():
            z.writestr(name, text)
        z.writestr('prelabels.json', json.dumps(job.prelabels))
        if with_frames:
            for f in job.frames:
                p = frame_path(job, f)
                if p.exists():
                    z.write(p, f'frames/{p.name}', compress_type=zipfile.ZIP_STORED)
    return Path(tmp)
