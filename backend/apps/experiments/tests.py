"""Tests for the training-volume sweep: batches, pools, results, import, exports."""

import csv
import io
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from . import exports, services
from .models import DataBatch, Experiment, SweepNote


def _user(email, role='developer'):
    return get_user_model().objects.create_user(email=email, password='pw-12345678', name=email.split('@')[0], role=role)


def _batch(**kw):
    base = dict(name='b', source='ucu', capture='1080p60', holder='v1', split='train', labels=[],
                sessions=1, ball_frames=100, player_frames=40, bounces=10)
    base.update(kw)
    return DataBatch.objects.create(**base)


class PoolTests(TestCase):
    def test_pool_counts_only_matching_train_batches(self):
        _batch(name='a', ball_frames=100, labels=['dusk'])
        _batch(name='b', ball_frames=300, holder='v2', labels=['dusk', 'rain-worn'])
        _batch(name='c', ball_frames=999, split='test')
        _batch(name='d', ball_frames=50, capture='stream')
        p = services.pool({'capture': ['1080p60']})
        self.assertEqual((p['batches'], p['ball']), (2, 400))
        p = services.pool({'labels': ['dusk', 'rain-worn']})
        self.assertEqual((p['batches'], p['ball']), (1, 300))
        p = services.pool({'holder': ['v1'], 'capture': []})
        self.assertEqual(p['ball'], 150)

    def test_experiment_keeps_pool_from_creation(self):
        _batch(ball_frames=200, player_frames=80, bounces=20)
        exp = services.create_experiment(None, {'name': 'E1', 'filter': {'capture': ['1080p60']}})
        runs = {r.fraction: r.frames for r in exp.runs.all()}
        self.assertEqual(runs[10], {'ball': 20, 'player': 8, 'bounces': 2})
        self.assertEqual(runs[100]['ball'], 200)
        _batch(ball_frames=100)
        data = services.experiment_data(Experiment.objects.get(pk=exp.pk))
        self.assertEqual(data['pool']['ball'], 200)
        self.assertEqual(data['pool_now']['ball'], 300)

    def test_empty_pool_is_refused(self):
        with self.assertRaises(services.SweepError):
            services.create_experiment(None, {'name': 'E', 'filter': {'source': ['tracknet']}})

    def test_leak_check_flags_a_game_in_train_and_test(self):
        _batch(name='g1 a', clip_ref={'game_id': 'g1', 'end': 'end_a', 'segment_id': None}, split='train')
        _batch(name='g1 b', clip_ref={'game_id': 'g1', 'end': 'end_b', 'segment_id': None}, split='test')
        _batch(name='g2 a', clip_ref={'game_id': 'g2', 'end': 'end_a', 'segment_id': None}, split='val')
        leaks = services.leaks()
        self.assertEqual([x['game_id'] for x in leaks], ['g1'])


class ResultTests(TestCase):
    def setUp(self):
        _batch()
        self.exp = services.create_experiment(None, {'name': 'E1', 'filter': {}})

    def test_aliases_nested_file_and_clearing(self):
        run = services.run_for(self.exp, 50)
        out = services.set_results(run, 'unseen', {
            'split': 'test',
            'baseline_B1_B2_B3': {'ball_f1_5px': 0.5},
            'final_CLEAR': {'ball_f1_5px': 0.81, 'median_bounce_error_cm': 12.0, 'ball_mean_error_px': 1.0},
        })
        self.assertEqual(sorted(out['saved']), ['ball_f1', 'bounce_err_cm'])
        self.assertEqual(out['ignored'], ['ball_mean_error_px'])
        run.refresh_from_db()
        self.assertEqual(run.metrics['unseen'], {'ball_f1': 0.81, 'bounce_err_cm': 12.0})
        services.set_results(run, 'unseen', {'ball_f1': None})
        run.refresh_from_db()
        self.assertEqual(run.metrics['unseen'], {'bounce_err_cm': 12.0})

    def test_cost_metrics_only_in_run_split(self):
        run = services.run_for(self.exp, 100)
        out = services.set_results(run, 'test', {'fps': 30, 'mota': 0.7})
        self.assertEqual((out['saved'], out['ignored']), (['mota'], ['fps']))
        out = services.set_results(run, 'run', {'fps': 30, 'mota': 0.7})
        self.assertEqual((out['saved'], out['ignored']), (['fps'], ['mota']))

    def test_bad_values(self):
        run = services.run_for(self.exp, 10)
        with self.assertRaises(services.SweepError):
            services.set_results(run, 'test', {'ball_f1': 'high'})
        with self.assertRaises(services.SweepError):
            services.set_results(run, 'nope', {'ball_f1': 1})
        with self.assertRaises(services.SweepError):
            services.run_for(self.exp, 33)

    def test_management_command(self):
        out = io.StringIO()
        call_command('sweep_result', experiment='E1', fraction=25, split='run', set=['train_min=12', 'fps=30'], stdout=out)
        self.assertIn('saved train_min, fps', out.getvalue())
        self.assertEqual(self.exp.runs.get(fraction=25).metrics['run'], {'train_min': 12.0, 'fps': 30.0})


