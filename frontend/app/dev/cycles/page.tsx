'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import {
  Cycle,
  CycleReport,
  CycleRun,
  cycleReportUrl,
  getCycle,
  getCycleReport,
  getCycles,
  updateCycle,
} from '@/lib/api';
import { formatWhen } from '@/lib/game-format';

const tag = (c: Cycle) => (c.commits.length ? c.commits[c.commits.length - 1].slice(0, 7) : c.id.slice(0, 7));

function num(v: unknown) {
  return typeof v === 'number' ? v : null;
}

function get(o: Record<string, unknown>, path: string) {
  let cur: unknown = o;
  for (const k of path.split('.')) {
    if (!cur || typeof cur !== 'object') return null;
    cur = (cur as Record<string, unknown>)[k];
  }
  return num(cur);
}

const RUN_COLS: [string, string][] = [
  ['Ball cov. %', 'ball_tracking.coverage_pct'],
  ['>1 ball cand. %', 'detection.frames_with_multiple_ball_candidates_pct'],
  ['Bounces', 'bounces.total'],
  ['Serves', 'serves.serves'],
  ['1st in %', 'serves.first_in_pct'],
  ['fps', 'timing.processing_fps'],
];

function CycleRow({
  c,
  current,
  selected,
  onToggle,
  onSaved,
}: {
  c: Cycle;
  current: boolean;
  selected: boolean;
  onToggle: () => void;
  onSaved: (c: Cycle) => void;
}) {
  const [label, setLabel] = useState(c.label);
  const [notes, setNotes] = useState(c.notes);
  const [open, setOpen] = useState(false);
  const [runs, setRuns] = useState<CycleRun[] | null>(null);
  const dirty = label !== c.label || notes !== c.notes;

  useEffect(() => {
    if (open && runs === null) getCycle(c.id).then((d) => setRuns(d.runs)).catch(() => setRuns([]));
  }, [open, runs, c.id]);

  return (
    <li className={`cy-item ${selected ? 'on' : ''}`}>
      <div className="cy-head">
        <label className="dp-check">
          <input type="checkbox" checked={selected} onChange={onToggle} />
          <b>{c.label || tag(c)}</b>
        </label>
        {current && <span className="status-chip analysis-done">Running now</span>}
        <span className="muted">
          {c.runs} run{c.runs === 1 ? '' : 's'} · first {formatWhen(c.first_seen)} · code {c.id.slice(0, 10)}
          {c.commits.length ? ` · commit ${c.commits.map((x) => x.slice(0, 7)).join(', ')}` : ''}
        </span>
      </div>
      <div className="cy-edit">
        <input value={label} maxLength={120} placeholder="Name this cycle, e.g. Court mask for false balls" onChange={(e) => setLabel(e.target.value)} aria-label="Cycle name" />
        <input value={notes} maxLength={2000} placeholder="What changed" onChange={(e) => setNotes(e.target.value)} aria-label="Cycle notes" />
        <button
          type="button"
          className="btn btn-secondary"
          disabled={!dirty}
          onClick={() =>
            updateCycle(c.id, { label, notes })
              .then((n) => {
                onSaved(n);
                toast.success('Cycle saved');
              })
              .catch((e) => toast.error((e as Error).message))
          }
        >
          Save
        </button>
        <button type="button" className="btn btn-ghost" onClick={() => setOpen(!open)} aria-expanded={open}>
          {open ? 'Hide runs' : 'Runs'}
        </button>
      </div>
      {open && (
        <div className="cy-runs">
          {runs === null ? (
            <p className="muted">Loading…</p>
          ) : runs.length === 0 ? (
            <p className="muted">No runs.</p>
          ) : (
            <table className="cy-table">
              <thead>
                <tr>
                  <th>Run</th>
                  <th>When</th>
                  {RUN_COLS.map(([h]) => (
                    <th key={h}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => (
                  <tr key={`${r.recorded_at}-${r.source.run_id}`}>
                    <td>
                      <a href={`/dev/games/${r.source.game_id}`}>{r.source.game_title || r.source.game_id}</a>
                      <small className="muted"> · {r.source.label || r.source.run_id}</small>
                    </td>
                    <td>{formatWhen(r.recorded_at)}</td>
                    {RUN_COLS.map(([h, path]) => {
                      const v = get(r.stages, path);
                      return <td key={h}>{v == null ? '—' : v}</td>;
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </li>
  );
}

export default function CyclesPage() {
  const [cycles, setCycles] = useState<Cycle[] | null>(null);
  const [current, setCurrent] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [sameGames, setSameGames] = useState(false);
  const [games, setGames] = useState<string[] | undefined>(undefined);
  const [report, setReport] = useState<CycleReport | null>(null);

  const load = useCallback(() => {
    getCycles()
      .then((d) => {
        setCycles(d.cycles);
        setCurrent(d.current.fingerprint);
        setSelected((s) => (s.length ? s : d.cycles.slice(-4).map((c) => c.id)));
      })
      .catch((e) => toast.error((e as Error).message));
  }, []);
  useEffect(load, [load]);

  // Games analysed in every selected cycle, so the comparison is on the same clips.
  useEffect(() => {
    if (!sameGames || selected.length === 0) {
      setGames(undefined);
      return;
    }
    Promise.all(selected.map((id) => getCycle(id)))
      .then((all) => {
        const sets = all.map((d) => new Set(d.runs.map((r) => r.source.game_id)));
        const common = Array.from(sets[0]).filter((g) => sets.every((s) => s.has(g)));
        setGames(common.length ? common : ['none']);
      })
      .catch(() => setGames(undefined));
  }, [sameGames, selected]);

  useEffect(() => {
    if (!selected.length) {
      setReport(null);
      return;
    }
    getCycleReport(selected, games).then(setReport).catch((e) => toast.error((e as Error).message));
  }, [selected, games]);

  const ordered = useMemo(() => (cycles ? cycles.filter((c) => selected.includes(c.id)) : []), [cycles, selected]);
  const ids = ordered.map((c) => c.id);

  return (
    <>
      <div className="admin-topbar">
        <div>
          <h3>Improvement cycles</h3>
          <p className="muted">
            Every analysis files its per-stage figures (detection, ball and player tracking, bounces, strokes, serves, timing)
            under the version of the vision code that ran it. A change to the code starts a new cycle. Name each cycle after
            what changed, then compare them here or download the table for the report.
          </p>
        </div>
      </div>

      {cycles === null ? (
        <div className="loader" style={{ padding: '40px 0' }}>
          <i></i>
          <i></i>
          <i></i>
        </div>
      ) : cycles.length === 0 ? (
        <section className="panel">
          <p className="muted list-empty">No cycles yet. Analyse a recording or a segment and its figures appear here.</p>
        </section>
      ) : (
        <>
          <section className="panel" aria-labelledby="cy-cmp">
            <div className="section-heading cy-cmp-head">
              <h3 id="cy-cmp">Compare</h3>
              <div className="cy-actions">
                <label className="dp-check">
                  <input type="checkbox" checked={sameGames} onChange={(e) => setSameGames(e.target.checked)} />
                  Only games analysed in every selected cycle
                </label>
                <a className={`btn btn-secondary ${ids.length ? '' : 'disabled'}`} href={ids.length ? cycleReportUrl(ids, 'md', games) : undefined} download>
                  Markdown
                </a>
                <a className={`btn btn-secondary ${ids.length ? '' : 'disabled'}`} href={ids.length ? cycleReportUrl(ids, 'csv', games) : undefined} download>
                  CSV
                </a>
              </div>
            </div>
            {!report || report.columns.length === 0 ? (
              <p className="muted">Tick cycles below to compare them.</p>
            ) : (
              <div className="cy-scroll">
                <table className="cy-table">
                  <thead>
                    <tr>
                      <th>Metric</th>
                      {report.columns.map((c) => (
                        <th key={c.cycle.id} title={c.cycle.notes || undefined}>
                          {c.cycle.label || tag(c.cycle)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {report.metrics.map((m) => (
                      <tr key={m}>
                        <th scope="row">{m}</th>
                        {report.columns.map((c) => (
                          <td key={c.cycle.id}>{c.values[m] == null ? '—' : c.values[m]}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className="panel" aria-labelledby="cy-list">
            <div className="section-heading">
              <h3 id="cy-list">Cycles</h3>
            </div>
            <ul className="cy-list">
              {[...cycles].reverse().map((c) => (
                <CycleRow
                  key={c.id}
                  c={c}
                  current={c.id === current}
                  selected={selected.includes(c.id)}
                  onToggle={() =>
                    setSelected((s) => (s.includes(c.id) ? s.filter((x) => x !== c.id) : [...s, c.id]))
                  }
                  onSaved={(n) => setCycles((all) => (all ?? []).map((x) => (x.id === n.id ? { ...x, ...n, runs: x.runs } : x)))}
                />
              ))}
            </ul>
          </section>
        </>
      )}
    </>
  );
}
