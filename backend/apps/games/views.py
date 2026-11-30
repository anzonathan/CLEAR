"""Game views: players schedule and film games; developers watch and analyse them."""

import re
from datetime import timedelta
from django.db.models import F, Q
from django.http import FileResponse, Http404, HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from apps.connections.models import Connection
from apps.users.permissions import IsAdminOrDeveloper

from apps.field.views import get_field_manager

from . import annotations, checklist, dataset_analysis, datasets, media, replay, services, uploads
from rest_framework.views import APIView

from .models import AnnotationJob, DatasetAnalysis, DatasetExport, ExportShareLink, Game, StreamSettings
from .serializers import (
    AnnotationJobListSerializer,
    AnnotationJobSerializer,
    DatasetAnalysisListSerializer,
    DatasetAnalysisSerializer,
    DatasetExportSerializer,
    DevGameSerializer,
    GameCreateSerializer,
    GameSerializer,
    GameUpdateSerializer,
    StreamSettingsSerializer,
)


def _error(exc):
    return Response({'error': str(exc)}, status=exc.status)


class ReplayMixin:
    """Recording video, post-analysis replay and per-person stats, for players and developers."""

    def _recording(self, game, end, kind):
        cam_id = services.camera_for_end(game, end)
        src = media.recording_path(get_field_manager(), game.recording_id, cam_id, kind)
        if src is None:
            raise Http404
        return src

    @action(detail=True, methods=['post'], url_path=r'video/(?P<end>end_a|end_b)/prepare')
    def video_prepare(self, request, pk=None, end=None):
        """Start (or check) conversion of a recording to browser-playable H.264; poll until ready."""
        game = self.get_object()
        kind = request.data.get('kind', 'raw') if isinstance(request.data, dict) else 'raw'
        if kind not in media.KINDS:
            return Response({'error': 'kind must be raw or annotated.'}, status=400)
        src = self._recording(game, end, kind)
        state = media.prepare(src)
        return Response({**state, 'kind': kind, 'end': end, **media.video_info(src)})

    @action(detail=True, methods=['get'], url_path=r'video/(?P<end>end_a|end_b)')
    def video(self, request, pk=None, end=None):
        """Stream the converted recording with HTTP Range support (for seeking)."""
        game = self.get_object()
        kind = request.query_params.get('kind', 'raw')
        if kind not in media.KINDS:
            raise Http404
        web = media.web_path(self._recording(game, end, kind))
        if not web.exists():
            return Response({'error': 'Video is not converted yet; call prepare first.'}, status=409)
        return media.ranged_file_response(request, web)

    @action(detail=True, methods=['get'], url_path='replay')
    def replay_runs(self, request, pk=None):
        """Analysed runs (whole ends and segments), the who-is-who map and per-person stats."""
        game = self.get_object()
        try:
            runs = [replay.public_run(r, game) for r in replay.runs_for(game)]
        except services.GameError as exc:
            return _error(exc)
        players = [{'id': str(u.id), 'name': u.name} for u in (game.connection.user_a, game.connection.user_b) if u]
        return Response({
            'runs': runs, 'players': players, 'player_map': game.player_map or {},
            'stats': game.player_stats,
        })

    @action(detail=True, methods=['get'], url_path=r'replay/(?P<key>end_a|end_b|seg-[A-Za-z0-9_-]{1,32})')
    def replay_run(self, request, pk=None, key=None):
        """Per-frame ball and player court positions plus bounces, strokes and points for one run."""
        game = self.get_object()
        try:
            run = replay.get_run(game, key)
            return Response({'run': replay.public_run(run, game), **replay.replay_data(run)})
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['post', 'delete'], url_path=r'replay/(?P<key>end_a|end_b|seg-[A-Za-z0-9_-]{1,32})/players')
    def replay_players(self, request, pk=None, key=None):
        """POST ``{spans: [{from_frame, p1, p2}], stats_end?}``: who is in each slot; DELETE clears it."""
        game = self.get_object()
        try:
            if request.method == 'DELETE':
                replay.clear_assignment(game, key)
            else:
                body = request.data if isinstance(request.data, dict) else {}
                replay.save_assignment(game, key, body.get('spans'), request.user, body.get('stats_end'))
        except services.GameError as exc:
            return _error(exc)
        return Response({'player_map': game.player_map, 'stats': game.player_stats})


