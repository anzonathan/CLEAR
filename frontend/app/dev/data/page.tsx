'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { toast } from 'sonner';
import {
  analyzeClips,
  createAnnotationJobs,
  createDatasetExport,
  datasetDownloadUrl,
  deleteDatasetExport,
  getDatasetDefaults,
  getDatasetExports,
  getLibraryStages,
  AnnotationOptions,
  ChecklistStepName,
  DatasetExport,
  DatasetOptions,
  LibraryClip,
  LibraryStages,
} from '@/lib/api';
import { formatWhen } from '@/lib/game-format';
import ExportLinks from '@/components/ExportLinks';
import StageCell from '@/components/StageCell';

/** Stage columns in the order the work happens: calibrate, analyse, then label. */
const COLUMNS: { key: ChecklistStepName; label: string }[] = [
  { key: 'calibrated', label: 'Calibrated' },
  { key: 'analysed', label: 'Analysed' },
  { key: 'boxes', label: 'Player boxes' },
  { key: 'strokes', label: 'Strokes' },
];

const ANNOTATION_DEFAULTS: AnnotationOptions = { step: 2, max_frames: 600, prelabel: true };

function fmtDur(s: number) {
  const m = Math.floor(s / 60);
  const sec = Math.round(s % 60);
  return m ? `${m}m ${String(sec).padStart(2, '0')}s` : `${sec}s`;
}

function fmtClock(s: number) {
  const m = Math.floor(s / 60);
  return `${m}:${(s - m * 60).toFixed(1).padStart(4, '0')}`;
}

function fmtBytes(n: number) {
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)} GB`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(n / 1e3))} KB`;
}

const pairName = (c: LibraryClip) => c.players.map((p) => p ?? '?').join(' vs ');
const doneCount = (c: LibraryClip) => COLUMNS.filter((col) => c.steps[col.key].state === 'done').length;

