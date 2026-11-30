'use client';

import { Suspense, useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { toast } from 'sonner';
import {
  annotationExportUrl,
  createAnnotationJobs,
  deleteAnnotationJob,
  getAnnotationJobs,
  getDatasetExports,
  retryAnnotationJob,
  uploadAnnotationVideo,
  AnnotationJobSummary,
  AnnotationOptions,
  DatasetExport,
} from '@/lib/api';
import { formatWhen } from '@/lib/game-format';

const DEFAULT_OPTIONS: AnnotationOptions = { step: 2, max_frames: 600, prelabel: true };

const STATUS_LABEL = { queued: 'Queued', running: 'Preparing…', ready: 'Ready', failed: 'Failed' } as const;
const STATUS_CLASS = { queued: 'analysis-running', running: 'analysis-running', ready: 'analysis-done', failed: 'analysis-failed' } as const;

function OptionsFields({ value, onChange }: { value: AnnotationOptions; onChange: (v: AnnotationOptions) => void }) {
  return (
    <>
      <div className="ann-option-row">
        <label className="field">
          EVERY NTH FRAME
          <div className="input-shell">
            <input
              type="number"
              min={1}
              max={60}
              value={value.step}
              onChange={(e) => onChange({ ...value, step: Math.min(60, Math.max(1, Number(e.target.value) || 1)) })}
            />
          </div>
        </label>
        <label className="field">
          MAX FRAMES PER CLIP
          <div className="input-shell">
            <input
              type="number"
              min={10}
              max={3000}
              step={50}
              value={value.max_frames}
              onChange={(e) => onChange({ ...value, max_frames: Math.min(3000, Math.max(10, Number(e.target.value) || 10)) })}
            />
          </div>
        </label>
      </div>
      <label className="dp-check">
        <input type="checkbox" checked={value.prelabel} onChange={(e) => onChange({ ...value, prelabel: e.target.checked })} />
        Suggest player boxes with YOLO
      </label>
    </>
  );
}

function AnnotatePage() {
  const params = useSearchParams();
  const [jobs, setJobs] = useState<AnnotationJobSummary[]>([]);
  const [exports, setExports] = useState<DatasetExport[]>([]);
  const [loading, setLoading] = useState(true);
  const [exportId, setExportId] = useState(params.get('export') || '');
  const [exportOpts, setExportOpts] = useState(DEFAULT_OPTIONS);
  const [file, setFile] = useState<File | null>(null);
  const [uploadName, setUploadName] = useState('');
  const [startS, setStartS] = useState('0');
  const [endS, setEndS] = useState('');
  const [uploadOpts, setUploadOpts] = useState(DEFAULT_OPTIONS);
  const [uploadPct, setUploadPct] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);

  const loadJobs = useCallback(
    () =>
      getAnnotationJobs()
        .then(setJobs)
        .catch((err) => toast.error('Could not load annotation jobs', { description: err.message })),
    []
  );

  useEffect(() => {
    Promise.all([loadJobs(), getDatasetExports().then(setExports).catch(() => undefined)]).finally(() => setLoading(false));
  }, [loadJobs]);

  const preparing = jobs.some((j) => j.status === 'queued' || j.status === 'running');
  useEffect(() => {
    if (!preparing) return;
    const t = setInterval(loadJobs, 3000);
    return () => clearInterval(t);
  }, [preparing, loadJobs]);

  const chosenExport = exports.find((e) => e.id === exportId);

  const handleFromExport = async () => {
    if (!chosenExport) return;
    setBusy(true);
    try {
      const made = await createAnnotationJobs({ export_id: chosenExport.id }, exportOpts);
      toast.success(`${made.length} annotation job${made.length === 1 ? '' : 's'} queued`, {
        description: 'Frames are extracted in the background, one clip at a time.',
      });
      await loadJobs();
    } catch (err) {
      toast.error('Could not create jobs', { description: (err as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const handleUpload = async () => {
    if (!file) return;
    const start = Number(startS) || 0;
    const end = endS.trim() === '' ? null : Number(endS);
    if (end !== null && (!Number.isFinite(end) || end <= start)) {
      toast.error('End must be after start');
      return;
    }
    setBusy(true);
    setUploadPct(0);
    try {
      await uploadAnnotationVideo(file, { name: uploadName, start_s: start, end_s: end, options: uploadOpts }, setUploadPct);
      toast.success('Video uploaded', { description: 'Frames are being extracted.' });
      setFile(null);
      setUploadName('');
      await loadJobs();
    } catch (err) {
      toast.error('Upload failed', { description: (err as Error).message });
    } finally {
      setBusy(false);
      setUploadPct(null);
    }
  };

  const handleDelete = async (job: AnnotationJobSummary) => {
    if (!confirm(`Delete "${job.name}" and all its labels? This cannot be undone.`)) return;
    try {
      await deleteAnnotationJob(job.id);
      setJobs((js) => js.filter((j) => j.id !== job.id));
      toast.success('Job deleted');
    } catch (err) {
      toast.error('Could not delete', { description: (err as Error).message });
    }
  };

  const handleRetry = async (job: AnnotationJobSummary) => {
    try {
      await retryAnnotationJob(job.id);
      await loadJobs();
    } catch (err) {
      toast.error('Could not retry', { description: (err as Error).message });
    }
  };

  return (
    <>
      <div className="admin-topbar">
        <div>
          <h3>Annotate</h3>
          <p className="muted">
            Label players frame by frame and click court points to fit a homography. Labels are ground truth for tracking
            evaluation (MOT format) and calibration accuracy.
          </p>
        </div>
      </div>

      {loading ? (
        <div className="loader" style={{ padding: '40px 0' }}>
          <i></i>
          <i></i>
          <i></i>
        </div>
      ) : (
        <div className="dp-layout">
          <section className="panel" aria-labelledby="jobs-h">
            <div className="section-heading">
              <h3 id="jobs-h">Jobs</h3>
            </div>
            {jobs.length === 0 ? (
              <p className="muted list-empty">No annotation jobs yet. Start one from an export or upload a video.</p>
            ) : (
              <ul className="ann-jobs" aria-live="polite">
                {jobs.map((j) => {
                  const pct = j.frame_count ? Math.round((100 * j.done_count) / j.frame_count) : 0;
                  const cal = j.calibration_summary;
                  return (
                    <li key={j.id}>
                      <div className="dp-export-top">
                        <b title={j.name}>{j.name}</b>
                        <span className={`status-chip ${STATUS_CLASS[j.status]}`}>{STATUS_LABEL[j.status]}</span>
                      </div>
                      <span className="muted">
                        {j.source.kind === 'upload' ? `Upload · ${j.source.file_name}` : j.source.export_name ? `Export · ${j.source.export_name}` : 'Recording'}
                        {' · '}
                        {formatWhen(j.created_at)}
                        {j.created_by ? ` · ${j.created_by}` : ''}
                      </span>
                      {j.status !== 'ready' && j.progress && <span className="dp-progress">{j.progress}</span>}
                      {j.status === 'failed' && <span className="dp-error">{j.error}</span>}
                      {j.status === 'ready' && (
                        <>
                          <div className="ann-bar" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
                            <i style={{ width: `${pct}%` }} />
                          </div>
                          <span className="muted">
                            {j.done_count}/{j.frame_count} frames done ({pct}%) · {j.box_count} boxes ·{' '}
                            {cal
                              ? `homography: ${cal.fit_points} points${
                                  cal.leave_one_out ? `, LOO ${cal.leave_one_out.mean_cm} cm` : ''
                                }${cal.check ? `, check ${cal.check.mean_cm} cm` : ''}`
                              : 'no homography'}
                          </span>
                        </>
                      )}
                      <div className="dp-export-actions">
                        {j.status === 'ready' && (
                          <>
                            <Link className="btn btn-primary dp-small" href={`/dev/annotate/${j.id}`}>
                              Open
                            </Link>
                            <a className="btn btn-ghost dp-small" href={annotationExportUrl(j.id)} download>
                              Labels ZIP
                            </a>
                            <a className="btn btn-ghost dp-small" href={annotationExportUrl(j.id, true)} download>
                              ZIP with frames
                            </a>
                          </>
                        )}
                        {j.status === 'failed' && (
                          <button type="button" className="btn btn-ghost dp-small" onClick={() => handleRetry(j)}>
                            Retry
                          </button>
                        )}
                        {(j.status === 'ready' || j.status === 'failed') && (
                          <button type="button" className="btn btn-ghost danger dp-small" onClick={() => handleDelete(j)}>
                            Delete
                          </button>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <div className="dp-side">
            <section className="panel dp-options" aria-labelledby="exp-h">
              <div className="section-heading">
                <h3 id="exp-h">From an export</h3>
              </div>
              <p className="muted dp-note">One job per clip in the export, using the recording on the server. The camera&apos;s saved calibration becomes the starting homography.</p>
              <label className="field">
                EXPORT
                <div className="input-shell">
                  <select value={exportId} onChange={(e) => setExportId(e.target.value)} className="ann-select">
                    <option value="">Choose an export…</option>
                    {exports.map((e) => (
                      <option key={e.id} value={e.id}>
                        {e.name} ({e.clips.length} clip{e.clips.length === 1 ? '' : 's'})
                      </option>
                    ))}
                  </select>
                </div>
              </label>
              <OptionsFields value={exportOpts} onChange={setExportOpts} />
              <button type="button" className="btn btn-primary" disabled={busy || !chosenExport} onClick={handleFromExport}>
                Annotate {chosenExport ? `${chosenExport.clips.length} clip${chosenExport.clips.length === 1 ? '' : 's'}` : 'export'}
              </button>
              {exports.length === 0 && (
                <p className="muted dp-note">
                  No exports yet. Pick clips in <Link href="/dev/data">Data prep</Link> first.
                </p>
              )}
            </section>

            <section className="panel dp-options" aria-labelledby="up-h">
              <div className="section-heading">
                <h3 id="up-h">Upload a video</h3>
              </div>
              <p className="muted dp-note">For clips filmed outside the app. Large files upload in parts, so .mov files over 100 MB work.</p>
              <label className="field">
                VIDEO FILE
                <div className="input-shell">
                  <input type="file" accept="video/*,.mov,.mkv" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
                </div>
              </label>
              <label className="field">
                NAME (OPTIONAL)
                <div className="input-shell">
                  <input value={uploadName} maxLength={160} placeholder={file?.name || 'e.g. IMG_0310 day test'} onChange={(e) => setUploadName(e.target.value)} />
                </div>
              </label>
              <div className="ann-option-row">
                <label className="field">
                  START (S)
                  <div className="input-shell">
                    <input type="number" min={0} step={0.5} value={startS} onChange={(e) => setStartS(e.target.value)} />
                  </div>
                </label>
                <label className="field">
                  END (S, OPTIONAL)
                  <div className="input-shell">
                    <input type="number" min={0} step={0.5} value={endS} placeholder="end" onChange={(e) => setEndS(e.target.value)} />
                  </div>
                </label>
              </div>
              <OptionsFields value={uploadOpts} onChange={setUploadOpts} />
              {uploadPct !== null && (
                <div className="ann-bar" role="progressbar" aria-valuenow={Math.round(uploadPct * 100)} aria-valuemin={0} aria-valuemax={100}>
                  <i style={{ width: `${uploadPct * 100}%` }} />
                </div>
              )}
              <button type="button" className="btn btn-primary" disabled={busy || !file} onClick={handleUpload}>
                {uploadPct !== null ? `Uploading ${Math.round(uploadPct * 100)}%` : 'Upload and prepare'}
              </button>
            </section>
          </div>
        </div>
      )}
    </>
  );
}

export default function AnnotatePageWrapper() {
  return (
    <Suspense>
      <AnnotatePage />
    </Suspense>
  );
}
