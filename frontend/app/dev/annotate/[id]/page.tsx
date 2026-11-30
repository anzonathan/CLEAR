'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { toast } from 'sonner';
import {
  annotationExportUrl,
  annotationFrameUrl,
  applyAnnotationCalibration,
  getDevGames,
  getAnnotationJob,
  saveAnnotationCalibration,
  saveAnnotationLabels,
  saveAnnotationProbes,
  saveAnnotationStrokes,
  AnnotationBox,
  AnnotationCalibration,
  AnnotationFrameLabel,
  AnnotationJob,
  AnnotationProbe,
  Bbox,
  DevGame,
  GameEnd,
  StrokeLabel,
  StrokeType,
} from '@/lib/api';
import { END_LABEL } from '@/lib/game-format';

type Mode = 'players' | 'calib' | 'probe' | 'strokes';
const STROKE_KEYS: Record<string, StrokeType> = { f: 'forehand', b: 'backhand', o: 'overhead' };
const STROKE_SHORT: Record<StrokeType, string> = { forehand: 'FH', backhand: 'BH', overhead: 'OH' };
type Role = 'fit' | 'check';
type Pt = { u: number; v: number };
type Box = AnnotationBox & { src?: 'sugg' | 'drawn' | 'carry' | 'copy' };

const COLORS: Record<number, string> = { 1: '#3b9be3', 2: '#f28a24', 3: '#6cc070', 4: '#c06cc0' };
const FIT_COLOR = '#bed95b';
const CHECK_COLOR = '#3b9be3';

function iou(a: Bbox, b: Bbox) {
  const x1 = Math.max(a[0], b[0]), y1 = Math.max(a[1], b[1]), x2 = Math.min(a[2], b[2]), y2 = Math.min(a[3], b[3]);
  const inter = Math.max(0, x2 - x1) * Math.max(0, y2 - y1);
  const union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter;
  return union > 0 ? inter / union : 0;
}
const inside = (b: Bbox, p: Pt) => p.u >= b[0] && p.u <= b[2] && p.v >= b[1] && p.v <= b[3];
const area = (b: Bbox) => (b[2] - b[0]) * (b[3] - b[1]);
const r1 = (x: number) => Math.round(x * 10) / 10;

function applyH(M: number[][], x: number, y: number): [number, number] {
  const w = M[2][0] * x + M[2][1] * y + M[2][2];
  return [(M[0][0] * x + M[0][1] * y + M[0][2]) / w, (M[1][0] * x + M[1][1] * y + M[1][2]) / w];
}