export default function DataPrepPage() {
  const [stages, setStages] = useState<LibraryStages | null>(null);
  const [exports, setExports] = useState<DatasetExport[]>([]);
  const [options, setOptions] = useState<DatasetOptions | null>(null);
  const [classes, setClasses] = useState<string[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [query, setQuery] = useState('');
  const [segmentsOnly, setSegmentsOnly] = useState(false);
  const [readyOnly, setReadyOnly] = useState(false);
  const [name, setName] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [sharing, setSharing] = useState<string | null>(null);

  const loadStages = useCallback(
    () =>
      getLibraryStages()
        .then(setStages)
        .catch((err) => toast.error('Could not load recordings', { description: err.message })),
    []
  );
  const loadExports = useCallback(
    () => getDatasetExports().then(setExports).catch(() => undefined),
    []
  );

  useEffect(() => {
    Promise.all([
      loadStages(),
      loadExports(),
      getDatasetDefaults()
        .then((d) => {
          setOptions(d.options);
          setClasses(d.classes);
        })
        .catch((err) => toast.error('Could not load export settings', { description: err.message })),
    ]).finally(() => setLoading(false));
  }, [loadStages, loadExports]);

  const clips = useMemo(() => stages?.clips ?? [], [stages]);

  // Poll while an export builds, or analysis / frame extraction runs.
  const exporting = exports.some((e) => e.status === 'queued' || e.status === 'running');
  const working = clips.some((c) => Object.values(c.steps).some((s) => s.state === 'running'));
  useEffect(() => {
    if (!exporting && !working) return;
    const t = window.setInterval(() => {
      if (exporting) loadExports();
      if (working) loadStages();
    }, 3000);
    return () => window.clearInterval(t);
  }, [exporting, working, loadExports, loadStages]);

  const visible = useMemo(() => {
    const q = query.trim().toLowerCase();
    return clips.filter(
      (c) =>
        (!segmentsOnly || c.kind === 'segment') &&
        (!readyOnly || c.ready) &&
        (!q || `${pairName(c)} ${c.game_title} ${c.game_id} ${c.label}`.toLowerCase().includes(q))
    );
  }, [clips, query, segmentsOnly, readyOnly]);

  const groups = useMemo(() => {
    const out: { gameId: string; rows: LibraryClip[] }[] = [];
    for (const c of visible) {
      const last = out[out.length - 1];
      if (last && last.gameId === c.game_id) last.rows.push(c);
      else out.push({ gameId: c.game_id, rows: [c] });
    }
    return out;
  }, [visible]);

  const byKey = useMemo(() => new Map(clips.map((c) => [c.key, c])), [clips]);
  const chosen = Array.from(selected).map((k) => byKey.get(k)).filter((c): c is LibraryClip => !!c);
  const refs = chosen.map((c) => c.ref);
  const segSeconds = chosen.reduce((s, c) => s + (c.kind === 'segment' ? c.duration_s ?? 0 : 0), 0);
  const fullCount = chosen.filter((c) => c.kind === 'full').length;
  const estFrames = options ? Math.round(segSeconds * options.frames_fps) : 0;
  const chosenNoJob = chosen.filter((c) => c.steps.boxes.state === 'missing' && !c.steps.boxes.job_id);
  const chosenNotReady = chosen.filter((c) => !c.ready).length;
  const readyVisible = visible.filter((c) => c.ready);

  const toggle = (keys: string[], on: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev);
      keys.forEach((k) => (on ? next.add(k) : next.delete(k)));
      return next;
    });

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      await loadStages();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'That did not work');
    } finally {
      setBusy(false);
    }
  };

  const analyse = (rows: LibraryClip[]) =>
    run(async () => {
      const res = await analyzeClips(rows.map((c) => c.ref));
      if (res.started.length) toast.success(`Analysing ${res.started.length} game(s)`, { description: 'Each game runs in the background.' });
      Object.entries(res.errors).forEach(([gid, msg]) => {
        const c = rows.find((r) => r.game_id === gid);
        toast.error(`${c ? c.game_title || pairName(c) : gid}: ${msg}`);
      });
    });

  const createJobs = (rows: LibraryClip[]) =>
    run(async () => {
      await createAnnotationJobs({ clips: rows.map((c) => c.ref) }, ANNOTATION_DEFAULTS);
      toast.success(`${rows.length} annotation job(s) are preparing frames`);
    });

  const handleExport = async () => {
    if (!options) return;
    setBusy(true);
    try {
      await createDatasetExport(refs, options, name.trim() || undefined);
      toast.success('Export started', { description: 'It builds in the background. Download it below when it is done.' });
      setName('');
      await loadExports();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not start the export');
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (e: DatasetExport) => {
    if (!window.confirm(`Delete "${e.name}" and its ZIP from the server?`)) return;
    try {
      await deleteDatasetExport(e.id);
      setExports((xs) => xs.filter((x) => x.id !== e.id));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not delete the export');
    }
  };

  const setOpt = (patch: Partial<DatasetOptions>) => setOptions((o) => (o ? { ...o, ...patch } : o));
  const nothingToExport = !options || (!options.raw && !options.overlay && options.frames_fps === 0 && !options.analysis);

  return (
    <>
      <div className="admin-topbar">
        <div>
          <h3>Data prep</h3>
          <p className="muted">
            Every recorded and uploaded clip with how far it has got: calibrated, analysed, boxes and swings labelled. Fix
            a gap from its cell, then tick the clips and export.
          </p>
        </div>
        <Link href="/dev/games/upload" className="btn btn-ghost">
          Upload recordings
        </Link>
      </div>

      {loading ? (
        <div className="loader" style={{ padding: '40px 0' }}>
          <i></i>
          <i></i>
          <i></i>
        </div>
      ) : (
        <div className="dp-layout dp-layout-table">
          <section className="panel dp-library" aria-labelledby="lib-h">
            <div className="section-heading">
              <h3 id="lib-h">Recordings</h3>
              <span className="muted dp-ready-count">
                {stages?.ready ?? 0} of {clips.length} clip{clips.length === 1 ? '' : 's'} ready to export
              </span>
            </div>
            <div className="dp-filters">
              <label className="input-shell dp-search">
                <span className="sr-only">Search clips</span>
                <input type="search" placeholder="Search players, title, clip or game id" value={query} onChange={(e) => setQuery(e.target.value)} />
              </label>
              <label className="dp-check">
                <input type="checkbox" checked={segmentsOnly} onChange={(e) => setSegmentsOnly(e.target.checked)} />
                Trimmed segments only
              </label>
              <label className="dp-check">
                <input type="checkbox" checked={readyOnly} onChange={(e) => setReadyOnly(e.target.checked)} />
                Ready to export only
              </label>
              <button
                type="button"
                className="btn btn-ghost dp-small"
                disabled={readyVisible.length === 0}
                onClick={() => toggle(readyVisible.map((c) => c.key), true)}
              >
                Select all ready ({readyVisible.length})
              </button>
              {selected.size > 0 && (
                <button type="button" className="btn btn-ghost dp-small" onClick={() => setSelected(new Set())}>
                  Clear selection
                </button>
              )}
            </div>

            {visible.length === 0 ? (
              <p className="muted list-empty">
                {clips.length
                  ? 'Nothing matches the filter.'
                  : 'No recordings yet. Finished games with a recording, and uploaded videos, show up here.'}
              </p>
            ) : (
              <div className="pa-table-wrap">
                <table className="ann-table cl-table dp-table">
                  <thead>
                    <tr>
                      <th scope="col">
                        <span className="sr-only">Select</span>
                      </th>
                      <th scope="col">Clip</th>
                      <th scope="col">Source</th>
                      {COLUMNS.map((c) => (
                        <th scope="col" key={c.key}>
                          {c.label}
                        </th>
                      ))}
                      <th scope="col">Ready</th>
                    </tr>
                  </thead>
                  {groups.map(({ gameId, rows }) => {
                    const g = rows[0];
                    const keys = rows.map((r) => r.key);
                    const n = keys.filter((k) => selected.has(k)).length;
                    return (
                      <tbody key={gameId}>
                        <tr className="dp-game-row">
                          <td>
                            <input
                              type="checkbox"
                              checked={n === keys.length}
                              ref={(el) => {
                                if (el) el.indeterminate = n > 0 && n < keys.length;
                              }}
                              onChange={(e) => toggle(keys, e.target.checked)}
                              aria-label={`Select all clips of ${g.game_title || pairName(g)}`}
                            />
                          </td>
                          <th scope="rowgroup" colSpan={COLUMNS.length + 3}>
                            <div className="dp-game-head">
                              <span>
                                <b>{g.game_title || pairName(g)}</b>
                                <span className="muted">
                                  {g.game_title ? `${pairName(g)} · ` : ''}
                                  {g.started_at ? formatWhen(g.started_at) : 'no date'} · {g.court_mode}
                                  {g.dev_mode ? ' · dev' : ''}
                                </span>
                              </span>
                              <Link href={`/dev/games/${gameId}`} className="btn btn-ghost dp-small">
                                Trim and open
                              </Link>
                            </div>
                          </th>
                        </tr>
                        {rows.map((c) => (
                          <tr key={c.key} className={selected.has(c.key) ? 'sel' : undefined}>
                            <td>
                              <input
                                type="checkbox"
                                checked={selected.has(c.key)}
                                onChange={(e) => toggle([c.key], e.target.checked)}
                                aria-label={`Select ${c.label}`}
                              />
                            </td>
                            <th scope="row">
                              <span className="cl-clip">
                                <b>{c.label}</b>
                                <span className="muted">
                                  {c.kind === 'segment'
                                    ? `${fmtClock(c.start_s)}–${fmtClock(c.end_s ?? c.start_s)}`
                                    : c.segments_on_end
                                    ? `${c.segments_on_end} segment${c.segments_on_end === 1 ? '' : 's'} trimmed`
                                    : 'Not trimmed'}
                                </span>
                              </span>
                            </th>
                            <td>
                              <div className="cl-cell">
                                <span className={`status-chip ${c.uploaded ? 'analysis-none' : 'status-completed'}`}>
                                  {c.uploaded ? 'Upload' : 'Live'}
                                </span>
                                <span className="muted cl-detail">
                                  {c.kind === 'segment' ? 'Segment' : 'Full'}
                                  {c.duration_s != null ? ` · ${fmtDur(c.duration_s)}` : ''}
                                </span>
                                {c.kind === 'full' && (
                                  <Link href={`/dev/games/${c.game_id}`} className="btn btn-ghost dp-small">
                                    Trim
                                  </Link>
                                )}
                              </div>
                            </td>
                            {COLUMNS.map((col) => (
                              <StageCell
                                key={col.key}
                                step={c.steps[col.key]}
                                name={col.key}
                                clip={c}
                                busy={busy}
                                onAnalyse={() => analyse([c])}
                                onCreateJob={() => createJobs([c])}
                              />
                            ))}
                            <td>
                              <span className={`status-chip ${c.ready ? 'analysis-done' : 'analysis-none'}`}>
                                {c.ready ? 'Ready' : `${doneCount(c)} of ${COLUMNS.length}`}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    );
                  })}
                </table>
              </div>
            )}
          </section>

          <div className="dp-side">
            <section className="panel dp-actions" aria-labelledby="sel-h">
              <div className="section-heading">
                <h3 id="sel-h">{selected.size ? `${selected.size} clip${selected.size === 1 ? '' : 's'} selected` : 'Nothing selected'}</h3>
              </div>
              <p className="muted">
                {selected.size
                  ? `${segSeconds ? fmtDur(segSeconds) + ' of segments' : 'No segments'}${fullCount ? ` + ${fullCount} full recording${fullCount === 1 ? '' : 's'}` : ''}.`
                  : 'Tick clips in the table. Trim new segments on a game page.'}
              </p>
              {chosenNotReady > 0 && (
                <p className="dp-note">
                  {chosenNotReady} selected clip{chosenNotReady === 1 ? ' is' : 's are'} not ready. They still export, with
                  what they have.
                </p>
              )}
              <button type="button" className="btn btn-ghost" disabled={busy || !selected.size} onClick={() => analyse(chosen)}>
                Analyse selected
              </button>
              <button type="button" className="btn btn-ghost" disabled={busy || chosenNoJob.length === 0} onClick={() => createJobs(chosenNoJob)}>
                Create {chosenNoJob.length || ''} annotation job{chosenNoJob.length === 1 ? '' : 's'}
              </button>
              <p className="muted dp-note">Analysis adds tracks, pose and the overlay. Annotation jobs extract frames for box and swing labels.</p>
            </section>

            {options && (
              <section className="panel dp-options" aria-labelledby="exp-h">
                <div className="section-heading">
                  <h3 id="exp-h">Export</h3>
                </div>
                <label className="dp-check">
                  <input type="checkbox" checked={options.raw} onChange={(e) => setOpt({ raw: e.target.checked })} />
                  Raw clips (H.264)
                </label>
                <label className="dp-check">
                  <input type="checkbox" checked={options.overlay} onChange={(e) => setOpt({ overlay: e.target.checked })} />
                  Overlay clips
                </label>
                <label className="dp-check">
                  <input type="checkbox" checked={options.analysis} onChange={(e) => setOpt({ analysis: e.target.checked })} />
                  Analysis data (tracks, bounces, faults)
                </label>
                <label className="field">
                  FRAMES FOR LABELLING (PER SECOND)
                  <div className="input-shell">
                    <input
                      type="number"
                      min={0}
                      max={30}
                      step={0.5}
                      value={options.frames_fps}
                      onChange={(e) => {
                        const v = Math.min(30, Math.max(0, Number(e.target.value) || 0));
                        setOpt({ frames_fps: v, prelabels: v === 0 ? false : options.prelabels });
                      }}
                    />
                  </div>
                </label>
                <label className={`dp-check ${options.frames_fps === 0 ? 'dp-disabled' : ''}`}>
                  <input
                    type="checkbox"
                    checked={options.prelabels}
                    disabled={options.frames_fps === 0}
                    onChange={(e) => setOpt({ prelabels: e.target.checked })}
                  />
                  YOLO pre-labels ({classes.join(', ')})
                </label>
                <p className="muted dp-note">
                  {options.frames_fps > 0
                    ? `≈${estFrames.toLocaleString()} frames from segments${fullCount ? ', plus full recordings' : ''}. Pre-labels come from the stock detector: check them in Roboflow.`
                    : 'No frames: the export holds clips and data only.'}
                </p>
                <label className="field">
                  NAME (OPTIONAL)
                  <div className="input-shell">
                    <input value={name} maxLength={120} placeholder="e.g. Ball labelling batch 1" onChange={(e) => setName(e.target.value)} />
                  </div>
                </label>
                <button type="button" className="btn btn-primary" disabled={busy || !selected.size || nothingToExport} onClick={handleExport}>
                  Export {selected.size || ''} clip{selected.size === 1 ? '' : 's'}
                </button>
              </section>
            )}

            <section className="panel dp-exports" aria-labelledby="hist-h">
              <div className="section-heading">
                <h3 id="hist-h">Exports</h3>
              </div>
              {exports.length === 0 ? (
                <p className="muted list-empty">No exports yet.</p>
              ) : (
                <ul className="dp-export-list" aria-live="polite">
                  {exports.map((e) => (
                    <li key={e.id}>
                      <div className="dp-export-top">
                        <b>{e.name}</b>
                        {e.version > 1 && <span className="status-chip analysis-none">v{e.version}</span>}
                        <span
                          className={`status-chip ${
                            e.status === 'done' ? 'analysis-done' : e.status === 'failed' ? 'analysis-failed' : 'analysis-running'
                          }`}
                        >
                          {e.status === 'queued' ? 'Queued' : e.status === 'running' ? 'Building…' : e.status === 'done' ? 'Ready' : 'Failed'}
                        </span>
                      </div>
                      <span className="muted">
                        {formatWhen(e.created_at)}
                        {e.created_by ? ` · ${e.created_by}` : ''}
                      </span>
                      {e.status === 'running' && e.progress && <span className="dp-progress">{e.progress}</span>}
                      {e.status === 'failed' && <span className="dp-error">{e.error}</span>}
                      {e.result && (
                        <span className="muted">
                          {e.result.clips} clips · {e.result.frames.toLocaleString()} frames
                          {e.result.labelled_frames ? ` (${e.result.labelled_frames.toLocaleString()} pre-labelled)` : ''} ·{' '}
                          {fmtBytes(e.result.size_bytes)}
                          {e.result.failed_clips ? ` · ${e.result.failed_clips} clip(s) failed, see manifest.json` : ''}
                        </span>
                      )}
                      <div className="dp-export-actions">
                        {e.status === 'done' && (
                          <a className="btn btn-primary dp-small" href={datasetDownloadUrl(e.id)} download>
                            Download ZIP
                          </a>
                        )}
                        {e.status === 'done' && (
                          <button
                            type="button"
                            className="btn btn-ghost dp-small"
                            aria-expanded={sharing === e.id}
                            onClick={() => setSharing((cur) => (cur === e.id ? null : e.id))}
                          >
                            Share link
                          </button>
                        )}
                        <Link className="btn btn-ghost dp-small" href={`/dev/annotate?export=${e.id}`}>
                          Annotate
                        </Link>
                        <Link className="btn btn-ghost dp-small" href={`/dev/data/checklist?export=${e.id}`}>
                          Checklist
                        </Link>
                        {e.status === 'done' && (
                          <Link className="btn btn-ghost dp-small" href={`/dev/data/analysis?export=${e.id}`}>
                            Post-analysis
                          </Link>
                        )}
                        {(e.status === 'done' || e.status === 'failed') && (
                          <button type="button" className="btn btn-ghost danger dp-small" onClick={() => handleDelete(e)}>
                            Delete
                          </button>
                        )}
                      </div>
                      {sharing === e.id && e.status === 'done' && (
                        <ExportLinks exportId={e.id} fileName={`clear-dataset-${e.id.slice(0, 6)}.zip`} />
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>
        </div>
      )}
    </>
  );
}
