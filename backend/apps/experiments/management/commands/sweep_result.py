"""Record one run's results in the sweep from a JSON file, e.g. after scripts/evaluate.py.

    python manage.py sweep_result --experiment <id or name> --fraction 50 --split unseen \\
        --json ../results/eval/evaluation_metrics.json

    python manage.py sweep_result --experiment <id> --fraction 50 --split run \\
        --set train_min=42 --set fps=28.5

``--json`` accepts the page's metric keys and the keys evaluate.py and eval_players_mot.py
write (ball_f1_5px, median_bounce_error_cm, call_agreement_pct, mota, idf1). For
evaluate.py's nested file the ``final_CLEAR`` block is used.
"""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.experiments import metrics, services
from apps.experiments.models import Experiment


class Command(BaseCommand):
    help = 'Record metrics for one sweep run (experiment x fraction x split).'

    def add_arguments(self, parser):
        parser.add_argument('--experiment', required=True, help='Experiment id, or its exact name')
        parser.add_argument('--fraction', required=True, type=int, choices=metrics.FRACTIONS)
        parser.add_argument('--split', required=True, choices=metrics.RESULT_SPLITS)
        parser.add_argument('--json', type=Path, help='JSON file with metric values')
        parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                            help='One metric value; repeat for more. Overrides --json.')

    def handle(self, *args, **opts):
        ref = opts['experiment']
        exp = Experiment.objects.filter(pk=ref).first()
        if exp is None:
            found = list(Experiment.objects.filter(name=ref)[:2])
            if len(found) != 1:
                raise CommandError(f'No single experiment with id or name "{ref}".')
            exp = found[0]

        values = {}
        if opts['json']:
            try:
                values = services.pick_metrics(json.loads(opts['json'].read_text(encoding='utf-8')))
            except (OSError, ValueError) as exc:
                raise CommandError(f'Could not read {opts["json"]}: {exc}')
            except services.SweepError as exc:
                raise CommandError(str(exc))
            values = dict(values)
        for item in opts['set']:
            key, sep, val = item.partition('=')
            if not sep:
                raise CommandError(f'--set needs KEY=VALUE, got "{item}".')
            values[key.strip()] = val.strip()
        if not values:
            raise CommandError('Give --json or at least one --set.')

        try:
            out = services.set_results(services.run_for(exp, opts['fraction']), opts['split'], values)
        except services.SweepError as exc:
            raise CommandError(str(exc))
        self.stdout.write(self.style.SUCCESS(
            f'{exp.name} @ {opts["fraction"]}% · {opts["split"]}: saved {", ".join(out["saved"]) or "nothing"}'))
        if out['ignored']:
            self.stdout.write(f'Ignored (not a {opts["split"]} metric): {", ".join(out["ignored"])}')
