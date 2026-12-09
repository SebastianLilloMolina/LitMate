"""Coordinación local entre procesos, independiente de las tablas de Django.

SQLite sólo contiene hashes de contadores y leases, nunca mensajes ni claves.
Para varias máquinas se puede elegir Redis como backend mediante CACHE_URL.
"""
import sqlite3
import time
import logging
from collections import deque
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Condition, local
from uuid import uuid4
from django.conf import settings
from django.core.cache import cache


_inference_queue = deque()
_inference_condition = Condition()
_inference_owner = local()
INFERENCE_LOCK = 'litmate_local_inference_lock'
logger = logging.getLogger('litmate')


@contextmanager
def inference_turn(wait_seconds=45, *, reserve_seconds=12):
    """FIFO en el único proceso web y lease compartido con tareas de fondo."""
    from .ai_budget import WorkerBusy, budget_timeout, check_budget
    from .ai_progress import emit_phase

    if getattr(_inference_owner, 'held', False):
        yield
        return
    ticket = uuid4().hex
    expires = time.monotonic() + max(0, budget_timeout(wait_seconds + reserve_seconds) - reserve_seconds)
    held = False
    announced = False
    with _inference_condition:
        _inference_queue.append(ticket)
        try:
            while True:
                check_budget()
                if _inference_queue[0] == ticket and acquire(INFERENCE_LOCK, ticket, 120):
                    held = True
                    break
                remaining = expires - time.monotonic()
                if remaining <= 0:
                    raise WorkerBusy()
                if not announced:
                    emit_phase('queued')
                    announced = True
                _inference_condition.wait(min(.25, remaining))
        finally:
            _inference_queue.remove(ticket)
            _inference_condition.notify_all()
    try:
        _inference_owner.held = True
        yield
    finally:
        _inference_owner.held = False
        if held:
            with _inference_condition:
                try:
                    release(INFERENCE_LOCK, ticket)
                except Exception:
                    logger.warning('IA: no se pudo liberar el turno local')
                finally:
                    _inference_condition.notify_all()


def _runtime_path():
    return Path(getattr(settings, 'LITMATE_AI_RUNTIME_DB',
                Path(settings.BASE_DIR) / 'data' / 'litmate_ia_runtime.sqlite3')).resolve()


def _connect(timeout=2):
    path = _runtime_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=timeout)
    db.execute('CREATE TABLE IF NOT EXISTS leases (key TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS counters (key TEXT PRIMARY KEY, amount INTEGER NOT NULL, expires REAL NOT NULL)')
    return db


def _backend():
    backend = getattr(settings, 'LITMATE_AI_LOCK_BACKEND', 'sqlite')
    if backend not in {'sqlite', 'cache', 'redis'}:
        raise ValueError('Backend de coordinación IA inválido')
    if backend == 'redis':
        config = settings.CACHES['default']
        if config.get('BACKEND') != 'django.core.cache.backends.redis.RedisCache':
            raise ValueError('Configura CACHE_URL para utilizar Redis')
    return backend


def pause_active(key):
    """Pausa técnica compartida; reutiliza leases, sin consultas ni datos privados."""
    key='provider-pause:'+key
    if _backend() in {'cache','redis'}:
        return (cache.get(key) or 0)>time.time()
    path=_runtime_path()
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.1)) as db:
        return db.execute('SELECT 1 FROM leases WHERE key=? AND expires>?',
                          (key,time.time())).fetchone() is not None


def pause_provider(key,seconds):
    """Extiende una pausa sin acortar otra vigente ni cambiar leases de trabajo."""
    if not 1<=seconds<=86400:
        raise ValueError('Duración de pausa inválida')
    key='provider-pause:'+key
    expires=time.time()+seconds
    if _backend() in {'cache','redis'}:
        expires=max(expires,cache.get(key) or 0)
        cache.set(key,expires,max(1,int(expires-time.time())+1))
        return
    with closing(_connect(timeout=.1)) as db,db:
        db.execute('INSERT INTO leases VALUES (?,?,?) ON CONFLICT(key) DO UPDATE '
                   'SET expires=MAX(leases.expires,excluded.expires)',(key,'provider-error',expires))


def rate_increment(key, timeout=120):
    if _backend() in {'cache', 'redis'}:
        if cache.add(key, 1, timeout=timeout):
            return 1
        return cache.incr(key)
    now = time.time()
    with closing(_connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM counters WHERE expires <= ?', (now,))
        db.execute('INSERT INTO counters VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET amount=amount+1',
                   (key, now + timeout))
        return db.execute('SELECT amount FROM counters WHERE key=?', (key,)).fetchone()[0]


def acquire(key, token, seconds):
    if _backend() in {'cache', 'redis'}:
        return cache.add(key, token, timeout=seconds)
    now = time.time()
    with closing(_connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM leases WHERE expires <= ?', (now,))
        cursor = db.execute('INSERT OR IGNORE INTO leases VALUES (?,?,?)', (key, token, now + seconds))
        return cursor.rowcount == 1


def lease_active(key):
    if _backend() in {'cache', 'redis'}:
        return cache.get(key) is not None
    path = _runtime_path()
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
        return db.execute('SELECT 1 FROM leases WHERE key=? AND expires>?', (key, time.time())).fetchone() is not None


def release(key, token):
    backend = _backend()
    if backend == 'redis':
        # Compare-and-delete atómico: nunca borra un lease renovado por otra petición.
        from django.core.cache import caches
        client = caches['default']._cache.get_client(key, write=True)
        real_key = caches['default'].make_key(key)
        serialized = caches['default']._cache._serializer.dumps(token)
        client.eval('if redis.call("get",KEYS[1])==ARGV[1] then return redis.call("del",KEYS[1]) else return 0 end',
                    1, real_key, serialized)
    elif backend == 'cache':
        if cache.get(key) == token:
            cache.delete(key)
    else:
        with closing(_connect()) as db, db:
            db.execute('DELETE FROM leases WHERE key=? AND owner=?', (key, token))
