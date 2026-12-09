"""Durable research in the isolated MySQL catalogue candidate."""
import hashlib
import json
import re
import uuid
from urllib.parse import urlencode

from .ai_budget import request_budget
from .literary_learning import EVIDENCE_GAPS, _covers_requirement, _fetch_public_metadata
from .literary_memory import _projection
from .literary_sources import error_status, research_scope


SETUP = (
    """CREATE TABLE IF NOT EXISTS research_work (
        id VARCHAR(32) PRIMARY KEY, title VARCHAR(220) NOT NULL, author VARCHAR(220) NOT NULL,
        KEY research_identity (title,author)
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS research_job (
        id VARCHAR(32) NOT NULL, requirement VARCHAR(16) NOT NULL,
        priority SMALLINT NOT NULL DEFAULT 0, status VARCHAR(16) NOT NULL DEFAULT 'pending',
        attempts INT NOT NULL DEFAULT 0, available DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        token CHAR(32) NULL, outcome VARCHAR(32) NULL,
        PRIMARY KEY (id, requirement), KEY research_due(status,priority,available),
        FOREIGN KEY (id) REFERENCES research_work(id)
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS research_evidence (
        id VARCHAR(32) NOT NULL, requirement VARCHAR(16) NOT NULL, digest CHAR(64) NOT NULL,
        record JSON NOT NULL, incorporated DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (id,requirement,digest),
        FOREIGN KEY (id) REFERENCES research_work(id)
    ) ENGINE=InnoDB""",
)

OPERATIONS_SETUP = (
    """CREATE TABLE IF NOT EXISTS research_control (
        id TINYINT PRIMARY KEY CHECK (id=1), paused BOOLEAN NOT NULL DEFAULT FALSE,
        interval_seconds SMALLINT UNSIGNED NOT NULL DEFAULT 20 CHECK (interval_seconds BETWEEN 15 AND 300),
        focus VARCHAR(16) NOT NULL DEFAULT '',
        updated DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS research_attempt (
        token CHAR(32) PRIMARY KEY, work_id VARCHAR(32) NOT NULL,
        provider VARCHAR(16) NOT NULL, requirement VARCHAR(16) NOT NULL,
        outcome VARCHAR(32) NOT NULL, new_sources SMALLINT UNSIGNED NOT NULL,
        seconds DECIMAL(8,3) NOT NULL, attempted DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        KEY research_attempt_when (attempted)
    ) ENGINE=InnoDB""",
)


def enqueue_catalogue(db, *, initialize=True):
    with db.cursor() as cursor:
        cursor.execute('SELECT DATABASE()')
        if cursor.fetchone()[0] not in {'litmate_knowledge_stage', 'litmate_knowledge'}:
            raise ValueError('Unexpected bibliographic schema.')
        if initialize:
            for statement in SETUP:
                cursor.execute(statement)
        cursor.execute("""INSERT IGNORE INTO research_work
            SELECT work_id, JSON_UNQUOTE(JSON_EXTRACT(record,'$.title')),
                   JSON_UNQUOTE(JSON_EXTRACT(record,'$.author'))
            FROM mem_memory_works""")
        cursor.execute("""INSERT IGNORE INTO research_work
            SELECT work_id,title,author FROM bibliographic_work""")
        cursor.execute("""INSERT IGNORE INTO research_job(id,requirement,priority)
            SELECT w.id,'summary',70 FROM research_work w
            WHERE NOT EXISTS(SELECT 1 FROM cmu_plot p WHERE p.work_id=w.id AND CHAR_LENGTH(p.original_plot)>=60)
            AND NOT EXISTS(SELECT 1 FROM mem_memory_assertions a JOIN mem_memory_sources s USING(source_id)
                WHERE a.work_id=w.id AND a.topic IN ('plot','summary') AND s.expires_at>UNIX_TIMESTAMP())""")
        cursor.execute("""INSERT IGNORE INTO research_job(id,requirement,priority)
            SELECT w.id,'publication',60 FROM research_work w
            WHERE NOT EXISTS(SELECT 1 FROM mem_memory_sources s WHERE s.work_id=w.id AND s.provider='wikidata'
                AND JSON_UNQUOTE(JSON_EXTRACT(s.record,'$.year')) REGEXP '^[0-9]{4}$')""")
    db.commit()


