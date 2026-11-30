"""What the volume sweep measures: data choices, splits, fractions, metrics and their targets.

The frontend reads all of this from ``GET /api/dev/sweep/meta/``, so this module is the one
place to add a metric or change a target. Targets come from the README, section 8.
"""

SOURCES = [
    ('ucu', 'UCU clay video'),
    ('tracknet', 'TrackNet'),
    ('roboflow', 'Roboflow'),
]

# Suggested capture qualities. Capture is free text, so imported clips can carry other
# values (for example "1080p30"); the page offers every value it sees.
CAPTURES = [
    ('1080p60', '1080p60'),
    ('720p30', '720p30'),
    ('stream', 'Live stream'),
    ('public', 'Public / mixed'),
]

HOLDERS = [
    ('v1', 'v1 holder'),
    ('v2', 'v2 holder'),
    ('none', 'No holder / n.a.'),
]

# 'unassigned' batches never enter a pool or an evaluation split. Imported clips start there.
SPLITS = [
    ('unassigned', 'unassigned'),
    ('train', 'train'),
    ('val', 'val'),
    ('test', 'test'),
    ('unseen', 'unseen test'),
]
EVAL_SPLITS = ['val', 'test', 'unseen']
# Per-run numbers that do not depend on a split (train time, speed, size).
RUN_SPLIT = 'run'
RESULT_SPLITS = EVAL_SPLITS + [RUN_SPLIT]

FRACTIONS = [10, 25, 50, 75, 100]

# dir: 'min' = the value must be at least the target, 'max' = at most.
# aliases: keys other tools write for the same number (scripts/evaluate.py,
# scripts/eval_players_mot.py), accepted when results are imported.
METRICS = [
    {'key': 'ball_f1', 'group': 'ball', 'label': 'Ball F1 @5px', 'max': 1, 'target': 0.80, 'dir': 'min',
     'aliases': ['ball_f1_5px']},
    {'key': 'ball_p', 'group': 'ball', 'label': 'Ball precision', 'max': 1, 'aliases': ['ball_precision']},
    {'key': 'ball_r', 'group': 'ball', 'label': 'Ball recall', 'max': 1, 'aliases': ['ball_recall']},
    {'key': 'ball_map50', 'group': 'ball', 'label': 'Ball mAP50', 'max': 1, 'aliases': []},
    {'key': 'player_map50', 'group': 'player', 'label': 'Player mAP50', 'max': 1, 'aliases': []},
    {'key': 'mota', 'group': 'player', 'label': 'MOTA', 'max': 1, 'aliases': []},
    {'key': 'idf1', 'group': 'player', 'label': 'IDF1', 'max': 1, 'aliases': []},
    {'key': 'bounce_err_cm', 'group': 'bounce', 'label': 'Median bounce error', 'unit': 'cm',
     'target': 15, 'dir': 'max', 'aliases': ['median_bounce_error_cm']},
    {'key': 'call_agree_pct', 'group': 'bounce', 'label': 'IN/OUT agreement', 'unit': '%', 'max': 100,
     'target': 80, 'dir': 'min', 'aliases': ['call_agreement_pct']},
    {'key': 'doubt_flag_pct', 'group': 'bounce', 'label': 'Doubt-zone calls flagged', 'unit': '%', 'max': 100,
     'target': 100, 'dir': 'min', 'aliases': []},
    {'key': 'train_min', 'group': 'cost', 'label': 'Train time', 'unit': 'min', 'aliases': []},
    {'key': 'fps', 'group': 'cost', 'label': 'Inference FPS', 'unit': 'fps', 'aliases': ['processing_fps']},
    {'key': 'size_mb', 'group': 'cost', 'label': 'Model size', 'unit': 'MB', 'aliases': []},
]
METRIC_KEYS = {m['key'] for m in METRICS}
COST_KEYS = {m['key'] for m in METRICS if m['group'] == 'cost'}
ALIASES = {a: m['key'] for m in METRICS for a in m['aliases']}

GROUPS = [
    {'group': 'ball', 'title': 'Ball detection', 'charts': ['ball_f1', 'ball_map50'],
     'lead': 'Does more data, or better capture, lift ball F1 past 0.80 on the unseen split? '
             'Small, fast balls on clay are the hardest target, so this is the main curve.'},
    {'group': 'player', 'title': 'Player detection and tracking', 'charts': ['player_map50', 'idf1'],
     'lead': 'Players are large and easy to see, so expect these curves to flatten early. '
             'A flat curve here means extra data should go to the ball.'},
    {'group': 'bounce', 'title': 'Bounce and line call', 'charts': ['bounce_err_cm', 'call_agree_pct'],
     'lead': 'Line calls depend on the ball track and on calibration. Compare bounce error with '
             'ball F1 to see whether detection limits the call.'},
    {'group': 'cost', 'title': 'Speed and cost', 'charts': ['train_min', 'fps'],
     'lead': 'Training time grows with volume. Inference FPS and model size depend on the model, '
             'so they show whether the Live mode budget still holds.'},
]

# Comment boxes on the page, one per cell.
NOTE_KEYS = ['requirements', 'registry', 'selection', 'results'] + [g['group'] for g in GROUPS] + ['models']


def meta():
    """Everything the sweep page needs to draw its pickers, grid and charts."""
    pairs = lambda rows: [{'value': v, 'label': t} for v, t in rows]  # noqa: E731
    return {
        'sources': pairs(SOURCES),
        'captures': pairs(CAPTURES),
        'holders': pairs(HOLDERS),
        'splits': pairs(SPLITS),
        'eval_splits': EVAL_SPLITS,
        'fractions': FRACTIONS,
        'metrics': [{k: v for k, v in m.items() if k != 'aliases'} for m in METRICS],
        'groups': GROUPS,
        'note_keys': NOTE_KEYS,
    }


def passes(metric_key, value):
    """True / False against the metric's target, None when it has no target or no value."""
    m = next((x for x in METRICS if x['key'] == metric_key), None)
    if m is None or value is None or m.get('target') is None:
        return None
    return value >= m['target'] if m['dir'] == 'min' else value <= m['target']
