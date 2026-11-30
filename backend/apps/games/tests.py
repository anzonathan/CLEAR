"""Tests for game invites, recording playback, segments and data export (no camera hardware needed)."""

import io
import tempfile
import time
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipUnless

import numpy as np
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.connections.models import Connection

from . import media, services
from .models import Game


def _write_mp4v(path: Path, frames=30, size=(320, 180), fps=30.0):
    import cv2

    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'mp4v'), fps, size)
    for i in range(frames):
        img = np.full((size[1], size[0], 3), (i * 8) % 255, dtype=np.uint8)
        w.write(img)
    w.release()


class SegmentValidationTests(SimpleTestCase):
    def test_clean_segments_normalises(self):
        out = services.clean_segments([
            {'id': 'a1', 'end': 'end_a', 'start_s': '1.23456', 'end_s': 4, 'label': '  Rally 1 '},
            {'id': 'b2', 'end': 'end_b', 'start_s': 0, 'end_s': 2.5},
        ])
        self.assertEqual(out[0], {'id': 'a1', 'end': 'end_a', 'label': 'Rally 1', 'start_s': 1.235, 'end_s': 4.0})
        self.assertEqual(out[1]['label'], 'Segment 2')

    def test_clean_segments_rejects_bad_input(self):
        bad = [
            'nope',
            [{'id': 'x', 'end': 'end_c', 'start_s': 0, 'end_s': 1}],
            [{'id': 'x', 'end': 'end_a', 'start_s': 2, 'end_s': 1}],
            [{'id': 'x', 'end': 'end_a', 'start_s': -1, 'end_s': 1}],
            [{'id': 'bad id!', 'end': 'end_a', 'start_s': 0, 'end_s': 1}],
            [{'id': 'x', 'end': 'end_a', 'start_s': 0, 'end_s': 1}] * 2,
        ]
        for raw in bad:
            with self.assertRaises(services.GameError, msg=raw):
                services.clean_segments(raw)


class RangedResponseTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'v.mp4'
        self.path.write_bytes(bytes(range(256)) * 4)  # 1024 bytes
        self.rf = RequestFactory()

    def tearDown(self):
        self.tmp.cleanup()

    def _body(self, resp):
        return b''.join(resp.streaming_content)

    def test_full_file(self):
        resp = media.ranged_file_response(self.rf.get('/'), self.path)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Accept-Ranges'], 'bytes')
        self.assertEqual(len(self._body(resp)), 1024)

    def test_byte_range(self):
        resp = media.ranged_file_response(self.rf.get('/', HTTP_RANGE='bytes=10-19'), self.path)
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp['Content-Range'], 'bytes 10-19/1024')
        self.assertEqual(self._body(resp), bytes(range(10, 20)))

    def test_open_ended_and_suffix(self):
        resp = media.ranged_file_response(self.rf.get('/', HTTP_RANGE='bytes=1000-'), self.path)
        self.assertEqual(len(self._body(resp)), 24)
        resp = media.ranged_file_response(self.rf.get('/', HTTP_RANGE='bytes=-4'), self.path)
        self.assertEqual(resp['Content-Range'], 'bytes 1020-1023/1024')

    def test_unsatisfiable(self):
        resp = media.ranged_file_response(self.rf.get('/', HTTP_RANGE='bytes=5000-'), self.path)
        self.assertEqual(resp.status_code, 416)


@skipUnless(media.ffmpeg_bin(), 'ffmpeg not available')
class ConversionTests(SimpleTestCase):
    def test_prepare_converts_to_h264_once(self):
        import cv2

        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / 'cam_raw.mp4'
            _write_mp4v(src, frames=45)
            self.assertEqual(media.prepare(src)['state'], 'converting')
            for _ in range(200):
                state = media.prepare(src)
                if state['state'] != 'converting':
                    break
                time.sleep(0.1)
            self.assertEqual(state, {'state': 'ready'})
            web = media.web_path(src)
            cap = cv2.VideoCapture(str(web))
            fourcc = int(cap.get(cv2.CAP_PROP_FOURCC)).to_bytes(4, 'little').decode()
            frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            cap.release()
            self.assertIn(fourcc.lower(), ('avc1', 'h264'))
            self.assertEqual(frames, 45)  # frame-accurate: browser frame N == pipeline frame N


