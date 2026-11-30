'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { toast } from 'sonner';
import {
  DevGame,
  GameEnd,
  PendingUpload,
  PlayerPair,
  attachUploadToGame,
  createUploadGame,
  discardPendingUpload,
  getDevGames,
  getPendingUploads,
  getPlayerPairs,
  uploadVideoFile,
} from '@/lib/api';
import { END_LABEL } from '@/lib/game-format';

/** Where a file goes: a new game (numbered on this page), an existing game, or nowhere yet. */
type Target = { kind: 'new'; group: number } | { kind: 'game'; id: string } | { kind: 'later' };

interface Row {
  key: string;
  /** null when the file is already on the server (picked from "On the server"). */
  file: File | null;
  name: string;
  size: number;
  target: Target;
  end: GameEnd;
  progress: number | null;
  uploadId: string | null;
  error: string;
  phase: Phase;
  /** Upload speed in bytes per second (smoothed) while sending. */
  rate: number | null;
  /** The game the file ended up in, once saved. */
  savedGame: { id: string; title: string } | null;
}

type Phase = 'ready' | 'queued' | 'uploading' | 'uploaded' | 'saving' | 'saved' | 'waiting' | 'error';

interface GroupMeta {
  title: string;
  pair: string;
  courtMode: 'singles' | 'doubles';
}

const fmtSize = (b: number) => (b >= 1024 ** 3 ? `${(b / 1024 ** 3).toFixed(2)} GB` : `${Math.round(b / 1024 ** 2)} MB`);
const stem = (name: string) => name.replace(/\.[^.]+$/, '');
const ENDS: GameEnd[] = ['end_a', 'end_b'];
const targetValue = (t: Target) => (t.kind === 'new' ? `new:${t.group}` : t.kind === 'game' ? `game:${t.id}` : 'later');
const parseTarget = (v: string): Target =>
  v.startsWith('new:') ? { kind: 'new', group: Number(v.slice(4)) } : v.startsWith('game:') ? { kind: 'game', id: v.slice(5) } : { kind: 'later' };
