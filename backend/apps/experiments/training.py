"""Training tab: fine-tune an experiment's base model at every fraction, on the server's GPU.

One job runs at a time, in a background thread of the web process. Every GPU step is a
child process (apps.experiments.worker), so the runner can stop it:

* while a game, a calibration preview or a single camera is live, the step is killed and
  the job waits as *paused*; when the GPU is free again it resumes from the last finished
  epoch (Ultralytics ``last.pt``);
* *Stop* kills the step and leaves the job *stopped*; *Resume* picks it up the same way;
* after a server restart the next request restarts the runner, which resumes the job.

Steps of a job: prepare datasets -> score the pretrained base (0% row) -> for each fraction:
train with a frozen backbone, train the full network, score on val / test / unseen, then
write the scores into the sweep grid and register the weights as a fine-tuned model.

Datasets are built from batches that label every trained class (``DataBatch.labelled``):
recorded clips give player boxes from Annotate (frames marked done), public sets give what
their files label. Each batch gives the same share of its images at each fraction, and the
images at 10% are also in 25%, and so on, so the curve compares like with like.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from django.conf import settings
from datetime import timedelta

from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from . import metrics as M
from . import public_sets, services
from .models import DataBatch, DetectorModel, Experiment, TrainingJob
from .services import SweepError

log = logging.getLogger(__name__)

ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
POLL_S = 3.0
LEASE_S = 90
TARGETS = {'player': ['player'], 'ball': ['ball'], 'both': ['ball', 'player']}
TARGET_METRICS = {
    'player': {'player_map50'},
    'ball': {'ball_f1', 'ball_p', 'ball_r', 'ball_map50'},
}
DEFAULTS = {
    'target': 'player', 'epochs_frozen': 15, 'epochs_full': 35, 'freeze': 10, 'imgsz': None,
    'batch': 16, 'patience': 20, 'seed': 0, 'f1_px': 5.0, 'rescore_base': False,
}

_runner = None
_runner_lock = threading.Lock()
# Overridable in tests.
GPU_BUSY_HOOK = None


# ------------------------------------------------------------------ paths
def job_dir(job) -> Path:
    return public_sets.sweep_root() / 'jobs' / job.id


def log_path(job) -> Path:
    return job_dir(job) / 'job.log'


def _log(job, text):
    p = log_path(job)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('a') as fh:
        fh.write(f'[{timezone.now():%H:%M:%S}] {text}\n')


# ------------------------------------------------------------------ GPU guard
def gpu_busy():
    """Why the GPU is needed elsewhere right now, or '' when training may run."""
    if GPU_BUSY_HOOK is not None:
        return GPU_BUSY_HOOK()
    from apps.field import views as field_views
    from apps.games.models import Game

    if Game.objects.filter(status='live').exists():
        return 'A game is live.'
    m = getattr(field_views, '_field_manager', None)  # never start the camera service just to look
    if m is not None:
        if getattr(m, 'match_runtime', None) is not None:
            return 'A calibration preview is running.' if getattr(m, 'match_preview', False) else 'A game is live.'
        if getattr(m, 'runtime', None) is not None:
            return 'A camera is streaming.'
    return ''


# ------------------------------------------------------------------ datasets
def clean_params(raw):
    raw = raw if isinstance(raw, dict) else {}
    p = dict(DEFAULTS)
    if raw.get('target', p['target']) not in TARGETS:
        raise SweepError('target must be player, ball or both.')
    p['target'] = raw.get('target', p['target'])
    for k, lo, hi in (('epochs_frozen', 0, 500), ('epochs_full', 1, 1000), ('freeze', 0, 24), ('batch', 1, 256),
                      ('patience', 1, 1000), ('seed', 0, 10 ** 6)):
        if raw.get(k) not in (None, ''):
            try:
                v = int(raw[k])
            except (TypeError, ValueError):
                raise SweepError(f'{k} must be a whole number.')
            if not lo <= v <= hi:
                raise SweepError(f'{k} must be between {lo} and {hi}.')
            p[k] = v
    if raw.get('imgsz') not in (None, ''):
        v = int(raw['imgsz'])
        if v % 32 or not 320 <= v <= 1920:
            raise SweepError('imgsz must be a multiple of 32 between 320 and 1920.')
        p['imgsz'] = v
    if raw.get('f1_px') not in (None, ''):
        p['f1_px'] = float(raw['f1_px'])
    p['rescore_base'] = bool(raw.get('rescore_base'))
    fr = raw.get('fractions') or M.FRACTIONS
    if not isinstance(fr, list) or not fr or any(f not in M.FRACTIONS for f in fr):
        raise SweepError('fractions must be a list from ' + ', '.join(map(str, M.FRACTIONS)) + '.')
    p['fractions'] = sorted(set(fr))
    return p


def batch_samples(b):
    """[(image path, label lines)] of one batch in CLEAR class ids, or [] when it has no files here."""
    if b.set_status:
        man = public_sets.manifest(b.id) if b.set_status == 'ready' else None
        out = []
        for s in (man or {}).get('samples', []):
            lab = Path(s['labels'])
            out.append((s['image'], lab.read_text().splitlines() if lab.exists() else []))
        return out
    if b.clip_ref or b.annotation_job_id:
        from apps.games import annotations
        from apps.games.models import AnnotationJob

        if b.annotation_job_id:
            job = AnnotationJob.objects.filter(pk=b.annotation_job_id, status='ready').first()
        else:
            found = annotations.jobs_for_clip(b.clip_ref, list(AnnotationJob.objects.filter(status='ready')))
            job = found[0] if found else None
        if job is None:
            return []
        w, h = float(job.width or 0), float(job.height or 0)
        if not w or not h:
            return []
        out = []
        for frame, entry in sorted((job.labels or {}).items(), key=lambda kv: int(kv[0])):
            if not entry.get('done'):
                continue
            img = annotations.frame_path(job, int(frame))
            if not img.exists():
                continue
            lines = []
            for box in entry.get('boxes') or []:
                x1, y1, x2, y2 = box['bbox']
                lines.append(f'1 {(x1 + x2) / 2 / w:.6f} {(y1 + y2) / 2 / h:.6f} {(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}')
            out.append((str(img), lines))
        return out
    return []


def eligible(b, classes):
    return all(c in (b.labelled or []) for c in classes)


def keep_classes(lines, classes):
    ids = {'ball': '0', 'player': '1'}
    want = {ids[c] for c in classes}
    return [ln for ln in lines if ln.split(' ', 1)[0] in want]


def subset(samples, fraction, key, seed):
    """The first ``fraction``% of a fixed shuffle, so smaller fractions nest in larger ones."""
    order = list(range(len(samples)))
    random.Random(f'{seed}:{key}').shuffle(order)
    n = len(samples) if fraction >= 100 else max(1, round(len(samples) * fraction / 100)) if samples else 0
    return [samples[i] for i in sorted(order[:n])]


def write_split(root: Path, name: str, items, classes):
    """images/ symlinks + labels/ txt + list file; returns (list path, count)."""
    d = root / name
    (d / 'images').mkdir(parents=True, exist_ok=True)
    (d / 'labels').mkdir(parents=True, exist_ok=True)
    paths = []
    for i, (bid, img, lines) in enumerate(items):
        ext = Path(img).suffix.lower() or '.jpg'
        stem = f'{bid}_{i:06d}'
        link = d / 'images' / f'{stem}{ext}'
        if link.is_symlink() or link.exists():
            link.unlink()  # left by an interrupted build
        try:
            os.symlink(img, link)
        except OSError:
            import shutil

            shutil.copyfile(img, link)
        lab = keep_classes(lines, classes)
        (d / 'labels' / f'{stem}.txt').write_text('\n'.join(lab) + ('\n' if lab else ''))
        paths.append(str(link))
    lst = d / 'list.txt'
    lst.write_text('\n'.join(paths) + '\n')
    return lst, len(paths)


def prepare(job):
    """Build every dataset the job needs. Returns counts per split and fraction."""
    exp = job.experiment
    p = job.params
    classes = TARGETS[p['target']]
    root = job_dir(job) / 'data'
    pool_ids = set((exp.pool or {}).get('batch_ids') or [])
    batches = list(DataBatch.objects.all())
    train_b = [b for b in batches if b.id in pool_ids and eligible(b, classes)]
    skipped = [b.name for b in batches if b.id in pool_ids and not eligible(b, classes)]
    counts = {'skipped_batches': skipped}

    cache = {b.id: batch_samples(b) for b in batches if eligible(b, classes)}
    for split in M.EVAL_SPLITS:
        items = [(b.id, img, lines) for b in batches if b.split == split and b.id in cache for img, lines in cache[b.id]]
        _, n = write_split(root, f'split_{split}', items, classes)
        counts[split] = n
    if not counts['val']:
        raise SweepError(f'No val images labelled for {" and ".join(classes)}. Put a labelled batch in the val split.')
    names = '[ball, player]'
    for f in p['fractions']:
        items = [(b.id, img, lines) for b in train_b for img, lines in subset(cache[b.id], f, b.id, p['seed'])]
        if not items:
            raise SweepError(f'No train images labelled for {" and ".join(classes)} at {f}%. '
                             'Check the experiment\'s batches have files on the server.')
        lst, n = write_split(root, f'train_f{f}', items, classes)
        counts[f'train_f{f}'] = n
        (root / f'f{f}.yaml').write_text(
            f'train: {lst}\nval: {root / "split_val" / "list.txt"}\nnc: 2\nnames: {names}\n')
    return counts


# ------------------------------------------------------------------ child processes
def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def run_child(job, mode, spec, on_tick=None):
    """Run one worker step. Returns 'done', 'paused', 'stopped' or 'failed'."""
    d = job_dir(job)
    spec_path = d / f'spec_{mode}_{int(time.time() * 1000)}.json'
    spec_path.write_text(json.dumps(spec))
    with log_path(job).open('a') as out:
        proc = subprocess.Popen(
            [sys.executable, '-m', 'apps.experiments.worker', mode, str(spec_path)],
            cwd=str(settings.BASE_DIR), stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
        )
        while True:
            try:
                code = proc.wait(timeout=POLL_S)
                return 'done' if code == 0 else 'failed'
            except subprocess.TimeoutExpired:
                pass
            if on_tick:
                on_tick()
            beat(job)
            job.refresh_from_db(fields=['stop_requested'])
            if job.stop_requested:
                _kill(proc)
                return 'stopped'
            reason = gpu_busy()
            if reason:
                _kill(proc)
                _log(job, f'Paused: {reason}')
                job.message = reason
                return 'paused'


def read_results(path: Path):
    """Ultralytics results.csv -> [{epoch, box_loss, cls_loss, map50, precision, recall}]."""
    if not path.exists():
        return []
    rows = []
    with path.open(newline='') as fh:
        for r in csv.DictReader(fh):
            r = {k.strip(): v for k, v in r.items() if k}

            def num(k):
                try:
                    return round(float(r[k]), 5)
                except (KeyError, TypeError, ValueError):
                    return None

            rows.append({'epoch': int(float(r.get('epoch', 0))), 'box_loss': num('train/box_loss'),
                         'cls_loss': num('train/cls_loss'), 'map50': num('metrics/mAP50(B)'),
                         'precision': num('metrics/precision(B)'), 'recall': num('metrics/recall(B)')})
    if rows and rows[0]['epoch'] == 0:  # older Ultralytics count epochs from 0
        for r in rows:
            r['epoch'] += 1
    return rows


def run_dir(job, fraction, phase):
    return job_dir(job) / 'runs' / f'f{fraction}_{phase}'


# ------------------------------------------------------------------ steps
def steps_for(job):
    p, exp = job.params, job.experiment
    steps = ['prepare']
    if p.get('rescore_base') or not _has_scores((exp.base_model.metrics or {}), p['target']):
        steps.append('baseline')
    for f in p['fractions']:
        if p['epochs_frozen'] > 0:
            steps.append(f'train1:{f}')
        steps += [f'train2:{f}', f'eval:{f}']
    return steps


def _has_scores(metrics, target):
    want = set().union(*(TARGET_METRICS[c] for c in TARGETS[target]))
    return any(k in want for split in M.EVAL_SPLITS for k in (metrics.get(split) or {}))


def _eval_spec(job, weights, out):
    root = job_dir(job) / 'data'
    splits = {}
    for s in M.EVAL_SPLITS:
        lst = root / f'split_{s}' / 'list.txt'
        imgs = [x for x in lst.read_text().splitlines() if x] if lst.exists() else []
        if imgs:
            splits[s] = {'images': imgs,
                         'labels': [str(Path(x.replace('/images/', '/labels/')).with_suffix('.txt')) for x in imgs]}
    return {'weights': weights, 'imgsz': job.params['imgsz'], 'splits': splits, 'out': str(out),
            'f1_px': job.params['f1_px'], 'ball_conf': 0.2}


def _keep_target(scores, target):
    want = set().union(*(TARGET_METRICS[c] for c in TARGETS[target]))
    return {k: v for k, v in scores.items() if k in want}


def _do_step(job, step, resume):
    exp, p = job.experiment, job.params
    if step == 'prepare':
        job.current = {'step': step, 'phase': 'Building datasets'}
        job.save(update_fields=['current'])
        job.state['counts'] = prepare(job)
        _log(job, f'Datasets: {json.dumps(job.state["counts"])}')
        return 'done'

    if step == 'baseline':
        base = exp.base_model
        weights, found = services.resolve_weights(base.weights)
        if not found:
            raise SweepError(f'Base weights {base.weights} are not on the server.')
        out = job_dir(job) / 'eval_base.json'
        job.current = {'step': step, 'phase': f'Scoring {base.name} before fine-tuning'}
        job.save(update_fields=['current'])
        res = run_child(job, 'eval', _eval_spec(job, weights, out))
        if res == 'done':
            data = json.loads(out.read_text())
            for split, scores in data['splits'].items():
                services.set_results(base, split, _keep_target(scores, p['target']))
            run = {k: v for k, v in data['run'].items() if k in ('fps', 'size_mb')}
            if run:
                services.set_results(base, 'run', run)
        return res

    kind, f = step.split(':')
    f = int(f)
    if kind in ('train1', 'train2'):
        phase = 's1' if kind == 'train1' else 's2'
        rd = run_dir(job, f, phase)
        if kind == 'train1':
            model, _ = services.resolve_weights(exp.base_model.weights)
            epochs, freeze, lr0 = p['epochs_frozen'], p['freeze'], 1e-3
        else:
            s1 = run_dir(job, f, 's1') / 'weights' / 'best.pt'
            model = str(s1) if s1.exists() else services.resolve_weights(exp.base_model.weights)[0]
            epochs, freeze, lr0 = p['epochs_full'], 0, 2e-4
        spec = {'data': str(job_dir(job) / 'data' / f'f{f}.yaml'), 'model': model, 'imgsz': p['imgsz'],
                'epochs': epochs, 'freeze': freeze, 'lr0': lr0, 'batch': p['batch'], 'patience': p['patience'],
                'seed': p['seed'], 'project': str(rd.parent), 'name': rd.name,
                'resume': resume and (rd / 'weights' / 'last.pt').exists()}
        label = 'frozen backbone' if kind == 'train1' else 'full network'

        def tick():
            rows = read_results(rd / 'results.csv')
            job.current = {'step': step, 'fraction': f, 'phase': f'Training at {f}%: {label}',
                           'epoch': rows[-1]['epoch'] if rows else 0, 'epochs': epochs}
            job.save(update_fields=['current'])

        rows = read_results(rd / 'results.csv')
        if (rd / 'weights' / 'best.pt').exists() and rows and rows[-1]['epoch'] >= epochs:
            return 'done'  # finished before a pause or restart; Ultralytics will not resume it
        tick()
        t0 = time.monotonic()
        res = run_child(job, 'train', spec, on_tick=tick)
        if res == 'failed' and spec['resume']:
            # A kill during a checkpoint save can leave last.pt unreadable: start this phase again.
            import shutil

            _log(job, f'Resume of {rd.name} failed; starting that phase again from its start weights.')
            shutil.rmtree(rd, ignore_errors=True)
            res = run_child(job, 'train', {**spec, 'resume': False}, on_tick=tick)
        job.state.setdefault('train_s', {})
        job.state['train_s'][str(f)] = job.state['train_s'].get(str(f), 0) + (time.monotonic() - t0)
        return res

    if kind == 'eval':
        best = run_dir(job, f, 's2') / 'weights' / 'best.pt'
        if not best.exists():
            raise SweepError(f'Training at {f}% left no best.pt. See the log.')
        out = job_dir(job) / f'eval_f{f}.json'
        job.current = {'step': step, 'fraction': f, 'phase': f'Scoring the {f}% model on val, test and unseen'}
        job.save(update_fields=['current'])
        res = run_child(job, 'eval', _eval_spec(job, str(best), out))
        if res != 'done':
            return res
        data = json.loads(out.read_text())
        run = services.run_for(exp, f)
        for split, scores in data['splits'].items():
            services.set_results(run, split, _keep_target(scores, p['target']))
        cost = {k: v for k, v in data['run'].items() if k in ('fps', 'size_mb')}
        cost['train_min'] = round(job.state.get('train_s', {}).get(str(f), 0) / 60, 1)
        services.set_results(run, 'run', cost)
        name = f'{exp.name} · {f}%'
        DetectorModel.objects.update_or_create(
            weights=str(best),
            defaults={'name': name[:160], 'kind': 'finetuned', 'imgsz': p['imgsz'], 'base': exp.base_model,
                      'experiment': exp, 'fraction': f,
                      'notes': f'Trained by job {job.id}: {p["target"]}, {p["epochs_frozen"]}+{p["epochs_full"]} epochs.'},
        )
        _log(job, f'{f}%: scores saved and model registered ({best}).')
        return 'done'
    raise SweepError(f'Unknown step {step}.')


def _finish(job, status, message='', error=''):
    job.status, job.message, job.error = status, message[:300], error
    if status in ('done', 'failed', 'stopped'):
        job.finished_at = timezone.now()
    job.save()


def run_job(job):
    """Run (or resume) one job until it is done, stopped, failed or the GPU is taken."""
    job.refresh_from_db()
    resume = bool(job.state.get('steps'))
    if not resume:
        job.state = {'steps': steps_for(job), 'index': 0}
    job.status, job.message, job.error, job.stop_requested = 'running', '', '', False
    job.started_at = job.started_at or timezone.now()
    job.heartbeat_at = timezone.now()
    job.save()
    _log(job, 'Resumed.' if resume else f'Started: {json.dumps(job.params)}')
    steps = job.state['steps']
    while job.state['index'] < len(steps):
        step = steps[job.state['index']]
        try:
            res = _do_step(job, step, resume=True)
        except SweepError as exc:
            _log(job, f'Failed at {step}: {exc}')
            return _finish(job, 'failed', error=str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception('training job %s failed at %s', job.id, step)
            _log(job, f'Failed at {step}: {exc!r}')
            return _finish(job, 'failed', error=f'{step}: {exc}')
        if res == 'done':
            job.state['index'] += 1
            job.save(update_fields=['state'])
            continue
        job.save(update_fields=['state'])
        if res == 'stopped':
            _log(job, 'Stopped.')
            return _finish(job, 'stopped', 'Stopped. Resume continues from the last finished epoch.')
        if res == 'paused':
            _finish(job, 'paused', job.message or 'Waiting for the GPU.')
            if not _wait_for_gpu(job):
                return _finish(job, 'stopped', 'Stopped while paused.')
            job.status, job.message = 'running', ''
            job.save(update_fields=['status', 'message'])
            _log(job, 'GPU free again: resuming.')
            continue
        tail = '\n'.join(log_path(job).read_text().splitlines()[-15:]) if log_path(job).exists() else ''
        _log(job, f'Failed at {step}.')
        return _finish(job, 'failed', error=f'The {step} step exited with an error.\n{tail}')
    job.current = {'phase': 'Done'}
    _log(job, 'Done.')
    return _finish(job, 'done', f'Trained and scored {len(job.params["fractions"])} fraction(s).')


def _wait_for_gpu(job):
    while True:
        time.sleep(POLL_S)
        close_old_connections()
        beat(job)
        job.refresh_from_db(fields=['stop_requested'])
        if job.stop_requested:
            return False
        if not gpu_busy():
            return True


# ------------------------------------------------------------------ runner thread
def beat(job):
    TrainingJob.objects.filter(pk=job.pk).update(heartbeat_at=timezone.now())


def _stale():
    return Q(heartbeat_at__isnull=True) | Q(heartbeat_at__lt=timezone.now() - timedelta(seconds=LEASE_S))


def claim(job):
    """Take the job's lease; False when another runner holds a fresh one."""
    return TrainingJob.objects.filter(pk=job.pk).filter(_stale()).update(heartbeat_at=timezone.now()) == 1


