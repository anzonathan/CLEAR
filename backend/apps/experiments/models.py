"""Training-volume and capture-quality sweep: data batches, experiments, their runs, comments.

A *batch* is one set of collected data (a recorded clip, a TrackNet slice, a Roboflow
export) with its source, capture quality, phone holder, split and free-text labels. An
*experiment* picks train batches with a filter and keeps the pool size from that moment,
so later batches do not change old results. Each experiment has one *run* per training
fraction (10 to 100% of the pool), scored on the fixed val, test and unseen splits.
A *detector model* is a set of weights: pretrained ones are the 0% baseline, fine-tuned
ones point at the run that made them, and one of them can be the live games' detector.
"""

import secrets

from django.db import models


def generate_id():
    return secrets.token_urlsafe(16)[:21]


class DataBatch(models.Model):
    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    name = models.CharField(max_length=160)
    source = models.CharField(max_length=20, default='ucu')
    capture = models.CharField(max_length=40, blank=True)
    holder = models.CharField(max_length=20, blank=True)
    split = models.CharField(max_length=12, default='unassigned')
    labels = models.JSONField(default=list, blank=True)

    sessions = models.PositiveIntegerField(null=True, blank=True)
    ball_frames = models.PositiveIntegerField(null=True, blank=True)
    player_frames = models.PositiveIntegerField(null=True, blank=True)
    bounces = models.PositiveIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True)

    # Set for batches imported from a recorded clip: "game_id|end|segment_id" and the
    # clip ref {game_id, end, segment_id}. game_id doubles as the session, for leak checks.
    clip_key = models.CharField(max_length=120, unique=True, null=True, blank=True)
    clip_ref = models.JSONField(null=True, blank=True)
    # Set for batches imported from an Annotate job made from an uploaded video (no game).
    annotation_job_id = models.CharField(max_length=32, blank=True)
    # Values the last import wrote. A re-import only refreshes a field that still holds
    # this value, so a hand edit is never overwritten.
    imported = models.JSONField(default=dict, blank=True)
    # Classes this batch's labels cover ('ball', 'player'). Training only uses batches that
    # label every class it trains, so an unlabelled ball is never taught as background.
    labelled = models.JSONField(default=list, blank=True)
    # Public sets uploaded as files (apps.experiments.public_sets): '' for other batches.
    set_status = models.CharField(max_length=12, blank=True)  # downloading | processing | ready | failed
    set_error = models.TextField(blank=True)

    created_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sweep_batches'
        ordering = ['created_at']

    def __str__(self):
        return self.name


class DetectorModel(models.Model):
    """A set of detector weights you can score, compare and use in live games.

    *Pretrained* weights (e.g. yolov8s.pt) are scored as they are on the fixed splits; that
    score is the 0% point of every experiment that starts from them. *Fine-tuned* weights
    come from one experiment run (``experiment`` + ``fraction``) and take their scores from
    that run, so a benchmark compares them with their base on the same splits.
    """

    KIND_CHOICES = [('pretrained', 'Pretrained'), ('finetuned', 'Fine-tuned')]

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    name = models.CharField(max_length=160)
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default='pretrained')
    # Path on the server, absolute or relative to the backend folder (e.g. models/clear_ball_v2.pt).
    weights = models.CharField(max_length=500)
    imgsz = models.PositiveIntegerField(default=640)
    base = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='finetunes')
    experiment = models.ForeignKey('Experiment', on_delete=models.SET_NULL, null=True, blank=True, related_name='finetuned_models')
    fraction = models.PositiveSmallIntegerField(null=True, blank=True)
    # Scores of weights not tied to a run (pretrained, or fine-tuned elsewhere): same shape as a run's.
    metrics = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)
    # At most one: the weights live games load (apps.games.services.apply_detector_settings).
    active = models.BooleanField(default=False)
    created_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sweep_models'
        ordering = ['created_at']

    def __str__(self):
        return self.name


class Experiment(models.Model):
    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    name = models.CharField(max_length=160)
    model = models.CharField(max_length=120, blank=True)
    # The pretrained weights every run of this experiment fine-tunes from. Its own score is the 0% point.
    base_model = models.ForeignKey(DetectorModel, on_delete=models.SET_NULL, null=True, blank=True, related_name='experiments')
    # {source: [...], capture: [...], holder: [...], labels: [...]}; an empty list means any.
    filter = models.JSONField(default=dict)
    # Pool at creation: {batches, sessions, ball, player, bounces, batch_ids}
    pool = models.JSONField(default=dict)
    created_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sweep_experiments'
        ordering = ['created_at']

    def __str__(self):
        return self.name


class ExperimentRun(models.Model):
    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name='runs')
    fraction = models.PositiveSmallIntegerField()
    # Training volume at this fraction: {ball, player, bounces}
    frames = models.JSONField(default=dict)
    # {val: {metric: value}, test: {...}, unseen: {...}, run: {train_min, fps, size_mb}}
    metrics = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sweep_runs'
        ordering = ['experiment', 'fraction']
        constraints = [models.UniqueConstraint(fields=['experiment', 'fraction'], name='sweep_run_unique_fraction')]

    def __str__(self):
        return f'{self.experiment} @ {self.fraction}%'


class SweepNote(models.Model):
    """The comment under one notebook cell (key from metrics.NOTE_KEYS)."""

    key = models.CharField(max_length=40, primary_key=True)
    text = models.TextField(blank=True)
    updated_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sweep_notes'


class TrainingJob(models.Model):
    """Fine-tune an experiment's base model at each training fraction, then score every result.

    Run by apps.experiments.training, one job at a time. ``state`` holds the step list and
    how far it got, so a job paused for a live game (or stopped, or cut by a restart)
    resumes from the last finished epoch.
    """

    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('running', 'Running'),
        ('paused', 'Paused'),
        ('stopped', 'Stopped'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name='training_jobs')
    # {target, fractions, epochs_frozen, epochs_full, freeze, imgsz, batch, patience, seed, f1_px, rescore_base}
    params = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='queued')
    # {steps: [...], index, train_s: {fraction: seconds}, counts: {...}}
    state = models.JSONField(default=dict, blank=True)
    # What runs now: {step, fraction, phase, epoch, epochs}
    current = models.JSONField(default=dict, blank=True)
    message = models.CharField(max_length=300, blank=True)
    error = models.TextField(blank=True)
    stop_requested = models.BooleanField(default=False)
    # Lease: the runner that owns the job touches this every few seconds. Another runner
    # (another thread or worker process) takes the job only once it is stale.
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'sweep_training_jobs'
        ordering = ['-created_at']

    def __str__(self):
        return f'Training {self.experiment} ({self.status})'


def generate_share_token():
    """Unguessable token for a public report link (256 bits)."""
    return secrets.token_urlsafe(32)


class SweepShareLink(models.Model):
    """A no-login link to the whole sweep as one report, e.g. for an LLM to write it up.

    Anyone with the URL can read it until it expires or is revoked. Player names are left
    out unless ``include_names`` is set.
    """

    id = models.CharField(max_length=32, primary_key=True, default=generate_id)
    token = models.CharField(max_length=64, unique=True, default=generate_share_token)
    label = models.CharField(max_length=120, blank=True)
    include_names = models.BooleanField(default=False)
    created_by = models.ForeignKey('users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    use_count = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'sweep_share_links'
        ordering = ['-created_at']

    def is_active(self, now=None):
        from django.utils import timezone

        return self.revoked_at is None and self.expires_at > (now or timezone.now())

    def __str__(self):
        return self.label or f'Sweep report link {self.id}'
