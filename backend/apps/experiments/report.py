"""The whole sweep as one readable report, for a public share link (e.g. handed to an LLM).

``bundle()`` gathers everything into plain data: targets, the data registry, experiments
with every run's scores (0% = the pretrained base before fine-tuning), the model registry
and benchmark, training jobs and the comments. ``markdown()`` turns it into one page.

Player names appear in recorded clips' batch names (they come from game titles). They are
replaced by a short game id unless the link was made with ``include_names``.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from django.utils import timezone

from . import metrics as M
from . import services, training
from .models import DataBatch, DetectorModel, Experiment, SweepNote, TrainingJob

SPLIT_LABEL = dict(M.SPLITS)
SOURCE_LABEL = dict(M.SOURCES)
HOLDER_LABEL = dict(M.HOLDERS)
BY_KEY = {m['key']: m for m in M.METRICS}


def _batch_name(b, include_names):
    if include_names or not b.clip_ref:
        return b.name
    gid = (b.clip_ref or {}).get('game_id', '')[:6]
    tail = b.name.split(' · ', 1)[1] if ' · ' in b.name else ''
    return f'Game {gid}' + (f' · {tail}' if tail else '')


def bundle(include_names=False):
    batches = list(DataBatch.objects.all())
    ann = services.annotation_status(batches)
    names = {b.id: _batch_name(b, include_names) for b in batches}

    rows = []
    for b in batches:
        a = ann.get(b.id)
        rows.append({
            'id': b.id, 'name': names[b.id], 'source': b.source, 'capture': b.capture or 'unknown',
            'holder': b.holder or 'not set', 'split': b.split, 'labels': b.labels or [],
            'labelled_classes': b.labelled or [], 'sessions': b.sessions, 'ball_frames': b.ball_frames,
            'player_frames': b.player_frames, 'bounces': b.bounces,
            'annotated_frames': a['done'] if a else None, 'annotation_frames_total': a['total'] if a else None,
            'kind': 'public set' if b.set_status else 'recorded clip' if b.clip_ref else
                    'uploaded video (Annotate)' if b.annotation_job_id else 'entered by hand',
        })
    splits = []
    for s, label in M.SPLITS:
        rs = [r for r in rows if r['split'] == s]
        splits.append({
            'split': s, 'label': label, 'batches': len(rs),
            **{k: sum(r[k] or 0 for r in rs) for k in ('sessions', 'ball_frames', 'player_frames', 'bounces', 'annotated_frames')},
        })
    leaks = [{'game': x['game_id'][:6], 'splits': x['splits']} for x in services.leaks([b for b in batches if b.clip_ref])]

    exps = []
    for e in Experiment.objects.prefetch_related('runs').select_related('base_model'):
        data = services.experiment_data(e, batches)
        runs = []
        if e.base_model:
            runs.append({'fraction': 0, 'frames': {'ball': 0, 'player': 0, 'bounces': 0},
                         'metrics': e.base_model.metrics or {}, 'note': f'{e.base_model.name}, not fine-tuned'})
        runs += [{'fraction': r['fraction'], 'frames': r['frames'], 'metrics': r['metrics']} for r in data['runs']]
        exps.append({
            'id': e.id, 'name': e.name, 'training_notes': e.model, 'base_model': e.base_model.name if e.base_model else None,
            'filter': e.filter, 'pool': data['pool'], 'pool_now': data['pool_now'],
            'pool_batches': [names.get(i, i) for i in (e.pool or {}).get('batch_ids', [])],
            'runs': runs, 'created_at': e.created_at.isoformat(),
        })

    models = []
    for m in DetectorModel.objects.select_related('base', 'experiment'):
        d = services.model_data(m)
        models.append({
            'name': d['name'], 'kind': d['kind'], 'weights': Path(d['weights']).name, 'imgsz': d['imgsz'],
            'base': d['base']['name'] if d['base'] else None,
            'from_run': f'{d["experiment"]["name"]} @ {d["fraction"]}%' if d['experiment'] else None,
            'used_in_live_games': d['active'], 'metrics': d['metrics'], 'notes': d['notes'],
        })

    jobs = []
    for j in TrainingJob.objects.select_related('experiment__base_model'):
        st = j.state or {}
        detail = training.job_data(j, detail=True)
        jobs.append({
            'id': j.id, 'experiment': j.experiment.name, 'status': j.status, 'params': j.params,
            'message': j.message,
            'progress': {'steps_done': detail['steps_done'], 'steps_total': detail['steps_total'],
                         'steps': detail['steps'], 'current': j.current},
            # Per fraction, every epoch of both phases (s1 frozen backbone, s2 full network):
            # {epoch, phase, box_loss, cls_loss, map50, precision, recall} on the val split.
            'epochs': detail['history'],
            'log_tail': detail['log'],
            'train_minutes': {f: round(s / 60, 1) for f, s in (st.get('train_s') or {}).items()},
            'images': {k: v for k, v in (st.get('counts') or {}).items() if k != 'skipped_batches'},
            'skipped_batches': len((st.get('counts') or {}).get('skipped_batches') or []),
            'started_at': j.started_at.isoformat() if j.started_at else None,
            'finished_at': j.finished_at.isoformat() if j.finished_at else None,
            'error': (j.error or '').splitlines()[0][:300] if j.error else '',
        })

    return {
        'project': 'CLEAR: Clay-court Line Evaluation and Automated Refereeing (UCU)',
        'generated_at': timezone.now().isoformat(),
        'fractions': M.FRACTIONS,
        'splits': [{'split': s, 'label': lbl} for s, lbl in M.SPLITS],
        'metrics': [{k: v for k, v in m.items() if k != 'aliases'} for m in M.METRICS],
        'batches': rows, 'split_totals': splits, 'session_leaks': leaks,
        'experiments': exps, 'models': models, 'benchmark': services.benchmark(), 'training_jobs': jobs,
        'comments': {n.key: n.text for n in SweepNote.objects.all() if n.text.strip()},
    }


# ------------------------------------------------------------------ markdown
def _fmt(v, key=None):
    if v is None or v == '':
        return '–'
    if isinstance(v, float):
        m = BY_KEY.get(key or '')
        return f'{v:.3f}' if m and m.get('max') == 1 else f'{v:g}'
    return str(v)


def _loss(v):
    return '–' if v is None else f'{v:.3f}'


def _verdict(key, v, split):
    ok = M.passes(key, v)
    if ok is None or split == 'val':
        return ''
    return ' ✓' if ok else ' ✗'


def _table(head, rows):
    esc = lambda c: str(c).replace('|', '\\|').replace('\n', ' ')  # noqa: E731
    out = ['| ' + ' | '.join(map(esc, head)) + ' |', '|' + '---|' * len(head)]
    out += ['| ' + ' | '.join(esc(c) for c in r) + ' |' for r in rows]
    return '\n'.join(out)


def _target(m):
    if m.get('target') is None:
        return 'report only'
    return f'{"≥" if m["dir"] == "min" else "≤"} {m["target"]}{" " + m["unit"] if m.get("unit") else ""}'


def markdown(b, links=None):
    links = links or {}
    out = [
        '# CLEAR volume sweep: data and results',
        '',
        f'{b["project"]}. Generated {b["generated_at"][:16].replace("T", " ")} UTC from the live server.',
        '',
        'How to read this: each **experiment** picks training data (source, capture quality, phone holder, labels) '
        'and keeps that pool. A **run** fine-tunes the experiment\'s pretrained base model on '
        + ', '.join(f'{f}%' for f in b['fractions']) + ' of the pool. **0%** is the base model scored before any '
        'fine-tuning. Every run and model is scored the same way on fixed **val**, **test** and **unseen** splits '
        '(unseen = a time of day or court condition not in training). Splits are cut by session (game), never by '
        'frame. ✓ / ✗ mark a target met or missed (not marked on val). A dash means not measured.',
        '',
    ]
    if links:
        out += ['Same data as files: ' + ' · '.join(f'[{k}]({v})' for k, v in links.items()), '']

    out += ['## Targets', '', _table(['Group', 'Metric', 'Target'], [[m['group'], m['label'] + (f' ({m["unit"]})' if m.get('unit') else ''), _target(m)] for m in b['metrics']]), '']
    if b['comments'].get('requirements'):
        out += ['**Comment:** ' + b['comments']['requirements'], '']

    out += ['## Data', '', _table(
        ['Split', 'Batches', 'Sessions', 'Annotated frames', 'Player frames', 'Ball frames', 'Bounces'],
        [[s['label'], s['batches'], s['sessions'], s['annotated_frames'], s['player_frames'], s['ball_frames'], s['bounces']] for s in b['split_totals']],
    ), '']
    if b['session_leaks']:
        out += ['**Warning, session leak:** ' + '; '.join(f'game {x["game"]} is in {", ".join(x["splits"])}' for x in b['session_leaks']), '']
    out += ['### Batches', '', _table(
        ['Batch', 'Kind', 'Source', 'Capture', 'Holder', 'Split', 'Labels', 'Labels cover', 'Annotated', 'Player fr.', 'Ball fr.', 'Bounces'],
        [[r['name'], r['kind'], SOURCE_LABEL.get(r['source'], r['source']), r['capture'], HOLDER_LABEL.get(r['holder'], r['holder']),
          SPLIT_LABEL.get(r['split'], r['split']), ', '.join(r['labels']) or '–', ', '.join(r['labelled_classes']) or '–',
          f'{r["annotated_frames"]}/{r["annotation_frames_total"]}' if r['annotated_frames'] is not None else '–',
          _fmt(r['player_frames']), _fmt(r['ball_frames']), _fmt(r['bounces'])] for r in b['batches']],
    ) if b['batches'] else '_No batches yet._', '']
    if b['comments'].get('registry'):
        out += ['**Comment:** ' + b['comments']['registry'], '']

    out += ['## Experiments and results', '']
    if b['comments'].get('selection'):
        out += ['**Comment on data selection:** ' + b['comments']['selection'], '']
    if b['comments'].get('results'):
        out += ['**Comment on results:** ' + b['comments']['results'], '']
    if not b['experiments']:
        out += ['_No experiments yet._', '']
    for e in b['experiments']:
        f = e['filter']
        pick = '; '.join(f'{k} = {", ".join(v)}' for k, v in f.items() if v) or 'all train batches'
        out += [f'### {e["name"]}', '',
                f'- Base model: {e["base_model"] or "none (no 0% row)"}' + (f'; training notes: {e["training_notes"]}' if e['training_notes'] else ''),
                f'- Data: {pick}. Pool: {e["pool"].get("batches", 0)} batches, {e["pool"].get("player", 0)} player frames, '
                f'{e["pool"].get("ball", 0)} ball frames, {e["pool"].get("bounces", 0)} bounces.',
                ]
        if e['pool_now']:
            out.append(f'- Note: the registry has changed since; the same filter now gives {e["pool_now"]["player"]} player frames.')
        out.append('')
        for split in M.RESULT_SPLITS:
            keys = [m['key'] for m in M.METRICS if any((r['metrics'].get(split) or {}).get(m['key']) is not None for r in e['runs'])]
            if not keys:
                continue
            title = 'Cost per run' if split == M.RUN_SPLIT else f'Split: {SPLIT_LABEL[split]}'
            head = ['Volume', 'Train frames (player / ball)'] + [BY_KEY[k]['label'] + (f' ({BY_KEY[k]["unit"]})' if BY_KEY[k].get('unit') else '') for k in keys]
            rows = []
            for r in e['runs']:
                vals = r['metrics'].get(split) or {}
                vol = '0% (pretrained)' if r['fraction'] == 0 else f'{r["fraction"]}%'
                rows.append([vol, f'{r["frames"].get("player", 0)} / {r["frames"].get("ball", 0)}']
                            + [_fmt(vals.get(k), k) + _verdict(k, vals.get(k), split) for k in keys])
            out += [f'**{title}**', '', _table(head, rows), '']
        if all(not any(r['metrics'].get(s) for s in M.RESULT_SPLITS) for r in e['runs']):
            out += ['_No scores yet._', '']

    for g in M.GROUPS:
        if b['comments'].get(g['group']):
            out += [f'**Comment on {g["title"].lower()}:** ' + b['comments'][g['group']], '']

    out += ['## Models', '']
    if b['models']:
        out += [_table(['Model', 'Kind', 'Weights', 'Input', 'Base', 'Made by run', 'Live games'],
                       [[m['name'], m['kind'], m['weights'], m['imgsz'], m['base'] or '–', m['from_run'] or '–', 'yes' if m['used_in_live_games'] else ''] for m in b['models']]), '']
    else:
        out += ['_No models registered._', '']
    if b['benchmark']:
        out += ['### Fine-tuned vs pretrained', '', 'Delta = fine-tuned minus pretrained. For bounce error, train time and size, lower is better.', '',
                _table(['Fine-tuned', 'Base', 'Split', 'Metric', 'Pretrained', 'Fine-tuned', 'Delta'],
                       [[r['model'], r['base'], SPLIT_LABEL.get(r['split'], r['split']), BY_KEY[r['metric']]['label'],
                         _fmt(r['pretrained'], r['metric']), _fmt(r['finetuned'], r['metric']),
                         '–' if r['delta'] is None else f'{r["delta"]:+.3f}'] for r in b['benchmark']]), '']
    if b['comments'].get('models'):
        out += ['**Comment:** ' + b['comments']['models'], '']

    out += ['## Training jobs', '']
    if b['training_jobs']:
        out += [_table(['Experiment', 'Status', 'Trained', 'Fractions', 'Epochs (frozen + full)', 'Input', 'Train minutes', 'Error'],
                       [[j['experiment'], j['status'], j['params'].get('target', ''), ', '.join(f'{f}%' for f in j['params'].get('fractions', [])),
                         f'{j["params"].get("epochs_frozen")} + {j["params"].get("epochs_full")}', j['params'].get('imgsz'),
                         ', '.join(f'{f}%: {m}' for f, m in j['train_minutes'].items()) or '–', j['error'] or '']
                        for j in b['training_jobs']]), '']
        for j in b['training_jobs']:
            if not j['epochs']:
                continue
            out += [f'### Training curves: {j["experiment"]} (job {j["id"][:6]}, {j["status"]})', '',
                    'Val split, per fraction. Phase s1 = frozen backbone, s2 = full network. Every epoch is in report.json.', '']
            rows = []
            for f, eps in j['epochs'].items():
                scored = [e for e in eps if e.get('map50') is not None]
                best = max(scored, key=lambda e: e['map50']) if scored else None
                last = eps[-1]
                rows.append([f'{f}%', len(eps), _fmt(best['map50'], 'player_map50') if best else '–',
                             f'{best["phase"]} epoch {best["epoch"]}' if best else '–',
                             _fmt(last.get('map50'), 'player_map50'), _loss(eps[0].get('box_loss')), _loss(last.get('box_loss'))])
            out += [_table(['Fraction', 'Epochs', 'Best val mAP50', 'At', 'Last val mAP50', 'First box loss', 'Last box loss'], rows), '']
    else:
        out += ['_No training jobs yet._', '']

    out += ['## Not measured here', '',
            '- MOTA and IDF1 need the tracker over whole clips (scripts/eval_players_mot.py); they appear only if recorded.',
            '- Ball F1, bounce error and line-call agreement need ball and bounce labels. Batches whose "Labels cover" '
            'lacks "ball" cannot give ball scores.', '']
    return '\n'.join(out)


def batches_csv(b):
    buf = io.StringIO()
    cols = ['name', 'kind', 'source', 'capture', 'holder', 'split', 'labels', 'labelled_classes', 'sessions',
            'annotated_frames', 'annotation_frames_total', 'player_frames', 'ball_frames', 'bounces']
    w = csv.writer(buf, lineterminator='\n')
    w.writerow(cols)
    for r in b['batches']:
        w.writerow(['|'.join(r[c]) if isinstance(r[c], list) else ('' if r[c] is None else r[c]) for c in cols])
    return buf.getvalue()