def _next_job():
    # 'running' or 'paused' with a stale lease: cut by a restart, so resume it first.
    # Only one job trains at a time: while any lease is fresh, wait.
    if TrainingJob.objects.filter(status__in=['running', 'paused']).exclude(_stale()).exists():
        return None
    return (TrainingJob.objects.filter(status__in=['running', 'paused']).order_by('created_at').first()
            or TrainingJob.objects.filter(status='queued').order_by('created_at').first())


def _loop():
    global _runner
    try:
        while True:
            close_old_connections()
            job = _next_job()
            if job is None or not claim(job):
                return
            run_job(job)
            TrainingJob.objects.filter(pk=job.pk).update(heartbeat_at=None)
    finally:
        close_old_connections()
        with _runner_lock:
            _runner = None


def ensure_runner():
    """Start the runner thread when there is work and none is running in this process."""
    global _runner
    with _runner_lock:
        if _runner is not None and _runner.is_alive():
            return
        if not TrainingJob.objects.filter(status__in=['queued', 'running', 'paused']).exists():
            return
        _runner = threading.Thread(target=_loop, name='sweep-training', daemon=True)
        _runner.start()


# ------------------------------------------------------------------ API helpers
def create_job(user, body):
    body = body if isinstance(body, dict) else {}
    exp = Experiment.objects.select_related('base_model').filter(pk=str(body.get('experiment') or '')).first()
    if exp is None:
        raise SweepError('Pick an experiment.', status=404)
    if exp.base_model is None:
        raise SweepError('This experiment has no base model. Create one with a pretrained base to train it.')
    if not services.resolve_weights(exp.base_model.weights)[1]:
        raise SweepError(f'Base weights {exp.base_model.weights} are not on the server.')
    params = clean_params(body.get('params'))
    params['imgsz'] = params['imgsz'] or exp.base_model.imgsz or 640
    if TrainingJob.objects.filter(experiment=exp, status__in=['queued', 'running', 'paused']).exists():
        raise SweepError('This experiment already has a training job in progress.', status=409)
    job = TrainingJob.objects.create(experiment=exp, params=params, created_by=user if getattr(user, 'is_authenticated', False) else None)
    ensure_runner()
    return job


