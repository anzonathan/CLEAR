"""Post-analysis replay and per-person stats.

A *run* is one analysed range of one camera: a whole end (``end_a`` / ``end_b``) or a
trimmed segment (``seg-<id>``). Each run folder holds ``tracks.csv`` (per-frame ball and
player court positions), ``bounces.json``, ``strokes.json`` and ``summary.json``; frame
numbers are source-video frames, so frame N is the video at N / fps.

The tracker labels players by court half: slot 1 (P1) is whoever is on the near half
(court y > net), slot 2 (P2) the far half. Both phones film the whole court from the
side, and players change ends, so a slot is not a person. ``player_map`` records who
was in each slot from a given frame on (a new span whenever players switch ends); stats
are then split by person.

Stats come from one camera only (both cameras see the same play, so adding them would
double count): the end chosen in ``player_map['stats_end']``, else the assigned end with
the best ball coverage. Within that end a full-recording run is used if assigned,
otherwise all its assigned segments together.
"""

import csv
import json
import logging
import re
from pathlib import Path

from django.utils import timezone

from . import services
from .services import END_LABEL, GameError

log = logging.getLogger(__name__)

RUN_KEY_RE = re.compile(r'^(end_a|end_b|seg-[A-Za-z0-9_-]{1,32})$')
MAX_SPANS = 200
COURT_W, COURT_L = 10.97, 23.77
CACHE_NAME = 'replay.json'
CACHE_VERSION = 2


# ------------------------------------------------------------------ runs
def _run_entry(key, label, end, folder, report):
    seg = report.get('segment') or {}
    bt = report.get('ball_tracking') or {}
    return {
        'key': key,
        'label': label,
        'end': end,
        'dir': folder,
        'fps': float(report.get('fps') or 30.0),
        'start_frame': int(seg.get('start_frame') or 0),
        'end_frame': seg.get('end_frame'),
        'coverage_pct': bt.get('coverage_pct'),
        'calibrated': bool(report.get('calibrated')),
    }


def runs_for(game):
    """Analysed runs with a tracks file, full ends first."""
    analysis = game.analysis or {}
    out = []
    root = services.analysis_dir(game)
    for end, report in (analysis.get('cameras') or {}).items():
        if end not in END_LABEL or not report or report.get('error') or not report.get('camera_id'):
            continue
        folder = root / report['camera_id']
        if (folder / 'tracks.csv').exists():
            out.append(_run_entry(end, f'{END_LABEL[end]} · full recording', end, folder, report))
    segs = {s['id']: s for s in (game.segments or [])}
    for sid, report in (analysis.get('segments') or {}).items():
        seg = segs.get(sid)
        if not seg or not report or report.get('error'):
            continue
        folder = services.segment_dir(game, seg)
        if (folder / 'tracks.csv').exists():
            out.append(_run_entry(f'seg-{sid}', f'{END_LABEL[seg["end"]]} · {seg["label"]}', seg['end'], folder, report))
    return out


def get_run(game, key):
    if not RUN_KEY_RE.fullmatch(key or ''):
        raise GameError('Unknown run.', status=404)
    for run in runs_for(game):
        if run['key'] == key:
            return run
    raise GameError('That run has not been analysed.', status=404)


def public_run(run, game):
    spans = ((game.player_map or {}).get('runs') or {}).get(run['key'], {}).get('spans') or []
    return {k: v for k, v in run.items() if k != 'dir'} | {'assigned': bool(spans)}


# ------------------------------------------------------------------ replay data
def _num(v, nd=2):
    if v in (None, ''):
        return None
    try:
        return round(float(v), nd)
    except ValueError:
        return None


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return default