export default function AnnotatorPage() {
  const { id } = useParams<{ id: string }>();
  const [job, setJob] = useState<AnnotationJob | null>(null);
  const [mode, setMode] = useState<Mode>('players');
  const [cur, setCur] = useState(0);
  const [activeId, setActiveId] = useState(1);
  const [role, setRole] = useState<Role>('fit');
  const [selAnchor, setSelAnchor] = useState<string | null>(null);
  const [showSugg, setShowSugg] = useState(true);
  const [saveState, setSaveState] = useState('Saved');
  const [cursor, setCursor] = useState('');
  const [, setTick] = useState(0);
  const rerender = () => setTick((t) => t + 1);

  const viewRef = useRef<HTMLCanvasElement>(null);
  const loupeRef = useRef<HTMLCanvasElement>(null);
  const labels = useRef<Record<string, AnnotationFrameLabel & { boxes: Box[] }>>({});
  const dirty = useRef<Set<string>>(new Set());
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const images = useRef<Map<number, HTMLImageElement>>(new Map());
  const drag = useRef<{ u0: number; v0: number; u1: number; v1: number } | null>(null);
  const mouse = useRef<Pt | null>(null);
  const selected = useRef<number | null>(null);
  const calib = useRef<AnnotationCalibration>({});
  const probes = useRef<AnnotationProbe[]>([]);
  const strokes = useRef<StrokeLabel[]>([]);
  const [strokesDone, setStrokesDone] = useState(false);
  const [strokePlayer, setStrokePlayer] = useState<1 | 2>(1);
  const strokeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  // ---------------------------------------------------------------- load
  useEffect(() => {
    getAnnotationJob(id)
      .then((j) => {
        labels.current = Object.fromEntries(Object.entries(j.labels || {}).map(([k, v]) => [k, { ...v, boxes: v.boxes.map((b) => ({ ...b })) }]));
        calib.current = j.calibration || {};
        probes.current = j.probes || [];
        strokes.current = [...(j.strokes?.items ?? [])];
        setStrokesDone(!!j.strokes?.done);
        const m = new URLSearchParams(window.location.search).get('mode');
        if (m === 'strokes' || m === 'calib') setMode(m);
        const first = j.frames.findIndex((f) => !labels.current[String(f)]?.done);
        setCur(first < 0 ? 0 : first);
        setJob(j);
      })
      .catch((err) => toast.error('Could not load job', { description: err.message }));
  }, [id]);

  const frames = job?.frames ?? [];
  const key = (i = cur) => String(frames[i]);
  const boxesAt = (i = cur): Box[] => labels.current[key(i)]?.boxes ?? [];
  const isDone = (i = cur) => !!labels.current[key(i)]?.done;
  const sugg = (i = cur) => job?.prelabels?.[key(i)] ?? [];
  const Hic = () => (calib.current.ok ? calib.current.H_img_to_court ?? null : null);
  const Hci = () => (calib.current.ok ? calib.current.H_court_to_img ?? null : null);

  // ---------------------------------------------------------------- saving
  const flush = useCallback(async () => {
    if (!dirty.current.size) return;
    const keys = Array.from(dirty.current);
    dirty.current.clear();
    const payload: Record<string, AnnotationFrameLabel> = {};
    for (const k of keys) {
      const l = labels.current[k] ?? { boxes: [], done: false };
      payload[k] = { done: l.done, boxes: l.boxes.map((b) => ({ id: b.id, bbox: b.bbox })) };
    }
    setSaveState('Saving…');
    try {
      const r = await saveAnnotationLabels(id, payload);
      setSaveState(`Saved · ${r.done}/${r.frames} done`);
    } catch (err) {
      keys.forEach((k) => dirty.current.add(k));
      setSaveState('Not saved, retrying');
      toast.error('Save failed', { description: (err as Error).message });
      saveTimer.current = setTimeout(flush, 4000);
    }
  }, [id]);

  const markDirty = (k: string) => {
    dirty.current.add(k);
    setSaveState('Unsaved…');
    if (saveTimer.current) clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(flush, 600);
  };

  useEffect(() => {
    const warn = (e: BeforeUnloadEvent) => {
      if (dirty.current.size) {
        flush();
        e.preventDefault();
      }
    };
    window.addEventListener('beforeunload', warn);
    return () => {
      window.removeEventListener('beforeunload', warn);
      flush();
    };
  }, [flush]);

  const setBoxes = (list: Box[], i = cur) => {
    const k = key(i);
    labels.current[k] = { ...(labels.current[k] ?? { done: false }), boxes: list };
    markDirty(k);
  };

  // ---------------------------------------------------------------- frames
  const img = (i: number) => {
    const f = frames[i];
    let im = images.current.get(f);
    if (!im) {
      im = new Image();
      im.src = annotationFrameUrl(id, f);
      im.onload = () => i === curRef.current && draw();
      images.current.set(f, im);
    }
    return im;
  };
  const curRef = useRef(cur);
  curRef.current = cur;

  const nearestLabelled = (i: number) => {
    for (let j = i - 1; j >= 0; j--) if (boxesAt(j).length) return j;
    return null;
  };

  const carryInto = (i: number) => {
    const j = nearestLabelled(i);
    if (j === null) return;
    const used = new Set<number>();
    const s = sugg(i);
    const out: Box[] = boxesAt(j).map((b) => {
      let best = -1;
      let bi = 0;
      s.forEach((c, k) => {
        const v = iou(b.bbox, c.bbox);
        if (!used.has(k) && v > bi) {
          bi = v;
          best = k;
        }
      });
      if (best >= 0 && bi >= 0.3) {
        used.add(best);
        return { id: b.id, bbox: [...s[best].bbox] as Bbox, src: 'carry' };
      }
      return { id: b.id, bbox: [...b.bbox] as Bbox, src: 'copy' };
    });
    setBoxes(out, i);
  };

  const goto = (i: number) => {
    if (!frames.length) return;
    i = Math.max(0, Math.min(frames.length - 1, i));
    if (i !== cur && mode === 'players' && !isDone(i) && boxesAt(i).length === 0) carryInto(i);
    selected.current = null;
    setCur(i);
    for (let k = 1; k <= 4; k++) if (i + k < frames.length) img(i + k);
  };

  // ---------------------------------------------------------------- drawing
  const pxScale = () => {
    const c = viewRef.current;
    return c ? c.width / Math.max(1, c.getBoundingClientRect().width) : 1;
  };

  const draw = useCallback(() => {
    const c = viewRef.current;
    if (!c || !job || !frames.length) return;
    const ctx = c.getContext('2d');
    if (!ctx) return;
    const im = img(cur);
    if (!im.complete || !im.naturalWidth) {
      ctx.fillStyle = '#000';
      ctx.fillRect(0, 0, c.width, c.height);
      return;
    }
    const s = pxScale();
    ctx.drawImage(im, 0, 0, c.width, c.height);
    ctx.font = `${13 * s}px DM Sans, system-ui, sans-serif`;
    ctx.setLineDash([]);

    const Mi = Hci();
    if (Mi) {
      ctx.save();
      ctx.globalAlpha = mode === 'players' ? 0.35 : 0.85;
      ctx.strokeStyle = FIT_COLOR;
      ctx.lineWidth = 1.5 * s;
      for (const [, a, b] of job.court.lines) {
        const p = applyH(Mi, a[0], a[1]);
        const q = applyH(Mi, b[0], b[1]);
        ctx.beginPath();
        ctx.moveTo(p[0], p[1]);
        ctx.lineTo(q[0], q[1]);
        ctx.stroke();
      }
      ctx.restore();
    }

    if (mode === 'players') {
      if (showSugg) {
        ctx.save();
        ctx.setLineDash([6 * s, 4 * s]);
        ctx.strokeStyle = 'rgba(255,253,247,.75)';
        ctx.lineWidth = 1.2 * s;
        for (const g of sugg()) ctx.strokeRect(g.bbox[0], g.bbox[1], g.bbox[2] - g.bbox[0], g.bbox[3] - g.bbox[1]);
        ctx.restore();
      }
      const H = Hic();
      boxesAt().forEach((bx, k) => {
        const b = bx.bbox;
        const col = COLORS[bx.id] ?? '#fff';
        ctx.strokeStyle = col;
        ctx.lineWidth = (k === selected.current ? 4 : 2) * s;
        ctx.setLineDash(bx.src === 'copy' ? [3 * s, 3 * s] : []);
        ctx.strokeRect(b[0], b[1], b[2] - b[0], b[3] - b[1]);
        ctx.setLineDash([]);
        const fu = (b[0] + b[2]) / 2;
        const fv = b[3];
        ctx.fillStyle = col;
        ctx.beginPath();
        ctx.arc(fu, fv, 4 * s, 0, 7);
        ctx.fill();
        let label = `P${bx.id}`;
        if (H) {
          const m = applyH(H, fu, fv);
          label += ` (${m[0].toFixed(2)}, ${m[1].toFixed(2)} m)`;
        }
        ctx.fillRect(b[0], b[1] - 18 * s, ctx.measureText(label).width + 8 * s, 18 * s);
        ctx.fillStyle = '#102421';
        ctx.fillText(label, b[0] + 4 * s, b[1] - 5 * s);
      });
      const d = drag.current;
      if (d) {
        ctx.strokeStyle = COLORS[activeId];
        ctx.lineWidth = 2 * s;
        ctx.strokeRect(d.u0, d.v0, d.u1 - d.u0, d.v1 - d.v0);
      }
    }

    if (mode === 'calib') {
      const groups: [Record<string, [number, number]>, string][] = [
        [calib.current.anchors_px ?? {}, FIT_COLOR],
        [calib.current.checks_px ?? {}, CHECK_COLOR],
      ];
      for (const [pts, col] of groups)
        for (const [n, uv] of Object.entries(pts)) {
          const r = (n === selAnchor ? 11 : 7) * s;
          ctx.strokeStyle = col;
          ctx.lineWidth = 2 * s;
          ctx.beginPath();
          ctx.moveTo(uv[0] - r, uv[1]);
          ctx.lineTo(uv[0] + r, uv[1]);
          ctx.moveTo(uv[0], uv[1] - r);
          ctx.lineTo(uv[0], uv[1] + r);
          ctx.stroke();
          ctx.fillStyle = col;
          ctx.fillText(n, uv[0] + 9 * s, uv[1] - 7 * s);
        }
    }

    if (mode === 'strokes') {
      // Player boxes (labelled, else suggestions) so P1 / P2 are easy to tell apart.
      ctx.save();
      ctx.lineWidth = 2 * s;
      const own = boxesAt();
      for (const b of own) {
        if (b.id !== 1 && b.id !== 2) continue;
        ctx.strokeStyle = COLORS[b.id];
        ctx.globalAlpha = b.id === strokePlayer ? 1 : 0.45;
        const [x1, y1, x2, y2] = b.bbox;
        ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
        const lab = strokeAt(cur, b.id);
        ctx.fillStyle = COLORS[b.id];
        ctx.fillText(`P${b.id}${lab ? ` · ${STROKE_SHORT[lab.type]}` : ''}`, x1, y1 - 4 * s);
      }
      if (!own.length && showSugg) {
        ctx.setLineDash([6 * s, 4 * s]);
        ctx.strokeStyle = 'rgba(255,253,247,.75)';
        for (const sg of sugg()) {
          const [x1, y1, x2, y2] = sg.bbox;
          ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
        }
      }
      const here = [1, 2].map((pl) => strokeAt(cur, pl)).filter(Boolean) as StrokeLabel[];
      if (here.length) {
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        ctx.font = `600 ${22 * s}px DM Sans, system-ui, sans-serif`;
        ctx.fillStyle = 'rgba(0,0,0,.55)';
        const text = here.map((x) => `P${x.player} ${x.type}`).join('   ');
        const w = ctx.measureText(text).width;
        ctx.fillRect(12 * s, 12 * s, w + 20 * s, 34 * s);
        ctx.fillStyle = '#fffdf7';
        ctx.fillText(text, 22 * s, 37 * s);
      }
      ctx.restore();
    }

    if (mode === 'probe') {
      ctx.fillStyle = '#6cc070';
      for (const p of probes.current.filter((p) => p.frame === frames[cur])) {
        ctx.beginPath();
        ctx.arc(p.u, p.v, 4 * s, 0, 7);
        ctx.fill();
        ctx.fillText(`(${p.x_m.toFixed(2)}, ${p.y_m.toFixed(2)})`, p.u + 7 * s, p.v - 7 * s);
      }
    }
    drawLoupe();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job, cur, mode, showSugg, activeId, selAnchor, strokePlayer]);

  const drawLoupe = () => {
    const l = loupeRef.current;
    const v = viewRef.current;
    const ctx = l?.getContext('2d');
    if (!l || !v || !ctx) return;
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, l.width, l.height);
    const m = mouse.current;
    if (!m) return;
    const w = l.width / 4;
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(v, m.u - w / 2, m.v - w / 2, w, w, 0, 0, l.width, l.height);
    ctx.strokeStyle = FIT_COLOR;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(l.width / 2, 0);
    ctx.lineTo(l.width / 2, l.height);
    ctx.moveTo(0, l.height / 2);
    ctx.lineTo(l.width, l.height / 2);
    ctx.stroke();
  };

  useEffect(() => {
    draw();
  }, [draw]);
  useEffect(() => {
    window.addEventListener('resize', draw);
    return () => window.removeEventListener('resize', draw);
  }, [draw]);

  // ---------------------------------------------------------------- calibration / probes
  const fitCalib = async () => {
    setSaveState('Fitting…');
    try {
      const res = await saveAnnotationCalibration(id, calib.current.anchors_px ?? {}, calib.current.checks_px ?? {}, frames[cur]);
      calib.current = res;
      setSaveState(res.ok ? 'Homography saved' : res.message ?? 'Saved');
    } catch (err) {
      toast.error('Could not fit', { description: (err as Error).message });
    }
    rerender();
    draw();
  };

  const saveStrokes = (done = strokesDone, now = false) => {
    if (strokeTimer.current) clearTimeout(strokeTimer.current);
    setSaveState('Unsaved…');
    const run = async () => {
      try {
        const r = await saveAnnotationStrokes(id, strokes.current, done);
        setSaveState(`Strokes saved · ${r.items?.length ?? 0}${r.done ? ' · done' : ''}`);
      } catch (err) {
        setSaveState('Strokes not saved');
        toast.error('Could not save strokes', { description: (err as Error).message });
      }
    };
    if (now) run();
    else strokeTimer.current = setTimeout(run, 500);
  };

  const strokeAt = (i = cur, player: number = strokePlayer) =>
    strokes.current.find((x) => x.frame === frames[i] && x.player === player);

  const setStroke = (type: StrokeType | null) => {
    const f = frames[cur];
    strokes.current = strokes.current.filter((x) => !(x.frame === f && x.player === strokePlayer));
    if (type) strokes.current = [...strokes.current, { frame: f, player: strokePlayer, type }].sort((a, b) => a.frame - b.frame || a.player - b.player);
    rerender();
    draw();
    saveStrokes();
  };

  const jumpStroke = (dir: 1 | -1) => {
    const f = frames[cur];
    const list = strokes.current.map((x) => x.frame).filter((x) => (dir > 0 ? x > f : x < f));
    if (!list.length) return;
    const target = dir > 0 ? Math.min(...list) : Math.max(...list);
    const i = frames.indexOf(target);
    if (i >= 0) goto(i);
  };

  const saveProbes = async () => {
    try {
      await saveAnnotationProbes(id, probes.current);
      setSaveState('Probes saved');
    } catch (err) {
      toast.error('Could not save probes', { description: (err as Error).message });
    }
  };

  // ---------------------------------------------------------------- input
  const imgPt = (e: React.MouseEvent | MouseEvent): Pt => {
    const c = viewRef.current!;
    const r = c.getBoundingClientRect();
    return { u: ((e.clientX - r.left) * c.width) / r.width, v: ((e.clientY - r.top) * c.height) / r.height };
  };

  const putBox = (bbox: Bbox, src: Box['src']) => {
    const list = boxesAt().filter((b) => b.id !== activeId);
    list.push({ id: activeId, bbox, src });
    setBoxes(list);
    selected.current = list.length - 1;
    const used = new Set(list.map((b) => b.id));
    if (activeId <= 2 && !used.has(activeId === 1 ? 2 : 1)) setActiveId(activeId === 1 ? 2 : 1);
    draw();
  };

  const onMouseDown = (e: React.MouseEvent) => {
    const p = imgPt(e);
    if (mode === 'players') {
      const k = boxesAt().findIndex((b) => inside(b.bbox, p));
      if (k >= 0) {
        selected.current = k;
        draw();
        return;
      }
      drag.current = { u0: p.u, v0: p.v, u1: p.u, v1: p.v };
    } else if (mode === 'calib') {
      if (!selAnchor) {
        toast.error('Pick a court point in the list first');
        return;
      }
      const a = { ...(calib.current.anchors_px ?? {}) };
      const c = { ...(calib.current.checks_px ?? {}) };
      delete a[selAnchor];
      delete c[selAnchor];
      (role === 'fit' ? a : c)[selAnchor] = [r1(p.u), r1(p.v)];
      calib.current = { ...calib.current, anchors_px: a, checks_px: c };
      const names = Object.keys(job!.court.points);
      const placed = { ...a, ...c };
      const next = names.slice(names.indexOf(selAnchor) + 1).find((n) => !(n in placed));
      if (next) setSelAnchor(next);
      fitCalib();
    } else if (mode === 'probe') {
      const H = Hic();
      if (!H) {
        toast.error('Fit a homography first (Homography tab)');
        return;
      }
      const m = applyH(H, p.u, p.v);
      probes.current = [...probes.current, { frame: frames[cur], u: r1(p.u), v: r1(p.v), x_m: +m[0].toFixed(3), y_m: +m[1].toFixed(3) }];
      rerender();
      draw();
      saveProbes();
    }
  };

  const onMouseMove = (e: React.MouseEvent) => {
    const p = imgPt(e);
    mouse.current = p;
    if (drag.current) {
      drag.current.u1 = p.u;
      drag.current.v1 = p.v;
    }
    const H = Hic();
    const m = H ? applyH(H, p.u, p.v) : null;
    setCursor(`px (${p.u.toFixed(0)}, ${p.v.toFixed(0)})${m ? ` · court (${m[0].toFixed(2)}, ${m[1].toFixed(2)}) m` : ''}`);
    draw();
  };

  useEffect(() => {
    const up = () => {
      const d = drag.current;
      if (!d) return;
      drag.current = null;
      const b: Bbox = [Math.min(d.u0, d.u1), Math.min(d.v0, d.v1), Math.max(d.u0, d.u1), Math.max(d.v0, d.v1)];
      if (b[2] - b[0] < 6 && b[3] - b[1] < 6) {
        const hits = sugg()
          .filter((g) => inside(g.bbox, { u: d.u0, v: d.v0 }))
          .sort((x, y) => area(x.bbox) - area(y.bbox));
        if (hits.length) putBox([...hits[0].bbox] as Bbox, 'sugg');
        else draw();
      } else putBox(b.map(r1) as Bbox, 'drawn');
    };
    window.addEventListener('mouseup', up);
    return () => window.removeEventListener('mouseup', up);
  });

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement;
      if (t.tagName === 'INPUT' && !['range', 'radio'].includes((t as HTMLInputElement).type)) return;
      if (t.tagName === 'SELECT' || t.tagName === 'TEXTAREA') return;
      const step = e.shiftKey ? 10 : 1;
      if (e.key === 'ArrowRight') {
        e.preventDefault();
        goto(cur + step);
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        goto(cur - step);
      } else if (mode === 'players') {
        if ('1234'.includes(e.key) && e.key.length === 1) setActiveId(Number(e.key));
        else if (e.key === ' ') {
          e.preventDefault();
          const k = key();
          const l = labels.current[k] ?? { boxes: [] as Box[], done: false };
          labels.current[k] = { ...l, done: true, boxes: l.boxes.map((b: Box) => ({ ...b, src: b.src === 'copy' ? 'drawn' : b.src })) };
          markDirty(k);
          setActiveId(1);
          goto(cur + 1);
        } else if (e.key === 'Delete' || e.key === 'Backspace') {
          if (selected.current !== null) {
            const l = [...boxesAt()];
            l.splice(selected.current, 1);
            selected.current = null;
            setBoxes(l);
            draw();
          }
        } else if (e.key === 'c' || e.key === 'C') {
          carryInto(cur);
          draw();
        } else if (e.key === 'u' || e.key === 'U') {
          const k = key();
          if (labels.current[k]) {
            labels.current[k] = { ...labels.current[k], done: false };
            markDirty(k);
            rerender();
          }
        } else if (e.key === 'h' || e.key === 'H') setShowSugg((v) => !v);
      } else if (mode === 'calib') {
        if ((e.key === 'Delete' || e.key === 'Backspace') && selAnchor) {
          const a = { ...(calib.current.anchors_px ?? {}) };
          const c = { ...(calib.current.checks_px ?? {}) };
          delete a[selAnchor];
          delete c[selAnchor];
          calib.current = { ...calib.current, anchors_px: a, checks_px: c };
          fitCalib();
        } else if (e.key === 'k' || e.key === 'K') setRole((r) => (r === 'fit' ? 'check' : 'fit'));
      } else if (mode === 'strokes') {
        const k = e.key.toLowerCase();
        if (k === '1' || k === '2') {
          setStrokePlayer(Number(k) as 1 | 2);
        } else if (k in STROKE_KEYS) {
          e.preventDefault();
          setStroke(STROKE_KEYS[k]);
        } else if (e.key === 'Delete' || e.key === 'Backspace') {
          e.preventDefault();
          setStroke(null);
        } else if (k === '.') {
          jumpStroke(1);
        } else if (k === ',') {
          jumpStroke(-1);
        } else if (k === 'h') setShowSugg((v) => !v);
      } else if (mode === 'probe' && (e.key === 'Delete' || e.key === 'Backspace')) {
        probes.current = probes.current.slice(0, -1);
        rerender();
        draw();
        saveProbes();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  // ---------------------------------------------------------------- derived for the sidebar
  const doneCount = useMemo(() => Object.values(labels.current).filter((l) => l.done).length, [cur, saveState]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!job) {
    return (
      <div className="loader" style={{ padding: '40px 0' }}>
        <i></i>
        <i></i>
        <i></i>
      </div>
    );
  }
  if (job.status !== 'ready') {
    return (
      <div className="panel">
        <p>This job is not ready ({job.status}). {job.progress || job.error}</p>
        <Link href="/dev/annotate" className="btn btn-ghost dp-small">
          Back to jobs
        </Link>
      </div>
    );
  }

  const c = calib.current;
  const fitPts = c.anchors_px ?? {};
  const chkPts = c.checks_px ?? {};
  const fmt = (x?: { mean_cm: number; max_cm: number; n: number } | null) => (x ? `mean ${x.mean_cm} cm · max ${x.max_cm} cm (n=${x.n})` : '—');
  const t = frames[cur] / job.fps;

  return (
    <div className="ann-shell">
      <div className="ann-head">
        <Link href="/dev/annotate" className="btn btn-ghost dp-small">
          ← Jobs
        </Link>
        <b title={job.name}>{job.name}</b>
        <div className="ann-tabs" role="tablist">
          {(['players', 'strokes', 'calib', 'probe'] as Mode[]).map((m) => (
            <button key={m} type="button" role="tab" aria-selected={mode === m} className={mode === m ? 'on' : ''} onClick={() => setMode(m)}>
              {m === 'players' ? 'Players' : m === 'strokes' ? 'Strokes' : m === 'calib' ? 'Homography' : 'Probe points'}
            </button>
          ))}
        </div>
        <span className="ann-save" aria-live="polite">
          {saveState}
        </span>
        <a className="btn btn-ghost dp-small" href={annotationExportUrl(job.id)} download onClick={() => flush()}>
          Labels ZIP
        </a>
      </div>

      <div className="ann-main">
        <div className="ann-stage">
          <canvas
            ref={viewRef}
            width={job.width}
            height={job.height}
            className="ann-canvas"
            onMouseDown={onMouseDown}
            onMouseMove={onMouseMove}
            onMouseLeave={() => {
              mouse.current = null;
              drawLoupe();
            }}
          />
          <div className="ann-nav">
            <button type="button" className="btn btn-ghost dp-small" onClick={() => goto(cur - 1)} aria-label="Previous frame">
              ◀
            </button>
            <input type="range" min={0} max={frames.length - 1} value={cur} onChange={(e) => goto(Number(e.target.value))} aria-label="Frame" />
            <button type="button" className="btn btn-ghost dp-small" onClick={() => goto(cur + 1)} aria-label="Next frame">
              ▶
            </button>
            <span className="ann-mono">
              {cur + 1}/{frames.length} · frame {frames[cur]} · {t.toFixed(2)} s
            </span>
            <span className={`status-chip ${isDone() ? 'analysis-done' : 'analysis-none'}`}>
              {isDone() ? `Done${labels.current[key()]?.by ? ` · ${labels.current[key()]?.by}` : ''}` : 'Not done'}
            </span>
          </div>
        </div>

        <aside className="ann-side">
          <canvas ref={loupeRef} width={240} height={240} className="ann-loupe" aria-hidden="true" />
          <div className="ann-mono ann-cursor">{cursor || 'Hover the frame'}</div>

          {mode === 'players' && (
            <section>
              <h4>Active player ID</h4>
              <div className="ann-ids">
                {[1, 2, 3, 4].map((n) => (
                  <button
                    key={n}
                    type="button"
                    className={activeId === n ? 'on' : ''}
                    style={{ background: COLORS[n] }}
                    onClick={() => setActiveId(n)}
                  >
                    {n}
                    {n === 1 ? ' Near' : n === 2 ? ' Far' : ''}
                  </button>
                ))}
              </div>
              <p className="ann-keys">
                <b>Click a dashed suggestion</b> to take it as the active ID, or <b>drag</b> to draw a box. <kbd>1</kbd>–<kbd>4</kbd> pick
                ID · <kbd>Del</kbd> remove selected · <kbd>Space</kbd> done and next · <kbd>←</kbd>/<kbd>→</kbd> move (<kbd>Shift</kbd>{' '}
                ×10) · <kbd>C</kbd> carry from previous · <kbd>U</kbd> not done · <kbd>H</kbd> hide suggestions
              </p>
              <p className="ann-keys">
                New frames are pre-filled from the last labelled frame. Dotted boxes were copied, not matched: check them. A player out of
                view gets no box. Keep IDs the same for the whole clip.
              </p>
              <h4>Progress</h4>
              <p className="ann-mono">
                {doneCount}/{frames.length} frames done
              </p>
            </section>
          )}

          {mode === 'strokes' && (
            <section>
              <h4>Player</h4>
              <div className="ann-ids">
                {([1, 2] as const).map((n) => (
                  <button
                    key={n}
                    type="button"
                    className={strokePlayer === n ? 'on' : ''}
                    style={{ background: COLORS[n] }}
                    onClick={() => setStrokePlayer(n)}
                  >
                    {n} {n === 1 ? 'Near' : 'Far'}
                  </button>
                ))}
              </div>
              <h4>Label this frame</h4>
              <div className="ann-role">
                {(Object.entries(STROKE_KEYS) as [string, StrokeType][]).map(([k, t]) => (
                  <button
                    key={t}
                    type="button"
                    className={`btn dp-small ${strokeAt()?.type === t ? 'btn-primary' : 'btn-ghost'}`}
                    onClick={() => setStroke(t)}
                  >
                    {t} <kbd>{k.toUpperCase()}</kbd>
                  </button>
                ))}
                {strokeAt() && (
                  <button type="button" className="btn btn-ghost danger dp-small" onClick={() => setStroke(null)}>
                    Remove
                  </button>
                )}
              </div>
              <p className="ann-keys">
                Step to the frame where the racket meets the ball, pick the player, then press <kbd>F</kbd> forehand, <kbd>B</kbd> backhand
                or <kbd>O</kbd> overhead (serve or smash). <kbd>1</kbd>/<kbd>2</kbd> pick player · <kbd>Del</kbd> remove · <kbd>,</kbd>/<kbd>.</kbd>{' '}
                previous / next label · <kbd>←</kbd>/<kbd>→</kbd> move (<kbd>Shift</kbd> ×10). Frames are every {job.step} source frame(s), so pick the
                closest one.
              </p>
              <label className="dp-check">
                <input
                  type="checkbox"
                  checked={strokesDone}
                  onChange={(e) => {
                    setStrokesDone(e.target.checked);
                    saveStrokes(e.target.checked, true);
                  }}
                />
                <span>
                  <b>All swings in this clip are labelled</b>
                  <span className="muted">Tick when finished, so the checklist counts this clip as done.</span>
                </span>
              </label>
              <h4>Labels ({strokes.current.length})</h4>
              <table className="ann-table">
                <thead>
                  <tr>
                    <th>frame</th>
                    <th>player</th>
                    <th>type</th>
                  </tr>
                </thead>
                <tbody>
                  {strokes.current.map((x) => (
                    <tr
                      key={`${x.frame}-${x.player}`}
                      className={x.frame === frames[cur] ? 'sel' : ''}
                      onClick={() => {
                        const i = frames.indexOf(x.frame);
                        if (i >= 0) goto(i);
                        setStrokePlayer(x.player);
                      }}
                    >
                      <td>{x.frame}</td>
                      <td>P{x.player}</td>
                      <td>{x.type}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}

          {mode === 'calib' && (
            <section>
              <h4>Court points</h4>
              <div className="ann-role">
                <label>
                  <input type="radio" checked={role === 'fit'} onChange={() => setRole('fit')} /> Fit
                </label>
                <label>
                  <input type="radio" checked={role === 'check'} onChange={() => setRole('check')} /> Check (held out)
                </label>
              </div>
              <p className="ann-keys">
                Pick a point, then click it on the frame. Fit points build the homography; check points only measure it. Use 4+ fit
                points; 5+ also gives leave-one-out error. <kbd>Del</kbd> removes the selected point · <kbd>K</kbd> switches role.
                {c.seeded_from ? ` Started from the ${c.seeded_from}.` : ''}
              </p>
              <svg className="ann-mini" viewBox="-1 -1 12.97 25.77" role="img" aria-label="Court diagram">
                <rect x={-1} y={-1} width={12.97} height={25.77} fill="#06483f" />
                {job.court.lines.map(([n, a, b]) => (
                  <line key={n} x1={a[0]} y1={a[1]} x2={b[0]} y2={b[1]} stroke="#fff4d8" strokeWidth={0.08} />
                ))}
                <line x1={-0.9} y1={11.885} x2={11.87} y2={11.885} stroke="#c8d2c8" strokeWidth={0.12} strokeDasharray=".3 .2" />
                {Object.entries(job.court.points).map(([n, xy]) => (
                  <circle
                    key={n}
                    cx={xy[0]}
                    cy={xy[1]}
                    r={n === selAnchor ? 0.55 : 0.3}
                    fill={n in fitPts ? FIT_COLOR : n in chkPts ? CHECK_COLOR : '#68766e'}
                    stroke={n === selAnchor ? '#fff' : 'none'}
                    strokeWidth={0.12}
                    onClick={() => setSelAnchor(n)}
                    style={{ cursor: 'pointer' }}
                  >
                    <title>{n}</title>
                  </circle>
                ))}
              </svg>
              <table className="ann-table">
                <thead>
                  <tr>
                    <th>Point</th>
                    <th>x, y m</th>
                    <th>err cm</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(job.court.points).map(([n, xy]) => {
                    const err = c.check_cm?.[n] ?? c.leave_one_out_cm?.[n] ?? c.residual_cm?.[n];
                    return (
                      <tr key={n} className={n === selAnchor ? 'sel' : ''} onClick={() => setSelAnchor(n)}>
                        <td>
                          <i className="ann-dot" style={{ background: n in fitPts ? FIT_COLOR : n in chkPts ? CHECK_COLOR : 'var(--border)' }} />
                          {n}
                        </td>
                        <td>
                          {xy[0].toFixed(2)}, {xy[1].toFixed(2)}
                        </td>
                        <td>{err ?? ''}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              <h4>Accuracy</h4>
              {c.ok ? (
                <p className="ann-mono">
                  Fit points: {c.num_anchors}
                  <br />
                  Fit residual: {fmt(c.residual_summary)}
                  <br />
                  Leave-one-out: {fmt(c.leave_one_out_summary)}
                  <br />
                  Held-out check: {fmt(c.check_summary)}
                </p>
              ) : (
                <p className="ann-mono">{c.message ?? 'No homography yet.'}</p>
              )}
              <p className="ann-keys">Report the leave-one-out and check errors. The fit residual is optimistic.</p>
              {c.ok && (
                <UseForCamera
                  jobId={job.id}
                  source={job.source}
                  applied={c.applied ?? []}
                  onApplied={(entry) => {
                    calib.current = { ...calib.current, applied: [...(calib.current.applied ?? []), entry] };
                    rerender();
                  }}
                />
              )}
            </section>
          )}

          {mode === 'probe' && (
            <section>
              <h4>Probe points</h4>
              <p className="ann-keys">
                Click anywhere to get its court position in metres. <kbd>Del</kbd> removes the last point. Saved with the job.
              </p>
              <table className="ann-table">
                <thead>
                  <tr>
                    <th>frame</th>
                    <th>u, v px</th>
                    <th>x, y m</th>
                  </tr>
                </thead>
                <tbody>
                  {[...probes.current].reverse().map((p, i) => (
                    <tr key={i}>
                      <td>{p.frame}</td>
                      <td>
                        {p.u.toFixed(0)}, {p.v.toFixed(0)}
                      </td>
                      <td>
                        {p.x_m.toFixed(2)}, {p.y_m.toFixed(2)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
        </aside>
      </div>
    </div>
  );
}

/** Send this fit to a game end's camera: the live feed uses it at once, analysis from the next run. */
function UseForCamera({
  jobId,
  source,
  applied,
  onApplied,
}: {
  jobId: string;
  source: AnnotationJob['source'];
  applied: NonNullable<AnnotationCalibration['applied']>;
  onApplied: (entry: NonNullable<AnnotationCalibration['applied']>[number]) => void;
}) {
  const fromClip = source.kind === 'clip' && !!source.game_id && !!source.end;
  const [games, setGames] = useState<DevGame[] | null>(null);
  const [gameId, setGameId] = useState('');
  const [end, setEnd] = useState<GameEnd>('end_a');
  const [reanalyse, setReanalyse] = useState(true);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (fromClip) return;
    getDevGames()
      .then((gs) => setGames(gs.filter((g) => g.ends.end_a.camera || g.ends.end_b.camera)))
      .catch(() => setGames([]));
  }, [fromClip]);

  const apply = async () => {
    setBusy(true);
    try {
      const res = await applyAnnotationCalibration(jobId, fromClip ? { reanalyse } : { game_id: gameId, end, reanalyse });
      onApplied({ ...res.applied, by: 'you', at: new Date().toISOString() });
      const loo = res.camera_loo_error_cm != null ? ` · leave-one-out ${res.camera_loo_error_cm} cm` : '';
      toast.success(`Saved to ${END_LABEL[res.applied.end]} camera${loo}`, {
        description: res.reanalysing
          ? 'Re-analysing the recording with it now.'
          : res.reanalyse_error ?? 'The live feed uses it now; analysis uses it from the next run.',
      });
    } catch (err) {
      toast.error('Could not save to the camera', { description: (err as Error).message });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="ann-use">
      <h4>Use for camera</h4>
      <p className="ann-keys">
        Saves these points as the camera&apos;s calibration. A streaming camera switches to it at once; analysis uses it from the next run.
        Only valid while the phone has not moved. Point names are court positions: for both ends of one game, call the same physical
        baseline &ldquo;far&rdquo;.
      </p>
      {fromClip ? (
        <p className="ann-mono">Target: {END_LABEL[source.end as GameEnd]} of this clip&apos;s game.</p>
      ) : (
        <div className="ann-use-target">
          <select value={gameId} onChange={(e) => setGameId(e.target.value)} aria-label="Game">
            <option value="">{games === null ? 'Loading games…' : 'Choose a game…'}</option>
            {(games ?? []).map((g) => (
              <option key={g.id} value={g.id}>
                {g.title || g.players.map((p) => p?.name ?? '?').join(' vs ')} · {new Date(g.scheduled_at).toLocaleDateString()}
              </option>
            ))}
          </select>
          <select value={end} onChange={(e) => setEnd(e.target.value as GameEnd)} aria-label="End">
            <option value="end_a">End A</option>
            <option value="end_b">End B</option>
          </select>
        </div>
      )}
      <label className="ann-role">
        <span>
          <input type="checkbox" checked={reanalyse} onChange={(e) => setReanalyse(e.target.checked)} /> Re-analyse the recording now
        </span>
      </label>
      <button type="button" className="btn btn-primary dp-small" disabled={busy || (!fromClip && !gameId)} onClick={apply}>
        {busy ? 'Saving…' : 'Save to camera'}
      </button>
      {applied.length > 0 && (
        <ul className="ann-applied">
          {applied.map((a, i) => (
            <li key={i}>
              {END_LABEL[a.end]} · game {a.game_id.slice(0, 6)} · ×{a.scale} · {new Date(a.at).toLocaleString()}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