def job_data(job, detail=False):
    exp = job.experiment
    st = job.state or {}
    steps = st.get('steps') or []
    data = {
        'id': job.id, 'experiment': {'id': exp.id, 'name': exp.name, 'base_model': exp.base_model.name if exp.base_model else None},
        'params': job.params, 'status': job.status, 'message': job.message, 'error': job.error,
        'current': job.current, 'steps_done': st.get('index', 0), 'steps_total': len(steps),
        'counts': st.get('counts'), 'stop_requested': job.stop_requested,
        'created_at': job.created_at, 'started_at': job.started_at, 'finished_at': job.finished_at,
    }
    if detail:
        hist = {}
        for f in job.params.get('fractions', []):
            rows = []
            for phase in ('s1', 's2'):
                for r in read_results(run_dir(job, f, phase) / 'results.csv'):
                    rows.append({**r, 'phase': phase})
            if rows:
                hist[str(f)] = rows
        data['history'] = hist
        data['steps'] = steps
        lp = log_path(job)
        text = ANSI.sub('', lp.read_text(errors='replace')) if lp.exists() else ''
        # Progress bars redraw with \r: keep each line's final state.
        data['log'] = [ln.rsplit('\r', 1)[-1] for ln in text.splitlines() if ln.strip()][-80:]
    return data
