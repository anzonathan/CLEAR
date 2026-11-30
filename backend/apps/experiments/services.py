"""Sweep logic: validate batches, cut pools, record results, import clips, check for leaks,
and keep the detector model registry (benchmarks, live-game weights)."""

from __future__ import annotations

import math
import re
from pathlib import Path

from django.conf import settings
from django.db import transaction

from . import metrics as M
from .models import DataBatch, DetectorModel, Experiment, ExperimentRun

COUNT_FIELDS = ('sessions', 'ball_frames', 'player_frames', 'bounces')
MAX_LABELS = 30
MAX_LABEL_LEN = 40


class SweepError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ batches
def clean_label(raw):
    label = ' '.join(str(raw or '').split())[:MAX_LABEL_LEN]
    if not label:
        raise SweepError('A label cannot be empty.')
    return label


def clean_labels(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = raw.split(',')
    if not isinstance(raw, list):
        raise SweepError('labels must be a list of strings.')
    out = []
    for item in raw:
        if str(item or '').strip():
            label = clean_label(item)
            if label not in out:
                out.append(label)
    if len(out) > MAX_LABELS:
        raise SweepError(f'At most {MAX_LABELS} labels per batch.')
    return out


def _count(name, value):
    if value is None or value == '':
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise SweepError(f'{name} must be a whole number.')
    if not math.isfinite(n) or n < 0 or n != int(n):
        raise SweepError(f'{name} must be a whole number of 0 or more.')
    return int(n)


def clean_batch(body, partial=False):
    """Validated batch fields from a request body. ``partial`` keeps only the keys given."""
    if not isinstance(body, dict):
        raise SweepError('Send the batch as a JSON object.')
    out = {}
    if 'name' in body or not partial:
        name = ' '.join(str(body.get('name') or '').split())[:160]
        if not name:
            raise SweepError('Give the batch a name.')
        out['name'] = name
    if 'source' in body or not partial:
        source = body.get('source') or 'ucu'
        if source not in dict(M.SOURCES):
            raise SweepError(f'source must be one of {", ".join(dict(M.SOURCES))}.')
        out['source'] = source
    if 'capture' in body or not partial:
        out['capture'] = ' '.join(str(body.get('capture') or '').split())[:40]
    if 'holder' in body or not partial:
        holder = body.get('holder') or ''
        if holder and holder not in dict(M.HOLDERS):
            raise SweepError(f'holder must be one of {", ".join(dict(M.HOLDERS))}, or empty.')
        out['holder'] = holder
    if 'split' in body or not partial:
        split = body.get('split') or 'unassigned'
        if split not in dict(M.SPLITS):
            raise SweepError(f'split must be one of {", ".join(dict(M.SPLITS))}.')
        out['split'] = split
    if 'labels' in body or not partial:
        out['labels'] = clean_labels(body.get('labels'))
    for f in COUNT_FIELDS:
        if f in body or not partial:
            out[f] = _count(f.replace('_', ' '), body.get(f))
    if 'notes' in body:
        out['notes'] = str(body.get('notes') or '')[:2000]
    return out


def relabel(ids, label, add=True):
    """Add or remove one label on many batches. Returns the number changed."""
    if not isinstance(ids, list) or not ids:
        raise SweepError('Tick at least one batch.')
    label = clean_label(label)
    changed = 0
    with transaction.atomic():
        for b in DataBatch.objects.select_for_update().filter(id__in=[str(i) for i in ids]):
            labels = list(b.labels or [])
            if add and label not in labels:
                if len(labels) >= MAX_LABELS:
                    raise SweepError(f'"{b.name}" already has {MAX_LABELS} labels.')
                labels.append(label)
            elif not add and label in labels:
                labels.remove(label)
            else:
                continue
            b.labels = labels
            b.save(update_fields=['labels', 'updated_at'])
            changed += 1
    return changed


def batch_data(b, annotation=None):
    return {
        'annotation': annotation, 'annotation_job_id': b.annotation_job_id,
        'id': b.id, 'name': b.name, 'source': b.source, 'capture': b.capture, 'holder': b.holder,
        'split': b.split, 'labels': b.labels or [], 'sessions': b.sessions, 'ball_frames': b.ball_frames,
        'player_frames': b.player_frames, 'bounces': b.bounces, 'notes': b.notes,
        'clip_ref': b.clip_ref, 'imported': bool(b.clip_key), 'labelled': b.labelled or [],
        'set_status': b.set_status, 'set_error': b.set_error,
        'created_at': b.created_at, 'updated_at': b.updated_at,
    }


# ------------------------------------------------------------------ pools
def clean_filter(raw):
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key in ('source', 'capture', 'holder', 'labels'):
        vals = raw.get(key) or []
        if not isinstance(vals, list):
            raise SweepError(f'filter.{key} must be a list.')
        out[key] = sorted({' '.join(str(v).split()) for v in vals if str(v).strip()})
    return out


def matches(b, f):
    if b.split != 'train':
        return False
    if f['source'] and b.source not in f['source']:
        return False
    if f['capture'] and b.capture not in f['capture']:
        return False
    if f['holder'] and b.holder not in f['holder']:
        return False
    have = set(b.labels or [])
    return all(label in have for label in f['labels'])


def pool(f, batches=None):
    """Train batches matching a filter, summed. Every chosen label must be on the batch."""
    f = clean_filter(f)
    batches = list(DataBatch.objects.all()) if batches is None else batches
    rows = [b for b in batches if matches(b, f)]
    total = lambda k: sum(getattr(b, k) or 0 for b in rows)  # noqa: E731
    return {
        'batches': len(rows), 'sessions': total('sessions'), 'ball': total('ball_frames'),
        'player': total('player_frames'), 'bounces': total('bounces'), 'batch_ids': [b.id for b in rows],
    }


def at_fraction(p, fraction):
    return {k: int(round(p[k] * fraction / 100)) for k in ('ball', 'player', 'bounces')}


def leaks(batches=None):
    """Sessions (games) whose clips sit in train and in an evaluation split at once.

    The README splits by session, never by frame: a game in both train and test leaks.
    """
    batches = list(DataBatch.objects.exclude(clip_ref=None)) if batches is None else batches
    by_game = {}
    for b in batches:
        gid = (b.clip_ref or {}).get('game_id')
        if gid and b.split != 'unassigned':
            by_game.setdefault(gid, {}).setdefault(b.split, []).append(b.name)
    out = []
    for gid, splits in by_game.items():
        if 'train' in splits and any(s in splits for s in M.EVAL_SPLITS):
            out.append({'game_id': gid, 'splits': sorted(splits), 'batches': sorted(n for v in splits.values() for n in v)})
    return out


# ------------------------------------------------------------------ experiments
def create_experiment(user, body):
    body = body if isinstance(body, dict) else {}
    name = ' '.join(str(body.get('name') or '').split())[:160]
    if not name:
        raise SweepError('Name the experiment first.')
    f = clean_filter(body.get('filter'))
    p = pool(f)
    if not p['ball'] and not p['player'] and not p['bounces']:
        raise SweepError('The pool is empty. Change the filters, or put batches with frame counts in the train split.')
    base = None
    if body.get('base_model'):
        base = DetectorModel.objects.filter(pk=str(body['base_model'])).first()
        if base is None:
            raise SweepError('That base model no longer exists.', status=404)
    model_note = ' '.join(str(body.get('model') or '').split())[:120] or (base.name if base else '')
    with transaction.atomic():
        exp = Experiment.objects.create(
            name=name, model=model_note, base_model=base,
            filter=f, pool=p, created_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        ExperimentRun.objects.bulk_create([
            ExperimentRun(experiment=exp, fraction=fr, frames=at_fraction(p, fr), metrics={s: {} for s in M.RESULT_SPLITS})
            for fr in M.FRACTIONS
        ])
    return exp


def pick_metrics(raw):
    """Flat {metric: value} from a results body.

    Accepts the page's own keys and the keys other tools write (``metrics.ALIASES``). For a
    nested file such as scripts/evaluate.py's evaluation_metrics.json, the ``final_CLEAR``
    block is used when the top level holds no metric.
    """
    if not isinstance(raw, dict):
        raise SweepError('metrics must be a JSON object.')
    known = lambda d: any(k in M.METRIC_KEYS or k in M.ALIASES for k in d)  # noqa: E731
    if not known(raw):
        nested = [v for v in raw.values() if isinstance(v, dict) and known(v)]
        if isinstance(raw.get('final_CLEAR'), dict):
            raw = raw['final_CLEAR']
        elif len(nested) == 1:
            raw = nested[0]
        elif len(nested) > 1:
            raise SweepError('The JSON holds several result blocks. Paste just the one for this run.')
    return raw


def set_results(run, split, raw):
    """Merge metric values into one run's split (or a DetectorModel's own scores).

    A null value clears that cell. Returns ``{saved: [keys], ignored: [keys], run}``;
    ignored keys are not metrics of this split.
    """
    if split not in M.RESULT_SPLITS:
        raise SweepError(f'split must be one of {", ".join(M.RESULT_SPLITS)}.')
    raw = pick_metrics(raw)
    saved, ignored, values = [], [], {}
    for k, v in raw.items():
        key = M.ALIASES.get(k, k)
        allowed = key in M.COST_KEYS if split == M.RUN_SPLIT else (key in M.METRIC_KEYS and key not in M.COST_KEYS)
        if not allowed:
            ignored.append(k)
            continue
        if v is None or v == '':
            values[key] = None
        else:
            try:
                n = float(v)
            except (TypeError, ValueError):
                raise SweepError(f'{k} must be a number.')
            if not math.isfinite(n):
                raise SweepError(f'{k} must be a finite number.')
            values[key] = n
        saved.append(key)
    with transaction.atomic():
        run = type(run).objects.select_for_update().get(pk=run.pk)
        data = dict(run.metrics or {})
        cell = dict(data.get(split) or {})
        for key, v in values.items():
            if v is None:
                cell.pop(key, None)
            else:
                cell[key] = v
        data[split] = cell
        run.metrics = data
        run.save(update_fields=['metrics'] + (['updated_at'] if hasattr(run, 'updated_at') else []))
    return {'saved': saved, 'ignored': ignored, 'run': run}


def run_for(exp, fraction):
    try:
        fraction = int(fraction)
    except (TypeError, ValueError):
        raise SweepError('fraction must be one of ' + ', '.join(map(str, M.FRACTIONS)) + '.')
    run = exp.runs.filter(fraction=fraction).first()
    if run is None:
        raise SweepError('fraction must be one of ' + ', '.join(map(str, M.FRACTIONS)) + '.', status=404)
    return run


def run_data(r):
    return {'fraction': r.fraction, 'frames': r.frames, 'metrics': r.metrics or {}, 'updated_at': r.updated_at}


def experiment_data(e, batches=None):
    now = pool(e.filter, batches)
    then = e.pool or {}
    drift = any(now[k] != then.get(k) for k in ('ball', 'player', 'bounces'))
    base = e.base_model
    return {
        'id': e.id, 'name': e.name, 'model': e.model, 'filter': e.filter,
        'base_model': {'id': base.id, 'name': base.name, 'metrics': base.metrics or {}} if base else None,
        'pool': {k: v for k, v in then.items() if k != 'batch_ids'},
        'pool_batch_ids': then.get('batch_ids') or [],
        'pool_now': {k: v for k, v in now.items() if k != 'batch_ids'} if drift else None,
        'runs': [run_data(r) for r in e.runs.all()],
        'created_at': e.created_at,
    }


# ------------------------------------------------------------------ import recorded clips
def guess_capture(live, job):
    """Capture quality of a recorded clip: 'stream' for live games, else from the clip's frames."""
    if live:
        return 'stream'
    if job is None or not job.width or not job.height:
        return ''
    short = min(job.width, job.height)
    res = 1080 if short >= 1000 else 720 if short >= 700 else short
    fps = 60 if job.fps >= 50 else 30 if job.fps >= 24 else int(round(job.fps))
    return f'{res}p{fps}'


def _done_frames(job):
    return sum(1 for v in (job.labels or {}).values() if v.get('done'))


def _upsert(existing, key, auto, create, user):
    """Create the batch for ``key`` or refresh the fields nobody edited. Returns 'created', 'updated' or ''."""
    b = existing.get(key)
    if b is None:
        DataBatch.objects.create(clip_key=key, source='ucu', split='unassigned', imported=auto, labelled=['player'],
                                 created_by=user if getattr(user, 'is_authenticated', False) else None, **create, **auto)
        return 'created'
    fields = []
    for k, v in auto.items():
        if getattr(b, k) == (b.imported or {}).get(k) and getattr(b, k) != v:
            setattr(b, k, v)
            fields.append(k)
    for k, v in create.items():  # links (clip, annotation job) always follow the source
        if getattr(b, k) != v:
            setattr(b, k, v)
            fields.append(k)
    b.imported = auto
    if not b.labelled:
        b.labelled = ['player']
        fields.append('labelled')
    b.save(update_fields=fields + ['imported', 'updated_at'])
    return 'updated' if fields else ''


def import_clips(user):
    """Batches for everything labelled or recordable on the server.

    * one batch per recorded clip (each end's full recording and each trimmed segment);
    * one batch per annotation job made from an uploaded video in Annotate (no game).

    New batches start in the 'unassigned' split so nothing enters a pool until you place
    it. On a re-import only fields you have not edited are refreshed. Player frames are
    the frames marked done in Annotate. Ball frames and bounces are not labelled in the
    app, so they stay as you set them. When the camera service is down, recorded clips
    are skipped and uploaded-video jobs are still imported.
    """
    from apps.games import checklist
    from apps.games.models import AnnotationJob
    from apps.games.services import GameError

    warning = ''
    try:
        clips = checklist.library_stages()['clips']
    except GameError as exc:
        clips, warning = [], f'Recorded clips skipped: {exc}'
    job_ids = {c['steps']['boxes'].get('job_id') for c in clips} - {None}
    jobs = {j.id: j for j in AnnotationJob.objects.filter(id__in=job_ids)}
    uploads = list(AnnotationJob.objects.filter(source__kind='upload').exclude(status='failed'))

    out = {'created': 0, 'updated': 0, 'clips': len(clips), 'jobs': len(uploads), 'warning': warning}
    with transaction.atomic():
        existing = {b.clip_key: b for b in DataBatch.objects.select_for_update().exclude(clip_key=None)}
        for c in clips:
            job = jobs.get(c['steps']['boxes'].get('job_id'))
            title = c.get('game_title') or ' vs '.join(p or '?' for p in c.get('players') or [])
            auto = {
                'name': f'{title} · {c["label"]}'[:160],
                'capture': guess_capture(not c.get('uploaded'), job),
                'sessions': 1,
                'player_frames': c['steps']['boxes'].get('done_frames') or 0,
            }
            res = _upsert(existing, c['key'], auto, {'clip_ref': c['ref']}, user)
            if res:
                out[res] += 1
        for job in uploads:
            auto = {
                'name': (job.name or (job.source or {}).get('file_name') or f'Upload {job.id[:6]}')[:160],
                'capture': guess_capture(False, job),
                'sessions': 1,
                'player_frames': _done_frames(job),
            }
            res = _upsert(existing, f'job|{job.id}', auto, {'annotation_job_id': job.id}, user)
            if res:
                out[res] += 1
    return out


def annotation_status(batches):
    """{batch id: {job_id, name, status, done, total}} for batches backed by an annotation job.

    Recorded clips use their best job (most frames done); uploaded-video batches use their own.
    """
    from apps.games import annotations
    from apps.games.models import AnnotationJob

    if not any(b.clip_ref or b.annotation_job_id for b in batches):
        return {}
    jobs = list(AnnotationJob.objects.only('id', 'name', 'status', 'source', 'labels', 'frames', 'created_at', 'strokes'))
    by_id = {j.id: j for j in jobs}
    out = {}
    for b in batches:
        job = by_id.get(b.annotation_job_id) if b.annotation_job_id else None
        if job is None and b.clip_ref:
            found = annotations.jobs_for_clip(b.clip_ref, jobs)
            job = found[0] if found else None
        if job is not None:
            out[b.id] = {'job_id': job.id, 'name': job.name, 'status': job.status,
                         'done': _done_frames(job), 'total': len(job.frames or [])}
    return out


# ------------------------------------------------------------------ detector models
HUB_NAME = re.compile(r'^yolo(v?\d+)[a-z0-9-]*\.pt$', re.I)


def resolve_weights(path):
    """(absolute path or hub name, found) for a weights path given in the registry.

    Relative paths resolve against the backend folder. Ultralytics release names such as
    ``yolov8s.pt`` count as found: Ultralytics downloads them on first use.
    """
    p = Path(path)
    if not p.is_absolute():
        p = Path(settings.BASE_DIR) / p
    if p.exists():
        return str(p), True
    if HUB_NAME.match(path) and '/' not in path:
        return path, True
    return str(p), False


def clean_model(body, partial=False):
    if not isinstance(body, dict):
        raise SweepError('Send the model as a JSON object.')
    out = {}
    if 'name' in body or not partial:
        name = ' '.join(str(body.get('name') or '').split())[:160]
        if not name:
            raise SweepError('Give the model a name.')
        out['name'] = name
    if 'weights' in body or not partial:
        weights = str(body.get('weights') or '').strip()[:500]
        if not weights or not weights.endswith('.pt'):
            raise SweepError('weights must be a .pt file path on the server, e.g. models/clear_ball_v2.pt.')
        out['weights'] = weights
    if 'kind' in body or not partial:
        kind = body.get('kind') or 'pretrained'
        if kind not in dict(DetectorModel.KIND_CHOICES):
            raise SweepError('kind must be pretrained or finetuned.')
        out['kind'] = kind
    if 'imgsz' in body:
        imgsz = _count('imgsz', body.get('imgsz')) or 640
        if imgsz % 32 or not 320 <= imgsz <= 1920:
            raise SweepError('imgsz must be a multiple of 32 between 320 and 1920.')
        out['imgsz'] = imgsz
    if 'notes' in body:
        out['notes'] = str(body.get('notes') or '')[:2000]
    if 'base' in body:
        out['base'] = None
        if body.get('base'):
            out['base'] = DetectorModel.objects.filter(pk=str(body['base'])).first()
            if out['base'] is None:
                raise SweepError('That base model no longer exists.', status=404)
    if 'experiment' in body or 'fraction' in body:
        out['experiment'], out['fraction'] = None, None
        if body.get('experiment'):
            exp = Experiment.objects.filter(pk=str(body['experiment'])).first()
            if exp is None:
                raise SweepError('That experiment no longer exists.', status=404)
            run_for(exp, body.get('fraction'))
            out['experiment'], out['fraction'] = exp, int(body['fraction'])
    return out


def save_model(user, body, model=None):
    fields = clean_model(body, partial=model is not None)
    m = model or DetectorModel(created_by=user if getattr(user, 'is_authenticated', False) else None)
    for k, v in fields.items():
        setattr(m, k, v)
    if m.kind == 'finetuned' and m.experiment_id and m.base_id is None and m.experiment.base_model_id:
        m.base_id = m.experiment.base_model_id
    if m.kind == 'pretrained':
        m.experiment, m.fraction = None, None
    if m.base_id and m.base_id == m.id:
        raise SweepError('A model cannot be its own base.')
    m.save()
    return m


def activate(model):
    """Make these weights the live games' detector (from the next game or preview that starts)."""
    _, found = resolve_weights(model.weights)
    if not found:
        raise SweepError(f'{model.weights} is not on the server. Copy the file there first.', status=409)
    with transaction.atomic():
        DetectorModel.objects.exclude(pk=model.pk).filter(active=True).update(active=False)
        model.active = True
        model.save(update_fields=['active'])
    return model


def deactivate_all():
    DetectorModel.objects.filter(active=True).update(active=False)


def active_detector():
    """(weights, imgsz) of the active model when its file is reachable, else None."""
    m = DetectorModel.objects.filter(active=True).first()
    if m is None:
        return None
    path, found = resolve_weights(m.weights)
    return (path, m.imgsz) if found else None


def model_scores(m):
    """A model's scores: from its run when it is tied to one, else its own."""
    if m.kind == 'finetuned' and m.experiment_id and m.fraction is not None:
        run = ExperimentRun.objects.filter(experiment_id=m.experiment_id, fraction=m.fraction).first()
        if run is not None:
            return run.metrics or {}, 'run'
    return m.metrics or {}, 'own'


def model_data(m):
    scores, source = model_scores(m)
    _, found = resolve_weights(m.weights)
    return {
        'id': m.id, 'name': m.name, 'kind': m.kind, 'weights': m.weights, 'weights_found': found,
        'imgsz': m.imgsz, 'notes': m.notes, 'active': m.active,
        'base': {'id': m.base.id, 'name': m.base.name} if m.base_id else None,
        'experiment': {'id': m.experiment.id, 'name': m.experiment.name} if m.experiment_id else None,
        'fraction': m.fraction, 'metrics': scores, 'metrics_source': source, 'created_at': m.created_at,
    }


def benchmark():
    """Each fine-tuned model against its pretrained base, metric by metric, on every split."""
    rows = []
    for m in DetectorModel.objects.filter(kind='finetuned').select_related('base', 'experiment'):
        if m.base_id is None:
            continue
        tuned, _ = model_scores(m)
        base, _ = model_scores(m.base)
        for split in M.RESULT_SPLITS:
            for metric in M.METRICS:
                k = metric['key']
                b, t = (base.get(split) or {}).get(k), (tuned.get(split) or {}).get(k)
                if b is None and t is None:
                    continue
                rows.append({
                    'model_id': m.id, 'model': m.name, 'base_id': m.base_id, 'base': m.base.name,
                    'split': split, 'metric': k, 'pretrained': b, 'finetuned': t,
                    'delta': None if b is None or t is None else round(t - b, 6),
                    'pretrained_pass': M.passes(k, b), 'finetuned_pass': M.passes(k, t),
                })
    return rows
