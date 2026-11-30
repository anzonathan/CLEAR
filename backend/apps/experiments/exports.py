"""Sweep downloads: results CSV, batches CSV and a Jupyter notebook that reads them.

The notebook holds no data. Put ``clear_results.csv``, ``clear_batches.csv`` and
``clear_models.csv`` next to it. An experiment with a pretrained base model gets a 0% row
in the results: that model's own score, before any fine-tuning.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import date

from . import metrics as M
from . import services
from .models import DataBatch, DetectorModel, Experiment, SweepNote

RESULTS_FILE = 'clear_results.csv'
BATCHES_FILE = 'clear_batches.csv'
MODELS_FILE = 'clear_models.csv'
NOTEBOOK_FILE = 'clear_volume_sweep.ipynb'

RESULT_COLUMNS = [
    'experiment_id', 'experiment', 'model', 'base_model', 'sources', 'captures', 'holders', 'labels', 'fraction_pct',
    'train_ball_frames', 'train_player_frames', 'train_bounces', 'split', 'metric', 'value',
]
BATCH_COLUMNS = [
    'id', 'name', 'source', 'capture', 'holder', 'split', 'labels', 'sessions', 'ball_frames',
    'player_frames', 'bounces', 'game_id', 'end', 'segment_id', 'notes',
]


MODEL_COLUMNS = [
    'model_id', 'model', 'kind', 'weights', 'imgsz', 'base_id', 'base', 'experiment', 'fraction_pct',
    'active', 'split', 'metric', 'value',
]


def _csv(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\n')
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


def results_csv():
    """One row per experiment, fraction, split and metric that has a value (tidy format).

    Fraction 0 is the experiment's pretrained base model, scored before any fine-tuning.
    """
    order = [m['key'] for m in M.METRICS]
    rows = []
    for e in Experiment.objects.prefetch_related('runs').select_related('base_model'):
        f = e.filter or {}
        head = [e.id, e.name, e.model, e.base_model.name if e.base_model else '', '|'.join(f.get('source') or []),
                '|'.join(f.get('capture') or []), '|'.join(f.get('holder') or []), '|'.join(f.get('labels') or [])]
        points = [(0, {'ball': 0, 'player': 0, 'bounces': 0}, e.base_model.metrics or {})] if e.base_model else []
        points += [(r.fraction, r.frames, r.metrics or {}) for r in e.runs.all()]
        for fraction, frames, scores in points:
            for split in M.RESULT_SPLITS:
                vals = scores.get(split) or {}
                for key in order:
                    if vals.get(key) is None:
                        continue
                    rows.append(head + [fraction, frames.get('ball', 0), frames.get('player', 0),
                                        frames.get('bounces', 0), split, key, vals[key]])
    return _csv(RESULT_COLUMNS, rows)


def models_csv():
    """Every registered model's scores (fine-tuned ones from their run), one row per value."""
    order = [m['key'] for m in M.METRICS]
    rows = []
    for m in DetectorModel.objects.select_related('base', 'experiment'):
        scores, _ = services.model_scores(m)
        head = [m.id, m.name, m.kind, m.weights, m.imgsz, m.base_id or '', m.base.name if m.base_id else '',
                m.experiment.name if m.experiment_id else '', '' if m.fraction is None else m.fraction, int(m.active)]
        wrote = False
        for split in M.RESULT_SPLITS:
            vals = scores.get(split) or {}
            for key in order:
                if vals.get(key) is not None:
                    rows.append(head + [split, key, vals[key]])
                    wrote = True
        if not wrote:
            rows.append(head + ['', '', ''])
    return _csv(MODEL_COLUMNS, rows)


def batches_csv():
    rows = []
    for b in DataBatch.objects.all():
        ref = b.clip_ref or {}
        rows.append([
            b.id, b.name, b.source, b.capture, b.holder, b.split, '|'.join(b.labels or []),
            '' if b.sessions is None else b.sessions, '' if b.ball_frames is None else b.ball_frames,
            '' if b.player_frames is None else b.player_frames, '' if b.bounces is None else b.bounces,
            ref.get('game_id', ''), ref.get('end', ''), ref.get('segment_id') or '', b.notes,
        ])
    return _csv(BATCH_COLUMNS, rows)