class GameViewSet(ReplayMixin, viewsets.ModelViewSet):
    """Games for the requesting user's active connections."""

    @action(detail=False, methods=['get'], url_path='my-stats')
    def my_stats(self, request):
        """The requesting player's stats across all their games that have per-person stats."""
        return Response(replay.profile_summary(request.user))

    serializer_class = GameSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post', 'patch', 'delete']

    def get_queryset(self):
        user = self.request.user
        qs = Game.objects.filter(
            Q(connection__user_a=user) | Q(connection__user_b=user), connection__active=True
        ).select_related('connection__user_a', 'connection__user_b', 'camera_a_user', 'camera_b_user')
        connection = self.request.query_params.get('connection')
        if connection:
            qs = qs.filter(connection_id=connection)
        if self.request.query_params.get('upcoming'):
            qs = qs.filter(status__in=['pending', 'scheduled', 'live']).order_by('scheduled_at')
        return qs

    def create(self, request):
        data = GameCreateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        try:
            connection = Connection.objects.get(
                Q(user_a=request.user) | Q(user_b=request.user), id=v['connection_id'], active=True
            )
        except Connection.DoesNotExist:
            return Response({'error': 'Connection not found'}, status=status.HTTP_404_NOT_FOUND)
        game = Game.objects.create(
            connection=connection, created_by=request.user, scheduled_at=v['scheduled_at'],
            court_mode=v['court_mode'], title=v.get('title', ''), dev_mode=v.get('dev_mode', False),
            proposed_by=request.user, status='pending',
        )
        return Response(self.get_serializer(game).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        """Edit a game before it starts. A new time or format goes back to the partner to accept."""
        game = self.get_object()
        if game.status not in services.OPEN_STATUSES:
            return Response({'error': 'Only games that have not started can be changed.'}, status=400)
        data = GameUpdateSerializer(game, data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        changed = any(
            k in data.validated_data and data.validated_data[k] != getattr(game, k)
            for k in ('scheduled_at', 'court_mode')
        )
        if changed:
            data.save(status='pending', proposed_by=request.user)
        else:
            data.save()
        return Response(self.get_serializer(game).data)

    def destroy(self, request, *args, **kwargs):
        """Cancel a game that has not started, or withdraw an invite. Frees both cameras."""
        game = self.get_object()
        try:
            services.cancel_game(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'])
    def accept(self, request, pk=None):
        """The invited player accepts the game."""
        game = self.get_object()
        try:
            services.accept_invite(game, request.user)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'])
    def decline(self, request, pk=None):
        """The invited player turns the game down."""
        game = self.get_object()
        try:
            services.decline_invite(game, request.user)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post', 'delete'])
    def camera(self, request, pk=None):
        """POST {end: end_a|end_b} claims that end for my phone. DELETE releases it."""
        game = self.get_object()
        try:
            if request.method == 'DELETE':
                services.release_end(game, request.user)
            else:
                services.claim_end(game, request.user, request.data.get('end'))
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'])
    def start(self, request, pk=None):
        game = self.get_object()
        try:
            game = services.start_game(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'])
    def stop(self, request, pk=None):
        game = self.get_object()
        try:
            services.stop_game(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)


class DevGameViewSet(ReplayMixin, viewsets.ReadOnlyModelViewSet):
    """Every game, for developers analysing pairs live or from recordings."""

    serializer_class = DevGameSerializer
    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]

    def get_queryset(self):
        qs = Game.objects.exclude(status__in=['cancelled', 'declined']).select_related(
            'connection__user_a', 'connection__user_b', 'camera_a_user', 'camera_b_user'
        )
        st = self.request.query_params.get('status')
        return qs.filter(status=st) if st else qs

    @action(detail=True, methods=['post'])
    def analyze(self, request, pk=None):
        """Analyse the whole recording, or only ``{"segment_ids": [...]}``."""
        game = self.get_object()
        segment_ids = request.data.get('segment_ids') if isinstance(request.data, dict) else None
        if segment_ids is not None and not isinstance(segment_ids, list):
            return Response({'error': 'segment_ids must be a list.'}, status=400)
        try:
            services.start_analysis(game, segment_ids=[str(s) for s in segment_ids] if segment_ids is not None else None)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path='cancel-analysis')
    def cancel_analysis(self, request, pk=None):
        """Stop the running analysis; finished runs are kept."""
        game = self.get_object()
        try:
            res = services.cancel_analysis(game)
        except services.GameError as exc:
            return _error(exc)
        game.refresh_from_db()
        return Response({**res, 'game': self.get_serializer(game).data})

    @action(detail=True, methods=['put'])
    def segments(self, request, pk=None):
        """Replace the game's segment list: ``{"segments": [{id, end, label, start_s, end_s}]}``."""
        game = self.get_object()
        try:
            services.update_segments(game, request.data.get('segments') if isinstance(request.data, dict) else None)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['get'])
    def export(self, request, pk=None):
        """ZIP bundle for data analysis. ``?segments=a,b`` limits it to those segments."""
        game = self.get_object()
        raw = request.query_params.get('segments')
        segment_ids = [s for s in raw.split(',') if s] if raw else None
        runs = services.export_runs(game, segment_ids)
        if not runs:
            return Response({'error': 'Nothing analysed to export yet.'}, status=400)
        from src.analysis_export import build_bundle

        data = build_bundle(runs, {'source': 'clear-dev-games', 'game_id': game.id})
        stamp = timezone.now().strftime('%Y%m%d-%H%M%S')
        resp = HttpResponse(data, content_type='application/zip')
        resp['Content-Disposition'] = f'attachment; filename="clear-{game.id}-{stamp}.zip"'
        return resp

    @action(detail=True, methods=['post', 'delete'])
    def preview(self, request, pk=None):
        """POST starts both cameras for calibration without starting the game; DELETE stops them."""
        game = self.get_object()
        try:
            if request.method == 'DELETE':
                services.stop_preview(game)
            else:
                services.start_preview(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'])
    def start(self, request, pk=None):
        """Let a developer start a scheduled game once both players' phones are online."""
        game = self.get_object()
        try:
            game = services.dev_start_game(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'])
    def record(self, request, pk=None):
        """``{"action": "start" | "pause" | "resume"}`` for a live game's recording (one file per game)."""
        game = self.get_object()
        act = request.data.get('action') if isinstance(request.data, dict) else None
        try:
            game = services.dev_record(game, act)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['post'], url_path='next')
    def next_game(self, request, pk=None):
        """End this live game and start a new one for the same players and cameras."""
        game = self.get_object()
        try:
            nxt = services.dev_next_game(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(nxt).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def stop(self, request, pk=None):
        """Let a developer end a live game, e.g. when players leave it running."""
        game = self.get_object()
        try:
            services.stop_game(game)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=False, methods=['get'])
    def pairs(self, request):
        """Active player pairs, to choose who an uploaded recording is of."""
        return Response(uploads.connections_for_dev())

    @action(detail=False, methods=['post'])
    def upload(self, request):
        """``{connection_id, title?, court_mode?, ends: {end_a?: upload_id, end_b?: upload_id}, start_at?}``:
        finished chunked uploads become a completed game, ready to trim, analyse and export."""
        try:
            game = uploads.create_game(request.user, request.data)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'], url_path='pending-uploads')
    def pending_uploads(self, request):
        """The developer's uploads waiting on the server, finished or part-sent, to assign to games."""
        return Response(annotations.list_uploads(request.user))

    @action(detail=False, methods=['delete'], url_path=r'pending-uploads/(?P<upload_id>[A-Za-z0-9_-]+)')
    def discard_pending_upload(self, request, upload_id=None):
        try:
            annotations.discard_upload(request.user, upload_id)
        except services.GameError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'], url_path='attach-upload')
    def attach_upload(self, request, pk=None):
        """``{end, upload_id}``: a finished upload becomes the missing end of this game."""
        game = self.get_object()
        try:
            game = uploads.attach_end(game, request.user, request.data)
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(game).data)

    @action(detail=True, methods=['get', 'put'])
    def sync(self, request, pk=None):
        """GET: when each end was recorded and a suggested offset. PUT ``{offset_s}``: save the offset
        (End B video start minus End A video start, in seconds)."""
        game = self.get_object()
        try:
            if request.method == 'PUT':
                return Response(uploads.save_sync(game, request.data, request.user))
            return Response(uploads.sync_state(game))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['get'], url_path=r'chart/(?P<end>end_a|end_b)')
    def chart(self, request, pk=None, end=None):
        """Court analytics PNG for one end, produced by the offline analysis."""
        game = self.get_object()
        cam_id = game.camera_a_id if end == 'end_a' else game.camera_b_id
        path = services.analysis_dir(game) / cam_id / 'court_analytics.png'
        if not cam_id or not path.exists():
            raise Http404
        return FileResponse(open(path, 'rb'), content_type='image/png')


