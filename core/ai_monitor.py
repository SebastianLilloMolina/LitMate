"""Bounded, in-process assistant health counters for the operations console."""
from collections import Counter, deque
from datetime import datetime, timezone
import json
import logging
from threading import Lock, Thread
import time
from types import SimpleNamespace


_lock = Lock()
_recent = deque(maxlen=200)
_last_probe = {}
_last_success = None
_probes = ('bibliografía MySQL', 'stream SSE y Redis', 'conversación', 'Ollama', 'SearXNG', 'Wikipedia',
           'RAG MySQL', 'investigador', 'traductor', 'índice semántico')
_response_states = {'answered', 'clarification', 'refused', 'unavailable', 'model_busy', 'timeout', 'stream_error'}


def record_response(status, seconds):
    status = status if status in _response_states else 'other'
    with _lock:
        _recent.append((time.monotonic(), status, round(seconds * 1000)))


def snapshot():
    with _lock:
        rows = [(status, elapsed) for when, status, elapsed in _recent if when >= time.monotonic() - 3600]
        counts = Counter(status for status, _ in rows)
        errors = sum(counts[key] for key in ('unavailable', 'model_busy', 'timeout', 'stream_error', 'other'))
        return {'checks': dict(_last_probe), 'last_success': _last_success,
                'count': len(rows), 'outcomes': sorted(counts.items()),
                'error_percent': round(100 * errors / len(rows), 1) if rows else None,
                'mean_ms': round(sum(elapsed for _, elapsed in rows) / len(rows)) if rows else None}


def _stream_probe(message, *, bibliographic=False):
    from .ai_stream_jobs import claim_finalization, discard_job, finish_finalization
    from .literary_ai_views import _progressive_response, stable_session_owner

    # A fresh, in-memory session goes through the same worker pool and Redis
    # receipt as a reader. It never reaches Django's session or quota writes.
    class ProbeSession(dict):
        modified = False

    request = SimpleNamespace(session=ProbeSession(), user=SimpleNamespace(is_authenticated=False))
    owner = stable_session_owner(request)
    started = time.monotonic()
    response = _progressive_response(request, {'turns': []}, message, {}, started, started + 5, internal=True)
    token = None
    completed = False
    claimed = False
    try:
        if not response.streaming:
            return False, False
        for raw in response.streaming_content:
            event = raw.decode()
            if event == 'data: [DONE]\n\n':
                completed = True
            elif event.startswith('data: {'):
                token = json.loads(event[6:]).get('ready', token)
        if not completed or not token:
            return False, False
        receipt = claim_finalization(token, owner)['result']['result']
        claimed = True
        diagnostics = receipt.get('diagnostics', {})
        answered = receipt['status'] == 'answered'
        if bibliographic:
            answered = answered and bool(diagnostics.get('author_local')) and bool(receipt['sources'])
        return answered, True
    finally:
        response.close()
        if token:
            if claimed:
                finish_finalization(token, owner, {})
            else:
                discard_job(token, owner)


