"""Uploaded recordings become games, so they get the same analysis as live recordings.

An upload game is a completed dev-mode game whose recording was not filmed live: each
uploaded file is one end's raw video. It sits where live recordings sit
(``<data>/recordings/<recording id>/<camera>_raw.mp4`` with a ``meta.json``), under a camera
id that starts with ``up-`` and is not in the live camera registry. Segments (trimming),
analysis, replay, annotation jobs, dataset exports and the checklist then work unchanged.

Files are sent with the annotator's chunked upload (``/api/dev/annotations/uploads/``), then
``create_game`` turns one or two finished uploads into a game.

Time alignment (``sync``): the offset between the two ends' videos, in seconds,
``offset_s = start of End B's video - start of End A's video``. At End A video time ``t`` the
same moment is at End B video time ``t - offset_s``. A suggestion comes from per-frame
timestamps (live recordings) or the files' recording time (uploads); a developer confirms or
nudges it in the side-by-side view.
"""

import json
import logging
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from django.utils import timezone

from apps.connections.models import Connection

from . import annotations, services
from .models import Game, generate_id
from .services import END_LABEL, GameError

log = logging.getLogger(__name__)

UPLOAD_CAMERA_PREFIX = 'up-'
MAX_OFFSET_S = 6 * 3600


def is_upload_camera(camera_id):
    return str(camera_id or '').startswith(UPLOAD_CAMERA_PREFIX)


def is_upload_game(game):
    return is_upload_camera(game.camera_a_id) or is_upload_camera(game.camera_b_id)


def _parse_dt(value):
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return t if t.tzinfo else timezone.make_aware(t)


def save_calibration(manager, camera_id, anchors_px, method='annotator'):
    """Calibration for an upload camera: stored where live cameras keep theirs, no registry entry."""
    from src.calibration.homography import CourtCalibrator

    clean = {k: (float(v[0]), float(v[1])) for k, v in (anchors_px or {}).items()
             if isinstance(v, (list, tuple)) and len(v) == 2}
    if len(clean) < 4:
        raise GameError('At least 4 valid court anchors are required.')
    cal = CourtCalibrator(anchors_px=clean)
    cal.method = method
    cal.save(manager.registry.calibration_path(camera_id))
    return cal


# ------------------------------------------------------------------ create
def connections_for_dev():
    rows = Connection.objects.filter(active=True).select_related('user_a', 'user_b').order_by('-created_at')
    return [{'id': c.id, 'players': [_name(c.user_a), _name(c.user_b)]} for c in rows]


def _name(user):
    return (user.name or user.email) if user else None


