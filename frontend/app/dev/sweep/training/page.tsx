'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { toast } from 'sonner';
import SweepTabs from '@/components/SweepTabs';
import {
  deleteSweepBatch,
  deleteTraining,
  getSweepBatches,
  getSweepExperiments,
  getSweepMeta,
  getTrainingJob,
  getTrainingJobs,
  importSweepSetUrl,
  resumeTraining,
  startTraining,
  stopTraining,
  uploadSweepSet,
  SweepBatch,
  SweepExperiment,
  SweepMeta,
  TrainEpoch,
  TrainJob,
  TrainTarget,
} from '@/lib/api';
import { formatWhen } from '@/lib/game-format';

/* Training tab: fine-tune an experiment's base model at every fraction on the server GPU,
   watch it, and add public datasets as batches. Scores land in the Notebook tab. */

const TARGETS: { value: TrainTarget; label: string; classes: string[]; hint: string }[] = [
  { value: 'player', label: 'Players', classes: ['player'], hint: 'Player boxes from Annotate and public sets that label players.' },
  { value: 'ball', label: 'Ball', classes: ['ball'], hint: 'Only public sets label the ball today (TrackNet, Roboflow).' },
  { value: 'both', label: 'Ball and players', classes: ['ball', 'player'], hint: 'Only batches that label both classes.' },
];
const ACTIVE = ['queued', 'running', 'paused'];
const STATUS_CHIP: Record<TrainJob['status'], string> = {
  queued: 'analysis-none',
  running: 'analysis-running',
  paused: 'status-pending',
  stopped: 'analysis-none',
  done: 'analysis-done',
  failed: 'analysis-failed',
};
const eligible = (b: SweepBatch, classes: string[]) => classes.every((c) => b.labelled?.includes(c));

/** mAP50 and box loss per epoch across both phases, one panel per fraction. */
function EpochChart({ rows }: { rows: TrainEpoch[] }) {
  const W = 320, H = 150, L = 34, R = 34, T = 10, B = 24;
  const pts = rows.map((r, i) => ({ i, ...r }));
  const n = Math.max(pts.length - 1, 1);
  const x = (i: number) => L + (i / n) * (W - L - R);
  const maxLoss = Math.max(...pts.map((p) => p.box_loss ?? 0), 0.001);
  const yMap = (v: number) => T + (1 - v) * (H - T - B);
  const yLoss = (v: number) => T + (1 - v / maxLoss) * (H - T - B);
  const line = (key: 'map50' | 'box_loss', y: (v: number) => number) =>
    pts.filter((p) => p[key] != null).map((p) => `${x(p.i)},${y(p[key] as number)}`).join(' ');
  const s2 = pts.findIndex((p) => p.phase === 's2');
  return (
    <svg className="sw-chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="mAP50 and box loss per epoch">
      {[0, 0.5, 1].map((t) => (
        <g key={t}>
          <line x1={L} x2={W - R} y1={yMap(t)} y2={yMap(t)} stroke="var(--border)" />
          <text x={L - 4} y={yMap(t) + 4} textAnchor="end">{t.toFixed(1)}</text>
        </g>
      ))}
      <text x={W - R + 4} y={T + 8}>{maxLoss.toFixed(2)}</text>
      <text x={W - R + 4} y={H - B + 4}>0</text>
      {s2 > 0 && (
        <g>
          <line x1={x(s2 - 0.5)} x2={x(s2 - 0.5)} y1={T} y2={H - B} stroke="var(--muted)" strokeDasharray="3 3" />
          <text x={x(s2 - 0.5) + 4} y={T + 8}>full network</text>
        </g>
      )}
      <polyline points={line('box_loss', yLoss)} fill="none" stroke="var(--secondary)" strokeWidth={1.5} />
      <polyline points={line('map50', yMap)} fill="none" stroke="var(--primary)" strokeWidth={2} />
      <text x={(L + W - R) / 2} y={H - 4} textAnchor="middle">epoch 1–{pts.length}</text>
    </svg>
  );
}

