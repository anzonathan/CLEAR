"""Make a no-login link to the whole sweep report (jobs, results, models, data, comments).

    python manage.py sweep_share --hours 24 --base-url https://clear.ucu-dct.org
    python manage.py sweep_share --hours 24 --names        # keep player names in

Prints the link. Anyone with it can read the report until it expires or is revoked
(Notebook tab > Share report > Revoke).
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.experiments.models import SweepShareLink


class Command(BaseCommand):
    help = 'Create a public sweep report link and print it.'

    def add_arguments(self, parser):
        parser.add_argument('--hours', type=int, default=24, help='Lifetime in hours (1 to 2160).')
        parser.add_argument('--label', default='Report link')
        parser.add_argument('--names', action='store_true', help='Include player names (left out by default).')
        parser.add_argument('--base-url', default='https://clear.ucu-dct.org', help='Public address of the site.')

    def handle(self, *args, **opts):
        if not 1 <= opts['hours'] <= 90 * 24:
            raise CommandError('--hours must be between 1 and 2160 (90 days).')
        link = SweepShareLink.objects.create(
            label=opts['label'][:120], include_names=opts['names'],
            expires_at=timezone.now() + timedelta(hours=opts['hours']),
        )
        url = f'{opts["base_url"].rstrip("/")}/api/share/sweep/{link.token}/'
        self.stdout.write(url)
        self.stderr.write(f'Expires {link.expires_at:%Y-%m-%d %H:%M} UTC. Also: {url}report.json, {url}results.csv')
