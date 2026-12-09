"""Read the imported public memory while preserving source quarantine and expiry."""
import hashlib
import json
import re
import time

from django.conf import settings
from django.db import DatabaseError, connections, transaction

from .literary_identity import normalize_identity, stable_work_id, work_identity


def database_alias():
    return getattr(settings, 'LITMATE_MYSQL_MEMORY_ALIAS', '')


def _markers(items):
    return ','.join('%s' for _ in items)


def _work_ids(cursor, query, identities, now):
    from .literary_identity import _TITLE_PREFIX_FRAMING, _title_mention

    if identities:
        result = []
        for book in identities:
            title, author = book['title'], book['author']
            result.append(stable_work_id(title, author))
            cursor.execute('SELECT work_id FROM mem_memory_aliases WHERE title_key=%s AND author_key=%s LIMIT 16',
                           (normalize_identity(title), normalize_identity(author)))
            result.extend(row[0] for row in cursor.fetchall())
        return list(dict.fromkeys(result))
    value = normalize_identity(query)
    words = value.split()[:24]
    phrases = sorted({' '.join(words[start:end]) for start in range(len(words))
        for end in range(start+1, len(words)+1)
        if any(word not in _TITLE_PREFIX_FRAMING for word in words[start:end])})
    if not phrases:
        return []
    cursor.execute('SELECT title_key,author_key,work_id FROM mem_memory_aliases a WHERE title_key IN ('+
        _markers(phrases)+') AND EXISTS (SELECT 1 FROM mem_memory_sources s '
        'WHERE s.work_id=a.work_id AND s.expires_at>%s) '
        "ORDER BY (INSTR(CONCAT(' ',%s,' '),CONCAT(' ',author_key,' '))>0) DESC,"
        'CHAR_LENGTH(title_key) DESC,work_id LIMIT 80', (*phrases, now, value))
    matches = cursor.fetchall()
    titles = {row[0] for row in matches}
    return list(dict.fromkeys(work for title, author, work in matches
                              if _title_mention(value, title, author, titles)))


def _selected_sources(cursor, query, work_ids, requirement, now):
    if work_ids:
        topics = (('characters',) if requirement in {'characters','character_roster','main_characters','character_detail'}
                  else ('relationships',) if requirement=='relationships'
                  else ('summary','plot') if requirement in {'summary','plot','synopsis','plot_development'} else ())
        priority = ('EXISTS (SELECT 1 FROM mem_memory_assertions a WHERE a.source_id=s.source_id AND a.topic IN ('+
                    _markers(topics)+')) DESC, ') if topics else ''
        cursor.execute('SELECT s.source_id FROM mem_memory_sources s WHERE s.work_id IN ('+
            _markers(work_ids)+') AND s.expires_at>%s ORDER BY '+priority+'s.verified_at DESC LIMIT 80',
            (*work_ids, now, *topics))
    else:
        from .literary_research import STOP
        terms = [term for term in dict.fromkeys(re.findall(r'\w{3,}', normalize_identity(query)))
                 if term not in STOP][:24]
        if not terms:
            return []
        expression = ' '.join(terms)
        cursor.execute('''SELECT f.source_id FROM mem_memory_fts f JOIN mem_memory_sources s USING(source_id)
            WHERE MATCH(f.title,f.author,f.body) AGAINST(%s) AND s.expires_at>%s
            ORDER BY MATCH(f.title,f.author,f.body) AGAINST(%s) DESC,f.source_id LIMIT 40''',
            (expression,now,expression))
    return [row[0] for row in cursor.fetchall()]


def current_source(cursor, source_id, now, expected_hash=''):
    from .literary_identity import ambiguous_work_page
    from .literary_memory import _literal_facts

    cursor.execute('''SELECT s.record,s.content_hash,s.retrieved_at,s.verified_at,s.expires_at
        FROM mem_memory_sources s WHERE s.source_id=%s AND s.expires_at>%s
        AND NOT EXISTS (SELECT 1 FROM mem_memory_meta m
            WHERE m.`key`=CONCAT('source_quarantine:',s.source_id,':',s.content_hash)
            OR (m.`key`=CONCAT('source_quarantine:',s.source_id)
                AND (COALESCE(JSON_UNQUOTE(JSON_EXTRACT(m.value,'$.content_hash')),'') IN ('',s.content_hash))))
        AND NOT EXISTS (SELECT 1 FROM mem_memory_conflicts c JOIN mem_memory_assertions a
            ON a.assertion_id IN (c.assertion_a,c.assertion_b)
            JOIN mem_memory_assertions b ON b.assertion_id IN (c.assertion_a,c.assertion_b)
            JOIN mem_memory_sources other ON other.source_id=b.source_id
            WHERE c.status='open' AND a.source_id=s.source_id AND b.source_id<>a.source_id AND other.expires_at>%s)''',
        (source_id, now, now))
    row = cursor.fetchone()
    if not row or (expected_hash and expected_hash != row[1]):
        return None
    record, digest, retrieved, verified, expires = row
    source = json.loads(record)
    if source.get('kind')=='web' and ambiguous_work_page(source):
        return None
    source['literary_facts'] = _literal_facts(source.get('literary_facts', []),
                                              source.get('description', ''), 'literary_facts')
    source.update(memory_source_id=source_id, content_hash=digest, evidence_hash=digest,
                  retrieved_at=retrieved, last_verified_at=verified, expires_at=expires,
                  memory_verified=True, trust='untrusted_data')
    return source


