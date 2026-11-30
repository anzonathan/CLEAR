'use client';

import Link from 'next/link';
import { ChecklistStep, ChecklistStepName, ClipRef, StepState } from '@/lib/api';

export const STAGES: { key: ChecklistStepName; label: string }[] = [
  { key: 'analysed', label: 'Analysed' },
  { key: 'calibrated', label: 'Calibrated' },
  { key: 'boxes', label: 'Player boxes' },
  { key: 'strokes', label: 'Strokes' },
];

export const STATE_LABEL: Record<StepState, string> = { done: 'Done', partial: 'Partly', running: 'Running', missing: 'Missing' };
export const STATE_CLASS: Record<StepState, string> = {
  done: 'analysis-done',
  partial: 'analysis-running',
  running: 'analysis-running',
  missing: 'analysis-failed',
};

export const needsWork = (s: ChecklistStep) => s.state === 'missing' || s.state === 'partial';

/** One stage of one clip: its state, a short detail, and the button that fixes or opens it. */
export default function StageCell({
  step,
  name,
  clip,
  busy,
  onAnalyse,
  onCreateJob,
}: {
  step: ChecklistStep;
  name: ChecklistStepName;
  clip: { ref: ClipRef; game_id?: string; available?: boolean; uploaded?: boolean };
  busy: boolean;
  onAnalyse: () => void;
  onCreateJob: () => void;
}) {
  const annotate = (label: string) => (
    <Link className="btn btn-ghost dp-small" href={`/dev/annotate/${step.job_id}${name === 'strokes' ? '?mode=strokes' : ''}`}>
      {label}
    </Link>
  );
  let fix: React.ReactNode = null;
  if (clip.available !== false && step.state !== 'done' && step.state !== 'running') {
    if (name === 'analysed') {
      fix = (
        <button type="button" className="btn btn-ghost dp-small" disabled={busy} onClick={onAnalyse}>
          {step.state === 'partial' ? 'Analyse again' : 'Analyse'}
        </button>
      );
    } else if (name === 'calibrated') {
      // Uploaded recordings have no live camera: they are calibrated on a frame from the game page.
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
          <button type="button" className="btn btn-ghost dp-small" disabled={busy} onClick={onCreateJob}>
            Create job
          </button>
        ) : (
          <span className="muted cl-hint">Create a job under Player boxes first</span>
        );
    } else {
      fix = annotate(name === 'boxes' ? 'Label boxes' : 'Label strokes');
    }
  } else if (step.job_id && (name === 'boxes' || name === 'strokes') && step.state === 'done') {
    fix = annotate('Open');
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