def lookup_evidence(db, title, author, requirement):
    """Strict identity disambiguation before returning native MySQL evidence."""
    with db.cursor() as cursor:
        cursor.execute('SELECT id FROM research_work WHERE title=%s AND author=%s LIMIT 2', (title, author))
        identities = cursor.fetchall()
        if len(identities) != 1:
            return []
        cursor.execute('SELECT record FROM research_evidence WHERE id=%s AND requirement=%s '
                       'ORDER BY incorporated DESC LIMIT 8', (*identities[0], requirement))
        return [json.loads(row[0]) for row in cursor]


def _archived_article(db, work):
    with db.cursor() as cursor:
        cursor.execute('SELECT article_id FROM cmu_plot WHERE work_id=%s ORDER BY article_id LIMIT 2',
                       (work['work_id'],))
        records = cursor.fetchall()
    return records[0][0] if len(records) == 1 else None


def _locally_covered(db, work, requirement):
    """Evita volver a consultar una obra cuyo requisito ya se incorporó."""
    identifier = work['work_id']
    with db.cursor() as cursor:
        cursor.execute(
            'SELECT record FROM research_evidence WHERE id=%s AND requirement=%s '
            'ORDER BY incorporated DESC LIMIT 8', (identifier, requirement))
        sources = [json.loads(row[0]) for row in cursor]
        if _covers_requirement(work, [work], sources, requirement):
            return True
        if requirement == 'summary':
            from .literary_corpus import DATASET, LICENSE

            cursor.execute('SELECT 1 FROM cmu_plot WHERE work_id=%s AND release_url=%s AND license_url=%s '
                           'AND CHAR_LENGTH(original_plot)>=60 LIMIT 1', (identifier, DATASET, LICENSE))
            return cursor.fetchone() is not None
    return False


def _linked_wikidata(article_id, work):
    """Resolve the official QID from an archived, work-bound Wikipedia page."""
    from .literary_web import read_public_json
    from .literary_wikidata import search_wikidata

    response = read_public_json('https://en.wikipedia.org/w/api.php?'+urlencode({
        'action':'query','format':'json','prop':'pageprops','ppprop':'wikibase_item',
        'pageids':article_id,'maxlag':5}),
        headers={'User-Agent':'LitMate/1.0 (https://litmate.cl/contact/)'},timeout=3,maximum=102_400)
    page=response.get('query',{}).get('pages',{}).get(str(article_id),{})
    identifier=page.get('pageprops',{}).get('wikibase_item','')
    if not re.fullmatch(r'Q[1-9]\d{0,12}',identifier) or 'missing' in page:
        return None
    result = search_wikidata(work['title'],author=work['author'],language='en',item_id=identifier)
    if result or result.status!='empty':
        return result,'wikipedia_page_id'
    return None


def _claim(db, preferred):
    with db.cursor() as cursor:
        cursor.execute("""SELECT j.id,j.requirement,j.attempts,w.title,w.author
            FROM research_job j JOIN research_work w ON w.id=j.id
            WHERE j.status IN ('pending','running') AND j.available<=UTC_TIMESTAMP(6)
            ORDER BY (j.priority>=100) DESC,(j.requirement=%s) DESC,j.priority DESC,j.available,j.id
            LIMIT 1 FOR UPDATE OF j SKIP LOCKED""",(preferred,))
        job = cursor.fetchone()
        if not job:
            db.commit()
            return None
        token = uuid.uuid4().hex
        cursor.execute("UPDATE research_job SET status='running',token=%s,attempts=attempts+1,"
                       'available=UTC_TIMESTAMP(6)+INTERVAL 90 SECOND WHERE id=%s AND requirement=%s',
                       (token,*job[:2]))
    db.commit()
    return (*job,token)


