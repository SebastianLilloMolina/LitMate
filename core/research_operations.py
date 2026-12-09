"""Durable, aggregate-only controls shared by the researcher and admin."""
import json
import re
import shutil
import time
from datetime import datetime, timezone

from . import literary_memory as memory
from .literary_learning import EVIDENCE_GAPS


CONTROL_KEY = 'research_control_v1'
CYCLES_KEY = 'research_cycles_v1'
HOURLY_KEY = 'research_hours_v1'
FOCUS = {'all': (), 'summary': ('summary',), 'characters': ('characters',),
         'metadata': ('metadata',)}


def _read(db, key, default):
    row = db.execute('SELECT value FROM memory_meta WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _set(db, key, value):
    db.execute('INSERT INTO memory_meta(key,value) VALUES (?,?) ON CONFLICT(key) '
               'DO UPDATE SET value=excluded.value', (key, memory._json(value)))


def controls(*, database=None):
    with memory._connection(database) as db:
        return _read(db, CONTROL_KEY, {}) if db else {}


def manage(action, values, *, database=None):
    if action == 'prioritize':
        from .continuous_knowledge import queue_gap
        identifier, requirement = values.get('work_id', ''), values.get('requirement', '')
        if not re.fullmatch(r'litmate:[a-f0-9]{24}', identifier) or requirement not in {
                'summary', 'characters', 'metadata'}:
            raise ValueError('Selecciona una obra existente y un tipo de búsqueda.')
        if not queue_gap(identifier, requirement, 'insufficient_evidence', priority=100, database=database):
            raise ValueError('La obra no existe o carece de identidad comprobable.')
        return 'Investigación priorizada.'
    if action not in {'pause', 'resume', 'configure', 'retry'}:
        raise ValueError('Acción desconocida.')
    with memory._connection(database, write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        state = _read(db, CONTROL_KEY, {})
        if action == 'retry':
            count = db.execute("UPDATE memory_jobs SET status='pending',attempts=0,not_before=? "
                "WHERE job_id IN (SELECT job_id FROM memory_jobs WHERE status='review' "
                "AND last_error IN ('timeout','unavailable','rate_limited','budget_exhausted','cooldown') "
                'ORDER BY not_before LIMIT 50)', (time.time(),)).rowcount
            return f'{count} tareas con errores transitorios volvieron a la cola.'
        if action == 'configure':
            settings = {}
            for name, minimum, maximum in [('max_jobs', 1, 6), ('max_seconds', 10, 45),
                                            ('min_free_gb', 3, 50), ('max_rss_mb', 128, 300)]:
                try:
                    value = int(values.get(name, ''))
                except (TypeError, ValueError):
                    raise ValueError('Los límites deben ser números enteros.') from None
                if not minimum <= value <= maximum:
                    raise ValueError(f'Valor fuera de intervalo para {name} ({minimum}–{maximum}).')
                settings[name] = value
            if values.get('focus') not in FOCUS:
                raise ValueError('Prioridad desconocida.')
            state.update(**settings, focus=values['focus'])
        else:
            state['paused'] = action == 'pause'
        _set(db, CONTROL_KEY, state)
        return 'Configuración guardada para el siguiente ciclo.'


def record_cycle(report, *, database=None):
    batch = report.get('batch', {})
    cycle = {key: report.get(key) for key in ('seconds', 'cpu_seconds', 'stopped', 'process')}
    cycle.update(at=time.time(), jobs=len(batch.get('jobs', [])),
                 completed=batch.get('completed', 0), stored=batch.get('stored', 0),
                 changed=sum(job.get('changed', 0) for job in batch.get('jobs', [])),
                 reused=batch.get('reused', 0),
                 outcomes=[{key: job[key] for key in ('provider', 'status', 'upstream') if key in job}
                           for job in batch.get('jobs', []) if job.get('lease_current')],
                 provider_counts={provider: sum(job.get('provider') == provider for job in batch.get('jobs', []))
                                  for provider in sorted(memory.PROVIDERS)})
    with memory._connection(database, write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        cycles = _read(db, CYCLES_KEY, [])
        _set(db, CYCLES_KEY, [cycle, *cycles[:179]])
        hour = int(cycle['at'] // 3600)
        totals = {key: value for key, value in _read(db, HOURLY_KEY, {}).items()
                  if int(key) >= hour - 168}
        bucket = totals.setdefault(str(hour), {'jobs':0, 'completed':0, 'changed':0, 'reused':0})
        for key in bucket:
            bucket[key] += cycle[key]
        _set(db, HOURLY_KEY, totals)


def _date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc) if stamp else None


def dashboard(*, database=None):
    database = memory._path(database)
    now = time.time()
    with memory._connection(database) as db:
        if db is None:
            return {'available': False}
        cycle_store = _read(db, CYCLES_KEY, [])
        state = _read(db, CONTROL_KEY, {})
        state = {'max_jobs': 4, 'max_seconds': 27, 'min_free_gb': 3, 'max_rss_mb': 256,
                 'focus': 'all', **state}
        counts = db.execute(
            "SELECT COUNT(*),COUNT(DISTINCT author_key),"
            "SUM(json_array_length(COALESCE(json_extract(record,'$.categories'),'[]'))>0),"
            "SUM(json_extract(record,'$.year') GLOB '[0-9][0-9][0-9][0-9]') FROM memory_works"
        ).fetchone()
        narrative = dict(db.execute(
            'SELECT a.topic,COUNT(DISTINCT a.work_id) FROM memory_assertions a '
            'JOIN memory_sources s ON a.source_id=s.source_id WHERE s.expires_at>? '
            "AND a.topic IN ('plot','summary','characters','relationships','events') GROUP BY a.topic", (now,)))
        coverage = db.execute(
            'WITH narrative AS (SELECT a.work_id,'
            "MAX(a.topic IN ('plot','summary')) AS plot,MAX(a.topic='characters') AS cast,"
            "MAX(a.topic='plot' AND json_extract(a.record,'$.scope') IN "
            "('development_excerpt','sequential_excerpt')) AS development "
            'FROM memory_assertions a JOIN memory_sources s USING(source_id) WHERE s.expires_at>? '
            "AND a.topic IN ('plot','summary','characters') GROUP BY a.work_id) "
            'SELECT COUNT(*),SUM(n.plot),SUM(n.development), '
            "SUM(n.development AND n.cast AND json_extract(w.record,'$.year') GLOB '[0-9][0-9][0-9][0-9]' "
            "AND json_array_length(json_extract(w.record,'$.categories'))>0) "
            'FROM narrative n JOIN memory_works w USING(work_id)', (now,)).fetchone()
        characters = db.execute(
            "SELECT COUNT(*) FROM memory_entities WHERE entity_type='character'"
        ).fetchone()[0]
        active = db.execute(
            'SELECT w.work_id,w.record,j.requirement,j.provider FROM memory_jobs j '
            'JOIN memory_works w USING(work_id) WHERE j.status=? AND j.lease_until>? LIMIT 10',
            ('running', now)).fetchall()
        jobs = dict(db.execute('SELECT status,COUNT(*) FROM memory_jobs GROUP BY status'))
        reasons = dict(db.execute('SELECT last_error,COUNT(*) FROM memory_jobs '
                                  "WHERE last_error<>'' GROUP BY last_error"))
        retries = db.execute('SELECT COALESCE(SUM(MAX(attempts-1,0)),0) FROM memory_jobs').fetchone()[0]
        scan = {}
        cursor_row = db.execute("SELECT value FROM memory_meta WHERE key='continuous_cursor'").fetchone()
        scan['position'] = db.execute('SELECT COUNT(*) FROM memory_works WHERE work_id<=?',
                                     (cursor_row[0],)).fetchone()[0] if cursor_row else 0
        passes = db.execute("SELECT value FROM memory_meta WHERE key='continuous_passes'").fetchone()
        scan['passes'] = int(passes[0]) if passes else 0
        totals = _read(db, HOURLY_KEY, {})
        spanish = db.execute(
            'SELECT COUNT(DISTINCT a.work_id) FROM memory_assertions a JOIN memory_sources s USING(source_id) '
            "WHERE s.expires_at>? AND a.topic='plot' AND s.provider IN ('curated','wikipedia') "
            "AND (json_extract(s.record,'$.language')='es' OR s.url LIKE 'https://es.wikipedia.org/%')", (now,)
        ).fetchone()[0]
        providers = list(db.execute("SELECT provider,SUM(verified),SUM(failures) FROM memory_usage "
                                    "WHERE provider<>'' GROUP BY provider"))
        recent = db.execute(
            'SELECT w.work_id,w.record,MAX(s.verified_at) AS at FROM memory_sources s '
            'JOIN memory_works w USING(work_id) WHERE s.expires_at>? '
            "AND s.policy IN ('wikipedia-cc-by-sa-4.0-v1','cmu-books-cc-by-sa-3.0-us-v1') "
            'GROUP BY w.work_id ORDER BY at DESC LIMIT 12', (now,)).fetchall()
        stats = [db.execute('SELECT COUNT(DISTINCT s.work_id) FROM memory_sources s '
                    'JOIN memory_assertions a USING(source_id) WHERE s.verified_at>? AND s.expires_at>? '
                    "AND a.topic IN ('plot','summary','characters','relationships','events')", (now-seconds, now)
                 ).fetchone()[0] for seconds in (3600, 86400, 604800)]
    last = cycle_store[0] if cycle_store else {}
    hour = [item for item in cycle_store if item['at'] > now-3600]
    rag = database.with_name(database.stem + '_rag.sqlite3')
    records = [{'id': row['work_id'], 'title': json.loads(row['record'])['title'],
                'author': json.loads(row['record'])['author'], 'at': _date(row['at'])} for row in recent]
    empty = {'jobs':0, 'completed':0, 'changed':0, 'reused':0}
    current_hour = int(now // 3600)
    hourly = [{'at':_date(i*3600), **totals.get(str(i), empty)}
              for i in range(current_hour-23, current_hour+1)]
    daily = [{'at':_date(i*86400), **{key:sum(totals.get(str(h),empty)[key]
        for h in range(i*24,i*24+24)) for key in empty}}
        for i in range(current_hour//24-6,current_hour//24+1)]
    activity = {}
    for cycle in hour:
        for item in cycle.get('outcomes', []):
            provider = activity.setdefault(item['provider'], {'ok':0,'gaps':0,'failures':0,
                                            'latest':item['status'],'upstream':item.get('upstream',{})})
            key = 'ok' if item['status']=='ok' else 'gaps' if item['status'] in EVIDENCE_GAPS else 'failures'
            provider[key] += 1
    return {'available': True, 'control': state, 'jobs': jobs, 'total': counts[0],
            'authors': counts[1], 'genres': counts[2] or 0, 'year': counts[3] or 0, 'topics': narrative,
            'characters': characters,
            'plot_or_summary': coverage[1] or 0, 'developed': coverage[2] or 0,
            'advanced_coverage': coverage[3] or 0, 'partial_coverage': coverage[0]-(coverage[3] or 0),
            'narrative_pending': counts[0]-coverage[0],
            'narrative_percent': round(100*coverage[0]/max(1, counts[0]), 2),
            'state': ('Pausado' if state.get('paused') else
                      'Activo' if last and now-last['at'] < 180 else 'Sin señal reciente'),
            'in_progress': [{'title': json.loads(row['record'])['title'], 'requirement': row['requirement'],
                             'provider': row['provider']} for row in active],
            'errors': sum(count for code,count in reasons.items() if code not in EVIDENCE_GAPS),
            'retries': retries, 'no_evidence': sum(reasons.get(code,0) for code in EVIDENCE_GAPS),
            'reasons': reasons, 'scan': scan, 'activity':activity, 'hourly':hourly, 'daily':daily,
            'daily_max': max(1, *(item['changed'] for item in daily)),
            'hourly_max': max(1, *(item['changed'] for item in hourly[-6:])),
            'spanish': spanish, 'translation_state': 'Traducción anticipada pendiente de activación',
            'providers': providers, 'recent': records, 'windows': stats,
            'last': last, 'last_cycle': _date(last.get('at')), 'processed_hour': sum(i['jobs'] for i in hour),
            'completed_hour': sum(i['completed'] for i in hour),
            'rag_date': _date(rag.stat().st_mtime) if rag.is_file() else None,
            'rag_mib': round(rag.stat().st_size / 2**20, 1) if rag.is_file() else 0,
            'memory_mib': round(database.stat().st_size / 2**20, 1),
            'disk_gib': round(shutil.disk_usage(database.parent).free / 2**30, 1)}


def cycle_job_limit(requested, maximum_seconds, maximum_rss, previous):
    process = previous.get('process') or {}
    if process.get('rss_mb', 0) >= maximum_rss * .85:
        return 1
    batch = previous.get('batch') or {}
    if batch.get('seconds', 0) > maximum_seconds * .8:
        return max(1, requested-1)
    return requested


def public_sources(work_id, *, database=None):
    work = memory.get_work(work_id, database=database) if re.fullmatch(r'litmate:[a-f0-9]{24}', work_id) else None
    if not work:
        return []
    _, sources = memory.retrieve_evidence(work['title'], books=[work], database=database, limit=15)
    return [{'title': item['title'], 'url': item['url'], 'provider': item['source'],
             'license': item.get('license', '')} for item in sources if item['work_id'] == work_id]