class ImportTests(TestCase):
    def _library(self, done=12, uploaded=False):
        return {'clips': [{
            'key': 'g1|end_a|', 'ref': {'game_id': 'g1', 'end': 'end_a', 'segment_id': None},
            'game_title': 'Morning rally', 'players': ['A', 'B'], 'label': 'End A · full recording',
            'uploaded': uploaded, 'steps': {'boxes': {'job_id': None, 'done_frames': done}},
        }]}

    def test_import_creates_unassigned_then_keeps_hand_edits(self):
        with mock.patch('apps.games.checklist.library_stages', return_value=self._library()):
            self.assertEqual(services.import_clips(None)['created'], 1)
        b = DataBatch.objects.get()
        self.assertEqual((b.split, b.capture, b.player_frames, b.sessions), ('unassigned', 'stream', 12, 1))
        b.capture = '1080p60'
        b.save()
        with mock.patch('apps.games.checklist.library_stages', return_value=self._library(done=30)):
            out = services.import_clips(None)
        b.refresh_from_db()
        self.assertEqual((out['created'], out['updated']), (0, 1))
        self.assertEqual((b.capture, b.player_frames), ('1080p60', 30))

    def test_uploaded_video_jobs_import_and_report_annotation(self):
        from apps.games.models import AnnotationJob
        from apps.games.services import GameError

        job = AnnotationJob.objects.create(
            name='IMG_0310', source={'kind': 'upload', 'file_name': 'IMG_0310.mov'}, video_path='/x.mov', status='ready',
            width=1920, height=1080, fps=30.0, frames=[300, 302, 304],
            labels={'300': {'boxes': [], 'done': True}, '302': {'boxes': [], 'done': True}, '304': {'boxes': [], 'done': False}},
        )
        with mock.patch('apps.games.checklist.library_stages', side_effect=GameError('Camera service is unavailable.', status=503)):
            out = services.import_clips(None)
        self.assertEqual((out['created'], out['jobs'], out['clips']), (1, 1, 0))
        self.assertIn('Camera service is unavailable', out['warning'])
        b = DataBatch.objects.get()
        self.assertEqual((b.name, b.annotation_job_id, b.capture, b.player_frames, b.split), ('IMG_0310', job.id, '1080p30', 2, 'unassigned'))
        self.assertEqual(services.annotation_status([b])[b.id], {'job_id': job.id, 'name': 'IMG_0310', 'status': 'ready', 'done': 2, 'total': 3})

        # More frames done later: a re-import refreshes the untouched count, no duplicate batch
        job.labels['304']['done'] = True
        job.save()
        with mock.patch('apps.games.checklist.library_stages', return_value={'clips': []}):
            out = services.import_clips(None)
        self.assertEqual((out['created'], out['updated'], DataBatch.objects.count()), (0, 1, 1))
        b.refresh_from_db()
        self.assertEqual(b.player_frames, 3)

    def test_clip_batch_reports_its_best_job(self):
        from apps.games.models import AnnotationJob

        ref = {'game_id': 'g1', 'end': 'end_a', 'segment_id': None}
        b = _batch(clip_ref=ref)
        self.assertEqual(services.annotation_status([b]), {})
        job = AnnotationJob.objects.create(source={'kind': 'clip', **ref}, video_path='/x', frames=[1, 2], labels={'1': {'done': True}})
        self.assertEqual(services.annotation_status([b])[b.id]['done'], 1)
        self.assertEqual(services.annotation_status([b])[b.id]['job_id'], job.id)

    def test_capture_guess_from_upload_frames(self):
        job = mock.Mock(width=1920, height=1080, fps=59.94)
        self.assertEqual(services.guess_capture(False, job), '1080p60')
        job = mock.Mock(width=720, height=1280, fps=30)
        self.assertEqual(services.guess_capture(False, job), '720p30')
        self.assertEqual(services.guess_capture(False, None), '')