def replay_data(run):
    """Columnar per-frame tracks plus events, cached next to the run's files."""
    folder = Path(run['dir'])
    tracks = folder / 'tracks.csv'
    cache = folder / CACHE_NAME
    sources = [tracks, folder / 'bounces.json', folder / 'strokes.json', folder / 'summary.json', folder / 'serves.json']
    newest = max(p.stat().st_mtime for p in sources if p.exists())
    if cache.exists() and cache.stat().st_mtime >= newest:
        data = _read_json(cache, None)
        if data and data.get('version') == CACHE_VERSION:
            return data

    cols = {k: [] for k in ('frame', 'bx', 'by', 'bs', 'bv', 'p1x', 'p1y', 'p2x', 'p2y')}
    states = {}
    with tracks.open(newline='') as fh:
        for row in csv.DictReader(fh):
            cols['frame'].append(int(row['frame_idx']))
            st = row.get('ball_state') or 'none'
            cols['bs'].append(states.setdefault(st, len(states)))
            cols['bx'].append(_num(row.get('ball_x_m')))
            cols['by'].append(_num(row.get('ball_y_m')))
            cols['bv'].append(_num(row.get('ball_speed_kmh'), 1))
            cols['p1x'].append(_num(row.get('p1_x_m')))
            cols['p1y'].append(_num(row.get('p1_y_m')))
            cols['p2x'].append(_num(row.get('p2_x_m')))
            cols['p2y'].append(_num(row.get('p2_y_m')))

    summary = _read_json(folder / 'summary.json', {})
    bounces = [
        {
            'frame': int(b['frame_idx']), 'x': _num(b.get('x_m')), 'y': _num(b.get('y_m')),
            'call': b.get('call'), 'margin_cm': _num(b.get('signed_margin_cm'), 1),
            'doubt': bool(b.get('in_doubt_zone')), 'speed_kmh': _num(b.get('speed_kmh'), 1),
            'half': b.get('court_half'), 'line': b.get('closest_line'),
        }
        for b in _read_json(folder / 'bounces.json', [])
        if b.get('frame_idx') is not None
    ]
    strokes = [
        {
            'frame': int(s['frame']), 'slot': int(s['player_id']), 'stroke': s.get('stroke'),
            'two_handed': bool(s.get('two_handed')),
            'x': _num((s.get('court_xy_m') or [None, None])[0]), 'y': _num((s.get('court_xy_m') or [None, None])[1]),
            'confidence': _num(s.get('confidence')),
        }
        for s in _read_json(folder / 'strokes.json', [])
        if s.get('frame') is not None and s.get('player_id') in (1, 2)
    ]
    serves = [
        {
            'frame': int(s['frame']), 'slot': int(s['slot']), 'number': int(s.get('serve_number') or 1),
            'side': s.get('side'), 'status': s.get('status'), 'reason': s.get('reason'),
            'box': s.get('target_box'), 'bounce_frame': s.get('bounce_frame'),
            'bx': _num((s.get('bounce_xy_m') or [None, None])[0]), 'by': _num((s.get('bounce_xy_m') or [None, None])[1]),
            'margin_cm': _num(s.get('margin_cm'), 1), 'speed_kmh': _num(s.get('speed_kmh'), 1),
            'double_fault': bool(s.get('double_fault')),
            'since_point_end_s': _num(s.get('since_point_end_s'), 1),
            'since_first_serve_s': _num(s.get('since_first_serve_s'), 1),
            'over_clock': bool(s.get('over_shot_clock')),
        }
        for s in (_read_json(folder / 'serves.json', {}) or {}).get('serves', [])
        if s.get('frame') is not None and s.get('slot') in (1, 2)
    ]
    points = [
        {'frame': int(e['frame_idx']), 'winner_slot': e.get('winner_id'), 'reason': e.get('reason'), 'score': e.get('score_after')}
        for e in ((summary.get('score') or {}).get('events') or [])
        if e.get('frame_idx') is not None
    ]
    data = {
        'version': CACHE_VERSION,
        'fps': float(summary.get('fps') or run['fps']),
        'court_mode': summary.get('court_mode', 'singles'),
        'ball_states': {v: k for k, v in states.items()},
        'tracks': cols,
        'bounces': bounces,
        'strokes': strokes,
        'serves': serves,
        'points': points,
    }
    try:
        cache.write_text(json.dumps(data, separators=(',', ':')))
    except OSError:
        log.warning('Could not cache replay data in %s', folder)
    return data


