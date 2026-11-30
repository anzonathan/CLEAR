"""Export checklist: what has been done for each clip of an export, what is missing, and
whether the export ZIP is behind the server (so it needs a re-export).

Steps per clip:

* ``analysed``    pipeline ran on exactly this clip's range, with tracks and pose data
* ``calibrated``  the clip's camera has a saved court calibration
* ``boxes``       an annotation job for the clip has player-box frames marked done
* ``strokes``     the job's swing labels are marked done

Each step is ``done``, ``partial``, ``running`` or ``missing``. The ``exported`` block says
what the export ZIP itself holds, and ``stale`` lists what changed after it was built.
"""

import json
import zipfile
from datetime import datetime, timezone as dt_timezone

from . import annotations, datasets, services, uploads
from .models import AnnotationJob, DatasetExport, Game
from .services import END_LABEL, GameError

STEPS = ('analysed', 'calibrated', 'boxes', 'strokes')


def _mtime(path):
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=dt_timezone.utc)
    except (OSError, AttributeError):
        return None


def _zip_meta(export):
    """{clip_id: meta.json entry + which files the ZIP holds}, or {} when the ZIP is unavailable."""
    if export.status != 'done':
        return {}
    try:
        path = datasets.export_path(export)
    except GameError:
        return {}
    if not path.exists():
        return {}
    out = {}
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        for n in names:
            if n.startswith('clips/') and n.endswith('/meta.json') and n.count('/') == 2:
                cid = n.split('/')[1]
                try:
                    meta = json.loads(zf.read(n))
                except ValueError:
                    meta = {}
                pre = f'clips/{cid}'
                out[cid] = {
                    'analysis': f'{pre}/analysis/summary.json' in names,
                    'pose': f'{pre}/analysis/pose_keypoints.npz' in names,
                    'labels': f'{pre}/labels/gt.txt' in names,
                    'gt_done_frames': meta.get('gt_done_frames') or 0,
                    'gt_strokes': meta.get('gt_strokes') or 0,
                    'gt_strokes_done': bool(meta.get('gt_strokes_done')),
                }
    return out


def _analysis_step(game, spec):
    if game.analysis_status == 'running':
        return {'state': 'running', 'detail': 'Analysis is running.'}
    adir = spec.get('analysis_dir')
    if not adir or not (adir / 'summary.json').exists():
        detail = 'Not analysed.'
        if spec['meta'].get('segment_id') and (game.analysis or {}).get('cameras'):
            detail = 'Only the full recording is analysed, not this segment.'
        return {'state': 'missing', 'detail': detail}
    has_tracks = (adir / 'tracks.csv').exists()
    has_pose = (adir / 'pose_keypoints.npz').exists()
    if has_tracks and has_pose:
        return {'state': 'done', 'detail': 'Tracks and pose data.', 'updated': _mtime(adir / 'summary.json')}
    missing = [n for n, ok in (('tracks', has_tracks), ('pose data', has_pose)) if not ok]
    return {'state': 'partial', 'detail': f'Analysed without {" and ".join(missing)}. Analyse again for strokes.',
            'updated': _mtime(adir / 'summary.json')}


def _job_steps(sel, jobs):
    found = annotations.jobs_for_clip(sel, [j for j in jobs if j.status == 'ready'])
    busy = [j for j in annotations.jobs_for_clip(sel, jobs) if j.status in ('queued', 'running')]
    if not found:
        if busy:
            s = {'state': 'running', 'detail': 'Annotation job is preparing frames.', 'job_id': busy[0].id}
            return s, dict(s)
        none = {'state': 'missing', 'detail': 'No annotation job.', 'job_id': None}
        return none, dict(none)
    job = found[0]
    done = sum(1 for v in (job.labels or {}).values() if v.get('done'))
    total = len(job.frames or [])
    if done == 0:
        boxes = {'state': 'missing', 'detail': f'0/{total} frames done.'}
    elif done < total:
        boxes = {'state': 'partial', 'detail': f'{done}/{total} frames done.'}
    else:
        boxes = {'state': 'done', 'detail': f'{done}/{total} frames done.'}
    boxes.update(job_id=job.id, done_frames=done, frames=total)
    st = job.strokes or {}
    n = len(st.get('items') or [])
    if st.get('done'):
        strokes = {'state': 'done', 'detail': f'{n} swing(s) labelled.'}
    elif n:
        strokes = {'state': 'partial', 'detail': f'{n} swing(s) so far, not marked done.'}
    else:
        strokes = {'state': 'missing', 'detail': 'No swings labelled.'}
    strokes.update(job_id=job.id, count=n)
    boxes['updated'] = strokes['updated'] = job.updated_at
    return boxes, strokes


