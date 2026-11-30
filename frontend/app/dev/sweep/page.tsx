'use client';

import { Fragment, useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import SweepTabs from '@/components/SweepTabs';
import SweepShare from '@/components/SweepShare';
import { toast } from 'sonner';
import {
  activateSweepModel,
  createSweepModel,
  deactivateSweepModels,
  deleteSweepModel,
  getSweepModels,
  setSweepModelResults,
  SweepBenchRow,
  SweepModel,
  createSweepBatch,
  createSweepExperiment,
  deleteSweepBatch,
  deleteSweepExperiment,
  getSweepBatches,
  getSweepExperiments,
  getSweepMeta,
  getSweepNotes,
  importSweepClips,
  labelSweepBatches,
  saveSweepNote,
  setSweepResults,
  sweepExportUrl,
  updateSweepBatch,
  SweepBatch,
  SweepExperiment,
  SweepFilter,
  SweepLeak,
  SweepMeta,
  SweepMetric,
} from '@/lib/api';

/* Training-volume sweep, laid out as a notebook: numbered cells with prose, output and a
   comment each. Data lives on the server (apps.experiments); exports come from there too. */

const SERIES = ['var(--primary)', 'var(--secondary)', '#3a6ea5', '#7a5aa6', '#1f8a84', 'var(--muted)'];
const EMPTY_FILTER: SweepFilter = { source: [], capture: [], holder: [], labels: [] };
const COUNTS = ['sessions', 'ball_frames', 'player_frames', 'bounces'] as const;
type CountField = (typeof COUNTS)[number];

const n = (v: number | null | undefined) => (v == null ? '0' : Math.round(v).toLocaleString());
const label = (opts: { value: string; label: string }[], v: string) => opts.find((o) => o.value === v)?.label ?? (v || '—');
const fmt = (v: number | undefined, m?: SweepMetric) => (v == null ? '' : m?.max === 1 ? v.toFixed(3) : String(+v.toFixed(2)));
function passState(m: SweepMetric, v: number | undefined) {
  if (v == null || m.target == null) return '';
  return (m.dir === 'min' ? v >= m.target : v <= m.target) ? 'pass' : 'fail';
}
const targetText = (m: SweepMetric) =>
  m.target == null ? '' : `${m.dir === 'min' ? '≥' : '≤'} ${m.target}${m.unit ? ` ${m.unit}` : ''}`;

function matches(b: SweepBatch, f: SweepFilter) {
  if (b.split !== 'train') return false;
  if (f.source.length && !f.source.includes(b.source)) return false;
  if (f.capture.length && !f.capture.includes(b.capture)) return false;
  if (f.holder.length && !f.holder.includes(b.holder)) return false;
  return f.labels.every((l) => b.labels.includes(l));
}

/* ------------------------------------------------------------------ small parts */

function Cell({ n: num, title, tag, lead, children, note }: {
  n: number;
  title: string;
  tag: string;
  lead?: React.ReactNode;
  children?: React.ReactNode;
  note?: React.ReactNode;
}) {
  return (
    <article className="sw-cell">
      <div className="sw-gut" aria-hidden="true">
        In [{num}]{children ? <span>Out [{num}]</span> : null}
      </div>
      <section className="panel sw-body" aria-label={title}>
        <div className="sw-hd">
          <span className="sw-tag">{tag}</span>
          <h3>{title}</h3>
        </div>
        {lead ? <div className="sw-md">{lead}</div> : null}
        {children ? <div className="sw-out">{children}</div> : null}
        {note}
      </section>
    </article>
  );
}

/** Markdown-lite: paragraphs, # headings, - lists, **bold**, `code`. Rendered as React nodes, never HTML. */
function MdLite({ text }: { text: string }) {
  const inline = (s: string) =>
    s.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((p, i) =>
      p.startsWith('**') && p.endsWith('**') && p.length > 4 ? (
        <b key={i}>{p.slice(2, -2)}</b>
      ) : p.startsWith('`') && p.endsWith('`') && p.length > 2 ? (
        <code key={i}>{p.slice(1, -1)}</code>
      ) : (
        <Fragment key={i}>{p}</Fragment>
      )
    );
  const blocks: React.ReactNode[] = [];
  let list: string[] = [];
  const flush = () => {
    if (list.length) blocks.push(<ul key={blocks.length}>{list.map((l, i) => <li key={i}>{inline(l)}</li>)}</ul>);
    list = [];
  };
  for (const raw of text.split('\n')) {
    const line = raw.trimEnd();
    if (/^\s*[-*] /.test(line)) {
      list.push(line.replace(/^\s*[-*] /, ''));
      continue;
    }
    flush();
    if (!line.trim()) continue;
    const h = line.match(/^#{1,3} (.*)/);
    blocks.push(h ? <h4 key={blocks.length}>{inline(h[1])}</h4> : <p key={blocks.length}>{inline(line)}</p>);
  }
  flush();
  return <>{blocks}</>;
}

function Note({ k, text, onSaved }: { k: string; text: string; onSaved: (k: string, t: string) => void }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(text);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!editing) setDraft(text);
  }, [text, editing]);
  const save = () => {
    setBusy(true);
    saveSweepNote(k, draft)
      .then((r) => {
        onSaved(k, r.text);
        setEditing(false);
        toast.success('Comment saved');
      })
      .catch((e) => toast.error('Could not save the comment', { description: (e as Error).message }))
      .finally(() => setBusy(false));
  };
  return (
    <div className="sw-note">
      <div className="sw-note-head">
        <span className="sw-tag">Comment</span>
        {!editing && (
          <button type="button" className="btn btn-ghost dp-small" onClick={() => setEditing(true)}>
            {text ? 'Edit' : 'Add comment'}
          </button>
        )}
      </div>
      {editing ? (
        <>
          <textarea
            id={`note-${k}`}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            aria-label="Comment"
            placeholder="What you saw and what to try next"
            autoFocus
          />
          <div className="sw-row">
            <button type="button" className="btn btn-primary dp-small" disabled={busy} onClick={save}>
              Save comment
            </button>
            <button type="button" className="btn btn-ghost dp-small" onClick={() => setEditing(false)}>
              Cancel
            </button>
            <span className="muted sw-hint">Supports **bold**, `code`, - lists and # headings</span>
          </div>
        </>
      ) : text ? (
        <div className="sw-note-text">
          <MdLite text={text} />
        </div>
      ) : (
        <p className="muted sw-empty">No comment yet. Write what you saw and what to try next.</p>
      )}
    </div>
  );
}

/** A number cell that saves on blur or Enter. Empty clears the value. */
function NumCell({ value, onCommit, className, ariaLabel, decimals }: {
  value: number | null | undefined;
  onCommit: (v: number | null) => Promise<unknown>;
  className?: string;
  ariaLabel: string;
  decimals?: (v: number) => string;
}) {
  const shown = value == null ? '' : decimals ? decimals(value) : String(value);
  const [v, setV] = useState(shown);
  useEffect(() => setV(shown), [shown]);
  const commit = () => {
    const t = v.trim();
    const next = t === '' ? null : Number(t);
    if (next !== null && !Number.isFinite(next)) {
      toast.error(`"${t}" is not a number`);
      setV(shown);
      return;
    }
    if ((next ?? null) === (value ?? null)) return;
    onCommit(next).catch((e) => {
      toast.error('Could not save', { description: (e as Error).message });
      setV(shown);
    });
  };
  return (
    <input
      className={`sw-num ${className ?? ''}`}
      inputMode="decimal"
      value={v}
      placeholder="–"
      aria-label={ariaLabel}
      onChange={(e) => setV(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === 'Enter') (e.target as HTMLInputElement).blur();
      }}
    />
  );
}