# ------------------------------------------------------------------ who is who
def _player_ids(game):
    return {game.connection.user_a_id, game.connection.user_b_id}


def clean_spans(game, run, raw):
    """``[{from_frame, p1, p2}]`` -> sorted, validated; the first span starts at the run start."""
    if not isinstance(raw, list) or not raw:
        raise GameError('Say who is P1 and P2 for at least the start of the run.')
    if len(raw) > MAX_SPANS:
        raise GameError(f'At most {MAX_SPANS} end changes per run.')
    ids = _player_ids(game)
    out = []
    for i, s in enumerate(raw):
        try:
            frame = int(s['from_frame'])
            p1, p2 = str(s['p1']), str(s['p2'])
        except (KeyError, TypeError, ValueError):
            raise GameError(f'Span {i + 1} needs from_frame, p1 and p2.')
        if {p1, p2} != {str(x) for x in ids}:
            raise GameError('P1 and P2 must be the two players of this game, one each.')
        out.append({'from_frame': max(frame, run['start_frame']), 'p1': p1, 'p2': p2})
    out.sort(key=lambda s: s['from_frame'])
    out[0]['from_frame'] = run['start_frame']
    dedup = []
    for s in out:
        if dedup and s['from_frame'] == dedup[-1]['from_frame']:
            dedup[-1] = s  # last one wins at the same frame
        elif not dedup or (s['p1'], s['p2']) != (dedup[-1]['p1'], dedup[-1]['p2']):
            dedup.append(s)
    return dedup


def save_assignment(game, key, raw_spans, user, stats_end=None):
    run = get_run(game, key)
    spans = clean_spans(game, run, raw_spans)
    pm = dict(game.player_map or {})
    runs = dict(pm.get('runs') or {})
    runs[key] = {'spans': spans, 'updated_by': user.name or user.email, 'updated_at': timezone.now().isoformat()}
    pm['runs'] = runs
    if stats_end in END_LABEL:
        pm['stats_end'] = stats_end
    game.player_map = pm
    game.player_stats = compute_stats(game)
    game.save(update_fields=['player_map', 'player_stats', 'updated_at'])
    return game


def clear_assignment(game, key):
    pm = dict(game.player_map or {})
    runs = dict(pm.get('runs') or {})
    runs.pop(key, None)
    pm['runs'] = runs
    game.player_map = pm
    game.player_stats = compute_stats(game)
    game.save(update_fields=['player_map', 'player_stats', 'updated_at'])
    return game


def _person_at(spans, frame, slot):
    who = None
    for s in spans:
        if s['from_frame'] <= frame:
            who = s['p1'] if slot == 1 else s['p2']
        else:
            break
    return who


# ------------------------------------------------------------------ stats
def _stats_runs(game):
    """(end, [runs]) to compute stats from, or (None, [])."""
    assigned = ((game.player_map or {}).get('runs') or {})
    runs = [r for r in runs_for(game) if (assigned.get(r['key']) or {}).get('spans')]
    if not runs:
        return None, []
    by_end = {}
    for r in runs:
        by_end.setdefault(r['end'], []).append(r)
    end = (game.player_map or {}).get('stats_end')
    if end not in by_end:
        end = max(by_end, key=lambda e: max((r['coverage_pct'] or 0) for r in by_end[e]))
    chosen = by_end[end]
    full = [r for r in chosen if r['key'] == end]
    return end, (full or chosen)


def _mirror(x, y):
    """Show everyone from the near half so a heatmap reads the same after a change of ends."""
    return COURT_W - x, COURT_L - y


