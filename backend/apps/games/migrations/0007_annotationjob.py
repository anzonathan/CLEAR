import apps.games.models
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('games', '0006_datasetexport'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='AnnotationJob',
            fields=[
                ('id', models.CharField(default=apps.games.models.generate_id, max_length=32, primary_key=True, serialize=False)),
                ('name', models.CharField(blank=True, max_length=160)),
                ('source', models.JSONField(default=dict)),
                ('video_path', models.CharField(max_length=500)),
                ('start_frame', models.PositiveIntegerField(default=0)),
                ('end_frame', models.PositiveIntegerField(blank=True, null=True)),
                ('step', models.PositiveIntegerField(default=2)),
                ('prelabel', models.BooleanField(default=True)),
                ('status', models.CharField(choices=[('queued', 'Queued'), ('running', 'Preparing'), ('ready', 'Ready'), ('failed', 'Failed')], default='queued', max_length=10)),
                ('progress', models.CharField(blank=True, max_length=200)),
                ('error', models.TextField(blank=True)),
                ('fps', models.FloatField(default=30.0)),
                ('width', models.PositiveIntegerField(default=0)),
                ('height', models.PositiveIntegerField(default=0)),
                ('frames', models.JSONField(default=list)),
                ('prelabels', models.JSONField(default=dict)),
                ('labels', models.JSONField(default=dict)),
                ('calibration', models.JSONField(default=dict)),
                ('probes', models.JSONField(default=list)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'db_table': 'annotation_jobs',
                'ordering': ['-created_at'],
            },
        ),
    ]
