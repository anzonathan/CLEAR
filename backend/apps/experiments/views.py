"""Developer API for the training-volume sweep (``/api/dev/sweep/...``)."""

import json
from datetime import timedelta

from django.db.models import F
from django.http import Http404, HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.permissions import IsAdminOrDeveloper

from . import exports, metrics, public_sets, report, services, training
from .models import DataBatch, DetectorModel, Experiment, SweepNote, SweepShareLink, TrainingJob
from .services import SweepError

DEV = [IsAuthenticated, IsAdminOrDeveloper]


def _error(exc):
    return Response({'error': str(exc)}, status=exc.status)


def _body(request):
    return request.data if isinstance(request.data, dict) else {}


class MetaView(APIView):
    permission_classes = DEV

    def get(self, request):
        return Response(metrics.meta())


class BatchViewSet(viewsets.ViewSet):
    permission_classes = DEV

    def _get(self, pk):
        b = DataBatch.objects.filter(pk=pk).first()
        if b is None:
            raise Http404
        return b

    def list(self, request):
        batches = list(DataBatch.objects.all())
        ann = services.annotation_status(batches)
        return Response({
            'batches': [services.batch_data(b, ann.get(b.id)) for b in batches],
            'leaks': services.leaks([b for b in batches if b.clip_ref]),
        })

    def create(self, request):
        try:
            fields = services.clean_batch(_body(request))
        except SweepError as exc:
            return _error(exc)
        b = DataBatch.objects.create(created_by=request.user, **fields)
        return Response(services.batch_data(b), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        b = self._get(pk)
        try:
            fields = services.clean_batch(_body(request), partial=True)
        except SweepError as exc:
            return _error(exc)
        for k, v in fields.items():
            setattr(b, k, v)
        b.save()
        return Response(services.batch_data(b))

    def destroy(self, request, pk=None):
        b = self._get(pk)
        if b.set_status in ('downloading', 'processing'):
            return Response({'error': 'Wait until the set has finished processing.'}, status=409)
        if b.set_status:
            import shutil

            shutil.rmtree(public_sets.set_dir(b.id), ignore_errors=True)
        b.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'], url_path='import')
    def import_clips(self, request):
        """Add a batch for every recorded clip not yet in the registry; refresh the rest."""
        try:
            return Response(services.import_clips(request.user))
        except SweepError as exc:
            return _error(exc)

    @action(detail=False, methods=['post'])
    def label(self, request):
        """``{ids: [...], label, remove?: bool}``: add or remove one label on many batches."""
        body = _body(request)
        try:
            n = services.relabel(body.get('ids'), body.get('label'), add=not body.get('remove'))
        except SweepError as exc:
            return _error(exc)
        return Response({'changed': n})

    @action(detail=False, methods=['post'])
    def pool(self, request):
        """``{filter}`` -> pool size now and at each fraction, without saving anything."""
        try:
            p = services.pool(_body(request).get('filter'))
        except SweepError as exc:
            return _error(exc)
        return Response({
            'pool': {k: v for k, v in p.items() if k != 'batch_ids'},
            'fractions': [{'fraction': f, **services.at_fraction(p, f)} for f in metrics.FRACTIONS],
        })


class ExperimentViewSet(viewsets.ViewSet):
    permission_classes = DEV

    def _get(self, pk):
        e = Experiment.objects.prefetch_related('runs').filter(pk=pk).first()
        if e is None:
            raise Http404
        return e

    def list(self, request):
        batches = list(DataBatch.objects.all())
        exps = Experiment.objects.prefetch_related('runs').select_related('base_model')
        return Response([services.experiment_data(e, batches) for e in exps])

    def create(self, request):
        try:
            e = services.create_experiment(request.user, _body(request))
        except SweepError as exc:
            return _error(exc)
        return Response(services.experiment_data(self._get(e.pk)), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        """Rename an experiment or change its model note. The filter and pool never change."""
        e = self._get(pk)
        body = _body(request)
        if 'name' in body:
            name = ' '.join(str(body.get('name') or '').split())[:160]
            if not name:
                return Response({'error': 'An experiment needs a name.'}, status=400)
            e.name = name
        if 'model' in body:
            e.model = ' '.join(str(body.get('model') or '').split())[:120]
        e.save()
        return Response(services.experiment_data(e))

    def destroy(self, request, pk=None):
        self._get(pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def results(self, request, pk=None):
        """``{fraction, split, metrics: {key: value|null}}``: merge into one run.

        ``metrics`` may also be a whole evaluation_metrics.json from scripts/evaluate.py.
        """
        e = self._get(pk)
        body = _body(request)
        try:
            run = services.run_for(e, body.get('fraction'))
            out = services.set_results(run, body.get('split'), body.get('metrics'))
        except SweepError as exc:
            return _error(exc)
        return Response({'saved': out['saved'], 'ignored': out['ignored'], 'run': services.run_data(out['run'])})


class DetectorModelViewSet(viewsets.ViewSet):
    """Detector weights: pretrained baselines, fine-tuned results, and the live games' detector."""

    permission_classes = DEV

    def _get(self, pk):
        m = DetectorModel.objects.select_related('base', 'experiment').filter(pk=pk).first()
        if m is None:
            raise Http404
        return m

    def list(self, request):
        models = DetectorModel.objects.select_related('base', 'experiment')
        return Response({'models': [services.model_data(m) for m in models], 'benchmark': services.benchmark()})

    def create(self, request):
        try:
            m = services.save_model(request.user, _body(request))
        except SweepError as exc:
            return _error(exc)
        return Response(services.model_data(m), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        try:
            m = services.save_model(request.user, _body(request), self._get(pk))
        except SweepError as exc:
            return _error(exc)
        return Response(services.model_data(m))

    def destroy(self, request, pk=None):
        self._get(pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def activate(self, request, pk=None):
        """Use these weights for live games and previews from the next one that starts."""
        try:
            m = services.activate(self._get(pk))
        except SweepError as exc:
            return _error(exc)
        return Response(services.model_data(m))

    @action(detail=False, methods=['post'])
    def deactivate(self, request):
        """Go back to the server's default weights (CLEAR_YOLO_WEIGHTS)."""
        services.deactivate_all()
        return Response({'active': None})

    @action(detail=True, methods=['post'])
    def results(self, request, pk=None):
        """``{split, metrics}``: scores of weights not tied to a run (e.g. a pretrained baseline)."""
        m = self._get(pk)
        if m.kind == 'finetuned' and m.experiment_id:
            return Response({'error': 'This model takes its scores from its run. Edit them in the results grid.'}, status=409)
        body = _body(request)
        try:
            out = services.set_results(m, body.get('split'), body.get('metrics'))
        except SweepError as exc:
            return _error(exc)
        return Response({'saved': out['saved'], 'ignored': out['ignored'], 'model': services.model_data(self._get(pk))})


class TrainingViewSet(viewsets.ViewSet):
    """Training tab: queue a sweep, watch it, stop or resume it."""

    permission_classes = DEV

    def _get(self, pk):
        job = TrainingJob.objects.select_related('experiment__base_model').filter(pk=pk).first()
        if job is None:
            raise Http404
        return job

    def list(self, request):
        training.ensure_runner()
        jobs = TrainingJob.objects.select_related('experiment__base_model')[:50]
        return Response({'jobs': [training.job_data(j) for j in jobs], 'gpu_busy': training.gpu_busy()})

    def create(self, request):
        """``{experiment, params: {target, fractions, epochs_frozen, epochs_full, imgsz, batch, ...}}``"""
        try:
            job = training.create_job(request.user, _body(request))
        except SweepError as exc:
            return _error(exc)
        return Response(training.job_data(job), status=status.HTTP_201_CREATED)

    def retrieve(self, request, pk=None):
        training.ensure_runner()
        return Response(training.job_data(self._get(pk), detail=True))

    def destroy(self, request, pk=None):
        job = self._get(pk)
        if job.status in ('running', 'paused'):
            return Response({'error': 'Stop the job before deleting it.'}, status=409)
        job.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def stop(self, request, pk=None):
        job = self._get(pk)
        if job.status == 'queued':
            job.status, job.message = 'stopped', 'Stopped before it started.'
            job.save(update_fields=['status', 'message'])
        elif job.status in ('running', 'paused'):
            job.stop_requested = True
            job.save(update_fields=['stop_requested'])
        return Response(training.job_data(job))

    @action(detail=True, methods=['post'])
    def resume(self, request, pk=None):
        """Queue a stopped or failed job again; it continues from its last finished step and epoch."""
        job = self._get(pk)
        if job.status not in ('stopped', 'failed'):
            return Response({'error': 'Only a stopped or failed job can be resumed.'}, status=409)
        job.status, job.message, job.error, job.stop_requested, job.finished_at = 'queued', '', '', False, None
        job.save()
        training.ensure_runner()
        return Response(training.job_data(job))


class PublicSetView(APIView):
    """Add a public dataset as a batch: multipart ``file`` (ZIP), or JSON ``url`` (https ZIP).

    Other fields: name, source (tracknet | roboflow), split, capture, holder, labels.
    """

    permission_classes = DEV

    def post(self, request):
        body = request.data
        url = str(body.get('url') or '').strip()
        upload = request.FILES.get('file')
        if not upload and not url:
            return Response({'error': 'Attach a ZIP file or give an https URL to one.'}, status=400)
        if url and not url.startswith('https://'):
            return Response({'error': 'The URL must start with https://.'}, status=400)
        if upload and not upload.name.lower().endswith('.zip'):
            return Response({'error': 'Upload a .zip file.'}, status=400)
        fields = {k: body.get(k) for k in ('name', 'source', 'split', 'capture', 'holder', 'labels') if body.get(k) is not None}
        fields.setdefault('source', 'roboflow')
        fields.setdefault('capture', 'public')
        fields.setdefault('holder', 'none')
        fields.setdefault('split', 'train')
        fields.setdefault('name', (upload.name.rsplit('.', 1)[0] if upload else url.rsplit('/', 1)[-1])[:160] or 'Public set')
        try:
            clean = services.clean_batch(fields)
        except SweepError as exc:
            return _error(exc)
        b = DataBatch.objects.create(created_by=request.user, set_status='downloading' if url else 'processing', **clean)
        path = public_sets.upload_path(b.id)
        if upload:
            with path.open('wb') as fh:
                for chunk in upload.chunks():
                    fh.write(chunk)
        public_sets.start(b.id, path, url)
        return Response(services.batch_data(b), status=status.HTTP_202_ACCEPTED)


class NotesView(APIView):
    permission_classes = DEV

    def get(self, request):
        return Response({n.key: n.text for n in SweepNote.objects.all()})


class NoteView(APIView):
    permission_classes = DEV

    def put(self, request, key):
        if key not in metrics.NOTE_KEYS:
            raise Http404
        text = str(_body(request).get('text') or '')[:20000]
        note, _ = SweepNote.objects.get_or_create(key=key)
        note.text = text
        note.updated_by = request.user
        note.save()
        return Response({'key': key, 'text': note.text, 'updated_at': note.updated_at})


class ExportView(APIView):
    permission_classes = DEV
    KINDS = {
        'notebook': (exports.notebook, exports.NOTEBOOK_FILE, 'application/x-ipynb+json'),
        'results': (exports.results_csv, exports.RESULTS_FILE, 'text/csv'),
        'batches': (exports.batches_csv, exports.BATCHES_FILE, 'text/csv'),
        'models': (exports.models_csv, exports.MODELS_FILE, 'text/csv'),
    }

    def get(self, request, kind):
        if kind not in self.KINDS:
            raise Http404
        build, filename, ctype = self.KINDS[kind]
        resp = HttpResponse(build(), content_type=f'{ctype}; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="{filename}"'
        return resp


# ------------------------------------------------------------------ public report links
def _share_data(link):
    return {
        'id': link.id, 'label': link.label, 'include_names': link.include_names,
        'path': f'/api/share/sweep/{link.token}/',
        'created_by': link.created_by.name if link.created_by else None,
        'created_at': link.created_at, 'expires_at': link.expires_at, 'revoked_at': link.revoked_at,
        'active': link.is_active(), 'use_count': link.use_count, 'last_used_at': link.last_used_at,
    }


class ShareLinkViewSet(viewsets.ViewSet):
    """No-login links to the whole sweep as one report (Markdown, JSON, CSV)."""

    permission_classes = DEV

    def list(self, request):
        return Response([_share_data(x) for x in SweepShareLink.objects.select_related('created_by')])

    def create(self, request):
        """``{expires_days?: 1-90, label?, include_names?: bool}``"""
        body = _body(request)
        try:
            days = int(body.get('expires_days', 14))
        except (TypeError, ValueError):
            return Response({'error': 'expires_days must be a whole number.'}, status=400)
        if not 1 <= days <= 90:
            return Response({'error': 'Links can last 1 to 90 days.'}, status=400)
        link = SweepShareLink.objects.create(
            label=str(body.get('label') or '').strip()[:120], include_names=bool(body.get('include_names')),
            created_by=request.user, expires_at=timezone.now() + timedelta(days=days),
        )
        return Response(_share_data(link), status=status.HTTP_201_CREATED)

    def destroy(self, request, pk=None):
        """Revoke: the link stops working at once."""
        link = SweepShareLink.objects.filter(pk=pk).first()
        if link is None:
            raise Http404
        if link.revoked_at is None:
            link.revoked_at = timezone.now()
            link.save(update_fields=['revoked_at'])
        return Response(_share_data(link))


class PublicReportView(APIView):
    """The shared report, no login. Unknown, revoked and expired tokens all answer 404.

    ``/api/share/sweep/<token>/`` Markdown (the whole report on one page), plus
    ``report.json``, ``results.csv`` and ``batches.csv`` beside it.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    FILES = {'': 'text/markdown', 'report.md': 'text/markdown', 'report.json': 'application/json',
             'results.csv': 'text/csv', 'batches.csv': 'text/csv'}

    def get(self, request, token=None, name=''):
        link = SweepShareLink.objects.filter(token=token).first()
        if link is None or not link.is_active() or name not in self.FILES:
            return HttpResponse('This link is invalid, expired or revoked.', status=404, content_type='text/plain')
        SweepShareLink.objects.filter(pk=link.pk).update(use_count=F('use_count') + 1, last_used_at=timezone.now())
        b = report.bundle(include_names=link.include_names)
        base = request.build_absolute_uri(f'/api/share/sweep/{token}/')
        if name in ('', 'report.md'):
            body = report.markdown(b, links={'JSON (everything)': base + 'report.json', 'Results CSV': base + 'results.csv',
                                             'Batches CSV': base + 'batches.csv'})
        elif name == 'report.json':
            body = json.dumps(b, indent=1, default=str)
        elif name == 'results.csv':
            body = exports.results_csv()
        else:
            body = report.batches_csv(b)
        resp = HttpResponse(body, content_type=f'{self.FILES[name]}; charset=utf-8')
        resp['Cache-Control'] = 'private, no-store'
        resp['X-Robots-Tag'] = 'noindex, nofollow'
        return resp
