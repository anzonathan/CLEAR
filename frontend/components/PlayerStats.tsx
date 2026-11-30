'use client';

import { GameStats, PersonStats } from '@/lib/api';

const W = 10.97;
const L = 23.77;

/** Where the player spent time, always drawn from the near half (the backend mirrors far-half spans). */
function Heatmap({ hm }: { hm: NonNullable<PersonStats['movement']['heatmap']> }) {
  const xs = hm.x_edges_m;
  const ys = hm.y_edges_m;
  const max = Math.max(0.0001, ...hm.pct.flat());
  // Show the near half plus a little behind the baseline: that is where a player lives.
  const y0 = L / 2 - 1;
  const y1 = ys[ys.length - 1];
  const x0 = xs[0];
  const x1 = xs[xs.length - 1];
  return (
    <svg className="ps-heat" viewBox={`${x0} ${y0} ${x1 - x0} ${y1 - y0}`} role="img" aria-label="Court position heatmap">
      <rect x={x0} y={y0} width={x1 - x0} height={y1 - y0} fill="#9c4a2c" />
      <rect x={0} y={L / 2} width={W} height={L / 2} fill="#b8603b" />
      {hm.pct.map((col, i) =>
        col.map((v, j) =>
          v > 0 && ys[j + 1] > y0 ? (
            <rect
              key={`${i}-${j}`}
              x={xs[i]}
              y={ys[j]}
              width={xs[i + 1] - xs[i]}
              height={ys[j + 1] - ys[j]}
              fill="#bed95b"
              opacity={Math.min(0.95, 0.15 + Math.sqrt(v / max) * 0.8)}
            />
          ) : null
        )
      )}
      <g stroke="#fff4d8" strokeWidth={0.08} fill="none">
        <rect x={0} y={L / 2} width={W} height={L / 2} />
        <line x1={1.37} y1={L / 2} x2={1.37} y2={L} />
        <line x1={W - 1.37} y1={L / 2} x2={W - 1.37} y2={L} />
        <line x1={1.37} y1={L / 2 + 6.4} x2={W - 1.37} y2={L / 2 + 6.4} />
        <line x1={W / 2} y1={L / 2} x2={W / 2} y2={L / 2 + 6.4} />
      </g>
      <line x1={-1} y1={L / 2} x2={W + 1} y2={L / 2} stroke="#102421" strokeWidth={0.18} />
    </svg>
  );
}

const fmt = (v: number | null | undefined, unit = '', digits = 0) => (v == null ? '—' : `${v.toFixed(digits)}${unit}`);

export function PersonCard({ p, highlight }: { p: PersonStats; highlight?: boolean }) {
  const mv = p.movement;
  const sh = p.shots;
  return (
    <article className={`ps-card ${highlight ? 'ps-me' : ''}`}>
      <header>
        <b>{p.name}</b>
        {highlight && <span className="status-chip analysis-done">You</span>}
      </header>
      <div className="ps-grid">
        <div>
          <span className="eyebrow">Shots</span>
          <dl>
            <div><dt>In</dt><dd>{sh.in}</dd></div>
            <div><dt>Out</dt><dd>{sh.out}</dd></div>
            <div><dt>In %</dt><dd>{fmt(sh.in_pct, '%')}</dd></div>
            <div><dt>Fastest</dt><dd>{fmt(sh.max_speed_kmh)}<small> km/h</small></dd></div>
            <div><dt>Close calls</dt><dd>{sh.close_calls}</dd></div>
            <div><dt>Points won</dt><dd>{p.points.won}<small> / {p.points.played}</small></dd></div>
          </dl>
        </div>
        <div>
          <span className="eyebrow">Movement</span>
          <dl>
            <div><dt>Distance</dt><dd>{fmt(mv.smoothed_distance_m)}<small> m</small></dd></div>
            <div><dt>Top run</dt><dd>{fmt(mv.peak_speed_kmh, '', 1)}<small> km/h</small></dd></div>
            <div><dt>Avg moving</dt><dd>{fmt(mv.avg_moving_speed_kmh, '', 1)}<small> km/h</small></dd></div>
            <div><dt>Sprints</dt><dd>{mv.sprint_count}</dd></div>
            <div><dt>Side to side</dt><dd>{fmt(mv.lateral_pct, '%')}</dd></div>
            <div><dt>Work : rest</dt><dd>{mv.work_rest_ratio == null ? '—' : `${mv.work_rest_ratio.toFixed(1)} : 1`}</dd></div>
          </dl>
        </div>
        {p.serve && (p.serve.judged > 0 || p.serve.uncertain > 0) && (
          <div>
            <span className="eyebrow">Serve (experimental)</span>
            <dl>
              <div><dt>1st in</dt><dd>{fmt(p.serve.first_in_pct, '%')}<small> {p.serve.first_in}/{p.serve.first}</small></dd></div>
              <div><dt>2nd in</dt><dd>{fmt(p.serve.second_in_pct, '%')}<small> {p.serve.second_in}/{p.serve.second}</small></dd></div>
              <div><dt>Double faults</dt><dd>{p.serve.double_faults}</dd></div>
              <div><dt>Deuce / ad</dt><dd>{p.serve.deuce}<small> / {p.serve.ad}</small></dd></div>
              <div><dt>Between points</dt><dd>{fmt(p.serve.avg_between_points_s, '', 0)}<small> s avg{p.serve.over_shot_clock ? `, ${p.serve.over_shot_clock} over 25 s` : ''}</small></dd></div>
              <div><dt>Not judged</dt><dd>{p.serve.uncertain}</dd></div>
            </dl>
          </div>
        )}
        {p.strokes.total > 0 && (
          <div>
            <span className="eyebrow">Strokes (experimental)</span>
            <dl>
              <div><dt>Forehands</dt><dd>{p.strokes.forehand}</dd></div>
              <div><dt>Backhands</dt><dd>{p.strokes.backhand}{p.strokes.two_handed_backhand ? <small> ({p.strokes.two_handed_backhand} 2H)</small> : null}</dd></div>
              <div><dt>Serves / smashes</dt><dd>{p.strokes.overhead}</dd></div>
            </dl>
          </div>
        )}
        {mv.heatmap && (
          <div className="ps-heat-wrap">
            <span className="eyebrow">Court position</span>
            <Heatmap hm={mv.heatmap} />
          </div>
        )}
      </div>
      <p className="muted ps-note">Tracked for {fmt(p.tracked_s, ' s')}. Shots are credited to the player on the other half when the ball lands.</p>
    </article>
  );
}

export default function PlayerStats({ stats, meId }: { stats: GameStats | null; meId?: string }) {
  if (!stats) {
    return (
      <p className="muted">
        Per-player stats appear once someone says who is who on the replay above.
      </p>
    );
  }
  const entries = Object.entries(stats.players).sort(([a], [b]) => (a === meId ? -1 : b === meId ? 1 : 0));
  return (
    <div className="ps">
      <p className="muted ps-note">
        From {stats.end_label}: {stats.run_labels.join(', ')}. One camera only, so nothing is counted twice.
      </p>
      <div className="ps-list">
        {entries.map(([id, p]) => (
          <PersonCard key={id} p={p} highlight={id === meId} />
        ))}
      </div>
    </div>
  );
}