def create_game(user, body):
    """``{connection_id, title?, court_mode?, ends: {end_a?: upload_id, end_b?: upload_id},
    start_at?: {end: ISO time}}`` -> a completed game with those files as its recording."""
    from src.video_meta import recorded_at

    from .media import video_info

    body = body if isinstance(body, dict) else {}
    conn = Connection.objects.filter(id=str(body.get('connection_id') or ''), active=True).first()
    if conn is None:
        raise GameError('Pick the pair of players this recording is of.')
    court_mode = body.get('court_mode') or 'singles'
    if court_mode not in ('singles', 'doubles'):
        raise GameError('court_mode must be singles or doubles.')
    ends = body.get('ends') if isinstance(body.get('ends'), dict) else {}
    ends = {e: str(u) for e, u in ends.items() if u}
    if not ends or any(e not in END_LABEL for e in ends):
        raise GameError('Give an upload for End A, End B or both.')
    if len(set(ends.values())) != len(ends):
        raise GameError('One file cannot be both ends.')
    given_start = body.get('start_at') if isinstance(body.get('start_at'), dict) else {}

    # Check every file before moving any.
    staged = {}
    for end, upload_id in sorted(ends.items()):
        meta = annotations._load_upload(upload_id, user)
        if meta['received'] != meta['size']:
            raise GameError(f'{END_LABEL[end]}: upload incomplete ({meta["received"]} of {meta["size"]} bytes).', status=409)
        path = annotations.uploads_dir() / f'{upload_id}{meta["ext"]}'
        info = video_info(path)
        if not info['frames'] or not info['width']:
            raise GameError(f'{END_LABEL[end]}: "{meta["file_name"]}" could not be read. Is it a supported video?')
        start = _parse_dt(given_start.get(end))
        found = recorded_at(path)
        if start is not None:
            start_src = 'manual'
        elif found:
            start, start_src = _parse_dt(found['at']), found['source']
        else:
            start_src = None
        staged[end] = {'upload_id': upload_id, 'meta': meta, 'path': path, 'info': info,
                       'start': start, 'start_source': start_src}

    manager = services.require_manager()
    rec_id = generate_id()
    root = Path(manager.data_dir) / 'recordings' / rec_id
    root.mkdir(parents=True, exist_ok=False)
    cameras, moved = [], []
    try:
        for end, s in staged.items():
            cam = f'{UPLOAD_CAMERA_PREFIX}{generate_id()[:12]}'
            dst = root / f'{cam}_raw.mp4'  # the container is probed on read, so .mov content is fine
            shutil.move(str(s['path']), dst)
            moved.append((dst, s['path']))
            s['camera_id'] = cam
            info = s['info']
            cameras.append({
                'camera_id': cam, 'end': end, 'frames': info['frames'], 'fps': info['fps'],
                'width': info['width'], 'height': info['height'], 'duration_s': info['duration_s'],
                'file_name': s['meta']['file_name'],
                'files': [{'name': 'raw', 'filename': dst.name, 'bytes': dst.stat().st_size}],
                'start_at': s['start'].isoformat() if s['start'] else None,
                'start_at_source': s['start_source'],
            })
        starts = [s['start'] for s in staged.values() if s['start']]
        started = min(starts) if starts else timezone.now()
        ended = max((s['start'] or started) + timedelta(seconds=s['info']['duration_s']) for s in staged.values())
        title = (str(body.get('title') or '').strip() or Path(next(iter(staged.values()))['meta']['file_name']).stem)[:120]
        (root / 'meta.json').write_text(json.dumps({
            'id': rec_id, 'name': title, 'created_at': timezone.now().isoformat(), 'source': 'upload',
            'fps': next(iter(staged.values()))['info']['fps'], 'cameras': cameras,
        }, indent=2))
        game = Game.objects.create(
            connection=conn, created_by=user, proposed_by=user, title=title, court_mode=court_mode,
            scheduled_at=started, started_at=started, ended_at=ended, status='completed', dev_mode=True,
            camera_a_id=staged['end_a']['camera_id'] if 'end_a' in staged else '',
            camera_b_id=staged['end_b']['camera_id'] if 'end_b' in staged else '',
            recording_id=rec_id,
        )
    except Exception:
        for dst, src in moved:  # put the uploads back so the user can retry
            try:
                shutil.move(str(dst), src)
            except OSError:
                pass
        shutil.rmtree(root, ignore_errors=True)
        raise
    for s in staged.values():
        annotations._upload_meta_path(s['upload_id']).unlink(missing_ok=True)
    if len(staged) == 2:
        sug = suggest_sync(game)
        if sug.get('offset_s') is not None:
            game.sync = {'offset_s': sug['offset_s'], 'source': sug['source'], 'confirmed': False}
            game.save(update_fields=['sync', 'updated_at'])
    return game