class DevGameApiTests(TestCase):
    def setUp(self):
        from apps.connections.models import Connection

        User = get_user_model()
        self.dev = User.objects.create_user(email='dev@example.com', password='x', name='Dev', role='developer')
        a = User.objects.create_user(email='a@example.com', password='x', name='A')
        b = User.objects.create_user(email='b@example.com', password='x', name='B')
        conn = Connection.objects.create(user_a=a, user_b=b)
        self.game = Game.objects.create(
            connection=conn, created_by=a, scheduled_at='2026-01-01T10:00Z', status='completed',
            camera_a_id='camA', camera_b_id='camB', recording_id='rec1',
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        rec = self.data_dir / 'recordings' / 'rec1'
        rec.mkdir(parents=True)
        _write_mp4v(rec / 'camA_raw.mp4', frames=60)
        self.manager = SimpleNamespace(
            data_dir=str(self.data_dir),
            get_recording=lambda rid: {'cameras': [{'camera_id': 'camA', 'files': [{'filename': 'camA_raw.mp4'}]}]},
            registry=SimpleNamespace(calibration_path=lambda cid: None),
            get_camera=lambda cid: None,
        )
        patches = [
            mock.patch('apps.games.services.get_field_manager', return_value=self.manager),
            mock.patch('apps.games.views.get_field_manager', return_value=self.manager),
            mock.patch('apps.field.views.get_field_manager', return_value=self.manager),
            # Run analysis synchronously so the test sees the result.
            mock.patch('apps.games.services.threading.Thread', new=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args))),
            # Background workers drop stale DB connections; inside a test transaction that
            # would close the test's own connection.
            mock.patch('apps.games.services.close_old_connections'),
            mock.patch('apps.games.datasets.close_old_connections'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.dev)

    def tearDown(self):
        self.tmp.cleanup()

    def url(self, suffix=''):
        return f'/api/dev/games/{self.game.id}/{suffix}'

    def test_segments_analyse_and_export(self):
        segs = [
            {'id': 'r1', 'end': 'end_a', 'label': 'Rally 1', 'start_s': 0.5, 'end_s': 1.0},
            {'id': 'r2', 'end': 'end_a', 'label': 'Rally 2', 'start_s': 1.0, 'end_s': 1.9},
        ]
        resp = self.client.put(self.url('segments/'), {'segments': segs}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual([s['id'] for s in resp.json()['segments']], ['r1', 'r2'])
        self.assertEqual(resp.json()['videos']['end_a'], {'raw': True, 'annotated': False})

        resp = self.client.post(self.url('analyze/'), {'segment_ids': ['r1', 'r2']}, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        self.game.refresh_from_db()
        self.assertEqual(self.game.analysis_status, 'done', self.game.analysis)
        r1 = self.game.analysis['segments']['r1']
        self.assertEqual(r1['segment']['start_frame'], 15)  # 0.5 s * 30 fps
        self.assertEqual(r1['segment']['end_frame'], 30)
        self.assertEqual(r1['total_frames'], 15)

        resp = self.client.get(self.url('export/') + '?segments=r2')
        self.assertEqual(resp.status_code, 200)
        z = zipfile.ZipFile(io.BytesIO(resp.content))
        names = set(z.namelist())
        self.assertIn('manifest.json', names)
        self.assertIn('runs.csv', names)
        self.assertIn('end_a_r2/tracks.csv', names)
        self.assertNotIn('end_a_r1/tracks.csv', names)
        tracks = z.read('end_a_r2/tracks.csv').decode().splitlines()
        self.assertEqual(len(tracks) - 1, 27)  # frames 30..56
        self.assertTrue(tracks[1].startswith('30,'))

        # Removing a segment forgets its analysis.
        resp = self.client.put(self.url('segments/'), {'segments': segs[1:]}, format='json')
        self.game.refresh_from_db()
        self.assertEqual(list(self.game.analysis['segments']), ['r2'])

    def test_analyse_unknown_segment_is_rejected(self):
        resp = self.client.post(self.url('analyze/'), {'segment_ids': ['nope']}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_video_requires_prepare_then_streams(self):
        resp = self.client.get(self.url('video/end_a/'))
        self.assertEqual(resp.status_code, 409)
        resp = self.client.get(self.url('video/end_b/'))
        self.assertEqual(resp.status_code, 404)
        web = media.web_path(self.data_dir / 'recordings' / 'rec1' / 'camA_raw.mp4')
        web.write_bytes(b'0123456789')
        resp = self.client.get(self.url('video/end_a/'), HTTP_RANGE='bytes=2-5')
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(b''.join(resp.streaming_content), b'2345')

    def test_export_with_nothing_analysed(self):
        resp = self.client.get(self.url('export/'))
        self.assertEqual(resp.status_code, 400)


class DevStartGameTests(TestCase):
    """Developers can start a scheduled game only when both players' phones are online."""

    def setUp(self):
        from apps.connections.models import Connection

        User = get_user_model()
        self.dev = User.objects.create_user(email='dev@example.com', password='x', name='Dev', role='developer')
        self.a = User.objects.create_user(email='a@example.com', password='x', name='Ana')
        self.b = User.objects.create_user(email='b@example.com', password='x', name='Ben')
        conn = Connection.objects.create(user_a=self.a, user_b=self.b)
        self.game = Game.objects.create(
            connection=conn, created_by=self.a, scheduled_at='2026-01-01T10:00Z', status='scheduled',
            camera_a_id='camA', camera_a_user=self.a, camera_b_id='camB', camera_b_user=self.b,
        )
        self.online = {'camA': True, 'camB': False}
        self.started = []
        self.manager = SimpleNamespace(
            get_camera=lambda cid: {'online': self.online.get(cid, False), 'active': True},
            in_preview=lambda cid: False,
            match_preview=False,
            match_id='m1',
            start_match=lambda a, b, preview=False: self.started.append((a, b)),
            start_recording=lambda cams, name='': {'id': 'rec9'},
        )
        for target in ('apps.games.services.get_field_manager', 'apps.field.views.get_field_manager'):
            p = mock.patch(target, return_value=self.manager)
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.dev)
        self.url = f'/api/dev/games/{self.game.id}/start/'

    def test_blocked_while_a_phone_is_offline(self):
        detail = self.client.get(f'/api/dev/games/{self.game.id}/').json()
        self.assertEqual(detail['start_blockers'], ["Ben's phone (End B) is offline."])
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Ben's phone (End B) is offline.", resp.json()['error'])
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, 'scheduled')
        self.assertEqual(self.started, [])

    def test_missing_player_is_reported(self):
        Game.objects.filter(pk=self.game.pk).update(camera_b_id='', camera_b_user=None)
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 409)
        self.assertIn('No player has taken End B yet.', resp.json()['error'])

    def test_starts_when_both_online(self):
        self.online['camB'] = True
        detail = self.client.get(f'/api/dev/games/{self.game.id}/').json()
        self.assertEqual(detail['start_blockers'], [])
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['status'], 'live')
        self.assertIsNone(resp.json()['start_blockers'])
        self.assertEqual(self.started, [('camA', 'camB')])
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.recording_id, self.game.match_id), ('live', 'rec9', 'm1'))

    def test_players_cannot_use_dev_start(self):
        self.online['camB'] = True
        player = APIClient()
        player.force_authenticate(self.a)
        self.assertEqual(player.post(self.url).status_code, 403)


