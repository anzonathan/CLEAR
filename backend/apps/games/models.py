"""Scheduled games between paired users, each filmed by both players' phones."""

import secrets

from django.db import models


def generate_id():
    """Generate a nanoid-like ID."""
    return secrets.token_urlsafe(16)[:21]


class Game(models.Model):
    """A game a pair schedules. Each player films one end of the court with their phone."""

    # A new game is an invite ('pending') until the partner accepts it ('scheduled')
    # or declines it ('declined'). Rescheduling sends it back to 'pending'.
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('declined', 'Declined'),
        ('scheduled', 'Scheduled'),
        ('live', 'Live'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    COURT_MODE_CHOICES = [('singles', 'Singles'), ('doubles', 'Doubles')]
    ANALYSIS_CHOICES = [
        ('none', 'Not analysed'),
        ('running', 'Running'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    connection = models.ForeignKey(
        'connections.Connection', on_delete=models.CASCADE, related_name='games'
    )
    created_by = models.ForeignKey(
        'users.User', on_delete=models.CASCADE, related_name='created_games'
    )
    # Who sent the current invite (the creator, or whoever last rescheduled). The other
    # player is the one who must accept.
    proposed_by = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    title = models.CharField(max_length=120, blank=True)
    scheduled_at = models.DateTimeField()
    court_mode = models.CharField(max_length=10, choices=COURT_MODE_CHOICES, default='singles')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='pending')

    # Camera slots. Ids point at the field camera registry (src.capture), not a DB table.
    camera_a_id = models.CharField(max_length=32, blank=True)
    camera_a_user = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    camera_b_id = models.CharField(max_length=32, blank=True)
    camera_b_user = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )

    match_id = models.CharField(max_length=32, blank=True)
    recording_id = models.CharField(max_length=32, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    analysis_status = models.CharField(max_length=10, choices=ANALYSIS_CHOICES, default='none')
    analysis = models.JSONField(null=True, blank=True)
    # Developer-marked time ranges of the recording, analysed/exported individually:
    # [{id, end: 'end_a'|'end_b', label, start_s, end_s}]
    segments = models.JSONField(default=list, blank=True)
    # Data-collection games: going live does not record; a developer starts, pauses and
    # resumes the recording, and can roll straight into a next game on the same cameras.
    dev_mode = models.BooleanField(default=False)
    next_game = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )

    # Who is who after analysis (apps.games.replay). The tracker labels players by court
    # half (P1 = near half), so a person's slot changes when players switch ends:
    # {runs: {run_key: {spans: [{from_frame, p1, p2}], updated_by, updated_at}}, stats_run}
    player_map = models.JSONField(default=dict, blank=True)
    # Per-person stats computed from player_map and the analysis files; null until assigned.
    player_stats = models.JSONField(null=True, blank=True)
    # Time alignment of the two ends' videos (apps.games.uploads):
    # {offset_s: start of End B video - start of End A video, source, confirmed, updated_by, updated_at}
    sync = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'games'
        ordering = ['-scheduled_at']

    def __str__(self):
        return self.title or f'Game {self.id}'

    def awaits(self, user):
        """True when this game is an invite `user` has to accept or decline."""
        return self.status == 'pending' and self.proposed_by_id != user.id

    def slot_for(self, user):
        """Return 'end_a', 'end_b' or None for the end this user films."""
        if self.camera_a_user_id == user.id:
            return 'end_a'
        if self.camera_b_user_id == user.id:
            return 'end_b'
        return None


class StreamSettings(models.Model):
    """How phones encode frames for the referee. One row (pk=1), edited in dev tools.

    Phones receive these live over their ingest socket, so a change applies to running
    cameras within seconds. When `adaptive` is on, a phone on a slow link steps down
    fps, then quality, then width, but never below the min_* floors: those floors are
    what keeps the ball big and sharp enough for the detector.
    """

    width = models.PositiveIntegerField(default=1280)
    quality = models.FloatField(default=0.75)
    fps = models.PositiveIntegerField(default=8)

    adaptive = models.BooleanField(default=True)
    min_width = models.PositiveIntegerField(default=960)
    min_quality = models.FloatField(default=0.65)
    min_fps = models.PositiveIntegerField(default=4)

    # YOLO input size. Applied when a game or calibration preview starts.
    yolo_imgsz = models.PositiveIntegerField(default=640)

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        db_table = 'stream_settings'

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def to_client(self):
        """The subset a phone needs."""
        return {
            'width': self.width,
            'quality': self.quality,
            'fps': self.fps,
            'adaptive': self.adaptive,
            'min_width': self.min_width,
            'min_quality': self.min_quality,
            'min_fps': self.min_fps,
        }


class DatasetExport(models.Model):
    """A batch export of trimmed clips for labelling, built in the background into a ZIP.

    ``clips`` is the developer's selection: [{game_id, end, segment_id|null}]. The ZIP
    lives at <field data dir>/exports/<id>.zip (see apps.games.datasets).
    """

    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('running', 'Running'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    name = models.CharField(max_length=120, blank=True)
    created_by = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    clips = models.JSONField(default=list)
    options = models.JSONField(default=dict)
    # Re-exports: every version points at the first export of its family (parent=None, version=1).
    parent = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='versions')
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='queued')
    progress = models.CharField(max_length=200, blank=True)
    error = models.TextField(blank=True)
    # Counts and size once built: {clips, failed_clips, frames, labelled_frames, size_bytes}
    result = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'dataset_exports'
        ordering = ['-created_at']

    def __str__(self):
        return self.name or f'Export {self.id}'


