'use client';

/**
 * Post-analysis replay: the recording next to a top-down court, in sync frame by frame.
 * Frame N of the browser video is frame N of the analysis (see backend media.py), so the
 * court is drawn from the tracks row for round(currentTime * fps).
 *
 * The tracker's slot 1 is whoever is on the near half (court y > net), slot 2 the far half.
 * The "Who is who" panel records which person is in each slot, with a new span each time
 * the players change ends, so per-person stats follow the person.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';
import {
  clearReplayPlayers,
  gameVideoUrl,
  getReplayData,
  getReplayIndex,
  prepareGameVideo,
  saveReplayPlayers,
  GameEnd,
  GameStats,
  PlayerSpan,
  ReplayData,
  ReplayIndex,
  ReplayScope,
  ReplayServe,
} from '@/lib/api';

const W = 10.97;
const L = 23.77;
const ALLEY = 1.37;
const NET = L / 2;
const SVC = 6.4;
const PAD = 2.2;
const SLOT_COLOR = { 1: '#3b9be3', 2: '#f28a24' } as const;
const IN_COLOR = '#6cc070';
const OUT_COLOR = '#e35b5b';
const BALL_COLOR = '#e8f25a';

type Layer = 'ball' | 'ballTrail' | 'players' | 'playerTrails' | 'bounces' | 'serves' | 'strokes' | 'heatmap';
const LAYERS: { key: Layer; label: string }[] = [
  { key: 'ball', label: 'Ball' },
  { key: 'ballTrail', label: 'Ball trail' },
  { key: 'players', label: 'Players' },
  { key: 'playerTrails', label: 'Player trails' },
  { key: 'bounces', label: 'Bounces & calls' },
  { key: 'serves', label: 'Serves' },
  { key: 'strokes', label: 'Strokes' },
  { key: 'heatmap', label: 'Heatmap' },
];
const DEFAULT_LAYERS: Record<Layer, boolean> = {
  ball: true,
  ballTrail: true,
  players: true,
  playerTrails: false,
  bounces: true,
  serves: true,
  strokes: false,
  heatmap: false,
};
const SPEEDS = [0.25, 0.5, 1, 2];
const SHOT_CLOCK_S = 25;
const SERVE_COLOR = { in: IN_COLOR, let: '#e3c35b', fault: OUT_COLOR, uncertain: '#9aa3a0' } as const;
const SERVE_WORD = { in: 'IN', let: 'LET', fault: 'FAULT', uncertain: 'not seen' } as const;

/** Court rectangle (x0, y0, x1, y1 in metres) of a singles service box. */
function serviceBox(box: string): [number, number, number, number] | null {
  const alley = 1.37;
  const cx = W / 2;
  const far = box.startsWith('service_far');
  const left = box.endsWith('_left');
  const [x0, x1] = left ? [alley, cx] : [cx, W - alley];
  const [y0, y1] = far ? [NET - SVC, NET] : [NET, NET + SVC];
  return box.startsWith('service_') ? [x0, y0, x1, y1] : null;
}

function serveLabel(s: ReplayServe) {
  return `${s.number === 2 ? '2nd' : '1st'} serve · ${s.side} · ${SERVE_WORD[s.status]}${s.double_fault ? ' · double fault' : ''}`;
}

