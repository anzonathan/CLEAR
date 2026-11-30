'use client';

import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { createExportLink, getExportLinks, revokeExportLink, ExportShareLink } from '@/lib/api';

const EXPIRY = [1, 7, 30, 90];

function fullUrl(path: string) {
  return typeof window === 'undefined' ? path : `${window.location.origin}${path}`;
}

async function copy(text: string, what: string) {
  try {
    await navigator.clipboard.writeText(text);
    toast.success(`${what} copied`);
  } catch {
    toast.error('Could not copy. Select the text and copy it by hand.');
  }
}

/** Share links for one finished export: create, copy (URL or wget command), revoke. */
export default function ExportLinks({ exportId, fileName }: { exportId: string; fileName: string }) {
  const [links, setLinks] = useState<ExportShareLink[] | null>(null);
  const [days, setDays] = useState(7);
  const [label, setLabel] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    getExportLinks(exportId)
      .then(setLinks)
      .catch((err) => toast.error('Could not load links', { description: err.message }));
  }, [exportId]);

  const create = async () => {
    setBusy(true);
    try {
      const link = await createExportLink(exportId, days, label.trim() || undefined);
      setLinks((ls) => [link, ...(ls ?? [])]);
      setLabel('');
      copy(fullUrl(link.path), 'Link');
    } catch (err) {
      toast.error('Could not create link', { description: (err as Error).message });
    } finally {
      setBusy(false);
    }
  };

  const revoke = async (l: ExportShareLink) => {
    if (!confirm('Revoke this link? Anyone using it will get "link invalid" from now on.')) return;
    try {
      const updated = await revokeExportLink(exportId, l.id);
      setLinks((ls) => (ls ?? []).map((x) => (x.id === l.id ? updated : x)));
    } catch (err) {
      toast.error('Could not revoke', { description: (err as Error).message });
    }
  };

  const active = (links ?? []).filter((l) => l.active);
  const inactive = (links ?? []).filter((l) => !l.active);

  return (
    <div className="xl">
      <p className="muted xl-warn">
        Anyone with the link can download this export without logging in, including any player video in it. Share it only with
        people and machines you trust, and revoke it when training is done.
      </p>
      <div className="xl-new">
        <label className="xl-field">
          <span>Expires in</span>
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {EXPIRY.map((d) => (
              <option key={d} value={d}>
                {d} day{d === 1 ? '' : 's'}
              </option>
            ))}
          </select>
        </label>
        <label className="xl-field xl-grow">
          <span>Label (optional)</span>
          <input value={label} maxLength={120} placeholder="e.g. Colab YOLO run" onChange={(e) => setLabel(e.target.value)} />
        </label>
        <button type="button" className="btn btn-primary dp-small" disabled={busy} onClick={create}>
          Create link
        </button>
      </div>

      {links === null ? (
        <p className="muted">Loading links…</p>
      ) : active.length === 0 ? (
        <p className="muted">No active links.</p>
      ) : (
        <ul className="xl-list">
          {active.map((l) => {
            const url = fullUrl(l.path);
            const wget = `wget -c -O ${fileName} "${url}"`;
            return (
              <li key={l.id}>
                <div className="xl-top">
                  <b>{l.label || 'Download link'}</b>
                  <span className="muted">
                    expires {new Date(l.expires_at).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })} ·{' '}
                    {l.download_count} download{l.download_count === 1 ? '' : 's'}
                  </span>
                </div>
                <code className="xl-code">{url}</code>
                <div className="xl-actions">
                  <button type="button" className="btn btn-ghost dp-small" onClick={() => copy(url, 'Link')}>
                    Copy link
                  </button>
                  <button type="button" className="btn btn-ghost dp-small" onClick={() => copy(wget, 'wget command')}>
                    Copy wget command
                  </button>
                  <button type="button" className="btn btn-ghost danger dp-small" onClick={() => revoke(l)}>
                    Revoke
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {inactive.length > 0 && (
        <p className="muted xl-old">
          {inactive.length} expired or revoked link{inactive.length === 1 ? '' : 's'} (no longer work).
        </p>
      )}
    </div>
  );
}
