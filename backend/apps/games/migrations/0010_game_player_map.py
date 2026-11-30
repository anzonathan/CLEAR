from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('games', '0009_export_versions_stroke_labels'),
    ]

    operations = [
        migrations.AddField(
            model_name='game',
            name='player_map',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='game',
            name='player_stats',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
