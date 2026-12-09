"""Run bounded bibliographic work without accessing reader databases."""
import argparse
import json
import os
import time
from pathlib import Path
from functools import partial
from threading import Event, Thread

import django
import pymysql

from .research_connection import open_mysql
from .storage_policy import forbid_sqlite


def interactive_search_pending():
    from django.core.cache import caches
    from redis.exceptions import RedisError

    store = caches['default']
    key = store.make_key('sse:active')
    try:
        redis = store._cache.get_client(key, write=True)
        return bool(redis.zcount(key, f'({int(time.time() * 1000)}', '+inf'))
    except RedisError:
        return True  # Defer background network requests if chat state is unknown.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    forbid_sqlite()
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'deploy.linux.knowledge_settings')
    django.setup()
    from core.ai_concurrency import lease_active
    from core.mysql_catalogue_worker import EXTERNAL_FOCUS, process_external, process_local, register_scope

    presentation = Path('/app/data/production/presentacion.activa')
    operator_pause = Event()
    operator_pause.set()
    scope = Path('/app/data/production/catalogue_scope_r26.json')
    rows = json.loads(scope.read_text(encoding='utf-8'))
    if not rows or len(rows) != len({row[0] for row in rows}):
        raise ValueError('Empty or duplicate catalogue inventory')
    inventory = {row[0]: row[1:] for row in rows}

    connect = partial(open_mysql, 'worker')
    with connect() as db:
        with db.cursor() as cursor:
            cursor.execute("SELECT id FROM research_job WHERE requirement='local_profile'")
            registered = {identifier for identifier, in cursor}
    unregistered = [row for row in rows if row[0] not in registered]
    offset = 0
    next_external = 0
    passes = 0
    external_cycles = 0

    def pause_reason():
        if presentation.is_file():
            return 'presentation_paused'
        if operator_pause.is_set():
            return 'paused'
        if lease_active('litmate_local_inference_lock'):
            return 'active_chat_inference'
        return ''

    def can_research():
        return not pause_reason()

    def can_research_externally():
        return can_research() and not interactive_search_pending()

    if not args.once:
        Thread(target=index_corpus, args=(connect, can_research), daemon=True,
               name='litmate-mysql-semantic').start()
        Thread(target=analyze_library, args=(connect, can_research), daemon=True,
               name='litmate-narrative-analysis').start()
    while True:
        delay = 30
        result = {}
        try:
            started = time.monotonic()
            with connect() as db:
                with db.cursor() as cursor:
                    cursor.execute('SELECT paused,interval_seconds,focus FROM research_control WHERE id=1')
                    paused, delay, focus = cursor.fetchone()
                (operator_pause.set if paused else operator_pause.clear)()
                reason = pause_reason()
                if reason:
                    result = {'status': reason}
                else:
                    pending = unregistered[offset:offset+512]
                    if pending and can_research():
                        register_scope(db, pending)
                        offset += len(pending)
                    result = {'status': 'incremental', 'scope': len(inventory),
                              'registered': len(registered)+offset,
                              **process_local(db, inventory, can_research, prioritize=passes % 4 != 0)}
                    passes += 1
            if not reason and time.monotonic() >= next_external and can_research_externally():
                preferred = focus or EXTERNAL_FOCUS[external_cycles % len(EXTERNAL_FOCUS)]
                external = process_external(connect, inventory, can_research_externally, preferred=preferred)
                external_cycles += 1
                result['external'] = external
                status = external['status'].removeprefix('exhausted_')
                next_external = time.monotonic() + (60 if status in {'rate_limited', 'cooldown', 'timeout',
                                                                    'unavailable'} else 0)
            result['seconds'] = round(time.monotonic()-started, 3)
            print(json.dumps(result), flush=True)
        except (OSError, pymysql.MySQLError) as exc:
            print(json.dumps({'status': 'unavailable', 'class': type(exc).__name__}), flush=True)
            delay = 60
            if args.once:
                raise
        if args.once:
            break
        time.sleep(min(delay, 5) if result.get('status') == 'presentation_paused' else delay)


def index_corpus(connect, allowed):
    from core.literary_ai import ProviderUnavailable
    from core.mysql_semantic import index_batch, index_library_batch, make_embedder, recover_unindexed

    embedder = make_embedder()
    checked_short_plots = False
    while True:
        try:
            if not allowed():
                time.sleep(5)
                continue
            indexed = index_batch(connect, embedder, allowed)
            if not indexed and not checked_short_plots and allowed():
                indexed = recover_unindexed(connect, embedder, allowed)
                checked_short_plots = True
            indexed = indexed or index_library_batch(connect, embedder, allowed)
            if indexed:
                time.sleep(.65)
            else:
                time.sleep(20)
        except (OSError, ValueError, pymysql.MySQLError, ProviderUnavailable) as exc:
            print(json.dumps({'semantic': 'retry', 'class': type(exc).__name__}), flush=True)
            time.sleep(60)


def analyze_library(connect, allowed):
    from core.mysql_narrative import process_one
    from core.mysql_narrative_graph import process_one as process_graph

    while True:
        try:
            if not allowed():
                time.sleep(5)
                continue
            delay = 2 if process_one(connect, allowed) or process_graph(connect, allowed) else 30
        except (OSError, ValueError, pymysql.MySQLError) as exc:
            print(json.dumps({'narrative': 'retry', 'class': type(exc).__name__}), flush=True)
            delay = 60
        time.sleep(delay)


if __name__ == '__main__':
    main()