def export_checklist(export):
    manager = services.require_manager()
    games = {g.id: g for g in Game.objects.filter(id__in={c['game_id'] for c in export.clips})
             .select_related('connection__user_a', 'connection__user_b')}
    jobs = list(AnnotationJob.objects.filter(source__kind='clip'))
    in_zip = _zip_meta(export)
    built = export.finished_at if export.status == 'done' else None

    clips = []
    for sel in export.clips:
        game = games.get(sel['game_id'])
        row = {'ref': sel, 'end_label': END_LABEL.get(sel['end'], sel['end'])}
        if game is None or game.status != 'completed':
            row.update(clip_id=None, label=f'Missing game {sel["game_id"][:8]}', available=False,
                       steps={s: {'state': 'missing', 'detail': 'The game no longer exists.'} for s in STEPS},
                       exported=None, stale=[])
            clips.append(row)
            continue
        try:
            spec = datasets._clip_spec(game, sel, manager)
        except GameError as exc:
            row.update(clip_id=None, label=str(game), available=False,
                       steps={s: {'state': 'missing', 'detail': str(exc)} for s in STEPS}, exported=None, stale=[])
            clips.append(row)
            continue
        cal = spec.get('calibration_path')
        calibrated = bool(cal and cal.exists())
        boxes, strokes = _job_steps(sel, jobs)
        steps = {
            'analysed': _analysis_step(game, spec),
            'calibrated': {'state': 'done' if calibrated else 'missing',
                           'detail': 'Camera calibrated.' if calibrated else 'Camera not calibrated.',
                           'updated': _mtime(cal) if calibrated else None,
                           'camera_id': spec['meta'].get('camera_id')},
            'boxes': boxes,
            'strokes': strokes,
        }
        exported = in_zip.get(spec['clip_id'])
        stale = []
        if built is not None:
            for name, step in steps.items():
                when = step.get('updated')
                if when is not None and when > built:
                    stale.append(name)
            if exported is not None:
                if steps['analysed']['state'] in ('done', 'partial') and not exported['analysis']:
                    stale.append('analysed')
                if steps['analysed']['state'] == 'done' and not exported['pose']:
                    stale.append('analysed')
                if boxes.get('done_frames', 0) != exported['gt_done_frames']:
                    stale.append('boxes')
                if strokes.get('count', 0) != exported['gt_strokes'] or (strokes['state'] == 'done') != exported['gt_strokes_done']:
                    stale.append('strokes')
        for s in steps.values():
            s.pop('updated', None)
        row.update(clip_id=spec['clip_id'], label=spec['label'], available=True, game_id=game.id,
                   uploaded=uploads.is_upload_game(game),
                   steps=steps, exported=exported, stale=sorted(set(stale)))
        clips.append(row)

    counts = {s: {k: sum(1 for c in clips if c['steps'][s]['state'] == k) for k in ('done', 'partial', 'running', 'missing')}
              for s in STEPS}
    root = export.parent or export
    family = DatasetExport.objects.filter(id=root.id) | DatasetExport.objects.filter(parent=root)
    return {
        'export': {'id': export.id, 'name': export.name, 'version': export.version, 'status': export.status,
                   'parent_id': export.parent_id, 'finished_at': export.finished_at},
        'versions': [{'id': e.id, 'name': e.name, 'version': e.version, 'status': e.status,
                      'created_at': e.created_at, 'finished_at': e.finished_at}
                     for e in family.order_by('version', 'created_at')],
        'clips': clips,
        'counts': counts,
        'needs_reexport': export.status != 'done' or any(c['stale'] for c in clips),
    }


def reexport(user, export):
    """Rebuild an export as a new version: same clips (those whose games still exist) and options."""
    root = export.parent or export
    family = DatasetExport.objects.filter(id=root.id) | DatasetExport.objects.filter(parent=root)
    if family.filter(status__in=['queued', 'running']).exists():
        raise GameError('A version of this export is still building.', status=409)
    alive = set(Game.objects.filter(id__in={c['game_id'] for c in export.clips}, status='completed')
                .values_list('id', flat=True))
    clips = [c for c in export.clips if c['game_id'] in alive]
    if not clips:
        raise GameError('None of the clips in this export still exist.')
    version = max(e.version for e in family) + 1
    base = root.name or f'Export {root.id[:6]}'
    new = datasets.create_export(user, clips, export.options, name=f'{base} v{version}'[:120])
    DatasetExport.objects.filter(id=new.id).update(parent=root, version=version)
    new.refresh_from_db()
    return new, len(export.clips) - len(clips)
