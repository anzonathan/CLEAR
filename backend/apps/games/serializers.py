"""Game serializers."""

from django.utils import timezone
from rest_framework import serializers

from . import services
from .models import AnnotationJob, DatasetAnalysis, DatasetExport, Game


def _user_brief(user):
    if user is None:
        return None
    return {'id': str(user.id), 'name': user.name or user.email, 'email': user.email}


class GameSerializer(serializers.ModelSerializer):
    """Game as a participant sees it. Includes the requester's own camera token only."""

    partner = serializers.SerializerMethodField()
    ends = serializers.SerializerMethodField()
    my_end = serializers.SerializerMethodField()
    my_camera = serializers.SerializerMethodField()
    proposed_by = serializers.SerializerMethodField()
    awaiting_me = serializers.SerializerMethodField()
    recording_state = serializers.SerializerMethodField()

    class Meta:
        model = Game
        fields = [
            'id', 'title', 'connection', 'scheduled_at', 'court_mode', 'status',
            'proposed_by', 'awaiting_me',
            'partner', 'ends', 'my_end', 'my_camera', 'dev_mode', 'next_game_id', 'recording_state',
            'started_at', 'ended_at', 'analysis_status', 'analysis', 'player_stats', 'created_at',
        ]

    def get_recording_state(self, obj):
        return services.recording_state(obj)

    def _me(self):
        return self.context['request'].user

    def get_partner(self, obj):
        return _user_brief(obj.connection.get_other_user(self._me()))

    def get_ends(self, obj):
        return {
            'end_a': {'user': _user_brief(obj.camera_a_user), 'camera': services.camera_state(obj.camera_a_id)},
            'end_b': {'user': _user_brief(obj.camera_b_user), 'camera': services.camera_state(obj.camera_b_id)},
        }

    def get_my_end(self, obj):
        return obj.slot_for(self._me())

    def get_proposed_by(self, obj):
        return _user_brief(obj.proposed_by)

    def get_awaiting_me(self, obj):
        return obj.awaits(self._me())

    def get_my_camera(self, obj):
        slot = obj.slot_for(self._me())
        if slot is None:
            return None
        cam_id = obj.camera_a_id if slot == 'end_a' else obj.camera_b_id
        return {'id': cam_id, 'token': services.camera_token(cam_id)}


class DevGameSerializer(serializers.ModelSerializer):
    """Game as a developer sees it: both players, raw ids, no camera tokens."""

    players = serializers.SerializerMethodField()
    ends = serializers.SerializerMethodField()
    recorded = serializers.SerializerMethodField()
    videos = serializers.SerializerMethodField()
    start_blockers = serializers.SerializerMethodField()
    recording_state = serializers.SerializerMethodField()
    uploaded = serializers.SerializerMethodField()
    analysis_progress = serializers.SerializerMethodField()

    class Meta:
        model = Game
        fields = [
            'id', 'title', 'scheduled_at', 'court_mode', 'status', 'players', 'ends',
            'match_id', 'recording_id', 'recorded', 'videos', 'segments', 'start_blockers',
            'dev_mode', 'next_game_id', 'recording_state', 'started_at', 'ended_at',
            'analysis_status', 'analysis', 'player_stats', 'created_at', 'uploaded', 'sync',
            'analysis_progress',
        ]

    def get_analysis_progress(self, obj):
        return services.analysis_progress(obj)

    def get_uploaded(self, obj):
        """True when the recording was uploaded rather than filmed live (no live camera behind it)."""
        from .uploads import is_upload_game

        return is_upload_game(obj)

    def get_players(self, obj):
        return [_user_brief(obj.connection.user_a), _user_brief(obj.connection.user_b)]

    def get_ends(self, obj):
        return {
            'end_a': {'user': _user_brief(obj.camera_a_user), 'camera': services.camera_state(obj.camera_a_id)},
            'end_b': {'user': _user_brief(obj.camera_b_user), 'camera': services.camera_state(obj.camera_b_id)},
        }

    def get_recorded(self, obj):
        return len(services.recording_files(obj)) if obj.status == 'completed' else 0

    def get_recording_state(self, obj):
        return services.recording_state(obj)

    def get_start_blockers(self, obj):
        """Scheduled games only: reasons a developer can't start it yet ([] = ready)."""
        return services.start_blockers(obj) if obj.status == 'scheduled' else None

    def get_videos(self, obj):
        """Which recordings exist per end: {'end_a': {'raw': bool, 'annotated': bool}, ...}."""
        if obj.status != 'completed' or not obj.recording_id:
            return {}
        from apps.field.views import get_field_manager

        from .media import KINDS, recording_path

        manager = get_field_manager()
        return {
            end: {
                kind: recording_path(manager, obj.recording_id, services.camera_for_end(obj, end), kind) is not None
                for kind in KINDS
            }
            for end in ('end_a', 'end_b')
        }


class GameCreateSerializer(serializers.Serializer):
    connection_id = serializers.CharField()
    scheduled_at = serializers.DateTimeField()
    court_mode = serializers.ChoiceField(choices=['singles', 'doubles'], default='singles')
    title = serializers.CharField(max_length=120, required=False, allow_blank=True)
    # Data-collection game: no automatic recording; a developer controls it.
    dev_mode = serializers.BooleanField(required=False, default=False)

    def validate_scheduled_at(self, value):
        if value < timezone.now() - timezone.timedelta(minutes=5):
            raise serializers.ValidationError('Pick a time in the future.')
        return value


class GameUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Game
        fields = ['title', 'scheduled_at', 'court_mode']


class StreamSettingsSerializer(serializers.ModelSerializer):
    updated_by = serializers.SerializerMethodField()

    class Meta:
        from .models import StreamSettings

        model = StreamSettings
        fields = [
            'width', 'quality', 'fps', 'adaptive', 'min_width', 'min_quality', 'min_fps',
            'yolo_imgsz', 'updated_at', 'updated_by',
        ]
        read_only_fields = ['updated_at', 'updated_by']
        extra_kwargs = {
            'width': {'min_value': 320, 'max_value': 1920},
            'min_width': {'min_value': 320, 'max_value': 1920},
            'quality': {'min_value': 0.3, 'max_value': 0.95},
            'min_quality': {'min_value': 0.3, 'max_value': 0.95},
            'fps': {'min_value': 1, 'max_value': 20},
            'min_fps': {'min_value': 1, 'max_value': 20},
            'yolo_imgsz': {'min_value': 320, 'max_value': 1920},
        }

    def get_updated_by(self, obj):
        return obj.updated_by.name if obj.updated_by else None

    def validate(self, data):
        inst = self.instance
        get = lambda k: data.get(k, getattr(inst, k) if inst else None)  # noqa: E731
        if get('min_width') > get('width'):
            raise serializers.ValidationError({'min_width': 'Floor cannot be above the resolution.'})
        if get('min_quality') > get('quality'):
            raise serializers.ValidationError({'min_quality': 'Floor cannot be above the quality.'})
        if get('min_fps') > get('fps'):
            raise serializers.ValidationError({'min_fps': 'Floor cannot be above the frame rate.'})
        if get('yolo_imgsz') % 32:
            raise serializers.ValidationError({'yolo_imgsz': 'Must be a multiple of 32.'})
        return data


class DatasetExportSerializer(serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()

    class Meta:
        model = DatasetExport
        fields = [
            'id', 'name', 'created_by', 'clips', 'options', 'parent', 'version', 'status', 'progress', 'error',
            'result', 'created_at', 'finished_at',
        ]

    def get_created_by(self, obj):
        return obj.created_by.name if obj.created_by else None


class DatasetAnalysisSerializer(serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()
    export_name = serializers.SerializerMethodField()

    class Meta:
        model = DatasetAnalysis
        fields = [
            'id', 'export', 'export_name', 'name', 'created_by', 'run_ids', 'settings', 'status',
            'progress', 'error', 'result', 'created_at', 'finished_at',
        ]

    def get_created_by(self, obj):
        return obj.created_by.name if obj.created_by else None

    def get_export_name(self, obj):
        return str(obj.export)


class DatasetAnalysisListSerializer(DatasetAnalysisSerializer):
    """List rows: no result body, just the counts."""

    counts = serializers.SerializerMethodField()

    class Meta(DatasetAnalysisSerializer.Meta):
        fields = [f for f in DatasetAnalysisSerializer.Meta.fields if f != 'result'] + ['counts']

    def get_counts(self, obj):
        return (obj.result or {}).get('counts')


class AnnotationJobListSerializer(serializers.ModelSerializer):
    """Job summary for the list page (no labels or suggestions)."""

    created_by = serializers.SerializerMethodField()
    frame_count = serializers.SerializerMethodField()
    done_count = serializers.SerializerMethodField()
    box_count = serializers.SerializerMethodField()
    calibration_summary = serializers.SerializerMethodField()

    class Meta:
        model = AnnotationJob
        fields = [
            'id', 'name', 'created_by', 'source', 'status', 'progress', 'error', 'fps', 'width', 'height',
            'start_frame', 'end_frame', 'step', 'prelabel', 'frame_count', 'done_count', 'box_count',
            'calibration_summary', 'created_at', 'updated_at',
        ]

    def get_created_by(self, obj):
        return obj.created_by.name if obj.created_by else None

    def get_frame_count(self, obj):
        return len(obj.frames or [])

    def get_done_count(self, obj):
        return sum(1 for v in (obj.labels or {}).values() if v.get('done'))

    def get_box_count(self, obj):
        return sum(len(v.get('boxes') or []) for v in (obj.labels or {}).values() if v.get('done'))

    def get_calibration_summary(self, obj):
        c = obj.calibration or {}
        if not c.get('ok'):
            return None
        return {
            'fit_points': c.get('num_anchors'),
            'leave_one_out': c.get('leave_one_out_summary'),
            'check': c.get('check_summary'),
        }


class AnnotationJobSerializer(AnnotationJobListSerializer):
    """Everything the annotator needs."""

    court = serializers.SerializerMethodField()

    class Meta(AnnotationJobListSerializer.Meta):
        fields = AnnotationJobListSerializer.Meta.fields + [
            'frames', 'prelabels', 'labels', 'calibration', 'probes', 'strokes', 'court',
        ]

    def get_court(self, obj):
        from src.calibration.court_geometry import ANCHOR_COORDS_M, COURT_LINES_M

        return {
            'points': ANCHOR_COORDS_M,
            'lines': [[n, a, b] for n, a, b, _ in COURT_LINES_M],
        }