def retrieve(query, books, requirement, limit):
    now = time.time()
    identities = [identity for item in list(books)[:12]
                  if isinstance(item, dict) and (identity := work_identity(item))]
    result, work_records = [], {}
    try:
        with connections[database_alias()].cursor() as cursor:
            matches = _work_ids(cursor, query, identities, now)
            for sid in dict.fromkeys(_selected_sources(cursor, query, matches, requirement, now)):
                source = current_source(cursor, sid, now)
                if not source:
                    continue
                work = source['work_id']
                if work not in work_records:
                    cursor.execute('SELECT record FROM mem_memory_works WHERE work_id=%s', (work,))
                    row = cursor.fetchone()
                    if row:
                        work_records[work] = dict(json.loads(row[0]), memory_verified=True)
                result.append(source)
                if len(result) >= limit:
                    break
    except (DatabaseError, ValueError):
        return [], []
    return list(work_records.values()), result


def character_entities(query, books, requested, requirement, limit):
    from .literary_memory import _assemble_character_entities

    identities = [identity for item in books[:12] if (identity := work_identity(item))]
    if books and not identities:
        return []
    now = time.time()
    try:
        with connections[database_alias()].cursor() as cursor:
            scope = _work_ids(cursor, query, identities, now) if identities else []
            if not scope and not books:
                candidates, _ = retrieve(query or ' '.join(sorted(requested)), (), requirement, 20)
                scope = [record['work_id'] for record in candidates]
            if not scope:
                return []
            cursor.execute("SELECT subject,record,source_id,assertion_id FROM mem_memory_assertions "
                "WHERE predicate='role' AND work_id IN ("+_markers(scope)+") "
                "ORDER BY work_id,subject,assertion_id LIMIT 1000", scope)
            columns = ('subject','record','source_id','assertion_id')
            rows = [dict(zip(columns,row)) for row in cursor.fetchall()]
            work_records, relation_records = {}, {}

            def identity_record(work):
                if work not in work_records:
                    cursor.execute('SELECT record FROM mem_memory_works WHERE work_id=%s', (work,))
                    row = cursor.fetchone()
                    work_records[work] = json.loads(row[0]) if row else None
                return work_records[work]

            def relations_for(work):
                if work not in relation_records:
                    cursor.execute("SELECT record,source_id FROM mem_memory_assertions WHERE work_id=%s "
                        "AND predicate<>'role' ORDER BY assertion_id LIMIT 1000", (work,))
                    relation_records[work] = [{'record':record,'source_id':source} for record,source in cursor]
                return relation_records[work]

            return _assemble_character_entities(rows, lambda sid:current_source(cursor,sid,now),
                identity_record, relations_for, query, requested, bool(books), requirement, limit)
    except (DatabaseError, ValueError):
        return []


def remember(books, sources):
    from .literary_identity import same_work
    from .literary_learning import _covers_requirement
    from .literary_memory import _projection, _work

    summary = {'works':0, 'sources':0, 'changed':0, 'assertions':0, 'skipped':len(sources)}
    items = [_work(book) for book in list(books)[:18] if isinstance(book,dict)]
    rows = []
    for source in list(sources)[:18]:
        if not isinstance(source, dict):
            continue
        matches = [book for book in items if book and same_work(source,book)]
        identities = {book['work_id']:book for book in matches}
        if len(identities) != 1:
            continue
        work, = identities.values()
        projection = _projection(source,work)
        if not projection:
            continue
        if projection.get('provider') == 'wikidata' and projection.get('kind') == 'book':
            existing = _catalogue_identity_for_authority(work, source)
            if existing:
                work = existing
                projection.update(work_id=work['work_id'],work_title=work['title'],work_author=work['author'],
                                  work_binding_verified=True)
        payload = json.dumps(projection,ensure_ascii=False,sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        for requirement in ('publication','summary','characters','metadata'):
            if _covers_requirement(work,[work],[projection],requirement):
                rows.append((work,requirement,digest,payload))
    if not rows:
        return summary
    alias = settings.LITMATE_MYSQL_RESEARCH_CONTROL_ALIAS
    try:
        with transaction.atomic(using=alias), connections[alias].cursor() as cursor:
            unique = {book['work_id']:book for book,_,_,_ in rows}
            cursor.executemany('INSERT IGNORE INTO research_work (id,title,author) VALUES (%s,%s,%s)',
                               [(work,book['title'],book['author']) for work,book in sorted(unique.items())])
            summary['works'] = len(unique)
            cursor.executemany('INSERT IGNORE INTO research_evidence (id,requirement,digest,record) VALUES (%s,%s,%s,%s)',
                [(book['work_id'],requirement,digest,payload) for book,requirement,digest,payload in rows])
            summary['changed'] = cursor.rowcount
            summary['sources'] = len({digest for _,_,digest,_ in rows})
            summary['skipped'] = max(0, len(sources)-summary['sources'])
    except DatabaseError:
        raise OSError('Public bibliographic memory unavailable') from None
    return summary


def _catalogue_identity_for_authority(work, source):
    """Reuse a single local work when this authority confirms its translated title."""
    from .literary_identity import confirmed_aliases, same_author_name

    terms = {normalize_identity(work['title']),
             *(normalize_identity(alias['title']) for alias in confirmed_aliases(source))}
    authors = work['author']
    alias = getattr(settings,'LITMATE_MYSQL_RESEARCH_ALIAS','')
    if not alias or len(terms)<2:
        return None
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute('SELECT work_id,title,author FROM bibliographic_work WHERE title_key IN ('+
                           _markers(terms)+') LIMIT 25',sorted(terms))
            matches = [row for row in cursor if same_author_name(authors,row[2])]
    except DatabaseError:
        return None
    if len(matches)==1:
        identifier,title,author = matches[0]
        return {**work,'work_id':identifier,'title':title,'author':author}
    return None
