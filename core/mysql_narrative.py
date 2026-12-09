"""Chapter-level evidence from the exact authorized MySQL library edition."""
from collections import Counter, defaultdict
import json
import re

from django.conf import settings
from django.db import Error as DatabaseError, connections

from .literary_identity import normalize_identity
from .literary_web import public_text_has_injection


VERSION = 2
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS narrative_original (
        document_id CHAR(32) CHARACTER SET ascii PRIMARY KEY,
        sha256 CHAR(64) CHARACTER SET ascii NOT NULL, original MEDIUMBLOB NOT NULL
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS narrative_run (
        document_id CHAR(32) CHARACTER SET ascii PRIMARY KEY,
        sha256 CHAR(64) CHARACTER SET ascii NOT NULL, revision SMALLINT NOT NULL,
        sections INT UNSIGNED NOT NULL, fragments INT UNSIGNED NOT NULL,
        names INT UNSIGNED NOT NULL, events INT UNSIGNED NOT NULL, relations INT UNSIGNED NOT NULL,
        processed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS narrative_section (
        document_id CHAR(32) CHARACTER SET ascii NOT NULL,
        sha256 CHAR(64) CHARACTER SET ascii NOT NULL, revision SMALLINT NOT NULL,
        section_no INT UNSIGNED NOT NULL, evidence JSON NOT NULL,
        PRIMARY KEY(document_id,sha256,revision,section_no)
    ) ENGINE=InnoDB""",
)
_LOCATOR = re.compile(r'^capítulo/sección (\d+): (.+); caracteres (\d+)–(\d+)$')
_NAME = r'[A-ZÁÉÍÓÚÜÑ][a-záéíóúüñ’\'-]{2,}'
_PERSON = _NAME + r'(?:[ \t]+' + _NAME + ')?'
_NAMES = re.compile(r'\b' + _PERSON + r'\b')
_RELATIONS = re.compile(
    r'\b(?P<subject>' + _PERSON + r')(?:\s+(?:es|era|fue)\s+(?:el |la )?|,\s+)'
    r'(?P<relation>herman[oa]|hij[oa]|padre|madre|espos[oa]|t[ií][oa]|prim[oa])'
    r'\s+de\s+(?P<object>' + _PERSON + r')\b')
_EN_RELATIONS = re.compile(
    r'\b(?P<subject>' + _PERSON + r')(?:\s+(?:is|was)\s+(?:the )?|,\s+(?:the )?)'
    r'(?P<relation>brother|sister|mother|father|daughter|son|wife|husband|uncle|aunt|cousin)'
    r'\s+of\s+(?P<object>' + _PERSON + r')\b')
_ACTION = re.compile(r'\b(?:lleg[oó]|regres[oó]|entr[oó]|sali[oó]|muri[oó]|mat[oó]|'
                     r'encontr[oó]|descubri[oó]|decidi[oó]|huy[oó]|parti[oó]|'
                     r'arrived|returned|entered|died|killed|discovered|decided|escaped|departed)\b',
                     re.IGNORECASE)
_ABBREVIATION = re.compile(r'\b(?:[A-ZÁÉÍÓÚÑ]|Sr|Sra|Ud|Dr|Mr|Mrs|St)\.$')
_STOP = {'aquel', 'aquella', 'capitulo', 'chapter', 'dios', 'don', 'dona', 'el', 'ella',
         'en', 'esta', 'gutenberg', 'inicio', 'la', 'las', 'los', 'luego', 'pero',
         'por', 'pues', 'que', 'senor', 'senora', 'sin', 'tal', 'the', 'then', 'this',
         'todos', 'una', 'usted'}


def analyze(fragments):
    """Read every fragment, then group traceable selections by chapter."""
    grouped = defaultdict(list)
    counts = Counter()
    for chunk, locator, body in fragments:
        position = _LOCATOR.fullmatch(locator)
        if not position or not body or public_text_has_injection(body):
            continue
        section, heading, start, _ = position.groups()
        if re.match(r'^(?:índice|indice|prólogo|prologo|preface|table of contents)\b', heading, re.I):
            continue
        previous = 0
        for stop in re.finditer(r'[.!?]+(?=\s|$)|\n\s*\n|\Z', body):
            if _ABBREVIATION.search(body[max(previous, stop.start()-12):stop.end()]):
                continue
            start_char, previous = previous, stop.end()
            original = body[start_char:stop.end()]
            literal = original.strip()
            if not 35 <= len(literal) <= 310:
                continue
            names = {name[0] for name in _NAMES.finditer(literal)
                     if not any(normalize_identity(word) in _STOP for word in name[0].split())}
            counts.update(names)
            offset = int(start) + start_char + len(original) - len(original.lstrip())
            grouped[int(section)].append((chunk, heading, offset, literal, names))
    names = {name for name, n in counts.items() if n >= 3}
    sections = {}
    for section, rows in sorted(grouped.items()):
        evidence = []
        for chunk, heading, offset, literal, mentioned in rows:
            people = sorted(mentioned & names, key=lambda name: (-counts[name], name))[:6]
            relation = _RELATIONS.search(literal) or _EN_RELATIONS.search(literal)
            if relation and not {relation['subject'], relation['object']} <= names:
                relation = None
            if not (people and _ACTION.search(literal)) and not relation:
                continue
            evidence.append({'kind': 'relation' if relation else 'event', 'people': people,
                             'relation': relation.groupdict() if relation else None, 'proof': literal,
                             'chunk': chunk, 'offset': offset, 'heading': heading})
        # Limit storage but preserve order across the beginning, middle and end.
        if len(evidence) > 12:
            relations = [entry for entry in evidence if entry['kind'] == 'relation'][:4]
            events = [entry for entry in evidence if entry['kind'] == 'event']
            slots = min(12 - len(relations), len(events))
            if len(events) > slots:
                events = [events[round(i * (len(events) - 1) / (slots - 1))] for i in range(slots)]
            evidence = sorted([*relations, *events], key=lambda entry: entry['offset'])
        sections[section] = evidence
    return sections, len({name for seq in sections.values() for entry in seq for name in entry['people']})


def process_one(connect, allowed):
    if not allowed():
        return False
    with connect() as db, db.cursor() as cursor:
        cursor.execute("""SELECT i.document_id,i.sha256,i.record FROM library_library_items i
            LEFT JOIN narrative_run r ON r.document_id=i.document_id AND r.sha256=i.sha256 AND r.revision>=%s
            WHERE i.status='active' AND r.document_id IS NULL ORDER BY i.document_id LIMIT 1""", (VERSION,))
        item = cursor.fetchone()
        if not item:
            return False
        document, digest, record = item
        cursor.execute('SELECT chunk_id,locator,body FROM library_chunks WHERE document_id=%s', (document,))
        fragments = cursor.fetchall()
    rights = json.loads(record).get('rights', {})
    permitted = rights.get('jurisdiction') == 'CL' and rights.get('edition_covered') is True
    if not allowed():
        return False
    sections, names = analyze(sorted(fragments, key=_source_order)) if permitted else ({}, 0)
    events = sum(fact['kind'] == 'event' for facts in sections.values() for fact in facts)
    relations = sum(fact['kind'] == 'relation' for facts in sections.values() for fact in facts)
    with connect() as db, db.cursor() as cursor:
        cursor.executemany('INSERT IGNORE INTO narrative_section VALUES (%s,%s,%s,%s,%s)',
                           [(document,digest,VERSION,number,json.dumps(facts, ensure_ascii=False))
                            for number,facts in sections.items()])
        cursor.execute("""INSERT INTO narrative_run(document_id,sha256,revision,sections,fragments,names,events,relations)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s) AS incoming ON DUPLICATE KEY UPDATE sha256=incoming.sha256,
          revision=incoming.revision,sections=incoming.sections,fragments=incoming.fragments,names=incoming.names,
          events=incoming.events,relations=incoming.relations,processed_at=CURRENT_TIMESTAMP(6)""",
                       (document,digest,VERSION,len(sections),len(fragments) if permitted else 0,names,events,relations))
        db.commit()
    return True


def _source_order(fragment):
    parts = _LOCATOR.fullmatch(fragment[1])
    return (int(parts[1]), int(parts[3])) if parts else (0, 0)


def facts_for_book(book, *, kind='event', section=None, spoiler_free=False):
    alias = getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', '')
    if not alias:
        return []
    document, digest = book['library_document_id'], book['original_sha256']
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute("""SELECT s.section_no,s.evidence FROM narrative_section s
              JOIN library_library_items i ON i.document_id=s.document_id AND i.sha256=s.sha256
              WHERE s.document_id=%s AND s.sha256=%s AND s.revision=%s AND i.status='active'
              ORDER BY s.section_no""", (document,digest,VERSION))
            rows = cursor.fetchall()
    except DatabaseError:
        return []
    if spoiler_free and rows:
        if len(rows) < 4:
            return []  # A single section has no independently located spoiler-safe boundary.
        rows = rows[:max(1, len(rows)//4)]
    groups = []
    for number, payload in rows:
        if section is None or section == number:
            groups.append([dict(fact, section=number) for fact in json.loads(payload) if fact['kind'] == kind])
    nonempty = [entry for entry in groups if entry]
    if not nonempty:
        return []
    if len(nonempty) == 1:
        return nonempty[0][:3]
    return [nonempty[pos][0] for pos in sorted({0,len(nonempty)//2,len(nonempty)-1})]


def passage_quote(body, clue):
    body = body.strip()
    if len(body) <= 440:
        return body
    words = re.sub(r'^(?:el|la|los|las|un|una) ', '', clue).split()
    match = re.search(r'\b' + r'\s+'.join(map(re.escape, words)) + r'\b', body, re.I)
    if match is None:
        informative = sorted((part for part in words if len(part) > 4), key=len, reverse=True)
        if informative:
            match = re.search(r'\b(?:' + '|'.join(map(re.escape, informative)) + r')\b', body, re.I)
    start = max(0, match.start() - 150) if match else 0
    if start:
        first_space = re.search(r'\s', body[start:start+30])
        start += first_space.end() if first_space else 0
    excerpt = body[start:start+440]
    if start + len(excerpt) < len(body):
        excerpt = excerpt.rsplit(maxsplit=1)[0] + '…'
    return ('…' if start else '') + excerpt


def original_excerpt_fallback(request, sources):
    """Keep verifiable original passages when a generated synopsis fails its audit."""
    from .literary_ai import ChatResult, canonical_sources
    from .literary_identity import title_matches

    if request.get('task') != 'summary':
        return None
    books = [source for source in sources if source.get('kind') == 'book'
             and source.get('library_document_id') and source.get('original_sha256')
             and title_matches(request['title'], source)]
    if len(books) != 1:
        return None
    book, = books
    originals = [source for source in sources if source.get('kind') == 'excerpt'
                 and source.get('library_document_id') == book['library_document_id']
                 and source.get('original_sha256') == book.get('original_sha256')
                 and source.get('language') == 'es'
                 and source.get('locator', '').startswith('Sección ')
                 and not public_text_has_injection(source['description'])]
    if not originals:
        return None
    lines = [f'- **{source["locator"]}**. «{source["description"].strip()}»' for source in originals[:3]]
    references = canonical_sources([book, *originals[:3]], 4)
    return ChatResult(f'Puedo mostrarte pasajes del texto original de **{book["title"]}**, de {book["author"]}. '
                      'Las citas dan una idea de lo que ocurre en la obra.\n\n'
                      + '\n'.join(lines) + f'\n\nEdición: {book["url"]}',
                      'answered', True, references,
                      [{'title':book['title'],'author':book['author'],'source_id':references[0]['id']}],
                      'sources','analysis',{'native_mysql':True,'partial_evidence':True})


def answer_indexed(message):
    from .ai_library_router import library_catalogue, library_fragments
    from .literary_ai import ChatResult, canonical_sources
    from .literary_identity import title_matches

    value = normalize_identity(message)
    metadata = re.fullmatch(r'(en que ano se publico|de que ano es|cuando se publico|de que genero es) (.+)', value)
    matched = re.fullmatch(r'(?:dime |muestrame )?(?:los |las )?'
                           r'(acontecimientos|relaciones|resumen por capitulos) (?:de|del) (.+)', value)
    passage = re.fullmatch(r'(?:busca|muestrame|dame) (?:un )?(?:pasaje|fragmento) (?:de|del) '
                           r'(.+?) (?:sobre|donde) (.{8,180})', value)
    if not (matched or metadata or passage):
        return None
    task, title = ('passage', passage[1]) if passage else (matched or metadata).groups()
    spoilers = title.endswith(' sin spoilers')
    title = title.removesuffix(' sin spoilers')
    books = [book for book in library_catalogue(title) if title_matches(title,book)]
    if len(books) != 1:
        return None
    book, = books
    if passage:
        fragments = [source for source in library_fragments(passage[2], [book], semantic=True, maximum=3)
                     if not source.get('front_matter') and not public_text_has_injection(source['description'])]
        if not fragments:
            return None
        lines = []
        for source in fragments:
            lines.append(f'- **{source["locator"]}**. «{passage_quote(source["description"], passage[2])}»')
        sources = canonical_sources([book, *fragments], 4)
        language = {'en':'inglés','es':'español','fr':'francés','pt':'portugués'}.get(book.get('language'))
        edition = f' en {language}' if language else ''
        return ChatResult(f'Estos pasajes de **{book["title"]}** pertenecen a la edición original{edition}.\n\n'
                          + '\n'.join(lines) + f'\n\nEdición: {book["url"]}',
                          'answered', True, sources,
                          [{'title':book['title'],'author':book['author'],'source_id':sources[0]['id']}],
                          'sources','analysis',{'native_mysql':True,'literal_original_excerpt':True})
    if metadata:
        year = task != 'de que genero es'
        field, proof = ('original_publication_year','publication_evidence') if year else ('reviewed_genre','genre_source_url')
        if not book.get(field):
            return None
        claim = (f'**{book["title"]}** se publicó en **{book[field]}**.' if year else
                 f'La fuente bibliográfica clasifica **{book["title"]}** como **{book[field]}**.')
        source = {**book,'kind':'web','url':book[proof],'description':claim,
                  'source':'Fuente bibliográfica de la edición'}
        sources = canonical_sources([book,source], 2)
        return ChatResult(claim+f'\n\nFuente: {book[proof]}', 'answered', True, sources,
                          [{'title':book['title'],'author':book['author'],'source_id':sources[0]['id']}],
                          'sources', 'analysis', {'native_mysql':True})
    kind = 'relation' if task == 'relaciones' else 'event'
    facts = facts_for_book(book, kind=kind, spoiler_free=spoilers)
    if not facts:
        return None
    heading = f'Pasajes documentados de **{book["title"]}**. '
    heading += 'Seleccioné pasajes de las primeras secciones.' if spoilers else 'Los pasajes están en orden narrativo.'
    full = [book]
    lines = []
    for fact in facts:
        source = {**book,'kind':'excerpt','description':fact['proof'],'book_id':fact['chunk'],
                  'locator':f'Sección {fact["section"]}: {fact["heading"]}; carácter {fact["offset"]}',
                  'read_mode':'pasaje literal de la edición autorizada'}
        full.append(source)
        lines.append(f'- **{source["locator"]}**. «{fact["proof"]}»')
    sources = canonical_sources(full, 5)
    return ChatResult(heading+'\n\n'+'\n'.join(lines)+f'\n\nEdición: {book["url"]}',
                      'answered', True, sources,[{'title':book['title'],'author':book['author'],'source_id':sources[0]['id']}],
                      'sources','analysis',{'native_mysql':True,'narrative_index_sections':len({f["section"] for f in facts})})