const freeEnds = (g: DevGame) => ENDS.filter((e) => !g.videos?.[e]?.raw);
const fmtRate = (bps: number) => `${(bps / 1024 ** 2).toFixed(bps >= 10 * 1024 ** 2 ? 0 : 1)} MB/s`;
const fmtLeft = (s: number) =>
  !isFinite(s) ? '' : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min left` : s >= 60 ? `${Math.round(s / 60)} min left` : `${Math.max(1, Math.round(s))} s left`;
const isDone = (r: Row) => r.phase === 'saved' || r.phase === 'waiting';

export default function UploadRecordingsPage() {
  const [rows, setRows] = useState<Row[]>([]);
  const [groups, setGroups] = useState<Record<number, GroupMeta>>({});
  const [pairs, setPairs] = useState<PlayerPair[]>([]);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<DevGame[]>([]);
  const [pending, setPending] = useState<PendingUpload[]>([]);
  const [games, setGames] = useState<DevGame[]>([]);

  const loadServer = useCallback(() => {
    getPendingUploads().then(setPending).catch(() => setPending([]));
    getDevGames('completed')
      .then((all) => setGames(all.filter((g) => freeEnds(g).length > 0)))
      .catch(() => setGames([]));
  }, []);

  useEffect(() => {
    getPlayerPairs()
      .then(setPairs)
      .catch((err) => toast.error(err instanceof Error ? err.message : 'Could not load player pairs'));
    loadServer();
  }, [loadServer]);

  const gameById = useMemo(() => Object.fromEntries(games.map((g) => [g.id, g])), [games]);
  const nextGroup = (prev: Row[]) => prev.reduce((m, r) => Math.max(m, r.target.kind === 'new' ? r.target.group : 0), 0) + 1;

  const addServerUpload = (u: PendingUpload) =>
    setRows((prev) =>
      prev.some((r) => r.uploadId === u.id)
        ? prev
        : [
            ...prev,
            {
              key: `srv-${u.id}`,
              file: null,
              name: u.file_name,
              size: u.size,
              target: { kind: 'new', group: nextGroup(prev) },
              end: 'end_a',
              progress: 1,
              uploadId: u.id,
              error: '',
              phase: 'uploaded',
              rate: null,
              savedGame: null,
            },
          ]
    );

  // Takes a plain array: a FileList is live, and the input is cleared right after picking, which
  // would empty it before React runs the state update below.
  const addFiles = (list: File[]) => {
    if (!list.length) return;
    setRows((prev) => {
      const used = nextGroup(prev) - 1;
      const added = list.map((file, i) => ({
        key: `${file.name}-${file.size}-${file.lastModified}-${Math.random().toString(36).slice(2, 7)}`,
        file,
        name: file.name,
        size: file.size,
        target: { kind: 'new', group: used + i + 1 } as Target,
        end: 'end_a' as GameEnd,
        progress: null,
        uploadId: null,
        error: '',
        phase: 'ready' as Phase,
        rate: null,
        savedGame: null,
      }));
      return [...prev, ...added];
    });
  };

  const update = (key: string, patch: Partial<Row>) => setRows((prev) => prev.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const inGroup = (r: Row, g: number) => r.target.kind === 'new' && r.target.group === g && !isDone(r);
  const open = rows.filter((r) => !isDone(r));
  const groupIds = useMemo(
    () =>
      Array.from(new Set(rows.flatMap((r) => (r.target.kind === 'new' && !isDone(r) ? [r.target.group] : [])))).sort((a, b) => a - b),
    [rows]
  );
  const meta = (g: number): GroupMeta => {
    const first = rows.find((r) => inGroup(r, g));
    return groups[g] ?? { title: first ? stem(first.name) : '', pair: pairs[0]?.id ?? '', courtMode: 'singles' };
  };
  const setMeta = (g: number, patch: Partial<GroupMeta>) => setGroups((prev) => ({ ...prev, [g]: { ...meta(g), ...patch } }));

  const problems = [
    ...groupIds.flatMap((g) => {
      const members = rows.filter((r) => inGroup(r, g));
      const out: string[] = [];
      for (const e of ENDS) {
        if (members.filter((r) => r.end === e).length > 1) out.push(`New game ${g} has two files for ${END_LABEL[e]}.`);
      }
      if (!meta(g).pair) out.push(`New game ${g}: choose the players.`);
      return out;
    }),
    ...Array.from(new Set(open.flatMap((r) => (r.target.kind === 'game' ? [r.target.id] : [])))).flatMap((id) => {
      const g = gameById[id];
      const members = open.filter((r) => r.target.kind === 'game' && r.target.id === id);
      const out: string[] = [];
      for (const e of ENDS) {
        const n = members.filter((r) => r.end === e).length;
        if (n && g && !freeEnds(g).includes(e)) out.push(`${g.title}: ${END_LABEL[e]} already has a recording.`);
        if (n > 1) out.push(`${g?.title ?? 'Game'} has two files for ${END_LABEL[e]}.`);
      }
      return out;
    }),
  ];

  /** Send one file, tracking speed. Returns the upload id, or null on failure (the row shows why). */
  const sendFile = async (r: Row): Promise<string | null> => {
    if (r.uploadId) return r.uploadId;
    if (!r.file) return null;
    const file = r.file;
    update(r.key, { phase: 'uploading', progress: 0, error: '', rate: null });
    let last = { t: performance.now(), f: 0 };
    let rate: number | null = null;
    try {
      const id = await uploadVideoFile(file, (f) => {
        const now = performance.now();
        const dt = (now - last.t) / 1000;
        if (dt > 0.5) {
          const inst = ((f - last.f) * file.size) / dt;
          rate = rate == null ? inst : rate * 0.7 + inst * 0.3;
          last = { t: now, f };
        }
        update(r.key, { progress: f, rate });
      });
      update(r.key, { uploadId: id, progress: 1, phase: 'uploaded', rate: null });
      return id;
    } catch (err) {
      update(r.key, { error: err instanceof Error ? err.message : 'Upload failed', progress: null, phase: 'error', rate: null });
      return null;
    }
  };

  /**
   * Work game by game: upload that game's files, then save the game straight away, so a long batch
   * gives finished games as it goes and one failed file does not hold up the others.
   */
  const submit = async () => {
    const batch = rows.filter((r) => !isDone(r));
    if (!batch.length) return;
    setBusy(true);
    const created: DevGame[] = [];
    let later = 0;
    setRows((prev) => prev.map((r) => (isDone(r) ? r : { ...r, phase: r.uploadId ? 'uploaded' : 'queued', error: '' })));
    type Job = { label: string; rows: Row[]; save: (ids: Record<string, string>) => Promise<DevGame | null> };
    const jobs: Job[] = [];
    for (const g of groupIds) {
      const members = batch.filter((r) => inGroup(r, g));
      const m = meta(g);
      jobs.push({
        label: m.title || `New game ${g}`,
        rows: members,
        save: (ids) => {
          const ends: Partial<Record<GameEnd, string>> = {};
          members.forEach((r) => (ends[r.end] = ids[r.key]));
          return createUploadGame({ connection_id: m.pair, title: m.title, court_mode: m.courtMode, ends });
        },
      });
    }
    for (const r of batch) {
      if (r.target.kind === 'game') {
        const id = r.target.id;
        jobs.push({ label: gameById[id]?.title ?? 'Game', rows: [r], save: (ids) => attachUploadToGame(id, r.end, ids[r.key]) });
      } else if (r.target.kind === 'later') {
        jobs.push({ label: 'Assign later', rows: [r], save: async () => null });
      }
    }
    try {
      for (const job of jobs) {
        const ids: Record<string, string> = {};
        for (const r of job.rows) {
          const id = await sendFile(r);
          if (id) ids[r.key] = id;
        }
        if (job.rows.some((r) => !ids[r.key])) {
          job.rows.filter((r) => ids[r.key]).forEach((r) =>
            update(r.key, { phase: 'error', error: 'Uploaded; the other file of this game failed. Press Upload again to retry.' })
          );
          continue;
        }
        if (job.label === 'Assign later' && job.rows[0].target.kind === 'later') {
          later += 1;
          update(job.rows[0].key, { phase: 'waiting' });
          continue;
        }
        job.rows.forEach((r) => update(r.key, { phase: 'saving' }));
        try {
          const game = await job.save(ids);
          if (game) {
            created.push(game);
            setDone((prev) => [game, ...prev]);
            job.rows.forEach((r) => update(r.key, { phase: 'saved', savedGame: { id: game.id, title: game.title } }));
            toast.success(`Saved: ${game.title}`);
          }
        } catch (err) {
          const msg = err instanceof Error ? err.message : 'Could not save the game';
          job.rows.forEach((r) => update(r.key, { phase: 'error', error: msg }));
        }
      }
      if (later) toast.success(`${later} file(s) uploaded`, { description: 'They wait under "On the server" until you assign them.' });
    } finally {
      setBusy(false);
      loadServer();
    }
  };

  // Warn before leaving while files are still being sent.
  useEffect(() => {
    if (!busy) return;
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [busy]);

  const batchStats = useMemo(() => {
    const sending = rows.filter((r) => r.file && r.phase !== 'ready');
    if (!sending.length) return null;
    const total = sending.reduce((t, r) => t + r.size, 0);
    const sent = sending.reduce((t, r) => t + (r.uploadId ? r.size : (r.progress ?? 0) * r.size), 0);
    const current = rows.find((r) => r.phase === 'uploading');
    const idx = current ? sending.indexOf(current) + 1 : null;
    const left = current?.rate ? (total - sent) / current.rate : NaN;
    return {
      total,
      sent,
      label: current ? `Sending file ${idx} of ${sending.length}: ${current.name}` : busy ? 'Saving games…' : 'Done',
      rate: current?.rate ?? null,
      left,
      saved: rows.filter((r) => r.phase === 'saved').length,
      failed: rows.filter((r) => r.phase === 'error').length,
    };
  }, [rows, busy]);

  return (
    <>
      <div className="admin-topbar">
        <div>
          <Link href="/dev" className="back-link">
            <svg className="icon" width="14" height="14" viewBox="0 0 24 24" aria-hidden="true">
              <polyline points="15 18 9 12 15 6" />
            </svg>
            All games
          </Link>
          <h3>Upload recordings</h3>
          <p className="muted">
            Videos filmed outside the app become games, with the same analysis as live recordings. Put two files in one game to
            use them as End A and End B, add a file as the missing end of an existing game, or upload now and assign later.
            You can trim each game into segments and line up the two ends afterwards.
          </p>
        </div>
      </div>

      <section className="panel dp-options" aria-labelledby="files-h">
        <div className="section-heading">
          <h3 id="files-h">Files</h3>
        </div>
        <div className="up-pick">
          <label className={`btn btn-primary up-pick-btn ${busy ? 'disabled' : ''}`}>
            Choose videos
            <input
              type="file"
              multiple
              accept="video/*,.mov,.mkv"
              disabled={busy}
              className="sr-only"
              onChange={(e) => {
                addFiles(Array.from(e.target.files ?? []));
                e.target.value = ''; // so the same file can be picked again (to resume)
              }}
            />
          </label>
          <span className="muted" aria-live="polite">
            {rows.length === 0
              ? 'No videos added yet. You can pick several at once, and add more later.'
              : `${rows.length} video${rows.length === 1 ? '' : 's'} added below · ${fmtSize(rows.reduce((t, r) => t + r.size, 0))}`}
          </span>
        </div>
        <p className="muted dp-note">
          Large files upload in parts. If an upload stops, pick the same file again and it carries on from where it stopped.
          Recording time is read from each file (iPhones and most Android phones save it), which gives a first guess at how the
          two ends line up.
        </p>

        {rows.length > 0 && (
          <p className="up-steps">
            <b>Before you upload,</b> choose for each file which game it belongs to and which end it was filmed from. Files in
            the same new game become its End A and End B. Nothing is sent until you press Upload.
          </p>
        )}

        {batchStats && (
          <div className="up-overall" aria-live="polite">
            <div className="up-overall-top">
              <b>{batchStats.label}</b>
              <span className="muted">
                {fmtSize(batchStats.sent)} of {fmtSize(batchStats.total)}
                {batchStats.rate ? ` · ${fmtRate(batchStats.rate)} · ${fmtLeft(batchStats.left)}` : ''}
                {batchStats.saved ? ` · ${batchStats.saved} saved` : ''}
                {batchStats.failed ? ` · ${batchStats.failed} failed` : ''}
              </span>
            </div>
            <div className="ann-bar" role="progressbar" aria-label="All uploads" aria-valuenow={Math.round((100 * batchStats.sent) / batchStats.total)} aria-valuemin={0} aria-valuemax={100}>
              <i style={{ width: `${(100 * batchStats.sent) / batchStats.total}%` }} />
            </div>
            {busy && <span className="muted">Keep this tab open until it finishes. If it closes, pick the same files again to resume.</span>}
          </div>
        )}

        {rows.length > 0 && (
          <div className="pa-table-wrap">
            <table className="ann-table up-table">
              <thead>
                <tr>
                  <th scope="col">File</th>
                  <th scope="col">Game</th>
                  <th scope="col">End</th>
                  <th scope="col">Status</th>
                  <th scope="col">
                    <span className="sr-only">Remove</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => {
                  const g = r.target.kind === 'game' ? gameById[r.target.id] : undefined;
                  const free = g ? freeEnds(g) : ENDS;
                  return (
                  <tr key={r.key}>
                    <th scope="row">
                      <span className="cl-clip">
                        <b>{r.name}</b>
                        <span className="muted">
                          {fmtSize(r.size)}
                          {!r.file ? ' · on the server' : ''}
                        </span>
                      </span>
                    </th>
                    <td>
                      <select
                        className="ann-select"
                        aria-label={`Game for ${r.name}`}
                        value={targetValue(r.target)}
                        disabled={busy || isDone(r)}
                        onChange={(e) => {
                          const t = parseTarget(e.target.value);
                          const tg = t.kind === 'game' ? gameById[t.id] : undefined;
                          update(r.key, { target: t, ...(tg && !freeEnds(tg).includes(r.end) ? { end: freeEnds(tg)[0] } : {}) });
                        }}
                      >
                        <optgroup label="New game">
                          {Array.from({ length: rows.length }, (_, i) => i + 1).map((n) => (
                            <option key={n} value={`new:${n}`}>
                              New game {n}
                              {groups[n]?.title ? ` · ${groups[n].title}` : ''}
                            </option>
                          ))}
                        </optgroup>
                        {games.length > 0 && (
                          <optgroup label="Existing game (missing an end)">
                            {games.map((eg) => (
                              <option key={eg.id} value={`game:${eg.id}`}>
                                {eg.title} · needs {freeEnds(eg).map((e) => END_LABEL[e]).join(' or ')}
                              </option>
                            ))}
                          </optgroup>
                        )}
                        <option value="later">Upload only, assign later</option>
                      </select>
                    </td>
                    <td>
                      {r.target.kind === 'later' ? (
                        <span className="muted">—</span>
                      ) : (
                        <select
                          className="ann-select"
                          aria-label={`End for ${r.name}`}
                          value={r.end}
                          disabled={busy || isDone(r)}
                          onChange={(e) => update(r.key, { end: e.target.value as GameEnd })}
                        >
                          {ENDS.map((e) => (
                            <option key={e} value={e} disabled={!free.includes(e)}>
                              {END_LABEL[e]}
                              {free.includes(e) ? '' : ' (has video)'}
                            </option>
                          ))}
                        </select>
                      )}
                    </td>
                    <td>
                      <div className="up-status">
                        {r.phase === 'uploading' && r.progress !== null ? (
                          <>
                            <div className="ann-bar" role="progressbar" aria-label={`Uploading ${r.name}`} aria-valuenow={Math.round(r.progress * 100)} aria-valuemin={0} aria-valuemax={100}>
                              <i style={{ width: `${r.progress * 100}%` }} />
                            </div>
                            <span className="muted">
                              {Math.floor(r.progress * 100)}% · {fmtSize(r.progress * r.size)} of {fmtSize(r.size)}
                              {r.rate ? ` · ${fmtRate(r.rate)} · ${fmtLeft(((1 - r.progress) * r.size) / r.rate)}` : ''}
                            </span>
                          </>
                        ) : r.phase === 'error' ? (
                          <span className="dp-error">{r.error}</span>
                        ) : r.phase === 'saved' && r.savedGame ? (
                          <span>
                            <span className="status-chip analysis-done">Saved</span>{' '}
                            <Link href={`/dev/games/${r.savedGame.id}`}>{r.savedGame.title}</Link>
                          </span>
                        ) : r.phase === 'waiting' ? (
                          <span className="status-chip">On the server, not assigned</span>
                        ) : r.phase === 'saving' ? (
                          <span className="status-chip analysis-running">Saving to game…</span>
                        ) : r.phase === 'uploaded' ? (
                          <span className="status-chip analysis-done">Uploaded</span>
                        ) : r.phase === 'queued' ? (
                          <span className="muted">Waiting its turn</span>
                        ) : (
                          <span className="muted">Ready</span>
                        )}
                      </div>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="btn btn-ghost dp-small"
                        disabled={busy && !isDone(r)}
                        onClick={() => setRows((prev) => prev.filter((x) => x.key !== r.key))}
                      >
                        {isDone(r) ? 'Clear' : 'Remove'}
                      </button>
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {pending.length > 0 && (
        <section className="panel" aria-labelledby="srv-h">
          <div className="section-heading">
            <h3 id="srv-h">On the server</h3>
          </div>
          <p className="muted dp-note">
            Files you uploaded that are not in a game yet. Add a finished one to the list above to choose its game. A part-sent
            file resumes when you pick the same file again.
          </p>
          <ul className="up-done">
            {pending.map((u) => {
              const listed = rows.some((r) => r.uploadId === u.id);
              return (
                <li key={u.id}>
                  <b>{u.file_name}</b>
                  <span className="muted">
                    {fmtSize(u.size)}
                    {u.complete ? ' · uploaded' : ` · ${Math.floor((100 * u.received) / u.size)}% sent`}
                  </span>
                  {u.complete ? (
                    <button type="button" className="btn btn-secondary dp-small" disabled={busy || listed} onClick={() => addServerUpload(u)}>
                      {listed ? 'In the list' : 'Choose game'}
                    </button>
                  ) : (
                    <span className="muted">Pick the same file above to resume.</span>
                  )}
                  <button
                    type="button"
                    className="btn btn-ghost dp-small"
                    disabled={busy || listed}
                    onClick={() =>
                      window.confirm(`Delete "${u.file_name}" from the server?`) &&
                      discardPendingUpload(u.id)
                        .then(loadServer)
                        .catch((err) => toast.error(err instanceof Error ? err.message : 'Could not delete it'))
                    }
                  >
                    Delete
                  </button>
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {open.length > 0 && (
        <section className="panel" aria-labelledby="games-h">
          <div className="section-heading">
            <h3 id="games-h">Games</h3>
          </div>
          <div className="up-groups">
            {groupIds.map((g) => {
              const m = meta(g);
              const members = rows.filter((r) => inGroup(r, g));
              return (
                <fieldset key={g} className="up-group">
                  <legend>
                    New game {g}{' '}
                    <span className="muted">
                      ·{' '}
                      {members
                        .map((r) => `${END_LABEL[r.end]}: ${r.name}`)
                        .join(' · ')}
                    </span>
                  </legend>
                  <label className="field">
                    TITLE
                    <div className="input-shell">
                      <input value={m.title} maxLength={120} disabled={busy} onChange={(e) => setMeta(g, { title: e.target.value })} />
                    </div>
                  </label>
                  <div className="ann-option-row">
                    <label className="field">
                      PLAYERS
                      <div className="input-shell">
                        <select className="ann-select" value={m.pair} disabled={busy} onChange={(e) => setMeta(g, { pair: e.target.value })}>
                          <option value="">Choose a pair…</option>
                          {pairs.map((p) => (
                            <option key={p.id} value={p.id}>
                              {p.players.map((n) => n ?? '?').join(' vs ')}
                            </option>
                          ))}
                        </select>
                      </div>
                    </label>
                    <label className="field">
                      FORMAT
                      <div className="input-shell">
                        <select
                          className="ann-select"
                          value={m.courtMode}
                          disabled={busy}
                          onChange={(e) => setMeta(g, { courtMode: e.target.value as GroupMeta['courtMode'] })}
                        >
                          <option value="singles">Singles</option>
                          <option value="doubles">Doubles</option>
                        </select>
                      </div>
                    </label>
                  </div>
                </fieldset>
              );
            })}
          </div>
          {groupIds.length === 0 && <p className="muted dp-note">No new games: every file goes to an existing game or waits on the server.</p>}
          {pairs.length === 0 && <p className="muted dp-note">No player pairs yet. Two players must pair in the app first.</p>}
          {problems.length > 0 && (
            <ul className="dp-error up-problems">
              {problems.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          )}
          <button type="button" className="btn btn-primary" disabled={busy || problems.length > 0 || open.length === 0} onClick={submit}>
            {busy
              ? 'Uploading…'
              : open.some((r) => r.file && !r.uploadId)
                ? `Upload ${open.filter((r) => r.file && !r.uploadId).length} file(s) and save`
                : 'Save'}
          </button>
        </section>
      )}

      {done.length > 0 && (
        <section className="panel" aria-labelledby="done-h">
          <div className="section-heading">
            <h3 id="done-h">Created</h3>
          </div>
          <ul className="up-done">
            {done.map((g) => (
              <li key={g.id}>
                <b>{g.title}</b>
                <span className="muted">{g.recorded === 2 ? 'Both ends' : '1 end so far'}</span>
                <Link href={`/dev/games/${g.id}`} className="btn btn-ghost dp-small">
                  Open: trim and analyse
                </Link>
                {g.recorded === 2 && (
                  <span className="muted">
                    {g.sync && 'offset_s' in g.sync
                      ? `End B starts ${Math.abs(g.sync.offset_s).toFixed(1)} s ${g.sync.offset_s >= 0 ? 'after' : 'before'} End A (from recording time). Check it in Split view.`
                      : 'No recording time in the files: line the ends up in Split view.'}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}
