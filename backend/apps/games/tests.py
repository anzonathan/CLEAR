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

    def test_progress_and_cancel_keep_finished_runs(self):
        segs = [
            {'id': 'r1', 'end': 'end_a', 'label': 'Rally 1', 'start_s': 0.5, 'end_s': 1.0},
            {'id': 'r2', 'end': 'end_a', 'label': 'Rally 2', 'start_s': 1.0, 'end_s': 1.9},
        ]
        self.client.put(self.url('segments/'), {'segments': segs}, format='json')
        seen = []
        real_finish = services._Job.finish_run

        def finish_then_cancel(job):
            real_finish(job)
            seen.append(self.client.get(self.url()).json()['analysis_progress'])
            # Cancel through the API while the job is live, as the button does.
            resp = self.client.post(self.url('cancel-analysis/'))
            self.assertEqual(resp.json()['cancelling'], True)

        with mock.patch.object(services._Job, 'finish_run', finish_then_cancel):
            self.client.post(self.url('analyze/'), {'segment_ids': ['r1', 'r2']}, format='json')
        prog = seen[0]
        self.assertEqual([r['key'] for r in prog['runs']], ['r1', 'r2'])
        self.assertEqual((prog['run_index'], prog['frames_done'], prog['frames_total']), (0, 15, 42))
        self.game.refresh_from_db()
        self.assertEqual(self.game.analysis_status, 'done')
        self.assertEqual(list(self.game.analysis['segments']), ['r1'])  # r2 was cut short and dropped
        self.assertIn('cancelled_at', self.game.analysis)
        self.assertIsNone(self.client.get(self.url()).json()['analysis_progress'])
        self.assertEqual(self.client.post(self.url('cancel-analysis/')).status_code, 409)

    def test_stale_running_analysis_can_be_reset(self):
        Game.objects.filter(id=self.game.id).update(analysis_status='running')  # e.g. server restarted mid-run
        self.assertEqual(self.client.get(self.url()).json()['analysis_progress'], {'stale': True})
        resp = self.client.post(self.url('cancel-analysis/'))
        self.assertEqual(resp.json()['reset'], True)
        self.game.refresh_from_db()
        self.assertEqual(self.game.analysis_status, 'none')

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

    def test_library_stages_cover_every_recorded_clip(self):
        self._job(done_frames=4, frames=4)  # boxes done for segment r1, no strokes yet
        body = self.client.get('/api/dev/datasets/stages/').json()
        rows = {r['key']: r for r in body['clips']}
        full, seg = rows[f'{self.game.id}|end_a|'], rows[f'{self.game.id}|end_a|r1']
        self.assertEqual(len(rows), 2)  # End B has no recording file
        self.assertEqual((full['kind'], full['source'], full['segments_on_end']), ('full', 'live', 1))
        self.assertEqual((seg['kind'], seg['duration_s'], seg['start_s']), ('segment', 0.5, 0.5))
        self.assertEqual(seg['steps']['boxes']['state'], 'done')
        self.assertEqual(seg['steps']['strokes']['state'], 'missing')
        self.assertEqual(full['steps']['boxes']['state'], 'missing')
        self.assertEqual(seg['steps']['analysed']['state'], 'missing')
        self.assertFalse(seg['ready'])
        self.assertEqual(body['counts']['boxes']['done'], 1)
        self.assertNotIn('updated', seg['steps']['boxes'])
        c = APIClient()
        c.force_authenticate(self.game.created_by)
        self.assertEqual(c.get('/api/dev/datasets/stages/').status_code, 403)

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