class DatasetExportViewSet(viewsets.ModelViewSet):
    """Data prep: batch-export trimmed clips (raw, overlay, frames, pre-labels, metadata) for labelling."""

    serializer_class = DatasetExportSerializer
    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]
    http_method_names = ['get', 'post', 'delete']
    queryset = DatasetExport.objects.select_related('created_by')

    def list(self, request, *args, **kwargs):
        datasets.reap_orphans()
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        """``{clips: [{game_id, end, segment_id|null}], options: {...}, name?}`` -> queued export."""
        body = request.data if isinstance(request.data, dict) else {}
        try:
            export = datasets.create_export(request.user, body.get('clips'), body.get('options'), body.get('name', ''))
        except services.GameError as exc:
            return _error(exc)
        return Response(self.get_serializer(export).data, status=status.HTTP_202_ACCEPTED)

    def destroy(self, request, *args, **kwargs):
        try:
            datasets.delete_export(self.get_object())
        except services.GameError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        export = self.get_object()
        path = datasets.export_path(export) if export.status == 'done' else None
        if path is None or not path.exists():
            raise Http404
        name = f"clear-dataset-{export.created_at:%Y%m%d-%H%M}-{export.id[:6]}.zip"
        return FileResponse(open(path, 'rb'), as_attachment=True, filename=name, content_type='application/zip')

    @action(detail=True, methods=['get', 'post'])
    def links(self, request, pk=None):
        """GET: this export's share links. POST ``{expires_days?, label?}``: a new no-login download link."""
        export = self.get_object()
        if request.method == 'POST':
            body = request.data if isinstance(request.data, dict) else {}
            try:
                days = int(body.get('expires_days', 7))
            except (TypeError, ValueError):
                return Response({'error': 'expires_days must be a whole number.'}, status=400)
            if not 1 <= days <= 90:
                return Response({'error': 'Links can last 1 to 90 days.'}, status=400)
            try:
                ready = export.status == 'done' and datasets.export_path(export).exists()
            except services.GameError as exc:
                return _error(exc)
            if not ready:
                return Response({'error': 'Only a finished export can be shared.'}, status=409)
            link = ExportShareLink.objects.create(
                export=export, created_by=request.user, label=str(body.get('label') or '').strip()[:120],
                expires_at=timezone.now() + timedelta(days=days),
            )
            return Response(_link_data(link), status=status.HTTP_201_CREATED)
        return Response([_link_data(link) for link in export.share_links.select_related('created_by')])

    @action(detail=True, methods=['delete'], url_path=r'links/(?P<link_id>[A-Za-z0-9_-]{1,32})')
    def revoke_link(self, request, pk=None, link_id=None):
        link = ExportShareLink.objects.filter(export=self.get_object(), id=link_id).first()
        if link is None:
            raise Http404
        if link.revoked_at is None:
            link.revoked_at = timezone.now()
            link.save(update_fields=['revoked_at'])
        return Response(_link_data(link))

    @action(detail=False, methods=['get'])
    def defaults(self, request):
        return Response(datasets.selection_options())

    @action(detail=False, methods=['get'])
    def stages(self, request):
        """Every recorded clip with its stages (source, trimmed, calibrated, analysed, labelled)."""
        try:
            return Response(checklist.library_stages())
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['get'])
    def checklist(self, request, pk=None):
        """Per clip: analysed / calibrated / boxes / strokes, what the ZIP holds, what changed since."""
        try:
            return Response(checklist.export_checklist(self.get_object()))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['post'])
    def reexport(self, request, pk=None):
        """Rebuild this export as a new version with the same clips and options."""
        try:
            new, dropped = checklist.reexport(request.user, self.get_object())
        except services.GameError as exc:
            return _error(exc)
        return Response({**self.get_serializer(new).data, 'dropped_clips': dropped}, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'])
    def runs(self, request, pk=None):
        """Analysed runs inside this export (to pick a dataset for post-analysis)."""
        try:
            return Response(dataset_analysis.export_runs(self.get_object()))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=False, methods=['post'])
    def analyze(self, request):
        """``{clips: [...]}``: analyse the selected clips, one background run per game."""
        body = request.data if isinstance(request.data, dict) else {}
        try:
            res = datasets.start_batch_analysis(body.get('clips'))
        except services.GameError as exc:
            return _error(exc)
        return Response(res, status=status.HTTP_202_ACCEPTED)


