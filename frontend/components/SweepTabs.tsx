'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';

/** Notebook / Training switch shared by the two sweep pages. */
export default function SweepTabs() {
  const path = usePathname();
  const tabs = [
    { href: '/dev/sweep', label: 'Notebook' },
    { href: '/dev/sweep/training', label: 'Training' },
  ];
  return (
    <nav className="sw-pages" aria-label="Volume sweep">
      {tabs.map((t) => (
        <Link key={t.href} href={t.href} className="sw-page-tab" aria-current={path === t.href ? 'page' : undefined}>
          {t.label}
        </Link>
      ))}
    </nav>
  );
}