def attach_end(game, user, body):
    """``{end, upload_id}``: put a finished upload in as one end of an existing finished game.

    Only an end with no recorded video yet can take a file, so nothing is overwritten.
    """
    from src.video_meta import recorded_at

    from .media import video_info

    body = body if isinstance(body, dict) else {}
    end = body.get('end')
    if end not in END_LABEL:
        raise GameError('end must be end_a or end_b.')
    if game.status != 'completed':
        raise GameError('Only finished games can take an uploaded recording.')
    if game.analysis_status == 'running':
        raise GameError('Wait for the analysis to finish first.', status=409)
    have = {cam for cam, path in services.recording_files(game) if path.exists()}
    if services.camera_for_end(game, end) in have:
        raise GameError(f'{END_LABEL[end]} already has a recording.', status=409)
    upload_id = str(body.get('upload_id') or '')
    meta = annotations._load_upload(upload_id, user)
    if meta['received'] != meta['size']:
        raise GameError(f'Upload incomplete ({meta["received"]} of {meta["size"]} bytes).', status=409)
    src_path = annotations.uploads_dir() / f'{upload_id}{meta["ext"]}'
    info = video_info(src_path)
    if not info['frames'] or not info['width']:
        raise GameError(f'"{meta["file_name"]}" could not be read. Is it a supported video?')
    found = recorded_at(src_path)

    manager = services.require_manager()
    rec_id = game.recording_id or generate_id()
    root = Path(manager.data_dir) / 'recordings' / rec_id
    root.mkdir(parents=True, exist_ok=True)
    meta_path = root / 'meta.json'
    rec = json.loads(meta_path.read_text()) if meta_path.exists() else {
        'id': rec_id, 'name': game.title, 'created_at': timezone.now().isoformat(), 'source': 'upload',
        'fps': info['fps'], 'cameras': [],
    }
    cam = f'{UPLOAD_CAMERA_PREFIX}{generate_id()[:12]}'
    dst = root / f'{cam}_raw.mp4'
    shutil.move(str(src_path), dst)
    try:
        rec['cameras'] = [c for c in rec.get('cameras') or [] if c.get('end') != end] + [{
            'camera_id': cam, 'end': end, 'frames': info['frames'], 'fps': info['fps'],
            'width': info['width'], 'height': info['height'], 'duration_s': info['duration_s'],
            'file_name': meta['file_name'],
            'files': [{'name': 'raw', 'filename': dst.name, 'bytes': dst.stat().st_size}],
            'start_at': found['at'] if found else None,
            'start_at_source': found['source'] if found else None,
        }]
        meta_path.write_text(json.dumps(rec, indent=2))
        game.recording_id = rec_id
        if end == 'end_a':
            game.camera_a_id = cam
        else:
            game.camera_b_id = cam
        game.save(update_fields=['recording_id', 'camera_a_id', 'camera_b_id', 'updated_at'])
    except Exception:
        shutil.move(str(dst), src_path)  # give the upload back so it can be retried
        raise
    annotations._upload_meta_path(upload_id).unlink(missing_ok=True)
    if len(services.recording_files(game)) == 2 and not (game.sync or {}).get('confirmed'):
        sug = suggest_sync(game)
        if sug.get('offset_s') is not None:
            game.sync = {'offset_s': sug['offset_s'], 'source': sug['source'], 'confirmed': False}
            game.save(update_fields=['sync', 'updated_at'])
    return game


# ------------------------------------------------------------------ timing / sync
def end_timing(game, end):
    """What is known about when one end's video was recorded."""
    from src.capture.recorder import TIMESTAMPS_SUFFIX, read_frame_times, timing_summary

    cam = services.camera_for_end(game, end)
    if not cam or not game.recording_id:
        return None
    manager = services.require_manager()
    meta = manager.get_recording(game.recording_id) or {}
    entry = next((c for c in meta.get('cameras') or [] if str(c.get('camera_id')) == cam), None)
    if entry is None:
        return None
    root = Path(manager.data_dir) / 'recordings' / game.recording_id
    out = {'camera_id': cam, 'frames': entry.get('frames'), 'fps': entry.get('fps') or meta.get('fps'),
           'duration_s': entry.get('duration_s'), 'file_name': entry.get('file_name'),
           'start_at': None, 'start_source': None, 'timestamps': False}
    times_file = root / f'{cam}{TIMESTAMPS_SUFFIX}'
    if times_file.exists():
        summary = {k: entry[k] for k in ('first_frame_at', 'measured_fps', 'video_minus_wall_s', 'gap_count', 'gaps') if k in entry}
        if not summary.get('first_frame_at'):
            summary = timing_summary(read_frame_times(times_file), float(out['fps'] or meta.get('fps') or 15))
        out.update(timestamps=True, start_at=summary.get('first_frame_at'), start_source='frame_timestamps',
                   measured_fps=summary.get('measured_fps'), drift_s=summary.get('video_minus_wall_s'),
                   gap_count=summary.get('gap_count', 0), gaps=(summary.get('gaps') or [])[:20])
    elif entry.get('start_at'):
        out.update(start_at=entry['start_at'], start_source=entry.get('start_at_source'))
    return out


