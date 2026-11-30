'use client';

import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { getCameras, setCameraOverlays } from '@/lib/api';
import { resolveWsUrl } from '@/lib/webrtc';
import CourtDiagram from './CourtDiagram';

interface CamMeta {
  online?: boolean;
  fps?: number;
  inference_ms?: number;
  device?: string;
  detections?: Record<string, number>;
  calibration?: { ready?: boolean };
  players?: Record<string, { speed_kmh: number; max_speed_kmh: number; distance_m: number; strokes: Record<string, number> }>;
  pose?: 'on' | 'off' | 'unavailable';
}

const LAYERS: { key: string; label: string; hint?: string }[] = [
  { key: 'tracked', label: 'Player IDs' },
  { key: 'stats', label: 'Speed + distance' },
  { key: 'pose', label: 'Skeleton', hint: 'Runs a pose model: lowers live FPS' },
  { key: 'strokes', label: 'Stroke labels', hint: 'Experimental. Needs the pose model; labels show just after each swing' },
  { key: 'person', label: 'Other people' },
  { key: 'ball', label: 'Ball' },
  { key: 'racket', label: 'Racket' },
  { key: 'court', label: 'Court lines' },
];

/** Live overlay switches for one camera. The raw recording is always clean. */
function OverlayToggles({ cameraId }: { cameraId: string }) {
  const [layers, setLayers] = useState<Record<string, boolean> | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    getCameras()
      .then((r) => setLayers(r.cameras.find((c) => c.id === cameraId)?.overlays ?? null))
      .catch(() => setLayers(null));
  }, [cameraId]);

  if (!layers) return null;
  const flip = async (key: string, on: boolean) => {
    setBusy(true);
    setLayers({ ...layers, [key]: on });
    try {
      const r = await setCameraOverlays(cameraId, { [key]: on });
      setLayers(r.overlays);
    } catch (err) {
      setLayers({ ...layers, [key]: !on });
      toast.error(err instanceof Error ? err.message : 'Could not change the overlay');
    } finally {
      setBusy(false);
    }
  };
  return (
    <fieldset className="feed-layers" disabled={busy}>
      <legend className="sr-only">Overlay layers</legend>
      {LAYERS.map((l) => (
        <label key={l.key} className="dp-check" title={l.hint}>
          <input type="checkbox" checked={layers[l.key] ?? false} onChange={(e) => flip(l.key, e.target.checked)} />
          <span>{l.label}</span>
        </label>
      ))}
    </fieldset>
  );
}

