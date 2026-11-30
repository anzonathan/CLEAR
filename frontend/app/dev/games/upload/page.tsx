'use client';

import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { toast } from 'sonner';
import { DevGame, GameEnd, PlayerPair, createUploadGame, getPlayerPairs, uploadVideoFile } from '@/lib/api';
import { END_LABEL } from '@/lib/game-format';

interface Row {
  key: string;
  file: File;
  group: number;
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

export default function UploadRecordingsPage() {
  const [rows, setRows] = useState<Row[]>([]);
  const [groups, setGroups] = useState<Record<number, GroupMeta>>({});
  const [pairs, setPairs] = useState<PlayerPair[]>([]);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<DevGame[]>([]);

  useEffect(() => {
    getPlayerPairs()
      .then(setPairs)
      .catch((err) => toast.error(err instanceof Error ? err.message : 'Could not load player pairs'));
  }, []);

  const addFiles = (list: FileList | null) => {
    if (!list?.length) return;
    setRows((prev) => {
      const used = prev.reduce((m, r) => Math.max(m, r.group), 0);
      const added = Array.from(list).map((file, i) => ({
        key: `${file.name}-${file.size}-${file.lastModified}-${Math.random().toString(36).slice(2, 7)}`,
        file,
        group: used + i + 1,
        end: 'end_a' as GameEnd,
        progress: null,
        uploadId: null,
        error: '',
      }));
      return [...prev, ...added];
    });
  };

  const update = (key: string, patch: Partial<Row>) => setRows((prev) => prev.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const groupIds = useMemo(() => Array.from(new Set(rows.map((r) => r.group))).sort((a, b) => a - b), [rows]);
  const meta = (g: number): GroupMeta => {
    const first = rows.find((r) => r.group === g);
    return groups[g] ?? { title: first ? stem(first.file.name) : '', pair: pairs[0]?.id ?? '', courtMode: 'singles' };
  };
  const setMeta = (g: number, patch: Partial<GroupMeta>) => setGroups((prev) => ({ ...prev, [g]: { ...meta(g), ...patch } }));

  const problems = groupIds.flatMap((g) => {
    const members = rows.filter((r) => r.group === g);
    const out: string[] = [];
    for (const e of ['end_a', 'end_b'] as GameEnd[]) {
      if (members.filter((r) => r.end === e).length > 1) out.push(`Game ${g} has two files for ${END_LABEL[e]}.`);
    }
    if (!meta(g).pair) out.push(`Game ${g}: choose the players.`);
    return out;
  });

  const submit = async () => {
    setBusy(true);
    const created: DevGame[] = [];
    try {
      // Upload one file at a time: phones' videos are large and the link is the bottleneck.
      const ids: Record<string, string> = {};
      for (const r of rows) {
        if (r.uploadId) {
          ids[r.key] = r.uploadId;
          continue;
        }
        update(r.key, { progress: 0, error: '' });
        try {
          const id = await uploadVideoFile(r.file, (f) => update(r.key, { progress: f }));
          ids[r.key] = id;
          update(r.key, { uploadId: id, progress: 1 });
        } catch (err) {
          update(r.key, { error: err instanceof Error ? err.message : 'Upload failed', progress: null });
          throw err;
        }
      }
      for (const g of groupIds) {
        const members = rows.filter((r) => r.group === g);
        const m = meta(g);
        const ends: Partial<Record<GameEnd, string>> = {};
        members.forEach((r) => (ends[r.end] = ids[r.key]));
        try {
          const game = await createUploadGame({ connection_id: m.pair, title: m.title, court_mode: m.courtMode, ends });
          created.push(game);
          setRows((prev) => prev.filter((r) => r.group !== g));
        } catch (err) {
          const msg = err instanceof Error ? err.message : 'Could not create the game';
          members.forEach((r) => update(r.key, { error: msg }));
        }
      }
      if (created.length) toast.success(`${created.length} game(s) created`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Upload failed');
    } finally {
      setDone((prev) => [...created, ...prev]);
      setBusy(false);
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
            use them as End A and End B. You can trim each game into segments and line up the two ends afterwards.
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
          Large files upload in parts. Recording time is read from each file (iPhones and most Android phones save it), which
          gives a first guess at how the two ends line up.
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
                {rows.map((r) => (
                  <tr key={r.key}>
                    <th scope="row">
                      <span className="cl-clip">
                        <b>{r.file.name}</b>
                        <span className="muted">{fmtSize(r.file.size)}</span>
                      </span>
                    </th>
                    <td>
                      <select
                        className="ann-select"
                        aria-label={`Game for ${r.file.name}`}
                        value={r.group}
                        disabled={busy}
                        onChange={(e) => update(r.key, { group: Number(e.target.value) })}
                      >
                        {Array.from({ length: rows.length }, (_, i) => i + 1).map((g) => (
                          <option key={g} value={g}>
                            Game {g}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <select
                        className="ann-select"
                        aria-label={`End for ${r.file.name}`}
                        value={r.end}
                        disabled={busy}
                        onChange={(e) => update(r.key, { end: e.target.value as GameEnd })}
                      >
                        <option value="end_a">{END_LABEL.end_a}</option>
                        <option value="end_b">{END_LABEL.end_b}</option>
                      </select>
                    </td>
                    <td>
                      {r.error ? (
                        <span className="dp-error">{r.error}</span>
                      ) : r.uploadId ? (
                        <span className="status-chip analysis-done">Uploaded</span>
                      ) : r.progress !== null ? (
                        <div className="ann-bar" role="progressbar" aria-label={`Uploading ${r.file.name}`} aria-valuenow={Math.round(r.progress * 100)} aria-valuemin={0} aria-valuemax={100}>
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
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {groupIds.length > 0 && (
        <section className="panel" aria-labelledby="games-h">
          <div className="section-heading">
            <h3 id="games-h">Games</h3>
          </div>
          <div className="up-groups">
            {groupIds.map((g) => {
              const m = meta(g);
              const members = rows.filter((r) => r.group === g);
              return (
                <fieldset key={g} className="up-group">
                  <legend>
                    Game {g}{' '}
                    <span className="muted">
                      ·{' '}
                      {members
                        .map((r) => `${END_LABEL[r.end]}: ${r.file.name}`)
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
          {pairs.length === 0 && <p className="muted dp-note">No player pairs yet. Two players must pair in the app first.</p>}
          {problems.length > 0 && (
            <ul className="dp-error up-problems">
              {problems.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          )}
          <button type="button" className="btn btn-primary" disabled={busy || problems.length > 0} onClick={submit}>
            {busy ? 'Uploading…' : `Upload and create ${groupIds.length} game${groupIds.length === 1 ? '' : 's'}`}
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
                <span className="muted">{g.recorded === 2 ? 'Both ends' : '1 end'}</span>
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
