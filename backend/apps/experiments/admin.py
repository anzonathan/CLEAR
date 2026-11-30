from django.contrib import admin

from .models import DataBatch, Experiment, ExperimentRun, SweepNote

admin.site.register(DataBatch)
admin.site.register(Experiment)
admin.site.register(ExperimentRun)
admin.site.register(SweepNote)