/** One camera's annotated stream: JPEG frames as binary messages, stats as JSON. */
export function CameraFeed({
  cameraId,
  label,
  who,
  controls = false,
}: {
  cameraId: string;
  label: string;
  who?: string;
  /** Show overlay switches and per-player live stats (developer view). */
  controls?: boolean;
}) {
  const [src, setSrc] = useState<string | null>(null);
  const [meta, setMeta] = useState<CamMeta | null>(null);
  const [stream, setStream] = useState<{ kbps?: number; width?: number; quality?: number; throttled?: boolean } | null>(null);
  const [state, setState] = useState<'connecting' | 'live' | 'waiting' | 'denied'>('connecting');
  const urlRef = useRef<string | null>(null);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket;
    const open = () => {
      ws = new WebSocket(`${resolveWsUrl()}/ws/field/view/${encodeURIComponent(cameraId)}/`);
      ws.binaryType = 'blob';
      ws.onmessage = (ev) => {
        if (typeof ev.data === 'string') {
          try {
            const msg = JSON.parse(ev.data);
            if (msg.type === 'meta') {
              setMeta(msg.camera);
              setStream(msg.stream ?? null);
            }
            if (msg.type === 'state') setState('waiting');
          } catch {
            /* ignore */
          }
          return;
        }
        const next = URL.createObjectURL(ev.data as Blob);
        if (urlRef.current) URL.revokeObjectURL(urlRef.current);
        urlRef.current = next;
        setSrc(next);
        setState('live');
      };
      ws.onclose = (ev) => {
        if (closed) return;
        if (ev.code === 1008) setState('denied');
        else window.setTimeout(open, 2000);
      };
    };
    open();
    return () => {
      closed = true;
      ws?.close();
      if (urlRef.current) URL.revokeObjectURL(urlRef.current);
    };
  }, [cameraId]);

  const det = meta?.detections ?? {};
  return (
    <figure className="feed">
      <div className="feed-frame">
        {src ? <img src={src} alt={`${label} live view`} /> : <span className="muted">{state === 'denied' ? 'Not allowed' : 'Waiting for frames…'}</span>}
        <span className={`link-chip link-${state === 'live' && meta?.online ? 'live' : 'standby'}`}>
          <i aria-hidden="true" />
          {label}
        </span>
      </div>
      <figcaption>
        <span>{who ?? '—'}</span>
        <span className="feed-stats">
          {meta?.fps != null && <>{Number(meta.fps).toFixed(1)} fps</>}
          {meta?.inference_ms != null && <> · {Math.round(meta.inference_ms)} ms</>}
          {meta?.device && <> · {meta.device}</>}
          {Object.keys(det).length > 0 && <> · {Object.entries(det).map(([k, v]) => `${k} ${v}`).join(', ')}</>}
          {stream?.kbps ? <> · {(stream.kbps / 1000).toFixed(1)} Mbps</> : null}
          {stream?.width ? <> · {stream.width}px q{Math.round((stream.quality ?? 0) * 100)}</> : null}
          {stream?.throttled && <> · <b className="warn">weak signal</b></>}
          {meta?.calibration && !meta.calibration.ready && <> · <b className="warn">uncalibrated</b></>}
          {meta?.pose === 'unavailable' && <> · <b className="warn">pose model unavailable</b></>}
        </span>
      </figcaption>
      {controls && meta?.players && Object.keys(meta.players).length > 0 && (
        <dl className="feed-players">
          {Object.entries(meta.players).map(([pid, p]) => {
            const strokes = Object.entries(p.strokes ?? {});
            return (
              <div key={pid}>
                <dt>{pid === '1' ? 'P1 near' : 'P2 far'}</dt>
                <dd>
                  {p.speed_kmh.toFixed(0)} km/h · top {p.max_speed_kmh.toFixed(0)} · {p.distance_m.toFixed(0)} m
                  {strokes.length > 0 && <> · {strokes.map(([k, v]) => `${k} ${v}`).join(', ')}</>}
                </dd>
              </div>
            );
          })}
        </dl>
      )}
      {controls && <OverlayToggles cameraId={cameraId} />}
    </figure>
  );
}

interface Fused {
  frame_index: number;
  ball: { x_m: number; y_m: number; speed_kmh: number; conf: number; is_predicted: boolean; source_camera: string } | null;
  players: Record<string, { label: string; court_half: string; x_m: number; y_m: number; speed_kmh: number }>;
  ball_trail: number[][];
}

/** Fused two-camera state from /ws/field/match/, drawn on a court. */
export function LiveCourt({ cameraNames }: { cameraNames: Record<string, string> }) {
  const [fused, setFused] = useState<Fused | null>(null);
  const [topSpeed, setTopSpeed] = useState(0);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket;
    const open = () => {
      ws = new WebSocket(`${resolveWsUrl()}/ws/field/match/`);
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === 'fused' && msg.fused) {
            setFused(msg.fused);
            const s = msg.fused.ball?.speed_kmh ?? 0;
            setTopSpeed((t) => (s > t && s < 300 ? s : t));
          }
        } catch {
          /* ignore */
        }
      };
      ws.onclose = (ev) => {
        if (!closed && ev.code !== 1008) window.setTimeout(open, 2000);
      };
    };
    open();
    return () => {
      closed = true;
      ws?.close();
    };
  }, []);

  const ball = fused?.ball;
  const players = Object.entries(fused?.players ?? {}).map(([id, p]) => ({ id: p.label || id, x: p.x_m, y: p.y_m }));
  return (
    <div className="live-court">
      <CourtDiagram
        label="Fused live court"
        ball={ball ? { x: ball.x_m, y: ball.y_m, predicted: ball.is_predicted } : null}
        trail={(fused?.ball_trail ?? []).map(([x, y]) => ({ x, y }))}
        players={players}
      />
      <dl className="live-readout">
        <div><dt>Ball speed</dt><dd>{ball ? Math.round(ball.speed_kmh) : '—'}<small> km/h</small></dd></div>
        <div><dt>Top speed</dt><dd>{topSpeed ? Math.round(topSpeed) : '—'}<small> km/h</small></dd></div>
        <div><dt>Seen by</dt><dd className="small">{ball ? cameraNames[ball.source_camera] ?? ball.source_camera : '—'}{ball?.is_predicted ? ' (predicted)' : ''}</dd></div>
        <div><dt>Players</dt><dd>{players.length}</dd></div>
        <div><dt>Frame</dt><dd className="small">{fused?.frame_index ?? '—'}</dd></div>
      </dl>
    </div>
  );
}
