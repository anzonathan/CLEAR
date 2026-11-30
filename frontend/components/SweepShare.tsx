'use client';

import { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';
import { createSweepShareLink, getSweepShareLinks, revokeSweepShareLink, SweepShareLink } from '@/lib/api';
import { formatWhen } from '@/lib/game-format';

/** Make, copy and revoke no-login links to the whole sweep as one Markdown report. */
export default function SweepShare() {
  const [open, setOpen] = useState(false);
  const [links, setLinks] = useState<SweepShareLink[]>([]);
  const [days, setDays] = useState(14);
  const [label, setLabel] = useState('');
  const [names, setNames] = useState(false);
  const [busy, setBusy] = useState(false);
  const [armed, setArmed] = useState<string | null>(null);

  const load = useCallback(() => getSweepShareLinks().then(setLinks).catch(() => undefined), []);
  useEffect(() => {
    if (open) load();
  }, [open, load]);
  useEffect(() => {
    if (!armed) return;
    const t = window.setTimeout(() => setArmed(null), 3000);
    return () => window.clearTimeout(t);
  }, [armed]);

  const url = (l: SweepShareLink) => (typeof window === 'undefined' ? l.path : `${window.location.origin}${l.path}`);
  const copy = (l: SweepShareLink) =>
    navigator.clipboard.writeText(url(l)).then(
      () => toast.success('Link copied', { description: 'Paste it to the LLM and ask for the report.' }),
      () => toast.error('Could not copy. Select the link and copy it by hand.')
    );

  const create = () => {
    setBusy(true);
    createSweepShareLink({ expires_days: days, label, include_names: names })
      .then((l) => {
        setLabel('');
        setLinks((all) => [l, ...all]);
        return copy(l);
      })
      .catch((e) => toast.error('Could not make the link', { description: (e as Error).message }))
      .finally(() => setBusy(false));
  };

  const revoke = (l: SweepShareLink) => {
    if (armed !== l.id) return setArmed(l.id);
    setArmed(null);
    revokeSweepShareLink(l.id)
      .then((n) => setLinks((all) => all.map((x) => (x.id === n.id ? n : x))))
      .catch((e) => toast.error((e as Error).message));
  };

  const active = links.filter((l) => l.active);
  return (
    <div className="sh-wrap">
      <button type="button" className="btn btn-ghost" aria-expanded={open} onClick={() => setOpen(!open)}>
        Share report
      </button>
      {open && (
        <div className="sh-panel panel" role="dialog" aria-label="Share the sweep as a report">
          <p className="sw-hint">
            One page with all the data, results, models, training jobs and comments, in Markdown an LLM can read. It
            links to JSON and CSV versions too. <b>Anyone with the link can open it without logging in</b> until it
            expires or you revoke it.
          </p>
          <div className="sw-row">
            <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="Label, e.g. Final report" aria-label="Link label" className="sw-grow" />
            <select value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label="Expires after">
              {[1, 7, 14, 30, 90].map((d) => (
                <option key={d} value={d}>
                  {d} day{d === 1 ? '' : 's'}
                </option>
              ))}
            </select>
          </div>
          <label className="dp-check">
            <input type="checkbox" checked={names} onChange={(e) => setNames(e.target.checked)} />
            Include player names (left out by default; recordings show a game id instead)
          </label>
          <div className="sw-row">
            <button type="button" className="btn btn-primary dp-small" disabled={busy} onClick={create}>
              Make link and copy
            </button>
          </div>
          {active.length > 0 && (
            <ul className="sh-links">
              {active.map((l) => (
                <li key={l.id}>
                  <div className="sw-grow">
                    <b>{l.label || 'Report link'}</b>
                    <code className="sh-url">{url(l)}</code>
                    <span className="muted sw-hint">
                      Expires {formatWhen(l.expires_at)} · opened {l.use_count} time{l.use_count === 1 ? '' : 's'}
                      {l.include_names ? ' · with names' : ''}
                    </span>
                  </div>
                  <button type="button" className="btn btn-ghost dp-small" onClick={() => copy(l)}>
                    Copy
                  </button>
                  <a className="btn btn-ghost dp-small" href={l.path} target="_blank" rel="noreferrer">
                    Open
                  </a>
                  <button type="button" className="btn btn-ghost dp-small danger" onClick={() => revoke(l)}>
                    {armed === l.id ? 'Confirm revoke' : 'Revoke'}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
