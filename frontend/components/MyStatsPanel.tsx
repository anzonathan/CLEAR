'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { getMyStats, MyStats } from '@/lib/api';

/** The signed-in player's totals across every game with per-person stats. */
export default function MyStatsPanel() {
  const [data, setData] = useState<MyStats | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    getMyStats()
      .then(setData)
      .catch((err) => setError(err.message));
  }, []);

  if (error) return <p className="muted">Stats unavailable: {error}</p>;
  if (!data) return <p className="muted">Loading your stats…</p>;
  const t = data.totals;
  if (!t.games) {
    return (
      <p className="muted">
        No stats yet. After a game is analysed, open it and say who is who on the replay. Your numbers then collect here.
      </p>
    );
  }
  return (
    <div className="ms">
      <dl className="ms-totals">
        <div><dt>Games</dt><dd>{t.games}</dd></div>
        <div><dt>Points won</dt><dd>{t.won}<small> / {t.played}</small></dd></div>
        <div><dt>Shots in</dt><dd>{t.in_pct == null ? '—' : `${t.in_pct}%`}<small> ({t.in}/{t.in + t.out})</small></dd></div>
        <div><dt>Fastest shot</dt><dd>{Math.round(t.max_shot_kmh)}<small> km/h</small></dd></div>
        <div><dt>Distance</dt><dd>{t.distance_m >= 1000 ? `${(t.distance_m / 1000).toFixed(2)}` : Math.round(t.distance_m)}<small>{t.distance_m >= 1000 ? ' km' : ' m'}</small></dd></div>
        <div><dt>Top run</dt><dd>{t.peak_speed_kmh.toFixed(1)}<small> km/h</small></dd></div>
        <div><dt>Sprints</dt><dd>{t.sprints}</dd></div>
        <div><dt>Strokes</dt><dd>{t.strokes}</dd></div>
      </dl>
      <ul className="ms-games">
        {data.games.map((g) => (
          <li key={g.game_id}>
            <Link href={`/app/games/${g.game_id}`}>
              <b>{g.title || (g.opponent ? `vs ${g.opponent}` : 'Game')}</b>
              <span className="muted">
                {new Date(g.scheduled_at).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })} · {g.in}/{g.in + g.out} in · {g.won}/{g.played} points ·{' '}
                {Math.round(g.distance_m)} m
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}