class DatasetAnalysis(models.Model):
    """A saved selection of runs from one export, re-analysed with chosen settings.

    ``run_ids`` are run ids inside the export ZIP (clip ids). ``settings`` is the full,
    validated settings (``src.reanalysis.clean_settings``). ``result`` holds the comparison
    against default settings, without per-stroke lists; the full result is a JSON file next
    to the export (see apps.games.dataset_analysis).
    """

    STATUS_CHOICES = DatasetExport.STATUS_CHOICES

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    export = models.ForeignKey(DatasetExport, on_delete=models.CASCADE, related_name='analyses')
    name = models.CharField(max_length=120, blank=True)
    created_by = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    run_ids = models.JSONField(default=list)
    settings = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='queued')
    progress = models.CharField(max_length=200, blank=True)
    error = models.TextField(blank=True)
    result = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'dataset_analyses'
        ordering = ['-created_at']

    def __str__(self):
        return self.name or f'Analysis {self.id}'


class AnnotationJob(models.Model):
    """Ground-truth labelling of one clip: player boxes (MOT) and court homography points.

    ``source`` says where the video came from: ``{kind: 'clip', game_id, end, segment_id,
    export_id?}`` for a recording, or ``{kind: 'upload', file_name}`` for an uploaded file.
    Frames are extracted in the background to <field data dir>/annotations/<id>/frames/
    (see apps.games.annotations). Frame numbers are always source-video frame indices.
    """

    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('running', 'Preparing'),
        ('ready', 'Ready'),
        ('failed', 'Failed'),
    ]

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    name = models.CharField(max_length=160, blank=True)
    created_by = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    source = models.JSONField(default=dict)
    video_path = models.CharField(max_length=500)
    start_frame = models.PositiveIntegerField(default=0)
    end_frame = models.PositiveIntegerField(null=True, blank=True)
    step = models.PositiveIntegerField(default=2)
    prelabel = models.BooleanField(default=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='queued')
    progress = models.CharField(max_length=200, blank=True)
    error = models.TextField(blank=True)
    fps = models.FloatField(default=30.0)
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    frames = models.JSONField(default=list)       # extracted source frame indices
    prelabels = models.JSONField(default=dict)    # {frame: [{bbox, conf}]} YOLO person suggestions

    # {frame: {boxes: [{id, bbox}], done: bool, by: name}}; merged per frame so people can share a job
    labels = models.JSONField(default=dict)
    calibration = models.JSONField(default=dict)  # src.annotation.fit_calibration output
    probes = models.JSONField(default=list)       # [{frame, u, v, x_m, y_m}]
    # Swing labels for stroke evaluation: {items: [{frame, player, type}], done: bool, by: name}
    strokes = models.JSONField(default=dict)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'annotation_jobs'
        ordering = ['-created_at']

    def __str__(self):
        return self.name or f'Annotation {self.id}'


def generate_share_token():
    """Unguessable token for a public download link (256 bits)."""
    return secrets.token_urlsafe(32)


class ExportShareLink(models.Model):
    """A no-login download link for one finished dataset export, e.g. for a training machine.

    Anyone with the URL can download until it expires or is revoked.
    """

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    export = models.ForeignKey(DatasetExport, on_delete=models.CASCADE, related_name='share_links')
    token = models.CharField(max_length=64, unique=True, default=generate_share_token)
    label = models.CharField(max_length=120, blank=True)
    created_by = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    download_count = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'export_share_links'
        ordering = ['-created_at']

    def is_active(self, now=None):
        from django.utils import timezone

        return self.revoked_at is None and self.expires_at > (now or timezone.now())

    def __str__(self):
        return self.label or f'Link to {self.export_id}'