class ApiTests(TestCase):
    def setUp(self):
        self.dev = _user('dev@example.com')
        self.client = APIClient()
        self.client.force_authenticate(self.dev)

    def test_players_are_refused(self):
        c = APIClient()
        c.force_authenticate(_user('p@example.com', role='user'))
        self.assertEqual(c.get('/api/dev/sweep/batches/').status_code, 403)

    def test_full_flow_and_exports(self):
        r = self.client.post('/api/dev/sweep/batches/', {
            'name': 'UCU am', 'source': 'ucu', 'capture': '1080p60', 'holder': 'v2', 'split': 'train',
            'ball_frames': 400, 'player_frames': 100, 'bounces': 20, 'labels': 'dusk, court-2',
        }, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        bid = r.json()['id']
        self.assertEqual(r.json()['labels'], ['dusk', 'court-2'])
        r = self.client.post('/api/dev/sweep/batches/', {'name': 'x', 'ball_frames': -1}, format='json')
        self.assertEqual(r.status_code, 400)

        r = self.client.post('/api/dev/sweep/batches/label/', {'ids': [bid], 'label': 'v2-test'}, format='json')
        self.assertEqual(r.json()['changed'], 1)
        r = self.client.post('/api/dev/sweep/batches/pool/', {'filter': {'labels': ['v2-test']}}, format='json')
        self.assertEqual(r.json()['fractions'][1], {'fraction': 25, 'ball': 100, 'player': 25, 'bounces': 5})

        r = self.client.post('/api/dev/sweep/experiments/', {'name': 'v2 1080p60', 'model': 'yolov8s', 'filter': {'holder': ['v2']}}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        eid = r.json()['id']
        self.assertEqual(len(r.json()['runs']), 5)
        r = self.client.post(f'/api/dev/sweep/experiments/{eid}/results/', {'fraction': 100, 'split': 'unseen', 'metrics': {'ball_f1': 0.83}}, format='json')
        self.assertEqual(r.json()['run']['metrics']['unseen'], {'ball_f1': 0.83})

        self.assertEqual(self.client.put('/api/dev/sweep/notes/ball/', {'text': 'F1 **plateaus** at 50%'}, format='json').status_code, 200)
        self.assertEqual(self.client.put('/api/dev/sweep/notes/other/', {'text': 'x'}, format='json').status_code, 404)

        r = self.client.get('/api/dev/sweep/export/results/')
        rows = list(csv.DictReader(io.StringIO(r.content.decode())))
        self.assertEqual(r['Content-Disposition'], 'attachment; filename="clear_results.csv"')
        self.assertEqual([(x['fraction_pct'], x['split'], x['metric'], x['value']) for x in rows], [('100', 'unseen', 'ball_f1', '0.83')])
        self.assertEqual(rows[0]['holders'], 'v2')

        r = self.client.get('/api/dev/sweep/export/batches/')
        self.assertIn('dusk|court-2|v2-test', r.content.decode())

        r = self.client.get('/api/dev/sweep/export/notebook/')
        nb = json.loads(r.content)
        self.assertEqual(nb['nbformat'], 4)
        text = ''.join(''.join(c['source']) for c in nb['cells'])
        self.assertIn('F1 **plateaus** at 50%', text)
        self.assertIn('clear_results.csv', text)
        for c in nb['cells']:
            if c['cell_type'] == 'code':
                compile(''.join(c['source']).replace('\ngrid', '\n_ = None').rstrip(), 'cell', 'exec')

        self.assertEqual(self.client.delete(f'/api/dev/sweep/batches/{bid}/').status_code, 204)
        self.assertEqual(self.client.get('/api/dev/sweep/meta/').json()['fractions'], [10, 25, 50, 75, 100])


class NotebookRunsTests(TestCase):
    """The exported notebook's code runs end to end on exported CSVs."""

    def test_notebook_executes(self):
        try:
            import matplotlib
            import pandas  # noqa: F401
        except ImportError:
            self.skipTest('pandas / matplotlib not installed')
        import os
        import tempfile

        matplotlib.use('Agg')
        _batch(clip_ref={'game_id': 'g1', 'end': 'end_a', 'segment_id': None})
        base = services.save_model(None, {'name': 'yolov8s', 'weights': 'yolov8s.pt'})
        services.set_results(base, 'unseen', {'ball_f1': 0.3, 'player_map50': 0.6})
        exp = services.create_experiment(None, {'name': 'E1', 'filter': {}, 'base_model': base.id})
        services.save_model(None, {'name': 'ft50', 'weights': 'models/ft50.pt', 'kind': 'finetuned', 'experiment': exp.id, 'fraction': 50})
        for f, v in ((10, 0.4), (50, 0.7), (100, 0.82)):
            services.set_results(exp.runs.get(fraction=f), 'unseen', {'ball_f1': v, 'mota': v})
            services.set_results(exp.runs.get(fraction=f), 'run', {'fps': 30})
        SweepNote.objects.create(key='ball', text='note')
        with tempfile.TemporaryDirectory() as d:
            files = ((exports.RESULTS_FILE, exports.results_csv()), (exports.BATCHES_FILE, exports.batches_csv()),
                     (exports.MODELS_FILE, exports.models_csv()))
            for name, text in files:
                with open(os.path.join(d, name), 'w') as fh:
                    fh.write(text)
            nb = json.loads(exports.notebook())
            cwd = os.getcwd()
            os.chdir(d)
            try:
                ns = {}
                for c in nb['cells']:
                    if c['cell_type'] == 'code':
                        exec(compile(''.join(c['source']), 'cell', 'exec'), ns)  # noqa: S102
                bench = ns['bench']
                row = bench[(bench.metric == 'ball_f1') & (bench.split == 'unseen')].iloc[0]
                self.assertAlmostEqual(row.delta, 0.7 - 0.3)  # ft50 = the 50% run
            finally:
                os.chdir(cwd)
                import matplotlib.pyplot as plt
                plt.close('all')


class ModelTests(TestCase):
    def setUp(self):
        _batch()
        self.client = APIClient()
        self.client.force_authenticate(_user('m@example.com'))

    def _model(self, **body):
        r = self.client.post('/api/dev/sweep/models/', body, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_benchmark_finetuned_against_its_base(self):
        base = self._model(name='yolov8s COCO', weights='yolov8s.pt', kind='pretrained')
        self.assertTrue(base['weights_found'])  # Ultralytics release name
        self.client.post(f'/api/dev/sweep/models/{base["id"]}/results/', {'split': 'unseen', 'metrics': {'ball_f1': 0.41}}, format='json')

        r = self.client.post('/api/dev/sweep/experiments/', {'name': 'E', 'filter': {}, 'base_model': base['id']}, format='json')
        exp = r.json()
        self.assertEqual((exp['model'], exp['base_model']['metrics']), ('yolov8s COCO', {'unseen': {'ball_f1': 0.41}}))
        self.client.post(f'/api/dev/sweep/experiments/{exp["id"]}/results/', {'fraction': 50, 'split': 'unseen', 'metrics': {'ball_f1': 0.84}}, format='json')

        tuned = self._model(name='clear-ball 50%', weights='models/none.pt', kind='finetuned', experiment=exp['id'], fraction=50)
        self.assertEqual(tuned['base']['id'], base['id'])  # taken from the experiment
        self.assertEqual((tuned['metrics_source'], tuned['metrics']['unseen']), ('run', {'ball_f1': 0.84}))
        r = self.client.post(f'/api/dev/sweep/models/{tuned["id"]}/results/', {'split': 'unseen', 'metrics': {'ball_f1': 1}}, format='json')
        self.assertEqual(r.status_code, 409)

        bench = self.client.get('/api/dev/sweep/models/').json()['benchmark']
        row = next(b for b in bench if b['metric'] == 'ball_f1' and b['split'] == 'unseen')
        self.assertEqual((row['pretrained'], row['finetuned'], row['finetuned_pass'], row['pretrained_pass']), (0.41, 0.84, True, False))
        self.assertAlmostEqual(row['delta'], 0.43)

        rows = list(csv.DictReader(io.StringIO(exports.results_csv())))
        self.assertIn(('0', 'unseen', 'ball_f1', '0.41'), [(x['fraction_pct'], x['split'], x['metric'], x['value']) for x in rows])
        mrows = list(csv.DictReader(io.StringIO(exports.models_csv())))
        self.assertEqual({(x['model'], x['value']) for x in mrows}, {('yolov8s COCO', '0.41'), ('clear-ball 50%', '0.84')})

    def test_activate_sets_live_weights_only_when_file_exists(self):
        import os
        import tempfile

        from apps.games import services as game_services

        missing = self._model(name='gone', weights='models/does-not-exist.pt')
        self.assertEqual(self.client.post(f'/api/dev/sweep/models/{missing["id"]}/activate/').status_code, 409)
        with tempfile.NamedTemporaryFile(suffix='.pt') as fh:
            m = self._model(name='ft', weights=fh.name, kind='finetuned')
            self.assertEqual(self.client.post(f'/api/dev/sweep/models/{m["id"]}/activate/').status_code, 200)
            with mock.patch.dict(os.environ, {}, clear=False):
                game_services.apply_detector_settings()
                self.assertEqual(os.environ['CLEAR_YOLO_WEIGHTS'], fh.name)
                self.client.post('/api/dev/sweep/models/deactivate/')
                game_services.apply_detector_settings()
                self.assertEqual(os.environ.get('CLEAR_YOLO_WEIGHTS'), game_services._DEFAULT_YOLO_WEIGHTS)

    def test_bad_model_bodies(self):
        r = self.client.post('/api/dev/sweep/models/', {'name': 'x', 'weights': 'model.onnx'}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.client.post('/api/dev/sweep/models/', {'name': 'x', 'weights': 'a.pt', 'imgsz': 650}, format='json')
        self.assertEqual(r.status_code, 400)


# ------------------------------------------------------------------ training tab
import tempfile  # noqa: E402
import zipfile  # noqa: E402
from pathlib import Path  # noqa: E402

from django.test import SimpleTestCase, override_settings  # noqa: E402

from . import public_sets, training, worker  # noqa: E402
from .models import DetectorModel, TrainingJob  # noqa: E402


class WorkerScoringTests(SimpleTestCase):
    def test_ap50_perfect_and_half(self):
        gts = {0: [[0, 0, 10, 10]], 1: [[0, 0, 10, 10]]}
        self.assertAlmostEqual(worker.ap50([(0, .9, [0, 0, 10, 10]), (1, .8, [0, 0, 10, 10])], gts), 1.0)
        self.assertAlmostEqual(worker.ap50([(0, .9, [0, 0, 10, 10]), (1, .8, [50, 50, 60, 60])], gts), 0.5)
        self.assertIsNone(worker.ap50([], {0: []}))

    def test_ball_f1_uses_5px_centres(self):
        gts = {0: [[100, 100, 110, 110]], 1: [[0, 0, 10, 10]], 2: [], 3: [[5, 5, 9, 9]]}
        top = {0: [102, 101, 112, 111], 1: [40, 40, 50, 50], 2: [1, 1, 2, 2], 3: None}
        out = worker.ball_f1(top, gts, 5)
        # TP 1 (img 0), FP 2 (img 1 too far, img 2 no ball), FN 1 (img 3)
        self.assertEqual((out['ball_p'], out['ball_r']), (round(1 / 3, 4), 0.5))

    def test_class_names_map_from_coco(self):
        self.assertEqual([worker.map_class(n) for n in ('person', 'sports ball', 'Tennis-Ball', 'racket')], [1, 0, 0, None])


def _zip(path, files):
    with zipfile.ZipFile(path, 'w') as zf:
        for name, data in files.items():
            zf.writestr(name, data)


def _jpeg(w=64, h=32):
    import io as _io

    from PIL import Image

    buf = _io.BytesIO()
    Image.new('RGB', (w, h)).save(buf, 'JPEG')
    return buf.getvalue()


class PublicSetTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.override = override_settings(CLEAR_DATA_DIR=Path(self.tmp.name))
        self.override.enable()
        self.addCleanup(self.override.disable)

    def test_roboflow_yolo_zip_maps_classes(self):
        z = Path(self.tmp.name) / 'rf.zip'
        _zip(z, {
            'data.yaml': 'names: [Tennis-Ball, net, Player]\n',
            'train/images/a.jpg': _jpeg(), 'train/labels/a.txt': '0 .5 .5 .1 .1\n1 .2 .2 .1 .1\n2 .5 .5 .4 .8\n',
            'valid/images/b.jpg': _jpeg(), 'valid/labels/b.txt': '',
        })
        man = public_sets.build('b1', z)
        self.assertEqual((man['format'], man['labelled']), ('yolo', ['ball', 'player']))
        a = next(s for s in man['samples'] if s['image'].endswith('a.jpg'))
        self.assertEqual(Path(a['labels']).read_text().split('\n')[:2], ['0 .5 .5 .1 .1', '1 .5 .5 .4 .8'])

    def test_tracknet_csv_becomes_ball_boxes(self):
        z = Path(self.tmp.name) / 'tn.zip'
        _zip(z, {
            'game1/Clip1/Label.csv': 'file name,visibility,x-coordinate,y-coordinate,status\n0000.jpg,1,32,16,0\n0001.jpg,0,,,0\n',
            'game1/Clip1/0000.jpg': _jpeg(), 'game1/Clip1/0001.jpg': _jpeg(),
        })
        man = public_sets.build('b2', z)
        self.assertEqual((man['format'], [s['ball'] for s in man['samples']]), ('tracknet', [True, False]))
        self.assertEqual(Path(man['samples'][0]['labels']).read_text().split()[:3], ['0', '0.500000', '0.500000'])

    def test_zip_slip_and_unknown_layout(self):
        z = Path(self.tmp.name) / 'bad.zip'
        _zip(z, {'../evil.txt': 'x'})
        with self.assertRaises(ValueError):
            public_sets.build('b3', z)
        _zip(z, {'readme.txt': 'x'})
        with self.assertRaises(ValueError):
            public_sets.build('b3', z)

    def test_upload_endpoint_processes_in_background(self):
        z = Path(self.tmp.name) / 'rf.zip'
        _zip(z, {'data.yaml': 'names: [ball]\n', 'images/a.jpg': _jpeg(), 'labels/a.txt': '0 .5 .5 .1 .1\n'})
        c = APIClient()
        c.force_authenticate(_user('u@example.com'))
        with mock.patch.object(public_sets, 'start', side_effect=lambda bid, p, url='': public_sets._process(bid, p, url)):
            with z.open('rb') as fh:
                r = c.post('/api/dev/sweep/sets/', {'file': fh, 'name': 'RF', 'source': 'roboflow', 'split': 'test'}, format='multipart')
        self.assertEqual(r.status_code, 202, r.content)
        b = DataBatch.objects.get(pk=r.json()['id'])
        self.assertEqual((b.set_status, b.labelled, b.ball_frames, b.split), ('ready', ['ball'], 1, 'test'))
        self.assertEqual(c.post('/api/dev/sweep/sets/', {'url': 'http://x/y.zip'}, format='json').status_code, 400)


class TrainingRunnerTests(TestCase):
    """The runner's step logic with the GPU worker replaced by a fake."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.override = override_settings(CLEAR_DATA_DIR=root)
        self.override.enable()
        self.addCleanup(self.override.disable)
        img = root / 'img.jpg'
        img.write_bytes(_jpeg())
        self.samples = [(str(img), ['1 .5 .5 .2 .4', '0 .1 .1 .01 .01'])] * 20
        for name, split in (('tr', 'train'), ('va', 'val'), ('te', 'test'), ('un', 'unseen'), ('nolab', 'train')):
            _batch(name=name, split=split, labelled=[] if name == 'nolab' else ['player'])
        self.base = DetectorModel.objects.create(name='yolov8s', weights='yolov8s.pt')
        self.exp = services.create_experiment(None, {'name': 'E', 'filter': {}, 'base_model': self.base.id})
        self.batch_samples = mock.patch.object(training, 'batch_samples', side_effect=lambda b: self.samples)
        self.batch_samples.start()
        self.addCleanup(self.batch_samples.stop)
        training.GPU_BUSY_HOOK = lambda: ''
        self.addCleanup(setattr, training, 'GPU_BUSY_HOOK', None)
        training.POLL_S = 0.01
        runner = mock.patch.object(training, 'ensure_runner')  # tests drive run_job themselves
        runner.start()
        self.addCleanup(runner.stop)

    def fake_child(self, script):
        """script: list of results per call; train calls write weights + results.csv, eval calls write scores."""
        calls = []

        def run(job, mode, spec, on_tick=None):
            res = script.pop(0) if script else 'done'
            calls.append((mode, spec.get('name') or spec.get('weights'), res, spec.get('resume')))
            if res == 'paused' and mode == 'train':  # a real pause leaves the last finished epoch
                d = Path(spec['project']) / spec['name'] / 'weights'
                d.mkdir(parents=True, exist_ok=True)
                (d / 'last.pt').write_bytes(b'x')
            if res != 'done':
                return res
            if mode == 'train':
                d = Path(spec['project']) / spec['name']
                (d / 'weights').mkdir(parents=True, exist_ok=True)
                (d / 'weights' / 'best.pt').write_bytes(b'x')
                (d / 'results.csv').write_text('epoch, train/box_loss, metrics/mAP50(B)\n' + ''.join(
                    f'{e},1.0,0.{e}\n' for e in range(int(spec['epochs']))))
            else:
                Path(spec['out']).write_text(json.dumps({
                    'splits': {s: {'player_map50': 0.5, 'ball_f1': 0.9} for s in spec['splits']},
                    'run': {'fps': 40.0, 'size_mb': 22.5}}))
            return 'done'
        return run, calls

    def test_full_sweep_pauses_resumes_and_scores(self):
        job = training.create_job(None, {'experiment': self.exp.id, 'params': {'fractions': [10, 100], 'epochs_frozen': 2, 'epochs_full': 3}})
        run, calls = self.fake_child(['done', 'paused'])  # baseline ok, then pause during first train
        with mock.patch.object(training, 'ensure_runner'), mock.patch.object(training, 'run_child', side_effect=run):
            training.run_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, 'done', job.error)
        self.assertEqual([c[0] for c in calls], ['eval', 'train', 'train', 'train', 'eval', 'train', 'train', 'eval'])
        self.assertTrue(calls[2][3])  # the paused step ran again with resume on
        self.assertEqual(job.state['counts']['skipped_batches'], ['nolab'])
        self.assertEqual(job.state['counts']['train_f10'], 2)  # 10% of 20 images
        self.assertEqual(job.state['counts']['train_f100'], 20)

        self.base.refresh_from_db()
        self.assertEqual(self.base.metrics['unseen'], {'player_map50': 0.5})  # ball scores dropped: target is player
        run10 = self.exp.runs.get(fraction=10)
        self.assertEqual(run10.metrics['test'], {'player_map50': 0.5})
        self.assertEqual(set(run10.metrics['run']), {'fps', 'size_mb', 'train_min'})
        tuned = DetectorModel.objects.filter(kind='finetuned').order_by('fraction')
        self.assertEqual([(m.fraction, m.base_id) for m in tuned], [(10, self.base.id), (100, self.base.id)])

        data = training.job_data(job, detail=True)
        self.assertEqual(len(data['history']['10']), 5)  # 2 frozen + 3 full epochs

    def test_stop_then_resume_and_restart_safe_steps(self):
        job = training.create_job(None, {'experiment': self.exp.id, 'params': {'fractions': [50], 'epochs_frozen': 0}})
        run, calls = self.fake_child(['done', 'stopped'])
        with mock.patch.object(training, 'run_child', side_effect=run):
            training.run_job(job)
            job.refresh_from_db()
            self.assertEqual(job.status, 'stopped')
            training.run_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, 'done')
        self.assertEqual([c[0] for c in calls], ['eval', 'train', 'train', 'eval'])

    def test_failed_resume_retries_phase_from_scratch(self):
        job = training.create_job(None, {'experiment': self.exp.id, 'params': {'fractions': [10], 'epochs_frozen': 0}})
        run, calls = self.fake_child(['done', 'paused', 'failed'])  # baseline, pause, broken resume
        with mock.patch.object(training, 'run_child', side_effect=run):
            training.run_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, 'done', job.error)
        self.assertEqual([(c[0], c[3]) for c in calls][1:4], [('train', False), ('train', True), ('train', False)])

    def test_lease_stops_a_second_runner(self):
        from datetime import timedelta

        from django.utils import timezone

        with mock.patch.object(training, 'ensure_runner'):
            job = training.create_job(None, {'experiment': self.exp.id})
        self.assertTrue(training.claim(job))
        self.assertFalse(training.claim(job))  # fresh lease held elsewhere
        TrainingJob.objects.filter(pk=job.pk).update(status='running')
        self.assertIsNone(training._next_job())  # one job at a time while a lease is fresh
        TrainingJob.objects.filter(pk=job.pk).update(heartbeat_at=timezone.now() - timedelta(seconds=training.LEASE_S + 5))
        self.assertEqual(training._next_job().pk, job.pk)  # stale: cut by a restart, resume it
        self.assertTrue(training.claim(job))

    def test_refuses_without_base_or_val(self):
        exp = services.create_experiment(None, {'name': 'nob', 'filter': {}})
        with self.assertRaises(services.SweepError):
            training.create_job(None, {'experiment': exp.id})
        DataBatch.objects.filter(split='val').update(labelled=[])
        job = training.create_job(None, {'experiment': self.exp.id, 'params': {'fractions': [10]}})
        run, _ = self.fake_child([])
        with mock.patch.object(training, 'run_child', side_effect=run):
            training.run_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIn('No val images', job.error)

    def test_api_stop_resume_delete(self):
        c = APIClient()
        c.force_authenticate(_user('t@example.com'))
        with mock.patch.object(training, 'ensure_runner'):
            r = c.post('/api/dev/sweep/training/', {'experiment': self.exp.id, 'params': {'target': 'player'}}, format='json')
            self.assertEqual(r.status_code, 201, r.content)
            jid = r.json()['id']
            self.assertEqual(c.post('/api/dev/sweep/training/', {'experiment': self.exp.id}, format='json').status_code, 409)
            self.assertEqual(c.post(f'/api/dev/sweep/training/{jid}/stop/').json()['status'], 'stopped')
            self.assertEqual(c.post(f'/api/dev/sweep/training/{jid}/resume/').json()['status'], 'queued')
            self.assertEqual(c.get('/api/dev/sweep/training/').json()['gpu_busy'], '')
            TrainingJob.objects.filter(pk=jid).update(status='done')
            self.assertEqual(c.delete(f'/api/dev/sweep/training/{jid}/').status_code, 204)

    def test_real_worker_cli_rejects_bad_mode(self):
        self.assertEqual(worker.main(['worker', 'nope', 'x']), 2)


class ShareReportTests(TestCase):
    def setUp(self):
        self.dev = APIClient()
        self.dev.force_authenticate(_user('d@example.com'))
        _batch(name='Alice vs Bob · End A · full recording', clip_ref={'game_id': 'abcdef123', 'end': 'end_a', 'segment_id': None})
        _batch(name='TrackNet game 1', split='test', labelled=['ball'])
        base = DetectorModel.objects.create(name='yolov8s', weights='yolov8s.pt', metrics={'unseen': {'player_map50': 0.42}})
        exp = services.create_experiment(None, {'name': 'UCU players', 'filter': {}, 'base_model': base.id})
        services.set_results(exp.runs.get(fraction=50), 'unseen', {'player_map50': 0.71, 'ball_f1': 0.85})
        services.set_results(exp.runs.get(fraction=50), 'run', {'train_min': 12.5, 'fps': 31})
        SweepNote.objects.create(key='results', text='Players plateau after 50%.')
        # A training job with two epochs of curves on disk
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(CLEAR_DATA_DIR=Path(self.tmp.name))
        override.enable()
        self.addCleanup(override.disable)
        job = TrainingJob.objects.create(experiment=exp, params={'target': 'player', 'fractions': [50], 'epochs_frozen': 1, 'epochs_full': 1, 'imgsz': 640})
        d = training.run_dir(job, 50, 's2')
        d.mkdir(parents=True)
        (d / 'results.csv').write_text('epoch,train/box_loss,metrics/mAP50(B)\n1,1.2,0.4\n2,0.9,0.6\n')

    def _link(self, **body):
        r = self.dev.post('/api/dev/sweep/share/', body, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_public_markdown_json_csv_without_login(self):
        link = self._link(label='For report')
        anon = APIClient()
        r = anon.get(link['path'])
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r['Content-Type'].startswith('text/markdown'))
        md = r.content.decode()
        for text in ('# CLEAR volume sweep', '### UCU players', '0% (pretrained)', '0.420', '0.710',
                     '0.850 ✓', '**Cost per run**', '12.5', 'Players plateau after 50%.', 'Game abcdef · End A · full recording', 'report.json'):
            self.assertIn(text, md)
        self.assertNotIn('Alice', md)  # player names stay out by default

        data = json.loads(anon.get(link['path'] + 'report.json').content)
        self.assertEqual(data['experiments'][0]['runs'][0]['fraction'], 0)
        job = data['training_jobs'][0]
        self.assertEqual(job['epochs']['50'][1], {'epoch': 2, 'phase': 's2', 'box_loss': 0.9, 'cls_loss': None,
                                                  'map50': 0.6, 'precision': None, 'recall': None})
        self.assertEqual(job['progress']['steps_done'], 0)
        self.assertIn('Training curves: UCU players (job', md)
        self.assertIn('| 50% | 2 | 0.600 | s2 epoch 2 | 0.600 | 1.200 | 0.900 |', md)
        self.assertIn('player_map50', anon.get(link['path'] + 'results.csv').content.decode())
        self.assertNotIn('Alice', anon.get(link['path'] + 'batches.csv').content.decode())
        self.assertEqual(anon.get(link['path'] + 'secrets.txt').status_code, 404)
        from .models import SweepShareLink

        self.assertEqual(SweepShareLink.objects.get().use_count, 4)  # md, json, two CSVs; the 404 is not counted

    def test_names_on_request_and_revoke_and_expiry(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import SweepShareLink

        link = self._link(include_names=True, expires_days=1)
        self.assertIn('Alice vs Bob', APIClient().get(link['path']).content.decode())
        self.dev.delete(f'/api/dev/sweep/share/{link["id"]}/')
        self.assertEqual(APIClient().get(link['path']).status_code, 404)
        other = self._link()
        SweepShareLink.objects.filter(pk=other['id']).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(APIClient().get(other['path']).status_code, 404)
        self.assertEqual(APIClient().get('/api/share/sweep/' + 'x' * 43 + '/').status_code, 404)
        self.assertEqual(self.dev.post('/api/dev/sweep/share/', {'expires_days': 365}, format='json').status_code, 400)

    def test_management_command_prints_a_24h_link(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import SweepShareLink

        out = io.StringIO()
        call_command('sweep_share', hours=24, base_url='https://clear.example/', stdout=out, stderr=io.StringIO())
        url = out.getvalue().strip()
        link = SweepShareLink.objects.get()
        self.assertEqual(url, f'https://clear.example/api/share/sweep/{link.token}/')
        self.assertAlmostEqual((link.expires_at - timezone.now()).total_seconds(), timedelta(hours=24).total_seconds(), delta=60)
        self.assertEqual(APIClient().get(f'/api/share/sweep/{link.token}/').status_code, 200)

    def test_players_cannot_make_links(self):
        c = APIClient()
        c.force_authenticate(_user('pl@example.com', role='user'))
        self.assertEqual(c.post('/api/dev/sweep/share/', {}, format='json').status_code, 403)