class ReplayStatsTests(TestCase):
    """Replay data and per-person stats with an end change mid-run."""

    def setUp(self):
        import json

        User = get_user_model()
        self.a = User.objects.create_user(email='ra@example.com', password='x', name='Alice')
        self.b = User.objects.create_user(email='rb@example.com', password='x', name='Bob')
        self.stranger = User.objects.create_user(email='rc@example.com', password='x', name='Carol')
        self.dev = User.objects.create_user(email='rd@example.com', password='x', name='Dev', role='developer')
        conn = Connection.objects.create(user_a=self.a, user_b=self.b)
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        run_dir = self.data_dir / 'analysis' / 'G1' / 'camA'
        run_dir.mkdir(parents=True)
        rows = ['frame_idx,t_s,ball_state,ball_u,ball_v,ball_x_m,ball_y_m,ball_speed_kmh,ball_conf,'
                'p1_u,p1_v,p1_x_m,p1_y_m,p1_speed_kmh,p1_conf,p2_u,p2_v,p2_x_m,p2_y_m,p2_speed_kmh,p2_conf']
        for f in range(40):
            # P1 (near half) walks 0.1 m per frame at 10 fps = 3.6 km/h; P2 (far half) stands still.
            rows.append(f'{f},{f / 10},tracked,1,1,5.0,{10 + f * 0.1:.2f},50,0.9,1,1,{1 + f * 0.1:.2f},20,0,0.9,1,1,5,3,0,0.9')
        (run_dir / 'tracks.csv').write_text('\n'.join(rows) + '\n')
        (run_dir / 'bounces.json').write_text(json.dumps([
            {'frame_idx': 5, 'x_m': 5, 'y_m': 4, 'call': 'IN', 'is_in': True, 'signed_margin_cm': 50, 'in_doubt_zone': False, 'speed_kmh': 80, 'court_half': 'far'},
            {'frame_idx': 25, 'x_m': 5, 'y_m': -1, 'call': 'OUT', 'is_in': False, 'signed_margin_cm': -30, 'in_doubt_zone': False, 'speed_kmh': 90, 'court_half': 'far'},
            {'frame_idx': 30, 'x_m': 5, 'y_m': 20, 'call': 'IN', 'is_in': True, 'signed_margin_cm': 4, 'in_doubt_zone': True, 'speed_kmh': 100, 'court_half': 'near'},
        ]))
        (run_dir / 'strokes.json').write_text(json.dumps([
            {'player_id': 1, 'frame': 4, 'stroke': 'forehand', 'two_handed': False, 'court_xy_m': [1.4, 20], 'confidence': 0.8},
            {'player_id': 1, 'frame': 24, 'stroke': 'backhand', 'two_handed': True, 'court_xy_m': [3.4, 20], 'confidence': 0.7},
        ]))
        (run_dir / 'summary.json').write_text(json.dumps({
            'fps': 10.0, 'court_mode': 'singles',
            'score': {'events': [{'point_number': 1, 'winner_id': 2, 'reason': 'Ball OUT on far court', 'score_after': '0-15', 'frame_idx': 26}]},
        }))
        self.game = Game.objects.create(
            id='G1', connection=conn, created_by=self.a, scheduled_at='2026-01-01T10:00Z', status='completed',
            camera_a_id='camA', camera_b_id='camB', recording_id='rec1', analysis_status='done',
            analysis={'cameras': {'end_a': {'camera_id': 'camA', 'fps': 10.0, 'calibrated': True,
                                            'ball_tracking': {'coverage_pct': 90.0}}}},
        )
        self.manager = SimpleNamespace(data_dir=str(self.data_dir), get_camera=lambda cid: None)
        for target in ('apps.games.services.get_field_manager', 'apps.games.views.get_field_manager'):
            p = mock.patch(target, return_value=self.manager)
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.a)

    def tearDown(self):
        self.tmp.cleanup()

    def test_replay_data(self):
        resp = self.client.get('/api/games/G1/replay/')
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual([r['key'] for r in body['runs']], ['end_a'])
        self.assertFalse(body['runs'][0]['assigned'])
        self.assertIsNone(body['stats'])
        self.assertEqual({p['name'] for p in body['players']}, {'Alice', 'Bob'})

        data = self.client.get('/api/games/G1/replay/end_a/').json()
        self.assertEqual(data['fps'], 10.0)
        self.assertEqual(len(data['tracks']['frame']), 40)
        self.assertEqual(data['tracks']['p1x'][10], 2.0)
        self.assertEqual([b['call'] for b in data['bounces']], ['IN', 'OUT', 'IN'])
        self.assertEqual(data['strokes'][0]['stroke'], 'forehand')
        self.assertEqual(data['points'][0]['winner_slot'], 2)
        self.assertEqual(self.client.get('/api/games/G1/replay/end_b/').status_code, 404)

    def test_stats_follow_the_person_across_an_end_change(self):
        a, b = str(self.a.id), str(self.b.id)
        spans = [{'from_frame': 0, 'p1': a, 'p2': b}, {'from_frame': 20, 'p1': b, 'p2': a}]
        resp = self.client.post('/api/games/G1/replay/end_a/players/', {'spans': spans}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        stats = resp.json()['stats']
        self.assertEqual(stats['end'], 'end_a')
        alice, bob = stats['players'][a], stats['players'][b]
        # Alice hit from the near half before the change (frame 5, IN) and from the far half after it (frame 30, IN).
        self.assertEqual((alice['shots']['in'], alice['shots']['out']), (2, 0))
        self.assertEqual(alice['shots']['close_calls'], 1)
        self.assertEqual(alice['shots']['max_speed_kmh'], 100)
        self.assertEqual((bob['shots']['in'], bob['shots']['out']), (0, 1))
        self.assertEqual(alice['strokes']['forehand'], 1)
        self.assertEqual(bob['strokes']['backhand'], 1)
        self.assertEqual(bob['strokes']['two_handed_backhand'], 1)
        self.assertEqual(alice['points'], {'won': 1, 'played': 1})
        # Each walked for 20 of the 40 frames (2 s at 3.6 km/h, about 2 m) and stood for the other 20.
        self.assertAlmostEqual(alice['movement']['smoothed_distance_m'], 1.9, delta=0.3)
        self.assertAlmostEqual(bob['movement']['smoothed_distance_m'], 1.9, delta=0.3)
        self.assertEqual(alice['tracked_s'], 4.0)

        mine = self.client.get('/api/games/my-stats/').json()
        self.assertEqual(mine['totals']['games'], 1)
        self.assertEqual(mine['totals']['in'], 2)
        self.assertEqual(mine['games'][0]['opponent'], 'Bob')

        self.assertEqual(self.client.delete('/api/games/G1/replay/end_a/players/').status_code, 200)
        self.game.refresh_from_db()
        self.assertIsNone(self.game.player_stats)

    def test_serves_in_replay_and_stats(self):
        import json

        run_dir = self.data_dir / 'analysis' / 'G1' / 'camA'
        (run_dir / 'serves.json').write_text(json.dumps({'serves': [
            # slot 1 at frame 2 is Alice (before the change), slot 1 at frame 25 is Bob
            {'frame': 2, 'slot': 1, 'serve_number': 1, 'side': 'deuce', 'status': 'fault', 'bounce_frame': 5,
             'bounce_xy_m': [8.0, 9.0], 'since_point_end_s': None},
            {'frame': 8, 'slot': 1, 'serve_number': 2, 'side': 'deuce', 'status': 'in', 'speed_kmh': 140.0,
             'since_first_serve_s': 0.6},
            {'frame': 25, 'slot': 1, 'serve_number': 1, 'side': 'ad', 'status': 'in', 'since_point_end_s': 30.0,
             'over_shot_clock': True},
        ]}))
        data = self.client.get('/api/games/G1/replay/end_a/').json()
        self.assertEqual([s['status'] for s in data['serves']], ['fault', 'in', 'in'])
        a, b = str(self.a.id), str(self.b.id)
        spans = [{'from_frame': 0, 'p1': a, 'p2': b}, {'from_frame': 20, 'p1': b, 'p2': a}]
        stats = self.client.post('/api/games/G1/replay/end_a/players/', {'spans': spans}, format='json').json()['stats']
        sa, sb = stats['players'][a]['serve'], stats['players'][b]['serve']
        self.assertEqual((sa['first'], sa['first_in'], sa['second'], sa['second_in']), (1, 0, 1, 1))
        self.assertEqual(sa['fastest_in_kmh'], 140.0)
        self.assertEqual((sb['first_in_pct'], sb['ad'], sb['over_shot_clock'], sb['avg_between_points_s']), (100.0, 1, 1, 30.0))

    def test_assignment_validation(self):
        a = str(self.a.id)
        bad = [{'from_frame': 0, 'p1': a, 'p2': a}]
        self.assertEqual(self.client.post('/api/games/G1/replay/end_a/players/', {'spans': bad}, format='json').status_code, 400)
        other = [{'from_frame': 0, 'p1': a, 'p2': str(self.stranger.id)}]
        self.assertEqual(self.client.post('/api/games/G1/replay/end_a/players/', {'spans': other}, format='json').status_code, 400)

    def test_access(self):
        c = APIClient()
        c.force_authenticate(self.stranger)
        self.assertEqual(c.get('/api/games/G1/replay/').status_code, 404)
        c.force_authenticate(self.dev)
        self.assertEqual(c.get('/api/dev/games/G1/replay/end_a/').status_code, 200)
        b = str(self.b.id)
        resp = c.post('/api/dev/games/G1/replay/end_a/players/', {'spans': [{'from_frame': 0, 'p1': b, 'p2': str(self.a.id)}]}, format='json')
        self.assertEqual(resp.status_code, 200)


class ExportShareLinkTests(TestCase):
    """No-login download links for finished dataset exports."""

    def setUp(self):
        from .models import DatasetExport

        User = get_user_model()
        self.dev = User.objects.create_user(email='sl-dev@example.com', password='x', name='Dev', role='developer')
        self.player = User.objects.create_user(email='sl-p@example.com', password='x', name='P')
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.export = DatasetExport.objects.create(name='batch 1', created_by=self.dev, clips=[], status='done')
        (self.data_dir / 'exports').mkdir()
        self.zip_bytes = b'PK' + bytes(range(256)) * 40
        (self.data_dir / 'exports' / f'{self.export.id}.zip').write_bytes(self.zip_bytes)
        p = mock.patch('apps.games.services.get_field_manager', return_value=SimpleNamespace(data_dir=str(self.data_dir)))
        p.start()
        self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.dev)

    def tearDown(self):
        self.tmp.cleanup()

    def url(self, suffix=''):
        return f'/api/dev/datasets/{self.export.id}/links/{suffix}'

    def test_create_download_revoke(self):
        resp = self.client.post(self.url(), {'expires_days': 3, 'label': 'Colab'}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        link = resp.json()
        self.assertTrue(link['active'])
        self.assertTrue(link['path'].startswith('/api/share/datasets/'))

        anon = APIClient()  # no login, no cookies
        r = anon.get(link['path'])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b''.join(r.streaming_content), self.zip_bytes)
        self.assertIn('attachment;', r['Content-Disposition'])
        r = anon.get(link['path'].rstrip('/'))  # wget users drop the slash
        self.assertEqual(r.status_code, 200)

        r = anon.get(link['path'], HTTP_RANGE='bytes=100-199')  # resumed chunk: not a new download
        self.assertEqual(r.status_code, 206)
        self.assertEqual(b''.join(r.streaming_content), self.zip_bytes[100:200])
        listed = self.client.get(self.url()).json()
        self.assertEqual(listed[0]['download_count'], 2)

        self.assertEqual(self.client.delete(self.url(f"{link['id']}/")).status_code, 200)
        self.assertEqual(anon.get(link['path']).status_code, 404)

    def test_expired_and_unknown(self):
        from django.utils import timezone

        from .models import ExportShareLink

        link = ExportShareLink.objects.create(export=self.export, expires_at=timezone.now() - timedelta(minutes=1))
        anon = APIClient()
        self.assertEqual(anon.get(f'/api/share/datasets/{link.token}/').status_code, 404)
        self.assertEqual(anon.get('/api/share/datasets/' + 'x' * 43 + '/').status_code, 404)

    def test_only_developers_and_finished_exports(self):
        c = APIClient()
        c.force_authenticate(self.player)
        self.assertEqual(c.post(self.url(), {}, format='json').status_code, 403)
        self.assertEqual(self.client.post(self.url(), {'expires_days': 365}, format='json').status_code, 400)
        self.export.status = 'running'
        self.export.save()
        self.assertEqual(self.client.post(self.url(), {}, format='json').status_code, 409)