class DatasetAnalysisViewSet(viewsets.ModelViewSet):
    """Post-analysis: re-run movement and stroke analysis on runs from an export, with new settings."""

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]
    http_method_names = ['get', 'post', 'delete']

    def get_queryset(self):
        qs = DatasetAnalysis.objects.select_related('created_by', 'export')
        export = self.request.query_params.get('export')
        return qs.filter(export_id=export) if export else qs

    def get_serializer_class(self):
        return DatasetAnalysisListSerializer if self.action == 'list' else DatasetAnalysisSerializer

    def list(self, request, *args, **kwargs):
        dataset_analysis.reap_orphans()
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        """``{export_id, run_ids?: [...], settings?: {movement, strokes, handedness}, name?}`` -> queued analysis."""
        body = request.data if isinstance(request.data, dict) else {}
        export = DatasetExport.objects.filter(id=body.get('export_id')).first()
        if export is None:
            return Response({'error': 'Unknown export.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            a = dataset_analysis.create_analysis(
                request.user, export, body.get('run_ids'), body.get('settings'), body.get('name', ''),
            )
        except services.GameError as exc:
            return _error(exc)
        return Response(DatasetAnalysisSerializer(a).data, status=status.HTTP_202_ACCEPTED)

    def destroy(self, request, *args, **kwargs):
        try:
            dataset_analysis.delete_analysis(self.get_object())
        except services.GameError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        """Full result JSON, including every detected stroke."""
        a = self.get_object()
        path = dataset_analysis.result_path(a) if a.status == 'done' else None
        if path is None or not path.exists():
            raise Http404
        name = f"clear-analysis-{a.created_at:%Y%m%d-%H%M}-{a.id[:6]}.json"
        return FileResponse(open(path, 'rb'), as_attachment=True, filename=name, content_type='application/json')

    @action(detail=False, methods=['get'])
    def defaults(self, request):
        return Response(dataset_analysis.settings_schema())


class AnnotationJobViewSet(viewsets.ModelViewSet):
    """Ground-truth annotation: player boxes and court points on frames of a clip or uploaded video."""

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]
    http_method_names = ['get', 'post', 'put', 'delete']
    queryset = AnnotationJob.objects.select_related('created_by')

    def get_serializer_class(self):
        return AnnotationJobListSerializer if self.action == 'list' else AnnotationJobSerializer

    def list(self, request, *args, **kwargs):
        annotations.reap_orphans()
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        """``{export_id, clips?, options}`` or ``{clips: [...], options}`` -> one queued job per clip.

        With ``export_id``, ``clips`` limits the jobs to some of the export's clips.
        """
        body = request.data if isinstance(request.data, dict) else {}
        try:
            if body.get('export_id'):
                jobs = annotations.create_from_export(
                    request.user, str(body['export_id']), body.get('options'), body.get('clips'),
                )
            else:
                jobs = annotations.create_from_clips(request.user, body.get('clips'), body.get('options'))
        except services.GameError as exc:
            return _error(exc)
        return Response(AnnotationJobListSerializer(jobs, many=True).data, status=status.HTTP_202_ACCEPTED)

    def update(self, request, *args, **kwargs):
        return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def destroy(self, request, *args, **kwargs):
        try:
            annotations.delete_job(self.get_object())
        except services.GameError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def retry(self, request, pk=None):
        try:
            annotations.retry(self.get_object())
        except services.GameError as exc:
            return _error(exc)
        return Response(status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'], url_path=r'frames/(?P<idx>\d+)')
    def frame(self, request, pk=None, idx=None):
        job = self.get_object()
        try:
            path = annotations.frame_path(job, idx)
        except services.GameError as exc:
            return _error(exc)
        if not path.exists():
            raise Http404
        resp = FileResponse(open(path, 'rb'), content_type='image/jpeg')
        resp['Cache-Control'] = 'private, max-age=86400'
        return resp

    @action(detail=True, methods=['post'])
    def labels(self, request, pk=None):
        """``{frames: {frame: {boxes: [{id, bbox}], done}}}``: replace those frames."""
        body = request.data if isinstance(request.data, dict) else {}
        job = self.get_object()
        try:
            return Response(annotations.merge_labels(job.id, body.get('frames'), request.user))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['post'])
    def calibration(self, request, pk=None):
        """``{anchors_px: {name: [u, v]}, checks_px: {...}, frame}`` -> fitted homography and errors."""
        return Response(annotations.save_calibration(self.get_object(), request.data))

    @action(detail=True, methods=['put'])
    def strokes(self, request, pk=None):
        """``{items: [{frame, player, type}], done}``: replace the job's swing labels."""
        try:
            return Response(annotations.save_strokes(self.get_object(), request.data, request.user))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['post'], url_path='apply-calibration')
    def apply_calibration(self, request, pk=None):
        """``{game_id?, end?, reanalyse?}``: use this job's homography as that camera's calibration."""
        try:
            return Response(annotations.apply_calibration(self.get_object(), request.data, request.user))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['put'])
    def probes(self, request, pk=None):
        try:
            return Response(annotations.save_probes(self.get_object(), request.data))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=True, methods=['get'])
    def export(self, request, pk=None):
        """ZIP with gt.txt (MOT), labels, calibration and probes; ``?frames=1`` adds the JPGs."""
        job = self.get_object()
        try:
            path = annotations.build_zip(job, with_frames=request.query_params.get('frames') == '1')
        except services.GameError as exc:
            return _error(exc)
        fh = open(path, 'rb')
        path.unlink()  # the open handle keeps the data until the response is sent
        safe = re.sub(r'[^A-Za-z0-9_-]+', '-', job.name).strip('-')[:60] or job.id
        return FileResponse(fh, as_attachment=True, filename=f'annotations-{safe}.zip', content_type='application/zip')

    @action(detail=False, methods=['post'], url_path='uploads')
    def upload_init(self, request):
        """``{file_name, size}`` -> ``{upload_id, chunk_bytes}``. Then PUT chunks, then finish."""
        body = request.data if isinstance(request.data, dict) else {}
        try:
            return Response(annotations.init_upload(request.user, body.get('file_name'), body.get('size')))
        except services.GameError as exc:
            return _error(exc)

    @action(detail=False, methods=['put'], url_path=r'uploads/(?P<upload_id>[A-Za-z0-9_-]+)')
    def upload_chunk(self, request, upload_id=None):
        """Raw bytes of one chunk; ``?offset=`` is where it starts in the file."""
        try:
            res = annotations.append_chunk(
                request.user, upload_id, request.query_params.get('offset'),
                request._request, request.headers.get('Content-Length'),
            )
        except services.GameError as exc:
            return _error(exc)
        return Response(res)

    @action(detail=False, methods=['post'], url_path=r'uploads/(?P<upload_id>[A-Za-z0-9_-]+)/finish')
    def upload_finish(self, request, upload_id=None):
        """``{name?, start_s?, end_s?, options}`` -> queued job for the uploaded video."""
        body = request.data if isinstance(request.data, dict) else {}
        try:
            job = annotations.finish_upload(request.user, upload_id, body)
        except services.GameError as exc:
            return _error(exc)
        return Response(AnnotationJobListSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class StreamSettingsView(APIView):
    """Phone encoding settings. Developers read and change them; phones get them over the ingest socket."""

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]

    def get(self, request):
        return Response(StreamSettingsSerializer(StreamSettings.load()).data)

    def put(self, request):
        obj = StreamSettings.load()
        data = StreamSettingsSerializer(obj, data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        data.save(updated_by=request.user)
        return Response(data.data)

    patch = put


class StreamLiveView(APIView):
    """What each connected phone is actually sending right now (measured on the server)."""

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]

    def get(self, request):
        from websockets.field import ingest_snapshot

        stats = ingest_snapshot()
        games = Game.objects.filter(status__in=['pending', 'scheduled', 'live']).select_related('camera_a_user', 'camera_b_user', 'connection__user_a', 'connection__user_b')
        owners = {}
        for g in games:
            pair = f"{g.connection.user_a.name or g.connection.user_a.email} vs {g.connection.user_b.name or g.connection.user_b.email}"
            for cam_id, end, user in ((g.camera_a_id, 'end_a', g.camera_a_user), (g.camera_b_id, 'end_b', g.camera_b_user)):
                if cam_id:
                    owners[cam_id] = {'game_id': g.id, 'game_status': g.status, 'pair': pair, 'end': end, 'player': user.name if user else None}
        rows = [{'camera_id': cid, **owners.get(cid, {}), **st} for cid, st in stats.items()]
        return Response({'cameras': rows})


