"""Páginas de producción sin previsualizaciones de la demo ni pagos aparentes."""
import json
import re
from django.conf import settings
from django.db import connections, DatabaseError
from django.http import JsonResponse, Http404, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe
from core.public_audio import serve_cached_audio
from .contact import contact


@require_safe
@never_cache
def live(request):
    return JsonResponse({'status':'ok'})


@require_safe
@never_cache
def ready(request):
    from .production_runtime import local_json
    try:
        with connections['accounts'].cursor() as cursor:
            cursor.execute('SELECT 1 FROM auth_user LIMIT 1')
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT id FROM core_libro LIMIT 1')
        alias = getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', '')
        if alias:
            with connections[alias].cursor() as cursor:
                cursor.execute('SELECT id FROM research_control WHERE id=1')
                if cursor.fetchone() != (1,):
                    return JsonResponse({'status': 'unavailable'}, status=503)
        memory_alias = getattr(settings, 'LITMATE_MYSQL_MEMORY_ALIAS', '')
        if memory_alias:
            with connections[memory_alias].cursor() as cursor:
                cursor.execute('SELECT work_id FROM mem_memory_works LIMIT 1')
                if not cursor.fetchone():
                    return JsonResponse({'status':'unavailable'}, status=503)
        model = local_json(settings.LITMATE_OLLAMA_URL, '/api/tags')
        if not any(entry.get('name') == settings.LITMATE_LOCAL_MODEL for entry in model.get('models', [])):
            return JsonResponse({'status': 'unavailable'}, status=503)
    except (DatabaseError, OSError, ValueError, TypeError):
        return JsonResponse({'status':'unavailable'},status=503)
    try:
        local_json(settings.LITMATE_SEARXNG_URL, '/healthz')
    except (OSError, ValueError, TypeError):
        return JsonResponse({'status': 'degraded'})
    return JsonResponse({'status':'ok'})


def unavailable(request, **kwargs):
    raise Http404




@require_POST
def tracking_disabled(request):
    return JsonResponse({'status':'ok','tracked':False})


@require_POST
def voice(request):
    from core.literary_ai_views import voice_query
    response=voice_query(request)
    if response.status_code==200:
        data=json.loads(response.content)
        url=data.get('audio_url') or ''
        if re.fullmatch(r'/media/tts_cache/miku_[a-f0-9]{64}\.mp3',url):
            request.session['production_audio']=(request.session.get('production_audio',[])+[url])[-20:]
    return response


@require_safe
def own_audio(request,name):
    if '/media/tts_cache/'+name not in request.session.get('production_audio',[]):
        raise Http404
    return serve_cached_audio(request,name)
