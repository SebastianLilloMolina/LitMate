"""Edition-scoped narrative statements with reproducible textual evidence."""
from hashlib import sha256
import json
import re

from django.conf import settings
from django.db import DatabaseError, connections

from .literary_identity import normalize_identity
from .literary_web import public_text_has_injection
from .mysql_narrative import _ABBREVIATION, _EN_RELATIONS, _LOCATOR, _PERSON, _RELATIONS


REVISION = 3
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS narrative_graph_run (
        document_id CHAR(32) CHARACTER SET ascii NOT NULL,
        edition_sha CHAR(64) CHARACTER SET ascii NOT NULL,
        revision SMALLINT NOT NULL, edge_count INT UNSIGNED NOT NULL,
        processed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY(document_id,edition_sha,revision)
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS narrative_edge (
        document_id CHAR(32) CHARACTER SET ascii NOT NULL,
        edition_sha CHAR(64) CHARACTER SET ascii NOT NULL, revision SMALLINT NOT NULL,
        edge_id CHAR(32) CHARACTER SET ascii NOT NULL, section_no INT UNSIGNED NOT NULL,
        source_offset INT UNSIGNED NOT NULL, chunk_id VARCHAR(64) CHARACTER SET ascii NOT NULL,
        predicate VARCHAR(24) CHARACTER SET ascii NOT NULL, subject_name VARCHAR(100) NOT NULL,
        object_name VARCHAR(100) NOT NULL, proof VARCHAR(480) NOT NULL,
        PRIMARY KEY(document_id,edition_sha,revision,edge_id),
        KEY graph_predicate(document_id,edition_sha,revision,predicate,section_no,source_offset)
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS narrative_representation (
        document_id CHAR(32) CHARACTER SET ascii NOT NULL,
        edition_sha CHAR(64) CHARACTER SET ascii NOT NULL,
        representation VARCHAR(24) CHARACTER SET ascii NOT NULL,
        sections JSON NOT NULL, reviewed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY(document_id,edition_sha,representation)
    ) ENGINE=InnoDB""",
)

_SOCIAL = re.compile(
    r'\b(?P<subject>' + _PERSON + r')\s+(?P<verb>ayudó a|conoció a|se enfrentó a|'
    r'se casó con|acompañó a|se enamoró de|ayudaba a|met|helped|married|fell in love with|accompanied|confronted)\s+'
    r'(?P<object>' + _PERSON + r')\b')
_POSSESSIVE = re.compile(
    r'\b(?P<subject>' + _PERSON + r')\s+(?:is|was)\s+'
    r'(?P<object>' + _PERSON + r')[’\']s\s+(?P<relation>brother|sister|mother|father|'
    r'daughter|son|wife|husband|uncle|aunt|cousin)\b')
_PAIRED_KIN = re.compile(
    r'\b(?P<object>' + _PERSON + r')\s+(?:and (?:his|her)|y su)\s+'
    r'(?P<relation>brother|sister|mother|father|daughter|son|wife|husband|uncle|aunt|cousin|'
    r'herman[oa]|padre|madre|hij[oa]|espos[oa]|t[ií][oa]|prim[oa])\s+'
    r'(?P<subject>' + _PERSON + r')\b')
_EVENT = re.compile(
    r'\b(?P<subject>' + _PERSON + r')\s+(?P<verb>llegó|regresó|murió|partió|huyó|'
    r'volvió|salió|arrived|returned|died|departed|escaped|left)\b')
_PLACES = re.compile(
    r'\b(?P<subject>' + _PERSON + r')\s+(?P<verb>llegó a|regresó a|partió de|'
    r'arrived in|arrived at|returned to|departed from)\s+(?P<object>' + _PERSON + r')\b')
_GUARDED_CONTEXT = re.compile(
    r'\b(?:si|quizá|acaso|parecía|imaginó|soñó|supuso|dijo|según|creía|negó|(?:no|nunca)\s+\w+|'
    r'if|perhaps|dreamed|imagined|believed|supposed|said|denied|did not)\b', re.I)
_NOT_NAMES = frozenset(
    'despues entonces luego cuando donde quien algunos aquellos mientras aunque entonces apenas '
    'todavia tambien manana aquella ahora aqui ellas ellos pos this that those these when after before '
    'while then however there lately never shortly soon once meanwhile suddenly'.split())
_EDITORIAL = re.compile(r'^(?:índice|indice|prólogo|prologo|preface|table of contents)\b', re.I)
_SLOTS = {'synopsis', 'spoiler_free', 'conflict', 'opening', 'ending', 'timeline', 'characters',
          'relationships', 'themes', 'interpretation'}
_SUMMARY = re.compile(r'\b(?:trama|argumento|sinopsis|resumen|de que trata|de que va|que cuenta)\b')


def _sentences(body):
    left = 0
    for end in re.finditer(r'[.!?]+(?=\s|$)|\n\s*\n|\Z', body):
        if _ABBREVIATION.search(body[max(left, end.start()-12):end.end()]):
            continue
        original = body[left:end.end()]
        quote = original.strip()
        if 20 <= len(quote) <= 450:
            yield left + len(original) - len(original.lstrip()), quote
        left = end.end()


def _name(value):
    tokens = normalize_identity(value).split()
    return bool(tokens) and all(len(t) > 2 and t not in _NOT_NAMES for t in tokens)


def extract_edges(fragments):
    """Extract only grammatical links, preserving source position and edition."""
    unique = {}
    for chunk, locator, body in fragments:
        section = _LOCATOR.fullmatch(locator)
        if not section or _EDITORIAL.match(section[2]) or public_text_has_injection(body):
            continue
        for start, proof in _sentences(body):
            if _GUARDED_CONTEXT.search(proof) or any(mark in proof for mark in ('«', '»', '“', '”', '"')):
                continue
            for predicate, pattern in (('kinship', _RELATIONS), ('kinship', _EN_RELATIONS),
                                       ('kinship', _POSSESSIVE), ('kinship', _PAIRED_KIN),
                                       ('social', _SOCIAL), ('location', _PLACES), ('participation', _EVENT)):
                for match in pattern.finditer(proof):
                    parts = match.groupdict()
                    subject, other = parts['subject'], parts.get('object', '')
                    if not _name(subject) or (other and (not _name(other)
                            or normalize_identity(subject) == normalize_identity(other))):
                        continue
                    label = parts.get('relation') or parts['verb']
                    # Each row carries the literal action; a location/participant
                    # candidate does not establish a full chronology or causality.
                    kind = (predicate + ':nominal') if predicate == 'kinship' else predicate
                    offset = int(section[3]) + start
                    identity = int(section[1]), offset, kind, subject, other or label
                    edge_id = sha256(repr(identity).encode()).hexdigest()[:32]
                    unique.setdefault(identity, (edge_id, int(section[1]), offset, chunk, kind, subject,
                                                  other or label, proof))
    return sorted(unique.values(), key=lambda edge: (edge[1], edge[2], edge[0]))


def process_one(connect, allowed):
    if not allowed():
        return False
    with connect() as db, db.cursor() as cursor:
        cursor.execute("""SELECT i.document_id,i.sha256 FROM library_library_items i
            LEFT JOIN narrative_graph_run r ON r.document_id=i.document_id AND r.edition_sha=i.sha256
                AND r.revision=%s
            WHERE i.status='active' AND r.document_id IS NULL
              AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.jurisdiction'))='CL'
              AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.edition_covered'))='true'
            ORDER BY i.document_id LIMIT 1""", (REVISION,))
        item = cursor.fetchone()
        if not item:
            return False
        cursor.execute('SELECT chunk_id,locator,body FROM library_chunks WHERE document_id=%s', (item[0],))
        fragments = cursor.fetchall()
    if not allowed():
        return False
    edges = extract_edges(fragments)
    with connect() as db, db.cursor() as cursor:
        cursor.executemany("""INSERT IGNORE INTO narrative_edge
            (document_id,edition_sha,revision,edge_id,section_no,source_offset,chunk_id,predicate,subject_name,object_name,proof)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                           [(*item, REVISION, *edge) for edge in edges])
        cursor.execute('INSERT IGNORE INTO narrative_graph_run(document_id,edition_sha,revision,edge_count) VALUES (%s,%s,%s,%s)',
                       (*item, REVISION, len(edges)))
        db.commit()
    return True


def store_representation(db, document, digest, slot, entries):
    """Each independently prepared paragraph must attest exact original passages."""
    if slot not in _SLOTS or not 1 <= len(entries) <= 7:
        raise ValueError('Representación narrativa fuera de alcance')
    verified = []
    with db.cursor() as cursor:
        for text, excerpts in entries:
            if not 25 <= len(text) <= 650 or not 1 <= len(excerpts) <= 5 or public_text_has_injection(text):
                raise ValueError('Párrafo narrativo no válido')
            proofs = []
            for excerpt in excerpts:
                if not 25 <= len(excerpt) <= 320:
                    raise ValueError('Cita fuera del límite')
                cursor.execute("""SELECT c.chunk_id,c.locator,c.body FROM library_chunks c
                    JOIN library_library_items i ON i.document_id=c.document_id
                    WHERE i.document_id=%s AND i.sha256=%s AND i.status='active'
                    AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.jurisdiction'))='CL'
                    AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.edition_covered'))='true'
                    AND INSTR(LOWER(REGEXP_REPLACE(c.body,'[[:space:]]+',' ')),LOWER(%s))>0
                    ORDER BY c.legacy_rowid LIMIT 5""", (document, digest, excerpt))
                for chunk, locator, body in cursor.fetchall():
                    spaces = re.sub(r'\s+', ' ', body)
                    pos = spaces.casefold().find(excerpt.casefold())
                    if pos >= 0 and not public_text_has_injection(body):
                        proofs.append({'chunk': chunk, 'locator': locator, 'quote': spaces[pos:pos+len(excerpt)]})
                        break
                else:
                    raise ValueError(f'Cita ausente en esta edición: {excerpt[:70]}')
            verified.append({'text': text, 'proofs': proofs})
        cursor.execute("""INSERT IGNORE INTO narrative_representation
            (document_id,edition_sha,representation,sections) VALUES (%s,%s,%s,%s)""",
                       (document, digest, slot, json.dumps(verified, ensure_ascii=False)))
        return bool(cursor.rowcount)


def _request(message, history):
    from .ai_narrative_answers import request_for
    from .literary_ai import compound_literary_request, has_excerpt, obvious_rejection, requires_exact_text

    if has_excerpt(message) or obvious_rejection(message) or requires_exact_text(message) or compound_literary_request(message):
        return None
    value = normalize_identity(message)
    pair = re.fullmatch(r'(?:que relacion (?:tienen|hay entre|existe entre)|relacion entre) '
                        r'(.{2,55}?) y (.{2,55}?)(?: en (.{2,150}))?', value)
    if pair:
        follow = request_for('De qué trata', history) if not pair[3] else {}
        return 'relationships', {**(follow or {}), 'title': pair[3] or (follow or {}).get('title',''),
                                 'pair': {pair[1], pair[2]}}
    controls = (
        ('ending', r'(?:y )?(?:como termina|como acaba|(?:dime |cual es )?(?:el )?(?:desenlace|final))'),
        ('opening', r'(?:y )?(?:como empieza|como comienza|como arranca)'),
        ('conflict', r'(?:(?:cual es|explica) )?(?:el )?conflicto (?:principal|central)'),
        ('timeline', r'(?:(?:dame|dime|muestrame) )?(?:la )?(?:trama cronologica|cronologia|argumento desarrollado)'),
        ('relationships', r'(?:(?:y|dime|muestrame|cuentame) )?(?:las )?relaciones(?: entre personajes)?'),
        ('themes', r'(?:que temas aborda|cuales son los temas|tematicas?)'),
        ('interpretation', r'(?:interpretacion(?: literaria)?|como se puede interpretar)'),
    )
    for slot, pattern in controls:
        matched = re.fullmatch(pattern + r'(?: (?:de |del |en )?(.+))?', value)
        if matched:
            follow = request_for('De qué trata', history) if not matched[1] else {}
            return slot, {**(follow or {}), 'title': matched[1] or (follow or {}).get('title', '')}
    if value.endswith(' sin spoilers'):
        clean = re.sub(r'\s+sin spoilers[?!.\s]*$', '', message, flags=re.I)
        req = request_for(clean, history)
        return ('spoiler_free',req) if req and req.get('task') == 'summary' else None
    req = request_for(message, history)
    if req and req['task'] == 'characters':
        return 'characters', req
    if req and req['task'] == 'summary' and _SUMMARY.search(value) and not req.get('summary_focus'):
        return 'synopsis', req
    return None


def answer(message, history=()):
    from .literary_ai import ChatResult, canonical_sources
    from .literary_identity import same_author_name, same_work, title_matches
    from .mysql_library import catalogue

    requested = _request(message, history)
    if not requested:
        return None
    slot, req = requested
    if not req.get('title') or req.get('ambiguous') or req.get('format'):
        return None
    hint = req.get('author_hint','')
    books = [book for book in catalogue(req['title']) if title_matches(req['title'],book)
             and (not hint or same_author_name(hint, book['author']))
             and (not req.get('targets') or any(same_work(book, target) for target in req['targets']))]
    if not books and hint and not req.get('targets') and not re.search(
            r',\s*de\b|\b(?:del autor|de la autora)\b',message,re.I):
        literal_title = f'{req["title"]} de {hint}'
        books = [book for book in catalogue(literal_title) if title_matches(literal_title,book)]
    if len(books) != 1:
        return None
    book, = books
    alias = getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', '')
    key = book['library_document_id'], book['original_sha256']
    try:
        with connections[alias].cursor() as cursor:
            row = None
            if not req.get('pair'):
                cursor.execute("""SELECT r.sections FROM narrative_representation r
                    JOIN library_library_items i ON i.document_id=r.document_id AND i.sha256=r.edition_sha
                    WHERE r.document_id=%s AND r.edition_sha=%s AND r.representation=%s AND i.status='active'""",
                               (*key, slot))
                row = cursor.fetchone()
            edges = []
            if not row and slot == 'relationships':
                cursor.execute("""SELECT e.section_no,e.source_offset,e.chunk_id,e.proof,e.subject_name,e.object_name
                    FROM narrative_edge e
                    JOIN library_library_items i ON i.document_id=e.document_id AND i.sha256=e.edition_sha
                    WHERE e.document_id=%s AND e.edition_sha=%s AND e.revision=%s
                      AND e.predicate IN ('kinship:nominal','social') AND i.status='active'
                    ORDER BY e.section_no,e.source_offset LIMIT %s""", (*key, REVISION, 160 if req.get('pair') else 4))
                edges = [entry[:4] for entry in cursor
                         if not req.get('pair') or {normalize_identity(part) for part in entry[4:]} == req['pair']][:4]
    except (DatabaseError, ValueError):
        return None
    if not (row or edges):
        return None
    references, paragraphs = [book], []
    entries = json.loads(row[0]) if row else [
        {'text': '«' + proof + '»', 'proofs': [{'chunk': chunk, 'quote': proof,
                                               'locator': f'Sección {section}, carácter {offset}'}]}
        for section, offset, chunk, proof in edges]
    for entry in entries:
        paragraph = entry['text']
        for proof in entry['proofs']:
            references.append({**book, 'kind': 'excerpt', 'description': proof['quote'],
                               'book_id': proof['chunk'], 'locator': proof['locator'],
                               'read_mode': 'pasaje literal de la edición autorizada'})
        paragraphs.append(paragraph)
    if edges:
        introduction = f'Estos pasajes documentan relaciones mencionadas en **{book["title"]}**. '
        introduction += 'La selección cubre las relaciones recuperadas para esta edición.'
    elif slot == 'spoiler_free':
        introduction = f'**{book["title"]}**, de {book["author"]} · sin spoilers.'
    elif slot == 'interpretation':
        introduction = f'Una lectura posible de **{book["title"]}**, de {book["author"]}.'
    else:
        introduction = f'**{book["title"]}**, de {book["author"]}.'
    refs = canonical_sources(references, 12)
    language_note = '\n\nSíntesis en español basada en la edición inglesa.' if row and book.get('language') == 'en' else ''
    return ChatResult(introduction + '\n\n' + '\n\n'.join(paragraphs) + language_note + f'\n\nEdición: {book["url"]}',
                      'answered', True, refs,
                      [{'title':book['title'], 'author':book['author'], 'source_id':refs[0]['id']}],
                      'sources','analysis',{'native_mysql':True,'partial_evidence':bool(edges),
                                            'literal_original_excerpt':bool(edges)})
