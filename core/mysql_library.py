"""Read legally admitted local originals from MySQL with explicit edition scope."""
import json
import re
import hashlib
from datetime import datetime, timezone
from urllib.parse import urlsplit

from django.conf import settings
from django.db import DatabaseError, connections

from .literary_identity import normalize_identity
from .literary_library import (VERSION, _check_language_and_identity, _library_catalogue_records,
                               chapter_chunks, extract_chapters, validate_record)
from .literary_research import looks_like_front_matter


def admit_gutenberg(raw, record, connect):
    """Persist one reviewed original and its exact offsets in one transaction."""
    item = validate_record(record)
    source = urlsplit(item['source_url'])
    match = re.fullmatch(r'/ebooks/([1-9]\d{0,7})', source.path)
    if (source.hostname != 'www.gutenberg.org' or not match or item['format'] != 'txt'
            or len(raw) > 12_000_000 or hashlib.sha256(raw).hexdigest() != item['sha256']):
        raise ValueError('Original Gutenberg o hash fuera de la admisión aprobada')
    sections = extract_chapters(raw, 'txt')
    _check_language_and_identity(raw, item, sections)
    ordered = []
    for name, text in sections:
        offset = 0
        for heading in re.finditer(r'(?m)^(?:[IVXLCDM]{1,8}\.?|#[^#\n]{4,100}#)[ \t]*$', text):
            before = text[offset:heading.start()].strip()
            if before:
                ordered.append((name,before))
            name = heading[0].strip(' #.\t')
            offset = heading.end()
        if remaining := text[offset:].strip():
            ordered.append((name,remaining))
    document, digest = item['document_id'], item['sha256']
    fragments = []
    for section, (name, text) in enumerate(ordered, 1):
        for offset, fragment in chapter_chunks(text):
            chunk = hashlib.sha256(f'{document}:{section}:{offset}:{fragment}'.encode()).hexdigest()[:32]
            locator = f'capítulo/sección {section}: {name}; caracteres {offset}–{offset+len(fragment)}'
            # Keep native imports disjoint from the positive IDs copied with the old library.
            fragments.append((-(int(document[:12],16) * 16_384 + len(fragments) + 1),
                              item['title'],item['author'],fragment,document+'.txt',locator,document,chunk))
    if not 1 <= len(fragments) <= 12_000:
        raise ValueError('Cantidad de fragmentos no admitida')

    with connect() as db, db.cursor() as cursor:
        cursor.execute('SELECT sha256 FROM library_library_items WHERE document_id=%s FOR UPDATE', (document,))
        existing = cursor.fetchone()
        if existing:
            if existing != (digest,):
                raise ValueError('La edición existente no coincide con su hash')
            return 0
        cursor.execute('INSERT INTO narrative_original VALUES (%s,%s,%s)', (document,digest,raw))
        cursor.execute("""INSERT INTO library_library_items
            (document_id,work_id,sha256,record,acquired_at,status,original_path,bytes,text_chars)
            VALUES (%s,%s,%s,%s,%s,'active',%s,%s,%s)""",
                       (document,item['work_id'],digest,json.dumps(item,ensure_ascii=False),
                        datetime.now(timezone.utc).isoformat(),'mysql:'+digest,len(raw),
                        sum(len(text) for _,text in ordered)))
        cursor.executemany("""INSERT INTO library_chunks
            (legacy_rowid,title,author,body,filename,locator,document_id,chunk_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", fragments)
        db.commit()
    return len(fragments)


def catalogue(query):
    try:
        with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
            cursor.execute("SELECT record,acquired_at FROM library_library_items WHERE status='active' ORDER BY document_id")
            return _library_catalogue_records(query, cursor.fetchall())
    except (DatabaseError, ValueError):
        return []


def fragments(query, books, maximum, *, semantic=False):
    books = [book for book in (books or catalogue(query)) if isinstance(book, dict)]
    scope = {book['library_document_id']:book for book in books[:12] if book.get('library_document_id')}
    if not scope:
        return []
    terms = list(dict.fromkeys(re.findall(r'\w{3,}', normalize_identity(query))))[:24]
    if not terms:
        return []
    keyword = ' '.join(terms)
    limit = max(1, min(int(maximum), 10))
    markers = ','.join('%s' for _ in scope)
    select = '''SELECT c.body,c.locator,c.chunk_id,i.document_id,i.sha256,i.record
        FROM library_chunks c JOIN library_library_items i ON i.document_id=c.document_id
        WHERE i.status='active' AND i.document_id IN (''' + markers + ')'
    try:
        rows = []
        phrase = re.sub(r'^(?:el|la|los|las|un|una) ', '', normalize_identity(query)).split()
        if semantic and 2 <= len(phrase) <= 9:
            literal = r'\b' + r'[[:space:]]+'.join(phrase) + r'\b'
            with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
                cursor.execute(select + " AND REGEXP_LIKE(c.body,%s,'i') ORDER BY c.legacy_rowid LIMIT %s",
                               (*scope, literal, limit * 3))
                rows = cursor.fetchall()
        ranked = []
        if semantic and not rows:
            from .mysql_semantic import library_matches
            ranked = library_matches(query, scope, limit * 3)
        with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
            if ranked:
                chunk_markers = ','.join('%s' for _ in ranked)
                cursor.execute(select + ' AND c.chunk_id IN (' + chunk_markers + ')', (*scope, *ranked))
                by_id = {row[2]: row for row in cursor.fetchall()}
                rows = [by_id[chunk] for chunk in ranked if chunk in by_id]
            elif not rows:
                cursor.execute(select + ''' AND MATCH(c.body) AGAINST(%s)
                    ORDER BY MATCH(c.body) AGAINST(%s) DESC,c.legacy_rowid LIMIT %s''',
                               (*scope, keyword, keyword, limit * 3))
                rows = cursor.fetchall()
    except DatabaseError:
        return []
    seen, result = set(), []
    for body, locator, chunk_id, document_id, digest, record in rows:
        item = json.loads(record)
        book = scope[document_id]
        key = normalize_identity(body)
        if key in seen or digest != book.get('original_sha256') or digest != item.get('sha256'):
            continue
        source = {**book, 'kind':'excerpt', 'description':body, 'locator':locator,
                  'book_id':chunk_id, 'rights':item['rights'], 'extraction_version':VERSION,
                  'complete_work':False, 'read_mode':'fragmento del original autorizado'}
        source['front_matter'] = looks_like_front_matter(source)
        result.append(source)
        seen.add(key)
        if len(result) >= limit:
            break
    return result