class FakeManager:
    """Just enough of the field manager to model one match and one recording at a time."""

    def __init__(self):
        self.recording = None
        self.match_id = None
        self.match_preview = False
        self.n = 0
        self.matches = []
        self.registry = SimpleNamespace(get=lambda cid: {'token': f'tok-{cid}'})

    def get_camera(self, cid):
        return {'online': True, 'active': True}

    def in_preview(self, cid):
        return False

    def start_match(self, a, b, preview=False):
        self.n += 1
        self.match_id = f'm{self.n}'
        self.matches.append((a, b))

    def stop_match(self):
        self.match_id = None

    def start_recording(self, cams, name=''):
        if self.recording is not None:
            raise ValueError('A recording is already in progress.')
        self.n += 1
        self.recording = SimpleNamespace(id=f'rec{self.n}', paused=False)
        return {'id': self.recording.id}

    def pause_recording(self):
        self.recording.paused = True

    def resume_recording(self):
        self.recording.paused = False

    def stop_recording(self):
        self.recording = None


class DevRecordingTests(TestCase):
    def setUp(self):
        from apps.connections.models import Connection

        User = get_user_model()
        self.dev = User.objects.create_user(email='dev@example.com', password='x', name='Dev', role='developer')
        self.a = User.objects.create_user(email='a@example.com', password='x', name='Ana')
        self.b = User.objects.create_user(email='b@example.com', password='x', name='Ben')
        self.conn = Connection.objects.create(user_a=self.a, user_b=self.b)
        self.manager = FakeManager()
        for target in ('apps.games.services.get_field_manager', 'apps.field.views.get_field_manager'):
            p = mock.patch(target, return_value=self.manager)
            p.start()
            self.addCleanup(p.stop)
        self.dev_client = APIClient()
        self.dev_client.force_authenticate(self.dev)
        self.player = APIClient()
        self.player.force_authenticate(self.a)

    def make_game(self, dev_mode, title='Session'):
        return Game.objects.create(
            connection=self.conn, created_by=self.a, scheduled_at='2026-01-01T10:00Z', status='scheduled',
            title=title, dev_mode=dev_mode,
            camera_a_id='camA', camera_a_user=self.a, camera_b_id='camB', camera_b_user=self.b,
        )

    def record(self, game, action):
        return self.dev_client.post(f'/api/dev/games/{game.id}/record/', {'action': action}, format='json')

    def test_players_can_schedule_a_dev_mode_game(self):
        resp = self.player.post('/api/games/', {
            'connection_id': self.conn.id, 'scheduled_at': '2099-01-01T10:00Z', 'dev_mode': True,
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertTrue(resp.json()['dev_mode'])
        self.assertTrue(Game.objects.get(id=resp.json()['id']).dev_mode)

    def test_dev_mode_game_goes_live_without_recording_then_dev_controls_it(self):
        game = self.make_game(dev_mode=True)
        resp = self.player.post(f'/api/games/{game.id}/start/')  # phones auto-start as usual
        self.assertEqual(resp.json()['status'], 'live')
        self.assertEqual(resp.json()['recording_state'], 'off')
        self.assertIsNone(self.manager.recording)

        self.assertEqual(self.record(game, 'pause').status_code, 400)
        resp = self.record(game, 'start')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['recording_state'], 'recording')
        self.assertEqual(self.record(game, 'start').status_code, 400)

        self.assertEqual(self.record(game, 'pause').json()['recording_state'], 'paused')
        self.assertTrue(self.manager.recording.paused)
        self.assertEqual(self.player.get(f'/api/games/{game.id}/').json()['recording_state'], 'paused')
        self.assertEqual(self.record(game, 'resume').json()['recording_state'], 'recording')
        self.assertEqual(self.record(game, 'bogus').status_code, 400)

    def test_normal_game_still_records_on_start(self):
        game = self.make_game(dev_mode=False)
        self.player.post(f'/api/games/{game.id}/start/')
        game.refresh_from_db()
        self.assertTrue(game.recording_id)
        self.assertEqual(self.record(game, 'pause').json()['recording_state'], 'paused')

    def test_next_game_closes_recording_and_starts_new_game_on_same_cameras(self):
        game = self.make_game(dev_mode=True, title='Session')
        self.player.post(f'/api/games/{game.id}/start/')
        self.record(game, 'start')
        first_rec = Game.objects.get(pk=game.pk).recording_id

        resp = self.dev_client.post(f'/api/dev/games/{game.id}/next/')
        self.assertEqual(resp.status_code, 201, resp.content)
        nxt = resp.json()
        self.assertEqual((nxt['status'], nxt['title'], nxt['recording_state']), ('live', 'Session #2', 'off'))
        self.assertTrue(nxt['dev_mode'])

        game.refresh_from_db()
        self.assertEqual(game.status, 'completed')
        self.assertEqual(game.recording_id, first_rec)
        self.assertEqual(game.next_game_id, nxt['id'])
        self.assertIsNone(self.manager.recording)  # first recording was closed
        self.assertEqual(self.manager.matches, [('camA', 'camB'), ('camA', 'camB')])

        # Phones on the old page learn where to go; their camera token is unchanged.
        old_view = self.player.get(f'/api/games/{game.id}/').json()
        self.assertEqual(old_view['next_game_id'], nxt['id'])
        new_view = self.player.get(f'/api/games/{nxt["id"]}/').json()
        self.assertEqual(new_view['my_camera']['id'], old_view['my_camera']['id'])

        # The next game records independently into its own file.
        self.assertEqual(self.record(Game.objects.get(id=nxt['id']), 'start').json()['recording_state'], 'recording')
        third = self.dev_client.post(f'/api/dev/games/{nxt["id"]}/next/').json()
        self.assertEqual(third['title'], 'Session #3')

    def test_cameras_cannot_be_released_after_the_game(self):
        game = self.make_game(dev_mode=True)
        self.player.post(f'/api/games/{game.id}/start/')
        self.dev_client.post(f'/api/dev/games/{game.id}/next/')
        resp = self.player.delete(f'/api/games/{game.id}/camera/')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Game.objects.get(pk=game.pk).camera_a_id, 'camA')

    def test_players_cannot_control_recording(self):
        game = self.make_game(dev_mode=True)
        self.player.post(f'/api/games/{game.id}/start/')
        self.assertEqual(self.player.post(f'/api/dev/games/{game.id}/record/', {'action': 'start'}, format='json').status_code, 403)
        self.assertEqual(self.player.post(f'/api/dev/games/{game.id}/next/').status_code, 403)


class GameInviteTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(email='alice@example.com', password='x')
        self.bob = User.objects.create_user(email='bob@example.com', password='x')
        self.connection = Connection.objects.create(user_a=self.alice, user_b=self.bob)

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def invite(self, by=None):
        when = (timezone.now() + timedelta(hours=1)).isoformat()
        res = self.client_for(by or self.alice).post(
            '/api/games/', {'connection_id': self.connection.id, 'scheduled_at': when}, format='json'
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def test_new_game_is_pending_and_awaits_partner(self):
        data = self.invite()
        self.assertEqual(data['status'], 'pending')
        self.assertFalse(data['awaiting_me'])
        self.assertEqual(data['proposed_by']['email'], 'alice@example.com')
        bob_view = self.client_for(self.bob).get(f"/api/games/{data['id']}/").data
        self.assertTrue(bob_view['awaiting_me'])

    def test_partner_accepts(self):
        gid = self.invite()['id']
        res = self.client_for(self.bob).post(f'/api/games/{gid}/accept/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'scheduled')
        self.assertFalse(res.data['awaiting_me'])

    def test_proposer_cannot_accept_own_invite(self):
        gid = self.invite()['id']
        res = self.client_for(self.alice).post(f'/api/games/{gid}/accept/')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(Game.objects.get(id=gid).status, 'pending')

    def test_partner_declines(self):
        gid = self.invite()['id']
        res = self.client_for(self.bob).post(f'/api/games/{gid}/decline/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'declined')
        # A declined invite cannot then be accepted.
        res = self.client_for(self.bob).post(f'/api/games/{gid}/accept/')
        self.assertEqual(res.status_code, 409)

    def test_proposer_can_withdraw_invite(self):
        gid = self.invite()['id']
        res = self.client_for(self.alice).delete(f'/api/games/{gid}/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'cancelled')

    def test_pending_game_cannot_start(self):
        gid = self.invite()['id']
        Game.objects.filter(id=gid).update(camera_a_id='cam1', camera_b_id='cam2')
        with mock.patch('apps.games.services.require_manager') as manager:
            res = self.client_for(self.alice).post(f'/api/games/{gid}/start/')
        self.assertEqual(res.status_code, 409)
        manager.assert_not_called()

    def test_reschedule_needs_fresh_acceptance_from_other_player(self):
        gid = self.invite()['id']
        self.client_for(self.bob).post(f'/api/games/{gid}/accept/')
        later = (timezone.now() + timedelta(days=1)).isoformat()
        res = self.client_for(self.bob).patch(f'/api/games/{gid}/', {'scheduled_at': later}, format='json')
        self.assertEqual(res.data['status'], 'pending')
        self.assertEqual(res.data['proposed_by']['email'], 'bob@example.com')
        res = self.client_for(self.alice).post(f'/api/games/{gid}/accept/')
        self.assertEqual(res.data['status'], 'scheduled')

    def test_title_change_keeps_acceptance(self):
        gid = self.invite()['id']
        self.client_for(self.bob).post(f'/api/games/{gid}/accept/')
        res = self.client_for(self.alice).patch(f'/api/games/{gid}/', {'title': 'Friendly'}, format='json')
        self.assertEqual(res.data['status'], 'scheduled')


class DatasetExportApiTests(TestCase):
    """Data prep: batch analysis and labelling exports across games."""

    def setUp(self):
        DevGameApiTests.setUp(self)
        self.game.segments = [{'id': 'r1', 'end': 'end_a', 'label': 'Rally 1', 'start_s': 0.5, 'end_s': 1.0}]
        self.game.save()
        p = mock.patch(
            'apps.games.datasets.threading.Thread',
            new=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)),
        )
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def clips(self, *segment_ids):
        return [{'game_id': self.game.id, 'end': 'end_a', 'segment_id': s} for s in segment_ids]

    def test_players_cannot_use_data_prep(self):
        c = APIClient()
        c.force_authenticate(self.game.created_by)
        self.assertEqual(c.get('/api/dev/datasets/').status_code, 403)

    def test_export_builds_zip_with_clips_frames_and_labels(self):
        with mock.patch('src.detect.detector.HybridTennisDetector') as det:
            det.return_value.detect.return_value = SimpleNamespace(balls=[], players=[], rackets=[])
            resp = self.client.post(
                '/api/dev/datasets/',
                {'clips': self.clips('r1', None), 'options': {'frames_fps': 10}, 'name': 'Batch 1'},
                format='json',
            )
        self.assertEqual(resp.status_code, 202, resp.content)
        export_id = resp.json()['id']
        resp = self.client.get(f'/api/dev/datasets/{export_id}/')
        body = resp.json()
        self.assertEqual(body['status'], 'done', body)
        self.assertEqual(body['result']['clips'], 2)
        self.assertEqual(body['result']['failed_clips'], 0)
        self.assertEqual(body['result']['frames'], 5 + 20)  # 0.5 s of r1 + 2 s full, at 10 fps

        resp = self.client.get(f'/api/dev/datasets/{export_id}/download/')
        self.assertEqual(resp.status_code, 200)
        z = zipfile.ZipFile(io.BytesIO(b''.join(resp.streaming_content)))
        names = set(z.namelist())
        gid = self.game.id[:8]
        self.assertIn(f'clips/{gid}_end_a_r1/raw.mp4', names)
        self.assertIn(f'clips/{gid}_end_a_full/raw.mp4', names)
        self.assertIn(f'roboflow/images/{gid}_end_a_r1_f000015.jpg', names)
        self.assertIn(f'roboflow/labels/{gid}_end_a_r1_f000015.txt', names)
        self.assertIn('roboflow/data.yaml', names)
        import json

        meta = json.loads(z.read(f'clips/{gid}_end_a_r1/meta.json'))
        self.assertEqual((meta['start_frame'], meta['end_frame']), (15, 30))
        self.assertEqual(meta['players'], ['A', 'B'])
        self.assertEqual(meta['segment_label'], 'Rally 1')

        resp = self.client.delete(f'/api/dev/datasets/{export_id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse((self.data_dir / 'exports' / f'{export_id}.zip').exists())

    def test_export_rejects_bad_selection(self):
        resp = self.client.post('/api/dev/datasets/', {'clips': []}, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/dev/datasets/', {'clips': self.clips('gone')}, format='json')
        self.assertEqual(resp.status_code, 404)

    def test_batch_analyse_runs_full_and_segments_per_game(self):
        with mock.patch('apps.games.services.start_analysis') as start:
            resp = self.client.post('/api/dev/datasets/analyze/', {'clips': self.clips('r1', None)}, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertEqual(resp.json()['started'], [self.game.id])
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs, {'segment_ids': ['r1'], 'full': True})

    def test_orphaned_export_is_marked_failed(self):
        from .models import DatasetExport

        DatasetExport.objects.create(clips=self.clips('r1'), status='running')
        rows = self.client.get('/api/dev/datasets/').json()
        self.assertEqual(rows[0]['status'], 'failed')
        self.assertIn('restarted', rows[0]['error'])


class AnnotationJobTests(TestCase):
    """Annotation jobs: clip/export/upload sources, per-frame labels, homography fit, ZIP export."""

    def setUp(self):
        User = get_user_model()
        self.dev = User.objects.create_user(email='dev2@example.com', password='x', name='Dev', role='developer')
        self.player = User.objects.create_user(email='p@example.com', password='x', name='P')
        a = User.objects.create_user(email='a2@example.com', password='x', name='A')
        conn = Connection.objects.create(user_a=a, user_b=self.player)
        self.game = Game.objects.create(
            connection=conn, created_by=a, scheduled_at='2026-01-01T10:00Z', status='completed',
            camera_a_id='camA', camera_b_id='camB', recording_id='rec1',
            segments=[{'id': 's1', 'end': 'end_a', 'label': 'Rally 1', 'start_s': 0.5, 'end_s': 1.5}],
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        rec = self.data_dir / 'recordings' / 'rec1'
        rec.mkdir(parents=True)
        _write_mp4v(rec / 'camA_raw.mp4', frames=60)
        self.manager = SimpleNamespace(
            data_dir=str(self.data_dir),
            registry=SimpleNamespace(calibration_path=lambda cid: self.data_dir / 'none.json'),
            get_camera=lambda cid: None,
        )
        sync = lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args))  # noqa: E731
        patches = [
            mock.patch('apps.games.services.get_field_manager', return_value=self.manager),
            mock.patch('apps.games.annotations.threading.Thread', new=sync),
            mock.patch('apps.games.annotations.close_old_connections'),
            mock.patch('apps.games.annotations._prelabel', return_value={}),  # no YOLO in tests
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.dev)

    def tearDown(self):
        self.tmp.cleanup()

    def test_players_cannot_use_annotations(self):
        c = APIClient()
        c.force_authenticate(self.player)
        self.assertEqual(c.get('/api/dev/annotations/').status_code, 403)

    def test_segment_job_labels_calibration_and_export(self):
        clip = {'game_id': self.game.id, 'end': 'end_a', 'segment_id': 's1'}
        resp = self.client.post('/api/dev/annotations/', {'clips': [clip], 'options': {'step': 5}}, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        job_id = resp.json()[0]['id']
        job = self.client.get(f'/api/dev/annotations/{job_id}/').json()
        self.assertEqual(job['status'], 'ready', job['error'])
        self.assertEqual(job['frames'], [15, 20, 25, 30, 35, 40])  # 0.5..1.5 s at 30 fps, every 5th
        self.assertEqual(self.client.get(f'/api/dev/annotations/{job_id}/frames/15/').status_code, 200)
        self.assertEqual(self.client.get(f'/api/dev/annotations/{job_id}/frames/16/').status_code, 404)

        frames = {
            '15': {'done': True, 'boxes': [{'id': 1, 'bbox': [10, 20, 60, 120]}, {'id': 2, 'bbox': [200, 5, 230, 60]}]},
            '20': {'done': False, 'boxes': [{'id': 1, 'bbox': [12, 20, 62, 120]}]},
            '99': {'done': True, 'boxes': [{'id': 1, 'bbox': [0, 0, 5, 5]}]},  # not a job frame: ignored
            '25': {'done': True, 'boxes': [{'id': 9, 'bbox': [0, 0, 50, 50]}, {'id': 1, 'bbox': [0, 0, 1, 1]}]},
        }
        resp = self.client.post(f'/api/dev/annotations/{job_id}/labels/', {'frames': frames}, format='json')
        self.assertEqual(resp.json(), {'done': 2, 'frames': 6})

        # A synthetic camera: court metres -> pixels by a known homography.
        from src.calibration.court_geometry import ANCHOR_COORDS_M
        import cv2

        H = np.array([[20.0, 4.0, 50.0], [0.5, 6.0, 10.0], [0.0, 0.01, 1.0]])
        def px(name):
            return cv2.perspectiveTransform(np.array([[ANCHOR_COORDS_M[name]]], dtype=np.float64), H)[0, 0].tolist()
        fit = ['far_left_doubles', 'far_right_doubles', 'near_right_doubles', 'near_left_doubles', 'net_center']
        body = {'anchors_px': {n: px(n) for n in fit}, 'checks_px': {'near_service_center': px('near_service_center')}}
        cal = self.client.post(f'/api/dev/annotations/{job_id}/calibration/', body, format='json').json()
        self.assertTrue(cal['ok'], cal)
        self.assertLess(cal['check_summary']['mean_cm'], 1.0)
        self.assertEqual(cal['leave_one_out_summary']['n'], 5)

        resp = self.client.get(f'/api/dev/annotations/{job_id}/export/')
        self.assertEqual(resp.status_code, 200)
        z = zipfile.ZipFile(io.BytesIO(b''.join(resp.streaming_content)))
        gt = z.read('gt.txt').decode().splitlines()
        self.assertEqual(gt, ['16,1,10.0,20.0,50.0,100.0,1,1,1', '16,2,200.0,5.0,30.0,55.0,1,1,1'])  # frame 25 had no valid box
        self.assertNotIn('frames/000015.jpg', z.namelist())

        listing = self.client.get('/api/dev/annotations/').json()
        self.assertEqual(listing[0]['done_count'], 2)
        self.assertEqual(listing[0]['box_count'], 2)
        self.assertNotIn('labels', listing[0])

    def test_job_per_clip_from_export(self):
        from .models import DatasetExport

        export = DatasetExport.objects.create(name='batch', created_by=self.dev, clips=[
            {'game_id': self.game.id, 'end': 'end_a', 'segment_id': None},
            {'game_id': self.game.id, 'end': 'end_a', 'segment_id': 's1'},
        ])
        resp = self.client.post('/api/dev/annotations/', {'export_id': export.id, 'options': {'step': 10}}, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        jobs = resp.json()
        self.assertEqual(len(jobs), 2)
        self.assertEqual({j['source']['export_id'] for j in jobs}, {export.id})
        self.assertEqual(sorted(j['start_frame'] for j in jobs), [0, 15])

    def test_chunked_upload(self):
        src = self.data_dir / 'recordings' / 'rec1' / 'camA_raw.mp4'
        data = src.read_bytes()
        resp = self.client.post('/api/dev/annotations/uploads/', {'file_name': 'clip.mov', 'size': len(data)}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        uid = resp.json()['upload_id']
        half = len(data) // 2
        url = f'/api/dev/annotations/uploads/{uid}/'
        r = self.client.put(url + '?offset=0', data[:half], content_type='application/octet-stream')
        self.assertEqual(r.json()['received'], half)
        r = self.client.put(url + '?offset=0', data[half:], content_type='application/octet-stream')
        self.assertEqual(r.status_code, 409)  # wrong offset is refused, not appended
        early = self.client.post(url + 'finish/', {}, format='json')
        self.assertEqual(early.status_code, 409)
        r = self.client.put(url + f'?offset={half}', data[half:], content_type='application/octet-stream')
        self.assertEqual(r.json()['received'], len(data))
        r = self.client.post(url + 'finish/', {'name': 'Night', 'start_s': 1.0, 'options': {'step': 3}}, format='json')
        self.assertEqual(r.status_code, 202, r.content)
        job = self.client.get(f'/api/dev/annotations/{r.json()["id"]}/').json()
        self.assertEqual(job['status'], 'ready', job['error'])
        self.assertEqual(job['frames'][0], 30)
        self.assertEqual(job['source']['kind'], 'upload')

        other = get_user_model().objects.create_user(email='d3@example.com', password='x', name='D3', role='developer')
        c = APIClient()
        c.force_authenticate(other)
        self.assertEqual(c.post(url + 'finish/', {}, format='json').status_code, 404)  # uploads are per user

        self.assertEqual(self.client.delete(f'/api/dev/annotations/{job["id"]}/').status_code, 204)
        self.assertFalse((self.data_dir / 'annotations' / 'uploads' / f'{uid}.mov').exists())  # upload removed with its job

    def test_bad_upload_type(self):
        resp = self.client.post('/api/dev/annotations/uploads/', {'file_name': 'x.exe', 'size': 10}, format='json')
        self.assertEqual(resp.status_code, 400)


class DatasetAnalysisApiTests(TestCase):
    """Post-analysis: re-run movement and stroke analysis on an export with new settings."""

    def setUp(self):
        DevGameApiTests.setUp(self)
        p = mock.patch(
            'apps.games.dataset_analysis.threading.Thread',
            new=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)),
        )
        p.start()
        self.addCleanup(p.stop)
        self.export = self._export_with_run()

    def tearDown(self):
        self.tmp.cleanup()

    def _export_with_run(self):
        import json

        from src.analysis_export import add_run

        from .models import DatasetExport

        run = Path(self.tmp.name) / 'run'
        run.mkdir()
        (run / 'summary.json').write_text(json.dumps({'fps': 30.0}))
        rows = ['frame_idx,t_s,p1_x_m,p1_y_m,p2_x_m,p2_y_m']
        for i in range(90):  # P1 runs at 3 m/s (10.8 km/h) along the baseline
            rows.append(f'{i},{i / 30:.4f},{1 + 0.1 * i:.4f},23.0,,')
        (run / 'tracks.csv').write_text('\n'.join(rows) + '\n')
        export = DatasetExport.objects.create(name='E1', clips=[], status='done')
        out = self.data_dir / 'exports' / f'{export.id}.zip'
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, 'w') as zf:
            add_run(zf, run, 'clips/c1/analysis', {'label': 'Clip 1'})
        return export

    def test_players_cannot_use_post_analysis(self):
        c = APIClient()
        c.force_authenticate(self.game.created_by)
        self.assertEqual(c.get('/api/dev/dataset-analyses/').status_code, 403)

    def test_runs_and_reanalysis_with_new_settings(self):
        runs = self.client.get(f'/api/dev/datasets/{self.export.id}/runs/').json()
        self.assertEqual([r['run_id'] for r in runs], ['c1'])
        self.assertTrue(runs[0]['has_tracks'])
        self.assertFalse(runs[0]['has_keypoints'])

        resp = self.client.post('/api/dev/dataset-analyses/', {
            'export_id': self.export.id, 'run_ids': ['c1'], 'name': 'Sprint 10',
            'settings': {'movement': {'sprint_kmh': 10}},
        }, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        aid = resp.json()['id']
        body = self.client.get(f'/api/dev/dataset-analyses/{aid}/').json()
        self.assertEqual(body['status'], 'done', body)
        rows = {r['metric']: r for r in body['result']['runs'][0]['comparison'] if r['player'] == '1'}
        self.assertEqual(rows['sprint_count']['default'], 0)
        self.assertEqual(rows['sprint_count']['new'], 1)
        self.assertEqual(body['result']['changed'], {'movement': {'sprint_kmh': 10.0}})

        listed = self.client.get(f'/api/dev/dataset-analyses/?export={self.export.id}').json()
        self.assertEqual([a['id'] for a in listed], [aid])
        self.assertNotIn('result', listed[0])
        self.assertEqual(self.client.get(f'/api/dev/dataset-analyses/{aid}/download/').status_code, 200)
        self.assertEqual(self.client.delete(f'/api/dev/dataset-analyses/{aid}/').status_code, 204)

    def test_rejects_bad_input(self):
        url = '/api/dev/dataset-analyses/'
        self.assertEqual(self.client.post(url, {'export_id': 'nope'}, format='json').status_code, 404)
        r = self.client.post(url, {'export_id': self.export.id, 'settings': {'movement': {'sprint_kmh': 999}}}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.client.post(url, {'export_id': self.export.id, 'run_ids': ['missing']}, format='json')
        self.assertEqual(r.status_code, 400)


class ExportChecklistTests(TestCase):
    """Export pipeline: per-clip checklist, stroke labels, labels in the ZIP, re-export as a new version."""

    def setUp(self):
        DatasetExportApiTests.setUp(self)
        self.gid = self.game.id[:8]

    def tearDown(self):
        self.tmp.cleanup()

    def _export(self, name='Batch 1'):
        with mock.patch('src.detect.detector.HybridTennisDetector') as det:
            det.return_value.detect.return_value = SimpleNamespace(balls=[], players=[], rackets=[])
            resp = self.client.post('/api/dev/datasets/', {
                'clips': [{'game_id': self.game.id, 'end': 'end_a', 'segment_id': 'r1'}],
                'options': {'frames_fps': 0, 'raw': False, 'overlay': False}, 'name': name,
            }, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        return resp.json()['id']

    def _job(self, done_frames=0, frames=4):
        from .models import AnnotationJob

        fr = list(range(15, 15 + 2 * frames, 2))
        labels = {str(f): {'boxes': [{'id': 1, 'bbox': [10, 10, 40, 90]}], 'done': True} for f in fr[:done_frames]}
        return AnnotationJob.objects.create(
            name='r1', source={'kind': 'clip', 'game_id': self.game.id, 'end': 'end_a', 'segment_id': 'r1'},
            video_path='/x.mp4', start_frame=15, end_frame=30, status='ready', fps=30.0, frames=fr, labels=labels,
        )

    def test_checklist_reports_missing_steps(self):
        eid = self._export()
        body = self.client.get(f'/api/dev/datasets/{eid}/checklist/').json()
        clip = body['clips'][0]
        self.assertEqual(clip['clip_id'], f'{self.gid}_end_a_r1')
        self.assertEqual(clip['steps']['analysed']['state'], 'missing')
        self.assertEqual(clip['steps']['boxes']['state'], 'missing')
        self.assertEqual(clip['steps']['strokes']['state'], 'missing')
        self.assertEqual(body['counts']['boxes']['missing'], 1)
        self.assertFalse(body['needs_reexport'])

    def test_labels_strokes_then_reexport_as_v2(self):
        eid = self._export()
        job = self._job(done_frames=2)
        bad = self.client.put(f'/api/dev/annotations/{job.id}/strokes/',
                              {'items': [{'frame': 999, 'player': 1, 'type': 'forehand'}]}, format='json')
        self.assertEqual(bad.status_code, 400)
        ok = self.client.put(f'/api/dev/annotations/{job.id}/strokes/', {
            'items': [{'frame': 20, 'player': 1, 'type': 'backhand'}, {'frame': 17, 'player': 2, 'type': 'forehand'}],
            'done': True,
        }, format='json')
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual([i['frame'] for i in ok.json()['items']], [17, 20])

        body = self.client.get(f'/api/dev/datasets/{eid}/checklist/').json()
        clip = body['clips'][0]
        self.assertEqual(clip['steps']['boxes']['state'], 'partial')
        self.assertEqual(clip['steps']['strokes']['state'], 'done')
        self.assertEqual(clip['stale'], ['boxes', 'strokes'])
        self.assertTrue(body['needs_reexport'])

        resp = self.client.post(f'/api/dev/datasets/{eid}/reexport/')
        self.assertEqual(resp.status_code, 202, resp.content)
        v2 = resp.json()
        self.assertEqual((v2['version'], v2['parent'], v2['name']), (2, eid, 'Batch 1 v2'))

        resp = self.client.get(f'/api/dev/datasets/{v2["id"]}/download/')
        z = zipfile.ZipFile(io.BytesIO(b''.join(resp.streaming_content)))
        import json

        pre = f'clips/{self.gid}_end_a_r1'
        self.assertEqual(json.loads(z.read(f'{pre}/labels/strokes.json'))['strokes'][0]['type'], 'forehand')
        self.assertEqual(len(z.read(f'{pre}/labels/gt.txt').decode().strip().splitlines()), 2)
        self.assertEqual(json.loads(z.read(f'{pre}/meta.json'))['gt_strokes'], 2)

        body = self.client.get(f'/api/dev/datasets/{v2["id"]}/checklist/').json()
        self.assertEqual(body['clips'][0]['stale'], [])
        self.assertEqual([v['version'] for v in body['versions']], [1, 2])
        self.assertFalse(body['needs_reexport'])

        v3 = self.client.post(f'/api/dev/datasets/{v2["id"]}/reexport/').json()
        self.assertEqual((v3['version'], v3['parent']), (3, eid))

    def test_annotate_only_some_export_clips(self):
        eid = self._export()
        with mock.patch('apps.games.annotations._start'):
            resp = self.client.post('/api/dev/annotations/', {
                'export_id': eid, 'clips': [{'game_id': self.game.id, 'end': 'end_a', 'segment_id': 'r1'}],
            }, format='json')
            self.assertEqual(resp.status_code, 202, resp.content)
            self.assertEqual(len(resp.json()), 1)
            resp = self.client.post('/api/dev/annotations/', {
                'export_id': eid, 'clips': [{'game_id': self.game.id, 'end': 'end_b', 'segment_id': None}],
            }, format='json')
            self.assertEqual(resp.status_code, 400)