class TrainingSetAndOverlayTests(TestCase):
    """YOLO ground-truth folder in exports; live overlay switches."""

    def setUp(self):
        ExportChecklistTests.setUp(self)

    def tearDown(self):
        self.tmp.cleanup()

    def test_export_has_yolo_folder_from_labelled_frames(self):
        import cv2

        from . import annotations

        job = ExportChecklistTests._job(self, done_frames=3, frames=4)
        job.width, job.height = 320, 180
        job.labels['19']['boxes'] = []  # a done frame with nobody in it: a negative example
        job.save()
        for f in job.frames:
            p = annotations.frame_path(job, f)
            p.parent.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(p), np.zeros((180, 320, 3), np.uint8))
        eid = ExportChecklistTests._export(self)
        resp = self.client.get(f'/api/dev/datasets/{eid}/')
        self.assertEqual(resp.json()['result']['gt_images'], 3)
        z = zipfile.ZipFile(io.BytesIO(b''.join(self.client.get(f'/api/dev/datasets/{eid}/download/').streaming_content)))
        names = set(z.namelist())
        clip = f'{self.gid}_end_a_r1'
        self.assertIn(f'yolo_gt/images/{clip}_f000015.jpg', names)
        self.assertNotIn(f'yolo_gt/images/{clip}_f000021.jpg', names)  # not marked done
        line = z.read(f'yolo_gt/labels/{clip}_f000015.txt').decode().split()
        self.assertEqual(line[0], '1')  # class 1 = player
        self.assertAlmostEqual(float(line[1]), 25 / 320, places=4)
        self.assertEqual(z.read(f'yolo_gt/labels/{clip}_f000019.txt'), b'')
        self.assertIn('names: [ball, player, racket]', z.read('yolo_gt/data.yaml').decode())
        self.assertIn(clip, z.read('yolo_gt/images.csv').decode())

    def test_overlay_switches(self):
        calls = []

        def update_camera(cid, **changes):
            calls.append((cid, changes))
            return {'id': cid, 'overlays': {'pose': True, 'tracked': True}}

        self.manager.update_camera = update_camera
        resp = self.client.post('/api/field/cameras/cam1/overlays/', {'pose': True}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(calls, [('cam1', {'overlays': {'pose': True}})])
        self.assertEqual(self.client.post('/api/field/cameras/cam1/overlays/', {'nope': True}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/field/cameras/cam1/overlays/', {'pose': 'yes'}, format='json').status_code, 400)


class ApplyCalibrationTests(TestCase):
    """Annotator homography -> a game end's camera calibration (rescaled to the camera's frames)."""

    def setUp(self):
        import json

        from src.calibration.homography import CourtCalibrator

        from .models import AnnotationJob

        User = get_user_model()
        self.dev = User.objects.create_user(email='ac-dev@example.com', password='x', name='Dev', role='developer')
        a = User.objects.create_user(email='ac-a@example.com', password='x', name='A')
        b = User.objects.create_user(email='ac-b@example.com', password='x', name='B')
        conn = Connection.objects.create(user_a=a, user_b=b)
        self.game = Game.objects.create(
            connection=conn, created_by=a, scheduled_at='2026-01-01T10:00Z', status='completed',
            camera_a_id='camA', camera_b_id='camB', recording_id='rec1',
        )
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        rec = self.data_dir / 'recordings' / 'rec1'
        rec.mkdir(parents=True)
        _write_mp4v(rec / 'camA_raw.mp4', frames=10, size=(320, 180))
        data_dir = self.data_dir

        class Manager:
            def __init__(self):
                self.data_dir = str(data_dir)
                self.registry = SimpleNamespace(calibration_path=lambda cid: data_dir / 'cameras' / cid / 'calib.json')

            def save_calibration(self, camera_id, anchors_px, method='manual'):
                cal = CourtCalibrator(anchors_px={k: tuple(v) for k, v in anchors_px.items()})
                cal.method = method
                cal.save(self.registry.calibration_path(camera_id))
                return cal

            def _runtime_for(self, camera_id):
                return None

        self.manager = Manager()
        for target in ('apps.games.services.get_field_manager', 'apps.games.views.get_field_manager'):
            p = mock.patch(target, return_value=self.manager)
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.dev)

        # Points from a known camera, in a 640x360 frame (twice the recording size).
        import cv2
        from src.calibration.court_geometry import ANCHOR_COORDS_M

        H = np.array([[20.0, 4.0, 50.0], [0.5, 6.0, 10.0], [0.0, 0.01, 1.0]])
        names = ['far_left_doubles', 'far_right_doubles', 'near_right_doubles', 'near_left_doubles', 'net_center', 'near_service_center']
        self.big = {n: cv2.perspectiveTransform(np.array([[ANCHOR_COORDS_M[n]]], dtype=np.float64), H)[0, 0].tolist() for n in names}
        self.json = json
        self.AnnotationJob = AnnotationJob

    def tearDown(self):
        self.tmp.cleanup()

    def _job(self, width, height, source, points):
        from src.annotation import fit_calibration

        return self.AnnotationJob.objects.create(
            name='j', created_by=self.dev, source=source, video_path='x', width=width, height=height,
            status='ready', calibration=fit_calibration(points, {}),
        )

    def test_upload_job_is_rescaled_to_the_camera(self):
        job = self._job(640, 360, {'kind': 'upload'}, self.big)
        url = f'/api/dev/annotations/{job.id}/apply-calibration/'
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 400)  # an upload needs a target
        resp = self.client.post(url, {'game_id': self.game.id, 'end': 'end_a'}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body['applied']['scale'], 0.5)
        # Clicks are stored to 0.1 px; on this low-resolution synthetic camera that alone is ~1.5 cm.
        self.assertLess(body['camera_loo_error_cm'], 3.0)
        saved = self.json.loads((self.data_dir / 'cameras' / 'camA' / 'calib.json').read_text())
        self.assertEqual(saved['method'], 'annotator')
        u, v = self.big['far_left_doubles']
        self.assertAlmostEqual(saved['anchors_px']['far_left_doubles'][0], u / 2, places=1)
        self.assertAlmostEqual(saved['anchors_px']['far_left_doubles'][1], v / 2, places=1)
        job.refresh_from_db()
        self.assertEqual(len(job.calibration['applied']), 1)

    def test_clip_job_uses_its_own_game_end(self):
        small = {k: [u / 2, v / 2] for k, (u, v) in self.big.items()}
        job = self._job(320, 180, {'kind': 'clip', 'game_id': self.game.id, 'end': 'end_a', 'segment_id': None}, small)
        resp = self.client.post(f'/api/dev/annotations/{job.id}/apply-calibration/', {}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['applied']['scale'], 1.0)

    def test_shape_mismatch_and_unfitted(self):
        job = self._job(640, 640, {'kind': 'upload'}, self.big)
        resp = self.client.post(f'/api/dev/annotations/{job.id}/apply-calibration/', {'game_id': self.game.id, 'end': 'end_a'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('different shape', resp.json()['error'])
        job = self._job(640, 360, {'kind': 'upload'}, {})
        self.assertEqual(self.client.post(f'/api/dev/annotations/{job.id}/apply-calibration/', {'game_id': self.game.id, 'end': 'end_a'}, format='json').status_code, 400)

    def test_least_squares_fit_and_leave_one_out(self):
        from src.calibration.homography import CourtCalibrator

        exact = CourtCalibrator(anchors_px={k: tuple(v) for k, v in self.big.items()})
        self.assertLess(exact.loo_error_cm, 0.5)
        # One click 6 px off: least squares keeps every point, so the error shows up honestly.
        noisy = dict(self.big)
        noisy['net_center'] = [noisy['net_center'][0] + 6, noisy['net_center'][1]]
        cal = CourtCalibrator(anchors_px={k: tuple(v) for k, v in noisy.items()})
        self.assertGreater(cal.loo_error_cm, exact.loo_error_cm)
        self.assertIsNone(CourtCalibrator(anchors_px={k: tuple(self.big[k]) for k in list(self.big)[:4]}).loo_error_cm)


class UploadGameTests(TestCase):
    """Uploaded recordings become games: same trimming, analysis, calibration and export path."""

    def setUp(self):
        import json

        from src.capture.recorder import get_recording

        User = get_user_model()
        self.dev = User.objects.create_user(email='devup@example.com', password='x', name='Dev', role='developer')
        self.player = User.objects.create_user(email='pup@example.com', password='x', name='P')
        other = User.objects.create_user(email='oup@example.com', password='x', name='O')
        self.conn = Connection.objects.create(user_a=other, user_b=self.player)
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        data_dir = self.data_dir
        self.manager = SimpleNamespace(
            data_dir=str(data_dir),
            registry=SimpleNamespace(calibration_path=lambda cid: data_dir / 'cameras' / cid / 'calib.json'),
            get_camera=lambda cid: None,
            get_recording=lambda rid: get_recording(data_dir, rid),
            save_calibration=lambda *a, **k: None,  # live cameras only: upload cameras never reach it
            _runtime_for=lambda cid: None,
        )
        for target in ('apps.games.services.get_field_manager', 'apps.games.views.get_field_manager',
                       'apps.field.views.get_field_manager'):
            p = mock.patch(target, return_value=self.manager)
            p.start()
            self.addCleanup(p.stop)
        self.client = APIClient()
        self.client.force_authenticate(self.dev)
        self.json = json
        src = self.data_dir / 'src'
        src.mkdir()
        _write_mp4v(src / 'a.mp4', frames=60, size=(320, 180))
        _write_mp4v(src / 'b.mp4', frames=45, size=(320, 180))
        self.files = {'a': src / 'a.mp4', 'b': src / 'b.mp4'}

    def tearDown(self):
        self.tmp.cleanup()

    def _upload(self, key, name):
        data = self.files[key].read_bytes()
        uid = self.client.post('/api/dev/annotations/uploads/', {'file_name': name, 'size': len(data)}, format='json').json()['upload_id']
        r = self.client.put(f'/api/dev/annotations/uploads/{uid}/?offset=0', data, content_type='application/octet-stream')
        self.assertEqual(r.status_code, 200, r.content)
        return uid

    def _game(self):
        a, b = self._upload('a', 'near.mov'), self._upload('b', 'far.mp4')
        resp = self.client.post('/api/dev/games/upload/', {
            'connection_id': self.conn.id, 'title': 'Saturday set',
            'ends': {'end_a': a, 'end_b': b},
            'start_at': {'end_a': '2026-11-04T13:28:20Z', 'end_b': '2026-11-04T13:28:22.5Z'},
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        return resp.json()

    def test_pairs_listing_is_for_developers(self):
        rows = self.client.get('/api/dev/games/pairs/').json()
        self.assertEqual(rows, [{'id': self.conn.id, 'players': ['O', 'P']}])
        c = APIClient()
        c.force_authenticate(self.player)
        self.assertEqual(c.get('/api/dev/games/pairs/').status_code, 403)

    def test_two_files_become_one_game_with_sync(self):
        g = self._game()
        self.assertEqual((g['status'], g['uploaded'], g['recorded'], g['title']), ('completed', True, 2, 'Saturday set'))
        self.assertTrue(g['ends']['end_a']['camera']['uploaded'])
        self.assertFalse(g['ends']['end_a']['camera']['calibrated'])
        self.assertEqual(g['sync'], {'offset_s': 2.5, 'source': 'recorded_at', 'confirmed': False})
        self.assertEqual(g['started_at'][:19], '2026-11-04T13:28:20')
        game = Game.objects.get(id=g['id'])
        files = services.recording_files(game)
        self.assertEqual(len(files), 2)
        self.assertTrue(all(p.exists() and p.name.startswith('up-') for _, p in files))
        self.assertEqual(list((self.data_dir / 'annotations' / 'uploads').glob('*.json')), [])  # uploads consumed

        state = self.client.get(f'/api/dev/games/{g["id"]}/sync/').json()
        self.assertEqual(state['suggested']['offset_s'], 2.5)
        self.assertEqual(state['ends']['end_b']['start_source'], 'manual')
        self.assertEqual(state['ends']['end_a']['frames'], 60)
        resp = self.client.put(f'/api/dev/games/{g["id"]}/sync/', {'offset_s': 2.4}, format='json')
        self.assertEqual(resp.json()['sync']['offset_s'], 2.4)
        self.assertTrue(resp.json()['sync']['confirmed'])
        self.assertEqual(self.client.put(f'/api/dev/games/{g["id"]}/sync/', {'offset_s': 'x'}, format='json').status_code, 400)

        # Trimming is segments, exactly as for live recordings.
        segs = [{'id': 's1', 'end': 'end_b', 'label': 'Rally', 'start_s': 0.5, 'end_s': 1.2}]
        self.assertEqual(self.client.put(f'/api/dev/games/{g["id"]}/segments/', {'segments': segs}, format='json').status_code, 200)

        # Exports carry each run's wall-clock start and the sync offset.
        game.refresh_from_db()
        game.analysis = {'cameras': {'end_a': {'camera_id': game.camera_a_id}},
                         'segments': {'s1': {'end': 'end_b'}}}
        game.save()
        runs = {r['run_id']: r['meta'] for r in services.export_runs(game)}
        self.assertEqual(runs['end_a_full']['video_start_at'][:19], '2026-11-04T13:28:20')
        self.assertEqual(runs['end_b_s1']['video_start_at'], '2026-11-04T13:28:23+00:00')  # 22.5 + segment 0.5 s
        self.assertEqual(runs['end_a_full']['sync_offset_s'], 2.4)

    def test_pending_uploads_resume_and_attach_to_existing_game(self):
        a = self._upload('a', 'near.mov')
        resp = self.client.post('/api/dev/games/upload/', {'connection_id': self.conn.id, 'ends': {'end_a': a}}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        g = resp.json()
        self.assertEqual(g['recorded'], 1)

        # A part-sent file: picking the same file again resumes the same upload.
        data = self.files['b'].read_bytes()
        init = self.client.post('/api/dev/annotations/uploads/', {'file_name': 'far.mp4', 'size': len(data)}, format='json').json()
        self.client.put(f'/api/dev/annotations/uploads/{init["upload_id"]}/?offset=0', data[:1000], content_type='application/octet-stream')
        again = self.client.post('/api/dev/annotations/uploads/', {'file_name': 'far.mp4', 'size': len(data)}, format='json').json()
        self.assertEqual((again['upload_id'], again['received']), (init['upload_id'], 1000))
        pending = self.client.get('/api/dev/games/pending-uploads/').json()
        self.assertEqual([(p['id'], p['complete']) for p in pending], [(init['upload_id'], False)])
        bad = self.client.post(f'/api/dev/games/{g["id"]}/attach-upload/', {'end': 'end_b', 'upload_id': init['upload_id']}, format='json')
        self.assertEqual(bad.status_code, 409)
        r = self.client.put(f'/api/dev/annotations/uploads/{init["upload_id"]}/?offset=1000', data[1000:], content_type='application/octet-stream')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(self.client.get('/api/dev/games/pending-uploads/').json()[0]['complete'])

        # End A is taken; End B takes the file and the game now has both ends.
        taken = self.client.post(f'/api/dev/games/{g["id"]}/attach-upload/', {'end': 'end_a', 'upload_id': init['upload_id']}, format='json')
        self.assertEqual(taken.status_code, 409)
        resp = self.client.post(f'/api/dev/games/{g["id"]}/attach-upload/', {'end': 'end_b', 'upload_id': init['upload_id']}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['recorded'], 2)
        game = Game.objects.get(id=g['id'])
        self.assertTrue(game.camera_b_id.startswith('up-'))
        self.assertEqual(self.client.get('/api/dev/games/pending-uploads/').json(), [])

        # Discard removes a waiting upload and its file.
        c = self._upload('a', 'spare.mp4')
        self.assertEqual(self.client.delete(f'/api/dev/games/pending-uploads/{c}/').status_code, 204)
        self.assertEqual(self.client.get('/api/dev/games/pending-uploads/').json(), [])
        self.assertEqual(self.client.delete(f'/api/dev/games/pending-uploads/{c}/').status_code, 404)

    def test_calibration_from_annotator_lands_on_upload_camera(self):
        g = self._game()
        clip = {'game_id': g['id'], 'end': 'end_a', 'segment_id': None}
        with mock.patch('apps.games.annotations.threading.Thread',
                        new=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args))), \
                mock.patch('apps.games.annotations.close_old_connections'), \
                mock.patch('apps.games.annotations._prelabel', return_value={}):
            resp = self.client.post('/api/dev/annotations/', {'clips': [clip], 'options': {'step': 10}}, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        job_id = resp.json()[0]['id']
        import cv2
        from src.calibration.court_geometry import ANCHOR_COORDS_M

        H = np.array([[10.0, 2.0, 25.0], [0.25, 3.0, 5.0], [0.0, 0.01, 1.0]])
        names = ['far_left_doubles', 'far_right_doubles', 'near_right_doubles', 'near_left_doubles', 'net_center']
        pts = {n: cv2.perspectiveTransform(np.array([[ANCHOR_COORDS_M[n]]], dtype=np.float64), H)[0, 0].tolist() for n in names}
        self.assertTrue(self.client.post(f'/api/dev/annotations/{job_id}/calibration/', {'anchors_px': pts}, format='json').json()['ok'])
        resp = self.client.post(f'/api/dev/annotations/{job_id}/apply-calibration/', {}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        cam = Game.objects.get(id=g['id']).camera_a_id
        self.assertTrue((self.data_dir / 'cameras' / cam / 'calib.json').exists())
        self.assertTrue(self.client.get(f'/api/dev/games/{g["id"]}/').json()['ends']['end_a']['camera']['calibrated'])

    def test_single_file_and_bad_requests(self):
        a = self._upload('a', 'one.mp4')
        bad = self.client.post('/api/dev/games/upload/', {'connection_id': 'nope', 'ends': {'end_a': a}}, format='json')
        self.assertEqual(bad.status_code, 400)
        same = self.client.post('/api/dev/games/upload/', {'connection_id': self.conn.id, 'ends': {'end_a': a, 'end_b': a}}, format='json')
        self.assertEqual(same.status_code, 400)
        resp = self.client.post('/api/dev/games/upload/', {'connection_id': self.conn.id, 'ends': {'end_a': a}}, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        g = resp.json()
        self.assertEqual((g['title'], g['recorded'], g['sync']), ('one', 1, {}))
        self.assertIsNone(g['ends']['end_b']['camera'])
        sug = self.client.get(f'/api/dev/games/{g["id"]}/sync/').json()['suggested']
        self.assertIsNone(sug['offset_s'])
        # The upload is used up: it cannot make a second game.
        again = self.client.post('/api/dev/games/upload/', {'connection_id': self.conn.id, 'ends': {'end_a': a}}, format='json')
        self.assertEqual(again.status_code, 404)

    def test_live_recording_uses_frame_timestamps(self):
        from src.capture.recorder import RecordingSession

        session = RecordingSession('rects', 'live', self.data_dir, fps=10)
        frame = np.zeros((90, 160, 3), dtype=np.uint8)
        for cam, t0 in (('camA', 1_800_000_000.0), ('camB', 1_800_000_000.35)):
            r = session.add_camera(cam)
            for i in range(12):
                r.write(frame, frame, t=t0 + i / 10)
        session.finalize()
        game = Game.objects.create(connection=self.conn, created_by=self.dev, scheduled_at=timezone.now(),
                                   status='completed', camera_a_id='camA', camera_b_id='camB', recording_id='rects')
        state = self.client.get(f'/api/dev/games/{game.id}/sync/').json()
        self.assertEqual(state['suggested']['source'], 'frame_timestamps')
        self.assertAlmostEqual(state['suggested']['offset_s'], 0.35, places=3)
        self.assertEqual(state['ends']['end_a']['measured_fps'], 10.0)
        self.assertFalse(state['uploaded'])


class CycleTests(TestCase):
    """Per-stage run figures are filed per code version and compared in a report."""

    def setUp(self):
        import tempfile

        from django.contrib.auth import get_user_model

        self.tmp = tempfile.mkdtemp()
        User = get_user_model()
        self.dev = User.objects.create_user(email='cyc-dev@example.com', password='pw-12345678', name='Dev', role='developer')
        self.client.force_login(self.dev)

    def _stages(self, fp, bounces, coverage):
        return {'code': {'fingerprint': fp, 'commit': 'abc1234def'}, 'seconds_of_video': 60.0,
                'bounces': {'total': bounces}, 'ball_tracking': {'coverage_pct': coverage},
                'serves': {'serves': 4, 'first_in_pct': 50.0}}

    def test_record_list_label_and_report(self):
        from unittest import mock

        from src.cycles import record_run

        record_run(self.tmp, self._stages('aaa', 10, 40.0), {'game_id': 'g1', 'run_id': 'end_a_full'})
        record_run(self.tmp, self._stages('aaa', 14, 60.0), {'game_id': 'g2', 'run_id': 'end_a_full'})
        record_run(self.tmp, self._stages('bbb', 20, 80.0), {'game_id': 'g1', 'run_id': 'end_a_full'})
        manager = mock.Mock(data_dir=self.tmp)
        with mock.patch('apps.games.services.require_manager', return_value=manager):
            r = self.client.get('/api/dev/cycles/')
            self.assertEqual(r.status_code, 200)
            self.assertEqual([c['runs'] for c in r.json()['cycles']], [2, 1])
            r = self.client.patch('/api/dev/cycles/bbb/', {'label': 'court mask'}, content_type='application/json')
            self.assertEqual(r.json()['label'], 'court mask')
            rep = self.client.get('/api/dev/cycles/report/?cycles=aaa,bbb').json()
            vals = [c['values'] for c in rep['columns']]
            self.assertEqual([v['Bounces'] for v in vals], [24.0, 20.0])
            self.assertEqual([v['Ball coverage %'] for v in vals], [50.0, 80.0])
            same = self.client.get('/api/dev/cycles/report/?games=g1').json()
            self.assertEqual([c['values']['Bounces'] for c in same['columns']], [10.0, 20.0])
            md = self.client.get('/api/dev/cycles/report/?output=md').content.decode()
            self.assertIn('| Bounces | 24 | 20 |', md)
            self.assertIn('court mask (abc1234)', md)
            self.assertEqual(self.client.get('/api/dev/cycles/zzz/').status_code, 404)
            self.client.logout()
            self.assertIn(self.client.get('/api/dev/cycles/').status_code, (401, 403))
