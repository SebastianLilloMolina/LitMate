"""Administrative controls and coverage from the MySQL research schema."""
import json
import re
from datetime import datetime, timezone

from django.conf import settings
from django.db import connections, transaction

from .literary_knowledge import _public_reference


def _utc(value):
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def manage(action, values):
    alias = settings.LITMATE_MYSQL_RESEARCH_CONTROL_ALIAS
    with transaction.atomic(using=alias), connections[alias].cursor() as cursor:
        if action in {'pause', 'resume'}:
            cursor.execute('UPDATE research_control SET paused=%s WHERE id=1', (action == 'pause',))
            return 'Investigador pausado.' if action == 'pause' else 'Investigador reanudado.'
        if action == 'configure':
            focus = values.get('focus', '')
            try:
                interval = int(values.get('interval_seconds', ''))
            except (TypeError, ValueError):
                interval = 0
            if not 15 <= interval <= 300 or focus not in {'', 'summary', 'publication'}:
                raise ValueError('Selecciona una prioridad y un intervalo de 15 a 300 segundos.')
            cursor.execute('UPDATE research_control SET interval_seconds=%s,focus=%s WHERE id=1', (interval, focus))
            return 'Configuración guardada en MySQL.'
        if action == 'retry':
            cursor.execute("""UPDATE research_job SET status='pending',attempts=0,available=UTC_TIMESTAMP(6)
                WHERE status='review' AND outcome IN ('timeout','unavailable','cooldown','rate_limited','budget_exhausted')
                ORDER BY available LIMIT 50""")
            return f'{cursor.rowcount} tareas con fallo transitorio volvieron a la cola.'
        raise ValueError('Acción desconocida.')


def sources(identifier):
    if not re.fullmatch(r'litmate:[0-9a-f]{24}', identifier):
        return []
    with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
        cursor.execute('SELECT record FROM research_evidence WHERE id=%s ORDER BY incorporated DESC LIMIT 25',
                       (identifier,))
        records = [json.loads(item[0]) for item in cursor.fetchall()]
    return [item for item in records if _public_reference(item.get('url', ''))]