def suggest_sync(game):
    a, b = end_timing(game, 'end_a'), end_timing(game, 'end_b')
    out = {'offset_s': None, 'source': None, 'detail': ''}
    if not a or not b:
        out['detail'] = 'This game does not have a video for both ends.'
        return out
    ta, tb = _parse_dt(a.get('start_at')), _parse_dt(b.get('start_at'))
    if ta is None or tb is None:
        out['detail'] = 'Neither video says when it was recorded. Line them up by eye.'
        return out
    out['offset_s'] = round((tb - ta).total_seconds(), 3)
    if a.get('timestamps') and b.get('timestamps'):
        out['source'] = 'frame_timestamps'
        out['detail'] = 'From the server clock on the first frame of each camera. Good to a frame or two.'
    else:
        out['source'] = 'recorded_at'
        out['detail'] = ("From each file's recording time. Precision is about a second and depends on the "
                         'phone clocks agreeing: nudge it until a bounce or a hit lines up.')
    return out


def sync_state(game):
    return {
        'sync': game.sync or {},
        'suggested': suggest_sync(game),
        'ends': {e: end_timing(game, e) for e in END_LABEL},
        'uploaded': is_upload_game(game),
    }


def save_sync(game, body, user):
    body = body if isinstance(body, dict) else {}
    try:
        offset = round(float(body.get('offset_s')), 3)
    except (TypeError, ValueError):
        raise GameError('offset_s must be a number of seconds.')
    if abs(offset) > MAX_OFFSET_S:
        raise GameError('That offset is more than 6 hours.')
    source = body.get('source') if body.get('source') in ('manual', 'frame_timestamps', 'recorded_at') else 'manual'
    game.sync = {'offset_s': offset, 'source': source, 'confirmed': True,
                 'updated_by': user.name or user.email, 'updated_at': timezone.now().isoformat()}
    game.save(update_fields=['sync', 'updated_at'])
    return sync_state(game)


def run_time_meta(game, end, start_s=0.0):
    """Wall-clock start of a run (an end's video from ``start_s``) and the game's sync, for exports."""
    from src.capture.recorder import TIMESTAMPS_SUFFIX, read_frame_times

    t = end_timing(game, end) if game.recording_id else None
    start = _parse_dt(t.get('start_at')) if t else None
    if start is not None and t.get('timestamps') and start_s:
        # Pauses leave gaps, so read the frame's own time rather than adding start_s.
        times = read_frame_times(Path(services.require_manager().data_dir) / 'recordings' / game.recording_id
                                 / f'{t["camera_id"]}{TIMESTAMPS_SUFFIX}')
        idx = int(round(float(start_s) * float(t.get('fps') or 15)))
        if 0 <= idx < len(times):
            start = datetime.fromtimestamp(times[idx], tz=start.tzinfo)
            start_s = 0
    sync = game.sync or {}
    return {
        'video_start_at': (start + timedelta(seconds=float(start_s or 0))).isoformat() if start else None,
        'video_start_source': t.get('start_source') if t and start else None,
        'sync_offset_s': sync.get('offset_s'),
        'sync_confirmed': bool(sync.get('confirmed')),
    }
