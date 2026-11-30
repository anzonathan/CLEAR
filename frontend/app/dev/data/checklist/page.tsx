'use client';

import { Suspense, useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { toast } from 'sonner';
import {
  AnnotationOptions,
  ChecklistClip,
  ChecklistStep,
  ChecklistStepName,
  ExportChecklist,
  StepState,
  analyzeClips,
  createAnnotationJobs,
  getExportChecklist,
  reexportDataset,
} from '@/lib/api';
import { formatWhen } from '@/lib/game-format';

const STEPS: { key: ChecklistStepName; label: string }[] = [
  { key: 'analysed', label: 'Analysed' },
  { key: 'calibrated', label: 'Calibrated' },
  { key: 'boxes', label: 'Player boxes' },
  { key: 'strokes', label: 'Strokes' },
];

const STATE_LABEL: Record<StepState, string> = { done: 'Done', partial: 'Partly', running: 'Running', missing: 'Missing' };
const STATE_CLASS: Record<StepState, string> = {
  done: 'analysis-done',
  partial: 'analysis-running',
  running: 'analysis-running',
  missing: 'analysis-failed',
};

const ANNOTATION_DEFAULTS: AnnotationOptions = { step: 2, max_frames: 600, prelabel: true };

const needs = (s: ChecklistStep) => s.state === 'missing' || s.state === 'partial';

function StepCell({
  clip,
  step,
  name,
  busy,
  onAnalyse,
  onCreateJob,
}: {
  clip: ChecklistClip;
  step: ChecklistStep;
  name: ChecklistStepName;
  busy: boolean;
  onAnalyse: (c: ChecklistClip[]) => void;
  onCreateJob: (c: ChecklistClip[]) => void;
}) {
  let fix: React.ReactNode = null;
  if (clip.available && step.state !== 'done' && step.state !== 'running') {
    if (name === 'analysed') {
      fix = (
        <button type="button" className="btn btn-ghost dp-small" disabled={busy} onClick={() => onAnalyse([clip])}>
          Analyse
        </button>
      );
    } else if (name === 'calibrated') {
      // Uploaded recordings have no live camera: calibrate them on a frame from the game page.
      fix = (
        <Link
          className="btn btn-ghost dp-small"
          href={clip.uploaded ? `/dev/games/${clip.game_id}` : `/dev/games/${clip.game_id}/calibrate/${clip.ref.end}`}
        >
          Calibrate
        </Link>
      );
    } else if (!step.job_id) {
      fix =
        name === 'boxes' ? (
          <button type="button" className="btn btn-ghost dp-small" disabled={busy} onClick={() => onCreateJob([clip])}>
            Create job
          </button>
        ) : (
          <span className="muted cl-hint">Create a job under Player boxes first</span>
        );
    } else {
      fix = (
        <Link
          className="btn btn-ghost dp-small"
          href={`/dev/annotate/${step.job_id}${name === 'strokes' ? '?mode=strokes' : ''}`}
        >
          {name === 'boxes' ? 'Label boxes' : 'Label strokes'}
        </Link>
      );
    }
  } else if (step.job_id && (name === 'boxes' || name === 'strokes') && step.state === 'done') {
    fix = (
      <Link className="btn btn-ghost dp-small" href={`/dev/annotate/${step.job_id}${name === 'strokes' ? '?mode=strokes' : ''}`}>
        Open
      </Link>
    );
  }
  return (
    <td>
      <div className="cl-cell">
        <span className={`status-chip ${STATE_CLASS[step.state]}`}>{STATE_LABEL[step.state]}</span>
        <span className="muted cl-detail">{step.detail}</span>
        {fix}
      </div>
    </td>
  );
}

function ChecklistPage() {
  const params = useSearchParams();
  const router = useRouter();
  const exportId = params.get('export') || '';
  const [data, setData] = useState<ExportChecklist | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(
    () =>
      getExportChecklist(exportId)
        .then((d) => {
          setData(d);
          setError('');
        })
        .catch((err) => setError(err instanceof Error ? err.message : 'Could not load the checklist')),
    [exportId],
  );

  useEffect(() => {
    if (exportId) load();
  }, [exportId, load]);

  const running =
    !!data &&
    (data.export.status === 'queued' ||
      data.export.status === 'running' ||
      data.clips.some((c) => Object.values(c.steps).some((s) => s.state === 'running')));
  useEffect(() => {
    if (!running) return;
    const t = setInterval(load, 4000);
    return () => clearInterval(t);
  }, [running, load]);

  const act = async (fn: () => Promise<unknown>, ok: string) => {
    setBusy(true);
    try {
      await fn();
      toast.success(ok);
      await load();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'That did not work');
    } finally {
      setBusy(false);
    }
  };

  const analyse = (clips: ChecklistClip[]) =>
    act(async () => {
      const r = await analyzeClips(clips.map((c) => c.ref));
      const errs = Object.values(r.errors);
      if (errs.length) toast.error(errs.join(' '));
    }, `Analysis started for ${clips.length} clip(s)`);

  const createJobs = (clips: ChecklistClip[]) =>
    act(
      () => createAnnotationJobs({ export_id: exportId, clips: clips.map((c) => c.ref) }, ANNOTATION_DEFAULTS),
      `${clips.length} annotation job(s) are preparing frames`,
    );

  const reexport = () =>
    act(async () => {
      const v = await reexportDataset(exportId);
      if (v.dropped_clips) toast.message(`${v.dropped_clips} clip(s) left out: their games no longer exist.`);
      router.push(`/dev/data/checklist?export=${v.id}`);
    }, 'Re-export started as a new version');

  if (!exportId) {
    return (
      <p className="muted">
        Pick an export in <Link href="/dev/data">Data prep</Link> and choose Checklist.
      </p>
    );
  }
  if (error && !data) return <p className="dp-error">{error}</p>;
  if (!data) {
    return (
      <div className="loader" style={{ padding: '40px 0' }}>
        <i></i>
        <i></i>
        <i></i>
      </div>
    );
  }

  const usable = data.clips.filter((c) => c.available);
  const missingAnalysis = usable.filter((c) => needs(c.steps.analysed));
  const noJob = usable.filter((c) => c.steps.boxes.state === 'missing' && !c.steps.boxes.job_id);
  const uncalibrated = Array.from(
    new Map(usable.filter((c) => c.steps.calibrated.state === 'missing').map((c) => [`${c.game_id}:${c.ref.end}`, c])).values(),
  );
  const building = data.export.status === 'queued' || data.export.status === 'running';
  const latest = data.versions[data.versions.length - 1];
  const isLatest = !latest || latest.id === data.export.id;

  return (
    <>
      <div className="admin-topbar">
        <div>
          <h3>
            Checklist: {data.export.name}
            <span className="status-chip analysis-none cl-version">v{data.export.version}</span>
          </h3>
          <p className="muted">
            What has been done for each clip, what is missing, and what changed since this export was built. Fix the
            gaps, then re-export as a new version. Older versions and their post-analyses stay as they are.
          </p>
        </div>
        <Link href="/dev/data" className="btn btn-ghost dp-small">
          Back to Data prep
        </Link>
      </div>

      {data.versions.length > 1 && (
        <nav className="cl-versions" aria-label="Export versions">
          {data.versions.map((v) => (
            <Link
              key={v.id}
              href={`/dev/data/checklist?export=${v.id}`}
              className={`btn dp-small ${v.id === data.export.id ? 'btn-primary' : 'btn-ghost'}`}
              aria-current={v.id === data.export.id ? 'page' : undefined}
            >
              v{v.version} · {v.status === 'done' ? formatWhen(v.finished_at ?? v.created_at) : v.status}
            </Link>
          ))}
        </nav>
      )}

      <section className="panel cl-summary" aria-labelledby="sum-h">
        <h4 id="sum-h" className="sr-only">
          Summary
        </h4>
        <ul className="cl-counts">
          {STEPS.map((s) => {
            const n = data.counts[s.key];
            return (
              <li key={s.key}>
                <b>{s.label}</b>
                <span>
                  {n.done}/{data.clips.length} done
                  {n.partial ? ` · ${n.partial} partly` : ''}
                  {n.running ? ` · ${n.running} running` : ''}
                </span>
              </li>
            );
          })}
        </ul>
        <div className="dp-export-actions">
          {missingAnalysis.length > 0 && (
            <button type="button" className="btn btn-ghost dp-small" disabled={busy} onClick={() => analyse(missingAnalysis)}>
              Analyse {missingAnalysis.length} clip(s)
            </button>
          )}
          {noJob.length > 0 && (
            <button type="button" className="btn btn-ghost dp-small" disabled={busy} onClick={() => createJobs(noJob)}>
              Create {noJob.length} annotation job(s)
            </button>
          )}
          {uncalibrated.map((c) => (
            <Link
              key={`${c.game_id}:${c.ref.end}`}
              className="btn btn-ghost dp-small"
              href={c.uploaded ? `/dev/games/${c.game_id}` : `/dev/games/${c.game_id}/calibrate/${c.ref.end}`}
            >
              Calibrate {c.end_label} ({c.label.split(' · ')[0]})
            </Link>
          ))}
          <button
            type="button"
            className={`btn dp-small ${data.needs_reexport ? 'btn-primary' : 'btn-ghost'}`}
            disabled={busy || building}
            onClick={reexport}
            title={building ? 'This export is still building' : undefined}
          >
            Re-export as v{(latest?.version ?? data.export.version) + 1}
          </button>
        </div>
        {building && <p className="muted dp-note">This version is still building. The checklist refreshes on its own.</p>}
        {!isLatest && (
          <p className="muted dp-note">
            You are looking at an older version. <Link href={`/dev/data/checklist?export=${latest.id}`}>Open v{latest.version}</Link>.
          </p>
        )}
        {data.needs_reexport && !building && (
          <p className="dp-note">Some clips changed after this export was built. Re-export to include the changes.</p>
        )}
      </section>

      <section className="panel" aria-labelledby="clips-h">
        <h4 id="clips-h">Clips</h4>
        <div className="pa-table-wrap">
          <table className="ann-table cl-table">
            <thead>
              <tr>
                <th scope="col">Clip</th>
                {STEPS.map((s) => (
                  <th scope="col" key={s.key}>
                    {s.label}
                  </th>
                ))}
                <th scope="col">In this export</th>
              </tr>
            </thead>
            <tbody>
              {data.clips.map((c, i) => (
                <tr key={c.clip_id ?? i}>
                  <th scope="row">
                    <span className="cl-clip">
                      <b>{c.label}</b>
                      <span className="muted">{c.clip_id ?? '—'}</span>
                    </span>
                  </th>
                  {STEPS.map((s) => (
                    <StepCell
                      key={s.key}
                      clip={c}
                      step={c.steps[s.key]}
                      name={s.key}
                      busy={busy}
                      onAnalyse={analyse}
                      onCreateJob={createJobs}
                    />
                  ))}
                  <td>
                    <div className="cl-cell">
                      {c.exported ? (
                        <span className="muted cl-detail">
                          {[
                            c.exported.analysis ? (c.exported.pose ? 'analysis + pose' : 'analysis') : 'no analysis',
                            c.exported.labels ? `${c.exported.gt_done_frames} box frames` : 'no box labels',
                            `${c.exported.gt_strokes} strokes${c.exported.gt_strokes_done ? ' (done)' : ''}`,
                          ].join(' · ')}
                        </span>
                      ) : (
                        <span className="muted cl-detail">{building ? 'Building…' : 'Not in the ZIP'}</span>
                      )}
                      {c.stale.length > 0 && (
                        <span className="status-chip analysis-running">
                          Changed: {c.stale.map((s) => STEPS.find((x) => x.key === s)?.label ?? s).join(', ')}
                        </span>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}

export default function Page() {
  return (
    <Suspense fallback={null}>
      <ChecklistPage />
    </Suspense>
  );
}
