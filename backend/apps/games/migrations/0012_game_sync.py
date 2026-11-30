from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('games', '0011_exportsharelink'),
    ]

    operations = [
        migrations.AddField(
            model_name='game',
            name='sync',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