def compute_stats(game):
    """Per-person stats for the game, or None when nobody has said who is who."""
    try:
        end, runs = _stats_runs(game)
    except GameError:
        return None
    if not runs:
        return None
    from src.track.player_tracker import movement_stats

    users = {str(u.id): u for u in (game.connection.user_a, game.connection.user_b) if u}
    acc = {
        uid: {'frames': [], 'xy': [], 'shots': [], 'out': 0, 'in': 0, 'doubt': 0,
              'strokes': {'forehand': 0, 'backhand': 0, 'overhead': 0, 'two_handed_backhand': 0},
              'won': 0,
              'serve': {'first': 0, 'first_in': 0, 'second': 0, 'second_in': 0, 'double_faults': 0,
                        'uncertain': 0, 'deuce': 0, 'ad': 0, 'gaps': [], 'over_clock': 0, 'speeds': []}}
        for uid in users
    }
    total_points = 0
    fps = 30.0
    spans_by_run = (game.player_map or {}).get('runs') or {}
    for run in runs:
        spans = spans_by_run[run['key']]['spans']
        data = replay_data(run)
        fps = data['fps']
        t = data['tracks']
        for i, f in enumerate(t['frame']):
            for slot, (kx, ky) in ((1, ('p1x', 'p1y')), (2, ('p2x', 'p2y'))):
                x, y = t[kx][i], t[ky][i]
                if x is None or y is None:
                    continue
                uid = _person_at(spans, f, slot)
                if uid in acc:
                    if slot == 2:
                        x, y = _mirror(x, y)
                    acc[uid]['frames'].append(f)
                    acc[uid]['xy'].append((x, y))
        for b in data['bounces']:
            # A bounce on one half was hit by the player on the other half.
            hitter_slot = 2 if b['half'] == 'near' else 1 if b['half'] == 'far' else None
            uid = _person_at(spans, b['frame'], hitter_slot) if hitter_slot else None
            if uid not in acc:
                continue
            a = acc[uid]
            a['in' if b['call'] == 'IN' else 'out'] += 1
            a['doubt'] += int(b['doubt'])
            if b['speed_kmh'] is not None:
                a['shots'].append(b['speed_kmh'])
        for s in data['strokes']:
            uid = _person_at(spans, s['frame'], s['slot'])
            if uid in acc and s['stroke'] in acc[uid]['strokes']:
                acc[uid]['strokes'][s['stroke']] += 1
                if s['stroke'] == 'backhand' and s['two_handed']:
                    acc[uid]['strokes']['two_handed_backhand'] += 1
        for sv in data.get('serves', []):
            uid = _person_at(spans, sv['frame'], sv['slot'])
            if uid not in acc:
                continue
            a = acc[uid]['serve']
            if sv['side'] in ('deuce', 'ad'):
                a[sv['side']] += 1
            if sv['status'] == 'uncertain':
                a['uncertain'] += 1
            elif sv['number'] == 2:
                a['second'] += 1
                a['second_in'] += int(sv['status'] in ('in', 'let'))
            else:
                a['first'] += 1
                a['first_in'] += int(sv['status'] in ('in', 'let'))
            a['double_faults'] += int(sv['double_fault'])
            if sv['since_point_end_s'] is not None:
                a['gaps'].append(sv['since_point_end_s'])
            a['over_clock'] += int(sv['over_clock'])
            if sv['status'] == 'in' and sv['speed_kmh']:
                a['speeds'].append(sv['speed_kmh'])
        for p in data['points']:
            total_points += 1
            uid = _person_at(spans, p['frame'], p['winner_slot'])
            if uid in acc:
                acc[uid]['won'] += 1

    players = {}
    for uid, a in acc.items():
        mv = movement_stats(a['frames'], a['xy'], fps)
        mv.pop('stamina_windows', None)
        hit = a['in'] + a['out']
        speeds = a['shots']
        players[uid] = {
            'name': users[uid].name,
            'tracked_s': round(len(a['frames']) / fps, 1),
            'movement': mv,
            'shots': {
                'landed': hit,
                'in': a['in'],
                'out': a['out'],
                'close_calls': a['doubt'],
                'in_pct': round(100.0 * a['in'] / hit, 1) if hit else None,
                'avg_speed_kmh': round(sum(speeds) / len(speeds), 1) if speeds else None,
                'max_speed_kmh': round(max(speeds), 1) if speeds else None,
            },
            'strokes': {**a['strokes'], 'total': sum(v for k, v in a['strokes'].items() if k != 'two_handed_backhand')},
            'points': {'won': a['won'], 'played': total_points},
            'serve': _serve_stats(a['serve']),
        }
    return {
        'end': end,
        'end_label': END_LABEL[end],
        'runs': [r['key'] for r in runs],
        'run_labels': [r['label'] for r in runs],
        'computed_at': timezone.now().isoformat(),
        'players': players,
    }