def dashboard():
    from .mysql_narrative_graph import REVISION

    with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
        cursor.execute('SELECT paused,interval_seconds,focus FROM research_control WHERE id=1')
        paused, interval, focus = cursor.fetchone()
        cursor.execute('SELECT status,COUNT(*) FROM research_job GROUP BY status')
        queue = dict(cursor.fetchall())
        cursor.execute("SELECT COALESCE(SUM(GREATEST(attempts-1,0)),0) FROM research_job")
        retries, = cursor.fetchone()
        cursor.execute('SELECT COUNT(*), COUNT(DISTINCT author) FROM research_work')
        works, authors = cursor.fetchone()
        cursor.execute('SELECT COUNT(*),COUNT(DISTINCT work_id),COUNT(DISTINCT IF(JSON_LENGTH(genres)>0,work_id,NULL)) FROM cmu_plot')
        plots, bound, genres = cursor.fetchone()
        cursor.execute("""SELECT COUNT(DISTINCT id) FROM research_evidence e
            WHERE requirement='summary' AND NOT EXISTS (SELECT 1 FROM cmu_plot p WHERE p.work_id=e.id)""")
        researched_plots, = cursor.fetchone()
        cursor.execute('SELECT COUNT(DISTINCT id) FROM research_evidence WHERE requirement=%s', ('publication',))
        verified_years, = cursor.fetchone()
        cursor.execute("""SELECT COUNT(DISTINCT p.work_id) FROM cmu_plot p JOIN cmu_character c USING(article_id)
            WHERE c.narrative_role IN ('protagonist','antagonist','main character')""")
        characters, = cursor.fetchone()
        cursor.execute('SELECT status,COUNT(*) FROM cmu_translation GROUP BY status')
        translations = dict(cursor.fetchall())
        cursor.execute("""SELECT COUNT(*),SUM(r.sections),SUM(r.events),SUM(r.relations),
            SUM(r.processed_at>CURRENT_TIMESTAMP()-INTERVAL 1 HOUR)
            FROM narrative_run r JOIN library_library_items i
            ON i.document_id=r.document_id AND i.sha256=r.sha256
            WHERE i.status='active' AND r.fragments>0""")
        full_texts, sections, events, relations, analyzed_hour = cursor.fetchone()
        cursor.execute("""SELECT e.predicate,COUNT(*),COUNT(DISTINCT e.document_id) FROM narrative_edge e
            JOIN library_library_items i ON e.document_id=i.document_id AND e.edition_sha=i.sha256
            WHERE i.status='active' AND e.revision=%s GROUP BY e.predicate""", (REVISION,))
        graph = [{'predicate':p,'edges':n,'works':w} for p,n,w in cursor.fetchall()]
        cursor.execute("""SELECT r.representation,COUNT(DISTINCT i.work_id) FROM narrative_representation r
            JOIN library_library_items i ON r.document_id=i.document_id AND r.edition_sha=i.sha256
            WHERE i.status='active' GROUP BY r.representation""")
        representations = dict(cursor.fetchall())
        cursor.execute("""SELECT COUNT(*) FROM cmu_translation_review
            WHERE reviewed_at>=CURRENT_TIMESTAMP()-INTERVAL 1 HOUR""")
        approved_hour, = cursor.fetchone()
        cursor.execute("""SELECT COUNT(*),SUM(indexed_at>CURRENT_TIMESTAMP()-INTERVAL 1 HOUR),
            SUM(indexed_at>CURRENT_TIMESTAMP()-INTERVAL 24 HOUR)
            FROM cmu_semantic WHERE LENGTH(embedding)>0""")
        semantic_indexed, semantic_hour, semantic_day = cursor.fetchone()
        cursor.execute("SELECT COUNT(*) FROM cmu_plot WHERE work_id IS NOT NULL AND CHAR_LENGTH(original_plot)>=60")
        eligible, = cursor.fetchone()
        cursor.execute("""SELECT COUNT(DISTINCT s.chunk_id),
            COUNT(DISTINCT IF(s.indexed_at>CURRENT_TIMESTAMP()-INTERVAL 1 HOUR,s.chunk_id,NULL))
            FROM library_semantic s JOIN library_library_items i
            ON s.document_id=i.document_id AND s.edition_sha=i.sha256
            WHERE i.status='active' AND LENGTH(s.embedding)>0""")
        library_indexed, library_hour = cursor.fetchone()
        cursor.execute("""SELECT COUNT(*) FROM library_chunks c JOIN library_library_items i
            ON c.document_id=i.document_id WHERE i.status='active' AND CHAR_LENGTH(TRIM(c.body))>=60
            AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.jurisdiction'))='CL'
            AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.edition_covered'))='true'""")
        library_total, = cursor.fetchone()
        cursor.execute("""SELECT w.id,w.title,w.author,UNIX_TIMESTAMP(t.reviewed_at) FROM cmu_translation_review t
            JOIN cmu_plot p USING(article_id) JOIN research_work w ON w.id=p.work_id
            ORDER BY t.reviewed_at DESC LIMIT 10""")
        translated = [{'id': w,'title': t,'author': a,'at': _utc(stamp)} for w,t,a,stamp in cursor.fetchall()]
        cursor.execute("""SELECT provider,outcome,COUNT(*) FROM research_attempt
            WHERE attempted>=CURRENT_TIMESTAMP()-INTERVAL 24 HOUR GROUP BY provider,outcome ORDER BY provider,outcome""")
        providers = [{'provider':p,'outcome':o,'count':n} for p,o,n in cursor.fetchall()]
        cursor.execute("""SELECT w.id,w.title,w.author,e.requirement,UNIX_TIMESTAMP(MAX(e.incorporated)) FROM research_evidence e
            JOIN research_work w ON w.id=e.id GROUP BY w.id,w.title,w.author,e.requirement
            ORDER BY MAX(e.incorporated) DESC LIMIT 12""")
        recent = [{'id':w,'title':t,'author':a,'topic':k,'at':_utc(s)} for w,t,a,k,s in cursor.fetchall()]
        cursor.execute("""SELECT w.title,j.requirement FROM research_job j JOIN research_work w ON w.id=j.id
            WHERE j.status='running' AND j.available>UTC_TIMESTAMP() LIMIT 8""")
        active = [{'title':t,'topic':k} for t,k in cursor.fetchall()]
        # DATETIME defaults are in the MySQL server's time zone; queue deadlines use explicit UTC.
        cursor.execute("SELECT UNIX_TIMESTAMP(MAX(attempted)) FROM research_attempt")
        last, = cursor.fetchone()
        series = {}
        for unit, days, pattern in [('hourly', 1, '%Y-%m-%d %H:00'), ('daily', 7, '%Y-%m-%d')]:
            cursor.execute("""SELECT DATE_FORMAT(attempted,%s),COUNT(*),
                    SUM(new_sources>0),SUM(outcome='verified' AND new_sources=0)
                FROM research_attempt WHERE attempted>=CURRENT_TIMESTAMP()-INTERVAL %s DAY
                GROUP BY DATE_FORMAT(attempted,%s) ORDER BY 1""", (pattern, days, pattern))
            series[unit] = [{'time':t,'attempts':n,'enriched':e,'reverified':r} for t,n,e,r in cursor.fetchall()]
    return dict(available=True, works=works, authors=authors, plots=plots, bound=bound,
                narrative=bound+researched_plots, coverage=round(100*(bound+researched_plots)/max(1,works), 2),
                genres=genres, verified_years=verified_years, characters=characters, queue=queue,
                retries=retries, translations=translations, translated=translated, providers=providers,
                recent=recent, active=active, paused=paused, interval=interval, focus=focus,
                full_texts=full_texts, sections=sections or 0, indexed_events=events or 0,
                indexed_relations=relations or 0, analyzed_hour=analyzed_hour or 0,
                graph=graph, representations=representations, approved_hour=approved_hour,
                semantic_indexed=semantic_indexed, semantic_hour=semantic_hour or 0,
                semantic_day=semantic_day or 0, semantic_total=eligible,
                library_indexed=library_indexed, library_hour=library_hour, library_total=library_total,
                received=_utc(last) if last else None, refreshed=datetime.now(timezone.utc), **series)