/** Index of the last frame <= f in a sorted array, or -1. */
function lastAtOrBefore(arr: number[], f: number) {
  let lo = 0;
  let hi = arr.length - 1;
  let ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (arr[mid] <= f) {
      ans = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return ans;
}

function spanAt(spans: PlayerSpan[], frame: number) {
  let s: PlayerSpan | null = null;
  for (const x of spans) {
    if (x.from_frame <= frame) s = x;
    else break;
  }
  return s;
}

function fmtTime(s: number) {
  const m = Math.floor(s / 60);
  return `${m}:${(s - m * 60).toFixed(1).padStart(4, '0')}`;
}

export default function Replay({
  scope,
  gameId,
  onStats,
}: {
  scope: ReplayScope;
  gameId: string;
  onStats?: (stats: GameStats | null) => void;
}) {
  const [index, setIndex] = useState<ReplayIndex | null>(null);
  const [runKey, setRunKey] = useState<string>('');
  const [data, setData] = useState<ReplayData | null>(null);
  const [videoState, setVideoState] = useState<'idle' | 'converting' | 'ready' | 'error'>('idle');
  const [videoError, setVideoError] = useState('');
  const [layers, setLayers] = useState(DEFAULT_LAYERS);
  const [frame, setFrame] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [rate, setRate] = useState(1);
  const [spans, setSpans] = useState<PlayerSpan[]>([]);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState('');

  const videoRef = useRef<HTMLVideoElement>(null);
  const courtRef = useRef<HTMLCanvasElement>(null);
  const heatRef = useRef<HTMLCanvasElement | null>(null);
  const frameRef = useRef(0);

  // ------------------------------------------------------------ load index and run
  useEffect(() => {
    getReplayIndex(scope, gameId)
      .then((idx) => {
        setIndex(idx);
        onStats?.(idx.stats);
        const first = idx.runs.find((r) => r.assigned) ?? idx.runs[0];
        if (first) setRunKey(first.key);
      })
      .catch((err) => setLoadError(err.message));
  }, [scope, gameId]); // eslint-disable-line react-hooks/exhaustive-deps

  const run = index?.runs.find((r) => r.key === runKey) ?? null;

  useEffect(() => {
    if (!runKey || !index) return;
    setData(null);
    getReplayData(scope, gameId, runKey)
      .then((d) => {
        setData(d);
        setSpans(index.player_map.runs?.[runKey]?.spans ?? []);
        setFrame(d.run.start_frame);
        frameRef.current = d.run.start_frame;
      })
      .catch((err) => toast.error('Could not load the replay', { description: err.message }));
  }, [scope, gameId, runKey]); // eslint-disable-line react-hooks/exhaustive-deps

  // ------------------------------------------------------------ video
  const end = run?.end;
  useEffect(() => {
    if (!end) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    setVideoState('converting');
    const poll = async () => {
      try {
        const r = await prepareGameVideo(scope, gameId, end as GameEnd, 'raw');
        if (cancelled) return;
        if (r.state === 'ready') setVideoState('ready');
        else if (r.state === 'error') {
          setVideoState('error');
          setVideoError(r.error || 'Conversion failed');
        } else timer = setTimeout(poll, 3000);
      } catch (err) {
        if (!cancelled) {
          setVideoState('error');
          setVideoError((err as Error).message);
        }
      }
    };
    poll();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [scope, gameId, end]);

  const fps = data?.fps ?? 30;
  const startFrame = data?.run.start_frame ?? 0;
  const lastFrame = data ? data.tracks.frame[data.tracks.frame.length - 1] ?? startFrame : startFrame;

  const seekFrame = useCallback(
    (f: number) => {
      const v = videoRef.current;
      const clamped = Math.max(startFrame, Math.min(lastFrame, Math.round(f)));
      frameRef.current = clamped;
      setFrame(clamped);
      if (v) v.currentTime = (clamped + 0.5) / fps; // middle of the frame, never the boundary
    },
    [startFrame, lastFrame, fps]
  );

  // Video time -> frame, every displayed frame when supported.
  useEffect(() => {
    const v = videoRef.current;
    if (!v || videoState !== 'ready' || !data) return;
    let handle = 0;
    let raf = 0;
    const tick = () => {
      const f = Math.floor(v.currentTime * fps + 1e-6);
      if (f !== frameRef.current) {
        frameRef.current = f;
        setFrame(f);
      }
      if (f >= lastFrame && !v.paused) v.pause(); // a segment ends before the recording does
    };
    type RVFC = HTMLVideoElement & { requestVideoFrameCallback?: (cb: () => void) => number; cancelVideoFrameCallback?: (h: number) => void };
    const rv = v as RVFC;
    if (rv.requestVideoFrameCallback) {
      const loop = () => {
        tick();
        handle = rv.requestVideoFrameCallback!(loop);
      };
      handle = rv.requestVideoFrameCallback(loop);
    } else {
      const loop = () => {
        tick();
        raf = requestAnimationFrame(loop);
      };
      raf = requestAnimationFrame(loop);
    }
    const onSeeked = () => tick();
    v.addEventListener('seeked', onSeeked);
    return () => {
      if (rv.cancelVideoFrameCallback && handle) rv.cancelVideoFrameCallback(handle);
      cancelAnimationFrame(raf);
      v.removeEventListener('seeked', onSeeked);
    };
  }, [videoState, data, fps, lastFrame]);

  useEffect(() => {
    if (videoRef.current) videoRef.current.playbackRate = rate;
  }, [rate, videoState]);

  const onLoaded = () => seekFrame(startFrame);

  const togglePlay = () => {
    const v = videoRef.current;
    if (!v) return;
    if (v.paused) {
      if (frameRef.current >= lastFrame) seekFrame(startFrame);
      v.play().catch(() => undefined);
    } else v.pause();
  };

  // ------------------------------------------------------------ who is who
  const names = useMemo(() => Object.fromEntries((index?.players ?? []).map((p) => [p.id, p.name])), [index]);
  const current = spanAt(spans, frame);
  const slotName = (slot: 1 | 2, f = frame) => {
    const s = spanAt(spans, f);
    return s ? names[s[slot === 1 ? 'p1' : 'p2']] ?? '?' : slot === 1 ? 'Near half' : 'Far half';
  };

  const persist = async (next: PlayerSpan[]) => {
    setSaving(true);
    try {
      const res = next.length
        ? await saveReplayPlayers(scope, gameId, runKey, next)
        : await clearReplayPlayers(scope, gameId, runKey);
      const saved = res.player_map.runs?.[runKey]?.spans ?? [];
      setSpans(saved);
      setIndex((idx) =>
        idx
          ? {
              ...idx,
              player_map: res.player_map,
              stats: res.stats,
              runs: idx.runs.map((r) => (r.key === runKey ? { ...r, assigned: saved.length > 0 } : r)),
            }
          : idx
      );
      onStats?.(res.stats);
      toast.success(next.length ? 'Saved. Stats updated.' : 'Cleared');
    } catch (err) {
      toast.error('Could not save', { description: (err as Error).message });
    } finally {
      setSaving(false);
    }
  };

  const setBlueAt = (personId: string) => {
    const other = index?.players.find((p) => p.id !== personId)?.id;
    if (!other) return;
    const at = spans.length ? frame : startFrame;
    const rest = spans.filter((s) => s.from_frame !== at);
    persist([...rest, { from_frame: at, p1: personId, p2: other }].sort((a, b) => a.from_frame - b.from_frame));
  };

  const switchEndsHere = () => {
    if (!current) return;
    const rest = spans.filter((s) => s.from_frame !== frame);
    persist([...rest, { from_frame: frame, p1: current.p2, p2: current.p1 }].sort((a, b) => a.from_frame - b.from_frame));
  };

  const removeSpan = (f: number) => persist(spans.filter((s) => s.from_frame !== f));

  // ------------------------------------------------------------ heatmap (whole run, 0.5 m cells)
  useEffect(() => {
    if (!data) return;
    const cell = 0.5;
    const nx = Math.ceil((W + 2 * PAD) / cell);
    const ny = Math.ceil((L + 2 * PAD) / cell);
    const grids = { 1: new Float32Array(nx * ny), 2: new Float32Array(nx * ny) };
    const t = data.tracks;
    for (let i = 0; i < t.frame.length; i++) {
      for (const slot of [1, 2] as const) {
        const x = slot === 1 ? t.p1x[i] : t.p2x[i];
        const y = slot === 1 ? t.p1y[i] : t.p2y[i];
        if (x == null || y == null) continue;
        const cx = Math.floor((x + PAD) / cell);
        const cy = Math.floor((y + PAD) / cell);
        if (cx >= 0 && cy >= 0 && cx < nx && cy < ny) grids[slot][cy * nx + cx] += 1;
      }
    }
    const c = document.createElement('canvas');
    c.width = nx;
    c.height = ny;
    const ctx = c.getContext('2d')!;
    const img = ctx.createImageData(nx, ny);
    for (const slot of [1, 2] as const) {
      const g = grids[slot];
      let max = 0;
      for (let k = 0; k < g.length; k++) max = Math.max(max, g[k]);
      if (!max) continue;
      const [r, gg, b] = slot === 1 ? [59, 155, 227] : [242, 138, 36];
      for (let k = 0; k < g.length; k++) {
        if (!g[k]) continue;
        const a = Math.min(1, Math.sqrt(g[k] / max)) * 220;
        if (a > img.data[k * 4 + 3]) {
          img.data[k * 4] = r;
          img.data[k * 4 + 1] = gg;
          img.data[k * 4 + 2] = b;
          img.data[k * 4 + 3] = a;
        }
      }
    }
    ctx.putImageData(img, 0, 0);
    heatRef.current = c;
  }, [data]);

  // ------------------------------------------------------------ court drawing
  const draw = useCallback(() => {
    const c = courtRef.current;
    if (!c || !data) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = c.getBoundingClientRect();
    if (c.width !== Math.round(rect.width * dpr)) {
      c.width = Math.round(rect.width * dpr);
      c.height = Math.round(rect.height * dpr);
    }
    const ctx = c.getContext('2d')!;
    const s = c.width / (W + 2 * PAD);
    const X = (x: number) => (x + PAD) * s;
    const Y = (y: number) => (y + PAD) * s;
    const px = dpr;

    ctx.fillStyle = '#9c4a2c';
    ctx.fillRect(0, 0, c.width, c.height);
    ctx.fillStyle = '#b8603b';
    ctx.fillRect(X(0), Y(0), W * s, L * s);

    if (layers.heatmap && heatRef.current) {
      ctx.save();
      ctx.imageSmoothingEnabled = true;
      ctx.globalAlpha = 0.85;
      ctx.drawImage(heatRef.current, 0, 0, heatRef.current.width * 0.5 * s, heatRef.current.height * 0.5 * s); // 0.5 m cells
      ctx.restore();
    }

    ctx.strokeStyle = '#fff4d8';
    ctx.lineWidth = 1.5 * px;
    const line = (x1: number, y1: number, x2: number, y2: number) => {
      ctx.beginPath();
      ctx.moveTo(X(x1), Y(y1));
      ctx.lineTo(X(x2), Y(y2));
      ctx.stroke();
    };
    ctx.strokeRect(X(0), Y(0), W * s, L * s);
    line(ALLEY, 0, ALLEY, L);
    line(W - ALLEY, 0, W - ALLEY, L);
    line(ALLEY, NET - SVC, W - ALLEY, NET - SVC);
    line(ALLEY, NET + SVC, W - ALLEY, NET + SVC);
    line(W / 2, NET - SVC, W / 2, NET + SVC);
    ctx.lineWidth = 3 * px;
    ctx.strokeStyle = '#102421';
    line(-0.9, NET, W + 0.9, NET);

    ctx.font = `${11 * px}px DM Sans, system-ui, sans-serif`;
    ctx.fillStyle = 'rgba(255,244,216,.75)';
    ctx.textAlign = 'center';
    ctx.fillText(`FAR HALF · ${slotName(2).toUpperCase()}`, X(W / 2), Y(-0.9));
    ctx.fillText(`NEAR HALF · ${slotName(1).toUpperCase()}`, X(W / 2), Y(L + 1.3));

    const t = data.tracks;
    const i = lastAtOrBefore(t.frame, frame);

    if (layers.bounces) {
      for (const b of data.bounces) {
        if (b.frame > frame || b.x == null || b.y == null) continue;
        const age = (frame - b.frame) / fps;
        const recent = age < 1.5;
        ctx.globalAlpha = recent ? 1 : 0.45;
        ctx.fillStyle = b.call === 'IN' ? IN_COLOR : OUT_COLOR;
        ctx.beginPath();
        ctx.arc(X(b.x), Y(b.y), (recent ? 6 : 4) * px, 0, Math.PI * 2);
        ctx.fill();
        if (b.doubt) {
          ctx.strokeStyle = '#fff';
          ctx.lineWidth = 1.5 * px;
          ctx.stroke();
        }
        if (recent) {
          ctx.globalAlpha = 1;
          ctx.fillStyle = '#fff';
          ctx.textAlign = 'left';
          const m = b.margin_cm != null ? ` ${b.margin_cm > 0 ? '+' : ''}${Math.round(b.margin_cm)} cm` : '';
          ctx.fillText(`${b.call}${m}`, X(b.x) + 9 * px, Y(b.y) + 4 * px);
        }
      }
      ctx.globalAlpha = 1;
    }

    if (layers.serves) {
      // Target box of the serve in play, from contact until shortly after its bounce.
      for (const sv of data.serves ?? []) {
        const until = (sv.bounce_frame ?? sv.frame) + 1.5 * fps;
        if (sv.frame > frame || frame > until) continue;
        const r = serviceBox(sv.box);
        if (r) {
          ctx.globalAlpha = 0.28;
          ctx.fillStyle = sv.bounce_frame != null && frame >= sv.bounce_frame ? SERVE_COLOR[sv.status] : '#fff4d8';
          ctx.fillRect(X(r[0]), Y(r[1]), X(r[2]) - X(r[0]), Y(r[3]) - Y(r[1]));
          ctx.globalAlpha = 1;
        }
        if (sv.bx != null && sv.by != null && sv.bounce_frame != null && frame >= sv.bounce_frame) {
          ctx.fillStyle = SERVE_COLOR[sv.status];
          ctx.strokeStyle = '#fff';
          ctx.lineWidth = 1.5 * px;
          ctx.beginPath();
          ctx.rect(X(sv.bx) - 5 * px, Y(sv.by) - 5 * px, 10 * px, 10 * px);
          ctx.fill();
          ctx.stroke();
        }
      }
    }

    if (layers.playerTrails && i >= 0) {
      const from = lastAtOrBefore(t.frame, frame - 3 * fps);
      for (const slot of [1, 2] as const) {
        const xs = slot === 1 ? t.p1x : t.p2x;
        const ys = slot === 1 ? t.p1y : t.p2y;
        ctx.strokeStyle = SLOT_COLOR[slot];
        ctx.globalAlpha = 0.6;
        ctx.lineWidth = 2 * px;
        ctx.beginPath();
        let pen = false;
        for (let k = Math.max(0, from); k <= i; k++) {
          const x = xs[k];
          const y = ys[k];
          if (x == null || y == null) {
            pen = false;
            continue;
          }
          if (pen) ctx.lineTo(X(x), Y(y));
          else ctx.moveTo(X(x), Y(y));
          pen = true;
        }
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    if (layers.strokes) {
      ctx.textAlign = 'center';
      for (const st of data.strokes) {
        if (st.frame > frame || frame - st.frame > 2 * fps || st.x == null || st.y == null) continue;
        ctx.fillStyle = SLOT_COLOR[st.slot];
        ctx.fillText(st.stroke === 'forehand' ? 'FH' : st.stroke === 'backhand' ? (st.two_handed ? '2H BH' : 'BH') : 'OH', X(st.x), Y(st.y) - 14 * px);
      }
    }

    if (layers.players && i >= 0 && frame - t.frame[i] < fps) {
      for (const slot of [1, 2] as const) {
        const x = slot === 1 ? t.p1x[i] : t.p2x[i];
        const y = slot === 1 ? t.p1y[i] : t.p2y[i];
        if (x == null || y == null) continue;
        ctx.fillStyle = SLOT_COLOR[slot];
        ctx.strokeStyle = '#102421';
        ctx.lineWidth = 2 * px;
        ctx.beginPath();
        ctx.arc(X(x), Y(y), 8 * px, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = '#fff';
        ctx.textAlign = 'center';
        ctx.fillText(slotName(slot), X(x), Y(y) + 22 * px);
      }
    }

    if (layers.ballTrail && i >= 0) {
      const from = lastAtOrBefore(t.frame, frame - fps);
      for (let k = Math.max(0, from); k <= i; k++) {
        const x = t.bx[k];
        const y = t.by[k];
        if (x == null || y == null) continue;
        ctx.globalAlpha = 0.15 + 0.6 * ((k - from) / Math.max(1, i - from));
        ctx.fillStyle = BALL_COLOR;
        ctx.beginPath();
        ctx.arc(X(x), Y(y), 2.5 * px, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    }

    if (layers.ball && i >= 0 && t.frame[i] === frame && t.bx[i] != null && t.by[i] != null) {
      ctx.fillStyle = BALL_COLOR;
      ctx.strokeStyle = '#102421';
      ctx.lineWidth = 1.5 * px;
      ctx.beginPath();
      ctx.arc(X(t.bx[i]!), Y(t.by[i]!), 5 * px, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, frame, layers, spans, names, fps]);

  useEffect(() => {
    draw();
  }, [draw]);
  useEffect(() => {
    window.addEventListener('resize', draw);
    return () => window.removeEventListener('resize', draw);
  }, [draw]);

  // ------------------------------------------------------------ readouts
  const readout = useMemo(() => {
    if (!data) return null;
    const t = data.tracks;
    const i = lastAtOrBefore(t.frame, frame);
    const speed = i >= 0 && t.frame[i] === frame ? t.bv[i] : null;
    const lastPoint = [...data.points].reverse().find((p) => p.frame <= frame);
    const lastBounce = [...data.bounces].reverse().find((b) => b.frame <= frame && frame - b.frame < 1.5 * fps);
    const serves = data.serves ?? [];
    // Serve in play (from contact to 1.5 s after its bounce), else the clock running towards the next serve.
    const serve = [...serves].reverse().find((s) => s.frame <= frame && frame <= (s.bounce_frame ?? s.frame) + 1.5 * fps);
    let clock: { s: number; over: boolean; second: boolean } | null = null;
    if (!serve) {
      const next = serves.find((s) => s.frame > frame);
      const gap = next ? (next.number === 2 ? next.since_first_serve_s : next.since_point_end_s) : null;
      if (next && gap != null) {
        const startF = next.frame - gap * fps;
        if (frame >= startF) {
          const el = (frame - startF) / fps;
          clock = { s: el, over: next.number === 1 && el > SHOT_CLOCK_S, second: next.number === 2 };
        }
      }
    }
    return { speed, score: lastPoint?.score, lastBounce, serve, clock };
  }, [data, frame, fps]);

  // ------------------------------------------------------------ render
  if (loadError) return <p className="muted">Replay unavailable: {loadError}</p>;
  if (!index) return <p className="muted">Loading replay…</p>;
  if (!index.runs.length) return <p className="muted">No analysed run with tracking data yet.</p>;

  const span = Math.max(1, lastFrame - startFrame);
  const pct = (f: number) => `${((f - startFrame) / span) * 100}%`;

  return (
    <div className="rp">
      <div className="rp-top">
        <label className="rp-run">
          <span className="sr-only">Run</span>
          <select value={runKey} onChange={(e) => setRunKey(e.target.value)}>
            {index.runs.map((r) => (
              <option key={r.key} value={r.key}>
                {r.label}
                {r.assigned ? '' : ' · players not set'}
              </option>
            ))}
          </select>
        </label>
        <div className="rp-layers" role="group" aria-label="Show on court">
          {LAYERS.map((l) => (
            <button
              key={l.key}
              type="button"
              aria-pressed={layers[l.key]}
              className={layers[l.key] ? 'on' : ''}
              onClick={() => setLayers((s) => ({ ...s, [l.key]: !s[l.key] }))}
            >
              {l.label}
            </button>
          ))}
        </div>
      </div>

      <div className="rp-stage">
        <div className="rp-video">
          {videoState === 'ready' && run ? (
            <video
              ref={videoRef}
              src={gameVideoUrl(scope, gameId, run.end, 'raw')}
              playsInline
              preload="auto"
              muted
              onLoadedMetadata={onLoaded}
              onPlay={() => setPlaying(true)}
              onPause={() => setPlaying(false)}
              onClick={togglePlay}
            />
          ) : (
            <div className="rp-video-wait">
              {videoState === 'error' ? `Video unavailable: ${videoError}` : 'Preparing video for the browser… this can take a minute the first time.'}
            </div>
          )}
          {readout && (
            <div className="rp-hud" aria-live="off">
              {readout.score && <span>{readout.score}</span>}
              {readout.speed != null && <span>Ball {Math.round(readout.speed)} km/h</span>}
              {readout.lastBounce && (
                <span className={readout.lastBounce.call === 'IN' ? 'rp-in' : 'rp-out'}>
                  {readout.lastBounce.call}
                  {readout.lastBounce.margin_cm != null ? ` ${Math.round(readout.lastBounce.margin_cm)} cm` : ''}
                  {readout.lastBounce.doubt ? ' · close' : ''}
                </span>
              )}
              {layers.serves && readout.serve && (
                <span className={readout.serve.status === 'fault' ? 'rp-out' : readout.serve.status === 'in' ? 'rp-in' : ''} title={readout.serve.reason}>
                  {serveLabel(readout.serve)}
                </span>
              )}
              {layers.serves && readout.clock && (
                <span className={readout.clock.over ? 'rp-out' : ''} title={readout.clock.second ? 'Time since the first serve' : `Time since the last point ended (limit ${SHOT_CLOCK_S} s)`}>
                  {readout.clock.second ? '2nd serve in' : 'Serve clock'} {Math.floor(readout.clock.s)} s
                </span>
              )}
            </div>
          )}
        </div>
        <canvas ref={courtRef} className="rp-court" aria-label="Top-down court replay" />
      </div>

      {data && (
        <>
          <div className="rp-controls">
            <button type="button" className="btn btn-primary rp-btn" onClick={togglePlay} disabled={videoState !== 'ready'}>
              {playing ? 'Pause' : 'Play'}
            </button>
            <button type="button" className="btn btn-ghost rp-btn" onClick={() => seekFrame(frame - 1)} aria-label="Previous frame" disabled={videoState !== 'ready'}>
              −1 frame
            </button>
            <button type="button" className="btn btn-ghost rp-btn" onClick={() => seekFrame(frame + 1)} aria-label="Next frame" disabled={videoState !== 'ready'}>
              +1 frame
            </button>
            <div className="rp-speeds" role="group" aria-label="Playback speed">
              {SPEEDS.map((sp) => (
                <button key={sp} type="button" className={rate === sp ? 'on' : ''} onClick={() => setRate(sp)}>
                  {sp}×
                </button>
              ))}
            </div>
            <span className="rp-time">
              {fmtTime((frame - startFrame) / fps)} / {fmtTime(span / fps)} · frame {frame}
            </span>
          </div>

          <div
            className="rp-timeline"
            role="slider"
            aria-label="Replay position"
            aria-valuemin={startFrame}
            aria-valuemax={lastFrame}
            aria-valuenow={frame}
            tabIndex={0}
            onKeyDown={(e) => {
              if (e.key === 'ArrowRight') seekFrame(frame + (e.shiftKey ? fps : 1));
              if (e.key === 'ArrowLeft') seekFrame(frame - (e.shiftKey ? fps : 1));
            }}
            onClick={(e) => {
              const r = e.currentTarget.getBoundingClientRect();
              seekFrame(startFrame + ((e.clientX - r.left) / r.width) * span);
            }}
          >
            <div className="rp-progress" style={{ width: pct(frame) }} />
            {data.bounces.map((b) => (
              <i
                key={`b${b.frame}`}
                className={`rp-tick ${b.call === 'IN' ? 'rp-in' : 'rp-out'}`}
                style={{ left: pct(b.frame) }}
                title={`${b.call} at ${fmtTime((b.frame - startFrame) / fps)}`}
              />
            ))}
            {layers.serves &&
              (data.serves ?? []).map((sv) => (
                <i
                  key={`v${sv.frame}`}
                  className={`rp-tick rp-serve rp-serve-${sv.status}`}
                  style={{ left: pct(sv.frame) }}
                  title={`${serveLabel(sv)} at ${fmtTime((sv.frame - startFrame) / fps)}${sv.over_clock ? ` · ${Math.round(sv.since_point_end_s ?? 0)} s after the last point (over ${SHOT_CLOCK_S} s)` : ''}`}
                />
              ))}
            {data.points.map((p) => (
              <i key={`p${p.frame}`} className="rp-tick rp-point" style={{ left: pct(p.frame) }} title={`Point: ${p.score}`} />
            ))}
            {spans.slice(1).map((s) => (
              <i key={`s${s.from_frame}`} className="rp-tick rp-swap" style={{ left: pct(s.from_frame) }} title="Players switched ends" />
            ))}
          </div>

          <section className="rp-who" aria-labelledby="who-h">
            <h4 id="who-h">Who is who</h4>
            <p className="muted rp-note">
              Blue is whoever is on the near half, orange the far half. Pause on a clear frame and say who blue is. When the players change
              ends, pause just after and press “Switched ends here”. Stats follow the person.
            </p>
            <div className="rp-who-row">
              <span className="rp-chip" style={{ background: SLOT_COLOR[1] }}>
                Blue now
              </span>
              {index.players.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className={`btn dp-small ${current?.p1 === p.id ? 'btn-primary' : 'btn-ghost'}`}
                  disabled={saving}
                  onClick={() => setBlueAt(p.id)}
                >
                  {p.name}
                </button>
              ))}
              <button type="button" className="btn btn-ghost dp-small" disabled={saving || !current} onClick={switchEndsHere}>
                Switched ends here
              </button>
            </div>
            {spans.length > 0 && (
              <ol className="rp-spans">
                {spans.map((s, k) => (
                  <li key={s.from_frame}>
                    <button type="button" className="rp-link" onClick={() => seekFrame(s.from_frame)}>
                      {k === 0 ? 'From the start' : `From ${fmtTime((s.from_frame - startFrame) / fps)}`}
                    </button>
                    <span>
                      <b style={{ color: SLOT_COLOR[1] }}>{names[s.p1]}</b> near · <b style={{ color: SLOT_COLOR[2] }}>{names[s.p2]}</b> far
                    </span>
                    <button
                      type="button"
                      className="btn btn-ghost danger dp-small"
                      disabled={saving}
                      onClick={() => (k === 0 ? persist([]) : removeSpan(s.from_frame))}
                      aria-label={k === 0 ? 'Clear who is who' : 'Remove this end change'}
                    >
                      {k === 0 ? 'Clear' : 'Remove'}
                    </button>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </>
      )}
    </div>
  );
}