function Chips({ options, chosen, onToggle, empty }: {
  options: { value: string; label: string }[];
  chosen: string[];
  onToggle: (v: string) => void;
  empty?: string;
}) {
  if (!options.length) return <span className="muted sw-hint">{empty}</span>;
  return (
    <div className="sw-chips">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          className="sw-chip"
          aria-pressed={chosen.includes(o.value)}
          onClick={() => onToggle(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

function Swatch({ i }: { i: number }) {
  return <span className="sw-swatch" style={{ background: SERIES[i % SERIES.length] }} />;
}

/** Metric against training volume, one line per experiment, dashed target. Drawn to one scale. */
function Chart({ metric, split, exps, fractions }: {
  metric: SweepMetric;
  split: string;
  exps: SweepExperiment[];
  fractions: number[];
}) {
  const W = 520, H = 240, L = 48, R = 14, T = 16, B = 36;
  const series = exps.map((e, i) => ({
    name: e.name,
    color: SERIES[i % SERIES.length],
    pts: [{ fraction: 0, metrics: e.base_model?.metrics ?? {} }, ...e.runs]
      .map((r) => ({ f: r.fraction, v: r.metrics?.[split]?.[metric.key] }))
      .filter((p): p is { f: number; v: number } => p.v != null)
      .sort((a, b) => a.f - b.f),
  }));
  const vals = series.flatMap((s) => s.pts.map((p) => p.v));
  const nice = (v: number) => {
    if (v <= 0) return 1;
    const p = 10 ** Math.floor(Math.log10(v));
    const m = v / p;
    return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * p;
  };
  const ymax = metric.max ?? nice(Math.max(...vals, metric.target ?? 0, 1) * 1.1);
  const x = (f: number) => L + (f / 100) * (W - L - R);
  const y = (v: number) => T + (1 - Math.min(v, ymax) / ymax) * (H - T - B);
  const ticks = [0, 1, 2, 3, 4].map((i) => (ymax * i) / 4);
  return (
    <svg className="sw-chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${metric.label} against training volume, ${split}`}>
      {ticks.map((t) => (
        <g key={t}>
          <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} stroke="var(--border)" strokeWidth={1} />
          <text x={L - 6} y={y(t) + 4} textAnchor="end">
            {metric.max === 1 ? t.toFixed(2) : +t.toFixed(1)}
          </text>
        </g>
      ))}
      {[0, ...fractions].map((f) => (
        <text key={f} x={x(f)} y={H - B + 16} textAnchor="middle">
          {f}%
        </text>
      ))}
      <text x={(L + W - R) / 2} y={H - 4} textAnchor="middle">
        share of training pool
      </text>
      {metric.target != null && metric.target <= ymax && (
        <g>
          <line x1={L} x2={W - R} y1={y(metric.target)} y2={y(metric.target)} stroke="var(--error)" strokeWidth={1.5} strokeDasharray="5 4" />
          <text x={W - R} y={y(metric.target) - 5} textAnchor="end" fill="var(--error)">
            target {targetText(metric)}
          </text>
        </g>
      )}
      {!vals.length && (
        <text x={(L + W - R) / 2} y={(T + H - B) / 2} textAnchor="middle" className="sw-chart-empty">
          No results yet for this split
        </text>
      )}
      {series.map((s) => (
        <g key={s.name}>
          {s.pts.length > 1 && (
            <polyline
              points={s.pts.map((p) => `${x(p.f)},${y(p.v)}`).join(' ')}
              fill="none"
              stroke={s.color}
              strokeWidth={2}
              strokeLinejoin="round"
            />
          )}
          {s.pts.map((p, i) => (
            <circle
              key={p.f}
              cx={x(p.f)}
              cy={y(p.v)}
              r={i === s.pts.length - 1 ? 4.5 : 3}
              fill={i === s.pts.length - 1 ? s.color : 'var(--white)'}
              stroke={s.color}
              strokeWidth={2}
            >
              <title>{`${s.name}: ${fmt(p.v, metric)}${metric.unit ? ` ${metric.unit}` : ''} at ${p.f}%`}</title>
            </circle>
          ))}
        </g>
      ))}
      <line x1={L} x2={L} y1={T} y2={H - B} stroke="var(--muted)" strokeWidth={1} />
    </svg>
  );
}

/* ------------------------------------------------------------------ page */

export default function SweepPage() {
  const [meta, setMeta] = useState<SweepMeta | null>(null);
  const [batches, setBatches] = useState<SweepBatch[]>([]);
  const [leaks, setLeaks] = useState<SweepLeak[]>([]);
  const [exps, setExps] = useState<SweepExperiment[]>([]);
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);

  const [ticked, setTicked] = useState<Set<string>>(new Set());
  const [bulkLabel, setBulkLabel] = useState('');
  const [bulkSplit, setBulkSplit] = useState('');
  const [showAdd, setShowAdd] = useState(false);
  const [annotatedOnly, setAnnotatedOnly] = useState(false);
  const [form, setForm] = useState({ name: '', source: 'ucu', capture: '1080p60', holder: 'v1', split: 'train', labels: '', sessions: '', ball_frames: '', player_frames: '', bounces: '' });

  const [filter, setFilter] = useState<SweepFilter>(EMPTY_FILTER);
  const [expName, setExpName] = useState('');
  const [expModel, setExpModel] = useState('');
  const [curExp, setCurExp] = useState<string | null>(null);
  const [curSplit, setCurSplit] = useState('test');
  const [paste, setPaste] = useState({ fraction: 100, text: '' });
  const [chartSplit, setChartSplit] = useState<Record<string, string>>({});
  const [chartMetric, setChartMetric] = useState<Record<string, string>>({});
  const [armed, setArmed] = useState<string | null>(null);
  const [models, setModels] = useState<SweepModel[]>([]);
  const [bench, setBench] = useState<SweepBenchRow[]>([]);
  const [expBase, setExpBase] = useState('');
  const [mform, setMform] = useState({ name: '', kind: 'pretrained' as 'pretrained' | 'finetuned', weights: '', imgsz: '640', base: '', run: '' });
  const [benchView, setBenchView] = useState({ metric: 'ball_f1', split: 'unseen' });

  const loadBatches = useCallback(
    () => getSweepBatches().then((d) => {
      setBatches(d.batches);
      setLeaks(d.leaks);
    }),
    []
  );
  const loadExps = useCallback(() => getSweepExperiments().then(setExps), []);
  const loadModels = useCallback(
    () => getSweepModels().then((d) => {
      setModels(d.models);
      setBench(d.benchmark);
    }),
    []
  );

  useEffect(() => {
    Promise.all([getSweepMeta().then(setMeta), loadBatches(), loadExps(), loadModels(), getSweepNotes().then(setNotes)])
      .catch((e) => toast.error('Could not load the sweep', { description: (e as Error).message }))
      .finally(() => setLoading(false));
  }, [loadBatches, loadExps, loadModels]);

  useEffect(() => {
    if (!armed) return;
    const t = window.setTimeout(() => setArmed(null), 3000);
    return () => window.clearTimeout(t);
  }, [armed]);

  const metricsBy = useMemo(() => new Map((meta?.metrics ?? []).map((m) => [m.key, m])), [meta]);
  const captureOptions = useMemo(() => {
    const known = meta?.captures ?? [];
    const extra = Array.from(new Set(batches.map((b) => b.capture).filter((c) => c && !known.some((k) => k.value === c))));
    return [...known, ...extra.sort().map((c) => ({ value: c, label: c }))];
  }, [meta, batches]);
  const labelOptions = useMemo(
    () => Array.from(new Set(batches.flatMap((b) => b.labels))).sort().map((l) => ({ value: l, label: l })),
    [batches]
  );
  const pool = useMemo(() => {
    const rows = batches.filter((b) => matches(b, filter));
    const sum = (k: CountField) => rows.reduce((a, b) => a + (b[k] ?? 0), 0);
    return { batches: rows.length, sessions: sum('sessions'), ball: sum('ball_frames'), player: sum('player_frames'), bounces: sum('bounces') };
  }, [batches, filter]);
  const splitSums = useMemo(
    () =>
      (meta?.splits ?? []).map((s) => {
        const rows = batches.filter((b) => b.split === s.value);
        return {
          ...s,
          count: rows.length,
          ball: rows.reduce((a, b) => a + (b.ball_frames ?? 0), 0),
          bounces: rows.reduce((a, b) => a + (b.bounces ?? 0), 0),
          annotated: rows.reduce((a, b) => a + (b.annotation?.done ?? 0), 0),
        };
      }),
    [meta, batches]
  );
  // Annotated batches first (most frames done on top), then the rest in the order they were added.
  const rows = useMemo(() => {
    const done = (b: SweepBatch) => b.annotation?.done ?? -1;
    const list = annotatedOnly ? batches.filter((b) => (b.annotation?.done ?? 0) > 0) : batches;
    return [...list].sort((a, b) => done(b) - done(a) || a.created_at.localeCompare(b.created_at));
  }, [batches, annotatedOnly]);
  const annotatedCount = batches.filter((b) => (b.annotation?.done ?? 0) > 0).length;
  const exp = exps.find((e) => e.id === curExp) ?? exps[0] ?? null;

  if (loading || !meta) {
    return (
      <div className="loader" style={{ padding: '40px 0' }}>
        <i></i>
        <i></i>
        <i></i>
      </div>
    );
  }

  /* ---------- actions ---------- */
  const replaceBatch = (b: SweepBatch) => setBatches((all) => all.map((x) => (x.id === b.id ? b : x)));
  const patchBatch = (id: string, body: Partial<SweepBatch>) =>
    updateSweepBatch(id, body).then((b) => {
      replaceBatch(b);
      loadBatches().catch(() => undefined);
      loadExps().catch(() => undefined);
    });

  const addBatch = (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    const num = (s: string) => (s.trim() === '' ? null : Number(s));
    createSweepBatch({
      name: form.name,
      source: form.source,
      capture: form.capture,
      holder: form.holder,
      split: form.split,
      labels: form.labels.split(',').map((s) => s.trim()).filter(Boolean),
      sessions: num(form.sessions),
      ball_frames: num(form.ball_frames),
      player_frames: num(form.player_frames),
      bounces: num(form.bounces),
    })
      .then(() => {
        toast.success('Batch saved');
        setForm((f) => ({ ...f, name: '', labels: '', sessions: '', ball_frames: '', player_frames: '', bounces: '' }));
        return loadBatches();
      })
      .catch((err) => toast.error('Could not save the batch', { description: (err as Error).message }))
      .finally(() => setBusy(false));
  };

  const runImport = () => {
    setBusy(true);
    importSweepClips()
      .then((r) => {
        toast.success(`${r.created} new, ${r.updated} refreshed`, {
          description: `${r.clips} recorded clips and ${r.jobs} uploaded-video annotation jobs checked. New ones start unassigned.`,
        });
        if (r.warning) toast.warning(r.warning);
        return loadBatches();
      })
      .catch((err) => toast.error('Could not import recordings', { description: (err as Error).message }))
      .finally(() => setBusy(false));
  };

  const bulk = (remove: boolean) => {
    if (!bulkLabel.trim()) return toast.error('Type a label first');
    setBusy(true);
    labelSweepBatches(Array.from(ticked), bulkLabel.trim(), remove)
      .then((r) => {
        toast.success(`${remove ? 'Removed from' : 'Added to'} ${r.changed} batch${r.changed === 1 ? '' : 'es'}`);
        return loadBatches();
      })
      .catch((err) => toast.error('Could not change labels', { description: (err as Error).message }))
      .finally(() => setBusy(false));
  };

  const bulkSetSplit = () => {
    if (!bulkSplit) return toast.error('Pick a split first');
    setBusy(true);
    Promise.all(Array.from(ticked).map((id) => updateSweepBatch(id, { split: bulkSplit })))
      .then((r) => {
        toast.success(`${r.length} batch${r.length === 1 ? '' : 'es'} moved to ${label(meta.splits, bulkSplit)}`);
        return Promise.all([loadBatches(), loadExps()]);
      })
      .catch((err) => toast.error('Could not move batches', { description: (err as Error).message }))
      .finally(() => setBusy(false));
  };

  const removeBatch = (b: SweepBatch) => {
    if (armed !== `b:${b.id}`) return setArmed(`b:${b.id}`);
    setArmed(null);
    deleteSweepBatch(b.id)
      .then(() => {
        setTicked((t) => {
          const s = new Set(t);
          s.delete(b.id);
          return s;
        });
        return Promise.all([loadBatches(), loadExps()]);
      })
      .catch((err) => toast.error('Could not delete', { description: (err as Error).message }));
  };

  const createExp = () => {
    if (!expName.trim()) return toast.error('Name the experiment first');
    setBusy(true);
    createSweepExperiment({ name: expName, model: expModel, filter, base_model: expBase || null })
      .then((e) => {
        setExps((all) => [...all, e]);
        setCurExp(e.id);
        setExpName('');
        toast.success('Experiment created', { description: 'Its results grid is in cell [4].' });
      })
      .catch((err) => toast.error('Could not create the experiment', { description: (err as Error).message }))
      .finally(() => setBusy(false));
  };

  const removeExp = (e: SweepExperiment) => {
    if (armed !== `e:${e.id}`) return setArmed(`e:${e.id}`);
    setArmed(null);
    deleteSweepExperiment(e.id)
      .then(() => setExps((all) => all.filter((x) => x.id !== e.id)))
      .catch((err) => toast.error('Could not delete', { description: (err as Error).message }));
  };

  const commitResult = (e: SweepExperiment, fraction: number, split: string, metrics: Record<string, unknown>) =>
    setSweepResults(e.id, fraction, split, metrics).then((r) => {
      setExps((all) =>
        all.map((x) => (x.id === e.id ? { ...x, runs: x.runs.map((run) => (run.fraction === fraction ? r.run : run)) } : x))
      );
      loadModels().catch(() => undefined);
      return r;
    });

  const savePaste = () => {
    if (!exp) return;
    let body: unknown;
    try {
      body = JSON.parse(paste.text);
    } catch {
      return toast.error('That is not valid JSON', { description: 'Paste the contents of a metrics JSON file.' });
    }
    if (!body || typeof body !== 'object' || Array.isArray(body)) return toast.error('Paste a JSON object');
    commitResult(exp, paste.fraction, curSplit, body as Record<string, unknown>)
      .then((r) => {
        toast.success(`Saved ${r.saved.length} value${r.saved.length === 1 ? '' : 's'}`, {
          description: r.ignored.length ? `Ignored: ${r.ignored.join(', ')}` : undefined,
        });
        setPaste((p) => ({ ...p, text: '' }));
      })
      .catch((err) => toast.error('Could not save results', { description: (err as Error).message }));
  };

  const commitBase = (modelId: string, split: string, metrics: Record<string, unknown>) =>
    setSweepModelResults(modelId, split, metrics).then((r) => Promise.all([loadExps(), loadModels()]).then(() => r));

  const addModel = (e: React.FormEvent) => {
    e.preventDefault();
    const [runExp, runFrac] = mform.run.split('|');
    setBusy(true);
    createSweepModel({
      name: mform.name,
      kind: mform.kind,
      weights: mform.weights.trim(),
      imgsz: Number(mform.imgsz) || 640,
      base: mform.kind === 'finetuned' ? mform.base || null : null,
      experiment: mform.kind === 'finetuned' && runExp ? runExp : null,
      fraction: mform.kind === 'finetuned' && runFrac ? Number(runFrac) : null,
    })
      .then((m) => {
        toast.success('Model saved', {
          description: m.weights_found ? undefined : `${m.weights} is not on the server yet. Copy it there before using it in live games.`,
        });
        setMform({ ...mform, name: '', weights: '', run: '' });
        return loadModels();
      })
      .catch((err) => toast.error('Could not save the model', { description: (err as Error).message }))
      .finally(() => setBusy(false));
  };

  const setLive = (m: SweepModel | null) =>
    (m ? activateSweepModel(m.id) : deactivateSweepModels())
      .then(() => {
        toast.success(m ? `${m.name} is now the live detector` : 'Back to the server default weights', {
          description: 'It loads when the next game or preview starts. Running games keep their weights.',
        });
        return loadModels();
      })
      .catch((err) => toast.error('Could not change the live detector', { description: (err as Error).message }));

  const removeModel = (m: SweepModel) => {
    if (armed !== `m:${m.id}`) return setArmed(`m:${m.id}`);
    setArmed(null);
    deleteSweepModel(m.id)
      .then(() => Promise.all([loadModels(), loadExps()]))
      .catch((err) => toast.error('Could not delete', { description: (err as Error).message }));
  };

  const toggleFilter = (k: keyof SweepFilter, v: string) =>
    setFilter((f) => ({ ...f, [k]: f[k].includes(v) ? f[k].filter((x) => x !== v) : [...f[k], v] }));
  const note = (k: string) => <Note k={k} text={notes[k] ?? ''} onSaved={(key, t) => setNotes((all) => ({ ...all, [key]: t }))} />;
  const gridCols = meta.metrics.filter((m) => (curSplit === 'run' ? m.group === 'cost' : m.group !== 'cost'));
  const splitTabs = [...meta.eval_splits.map((s) => ({ value: s, label: label(meta.splits, s) })), { value: 'run', label: 'Run cost' }];
  const filterText = (f: SweepFilter) => {
    const part = (vals: string[], opts?: { value: string; label: string }[]) =>
      vals.length ? vals.map((v) => (opts ? label(opts, v) : v)).join(' / ') : 'any';
    return `source ${part(f.source, meta.sources)} · capture ${part(f.capture, captureOptions)} · holder ${part(f.holder, meta.holders)}${f.labels.length ? ` · labels ${f.labels.join(' + ')}` : ''}`;
  };

  return (
    <>
      <SweepTabs />
      <div className="admin-topbar">
        <div>
          <h3>Volume sweep</h3>
          <p className="muted">
            Pick training data by source, capture quality, phone holder and your own labels. Each pick becomes an
            experiment trained at {meta.fractions.join(', ')}% of its pool and scored on the same val, test and unseen
            test splits.
          </p>
        </div>
        <div className="sw-row">
          <a className="btn btn-secondary" href={sweepExportUrl('notebook')}>
            Notebook (.ipynb)
          </a>
          <a className="btn btn-ghost" href={sweepExportUrl('results')}>
            Results CSV
          </a>
          <a className="btn btn-ghost" href={sweepExportUrl('batches')}>
            Batches CSV
          </a>
          <a className="btn btn-ghost" href={sweepExportUrl('models')}>
            Models CSV
          </a>
          <SweepShare />
        </div>
      </div>

      <div className="sw-nb">
        {/* [1] requirements */}
        <Cell
          n={1}
          tag="markdown"
          title="Requirements under test"
          lead={
            <p>
              Targets come from the proposal (README, section 8). Ball F1 is judged on the <b>unseen-condition test
              split</b>: a time of day or court condition not in training. Splits are cut <b>by session, never by
              frame</b>.
            </p>
          }
          note={note('requirements')}
        >
          <div className="pa-table-wrap">
            <table className="sw-table">
              <thead>
                <tr>
                  <th>Task</th>
                  <th>Metric</th>
                  <th>Target</th>
                  <th>Judged on</th>
                </tr>
              </thead>
              <tbody>
                {meta.groups.map((g) =>
                  meta.metrics
                    .filter((m) => m.group === g.group)
                    .map((m, i) => (
                      <tr key={m.key}>
                        <td>{i === 0 ? <b>{g.title}</b> : null}</td>
                        <td>
                          {m.label}
                          {m.unit ? ` (${m.unit})` : ''}
                        </td>
                        <td className={m.target == null ? 'muted' : 'sw-mono'}>{m.target == null ? 'report only' : targetText(m)}</td>
                        <td className="muted">
                          {g.group === 'cost' ? 'per run' : m.key === 'ball_f1' ? 'unseen test' : 'val, test, unseen'}
                        </td>
                      </tr>
                    ))
                )}
              </tbody>
            </table>
          </div>
        </Cell>

        {/* [2] registry */}
        <Cell
          n={2}
          tag="data"
          title="Data registry"
          lead={
            <>
              <p>
                One row per batch. <b>Import recordings</b> adds every recorded clip (each end and each trimmed segment)
                and every video you annotated from an upload, with its capture quality and the player frames marked done
                in Annotate. Annotated batches are listed first. Imported clips start <b>unassigned</b>,
                so put each one in a split. Ball frames and bounces are not labelled in the app: type those in, or add
                TrackNet and Roboflow sets by hand.
              </p>
              <p className="muted">A re-import refreshes only the values you have not edited.</p>
            </>
          }
          note={note('registry')}
        >
          <div className="sw-row">
            <button type="button" className="btn btn-secondary dp-small" disabled={busy} onClick={runImport}>
              Import recordings
            </button>
            <button type="button" className="btn btn-ghost dp-small" onClick={() => setShowAdd(!showAdd)} aria-expanded={showAdd}>
              {showAdd ? 'Close form' : 'Add batch by hand'}
            </button>
            <Link href="/dev/data" className="btn btn-ghost dp-small">
              Open Data prep
            </Link>
          </div>

          {showAdd && (
            <form className="sw-form" onSubmit={addBatch} autoComplete="off">
              <label>
                Name
                <input id="sw-f-name" required value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="TrackNet game 3, clips 1–40" />
              </label>
              {(
                [
                  ['source', meta.sources],
                  ['capture', captureOptions],
                  ['holder', meta.holders],
                  ['split', meta.splits],
                ] as const
              ).map(([k, opts]) => (
                <label key={k}>
                  {k[0].toUpperCase() + k.slice(1)}
                  <select id={`sw-f-${k}`} value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })}>
                    {opts.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
              {COUNTS.map((k) => (
                <label key={k}>
                  {k.replace('_', ' ')}
                  <input id={`sw-f-${k}`} inputMode="numeric" value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} />
                </label>
              ))}
              <label>
                Labels (comma separated)
                <input id="sw-f-labels" value={form.labels} onChange={(e) => setForm({ ...form, labels: e.target.value })} placeholder="dusk, rain-worn" />
              </label>
              <div className="sw-form-end">
                <button type="submit" className="btn btn-primary dp-small" disabled={busy}>
                  Save batch
                </button>
              </div>
            </form>
          )}

          {leaks.length > 0 && (
            <div className="sw-warn" role="alert">
              <b>Session leak.</b> {leaks.length} game{leaks.length === 1 ? ' has' : 's have'} clips in train and in an
              evaluation split: {leaks.map((l) => `${l.batches[0]?.split(' · ')[0] ?? l.game_id} (${l.splits.join(', ')})`).join('; ')}.
              Keep every clip of a game in one split.
            </div>
          )}

          <div className="sw-row sw-bulk">
            <label className="dp-check">
              <input type="checkbox" checked={annotatedOnly} onChange={(e) => setAnnotatedOnly(e.target.checked)} />
              Annotated only ({annotatedCount})
            </label>
            <span className="muted sw-hint">{ticked.size} ticked</span>
            <input value={bulkLabel} onChange={(e) => setBulkLabel(e.target.value)} placeholder="Label, e.g. dusk" aria-label="Label for ticked batches" />
            <button type="button" className="btn btn-ghost dp-small" disabled={busy || !ticked.size} onClick={() => bulk(false)}>
              Add label
            </button>
            <button type="button" className="btn btn-ghost dp-small" disabled={busy || !ticked.size} onClick={() => bulk(true)}>
              Remove label
            </button>
            <select value={bulkSplit} onChange={(e) => setBulkSplit(e.target.value)} aria-label="Split for ticked batches">
              <option value="">Move to split…</option>
              {meta.splits.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
            <button type="button" className="btn btn-ghost dp-small" disabled={busy || !ticked.size || !bulkSplit} onClick={bulkSetSplit}>
              Move
            </button>
          </div>

          <div className="pa-table-wrap">
            <table className="sw-table">
              <thead>
                <tr>
                  <th>
                    <input
                      type="checkbox"
                      aria-label="Tick all batches"
                      checked={rows.length > 0 && rows.every((b) => ticked.has(b.id))}
                      onChange={(e) => setTicked(e.target.checked ? new Set(rows.map((b) => b.id)) : new Set())}
                    />
                  </th>
                  <th>Batch</th>
                  <th>Annotated</th>
                  <th>Source</th>
                  <th>Capture</th>
                  <th>Holder</th>
                  <th>Split</th>
                  <th>Labels</th>
                  <th className="num">Sessions</th>
                  <th className="num">Ball fr.</th>
                  <th className="num">Player fr.</th>
                  <th className="num">Bounces</th>
                  <th>
                    <span className="sr-only">Delete</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {batches.length === 0 && (
                  <tr>
                    <td colSpan={13} className="muted sw-wrap">
                      No batches yet. Import your recordings, or add a TrackNet or Roboflow set by hand. Put at least one
                      batch in each of val, test and unseen test before you train.
                    </td>
                  </tr>
                )}
                {batches.length > 0 && rows.length === 0 && (
                  <tr>
                    <td colSpan={13} className="muted sw-wrap">
                      No batch has annotated frames yet. Mark frames done in Annotate, then press Import recordings.
                    </td>
                  </tr>
                )}
                {rows.map((b) => (
                  <tr key={b.id} className={ticked.has(b.id) ? 'sel' : undefined}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`Tick ${b.name}`}
                        checked={ticked.has(b.id)}
                        onChange={(e) =>
                          setTicked((t) => {
                            const s = new Set(t);
                            if (e.target.checked) s.add(b.id);
                            else s.delete(b.id);
                            return s;
                          })
                        }
                      />
                    </td>
                    <td className="sw-name">
                      <b>{b.name}</b>
                      {b.set_status && b.set_status !== 'ready' && <span className="sw-drift">{b.set_status}</span>}
                      {b.clip_ref && (
                        <Link href={`/dev/games/${b.clip_ref.game_id}`} className="muted">
                          game
                        </Link>
                      )}
                    </td>
                    <td>
                      {b.annotation ? (
                        <Link
                          href={`/dev/annotate/${b.annotation.job_id}`}
                          className={`sw-ann ${b.annotation.done === 0 ? 'none' : b.annotation.done >= b.annotation.total ? 'full' : 'part'}`}
                          title={`Open "${b.annotation.name || 'annotation job'}" in Annotate`}
                        >
                          {b.annotation.status === 'ready' ? `${b.annotation.done}/${b.annotation.total} done` : b.annotation.status}
                        </Link>
                      ) : b.set_status ? (
                        <span className="muted sw-hint">{b.labelled.length ? `labels ${b.labelled.join(', ')}` : '—'}</span>
                      ) : b.clip_ref ? (
                        <Link href="/dev/data" className="muted sw-hint" title="Create an annotation job in Data prep">
                          no job
                        </Link>
                      ) : (
                        <span className="muted sw-hint">—</span>
                      )}
                    </td>
                    <td>{label(meta.sources, b.source)}</td>
                    <td>
                      <select value={b.capture} onChange={(e) => patchBatch(b.id, { capture: e.target.value }).catch((err) => toast.error((err as Error).message))} aria-label={`Capture of ${b.name}`}>
                        <option value="">unknown</option>
                        {captureOptions.map((o) => (
                          <option key={o.value} value={o.value}>
                            {o.label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <select value={b.holder} onChange={(e) => patchBatch(b.id, { holder: e.target.value }).catch((err) => toast.error((err as Error).message))} aria-label={`Holder of ${b.name}`}>
                        <option value="">not set</option>
                        {meta.holders.map((o) => (
                          <option key={o.value} value={o.value}>
                            {o.label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <select className={`sw-split sw-split-${b.split}`} value={b.split} onChange={(e) => patchBatch(b.id, { split: e.target.value }).catch((err) => toast.error((err as Error).message))} aria-label={`Split of ${b.name}`}>
                        {meta.splits.map((o) => (
                          <option key={o.value} value={o.value}>
                            {o.label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      {b.labels.map((l) => (
                        <span key={l} className="sw-label">
                          {l}
                        </span>
                      ))}
                    </td>
                    {COUNTS.map((k) => (
                      <td key={k} className="num">
                        <NumCell value={b[k]} ariaLabel={`${k.replace('_', ' ')} of ${b.name}`} onCommit={(v) => patchBatch(b.id, { [k]: v })} />
                      </td>
                    ))}
                    <td>
                      <button type="button" className="btn btn-ghost dp-small danger" onClick={() => removeBatch(b)}>
                        {armed === `b:${b.id}` ? 'Confirm delete' : 'Delete'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="sw-sums">
            {splitSums.map((s) => (
              <span key={s.value}>
                <span className={`sw-pill sw-split-${s.value}`}>{s.label}</span> <b>{n(s.annotated)}</b> annotated fr · {n(s.ball)} ball fr ·{' '}
                {n(s.bounces)} bounces ·{' '}
                {s.count} batch{s.count === 1 ? '' : 'es'}
              </span>
            ))}
          </div>
        </Cell>

        {/* [3] selection */}
        <Cell
          n={3}
          tag="select"
          title="Choose training data"
          lead={
            <p>
              Only <b>train</b> batches feed the pool. Val, test and unseen batches stay fixed for every experiment, so
              results compare fairly. An empty row means any value. A batch must carry <b>every</b> label you pick.
            </p>
          }
          note={note('selection')}
        >
          <div className="sw-filters">
            <span className="sw-k">source</span>
            <Chips options={meta.sources} chosen={filter.source} onToggle={(v) => toggleFilter('source', v)} />
            <span className="sw-k">capture</span>
            <Chips options={captureOptions} chosen={filter.capture} onToggle={(v) => toggleFilter('capture', v)} />
            <span className="sw-k">holder</span>
            <Chips options={meta.holders} chosen={filter.holder} onToggle={(v) => toggleFilter('holder', v)} />
            <span className="sw-k">labels</span>
            <Chips options={labelOptions} chosen={filter.labels} onToggle={(v) => toggleFilter('labels', v)} empty="No labels yet. Add them in the registry." />
          </div>
          <div className="sw-sums">
            <span><b>{n(pool.ball)}</b> ball frames</span>
            <span><b>{n(pool.player)}</b> player frames</span>
            <span><b>{n(pool.bounces)}</b> bounces</span>
            <span><b>{pool.batches}</b> train batch{pool.batches === 1 ? '' : 'es'} · {n(pool.sessions)} sessions</span>
          </div>
          <div className="pa-table-wrap">
            <table className="sw-table sw-narrow">
              <thead>
                <tr>
                  <th className="num">Volume</th>
                  <th className="num">Ball frames</th>
                  <th className="num">Player frames</th>
                  <th className="num">Bounces</th>
                </tr>
              </thead>
              <tbody>
                {meta.fractions.map((f) => (
                  <tr key={f}>
                    <td className="num">{f}%</td>
                    <td className="num">{n((pool.ball * f) / 100)}</td>
                    <td className="num">{n((pool.player * f) / 100)}</td>
                    <td className="num">{n((pool.bounces * f) / 100)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="sw-row">
            <input className="sw-grow" value={expName} onChange={(e) => setExpName(e.target.value)} placeholder="Experiment name, e.g. UCU 1080p60 v2 holder" aria-label="Experiment name" />
            <select value={expBase} onChange={(e) => setExpBase(e.target.value)} aria-label="Pretrained base model">
              <option value="">Base model: none</option>
              {models.filter((m) => m.kind === 'pretrained').map((m) => (
                <option key={m.id} value={m.id}>
                  Base: {m.name}
                </option>
              ))}
            </select>
            <input value={expModel} onChange={(e) => setExpModel(e.target.value)} placeholder="Training notes, e.g. 50 epochs, 640" aria-label="Training notes" />
            <button type="button" className="btn btn-primary dp-small" disabled={busy} onClick={createExp}>
              Create experiment
            </button>
          </div>
          {exps.length === 0 ? (
            <p className="muted sw-empty">
              No experiments yet. Pick filters, name the experiment and create it. It keeps the pool size from that
              moment, so later batches do not change old results.
            </p>
          ) : (
            <ul className="sw-exps">
              {exps.map((e, i) => (
                <li key={e.id}>
                  <Swatch i={i} />
                  <div className="sw-grow">
                    <b>
                      {e.name}
                      {e.model ? ` · ${e.model}` : ''}
                    </b>
                    <span className="muted">
                      {e.base_model ? `fine-tunes ${e.base_model.name} · ` : 'no base model · '}
                      {filterText(e.filter)} · pool {n(e.pool.ball)} ball fr, {n(e.pool.player)} player fr
                    </span>
                    {e.pool_now && (
                      <span className="sw-drift">
                        The pool is now {n(e.pool_now.ball)} ball frames. Create a new experiment to train on it.
                      </span>
                    )}
                  </div>
                  <button type="button" className="btn btn-ghost dp-small danger" onClick={() => removeExp(e)}>
                    {armed === `e:${e.id}` ? 'Confirm delete' : 'Delete'}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Cell>

        {/* [4] results grid */}
        <Cell
          n={4}
          tag="results"
          title="Results by volume and split"
          lead={
            <p>
              Pick an experiment and a split, then type each run&apos;s numbers. A cell saves when you leave it. Green
              meets the target and red misses it. You can also paste a metrics JSON file, such as
              <code> results/eval/evaluation_metrics.json</code>, or record results from the server with
              <code> python manage.py sweep_result</code>.
            </p>
          }
          note={note('results')}
        >
          {!exp ? (
            <p className="muted sw-empty">Create an experiment in cell [3] to get a results grid: one row per volume, one column per metric.</p>
          ) : (
            <>
              <div className="sw-tabs" role="tablist" aria-label="Experiment">
                {exps.map((e, i) => (
                  <button key={e.id} type="button" role="tab" aria-selected={e.id === exp.id} className="sw-tab" onClick={() => setCurExp(e.id)}>
                    <Swatch i={i} /> {e.name}
                  </button>
                ))}
              </div>
              <div className="sw-tabs" role="tablist" aria-label="Split">
                {splitTabs.map((s) => (
                  <button key={s.value} type="button" role="tab" aria-selected={curSplit === s.value} className="sw-tab" onClick={() => setCurSplit(s.value)}>
                    {s.label}
                  </button>
                ))}
              </div>
              <div className="pa-table-wrap">
                <table className="sw-table">
                  <thead>
                    <tr>
                      <th className="num">Volume</th>
                      <th className="num">Ball fr.</th>
                      {gridCols.map((m) => (
                        <th key={m.key} className="num">
                          {m.label}
                          {m.unit ? ` (${m.unit})` : ''}
                          {m.target != null && <span className="sw-target">{targetText(m)}</span>}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {exp.base_model ? (
                      <tr className="sw-base-row">
                        <td className="num">0%</td>
                        <td className="num muted" title={`${exp.base_model.name}, not fine-tuned`}>pretrained</td>
                        {gridCols.map((m) => {
                          const base = exp.base_model!;
                          const v = base.metrics?.[curSplit]?.[m.key];
                          return (
                            <td key={m.key} className="num">
                              <NumCell
                                value={v}
                                decimals={(x) => fmt(x, m)}
                                className={curSplit === 'val' ? '' : passState(m, v)}
                                ariaLabel={`${m.label}, ${base.name} not fine-tuned, ${curSplit}`}
                                onCommit={(nv) => commitBase(base.id, curSplit, { [m.key]: nv })}
                              />
                            </td>
                          );
                        })}
                      </tr>
                    ) : (
                      <tr>
                        <td colSpan={gridCols.length + 2} className="muted sw-wrap">
                          No base model, so there is no 0% baseline row. Pick a pretrained base when you create an
                          experiment to score it before fine-tuning.
                        </td>
                      </tr>
                    )}
                    {exp.runs.map((r) => (
                      <tr key={r.fraction}>
                        <td className="num">{r.fraction}%</td>
                        <td className="num muted">{n(r.frames.ball)}</td>
                        {gridCols.map((m) => {
                          const v = r.metrics?.[curSplit]?.[m.key];
                          return (
                            <td key={m.key} className="num">
                              <NumCell
                                value={v}
                                decimals={(x) => fmt(x, m)}
                                className={curSplit === 'val' ? '' : passState(m, v)}
                                ariaLabel={`${m.label}, ${r.fraction}% volume, ${curSplit}`}
                                onCommit={(nv) => commitResult(exp, r.fraction, curSplit, { [m.key]: nv })}
                              />
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <details className="sw-paste">
                <summary>Paste a metrics JSON into this split</summary>
                <div className="sw-row">
                  <select value={paste.fraction} onChange={(e) => setPaste({ ...paste, fraction: Number(e.target.value) })} aria-label="Volume">
                    {meta.fractions.map((f) => (
                      <option key={f} value={f}>
                        {f}% volume
                      </option>
                    ))}
                  </select>
                  <span className="muted sw-hint">
                    into <b>{exp.name}</b> · {splitTabs.find((s) => s.value === curSplit)?.label}
                  </span>
                </div>
                <textarea
                  value={paste.text}
                  onChange={(e) => setPaste({ ...paste, text: e.target.value })}
                  aria-label="Metrics JSON"
                  placeholder='{"ball_f1_5px": 0.83, "median_bounce_error_cm": 12.4, "call_agreement_pct": 86}'
                />
                <div className="sw-row">
                  <button type="button" className="btn btn-secondary dp-small" disabled={!paste.text.trim()} onClick={savePaste}>
                    Save results
                  </button>
                </div>
              </details>
            </>
          )}
        </Cell>

        {/* [5..8] one cell per requirement group */}
        {meta.groups.map((g, gi) => {
          const groupMetrics = meta.metrics.filter((m) => m.group === g.group);
          const splits = g.group === 'cost' ? ['run'] : meta.eval_splits;
          return (
            <Cell
              key={g.group}
              n={5 + gi}
              tag="plot"
              title={g.title}
              lead={
                <>
                  <p>{g.lead}</p>
                  {g.group !== 'cost' && <p className="muted">Charts open on the unseen test split. Switch the split per chart.</p>}
                </>
              }
              note={note(g.group)}
            >
              <div className="sw-charts">
                {g.charts.map((def, ci) => {
                  const key = `${g.group}${ci}`;
                  const m = metricsBy.get(chartMetric[key] ?? def) ?? groupMetrics[0];
                  const split = g.group === 'cost' ? 'run' : chartSplit[key] ?? 'unseen';
                  return (
                    <div key={key} className="sw-chartbox">
                      <div className="sw-row">
                        <select value={m.key} onChange={(e) => setChartMetric({ ...chartMetric, [key]: e.target.value })} aria-label="Metric">
                          {groupMetrics.map((x) => (
                            <option key={x.key} value={x.key}>
                              {x.label}
                            </option>
                          ))}
                        </select>
                        {g.group !== 'cost' && (
                          <select value={split} onChange={(e) => setChartSplit({ ...chartSplit, [key]: e.target.value })} aria-label="Split">
                            {meta.eval_splits.map((s) => (
                              <option key={s} value={s}>
                                {label(meta.splits, s)}
                              </option>
                            ))}
                          </select>
                        )}
                      </div>
                      <Chart metric={m} split={split} exps={exps} fractions={meta.fractions} />
                      {exps.length > 0 && (
                        <div className="sw-legend">
                          {exps.map((e, i) => (
                            <span key={e.id}>
                              <Swatch i={i} /> {e.name}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
              <div className="pa-table-wrap">
                <table className="sw-table">
                  <thead>
                    <tr>
                      <th>Experiment at 100%</th>
                      <th>Split</th>
                      {groupMetrics.map((m) => (
                        <th key={m.key} className="num">
                          {m.label}
                          {m.unit ? ` (${m.unit})` : ''}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {exps.length === 0 && (
                      <tr>
                        <td colSpan={groupMetrics.length + 2} className="muted">
                          Empty until an experiment has results.
                        </td>
                      </tr>
                    )}
                    {exps.map((e, i) => {
                      const full = e.runs.find((r) => r.fraction === 100);
                      return splits.map((s) => (
                        <tr key={`${e.id}-${s}`}>
                          <td>
                            <Swatch i={i} /> {e.name}
                          </td>
                          <td className="sw-mono">{s === 'run' ? 'run' : label(meta.splits, s)}</td>
                          {groupMetrics.map((m) => {
                            const v = full?.metrics?.[s]?.[m.key];
                            return (
                              <td key={m.key} className={`num ${s === 'val' ? '' : passState(m, v)}`}>
                                {v == null ? '–' : fmt(v, m)}
                              </td>
                            );
                          })}
                        </tr>
                      ));
                    })}
                  </tbody>
                </table>
              </div>
            </Cell>
          );
        })}

        {/* [9] models */}
        <Cell
          n={5 + meta.groups.length}
          tag="models"
          title="Models: swap and benchmark"
          lead={
            <>
              <p>
                Register each set of weights. A <b>pretrained</b> model is scored as it is: that score is the 0% point of
                every experiment that fine-tunes from it. A <b>fine-tuned</b> model points at the run that made it, so
                its scores come from the results grid and the benchmark compares it with its base on the same splits.
              </p>
              <p className="muted">
                <b>Use in live games</b> swaps the detector from the next game or preview that starts. Running games
                keep their weights. Weights paths are on the server, relative to the backend folder.
              </p>
            </>
          }
          note={note('models')}
        >
          <form className="sw-form" onSubmit={addModel} autoComplete="off">
            <label>
              Name
              <input id="sw-m-name" required value={mform.name} onChange={(e) => setMform({ ...mform, name: e.target.value })} placeholder="yolov8s COCO" />
            </label>
            <label>
              Kind
              <select id="sw-m-kind" value={mform.kind} onChange={(e) => setMform({ ...mform, kind: e.target.value as 'pretrained' | 'finetuned' })}>
                <option value="pretrained">Pretrained</option>
                <option value="finetuned">Fine-tuned</option>
              </select>
            </label>
            <label>
              Weights (.pt on the server)
              <input id="sw-m-weights" required value={mform.weights} onChange={(e) => setMform({ ...mform, weights: e.target.value })} placeholder="yolov8s.pt or models/clear_ball_v2.pt" />
            </label>
            <label>
              Input size
              <input id="sw-m-imgsz" inputMode="numeric" value={mform.imgsz} onChange={(e) => setMform({ ...mform, imgsz: e.target.value })} />
            </label>
            {mform.kind === 'finetuned' && (
              <>
                <label>
                  Made by run
                  <select id="sw-m-run" value={mform.run} onChange={(e) => setMform({ ...mform, run: e.target.value })}>
                    <option value="">Not from a sweep run</option>
                    {exps.flatMap((x) =>
                      x.runs.map((r) => (
                        <option key={`${x.id}|${r.fraction}`} value={`${x.id}|${r.fraction}`}>
                          {x.name} · {r.fraction}%
                        </option>
                      ))
                    )}
                  </select>
                </label>
                <label>
                  Base model
                  <select id="sw-m-base" value={mform.base} onChange={(e) => setMform({ ...mform, base: e.target.value })}>
                    <option value="">{mform.run ? "The experiment's base" : 'None'}</option>
                    {models.filter((m) => m.kind === 'pretrained').map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name}
                      </option>
                    ))}
                  </select>
                </label>
              </>
            )}
            <div className="sw-form-end">
              <button type="submit" className="btn btn-primary dp-small" disabled={busy}>
                Save model
              </button>
            </div>
          </form>

          <div className="pa-table-wrap">
            <table className="sw-table">
              <thead>
                <tr>
                  <th>Model</th>
                  <th>Kind</th>
                  <th>Weights</th>
                  <th>From</th>
                  <th>Live games</th>
                  <th>
                    <span className="sr-only">Delete</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {models.length === 0 && (
                  <tr>
                    <td colSpan={6} className="muted sw-wrap">
                      No models yet. Start with the pretrained weights you fine-tune from, such as yolov8n.pt or
                      yolov8s.pt, then add each fine-tuned file after training.
                    </td>
                  </tr>
                )}
                {models.map((m) => (
                  <tr key={m.id}>
                    <td>
                      <b>{m.name}</b>
                    </td>
                    <td>
                      <span className={`sw-pill ${m.kind === 'finetuned' ? 'sw-split-train' : 'sw-split-val'}`}>{m.kind === 'finetuned' ? 'fine-tuned' : 'pretrained'}</span>
                    </td>
                    <td className="sw-mono">
                      {m.weights} · {m.imgsz}
                      {!m.weights_found && <span className="sw-drift"> not on server</span>}
                    </td>
                    <td className="muted">
                      {m.kind === 'finetuned'
                        ? `${m.experiment ? `${m.experiment.name} · ${m.fraction}%` : 'outside the sweep'}${m.base ? ` · base ${m.base.name}` : ''}`
                        : 'scored as is'}
                    </td>
                    <td>
                      {m.active ? (
                        <span className="sw-row">
                          <span className="status-chip analysis-done">Live detector</span>
                          <button type="button" className="btn btn-ghost dp-small" onClick={() => setLive(null)}>
                            Use default
                          </button>
                        </span>
                      ) : (
                        <button type="button" className="btn btn-ghost dp-small" disabled={!m.weights_found} onClick={() => setLive(m)}>
                          Use in live games
                        </button>
                      )}
                    </td>
                    <td>
                      <button type="button" className="btn btn-ghost dp-small danger" onClick={() => removeModel(m)}>
                        {armed === `m:${m.id}` ? 'Confirm delete' : 'Delete'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {models.some((m) => m.kind === 'pretrained' && m.metrics_source === 'own') && (
            <>
              <h4 className="sw-sub">Pretrained scores</h4>
              <div className="sw-tabs" role="tablist" aria-label="Split">
                {splitTabs.map((s) => (
                  <button key={s.value} type="button" role="tab" aria-selected={curSplit === s.value} className="sw-tab" onClick={() => setCurSplit(s.value)}>
                    {s.label}
                  </button>
                ))}
              </div>
              <div className="pa-table-wrap">
                <table className="sw-table">
                  <thead>
                    <tr>
                      <th>Pretrained model</th>
                      {gridCols.map((m) => (
                        <th key={m.key} className="num">
                          {m.label}
                          {m.unit ? ` (${m.unit})` : ''}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {models.filter((m) => m.kind === 'pretrained').map((pm) => (
                      <tr key={pm.id}>
                        <td>{pm.name}</td>
                        {gridCols.map((m) => {
                          const v = pm.metrics?.[curSplit]?.[m.key];
                          return (
                            <td key={m.key} className="num">
                              <NumCell
                                value={v}
                                decimals={(x) => fmt(x, m)}
                                className={curSplit === 'val' ? '' : passState(m, v)}
                                ariaLabel={`${m.label}, ${pm.name}, ${curSplit}`}
                                onCommit={(nv) => commitBase(pm.id, curSplit, { [m.key]: nv })}
                              />
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}

          <h4 className="sw-sub">Fine-tuned vs pretrained</h4>
          <div className="sw-row">
            <select value={benchView.metric} onChange={(e) => setBenchView({ ...benchView, metric: e.target.value })} aria-label="Benchmark metric">
              {meta.metrics.map((m) => (
                <option key={m.key} value={m.key}>
                  {m.label}
                </option>
              ))}
            </select>
            <select value={benchView.split} onChange={(e) => setBenchView({ ...benchView, split: e.target.value })} aria-label="Benchmark split">
              {splitTabs.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
          </div>
          {(() => {
            const m = metricsBy.get(benchView.metric)!;
            const rows = bench.filter((b) => b.metric === benchView.metric && b.split === benchView.split);
            if (!rows.length)
              return (
                <p className="muted sw-empty">
                  No pairs to compare yet. Add a fine-tuned model with a base, and give both a score for this metric
                  and split.
                </p>
              );
            const lowerBetter = m.dir === 'max' || m.key === 'train_min' || m.key === 'size_mb';
            const top = m.max ?? (Math.max(...rows.flatMap((r) => [r.pretrained ?? 0, r.finetuned ?? 0]), m.target ?? 0) * 1.1 || 1);
            return (
              <div className="sw-bench">
                {rows.map((r) => {
                  const better = r.delta == null ? null : lowerBetter ? r.delta < 0 : r.delta > 0;
                  return (
                    <div key={r.model_id} className="sw-bench-row">
                      <div className="sw-bench-name">
                        <b>{r.model}</b>
                        <span className="muted">vs {r.base}</span>
                      </div>
                      <div className="sw-bench-bars">
                        {(
                          [
                            ['pretrained', r.pretrained, 'var(--muted)'],
                            ['fine-tuned', r.finetuned, 'var(--primary)'],
                          ] as const
                        ).map(([lbl, v, c]) => (
                          <div key={lbl} className="sw-bar-line">
                            <span className="sw-bar-label">{lbl}</span>
                            <span className="sw-bar-track">
                              {v != null && <span className="sw-bar" style={{ width: `${Math.min(100, (v / top) * 100)}%`, background: c }} />}
                              {m.target != null && <span className="sw-bar-target" style={{ left: `${Math.min(100, (m.target / top) * 100)}%` }} title={`target ${targetText(m)}`} />}
                            </span>
                            <span className={`sw-mono sw-bar-val ${passState(m, v ?? undefined)}`}>{v == null ? '–' : fmt(v, m)}</span>
                          </div>
                        ))}
                      </div>
                      <span className={`sw-delta ${better == null ? '' : better ? 'pass' : 'fail'}`}>
                        {r.delta == null ? 'no pair' : `${r.delta > 0 ? '+' : ''}${fmt(r.delta, m)}${m.unit ? ` ${m.unit}` : ''}`}
                      </span>
                    </div>
                  );
                })}
              </div>
            );
          })()}
        </Cell>
      </div>
    </>
  );
}
