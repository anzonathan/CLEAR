from rest_framework.routers import DefaultRouter

from django.urls import path, re_path

from .views import AnnotationJobViewSet, CycleDetailView, CycleListView, CycleReportView, ExportShareDownloadView, DatasetAnalysisViewSet, DatasetExportViewSet, DevGameViewSet, GameViewSet, StreamLiveView, StreamSettingsView

router = DefaultRouter()
router.register('games', GameViewSet, basename='games')
router.register('dev/games', DevGameViewSet, basename='dev-games')
router.register('dev/datasets', DatasetExportViewSet, basename='dev-datasets')
router.register('dev/dataset-analyses', DatasetAnalysisViewSet, basename='dev-dataset-analyses')
router.register('dev/annotations', AnnotationJobViewSet, basename='dev-annotations')

urlpatterns = [
    re_path(r'^share/datasets/(?P<token>[A-Za-z0-9_-]{20,64})/?$', ExportShareDownloadView.as_view(), name='export-share-download'),
    path('dev/stream-settings/', StreamSettingsView.as_view(), name='stream-settings'),
    path('dev/cycles/', CycleListView.as_view(), name='cycles'),
    path('dev/cycles/report/', CycleReportView.as_view(), name='cycles-report'),
    re_path(r'^dev/cycles/(?P<cycle_id>[A-Za-z0-9_.-]{1,64})/$', CycleDetailView.as_view(), name='cycle-detail'),
    path('dev/stream-settings/live/', StreamLiveView.as_view(), name='stream-live'),
] + router.urls
