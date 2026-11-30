"""Post-analysis of a saved dataset: re-run movement and stroke analysis on an export with new settings.

Reads the export ZIP directly (``src.reanalysis``), so the analysis uses exactly the
exported data, even if the games were re-analysed later. No video is decoded: movement
comes from tracks.csv and strokes from pose_keypoints.npz, so a run takes seconds.
"""

import json
import logging
import threading

from django.db import close_old_connections
from django.utils import timezone

from . import datasets
from .models import DatasetAnalysis
from .services import GameError

log = logging.getLogger(__name__)

_active: set[str] = set()
_active_lock = threading.Lock()


def _zip(export):
    if export.status != 'done':
        raise GameError('This export has not finished building.')
    path = datasets.export_path(export)
    if not path.exists():
        raise GameError('The export file is missing on the server. Build the export again.', status=404)
    return path


def result_path(analysis):
    return datasets.exports_dir() / f'{analysis.export_id}_analyses' / f'{analysis.id}.json'


def export_runs(export):
    """Runs available in an export, for picking a dataset."""
    from src.reanalysis import describe_run, list_runs

    return [describe_run(r) for r in list_runs(_zip(export))]


def settings_schema():
    from src.reanalysis import settings_schema as schema

    return schema()


def create_analysis(user, export, run_ids=None, settings=None, name=''):
    from src.reanalysis import SettingsError, clean_settings, list_runs, select

    try:
        clean = clean_settings(settings)
    except SettingsError as exc:
        raise GameError(str(exc)) from None
    runs = list_runs(_zip(export))
    if run_ids is not None:
        if not isinstance(run_ids, list) or not run_ids:
            raise GameError('Pick at least one run.')
        try:
            runs = select(runs, [str(r) for r in run_ids])
        except KeyError as exc:
            raise GameError(str(exc).strip("'")) from None
    if not runs:
        raise GameError('This export has no analysed runs. Export with "Analysis" ticked.')
    if not any(r.has('tracks.csv') or r.has('pose_keypoints.npz') for r in runs):
        raise GameError('None of these runs have tracks or pose data to re-analyse.')
    analysis = DatasetAnalysis.objects.create(
        export=export, created_by=user, run_ids=[r.run_id for r in runs], settings=clean,
        name=(name or '').strip()[:120] or f'{len(runs)} run(s) · {timezone.now():%d %b %H:%M}',
    )
    with _active_lock:
        _active.add(analysis.id)
    threading.Thread(target=_run, args=(analysis.id,), daemon=True).start()
    return analysis


def _set(aid, **fields):
    DatasetAnalysis.objects.filter(id=aid).update(**fields)


def _run(aid):
    close_old_connections()
    try:
        from src.reanalysis import analyse_dataset, list_runs, select

        a = DatasetAnalysis.objects.select_related('export').get(id=aid)
        _set(aid, status='running', progress='Reading export')
        runs = select(list_runs(_zip(a.export)), a.run_ids)
        full = analyse_dataset(runs, a.settings, progress=lambda m: _set(aid, progress=m[:200]))
        out = result_path(a)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(full, indent=2, default=str), encoding='utf-8')
        for r in full['runs']:  # keep the DB row small: per-stroke lists stay in the file
            for k in ('default', 'new'):
                if k in r:
                    r[k]['strokes'].pop('list', None)
        _set(aid, status='done', progress='', result=full, finished_at=timezone.now())
    except Exception as exc:
        log.exception('Dataset analysis %s failed', aid)
        _set(aid, status='failed', error=str(exc)[:2000], progress='', finished_at=timezone.now())
    finally:
        with _active_lock:
            _active.discard(aid)
        close_old_connections()


def reap_orphans():
    with _active_lock:
        active = set(_active)
    DatasetAnalysis.objects.filter(status__in=['queued', 'running']).exclude(id__in=active).update(
        status='failed', error='The server restarted while this analysis was running. Run it again.',
        progress='', finished_at=timezone.now(),
    )


def delete_analysis(analysis):
    if analysis.status in ('queued', 'running'):
        raise GameError('This analysis is still running.', status=409)
    try:
        result_path(analysis).unlink(missing_ok=True)
    except GameError:
        pass
    analysis.delete()