def _lines(src):
    parts = src.split('\n')
    return [p + '\n' for p in parts[:-1]] + [parts[-1]]


def _md(src):
    return {'cell_type': 'markdown', 'metadata': {}, 'source': _lines(src)}


def _code(src):
    return {'cell_type': 'code', 'metadata': {}, 'execution_count': None, 'outputs': [], 'source': _lines(src)}


def notebook():
    """The sweep as a notebook: each page cell's text and comment, then code that plots it."""
    notes = {n.key: n.text for n in SweepNote.objects.all() if n.text.strip()}

    def note(key):
        return [_md('**Comment**\n\n' + notes[key])] if key in notes else []

    targets = '\n'.join(f'    "{m["key"]}": ({m["target"]}, "{m["dir"]}"),' for m in M.METRICS if m.get('target') is not None)
    labels = json.dumps({m['key']: m['label'] + (f' ({m["unit"]})' if m.get('unit') else '') for m in M.METRICS}, indent=4)
    fr = ', '.join(map(str, M.FRACTIONS))

    cells = [
        _md(f'# CLEAR training-volume and capture-quality sweep\n\n'
            f'Exported {date.today().isoformat()}. Each experiment trains at {fr}% of its pool and is scored '
            f'on fixed val, test and unseen-condition test splits.\n\n'
            f'Put `{RESULTS_FILE}`, `{BATCHES_FILE}` and `{MODELS_FILE}` (downloaded separately from the Sweep page) '
            'next to this notebook. In the results, 0% is the pretrained base model before fine-tuning.\n\n'
            '| Task | Target |\n|---|---|\n'
            '| Ball F1 @5px (unseen test) | >= 0.80 |\n| Median bounce error | <= 15 cm |\n'
            '| IN/OUT agreement | >= 80 % |\n| Doubt-zone calls flagged | 100 % |'),
        *note('requirements'),
        _code('import pandas as pd\nimport matplotlib.pyplot as plt\n\n'
              f'runs = pd.read_csv("{RESULTS_FILE}")\nbatches = pd.read_csv("{BATCHES_FILE}")\nmodels = pd.read_csv("{MODELS_FILE}")\n\n'
              f'TARGETS = {{  # metric: (target, "min" = at least, "max" = at most)\n{targets}\n}}\n'
              f'LABELS = {labels}\nruns.head()'),
        _md('## Data registry\n\nOnly `train` batches feed an experiment\'s pool. Val, test and unseen batches '
            'stay fixed for every experiment. `unassigned` batches are in no split yet.'),
        *note('registry'),
        _code('batches.groupby(["split", "source", "capture", "holder"], dropna=False)'
              '[["sessions", "ball_frames", "player_frames", "bounces"]].sum()'),
        _code('# Sessions in train and in an evaluation split at once leak (split by session, never by frame).\n'
              'per_game = batches.dropna(subset=["game_id"]).groupby("game_id")["split"].agg(set)\n'
              'per_game[per_game.apply(lambda s: "train" in s and bool(s & {"val", "test", "unseen"}))]'),
        _md('## Experiments\n\nThe pool each experiment was cut from, and the volume at each fraction.'),
        *note('selection'),
        _code('(runs.drop_duplicates(["experiment_id", "fraction_pct"])\n'
              '     [["experiment", "model", "sources", "captures", "holders", "labels", "fraction_pct",\n'
              '       "train_ball_frames", "train_player_frames", "train_bounces"]]\n'
              '     .sort_values(["experiment", "fraction_pct"]))'),
        _md('## Results grid'),
        *note('results'),
        _code('grid = runs.pivot_table(index=["experiment", "fraction_pct"], columns=["split", "metric"], values="value")\ngrid'),
        _code('def plot_metric(metric, split="unseen", ax=None):\n'
              '    d = runs[(runs.metric == metric) & (runs.split == split)]\n'
              '    ax = ax or plt.subplots(figsize=(6, 3.5))[1]\n'
              '    for name, g in d.groupby("experiment"):\n'
              '        g = g.sort_values("fraction_pct")\n'
              '        ax.plot(g.fraction_pct, g.value, marker="o", label=name)\n'
              '    if metric in TARGETS:\n'
              '        t, how = TARGETS[metric]\n'
              '        ax.axhline(t, ls="--", c="tab:red", lw=1, label=f"target {\'>=\' if how == \'min\' else \'<=\'} {t}")\n'
              '    ax.set_xlabel("share of training pool (%)")\n'
              '    ax.set_ylabel(LABELS.get(metric, metric))\n'
              '    ax.set_title(f"{LABELS.get(metric, metric)} · {split}")\n'
              '    ax.grid(alpha=.3)\n'
              '    if ax.get_legend_handles_labels()[0]:\n'
              '        ax.legend(fontsize=8)\n'
              '    return ax'),
    ]
    for g in M.GROUPS:
        keys = ', '.join(f'"{m["key"]}"' for m in M.METRICS if m['group'] == g['group'])
        cells.append(_md(f'## {g["title"]}\n\n{g["lead"]}'))
        cells.extend(note(g['group']))
        if g['group'] == 'cost':
            cells.append(_code(f'fig, axes = plt.subplots(1, 3, figsize=(15, 3.5))\n'
                               f'for ax, m in zip(axes, [{keys}]):\n    plot_metric(m, "run", ax)\nplt.tight_layout()'))
        else:
            cells.append(_code(f'for m in [{keys}]:\n'
                               '    fig, axes = plt.subplots(1, 3, figsize=(15, 3.5), sharey=True)\n'
                               '    for ax, split in zip(axes, ["val", "test", "unseen"]):\n'
                               '        plot_metric(m, split, ax)\n'
                               '    plt.tight_layout()'))
    cells.append(_md('## Fine-tuned vs pretrained\n\nEach fine-tuned model against the pretrained weights it '
                     'started from, on the same splits. `delta` is fine-tuned minus pretrained; for bounce error '
                     'and train time, lower is better.'))
    cells.extend(note('models'))
    cells.append(_code('scored = models.dropna(subset=["metric"])\n'
                       'tuned = scored[(scored.kind == "finetuned") & scored.base_id.notna()]\n'
                       'base = scored[scored.kind == "pretrained"][["model_id", "split", "metric", "value"]]\n'
                       'bench = tuned.merge(base, left_on=["base_id", "split", "metric"], right_on=["model_id", "split", "metric"],\n'
                       '                    how="left", suffixes=("", "_pretrained"))\n'
                       'bench = bench.rename(columns={"value": "finetuned", "value_pretrained": "pretrained"})\n'
                       'bench["delta"] = bench.finetuned - bench.pretrained\n'
                       'bench[["model", "base", "split", "metric", "pretrained", "finetuned", "delta"]]'))
    cells.append(_code('def plot_benchmark(metric, split="unseen"):\n'
                       '    d = bench[(bench.metric == metric) & (bench.split == split)]\n'
                       '    if d.empty:\n'
                       '        print(f"No benchmark rows for {metric} on {split}")\n'
                       '        return\n'
                       '    ax = d.set_index("model")[["pretrained", "finetuned"]].plot.bar(figsize=(7, 3.5), rot=0)\n'
                       '    if metric in TARGETS:\n'
                       '        ax.axhline(TARGETS[metric][0], ls="--", c="tab:red", lw=1)\n'
                       '    ax.set_title(f"{LABELS.get(metric, metric)} · {split}")\n'
                       '    ax.grid(alpha=.3, axis="y")\n\n'
                       'for m in ["ball_f1", "player_map50", "bounce_err_cm"]:\n'
                       '    plot_benchmark(m)'))
    nb = {
        'cells': cells,
        'metadata': {'kernelspec': {'display_name': 'Python 3', 'language': 'python', 'name': 'python3'},
                     'language_info': {'name': 'python'}},
        'nbformat': 4, 'nbformat_minor': 5,
    }
    return json.dumps(nb, indent=1)