def _serve_stats(a):
    pct = lambda n, d: round(100.0 * n / d, 1) if d else None  # noqa: E731
    gaps = a['gaps']
    return {
        'judged': a['first'] + a['second'],
        'first': a['first'], 'first_in': a['first_in'], 'first_in_pct': pct(a['first_in'], a['first']),
        'second': a['second'], 'second_in': a['second_in'], 'second_in_pct': pct(a['second_in'], a['second']),
        'double_faults': a['double_faults'], 'uncertain': a['uncertain'],
        'deuce': a['deuce'], 'ad': a['ad'],
        'avg_between_points_s': round(sum(gaps) / len(gaps), 1) if gaps else None,
        'over_shot_clock': a['over_clock'],
        'fastest_in_kmh': max(a['speeds']) if a['speeds'] else None,
    }


def refresh_stats(game):
    """Recompute after a new analysis; never fails the caller."""
    try:
        game.player_stats = compute_stats(game)
        game.save(update_fields=['player_stats'])
    except Exception:
        log.exception('Could not refresh player stats for game %s', game.id)


def profile_summary(user):
    """Totals across the user's games with stats, newest first."""
    from django.db.models import Q

    from .models import Game

    games = Game.objects.filter(
        Q(connection__user_a=user) | Q(connection__user_b=user), player_stats__isnull=False
    ).select_related('connection__user_a', 'connection__user_b').order_by('-scheduled_at')
    uid = str(user.id)
    rows = []
    tot = {'games': 0, 'distance_m': 0.0, 'sprints': 0, 'in': 0, 'out': 0, 'won': 0, 'played': 0,
           'strokes': 0, 'peak_speed_kmh': 0.0, 'max_shot_kmh': 0.0, 'tracked_s': 0.0}
    for g in games:
        me = ((g.player_stats or {}).get('players') or {}).get(uid)
        if not me:
            continue
        other = next((u for u in (g.connection.user_a, g.connection.user_b) if u and str(u.id) != uid), None)
        mv, sh = me['movement'], me['shots']
        rows.append({
            'game_id': g.id, 'title': g.title, 'opponent': other.name if other else None,
            'scheduled_at': g.scheduled_at.isoformat(), 'end_label': g.player_stats.get('end_label'),
            'distance_m': mv['smoothed_distance_m'], 'peak_speed_kmh': mv['peak_speed_kmh'],
            'sprints': mv['sprint_count'], 'in': sh['in'], 'out': sh['out'], 'in_pct': sh['in_pct'],
            'max_shot_kmh': sh['max_speed_kmh'], 'won': me['points']['won'], 'played': me['points']['played'],
            'strokes': me['strokes']['total'],
        })
        tot['games'] += 1
        tot['distance_m'] += mv['smoothed_distance_m']
        tot['sprints'] += mv['sprint_count']
        tot['in'] += sh['in']
        tot['out'] += sh['out']
        tot['won'] += me['points']['won']
        tot['played'] += me['points']['played']
        tot['strokes'] += me['strokes']['total']
        tot['tracked_s'] += me['tracked_s']
        tot['peak_speed_kmh'] = max(tot['peak_speed_kmh'], mv['peak_speed_kmh'] or 0)
        tot['max_shot_kmh'] = max(tot['max_shot_kmh'], sh['max_speed_kmh'] or 0)
    landed = tot['in'] + tot['out']
    tot['in_pct'] = round(100.0 * tot['in'] / landed, 1) if landed else None
    tot['distance_m'] = round(tot['distance_m'], 1)
    tot['tracked_s'] = round(tot['tracked_s'], 1)
    return {'totals': tot, 'games': rows}