def _link_data(link):
    return {
        'id': link.id,
        'label': link.label,
        'path': f'/api/share/datasets/{link.token}/',
        'created_by': link.created_by.name if link.created_by else None,
        'created_at': link.created_at,
        'expires_at': link.expires_at,
        'revoked_at': link.revoked_at,
        'active': link.is_active(),
        'download_count': link.download_count,
        'last_used_at': link.last_used_at,
    }


class ExportShareDownloadView(APIView):
    """Public download of a shared export: no login, so wget/curl on a training machine works.

    Supports HTTP Range so large downloads can resume (``wget -c``). Unknown, revoked and
    expired links all answer 404 so a token cannot be probed.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, token=None):
        link = ExportShareLink.objects.select_related('export').filter(token=token).first()
        if link is None or not link.is_active() or link.export.status != 'done':
            return HttpResponse('This link is invalid, expired or revoked.', status=404, content_type='text/plain')
        try:
            path = datasets.export_path(link.export)
        except services.GameError as exc:
            return HttpResponse(str(exc), status=exc.status, content_type='text/plain')
        if not path.exists():
            return HttpResponse('The export file is no longer on the server.', status=404, content_type='text/plain')
        rng = request.headers.get('Range', '').strip()
        if not rng or rng.startswith('bytes=0-'):
            # Count fresh downloads, not every resumed chunk.
            ExportShareLink.objects.filter(id=link.id).update(
                download_count=F('download_count') + 1, last_used_at=timezone.now()
            )
        resp = media.ranged_file_response(request, path, content_type='application/zip')
        e = link.export
        resp['Content-Disposition'] = f'attachment; filename="clear-dataset-{e.created_at:%Y%m%d-%H%M}-{e.id[:6]}-v{e.version}.zip"'
        resp['Cache-Control'] = 'private, no-store'
        resp['X-Robots-Tag'] = 'noindex'
        return resp


# ------------------------------------------------------------------ improvement cycles
def _cycles_data_dir():
    manager = services.require_manager()
    return manager.data_dir


class CycleListView(APIView):
    """Every code version that has analysed something, with its run count (``src.cycles``)."""

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]

    def get(self, request):
        from src.cycles import list_cycles
        from src.stages import code_version

        return Response({'current': code_version(), 'cycles': list_cycles(_cycles_data_dir())})


class CycleDetailView(APIView):
    """GET: the cycle's runs with full per-stage figures. PATCH ``{label, notes}``."""

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]

    def get(self, request, cycle_id):
        from src.cycles import list_cycles, runs

        meta = next((c for c in list_cycles(_cycles_data_dir()) if c['id'] == cycle_id), None)
        if meta is None:
            raise Http404
        return Response({'cycle': meta, 'runs': runs(_cycles_data_dir(), cycle_id)})

    def patch(self, request, cycle_id):
        from src.cycles import update_cycle

        body = request.data if isinstance(request.data, dict) else {}
        try:
            return Response(update_cycle(_cycles_data_dir(), cycle_id, body.get('label'), body.get('notes')))
        except KeyError:
            raise Http404


class CycleReportView(APIView):
    """Comparison table across cycles for the write-up.

    ``?cycles=a,b`` (default: all, oldest first), ``?games=g1,g2`` to compare on the same
    games only, ``?output=json|md|csv``.
    """

    permission_classes = [IsAuthenticated, IsAdminOrDeveloper]

    def get(self, request):
        from src.cycles import report, to_csv, to_markdown

        split = lambda v: [x for x in (v or '').split(',') if x]  # noqa: E731
        rep = report(_cycles_data_dir(), split(request.query_params.get('cycles')) or None,
                     split(request.query_params.get('games')) or None)
        fmt = request.query_params.get('output', 'json')  # 'format' is taken by DRF
        if fmt == 'md':
            resp = HttpResponse(to_markdown(rep), content_type='text/markdown; charset=utf-8')
            resp['Content-Disposition'] = 'attachment; filename="clear-cycles.md"'
            return resp
        if fmt == 'csv':
            resp = HttpResponse(to_csv(rep), content_type='text/csv; charset=utf-8')
            resp['Content-Disposition'] = 'attachment; filename="clear-cycles.csv"'
            return resp
        return Response(rep)
