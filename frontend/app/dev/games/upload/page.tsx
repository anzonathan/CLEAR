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
}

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
            },
          ]
    );

  const addFiles = (list: FileList | null) => {
    if (!list?.length) return;
    setRows((prev) => {
      const used = nextGroup(prev) - 1;
      const added = Array.from(list).map((file, i) => ({
        key: `${file.name}-${file.size}-${file.lastModified}-${Math.random().toString(36).slice(2, 7)}`,
        file,
        name: file.name,
        size: file.size,
        target: { kind: 'new', group: used + i + 1 } as Target,
        end: 'end_a' as GameEnd,
        progress: null,
        uploadId: null,
        error: '',
      }));
      return [...prev, ...added];
    });
  };

  const update = (key: string, patch: Partial<Row>) => setRows((prev) => prev.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const inGroup = (r: Row, g: number) => r.target.kind === 'new' && r.target.group === g;
  const groupIds = useMemo(
    () => Array.from(new Set(rows.flatMap((r) => (r.target.kind === 'new' ? [r.target.group] : [])))).sort((a, b) => a - b),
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
    ...Array.from(new Set(rows.flatMap((r) => (r.target.kind === 'game' ? [r.target.id] : [])))).flatMap((id) => {
      const g = gameById[id];
      const members = rows.filter((r) => r.target.kind === 'game' && r.target.id === id);
      const out: string[] = [];
      for (const e of ENDS) {
        const n = members.filter((r) => r.end === e).length;
        if (n && g && !freeEnds(g).includes(e)) out.push(`${g.title}: ${END_LABEL[e]} already has a recording.`);
        if (n > 1) out.push(`${g?.title ?? 'Game'} has two files for ${END_LABEL[e]}.`);
      }
      return out;
    }),
  ];

  const submit = async () => {
    setBusy(true);
    const created: DevGame[] = [];
    try {
      // Upload one file at a time: phones' videos are large and the link is the bottleneck.
      const ids: Record<string, string> = {};
      for (const r of rows) {
        if (r.uploadId || !r.file) {
          if (r.uploadId) ids[r.key] = r.uploadId;
          continue;
        }
        const file = r.file;
        update(r.key, { progress: 0, error: '' });
        try {
          const id = await uploadVideoFile(file, (f) => update(r.key, { progress: f }));
          ids[r.key] = id;
          update(r.key, { uploadId: id, progress: 1 });
        } catch (err) {
          update(r.key, { error: err instanceof Error ? err.message : 'Upload failed', progress: null });
          throw err;
        }
      }
      for (const g of groupIds) {
        const members = rows.filter((r) => inGroup(r, g));
        const m = meta(g);
        const ends: Partial<Record<GameEnd, string>> = {};
        members.forEach((r) => (ends[r.end] = ids[r.key]));
        try {
          const game = await createUploadGame({ connection_id: m.pair, title: m.title, court_mode: m.courtMode, ends });
          created.push(game);
          setRows((prev) => prev.filter((r) => !inGroup(r, g)));
        } catch (err) {
          const msg = err instanceof Error ? err.message : 'Could not create the game';
          members.forEach((r) => update(r.key, { error: msg }));
        }
      }
      for (const r of rows) {
        if (r.target.kind !== 'game') continue;
        try {
          const game = await attachUploadToGame(r.target.id, r.end, ids[r.key]);
          created.push(game);
          setRows((prev) => prev.filter((x) => x.key !== r.key));
        } catch (err) {
          update(r.key, { error: err instanceof Error ? err.message : 'Could not add it to the game' });
        }
      }
      const later = rows.filter((r) => r.target.kind === 'later').length;
      setRows((prev) => prev.filter((r) => r.target.kind !== 'later'));
      if (created.length) toast.success(`${created.length} game(s) saved`);
      if (later) toast.success(`${later} file(s) uploaded`, { description: 'They wait under "On the server" until you assign them.' });
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Upload failed');
    } finally {
      setDone((prev) => [...created, ...prev]);
      setBusy(false);
      loadServer();
    }
  };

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
        <label className="field">
          VIDEO FILES
          <div className="input-shell">
            <input
              type="file"
              multiple
              accept="video/*,.mov,.mkv"
              disabled={busy}
              onChange={(e) => {
                addFiles(e.target.files);
                e.target.value = '';
              }}
            />
          </div>
        </label>
        <p className="muted dp-note">
          Large files upload in parts. If an upload stops, pick the same file again and it carries on from where it stopped.
          Recording time is read from each file (iPhones and most Android phones save it), which gives a first guess at how the
          two ends line up.
        </p>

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
                        disabled={busy}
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
                          disabled={busy}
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
                      {r.error ? (
                        <span className="dp-error">{r.error}</span>
                      ) : r.uploadId ? (
                        <span className="status-chip analysis-done">Uploaded</span>
                      ) : r.progress !== null ? (
                        <div className="ann-bar" role="progressbar" aria-label={`Uploading ${r.name}`} aria-valuenow={Math.round(r.progress * 100)} aria-valuemin={0} aria-valuemax={100}>
                          <i style={{ width: `${r.progress * 100}%` }} />
                        </div>
                      ) : (
                        <span className="muted">Ready</span>
                      )}
                    </td>
                    <td>
                      <button
                        type="button"
                        className="btn btn-ghost dp-small"
                        disabled={busy}
                        onClick={() => setRows((prev) => prev.filter((x) => x.key !== r.key))}
                      >
                        Remove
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

      {rows.length > 0 && (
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
          <button type="button" className="btn btn-primary" disabled={busy || problems.length > 0} onClick={submit}>
            {busy ? 'Uploading…' : rows.some((r) => r.file && !r.uploadId) ? 'Upload and save' : 'Save'}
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