def run_one(db=None, *, connection=None, allowed, fetch=None, preferred='', track_attempt=False):
    from contextlib import nullcontext
    import time

    if connection is None:
        connection = lambda: nullcontext(db)
    if not allowed():
        return {'status':'active_chat_inference'}
    start = time.monotonic()
    preferred = preferred or ('publication' if int(time.time()//60)%2 else 'summary')
    with connection() as claim_db:
        job = _claim(claim_db, preferred)
        if not job:
            return {'status':'idle'}
        identifier, requirement, attempts, title, author, token = job
        work = {'work_id':identifier,'title':title,'author':author,'kind':'book'}
        covered = _locally_covered(claim_db, work, requirement)
        article = (_archived_article(claim_db, work)
                   if not covered and not fetch and requirement == 'publication' else None)
    provider = 'wikidata' if requirement == 'publication' else 'wikipedia'
    discovery = 'text_search'
    if covered:
        outcome, projected, provider, discovery = 'verified', [], 'catalogue', 'persisted_evidence'
    elif allowed():
        try:
            with research_scope(2, 8, 1), request_budget(time.monotonic()+8):
                linked = None
                if article:
                    try:
                        linked = _linked_wikidata(article, work)
                    except (OSError,ValueError,TimeoutError):
                        pass
                if linked:
                    found,discovery = linked
                else:
                    found = (fetch or _fetch_public_metadata)(work, provider, requirement=requirement)
            initial = getattr(found,'status','ok' if found else 'empty')
            projected = [projection for source in found[:8] if (projection := _projection(source,work))]
            matched = _covers_requirement(work,[work],projected,requirement)
            outcome = 'verified' if matched else 'no_evidence' if initial in {'ok','partial'} else initial
        except (TimeoutError, OSError, ValueError) as exc:
            outcome, projected = error_status(exc), []
    else:
        outcome = 'active_chat_inference'
        projected = []
    if len(outcome) > 32 or not outcome.isascii():
        outcome = 'unavailable'
    next_state = ('done' if outcome=='verified' else
                  'review' if outcome in EVIDENCE_GAPS or (attempts>=2 and outcome!='active_chat_inference') else 'pending')
    with connection() as save_db:
        changed = _finish_job(save_db, job, projected, outcome, next_state, provider,
                              track_attempt, round(time.monotonic()-start, 3))
    if changed is None:
        return {'status': 'expired_lease'}
    return {'status':outcome,'provider':provider,'requirement':requirement,'id':identifier,
            'new_sources':changed,'discovery':discovery}


def _finish_job(db, job, projected, outcome, next_state, provider, track_attempt, seconds):
    identifier, requirement, _, _, _, token = job
    try:
        with db.cursor() as cursor:
            cursor.execute('SELECT token FROM research_job WHERE id=%s AND requirement=%s AND status=%s '
                           'AND available>UTC_TIMESTAMP(6) FOR UPDATE',(identifier,requirement,'running'))
            if cursor.fetchone() != (token,):
                db.rollback()
                return None
            changed = 0
            if outcome=='verified':
                for source in projected:
                    record = json.dumps(source,ensure_ascii=False,sort_keys=True)
                    digest = hashlib.sha256(record.encode()).hexdigest()
                    cursor.execute('INSERT IGNORE INTO research_evidence(id,requirement,digest,record) VALUES(%s,%s,%s,%s)',
                                   (identifier,requirement,digest,record))
                    changed += cursor.rowcount
            cursor.execute('UPDATE research_job SET status=%s,token=NULL,outcome=%s,'
                           'available=UTC_TIMESTAMP(6)+INTERVAL 300 SECOND WHERE id=%s AND requirement=%s',
                           (next_state,outcome,identifier,requirement))
            if track_attempt:
                cursor.execute(
                    'INSERT INTO research_attempt (token,work_id,provider,requirement,outcome,new_sources,seconds) '
                    'VALUES (%s,%s,%s,%s,%s,%s,%s)',
                    (token,identifier,provider,requirement,outcome,changed,seconds))
        db.commit()
    except Exception:
        db.rollback()
        raise
    if changed and requirement == 'summary':
        from .mysql_quick_answers import invalidate_plot

        invalidate_plot(identifier)
    return changed