export default function TrainingPage() {
  const [meta, setMeta] = useState<SweepMeta | null>(null);
  const [exps, setExps] = useState<SweepExperiment[]>([]);
  const [batches, setBatches] = useState<SweepBatch[]>([]);
  const [jobs, setJobs] = useState<TrainJob[]>([]);
  const [gpuBusy, setGpuBusy] = useState('');
  const [open, setOpen] = useState<string | null>(null);
  const [detail, setDetail] = useState<TrainJob | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [armed, setArmed] = useState<string | null>(null);

  const [expId, setExpId] = useState('');
  const [target, setTarget] = useState<TrainTarget>('player');
  const [fractions, setFractions] = useState<number[]>([]);
  const [hp, setHp] = useState({ epochs_frozen: '15', epochs_full: '35', imgsz: '', batch: '16', patience: '20' });
  const [rescore, setRescore] = useState(false);

  const [setForm, setSetForm] = useState({ name: '', source: 'roboflow', split: 'train', url: '' });
  const [file, setFile] = useState<File | null>(null);
  const [uploadPct, setUploadPct] = useState<number | null>(null);

  const loadJobs = useCallback(
    () => getTrainingJobs().then((d) => {
      setJobs(d.jobs);
      setGpuBusy(d.gpu_busy);
    }),
    []
  );
  const loadBatches = useCallback(() => getSweepBatches().then((d) => setBatches(d.batches)), []);

  useEffect(() => {
    Promise.all([
      getSweepMeta().then((m) => {
        setMeta(m);
        setFractions(m.fractions);
      }),
      getSweepExperiments().then(setExps),
      loadBatches(),
      loadJobs(),
    ])
      .catch((e) => toast.error('Could not load training', { description: (e as Error).message }))
      .finally(() => setLoading(false));
  }, [loadBatches, loadJobs]);

  const active = jobs.some((j) => ACTIVE.includes(j.status));
  const processing = batches.some((b) => b.set_status === 'downloading' || b.set_status === 'processing');
  useEffect(() => {
    if (!active && !processing && !open) return;
    const t = window.setInterval(() => {
      if (active) loadJobs().catch(() => undefined);
      if (processing) loadBatches().catch(() => undefined);
      if (open) getTrainingJob(open).then(setDetail).catch(() => undefined);
    }, 3000);
    return () => window.clearInterval(t);
  }, [active, processing, open, loadJobs, loadBatches]);

  useEffect(() => {
    if (!open) return setDetail(null);
    getTrainingJob(open).then(setDetail).catch(() => setDetail(null));
  }, [open]);

  useEffect(() => {
    if (!armed) return;
    const t = window.setTimeout(() => setArmed(null), 3000);
    return () => window.clearTimeout(t);
  }, [armed]);

  const exp = exps.find((e) => e.id === expId) ?? null;
  const classes = TARGETS.find((t) => t.value === target)!.classes;
  const plan = useMemo(() => {
    if (!exp) return null;
    // The pool's batches were fixed when the experiment was created.
    const poolIds = new Set(exp.pool_batch_ids);
    const inPool = batches.filter((b) => poolIds.has(b.id));
    const evalCount = (s: string) => batches.filter((b) => b.split === s && eligible(b, classes)).length;
    return {
      train: inPool.filter((b) => eligible(b, classes)).length,
      skipped: inPool.filter((b) => !eligible(b, classes)).map((b) => b.name),
      val: evalCount('val'),
      test: evalCount('test'),
      unseen: evalCount('unseen'),
    };
  }, [exp, batches, classes]);

  if (loading || !meta) {
    return (
      <div className="loader" style={{ padding: '40px 0' }}>
        <i></i>
        <i></i>
        <i></i>
      </div>
    );
  }

  const start = () => {
    if (!exp) return toast.error('Pick an experiment');
    setBusy(true);
    const num = (v: string) => (v.trim() === '' ? undefined : Number(v));
    startTraining(exp.id, {
      target,
      fractions,
      epochs_frozen: num(hp.epochs_frozen),
      epochs_full: num(hp.epochs_full),
      imgsz: num(hp.imgsz) ?? null,
      batch: num(hp.batch),
      patience: num(hp.patience),
      rescore_base: rescore,
    })
      .then((j) => {
        toast.success('Training queued', { description: gpuBusy ? `It waits: ${gpuBusy}` : 'It starts in a few seconds.' });
        setOpen(j.id);
        return loadJobs();
      })
      .catch((e) => toast.error('Could not start training', { description: (e as Error).message }))
      .finally(() => setBusy(false));
  };

  const act = (fn: () => Promise<unknown>, done: string) =>
    fn()
      .then(() => {
        toast.success(done);
        return loadJobs();
      })
      .catch((e) => toast.error((e as Error).message));

  const addSet = (e: React.FormEvent) => {
    e.preventDefault();
    if (!file && !setForm.url.trim()) return toast.error('Choose a ZIP file or paste an https link to one');
    setBusy(true);
    const done = () => {
      toast.success('Dataset added', { description: 'It is being unpacked and indexed. Its row updates when ready.' });
      setFile(null);
      setSetForm({ ...setForm, name: '', url: '' });
      return loadBatches();
    };
    const p = file
      ? (() => {
          const fd = new FormData();
          fd.append('file', file);
          fd.append('name', setForm.name || file.name.replace(/\.zip$/i, ''));
          fd.append('source', setForm.source);
          fd.append('split', setForm.split);
          setUploadPct(0);
          return uploadSweepSet(fd, setUploadPct);
        })()
      : importSweepSetUrl({ url: setForm.url.trim(), name: setForm.name || undefined, source: setForm.source, split: setForm.split });
    p.then(done)
      .catch((err) => toast.error('Could not add the dataset', { description: (err as Error).message }))
      .finally(() => {
        setBusy(false);
        setUploadPct(null);
      });
  };

  const publicSets = batches.filter((b) => b.set_status);
  const pct = (j: TrainJob) => (j.steps_total ? Math.round((j.steps_done / j.steps_total) * 100) : 0);

  return (
    <>
      <SweepTabs />
      <div className="admin-topbar">
        <div>
          <h3>Training</h3>
          <p className="muted">
            Fine-tune an experiment&apos;s base model at each fraction of its pool on the server GPU. Each result is scored
            on val, test and unseen, written into the Notebook grid and registered as a fine-tuned model.
          </p>
        </div>
      </div>

      <div className={`sw-gpu ${gpuBusy ? 'busy' : ''}`} role="status">
        <span className="sw-gpu-dot" />
        {gpuBusy ? (
          <>
            <b>GPU in use.</b> {gpuBusy} Training waits and resumes from the last finished epoch when it ends.
          </>
        ) : (
          <>
            <b>GPU free.</b> Jobs pause on their own when a game or preview goes live.
          </>
        )}
      </div>

      <div className="tr-grid">
        <section className="panel" aria-labelledby="tr-new">
          <h3 id="tr-new" className="sw-sub">Start a sweep</h3>
          <div className="sw-form tr-form">
            <label className="tr-wide">
              Experiment
              <select id="tr-exp" value={expId} onChange={(e) => setExpId(e.target.value)}>
                <option value="">Pick an experiment…</option>
                {exps.map((e) => (
                  <option key={e.id} value={e.id} disabled={!e.base_model}>
                    {e.name}
                    {e.base_model ? ` · from ${e.base_model.name}` : ' · no base model'}
                  </option>
                ))}
              </select>
            </label>
            <label className="tr-wide">
              Train
              <span className="sw-chips">
                {TARGETS.map((t) => (
                  <button key={t.value} type="button" className="sw-chip" aria-pressed={target === t.value} onClick={() => setTarget(t.value)}>
                    {t.label}
                  </button>
                ))}
              </span>
              <span className="muted sw-hint">{TARGETS.find((t) => t.value === target)!.hint}</span>
            </label>
            <label className="tr-wide">
              Fractions
              <span className="sw-chips">
                {meta.fractions.map((f) => (
                  <button
                    key={f}
                    type="button"
                    className="sw-chip"
                    aria-pressed={fractions.includes(f)}
                    onClick={() => setFractions((x) => (x.includes(f) ? x.filter((y) => y !== f) : [...x, f].sort((a, b) => a - b)))}
                  >
                    {f}%
                  </button>
                ))}
              </span>
            </label>
            {(
              [
                ['epochs_frozen', 'Epochs, frozen backbone'],
                ['epochs_full', 'Epochs, full network'],
                ['imgsz', 'Input size'],
                ['batch', 'Batch size'],
                ['patience', 'Early-stop patience'],
              ] as const
            ).map(([k, l]) => (
              <label key={k}>
                {l}
                <input
                  id={`tr-${k}`}
                  inputMode="numeric"
                  value={hp[k]}
                  placeholder={k === 'imgsz' ? 'from base model' : ''}
                  onChange={(e) => setHp({ ...hp, [k]: e.target.value })}
                />
              </label>
            ))}
            <label className="dp-check tr-wide">
              <input type="checkbox" checked={rescore} onChange={(e) => setRescore(e.target.checked)} />
              Score the pretrained base again, even if it already has scores
            </label>
          </div>

          {exp && plan && (
            <div className="tr-plan">
              <span><b>{plan.train}</b> train batch{plan.train === 1 ? '' : 'es'} labelled for {classes.join(' and ')}</span>
              <span>val <b>{plan.val}</b> · test <b>{plan.test}</b> · unseen <b>{plan.unseen}</b></span>
              {plan.skipped.length > 0 && (
                <span className="sw-drift">
                  Left out, not labelled for {classes.join(' and ')}: {plan.skipped.slice(0, 4).join(', ')}
                  {plan.skipped.length > 4 ? ` and ${plan.skipped.length - 4} more` : ''}
                </span>
              )}
              {plan.val === 0 && <span className="sw-drift">Training needs at least one labelled batch in val.</span>}
              <span className="muted">
                {fractions.length} run{fractions.length === 1 ? '' : 's'} × {Number(hp.epochs_frozen || 0) + Number(hp.epochs_full || 0)} epochs, then
                scoring. Train time is recorded per run.
              </span>
            </div>
          )}
          <div className="sw-row">
            <button type="button" className="btn btn-primary" disabled={busy || !exp || !fractions.length || plan?.val === 0} onClick={start}>
              Start training
            </button>
            <Link href="/dev/sweep" className="btn btn-ghost dp-small">
              Set up experiments in the Notebook
            </Link>
          </div>
        </section>

        <section className="panel" aria-labelledby="tr-sets">
          <h3 id="tr-sets" className="sw-sub">Add a public dataset</h3>
          <p className="muted sw-hint">
            A Roboflow YOLO export (data.yaml, images, labels) or a TrackNet folder (Label.csv beside the frames), zipped.
            Ball and player classes are matched by name. Files over 100 MB: paste a download link instead, so the server
            fetches it.
          </p>
          <form className="sw-form" onSubmit={addSet}>
            <label className="tr-wide">
              ZIP file
              <input id="tr-file" type="file" accept=".zip" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
            </label>
            <label className="tr-wide">
              or https link to a ZIP
              <input id="tr-url" value={setForm.url} onChange={(e) => setSetForm({ ...setForm, url: e.target.value })} placeholder="https://…/dataset.zip" disabled={!!file} />
            </label>
            <label>
              Name
              <input id="tr-set-name" value={setForm.name} onChange={(e) => setSetForm({ ...setForm, name: e.target.value })} placeholder="TrackNet game 1–3" />
            </label>
            <label>
              Source
              <select id="tr-set-source" value={setForm.source} onChange={(e) => setSetForm({ ...setForm, source: e.target.value })}>
                <option value="tracknet">TrackNet</option>
                <option value="roboflow">Roboflow</option>
              </select>
            </label>
            <label>
              Split
              <select id="tr-set-split" value={setForm.split} onChange={(e) => setSetForm({ ...setForm, split: e.target.value })}>
                {meta.splits.map((s) => (
                  <option key={s.value} value={s.value}>
                    {s.label}
                  </option>
                ))}
              </select>
            </label>
            <div className="sw-form-end">
              <button type="submit" className="btn btn-secondary dp-small" disabled={busy}>
                {uploadPct != null ? `Uploading ${uploadPct}%` : 'Add dataset'}
              </button>
            </div>
          </form>
          {publicSets.length > 0 && (
            <ul className="tr-sets">
              {publicSets.map((b) => (
                <li key={b.id}>
                  <div className="sw-grow">
                    <b>{b.name}</b>
                    <span className="muted">
                      {b.source} · {b.split} · labels {b.labelled.join(', ') || '—'} · {b.ball_frames ?? 0} ball fr, {b.player_frames ?? 0} player fr
                    </span>
                    {b.set_status === 'failed' && <span className="dp-error">{b.set_error}</span>}
                  </div>
                  <span className={`status-chip ${b.set_status === 'ready' ? 'analysis-done' : b.set_status === 'failed' ? 'analysis-failed' : 'analysis-running'}`}>
                    {b.set_status}
                  </span>
                  {(b.set_status === 'ready' || b.set_status === 'failed') && (
                    <button
                      type="button"
                      className="btn btn-ghost dp-small danger"
                      onClick={() => {
                        if (armed !== `s:${b.id}`) return setArmed(`s:${b.id}`);
                        setArmed(null);
                        deleteSweepBatch(b.id).then(loadBatches).catch((e) => toast.error((e as Error).message));
                      }}
                    >
                      {armed === `s:${b.id}` ? 'Confirm delete' : 'Delete'}
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      <section className="panel" aria-labelledby="tr-jobs">
        <h3 id="tr-jobs" className="sw-sub">Jobs</h3>
        {jobs.length === 0 ? (
          <p className="muted sw-empty">No training yet. Pick an experiment above and start a sweep.</p>
        ) : (
          <ul className="tr-jobs">
            {jobs.map((j) => (
              <li key={j.id} className={open === j.id ? 'on' : undefined}>
                <div className="tr-job-head">
                  <span className={`status-chip ${STATUS_CHIP[j.status]}`}>{j.status}</span>
                  <b>{j.experiment.name}</b>
                  <span className="muted">
                    {j.params.target} · {j.params.fractions.join(', ')}% · {j.params.epochs_frozen}+{j.params.epochs_full} epochs ·{' '}
                    {formatWhen(j.created_at)}
                  </span>
                  <span className="sw-grow" />
                  {ACTIVE.includes(j.status) && (
                    <button type="button" className="btn btn-ghost dp-small" disabled={j.stop_requested} onClick={() => act(() => stopTraining(j.id), 'Stopping')}>
                      {j.stop_requested ? 'Stopping…' : 'Stop'}
                    </button>
                  )}
                  {(j.status === 'stopped' || j.status === 'failed') && (
                    <button type="button" className="btn btn-ghost dp-small" onClick={() => act(() => resumeTraining(j.id), 'Queued again')}>
                      Resume
                    </button>
                  )}
                  {!['running', 'paused'].includes(j.status) && (
                    <button
                      type="button"
                      className="btn btn-ghost dp-small danger"
                      onClick={() => {
                        if (armed !== `j:${j.id}`) return setArmed(`j:${j.id}`);
                        setArmed(null);
                        if (open === j.id) setOpen(null);
                        act(() => deleteTraining(j.id), 'Job deleted');
                      }}
                    >
                      {armed === `j:${j.id}` ? 'Confirm delete' : 'Delete'}
                    </button>
                  )}
                  <button type="button" className="btn btn-ghost dp-small" aria-expanded={open === j.id} onClick={() => setOpen(open === j.id ? null : j.id)}>
                    {open === j.id ? 'Hide' : 'Details'}
                  </button>
                </div>
                <div className="tr-progress" aria-label={`${pct(j)}% of steps done`}>
                  <span style={{ width: `${pct(j)}%` }} />
                </div>
                <div className="tr-now">
                  <span>
                    Step {Math.min(j.steps_done + (j.status === 'done' ? 0 : 1), j.steps_total)} of {j.steps_total || '…'}
                    {j.current?.phase ? ` · ${j.current.phase}` : ''}
                    {j.current?.epochs ? ` · epoch ${j.current.epoch ?? 0}/${j.current.epochs}` : ''}
                  </span>
                  {j.message && <span className="muted">{j.message}</span>}
                  {j.error && <pre className="tr-error">{j.error}</pre>}
                </div>

                {open === j.id && detail && detail.id === j.id && (
                  <div className="tr-detail">
                    {detail.counts && (
                      <p className="muted sw-hint">
                        Images: val {detail.counts.val ?? 0} · test {detail.counts.test ?? 0} · unseen {detail.counts.unseen ?? 0} ·{' '}
                        {detail.params.fractions.map((f) => `${f}% ${detail.counts?.[`train_f${f}`] ?? 0}`).join(' · ')} train
                      </p>
                    )}
                    {detail.history && Object.keys(detail.history).length > 0 ? (
                      <>
                        <div className="sw-legend">
                          <span><span className="sw-swatch" style={{ background: 'var(--primary)' }} /> val mAP50</span>
                          <span><span className="sw-swatch" style={{ background: 'var(--secondary)' }} /> box loss (right axis)</span>
                        </div>
                        <div className="tr-curves">
                          {Object.entries(detail.history).map(([f, rows]) => (
                            <figure key={f}>
                              <figcaption>{f}% of the pool</figcaption>
                              <EpochChart rows={rows} />
                            </figure>
                          ))}
                        </div>
                      </>
                    ) : (
                      <p className="muted sw-hint">Curves appear after the first epoch.</p>
                    )}
                    {j.status === 'done' && (
                      <Link href="/dev/sweep" className="btn btn-secondary dp-small">
                        See scores in the Notebook
                      </Link>
                    )}
                    <details>
                      <summary className="sw-hint">Log (last 80 lines)</summary>
                      <pre className="tr-log">{(detail.log ?? []).join('\n') || 'No output yet.'}</pre>
                    </details>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}
