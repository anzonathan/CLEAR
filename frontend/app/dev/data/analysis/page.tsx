'use client';

import { Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { toast } from 'sonner';
import {
  AnalysisSettings,
  AnalysisSettingsSchema,
  ComparisonRow,
  DatasetAnalysis,
  DatasetExport,
  ExportRun,
  createDatasetAnalysis,
  datasetAnalysisDownloadUrl,
  deleteDatasetAnalysis,
  getAnalysisSettingsSchema,
  getDatasetAnalyses,
  getDatasetAnalysis,
  getDatasetExports,
  getExportRuns,
} from '@/lib/api';
import { formatWhen } from '@/lib/game-format';

const SETTING_LABEL: Record<string, string> = {
  smooth_s: 'Position smoothing (s)',
  max_gap_s: 'Max detection gap (s)',
  max_valid_kmh: 'Glitch speed limit (km/h)',
  moving_kmh: 'Moving above (km/h)',
  sprint_kmh: 'Sprint above (km/h)',
  min_sprint_s: 'Min sprint length (s)',
  window_s: 'Stamina window (s)',
  speed_thresh: 'Swing wrist speed (torso/s)',
  min_gap_s: 'Min time between swings (s)',
  takeback_s: 'Take-back window (s)',
  two_hand_dist: 'Two-handed if wrists closer than (torso)',
  overhead_margin: 'Overhead if wrist above shoulder by (torso)',
  run_around_margin_m: 'Run-around if off centre by (m)',
};

const METRIC_LABEL: Record<string, string> = {
  smoothed_distance_m: 'Distance (m)',
  avg_moving_speed_kmh: 'Avg moving speed (km/h)',
  peak_speed_kmh: 'Peak speed (km/h)',
  sprint_count: 'Sprints',
  sprint_total_s: 'Time sprinting (s)',
  moving_s: 'Moving (s)',
  rest_s: 'Resting (s)',
  work_rest_ratio: 'Work : rest',
  lateral_pct: 'Side to side (%)',
  fatigue_slope_kmh_per_min: 'Fatigue slope (km/h per min)',
  strokes: 'Strokes',
  forehand: 'Forehands',
  backhand: 'Backhands',
  overhead: 'Serves / smashes',
  two_handed_backhand: 'Two-handed backhands',
  run_around_forehand: 'Ran around backhand',
  forehand_pct: 'Forehand share (%)',
};

const PLAYER_LABEL: Record<string, string> = { '1': 'P1 (near)', '2': 'P2 (far)' };

function defaultsFrom(schema: AnalysisSettingsSchema): AnalysisSettings {
  const pick = (g: Record<string, { default: number }>) => Object.fromEntries(Object.entries(g).map(([k, v]) => [k, v.default]));
  return {
    movement: pick(schema.movement),
    strokes: pick(schema.strokes),
    handedness: Object.fromEntries(schema.handedness.players.map((p) => [p, 'right'])) as AnalysisSettings['handedness'],
  };
}

function fmt(v: number | null | undefined) {
  if (v === null || v === undefined) return '–';
  return Number.isInteger(v) ? String(v) : v.toFixed(2).replace(/\.?0+$/, '');
}

function ComparisonTable({ rows, caption }: { rows: ComparisonRow[]; caption: string }) {
  if (!rows.length) return <p className="muted dp-note">No data for this run.</p>;
  return (
    <div className="pa-table-wrap">
      <table className="ann-table pa-table">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr>
            <th scope="col">Player</th>
            <th scope="col">Metric</th>
            <th scope="col" className="num">Default</th>
            <th scope="col" className="num">New</th>
            <th scope="col" className="num">Change</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={`${r.player}-${r.group}-${r.metric}`} className={r.delta ? 'pa-changed' : ''}>
              <td>{PLAYER_LABEL[r.player] ?? r.player}</td>
              <td>{METRIC_LABEL[r.metric] ?? r.metric}</td>
              <td className="num">{fmt(r.default)}</td>
              <td className="num">{fmt(r.new)}</td>
              <td className="num">
                {r.delta ? `${r.delta > 0 ? '+' : ''}${fmt(r.delta)}${r.delta_pct !== null ? ` (${r.delta_pct > 0 ? '+' : ''}${r.delta_pct}%)` : ''}` : '–'}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function changedSummary(a: DatasetAnalysis) {
  const c = a.result?.changed;
  if (!c) return '';
  const parts = Object.values(c).flatMap((g) => Object.entries(g ?? {}).map(([k, v]) => `${SETTING_LABEL[k] ?? `P${k} hand`}: ${v}`));
  return parts.length ? parts.join(' · ') : 'Default settings';
}

function PostAnalysisPage() {
  const params = useSearchParams();
  const exportId = params.get('export') || '';
  const [exp, setExp] = useState<DatasetExport | null>(null);
  const [runs, setRuns] = useState<ExportRun[]>([]);
  const [schema, setSchema] = useState<AnalysisSettingsSchema | null>(null);
  const [settings, setSettings] = useState<AnalysisSettings | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [name, setName] = useState('');
  const [analyses, setAnalyses] = useState<DatasetAnalysis[]>([]);
  const [openId, setOpenId] = useState<string | null>(null);
  const [open, setOpen] = useState<DatasetAnalysis | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [busy, setBusy] = useState(false);

  const loadAnalyses = useCallback(
    () => getDatasetAnalyses(exportId).then(setAnalyses).catch(() => undefined),
    [exportId],
  );

  useEffect(() => {
    if (!exportId) {
      setLoading(false);
      return;
    }
    Promise.all([
      getDatasetExports().then((xs) => setExp(xs.find((x) => x.id === exportId) ?? null)),
      getExportRuns(exportId).then((rs) => {
        setRuns(rs);
        setSelected(new Set(rs.filter((r) => r.has_tracks || r.has_keypoints).map((r) => r.run_id)));
      }),
      getAnalysisSettingsSchema().then((s) => {
        setSchema(s);
        setSettings(defaultsFrom(s));
      }),
      loadAnalyses(),
    ])
      .catch((err) => setLoadError(err instanceof Error ? err.message : 'Could not load this export'))
      .finally(() => setLoading(false));
  }, [exportId, loadAnalyses]);

  const pending = analyses.some((a) => a.status === 'queued' || a.status === 'running');
  useEffect(() => {
    if (!pending) return;
    const t = setInterval(loadAnalyses, 1500);
    return () => clearInterval(t);
  }, [pending, loadAnalyses]);

  // Fetch the full result for the open analysis once it is done.
  const openRow = analyses.find((a) => a.id === openId);
  useEffect(() => {
    if (!openId || !openRow || openRow.status !== 'done') {
      setOpen(null);
      return;
    }
    getDatasetAnalysis(openId).then(setOpen).catch(() => setOpen(null));
  }, [openId, openRow?.status]); // eslint-disable-line react-hooks/exhaustive-deps

  const usable = useMemo(() => runs.filter((r) => r.has_tracks || r.has_keypoints), [runs]);

  const toggle = (id: string) =>
    setSelected((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  const setNum = (group: 'movement' | 'strokes', key: string, raw: string) =>
    setSettings((s) => (s ? { ...s, [group]: { ...s[group], [key]: raw === '' ? NaN : Number(raw) } } : s));

  const invalid = useMemo(() => {
    if (!settings || !schema) return true;
    return (['movement', 'strokes'] as const).some((g) =>
      Object.entries(schema[g]).some(([k, spec]) => {
        const v = settings[g][k];
        return !Number.isFinite(v) || v < spec.min || v > spec.max;
      }),
    );
  }, [settings, schema]);

  const run = async () => {
    if (!settings) return;
    setBusy(true);
    try {
      const a = await createDatasetAnalysis(exportId, usable.filter((r) => selected.has(r.run_id)).map((r) => r.run_id), settings, name.trim() || undefined);
      toast.success('Analysis started', { description: 'Results appear below in a few seconds.' });
      setOpenId(a.id);
      setName('');
      await loadAnalyses();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not start the analysis');
    } finally {
      setBusy(false);
    }
  };

  const reuse = (a: DatasetAnalysis) => {
    setSettings(a.settings);
    setSelected(new Set(a.run_ids));
    setName(`${a.name} (tweaked)`);
    toast.message('Loaded its runs and settings', { description: 'Change a setting and run again to compare.' });
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  const remove = async (a: DatasetAnalysis) => {
    if (!window.confirm(`Delete "${a.name}"? This cannot be undone.`)) return;
    try {
      await deleteDatasetAnalysis(a.id);
      setAnalyses((xs) => xs.filter((x) => x.id !== a.id));
      if (openId === a.id) setOpenId(null);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not delete the analysis');
    }
  };

  if (!exportId) {
    return (
      <p className="muted">
        Pick an export in <Link href="/dev/data">Data prep</Link> and choose Post-analysis.
      </p>
    );
  }

  return (
    <>
      <div className="admin-topbar">
        <div>
          <h3>Post-analysis{exp ? `: ${exp.name}` : ''}</h3>
          <p className="muted">
            Re-run player movement and stroke analysis on runs from this export with your own settings. Uses the exported
            tracks and pose data, so no video is processed and each run takes seconds. Every result is compared with the
            default settings.
          </p>
        </div>
        <Link href="/dev/data" className="btn btn-ghost dp-small">Back to Data prep</Link>
      </div>

      {loading ? (
        <div className="loader" style={{ padding: '40px 0' }}>
          <i></i>
          <i></i>
          <i></i>
        </div>
      ) : loadError ? (
        <p className="dp-error">{loadError}</p>
      ) : (
        <div className="dp-layout">
          <div className="pa-main">
            <section className="panel" aria-labelledby="runs-h">
              <div className="dp-export-top">
                <h4 id="runs-h">Runs in this export</h4>
                <span className="muted">{selected.size} selected</span>
              </div>
              {!usable.length ? (
                <p className="muted dp-note">
                  No run in this export has tracks or pose data. Build a new export with Analysis ticked, from games analysed
                  after this update.
                </p>
              ) : (
                <ul className="dp-clips">
                  {runs.map((r) => {
                    const ok = r.has_tracks || r.has_keypoints;
                    return (
                      <li key={r.run_id}>
                        <label className={`dp-check ${ok ? '' : 'dp-disabled'}`}>
                          <input type="checkbox" disabled={!ok} checked={selected.has(r.run_id)} onChange={() => toggle(r.run_id)} />
                          <span>
                            <b>{r.label}</b>
                            <span className="muted">{r.run_id}</span>
                          </span>
                        </label>
                        <span className="dp-tags">
                          <span className={`status-chip ${r.has_tracks ? 'analysis-done' : 'analysis-none'}`}>Movement</span>
                          <span className={`status-chip ${r.has_keypoints ? 'analysis-done' : 'analysis-none'}`}>Strokes</span>
                        </span>
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>

            <section className="panel" aria-labelledby="res-h">
              <h4 id="res-h">Saved analyses</h4>
              {!analyses.length ? (
                <p className="muted dp-note">None yet. Pick runs, adjust settings and press Run analysis.</p>
              ) : (
                <ul className="dp-export-list" aria-live="polite">
                  {analyses.map((a) => (
                    <li key={a.id} className={openId === a.id ? 'pa-open' : ''}>
                      <div className="dp-export-top">
                        <b>{a.name}</b>
                        <span
                          className={`status-chip ${
                            a.status === 'done' ? 'analysis-done' : a.status === 'failed' ? 'analysis-failed' : 'analysis-running'
                          }`}
                        >
                          {a.status === 'queued' ? 'Queued' : a.status === 'running' ? 'Running…' : a.status === 'done' ? 'Done' : 'Failed'}
                        </span>
                      </div>
                      <span className="muted">
                        {formatWhen(a.created_at)}
                        {a.created_by ? ` · ${a.created_by}` : ''} · {a.run_ids.length} run(s)
                        {a.counts?.failed ? ` · ${a.counts.failed} failed` : ''}
                      </span>
                      {a.status === 'running' && a.progress && <span className="dp-progress">{a.progress}</span>}
                      {a.status === 'failed' && <span className="dp-error">{a.error}</span>}
                      <div className="dp-export-actions">
                        {a.status === 'done' && (
                          <button type="button" className="btn btn-primary dp-small" onClick={() => setOpenId(openId === a.id ? null : a.id)}>
                            {openId === a.id ? 'Hide results' : 'Show results'}
                          </button>
                        )}
                        <button type="button" className="btn btn-ghost dp-small" onClick={() => reuse(a)}>
                          Re-run with changes
                        </button>
                        {a.status === 'done' && (
                          <a className="btn btn-ghost dp-small" href={datasetAnalysisDownloadUrl(a.id)} download>
                            JSON
                          </a>
                        )}
                        {(a.status === 'done' || a.status === 'failed') && (
                          <button type="button" className="btn btn-ghost danger dp-small" onClick={() => remove(a)}>
                            Delete
                          </button>
                        )}
                      </div>

                      {openId === a.id && open?.id === a.id && open.result && (
                        <div className="pa-result">
                          <p className="muted dp-note">{changedSummary(open)}</p>
                          <h5>Whole dataset</h5>
                          <ComparisonTable rows={open.result.totals} caption="Dataset totals, default vs new settings" />
                          {open.result.runs.map((r) => (
                            <details key={r.run_id} className="pa-run">
                              <summary>
                                {r.label}
                                {r.error ? ' · failed' : ''}
                              </summary>
                              {r.error ? (
                                <p className="dp-error">{r.error}</p>
                              ) : (
                                <ComparisonTable rows={r.comparison ?? []} caption={`${r.label}, default vs new settings`} />
                              )}
                            </details>
                          ))}
                        </div>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>

          <div className="dp-side">
            {schema && settings && (
              <section className="panel" aria-labelledby="set-h">
                <div className="dp-export-top">
                  <h4 id="set-h">Settings</h4>
                  <button type="button" className="btn btn-ghost dp-small" onClick={() => setSettings(defaultsFrom(schema))}>
                    Reset
                  </button>
                </div>
                {(['movement', 'strokes'] as const).map((g) => (
                  <fieldset key={g} className="pa-fieldset">
                    <legend>{g === 'movement' ? 'Movement' : 'Strokes (experimental)'}</legend>
                    {Object.entries(schema[g]).map(([k, spec]) => {
                      const v = settings[g][k];
                      const bad = !Number.isFinite(v) || v < spec.min || v > spec.max;
                      const changed = v !== spec.default;
                      return (
                        <label key={k} className="pa-setting">
                          <span>
                            {SETTING_LABEL[k] ?? k}
                            {changed && <span className="muted"> (default {spec.default})</span>}
                          </span>
                          <input
                            type="number"
                            inputMode="decimal"
                            step="any"
                            min={spec.min}
                            max={spec.max}
                            value={Number.isFinite(v) ? v : ''}
                            aria-invalid={bad}
                            onChange={(e) => setNum(g, k, e.target.value)}
                          />
                          {bad && <span className="dp-error">Between {spec.min} and {spec.max}</span>}
                        </label>
                      );
                    })}
                  </fieldset>
                ))}
                <fieldset className="pa-fieldset">
                  <legend>Handedness</legend>
                  {schema.handedness.players.map((p) => (
                    <label key={p} className="pa-setting">
                      <span>{PLAYER_LABEL[p] ?? `Player ${p}`}</span>
                      <select
                        value={settings.handedness[p]}
                        onChange={(e) =>
                          setSettings({ ...settings, handedness: { ...settings.handedness, [p]: e.target.value as 'right' | 'left' } })
                        }
                      >
                        {schema.handedness.values.map((h) => (
                          <option key={h} value={h}>
                            {h === 'right' ? 'Right-handed' : 'Left-handed'}
                          </option>
                        ))}
                      </select>
                    </label>
                  ))}
                </fieldset>
                <label className="pa-setting">
                  <span>Name (optional)</span>
                  <input type="text" maxLength={120} value={name} placeholder="e.g. Sprint 10 km/h" onChange={(e) => setName(e.target.value)} />
                </label>
                <button type="button" className="btn btn-primary" disabled={busy || invalid || selected.size === 0} onClick={run}>
                  {busy ? 'Starting…' : `Run analysis on ${selected.size} run(s)`}
                </button>
                <p className="muted dp-note">
                  Thresholds are untested on real footage. Tune them against labelled clips before trusting the numbers.
                </p>
              </section>
            )}
          </div>
        </div>
      )}
    </>
  );
}

export default function Page() {
  return (
    <Suspense fallback={null}>
      <PostAnalysisPage />
    </Suspense>
  );
}
