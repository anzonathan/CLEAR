import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('games', '0008_datasetanalysis'),
    ]

    operations = [
        migrations.AddField(
            model_name='datasetexport',
            name='parent',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='versions', to='games.datasetexport'),
        ),
        migrations.AddField(
            model_name='datasetexport',
            name='version',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='annotationjob',
            name='strokes',
            field=models.JSONField(default=dict),
        ),
    ]