def run_probe():
    from django.conf import settings
    from reader_accounts.production_runtime import local_json
    from .ai_budget import request_budget
    from .literary_ai import ProviderUnavailable, local_social
    from .literary_search import search_wikipedia
    from .mysql_retrieval import mysql_rag_candidates
    from .mysql_semantic import refresh
    from django.db import Error as DatabaseError, close_old_connections, connections

    checks = dict.fromkeys(_probes, False)
    checks_at = datetime.now(timezone.utc)
    logger = logging.getLogger('litmate')
    try:
        checks['bibliografía MySQL'], checks['stream SSE y Redis'] = _stream_probe('Lovecraft', bibliographic=True)
        checks['conversación'] = bool(local_social('hola'))
    except Exception as exc:
        logger.warning('IA: comprobación funcional no disponible (%s)', type(exc).__name__)

    def test(label, operation):
        try:
            checks[label] = bool(operation())
        except (OSError, ValueError, TypeError, RuntimeError, DatabaseError, ProviderUnavailable) as exc:
            logger.warning('IA: comprobación de %s no disponible (%s)', label, type(exc).__name__)

    llama_url = getattr(settings, 'LITMATE_CHAT_LLAMA_CPP_URL', '')
    if llama_url:
        checks.pop('Ollama', None)
        test('llama.cpp', lambda: any(model.get('id') == settings.LITMATE_LOCAL_MODEL
             for model in local_json(llama_url, '/v1/models').get('data', [])))
    else:
        test('Ollama', lambda: any(model.get('name') == settings.LITMATE_LOCAL_MODEL
             for model in local_json(settings.LITMATE_OLLAMA_URL, '/api/tags').get('models', [])))
    test('SearXNG', lambda: local_json(settings.LITMATE_SEARXNG_URL, '/healthz'))
    try:
        with request_budget(time.monotonic() + 6):
            test('Wikipedia', lambda: search_wikipedia('Orgullo y prejuicio Jane Austen', languages=('es',)))
    except TimeoutError:
        pass
    def query(statement):
        try:
            close_old_connections()
            with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
                cursor.execute(statement)
                return cursor.fetchone()[0]
        finally:
            close_old_connections()

    def translator_recent():
        stamp = int((settings.PRODUCTION.runtime / 'translator.health').read_text(encoding='ascii'))
        return 0 <= time.time() - stamp < 180 and query("""SELECT NOT EXISTS(SELECT 1 FROM cmu_translation
            WHERE status='running' AND available<UTC_TIMESTAMP()-INTERVAL 3 MINUTE)""")

    try:
        test('RAG MySQL', lambda: any(source.get('work_title') == 'Alice Adams'
             for source in mysql_rag_candidates('Virgil Adams injured wife Alice Mildred Palmer')))
    finally:
        close_old_connections()
    test('investigador', lambda: query("""SELECT (paused OR EXISTS(SELECT 1 FROM research_attempt
         WHERE attempted>CURRENT_TIMESTAMP()-INTERVAL 3 MINUTE)) FROM research_control WHERE id=1"""))
    test('traductor', translator_recent)
    test('índice semántico', lambda: refresh() and query("""SELECT
         COALESCE(MAX(indexed_at)>CURRENT_TIMESTAMP()-INTERVAL 4 MINUTE,0)
         OR NOT EXISTS(SELECT 1 FROM cmu_plot p LEFT JOIN cmu_semantic s USING(article_id)
           WHERE p.work_id IS NOT NULL AND CHAR_LENGTH(p.original_plot)>=60 AND s.article_id IS NULL)
         FROM cmu_semantic"""))
    global _last_probe, _last_success
    with _lock:
        _last_probe = {'at': checks_at, 'services': tuple(checks.items())}
        if all(checks.values()):
            _last_success = checks_at
    if not all(checks.values()):
        logger.warning('IA: controles fallidos: %s', ', '.join(key for key, ok in checks.items() if not ok))


def start_monitor():
    def monitor():
        while True:
            try:
                run_probe()
                _preload_chat_if_cold()
            except Exception as exc:
                logging.getLogger('litmate').warning('IA: monitor no disponible (%s)', type(exc).__name__)
            time.sleep(180)

    Thread(target=monitor, name='litmate-ai-health', daemon=True).start()


def _preload_chat_if_cold():
    """Conserva el contexto del chat y renueva su carga antes de que caduque."""
    import secrets
    from datetime import datetime, timedelta, timezone
    from django.conf import settings
    from reader_accounts.production_runtime import local_json
    from .ai_concurrency import acquire, release
    from .ai_http import local_origin, read_json_url
    from .local_llm import OllamaJSON

    if getattr(settings, 'LITMATE_CHAT_LLAMA_CPP_URL', ''):
        return
    base = local_origin(settings.LITMATE_OLLAMA_URL)
    model = settings.LITMATE_LOCAL_MODEL
    loaded = local_json(base, '/api/ps').get('models', [])
    current = next((row for row in loaded if row.get('name') == model), None)
    if current is None and any(row.get('size_vram', 0) > 0 for row in loaded):
        return
    if current is not None:
        try:
            expires = datetime.fromisoformat(current['expires_at'].replace('Z', '+00:00'))
            if expires - datetime.now(timezone.utc) > timedelta(minutes=4):
                return
        except (KeyError, TypeError, ValueError, AttributeError):
            return
    key = 'litmate_local_inference_lock'
    owner = secrets.token_hex(16)
    preload_timeout = getattr(settings, 'LITMATE_LOCAL_PRELOAD_SECONDS', 15)
    if not acquire(key, owner, preload_timeout + 15):
        return
    try:
        context = min(8192, settings.LITMATE_LOCAL_CONTEXT)
        OllamaJSON(base, timeout=15, context=context).inspect_model(model)
        read_json_url(base + '/api/generate', payload={'model': model, 'prompt': '', 'stream': False,
                      'keep_alive': '20m', 'options': {'num_ctx': context}},
                      headers={'Content-Type': 'application/json'}, timeout=preload_timeout, local=True)
    finally:
        release(key, owner)
