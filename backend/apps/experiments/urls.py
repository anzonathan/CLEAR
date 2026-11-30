from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    BatchViewSet, DetectorModelViewSet, ExperimentViewSet, ExportView, MetaView, NoteView, NotesView, PublicSetView,
    TrainingViewSet,
)

router = DefaultRouter()
router.register('dev/sweep/batches', BatchViewSet, basename='sweep-batches')
router.register('dev/sweep/experiments', ExperimentViewSet, basename='sweep-experiments')
router.register('dev/sweep/models', DetectorModelViewSet, basename='sweep-models')
router.register('dev/sweep/training', TrainingViewSet, basename='sweep-training')

urlpatterns = [
    path('dev/sweep/meta/', MetaView.as_view(), name='sweep-meta'),
    path('dev/sweep/sets/', PublicSetView.as_view(), name='sweep-sets'),
    path('dev/sweep/notes/', NotesView.as_view(), name='sweep-notes'),
    path('dev/sweep/notes/<slug:key>/', NoteView.as_view(), name='sweep-note'),
    path('dev/sweep/export/<slug:kind>/', ExportView.as_view(), name='sweep-export'),
] + router.urls
