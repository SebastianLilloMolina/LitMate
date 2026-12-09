"""Respuestas breves por extracción de fichas, sin inventar con otro modelo.

Las fichas originales incluidas permiten arrancar sin Internet ni preparar una
base. No se escriben en datos de usuario. Fuera de este alcance acotado continúa
el pipeline existente con sus verificaciones y el mismo presupuesto temporal.
"""
import json
import re
import hashlib
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from .literary_ai import (ChatResult, canonical_sources, forbidden_output, has_excerpt, normalized,
                          obvious_rejection, requires_exact_text, requested_book_count,
                          sanitized_history, validate_draft, validate_recommendation_text)
from .literary_language import request_text


# La envoltura de una referencia parcial no forma parte de las frases
# auditadas. El caché la retira antes de volver a validar el mismo contenido.
REFERENCE_PREFIX = 'Encontré estas referencias relacionadas con tu consulta:\n\n'
REFERENCE_SUFFIX = ('\n\nSon pasajes atribuidos a sus fuentes, no fichas bibliográficas ni una verificación '
                    'independiente de todos sus datos. No puedo confirmar con ellos todas las partes de tu consulta.')
# Una sinopsis o un análisis no es una lista de referencias: la envoltura debe
# presentar la respuesta parcial con naturalidad sin prometer una ficha.
SUMMARY_PREFIX = 'Esto es lo que dicen las fuentes consultadas:\n\n'
SUMMARY_SUFFIX = ('\n\nLos pasajes son literales y están atribuidos a sus fuentes; no sustituyen la lectura '
                  'de la obra ni confirman por sí solos todos sus datos.')


@lru_cache(maxsize=1)
def _bundled():
    from .ai_catalog_fallback import reviewed_catalogue_editions
    from .literary_identity import stable_work_id
    from .literary_library import curated_aliases
    from .literary_knowledge import seed_works
    data = json.loads((Path(__file__).parent / 'data' / 'verified_readings.json').read_text(encoding='utf-8'))
    result = []
    editions = [{
        'title': book['title'], 'author': book['author'], 'url': book['source_url'],
        'description': book['description'], 'categories': book['categories'], 'language': book['language'],
        'year': book.get('publication_year') or book.get('published_date', '')[:4],
        'publication_scope': 'edition', 'isbns': [book['isbn_13']], 'spoiler_free_summary': True,
    } for book in reviewed_catalogue_editions() if book.get('description')]
    for work in [*seed_works(), *data['works'], *editions]:
        result.append({**work, 'kind': 'book', 'source': 'Conocimiento literario local',
            'work_id': stable_work_id(work['title'], work['author']),
            'confirmed_aliases': [*work.get('confirmed_aliases', []),
                                  *curated_aliases(work['title'], work['author'])],
            'synopsis': work['description'], 'read_mode': 'ficha factual original; no texto de la obra',
            'license': work.get('license', data['license']),
            'provenance': 'litmate_verified_readings_v1'})
    return result


def quick_knowledge_sources(query, maximum=8):
    """Recupera fichas de arranque con el mismo ranking léxico de la biblioteca.

    Superposición de solo lectura: no importa fichas automáticamente a SQLite
    ni sustituye una ficha propia con una versión incluida en el programa.
    """
    from .literary_knowledge import search_knowledge
    from .literary_identity import same_work
    local = search_knowledge(query, maximum=maximum)
    from .bibliographic_repository import lookup_sources
    # Una identidad mínima nueva no desplaza una ficha narrativa ya verificada.
    protected = [source for source in [*local, *_bundled()] if source.get('description')]
    local.extend(source for source in lookup_sources(query, maximum=maximum)
                 if not any(same_work(source, old) for old in protected))
    from .ai_library_router import library_catalogue
    # Son fichas de originales con permiso explícito; no textos generados.
    local.extend(library_catalogue(query))
    # El índice persistente devuelve evidencia pública vigente, nunca textos
    # generados ni respuestas de otro lector. La suficiencia se verifica después.
    from .literary_memory import retrieve_evidence
    from .ai_progress import measure_stage
    try:
        with measure_stage('knowledge_lookup'):
            books, sources = retrieve_evidence(query, limit=maximum)
            # Wikipedia snapshots are web evidence; their work identity lives
            # in memory_works, not in an additional catalogue source row.
            # Keep that returned identity or scoped character/plot evidence
            # becomes unusable despite having passed storage validation.
            for book in books:
                if (any(same_work(source, book) for source in sources)
                        and not any(source.get('kind') == 'book' and same_work(source, book)
                                    for source in [*local, *sources])):
                    local.append(book)
            # No fusionar una redacción original con la URL de otra ficha.
            # Los metadatos mínimos no desplazan una sinopsis ya revisada.
            protected = [s for s in local if s.get('kind') == 'book'] + list(_bundled())
            extra = [s for s in sources if not (s.get('kind') == 'book'
                and any(same_work(s, old) for old in protected))]
            local.extend(extra)
    except (OSError, ValueError):
        pass
    return bundled_knowledge_sources(query, maximum=maximum, existing=local)


def bundled_knowledge_sources(query, maximum=8, *, existing=()):
    """Prioriza las fichas revisadas cuando falta evidencia local del contenido."""
    from .books_google import source_synopsis
    from .literary_identity import same_work
    from .literary_knowledge import _score, knowledge_sources
    local = list(existing)
    ranked = []
    for work in _bundled():
        already_described = any(source.get('kind') == 'book' and same_work(source, work) and source_synopsis(source)
                                for source in local)
        if already_described and not work.get('facts'):
            continue
        facts = work.get('facts') or [{'topic': 'identification', 'source_url': work['url'],
            'text': work['description'], 'character_facts': work.get('character_facts', [])}]
        facts = [{**fact, 'fact_id': hashlib.sha256((work['work_id'] + fact['text']).encode()).hexdigest()[:32]}
                 for fact in facts]
        score = _score(query, work, facts)
        if score > 0:
            ranked.append((score, work, facts, already_described))
    ranked.sort(key=lambda item: -item[0])
    for _, work, facts, already_described in ranked[:3]:
        # Una identidad sin descripción puede anclar otras evidencias, pero no
        # debe ocupar el lugar de una ficha revisada que sí contiene las pistas.
        local = [source for source in local if not (source.get('kind') == 'book'
                 and same_work(source, work) and not source_synopsis(source))]
        reviewed = knowledge_sources(work, facts)
        if already_described:
            # Keep the existing bibliographic card and recover its missing reviewed passages.
            local.extend(reviewed[1:])
        else:
            local.extend(reviewed)
    return canonical_sources(local, maximum)


def _character_detail(message, targets, sources):
    """Reutiliza solo un papel literal de un personaje de la obra activa."""
    from .literary_identity import same_work
    from .literary_quality import required_fact_statements, validate_audit
    from .literary_evidence import validate_evidence
    value = request_text(message).strip('¿?¡!., ')
    if len(targets) != 1 or not re.match(r'^(?:y )?(?:quien (?:es|era)|'
            r'que (?:sucede|pasa|ocurre) con|hablame de)\b', value):
        return None
    books = [source for source in sources if source['kind'] == 'book' and same_work(source, targets[0])]
    if not books:
        return None
    matches = []
    for source in sources:
        if source['kind'] != 'web' or source.get('injection_detected') or not same_work(source, books[0]):
            continue
        for fact in source.get('character_facts', []):
            name, role = fact['name'], fact['role']
            if (re.search(r'(?<!\w)' + re.escape(normalized(name)) + r'(?!\w)', value)
                    and normalized(name) in normalized(source['description'])
                    and role in source['description']):
                matches.append((source, name, role))
    if len({(normalized(name), normalized(role)) for _, name, role in matches}) != 1:
        return None
    page, name, role = matches[0]
    selected = canonical_sources([books[0], page])
    book, page = selected
    text = f'**{name}**, en **{book["title"]}**, de **{book["author"]}**: {role}'
    draft = {'status': 'answer', 'basis': 'sources', 'text': text,
        'citations': [book['id'], page['id']], 'needs_web': False,
        'books': [{'title': book['title'], 'author': book['author'], 'source_id': book['id']}]}
    plan = {'questions': [message], 'search_queries': [], 'needs_contents': False,
            'needs_fresh_sources': False, 'spoilers_requested': False}
    audit = {'decision': 'approve', 'only_books': True,
        'coverage': [{'question_id': 1, 'status': 'answered'}],
        'claims': [{'statement': statement, 'verdict': 'supported', 'source_id': page['id'], 'evidence': role}
                   for statement in required_fact_statements(text)], 'search_queries': [], 'issues': []}
    try:
        validate_draft(draft, selected)
        validate_evidence(draft, selected, message)
        validate_audit(audit, plan, draft, selected, message, strict_facts=True)
    except (ValueError, TypeError):
        return None
    return ChatResult(text + '\n\nFuente de la ficha: ' + page['url'], 'answered', True, selected,
                      draft['books'], 'sources', 'analysis', {'verified_character_followup': True, 'audit': audit})


def named_reviewed_character_answer(message, history=()):
    """Ancla un nombre a una obra, con abreviaciones sólo dentro del contexto."""
    from .literary_identity import _history_works, same_work

    value = request_text(message).strip(' ¿?¡!.,')
    relative = re.fullmatch(r'(?:y )?quien (?:es|era) (?:el|la) '
                            r'(herman[oa]|padre|madre|hij[oa]) de ([a-z]+(?:[ -][a-z]+){1,5})', value)
    if relative:
        relation, other = relative.groups()
        matches = [(book, fact) for book in _bundled() for group in (book, *book.get('facts', []))
                   for fact in group.get('character_facts', [])
                   if re.match(re.escape(relation + ' de ' + other) + r'\b', request_text(fact['role']))]
        if len(matches) == 1:
            book, fact = matches[0]
            return _validated_result(message, [{**book, 'description': fact['name'] + '. ' + fact['role']}])
        return None
    match = re.fullmatch(r'(?:y )?quien (?:es|era) ([a-z]+(?:[ -][a-z]+){1,5})', value)
    affiliation = re.fullmatch(r'(?:(?:ok )?y )?(?:de (?:que|cual) (?:libro|novela|obra) es|'
                               r'en que (?:libro|novela|obra) aparece) ([a-z]+(?:[ -][a-z]+){0,5})', value)
    if not (match or affiliation):
        return None
    name = (match or affiliation)[1]
    if affiliation and ' ' not in name:
        recent = next(filter(None, map(_history_works, reversed(history))), [])
        names = {request_text(character['name']) for book in _bundled()
                 if any(same_work(book, work) for work in recent)
                 for facts in (book, *book.get('facts', [])) for character in facts.get('character_facts', [])
                 if request_text(character['name']).startswith(name + ' ')}
        if len(names) != 1:
            return None
        name, = names
    sources = bundled_knowledge_sources(name, maximum=16)
    matches = [(page, fact['name']) for page in sources if page['kind'] == 'web'
               for fact in page.get('character_facts', []) if request_text(fact['name']) == name]
    if not matches or len({name for _, name in matches}) != 1:
        return None
    character = matches[0][1]
    pages = [page for page, _ in matches]
    books = [source for source in sources if source['kind'] == 'book'
             and any(same_work(page, source) for page in pages)]
    query = f'Quién es {character}' if affiliation else message
    return _character_detail(query, books, [*books, *pages])


def reviewed_designation_answer(message, history):
    """Usa una comprobación editorial del nombre de un personaje de la obra activa."""
    from .literary_identity import resolve_followup_context, same_work, title_matches

    value = request_text(message).strip(' ¿?¡!.,')
    pattern = r'(?:y )?(?:(?:la|su) (criatura) tiene nombre(?: propio)?|como se llama (?:la|su) (criatura))(?: de (.{2,150}))?'
    match = re.fullmatch(pattern, value)
    if not match:
        return None
    label = match[1] or match[2]
    reference = resolve_followup_context('ese libro', history) if not match[3] else None
    if reference and (reference['ambiguous'] or len(reference['books']) != 1):
        return None
    for book in _bundled():
        fact = book.get('character_designation', {})
        if fact.get('label') != label:
            continue
        if match[3] and not title_matches(match[3], book):
            continue
        if reference and not same_work(book, reference['books'][0]):
            continue
        return _validated_result(message, [{**book, 'url': fact['source_url'],
                                           'description': fact['description']}])
    return None


def _stored_relationship(message, targets, sources):
    """Resuelve una relación explícita almacenada, sin inferir vínculos nuevos."""
    value = request_text(message).strip('¿?¡!., ')
    if (not re.fullmatch(r'(?:que|cual) relacion (?:existe |hay )?entre .+', value)
            or re.search(r'[;\n]|\b(?:ademas|tambien|porque|compara|analiza|explica)\b', value)):
        return None
    from .literary_identity import same_work, normalize_identity, work_identity
    from .literary_memory import _literal_facts
    from .literary_quality import required_fact_statements, validate_audit
    from .literary_evidence import validate_evidence
    books = [source for source in sources if source['kind']=='book' and
        ((len(targets)==1 and same_work(source,targets[0])) or
         (not targets and normalize_identity(source['title']) in value))]
    if len({(normalized(book['title']),normalized(book['author'])) for book in books})!=1:
        return None
    book=books[0]
    matches=[]
    for source in sources:
        if not source.get('memory_verified') or source['kind']!='web' or not same_work(source,book):
            continue
        for fact in _literal_facts(source.get('literary_facts',[]),source['description'],'literary_facts'):
            subject,relation,obj=fact.get('subject',''),fact.get('relation',''),fact.get('value','')
            if (fact.get('topic')=='relationships' and subject and relation and obj and
                    normalize_identity(subject) in value and normalize_identity(obj) in value):
                remaining=re.sub(r'^(?:que|cual) relacion (?:existe |hay )?entre ','',value)
                identity=work_identity(book)
                titles=[book['title'],*(alias['title'] for alias in identity.get('confirmed_aliases',[]))]
                for title in titles:
                    remaining=re.sub(r'\s+en\s+(?:(?:el libro|la novela)\s+)?'+
                        re.escape(normalize_identity(title))+r'$','',remaining)
                pair=(normalize_identity(subject),normalize_identity(obj))
                if remaining not in {pair[0]+' y '+pair[1],pair[1]+' y '+pair[0]}:
                    continue
                matches.append((source,fact))
    if len({(f['subject'],f['relation'],f['value']) for _,f in matches})!=1:
        return None
    page,fact=matches[0]
    selected=canonical_sources([book,page])
    page=selected[1]
    text=f'En **{book["title"]}**, **{fact["subject"]}** es {fact["relation"]} de **{fact["value"]}**.'
    draft={'status':'answer','basis':'sources','text':text,'citations':[1,2],'needs_web':False,
           'books':[{'title':book['title'],'author':book['author'],'source_id':1}]}
    plan={'questions':[message],'search_queries':[],'needs_contents':False,'needs_fresh_sources':False,'spoilers_requested':False}
    audit={'decision':'approve','only_books':True,'coverage':[{'question_id':1,'status':'answered'}],
        'claims':[{'statement':statement,'verdict':'supported','source_id':2,'evidence':fact['evidence']}
                  for statement in required_fact_statements(text)],'search_queries':[],'issues':[]}
    try:
        validate_draft(draft,selected)
        validate_evidence(draft,selected,message)
        validate_audit(audit,plan,draft,selected,message,strict_facts=True)
    except (ValueError,TypeError):
        return None
    suffix='\nWikipedia contributors · CC BY-SA 4.0.' if page.get('license')=='CC-BY-SA-4.0' else ''
    return ChatResult(text+'\n\nFuente: '+page['url']+suffix,'answered',True,selected,draft['books'],
                      'sources','analysis',{'verified_stored_relationship':True,'audit':audit,'model_calls':0})


def _validated_result(message, chosen, *, recommendation=False, headings=None):
    """Audita cada frase copiada; los enlaces nunca se presentan como lectura nueva."""
    from .literary_quality import required_fact_statements, validate_audit
    from .literary_evidence import validate_evidence
    sources = canonical_sources(chosen, 5)
    lines = ['¡Claro!'] if recommendation else []
    books, claims = [], []
    for index, source in enumerate(sources, 1):
        heading = (headings or {}).get(source['title'])
        title = (f'**{heading}**, en **{source["title"]}**, de **{source["author"]}**:' if heading
                 else f'**{source["title"]} — {source["author"]}**:')
        proof = source['description']
        text = proof.removeprefix(heading + ': ') if heading else proof
        if not text or len(text) > 600:
            return None
        lines.append((f'{index}. ' if recommendation else '') + title + ' ' + text)
        books.append({'title': source['title'], 'author': source['author'], 'source_id': source['id']})
        for statement in required_fact_statements(title + ' ' + text):
            evidence = proof
            if len(proof) > 300:
                sentence = statement.removeprefix(title).strip()
                evidence = sentence if sentence in proof else ''
            if not 8 <= len(evidence) <= 300:
                return None
            claims.append({'statement': statement, 'verdict': 'supported',
                           'source_id': source['id'], 'evidence': evidence})
    draft = {'status': 'answer', 'basis': 'sources', 'text': '\n\n'.join(lines),
             'citations': [source['id'] for source in sources], 'books': books, 'needs_web': False}
    plan = {'questions': [message], 'search_queries': [], 'needs_contents': False,
            'needs_fresh_sources': False, 'spoilers_requested': False}
    audit = {'decision': 'approve', 'only_books': True,
             'coverage': [{'question_id': 1, 'status': 'answered'}],
             'claims': claims, 'search_queries': [], 'issues': []}
    try:
        validate_draft(draft, sources)
        validate_recommendation_text(draft, sources)
        validate_evidence(draft, sources, message)
        validate_audit(audit, plan, draft, sources, message, strict_facts=True)
    except (ValueError, TypeError):
        return None
    urls = [source['url'] for source in sources if source.get('url')]
    text = draft['text'] + ('\n\nFuentes de las fichas:\n' + '\n'.join(urls) if urls else '')
    return ChatResult(text, 'answered', True, sources, books, 'sources',
                      'recommend' if recommendation else 'summary',
                      {'verified_quick_answer': True, 'claim_checks': len(claims), 'audit': audit})


_SPOILER_FREE_PREFERENCE = re.compile(
    r'\bsin (?:spoilers?|(?:contar|decir|revelar) (?:el final|los finales|el desenlace|los desenlaces))\b')


def _simple_topic_request(message, query):
    """No perder filtros/subtemas desconocidos por reconocer solo una palabra."""
    from .books_google import book_topic_profile
    from .literary_constraints import BEGINNER_REQUIREMENT
    from .literary_research import is_topic_recommendation, evidence_requirements
    if not is_topic_recommendation(query) or evidence_requirements(message, 'recommend') != ['recommendation']:
        return False
    value = BEGINNER_REQUIREMENT.sub('', _SPOILER_FREE_PREFERENCE.sub('', request_text(message))).strip('¿?¡!., ')
    if re.search(r'[;\n]|[.!?]\s+\S', value) or re.search(
            r'\b(?:no|sin|excepto|publicad\w*|recientes?|novedades?|actuales?|'
            r'breves?|cortos?|largos?|infantil\w*|juvenil\w*|principiantes?|'
            r'paginas?|siglo|autor|autora|similares?|parecidos?|personajes?|'
            r'compara\w*|explica\w*|resume\w*|analiza\w*)\b', value):
        return False
    profile = book_topic_profile(query)
    if not profile['structured']:
        return False
    # Elimina únicamente materias reconocidas y palabras de petición. Un
    # subtema no cubierto («submarinos», «frente oriental») conserva el flujo normal.
    residue = BEGINNER_REQUIREMENT.sub('', _SPOILER_FREE_PREFERENCE.sub('', request_text(query)))
    residue = re.sub(r'\s+(?:que se(?:a|an) buen(?:o|a|os|as)|que valga(?:n)? la pena)\s*[?!.]*$',
                     '', residue)
    # Match every facet against the original query. Removing an overlapping
    # subject first can destroy a longer geographical phrase from the same
    # dictionary ("history of ..."), falsely leaving an unknown restriction.
    covered = set()
    for row in (*profile['subjects'], *profile['places']):
        for match in re.finditer(row[1], residue):
            covered.update(range(match.start(), match.end()))
    residue = ''.join(' ' if index in covered else char for index, char in enumerate(residue))
    residue = re.sub(r'\b(?:en|idioma) (?:espanol|castellano|ingles|frances|aleman|portugues|japones)\b', ' ', residue)
    allowed = set('hola por favor recomiendame recomienda recomiendas recomendas recomendarme '
                  'recomendar recomendarias recomendases sugiereme sugieres sugeris que puedo podria '
                  'puedes podrias me aconsejas aconsejarias quiero quisiera gustaria interesa '
                  'leer lectura lecturas libros libro novelas novela obras obra titulos titulo '
                  'opciones opcion ensayos ensayo algo algun alguna algunos algunas necesito '
                  'busco buscando estoy dame dime aprender entender sobre acerca de del el la los '
                  'las en y para a un una uno dos tres cuatro cinco mas otros otras otro otra '
                  'distintos diferentes autores son sean seanme tambien también ademas además '
                  'que trate traten hable aborde con'.split())
    return all(word in allowed or word in {'1', '2', '3', '4', '5'}
               for word in re.findall(r'\w+', residue))


def surprise_reading_answer(message, history):
    """Elige lecturas documentadas al azar sin heredar el género anterior."""
    from random import sample
    from .literary_identity import same_work

    value = request_text(message).strip(' ¿?¡!.,')
    reset = re.match(r'^(?:ya[ ,]+)?cambiando de tema\b', normalized(message).strip(' ¿?¡!.,'))
    fresh = reset and re.fullmatch(r'(?:dame|recomiendame|sugiereme) un libro', value)
    surprise = re.fullmatch(r'(?:(?:ya[, ]+)?po[, ]+)?sorprendeme'
                            r'(?: con (?:algo(?: para leer)?|un libro|una lectura))?', value)
    sample_of_taste = re.fullmatch(
        r'(?:(?:dime|decime|cuentame) (?:cual es )?|cual es )?tu '
        r'(?:libro|lectura|novela) favorit[oa]|(?:que|cual) (?:libro|novela) (?:te gusta|te gustaria) mas',
        value)
    if not fresh and not surprise and not sample_of_taste and not re.fullmatch(r'(?:dame|recomiendame|sugiereme|quiero|busco) '
                        r'(?:(?:algun[oa]?|un[oa]?|[2-5]|dos|tres|cuatro|cinco|otros?) )?'
                        r'(?:libros?|lecturas?|novelas?) (?:random|al azar|aleatori[oa]s?)', value):
        return None
    count = requested_book_count(message) or 1
    previous = [book for turn in sanitized_history(history) for book in turn['books']]
    pool = [book for book in _bundled() if book.get('spoiler_free_summary') is True
            and not any(same_work(book, old) for old in previous)]
    if surprise or sample_of_taste:
        # Una invitación abierta a leer suele pedir una lectura agradable.
        # Conserva los manuales para consultas de propósito o tema explícito.
        reading = [book for book in pool if re.search(
            r'\b(?:ficcion|novela|cuentos?|fantasia|manga|poesia|poema|distopia|memorias)\b',
            normalized(' '.join(book.get('categories', []))).replace('no ficcion', ''))]
        pool = reading or pool
    if not pool:
        return None
    result = _validated_result(message, sample(pool, min(count, len(pool))), recommendation=True)
    if result is not None:
        result.diagnostics['surprise_pick'] = True
        if sample_of_taste:
            result.text = result.text.replace('¡Claro!', 'Si tuviera que elegir una lectura para compartir contigo, me quedaría con esta.', 1)
    return result


def reviewed_title_answer(message):
    """Una mención inequívoca de una ficha revisada merece una introducción."""
    from .literary_identity import same_author_name, same_work, title_matches

    value = request_text(message).strip(' ¿?¡!.,')
    value = re.sub(r'^(?:(?:el|la) )?(?:libro|obra) (?:de )?', '', value)
    if not re.fullmatch(r'[\w-]+(?: [\w-]+){0,11}', value):
        return None
    if ' ' not in value and not any(
            normalized(alias['title']) == value
            for source in _bundled() for alias in source.get('confirmed_aliases', [])):
        # A single common word should not pick a catalogue title.
        return None
    matches = []
    for source in _bundled():
        if source.get('spoiler_free_summary') is not True:
            continue
        identity = title_matches(value, source)
        if not identity and ' de ' in value:
            title, author = value.rsplit(' de ', 1)
            title_without_article = re.sub(r'^(?:el|la|los|las) ', '', title)
            identity = (title_matches(title, source) or title_matches(title_without_article, source)) and (
                same_author_name(author, source['author'])
                or author == normalized(source['author']).split()[-1]
                or author == normalized(source['author']).split()[0])
        if identity and not any(same_work(source, old) for old in matches):
            matches.append(source)
    return _validated_result(message, matches) if len(matches) == 1 else None


def _reviewed_origin(value, records):
    """Responde sólo cuando una ficha identifica el origen de la entidad pedida."""
    query = re.fullmatch(
        r'(?:de que (?:planeta|mundo|lugar|pais)|de donde) (?:son|vienen|proceden|provienen) '
        r'(?:(?:el|la|los|las) )?([\w ]{2,65}?) (?:en|de) ([^?!;]{2,180})'
        r'(?:\?\s*¿?de [^?!;]{2,65})?', value)
    if not query:
        return None
    from .literary_identity import title_matches
    matches = [record for record in records if title_matches(query[2], record)]
    if len(matches) != 1:
        return None
    record = matches[0]
    fact = next((line.strip() for line in re.split(r'(?<=[.!?])\s+', record['description'])
                 if re.search(r'\b' + re.escape(query[1]) + r'\s+(?:proceden|provienen|vienen) de\b',
                              normalized(line))), '')
    return {**record, 'description': fact, 'synopsis': fact} if fact else None


def quick_answer(message, history=None, *, topic_context=None, search=None):
    """Primero fichas locales; opcionalmente catálogos para una materia conocida."""
    if (not isinstance(message, str) or has_excerpt(message) or obvious_rejection(message)
            or requires_exact_text(message)):
        return None
    history = sanitized_history(history or [])
    from .literary_ai import contradiction_correction
    correction = contradiction_correction(message, history)
    if correction is not None:
        return correction
    topic_context = topic_context or {}
    query = topic_context.get('query') or message
    value = request_text(message).strip('¿?¡!., ')
    bundled = _bundled()
    origin = _reviewed_origin(value, bundled)
    if origin is not None:
        return _validated_result(message, [origin])
    spoiler_free = re.fullmatch(r'(?:resume|resumen de|de que trata)\s+(?:(?:el argumento|la trama) (?:de|del) )?(.{2,150}) sin spoilers?',value)
    if spoiler_free:
        from .literary_identity import normalize_identity, title_matches
        title = re.sub(r'^(?:el|la)\s+', '', spoiler_free[1], flags=re.I)
        candidates = [source for source in bundled if source.get('spoiler_free_summary') is True
            and (title_matches(spoiler_free[1], source) or title_matches(title, source)
                or normalize_identity(title) in {
                    normalize_identity(source['title']+' de '+source['author']),
                    normalize_identity(source['title']+' de '+source['author'].split()[0])})]
        if len(candidates) == 1:
            return _validated_result(message, candidates)
    if _simple_topic_request(message, query):
        from .books_google import rank_book_sources
        from .literary_constraints import recommendation_constraints, constraints_match
        from .literary_identity import same_work
        from .literary_ai import recommendation_sources
        constraints = recommendation_constraints(query)
        constraints.update({key: val for key, val in recommendation_constraints(message).items() if val})
        requested = requested_book_count(message)
        spoiler_free = bool(_SPOILER_FREE_PREFERENCE.search(value))
        if requested is None and re.search(r'\b(?:otro|otra|algun|alguna)\s+(?:libro|obra|lectura|novela|opcion)\b', value):
            requested = 1
        limit = requested or 3
        minimum = requested or (2 if re.search(r'\b(?:libros|novelas|obras|titulos|lecturas|opciones)\b', value) else 1)
        different_authors = bool(re.search(r'\b(?:distintos?|diferentes?) autores?\b', value))
        from .literary_ai import recommendation_exclusions
        previous = recommendation_exclusions(message, history, topic_context)
        sources = rank_book_sources(bundled, query, distinct_works=True)
        sources = [source for source in sources if constraints_match(source, constraints)
                   and (not spoiler_free or source.get('spoiler_free_summary') is True)]
        sources = recommendation_sources(canonical_sources(sources), limit,
                                         different_authors=different_authors, excluded=previous)
        if len(sources) >= minimum:
            result = _validated_result(message, sources[:limit], recommendation=True)
            if result is not None:
                return result
        if search is not None:
            from .ai_catalog_fallback import grounded_topic_fallback
            from .ai_budget import BudgetExpired
            try:
                # La consulta conserva cantidad y filtros explícitos originales.
                found = search(query)
                filtered = rank_book_sources([source for source in found if constraints_match(source, constraints)],
                                             query, distinct_works=True)
                filtered = recommendation_sources(canonical_sources(filtered), limit,
                                                  different_authors=different_authors, excluded=previous)
                from .ai_catalog_fallback import _topic_catalogue_origin
                from .books_google import source_synopsis
                # Descripción literal de fichas, sin pasar por answer/audit del
                # modelo cuando la tarea solo pide opciones de lectura.
                descriptive = [{**source, 'description': source_synopsis(source)} for source in filtered
                    if _topic_catalogue_origin(source) and source_synopsis(source)
                    and (not spoiler_free or source.get('spoiler_free_summary') is True)
                    and source_synopsis(source) in source.get('description', '')
                    and len(source_synopsis(source)) <= 300]
                if descriptive and (not requested or len(descriptive) >= requested):
                    result = _validated_result(message, descriptive[:limit], recommendation=True)
                    if result is not None:
                        return result
                if requested:
                    query += f', {requested} libros'
                return grounded_topic_fallback(query, filtered)
            except (BudgetExpired, TimeoutError, OSError, ValueError):
                return None
        return None
    # Solo una sinopsis o autoría simple; no responder a «el final» con la ficha.
    clauses = re.sub(r'^y\s+', '', value)
    if re.search(r'[.!?]\s+\S|[;\n]', clauses) or re.search(
            r'\b(?:y|e|ademas|tambien)\s+(?:(?:sus?|los?|las?|el|de)\s+)?'
            r'(?:dime|explica|resume|que|quien|quienes|como|cual|cuales|quiero|'
            r'personajes?|argumento|trama|relaciones?|enfoques?|diferencias?)\b', clauses):
        return None
    if re.search(r'\b(?:final|despues|spoiler\w*|premios?|ano|fecha|capitulo|pagina|'
                 r'compara\w*|analiza\w*|simbol\w*|interpreta\w*)\b', value):
        return None
    from .literary_identity import resolve_followup_context, same_work
    from .literary_research import resolve_verified_request
    reference = resolve_followup_context(message, history)
    if (len(reference['books']) == 1 and not reference['ambiguous']
            and re.fullmatch(r'(?:cuentame|hablame) mas (?:del|de la|sobre el|sobre la) '
                r'(?:primero|primer|primera|segundo|segunda|tercero|tercer|tercera|cuarto|cuarta|'
                r'quinto|quinta)(?: libro| novela| obra)?', value)):
        from .books_google import source_synopsis
        received = [source for turn in reversed(history) for source in turn['sources']
                    if source.get('kind') == 'book' and same_work(source, reference['books'][0])
                    and not source.get('conflicts_with') and not source.get('injection_detected')
                    and source.get('source') != 'Wikidata'
                    and source.get('policy') != 'openlibrary-minimal-metadata-v1']
        for source in received:
            synopsis = source_synopsis(source)
            if (synopsis and len(synopsis) <= 300 and synopsis in source.get('description', '')
                    and not re.search(r'\bTemas del catálogo\s*:', synopsis, re.I)):
                result = _validated_result(message, [{**source, 'description': synopsis}])
                if result is not None:
                    result.diagnostics['received_ordinal_synopsis'] = True
                    return result
    context_query = message + ' ' + ' '.join(book['title'] for book in
        resolve_followup_context(message, history)['books'])
    local = quick_knowledge_sources(context_query, maximum=12)
    local_books = [source for source in local if source['kind'] == 'book']
    extra = [source for source in bundled if not any(same_work(source, book) for book in local_books)]
    # canonical_sources elige la descripción más larga al fusionar fichas.
    # Aquí una ficha propia tiene prioridad aunque sea más breve: no mezclar
    # una redacción incluida en el programa con su URL/procedencia diferente.
    known = canonical_sources([*local, *extra], 32)
    verified = resolve_verified_request(message, known)
    reference = resolve_followup_context(message, history)
    targets = verified['books'] or (reference['books'] if not reference['ambiguous'] else [])
    relationship = _stored_relationship(message, targets, known)
    if relationship is not None:
        return relationship
    detail = _character_detail(message, targets, known)
    if detail is not None:
        return detail
    summary = re.search(r'\b(?:cuentame|hablame|resume|resumen|sinopsis|de que trata|'
                        r'que trata|mas del|mas sobre)\b', value)
    author = re.match(r'^(?:quien escribio|quien es (?:el autor|la autora))\b', value)
    if len(targets) != 1 or not (summary or author or verified['intent'] == 'summary'):
        return None
    candidates = [source for source in known if source['kind'] == 'book' and same_work(source, targets[0])]
    if not candidates:
        return None
    if author:
        source = candidates[0]
        result = ChatResult(f'**{source["title"]}** es una obra de **{source["author"]}**.', 'answered', True, [source],
                            [{'title': source['title'], 'author': source['author'], 'source_id': source['id']}],
                            'sources', 'author', {'verified_quick_answer': True})
        validate_draft({'status': 'answer', 'basis': 'sources', 'text': result.text,
                        'citations': [source['id']], 'books': result.books, 'needs_web': False}, [source])
        result.text += '\n\nFuente de la ficha: ' + source['url']
        return result
    narrative = [source for source in candidates if source.get('policy') != 'openlibrary-minimal-metadata-v1'
                 and not re.search(r'\bTemas del catálogo\s*:',source.get('description',''),re.I)
                 and 'metadatos bibliogr' not in source.get('read_mode', '').lower()
                 and source.get('source') != 'Wikidata']
    return _validated_result(message, narrative[:1]) if narrative else None


def book_links_answer(message, history):
    """Destinos reales de las tarjetas existentes; no asegura stock ni precios."""
    from .literary_identity import resolve_followup_context, same_work
    from .literary_quality import required_fact_statements, factual_statements, validate_audit
    from .literary_evidence import validate_evidence
    value = request_text(message).strip(' ¿?¡!.,')
    wants_title = bool(re.fullmatch(r'(?:y )?(?:dime|dame|repiteme) (?:el (?:nombre|titulo) del libro|el libro)', value))
    if not wants_title and not re.fullmatch(r'(?:y )?donde (?:puedo )?(?:encontrarlo|conseguirlo|comprarlo|'
                        r'buscarlo|encontrar ese libro|comprar ese libro)', value):
        return None
    turns = sanitized_history(list(history or []))
    reference = resolve_followup_context('ese libro', turns)
    if reference.get('ambiguous') or len(reference['books']) != 1:
        return None
    records = [source for turn in reversed(turns) for source in turn['sources']
               if source['kind'] == 'book' and same_work(source, reference['books'][0])]
    if not records:
        return None
    source = canonical_sources(records[:1])[0]
    identity = '**' + source['title'] + '** — ' + source['author'] + '.'
    note = 'Puedes usar los enlaces de la tarjeta para buscarlo; no puedo confirmar disponibilidad ni precio.'
    text = identity if wants_title else identity + '\n\n' + note
    proof = next((source[key] for key in ('title', 'author', 'description')
                  if 8 <= len(source.get(key, '')) <= 300), '')
    if not proof:
        return None
    draft = {'status': 'answer', 'basis': 'sources', 'text': text, 'citations': [1],
             'books': [{'title': source['title'], 'author': source['author'], 'source_id': 1}], 'needs_web': False}
    claims = [{'statement': sentence, 'verdict': 'supported', 'source_id': 1, 'evidence': proof}
              for sentence in required_fact_statements(identity)]
    claims.extend({'statement': sentence, 'verdict': 'unverified', 'source_id': 0, 'evidence': ''}
                  for sentence in factual_statements(note if not wants_title else ''))
    audit = {'decision': 'approve', 'only_books': True, 'claims': claims, 'issues': [], 'search_queries': [],
             'coverage': [{'question_id': 1, 'status': 'uncertain'}]}
    plan = {'questions': [message], 'search_queries': [], 'needs_contents': False,
            'needs_fresh_sources': False, 'spoilers_requested': False}
    try:
        validate_draft(draft, [source]); validate_evidence(draft, [source], message)
        validate_audit(audit, plan, draft, [source], message, strict_facts=True)
    except (ValueError, TypeError):
        return None
    return ChatResult(text, 'answered', True, [source], draft['books'], 'sources', 'author',
                      {'verified_book_links': True, 'model_calls': 0, 'audit': audit})


def publication_synopsis_answer(message, sources):
    """Fichas de una identidad literal con descripciones extractivas auditadas.

    No vuelve a pedir al modelo que invente razones o cambie quién realiza
    una acción cuando el proveedor ya aporta una explicación breve suficiente.
    """
    from .literary_research import publication_lookup_target, publication_matches
    from .ai_catalog_fallback import _topic_catalogue_origin
    from .books_google import source_synopsis
    from .literary_quality import factual_statements
    from .literary_web import public_text_has_injection
    target = publication_lookup_target(message)
    if not target:
        return None
    selected = []
    for source in sources:
        if (not _topic_catalogue_origin(source) or not publication_matches(source, target)
                or source.get('conflicts_with') or source.get('injection_detected')
                or public_text_has_injection(source.get('description', ''))):
            continue
        synopsis = source_synopsis(source)
        if synopsis.startswith('Temas del catálogo:'):
            continue
        passage = next((sentence for sentence in factual_statements(synopsis, strip_markers=False)
                        if 8 <= len(sentence) <= 300 and sentence in source.get('description', '')
                        and not sentence.lstrip().startswith('¿') and not sentence.rstrip().endswith('?')), '')
        if passage:
            selected.append({**source, 'description': passage})
        if len(selected) >= (requested_book_count(message) or 3):
            break
    if not selected:
        return None
    result = _validated_result(message, canonical_sources(selected, 5), recommendation=True)
    if result is not None:
        result.diagnostics.update(publication_synopsis_extractive=True, model_calls=0)
    return result


def catalogue_lookup_answer(message, history, search):
    """Autoría/sinopsis desde una identidad exacta, también sin Google Books.

    No elige el primer resultado de una búsqueda vaga ni usa la descripción de
    una edición como prueba de páginas, citas textuales, finales o publicación.
    """
    origin = re.fullmatch(r'(?:y )?(quien (?:lo|la) escribio) y de donde (?:era|es|venia)',
                          request_text(message).strip(' ¿?¡!.,'))
    if origin:
        result = catalogue_lookup_answer(origin[1], history, search)
        if result is None or result.status != 'answered' or len(result.books) != 1:
            return result
        from .literary_identity import same_author_name

        author = result.books[0]['author']
        proof = next((source for source in _bundled() if source.get('author_birthplace')
                      and source.get('author_biography_url') and same_author_name(author, source['author'])), None)
        if proof is None:
            result.text += '\n\nLas fuentes disponibles no me permiten confirmar de dónde era.'
            return result
        evidence = {'kind': 'web', 'title': author, 'source': 'Biografía editorial',
                    'url': proof['author_biography_url'], 'description': f'Nació en {proof["author_birthplace"]}.'}
        result.sources = canonical_sources([*result.sources, evidence])
        result.text += f'\n\n**{author}** nació en **{proof["author_birthplace"]}**.\n\nFuente: {evidence["url"]}'
        return result
    message = re.sub(r'(?i)^(\s*¿?\s*)y\s+',r'\1',message)
    if (has_excerpt(message) or obvious_rejection(message) or requires_exact_text(message)
            or re.search(r'\b(?:ademas|tambien|despues|premio|ano|fecha|'
                         r'capitulo|pagina|isbn|compara|analiza|interpreta)\b|[;\n]', request_text(message))):
        return None
    if re.search(r'\by\s+(?:(?:su|sus|el|la|los|las)\s+)?(?:dime|describe|explica|'
                 r'cuentame|resume|recomienda\w*|que|quien|como|cuando|cual|'
                 r'personajes|argumento|trama|final)\b', request_text(message)):
        return None
    value = request_text(message).strip('¿?¡!., ')
    value = re.sub(r'^(?:y\s+|(?:dime|cuentame|me repites)\s+(?=quien\b))', '', value)
    author = authorship_title(value, strip_work_prefix=False)
    if not author:
        # Una atribución propuesta se contrasta con la misma ficha exacta;
        # el nombre sugerido por el lector nunca se vuelve evidencia.
        statement = re.sub(r'[, ]+¿?(?:verdad|cierto|correcto|no)$', '', value)
        attribution = re.fullmatch(r'(.+?)\s+(?:(?:lo|la) escribio|(?:fue|esta|es) escrit[oa] por)'
                                   r'\s+[^?!;]{2,100}', statement)
        author = attribution[1] if attribution else ''
    summary = re.fullmatch(r'(?:de que trata|hablame de|cuentame (?:sobre|de)|'
                           r'resume|resumen de|sinopsis de)\s+(.+)', value)
    genre = re.fullmatch(r'(?:de que genero es|que genero tiene|cual es el genero de)\s+(.+)', value)
    from .ai_narrative_answers import matches_work_format, split_work_format
    from .literary_identity import resolve_followup_context, title_matches, same_work
    reference = resolve_followup_context(message, sanitized_history(history))
    title_expression = author or ((summary or genre)[1] if summary or genre else '')
    title_expression, medium = split_work_format(title_expression)
    if medium:
        reference = {**reference, 'ambiguous': False, 'books': []}
    implicit_author = implicit_authorship(message)
    recent = next((turn for turn in reversed(history) if turn.get('accepted') is True
                   and not turn.get('context_only') and turn.get('books')), None)
    if implicit_author and recent and recent.get('intent')=='recommend':
        from .literary_identity import _history_works
        latest=_history_works({key:value for key,value in recent.items() if key!='context_work'})
        if len(latest)==1:
            reference={**reference,'ambiguous':False,'books':latest}
        else:
            return ChatResult('¿De cuál de las recomendaciones quieres conocer el autor? Indícame el título o su posición.',
                              'clarification',intent='author')
    if reference['ambiguous']:
        return None
    ordinal_author = (bool(re.fullmatch(r'(?:el|la) (?:primer[oa]?|segund[oa]|tercer[oa]?)', value))
        and any(turn.get('accepted') is True and turn.get('intent')=='author' for turn in history[-1:]))
    if implicit_author and not reference['books']:
        return ChatResult('¿De qué libro quieres conocer el autor? Indícame el título para comprobarlo.',
                          'clarification',intent='author')
    if reference['books'] and (implicit_author or ordinal_author):
        author = True
    if reference['books']:
        book = reference['books'][0]
        title, query = book['title'], book['title'] + ' ' + book['author']
    elif author or summary or genre:
        title = title_expression.strip('«»“”" ')
        query = title
    else:
        return None
    if not (author or summary or genre) or len(query) > 220:
        return None
    previous = [source for turn in sanitized_history(history) for source in turn['sources']
                if reference['books'] and same_work(source, reference['books'][0])]
    from .ai_catalog_fallback import _topic_catalogue_origin
    if implicit_author and reference['books']:
        bound = [source for source in previous if source.get('kind') == 'book' and source.get('url')
                 and _topic_catalogue_origin(source)]
        if bound and len({normalized(source['author']) for source in bound}) == 1:
            source = canonical_sources(bound[:1])[0]
            label = reference['books'][0]['title']
            return ChatResult(f"**{label}** es una obra de **{source['author']}**.\n\nFuente: {source['url']}",
                              'answered', True, [source], [{'title': source['title'], 'author': source['author'],
                              'source_id': source['id']}], 'sources', 'author')
    reviewed = _bundled() if author else []

    def matches(requested_title, sources):
        return [source for source in sources if title_matches(requested_title, source)
                and matches_work_format(source, medium)
                and (not reference['books'] or normalized(source['author']) == normalized(book['author']))]

    found = canonical_sources(previous if genre and previous else search(query), 24)
    candidates = matches(title, [source for source in found if _topic_catalogue_origin(source)])
    reviewed_matches = matches(title, reviewed)
    if not (candidates or reviewed_matches or reference['books']):
        # El prefijo sólo es genérico si el título completo no se verifica.
        shortened = re.sub(r'^(?:el libro|la novela|la obra)\s+', '', title)
        if shortened != title:
            title = shortened
            local_matches = matches(title, [source for source in found if _topic_catalogue_origin(source)])
            reviewed_matches = matches(title, reviewed)
            if not (local_matches or reviewed_matches):
                extra = canonical_sources(search(title), 24)
                found = canonical_sources([*found, *extra], 48)
                local_matches = matches(title, [source for source in extra if _topic_catalogue_origin(source)])
            candidates = local_matches
    if author:
        if reviewed_matches and all(source['source'] == 'Open Library' for source in candidates):
            candidates = reviewed_matches
        if not candidates and not reference['books'] and not medium:
            from .literary_library import curated_alias_sources
            candidates = canonical_sources(curated_alias_sources(title), 12)
        found = [*found, *reviewed]
    if author and not candidates and not reference['books']:
        # «el Infierno de Dante» incluye un autor como pista, no como título.
        # Se exige el título exacto y después una única autoría de fuente.
        qualified=re.fullmatch(r'(.+?)\s+(?:de|del autor|de la autora)\s+(.{2,100})',title,re.I)
        if qualified:
            requested_title=qualified[1].strip(' ,')
            hint=set(normalized(qualified[2]).split())
            forms=[requested_title,re.sub(r'^(?:el|la|los|las)\s+','',requested_title,flags=re.I)]
            candidates=[source for source in found if (_topic_catalogue_origin(source)
                or source.get('provenance') == 'litmate_verified_readings_v1')
                and matches_work_format(source, medium)
                and any(title_matches(form,source) for form in forms)
                and hint and hint<=set(normalized(source['author']).split())]
    if author and not candidates and not reference['books'] and not medium:
        # Una coincidencia aproximada sólo propone una ficha de identidad
        # comprobable. Un nombre corto o dos obras cercanas siguen ambiguos.
        from .literary_candidates import closest_authorship_match
        corrected = closest_authorship_match(title, found, reviewed=reviewed)
        if corrected is not None:
            candidates = [corrected]
    # Open Library puede devolver ediciones con traductores o ilustradores en
    # el campo de autoría. Para una pregunta de autoría, Wikidata aporta una
    # identidad estructurada y evita que esas ediciones conviertan una obra
    # conocida en ambigua. Si Wikidata también discrepa, no se elige por mayoría.
    if author:
        structured = [source for source in candidates
                      if 'Wikidata' in str(source.get('source', '')).split(' / ')]
        if structured and len({normalized(source['author']) for source in structured}) == 1:
            candidates = structured
    if len({normalized(source['author']) for source in candidates}) != 1:
        return None
    source = canonical_sources(candidates[:1])[0]
    if genre:
        # A synopsis is not a formal literary-genre classification. Describe
        # its explicit subjects instead of upgrading a broad label into one.
        from . import topic_reference
        from .books_google import source_synopsis
        from .literary_quality import factual_statements, required_fact_statements, validate_audit
        from .literary_evidence import validate_evidence
        synopsis = source_synopsis(source)
        subjects = topic_reference.resolve(synopsis)['subjects']
        proof, labels = '', []
        for sentence in factual_statements(synopsis, strip_markers=False):
            if not 8 <= len(sentence) <= 300 or sentence not in source['description']:
                continue
            matched = [key for key, pattern, _ in subjects if re.search(pattern, sentence)]
            if min(2, len(matched)) > len(labels):
                proof, labels = sentence, matched[:2]
        if not proof or not labels:
            return None
        names = [topic_reference.label(key) for key in labels]
        statement = ('**' + source['title'] + '**, de ' + source['author'] +
                     ', trata sobre ' + ' y '.join(names) + '.')
        text = statement + '\n\nSu descripción permite ubicar su temática; no confirma por sí sola un subgénero más preciso.'
        draft = {'status': 'answer', 'basis': 'sources', 'text': text,
                 'citations': [source['id']], 'needs_web': False,
                 'books': [{'title': source['title'], 'author': source['author'], 'source_id': source['id']}]}
        claims = [{'statement': item, 'verdict': 'supported', 'source_id': source['id'],
                   'evidence': proof} for item in required_fact_statements(statement)]
        note = text.split('\n\n', 1)[1]
        claims.extend({'statement': item, 'verdict': 'unverified', 'source_id': 0, 'evidence': ''}
                      for item in factual_statements(note))
        audit = {'decision': 'approve', 'only_books': True, 'claims': claims,
                 'coverage': [{'question_id': 1, 'status': 'uncertain'}], 'search_queries': [], 'issues': []}
        plan = {'questions': [message], 'search_queries': [], 'needs_contents': False,
                'needs_fresh_sources': False, 'spoilers_requested': False}
        try:
            validate_draft(draft, [source])
            validate_evidence(draft, [source], message)
            validate_audit(audit, plan, draft, [source], message, strict_facts=True)
        except (ValueError, TypeError):
            return None
        return ChatResult(text, 'answered', True, [source], draft['books'], 'sources', 'author',
                          {'catalogue_genre_lookup': True, 'partial_evidence': True, 'audit': audit})
    if author:
        draft = {'status': 'answer', 'basis': 'sources',
                 'text': f'**{source["title"]}** es una obra de **{source["author"]}**.',
                 'citations': [source['id']], 'needs_web': False,
                 'books': [{'title': source['title'], 'author': source['author'], 'source_id': source['id']}]}
        validate_draft(draft, [source])
        return ChatResult(draft['text'] + '\n\nFuente: ' + (source['url'] or source.get('source') or 'Catálogo LitMate'), 'answered', True,
                          [source], draft['books'], 'sources', 'author', {'catalogue_quick_lookup': True})
    from .books_google import source_synopsis
    if (source.get('policy') in {'openlibrary-minimal-metadata-v1',
                               'gutenberg-catalog-public-domain-v1', 'bne-catalog-cc0-v1'}
            or 'metadatos bibliogr' in source.get('read_mode', '').lower()
            or source.get('source') == 'Wikidata'):
        return None
    description = source_synopsis(source)
    if description and description in source['description'] and len(description) <= 300:
        return _validated_result(message, [{**source, 'description': description}])
    return None

def same_book_answer(message,history,search):
    """Compara identidades recibidas, no inventa una sinopsis de la segunda."""
    from .literary_identity import same_work
    if obvious_rejection(message) or has_excerpt(message) or requires_exact_text(message):return None
    value=request_text(message).strip(' ¿?¡!.,')
    match=re.fullmatch(r'(?:es|se trata de) (?:la )?misma (?:obra|novela) que (.{2,180})',value)
    if not match:return None
    prior=next((turn['books'][0] for turn in reversed(sanitized_history(history)) if len(turn['books'])==1),None)
    if not prior:
        return ChatResult('¿Con qué libro quieres compararlo? Indícame su título y autor.',
                          'clarification',intent='conversation',diagnostics={'identity_comparison':True,'model_calls':0})
    left=catalogue_lookup_answer('¿Quién escribió '+prior['title']+'?',[],search)
    right=catalogue_lookup_answer('¿Quién escribió '+match[1]+'?',[],search)
    if left is None or right is None:
        return ChatResult('No puedo confirmar la equivalencia con una ficha inequívoca. '
                          'Indícame los títulos y autores de las dos obras.', 'clarification',
                          intent='conversation',diagnostics={'identity_comparison':True,'model_calls':0})
    sources=canonical_sources([*left.sources,*right.sources],4)
    selected=[]
    for target in [left.books[0],right.books[0]]:
        source=next((s for s in sources if same_work(s,target)),None)
        if source is None:return None
        selected.append(source)
    equal=same_work(*selected)
    text=('Sí, las referencias coinciden en el catálogo.' if equal else
          'Las referencias del catálogo son distintas; no tengo una equivalencia verificada entre ambas.')
    lines=[f'**{source["title"]}** — **{source["author"]}**.' for source in selected]
    draft={'status':'answer','basis':'sources','text':'\n\n'.join(lines),
           'citations':[s['id'] for s in sources],'needs_web':False,
           'books':[{'title':s['title'],'author':s['author'],'source_id':s['id']} for s in sources]}
    validate_draft(draft,sources)
    return ChatResult(text+'\n\n'+'\n\n'.join(lines),'answered',True,sources,draft['books'],
                      'sources','author',{'identity_comparison':True,'model_calls':0})


def contextual_isbn_answer(message, history):
    """Identifica los ISBN registrados de la edición que el lector está mirando."""
    value = request_text(message).strip(' ¿?¡!.,')
    if not re.fullmatch(r'(?:y )?(?:dime|cual es|que libro tiene) (?:el )?isbn'
                        r'(?: del (?:anterior|libro anterior)| de (?:esa novela|esa obra|ese libro))?', value):
        return None
    from .literary_identity import _isbn_values, same_work

    turn = next((row for row in reversed(sanitized_history(list(history)))
                 if not row.get('context_only') and row.get('books')), {})
    books = turn.get('books', [])
    if len(books) != 1:
        return ChatResult('¿De qué libro o edición necesitas el ISBN?', 'clarification', intent='analysis')
    records = [row for row in turn.get('sources', []) if row.get('kind') == 'book'
               and same_work(row, books[0]) and _isbn_values(row)]
    if not records:
        records = [row for row in _bundled() if same_work(row, books[0]) and _isbn_values(row)]
    groups = {tuple(sorted(_isbn_values(row))) for row in records}
    if len(groups) != 1:
        return ChatResult('Para confirmar el ISBN de **' + books[0]['title'] +
                          '**, dime la editorial, el año o el formato de la edición que buscas.',
                          'clarification', intent='analysis')
    numbers, = groups
    return _validated_result(message, [{**records[0], 'description': 'ISBN registrado para esta edición: ' +
                                        ', '.join(numbers) + '.'}])


def isbn_lookup_answer(message, *, search=None):
    """Identifica un ISBN sólo si el registro recibido contiene ese número."""
    if (not isinstance(message, str) or has_excerpt(message) or obvious_rejection(message)
            or requires_exact_text(message) or re.search(r'[;\n]|[.!?]\s+\S', message)
            or re.search(r'\b(?:y|e|ademas|tambien|compara\w*|analiza\w*|resume\w*|'
                         r'sinopsis|trata|paginas|publicad\w*|precio|cuesta)\b', request_text(message))):
        return None
    from .literary_research import public_research_queries
    if not public_research_queries(message):
        return None
    match = re.search(r'\bISBN(?:-1[03])?\s*:?\s*([\dXx][\dXx -]{8,22}[\dXx])', message, re.I)
    if not match:
        return None
    from .literary_identity import _isbn_values
    numbers = _isbn_values({'isbns': [match.group(1)]})
    if not numbers:
        return None
    number = numbers[0]
    query = 'isbn:' + number
    from .ai_catalog_fallback import _topic_catalogue_origin
    if search is None:
        from .literary_search import retrieve_discovery_books, search_catalog
        # Exact database matches represent the requested edition. Mixing them
        # with another provider's inconsistent spelling can hide that edition.
        found = [source for source in search_catalog(query)
                 if source.get('source') == 'Catálogo LitMate' and number in source.get('isbns', [])]
        if not found:
            found = retrieve_discovery_books(query)
    else:
        found = search(query)
    found = canonical_sources(found)
    matches = [source for source in found if _topic_catalogue_origin(source)
               and number in source.get('isbns', [])
               and ('ISBN registrado: ' + number + '.') in source['description']]
    if len({(normalized(source['title']), normalized(source['author'])) for source in matches}) != 1:
        return None
    source = matches[0]
    result = _validated_result(message, [{**source, 'description': 'ISBN registrado: ' + number + '.'}])
    if result is not None:
        result.intent = 'identify'
        result.diagnostics['isbn_lookup_quick_answer'] = True
    return result


def verified_book_list_answer(message, sources, *, history=None, topic_context=None, limit=3):
    """Lista las fichas ya verificadas cuando no hay una sinopsis publicable.

    No añade argumentos ni sinopsis inventadas: sólo título, autor y la ficha
    real recuperada. Evita que una lista de libros válida dependa del modelo
    lento o de una segunda búsqueda web.
    """
    if (not isinstance(message, str) or has_excerpt(message)
            or obvious_rejection(message) or requires_exact_text(message)):
        return None
    query = (topic_context or {}).get('query') or message
    from .literary_research import publication_lookup_target, publication_matches
    publication = publication_lookup_target(message)
    if not _simple_topic_request(message, query) and not publication:
        return None
    from .ai_catalog_fallback import _topic_catalogue_origin
    from .books_google import topic_matches
    from .literary_constraints import constraints_match, recommendation_constraints
    from .literary_ai import recommendation_sources
    constraints = recommendation_constraints(query)
    constraints.update({key: value for key, value in recommendation_constraints(message).items() if value})
    books = [source for source in canonical_sources(sources, 32)
             if _topic_catalogue_origin(source) and topic_matches(source, query)
             and publication_matches(source, publication)
             and constraints_match(source, constraints)]
    requested = requested_book_count(message)
    from .literary_ai import recommendation_exclusions
    previous = recommendation_exclusions(message, sanitized_history(history or []), topic_context)
    chosen = recommendation_sources(books, min(5, requested or limit),
        different_authors=bool(re.search(r'\b(?:distintos?|diferentes?) autores?\b', request_text(message))),
        excluded=previous)
    chosen = canonical_sources(chosen, 5)
    if not chosen:
        return None
    from .literary_quality import required_fact_statements, validate_audit
    from .literary_evidence import validate_evidence
    lines, claims = [], []
    for index, source in enumerate(chosen, 1):
        identity = f'**{source["title"]}** — {source["author"]}'
        proof = next((source[field] for field in ('title', 'author', 'description')
                      if 8 <= len(source.get(field, '')) <= 300), '')
        if not proof:
            return None
        lines.append(f'{index}. {identity}')
        claims.extend({'statement': statement, 'verdict': 'supported',
                       'source_id': source['id'], 'evidence': proof}
                      for statement in required_fact_statements(identity) or [identity])
    cards = [{'title': source['title'], 'author': source['author'],
              'source_id': source['id']} for source in chosen]
    draft = {'status': 'answer', 'text': '\n\n'.join(lines), 'basis': 'sources',
             'citations': [source['id'] for source in chosen], 'books': cards, 'needs_web': False}
    plan = {'questions': [message], 'search_queries': [], 'needs_contents': False,
            'needs_fresh_sources': False, 'spoilers_requested': False}
    audit = {'decision': 'approve', 'only_books': True, 'claims': claims,
             'coverage': [{'question_id': 1, 'status': 'uncertain' if requested and len(chosen) < requested else 'answered'}],
             'search_queries': [], 'issues': []}
    try:
        validate_draft(draft, chosen)
        validate_recommendation_text(draft, chosen)
        validate_evidence(draft, chosen, message)
        validate_audit(audit, plan, draft, chosen, message, strict_facts=True)
    except (ValueError, TypeError):
        return None
    text = 'Estas son las obras cuyas fichas pude verificar:\n\n' + draft['text']
    if requested and len(chosen) < requested:
        text += f'\n\nPude confirmar {len(chosen)} de las {requested} opciones solicitadas.'
    text += '\n\nNo dispongo de una sinopsis verificada para todas; no añado detalles sobre su contenido.'
    text += '\n\nFuentes de las fichas:\n' + '\n'.join(source['url'] for source in chosen if source['url'])
    return ChatResult(text, 'answered', True, sources=chosen,
                      books=cards, basis='sources', intent='recommend',
                      diagnostics={'verified_book_list_quick_answer': True, 'audit': audit})


def _is_adaptation_page(source):
    """Detecta una página sobre la película, serie o musical, no sobre la obra."""
    host = (urlsplit(str(source.get('url', ''))).hostname or '').lower()
    if any(host == domain or host.endswith('.' + domain) for domain in (
            'primevideo.com', 'netflix.com', 'filmaffinity.com', 'imdb.com',
            'disneyplus.com', 'max.com', 'hulu.com', 'rtve.es', 'ecartelera.com',
            'sensacine.com', 'letterboxd.com', 'rottentomatoes.com', 'tomatazos.com')):
        return True
    title = normalized(source.get('title', ''))
    if re.search(r'\b(?:filmaffinity|imdb|sensacine|ecartelera|letterboxd|'
                 r'rottentomatoes|tomatazos|prime video|netflix)\b', title):
        return True
    if re.search(r'\((?:pelicula|film|serie|miniserie|telenovela|musical|'
                 r'opera|ballet|adaptacion|videojuego|album|sencillo|cancion|'
                 r'band|banda|grupo musical|music group|song)\b', title):
        return True
    introduction = normalized(source.get('identity_text') or source.get('description', ''))[:700]
    if re.search(r'\b(?:es|son|fue|is|are|was)\s+(?:un|una|an?|the)\s+'
                 r'(?:\w+\s+){0,5}(?:band|banda|grupo musical|music group)\b', introduction):
        return True
    if re.search(r'\b(?:pelicula|film|serie de television|miniserie|'
                 r'telenovela|musical|adaptacion cinematografica|videojuego|anime)\b', title):
        return True
    # A literary introduction may mention its later adaptation. Conversely,
    # an anime's introduction may mention the manga it is based on. Order
    # distinguishes those identities; a shared name alone does not.
    adaptation = re.search(r'\b(?:pelicula|film|serie de television|anime|serie de animacion)\b', introduction)
    literary = re.search(r'\b(?:novelas?|libros?|novels?|books?|manga|comics?|historietas?)\b', introduction)
    return bool(adaptation and (not literary or adaptation.start() < literary.start()))


def reference_answer(message, sources, *, query=None, intent='recommend', limit=4, history=()):
    """Publica únicamente una explicación verificable sobre la obra consultada."""
    if has_excerpt(message) or obvious_rejection(message) or requires_exact_text(message):
        return None
    from .ai_narrative_answers import request_for, direct_answer

    request = request_for(message, history)
    return direct_answer(message, request, canonical_sources(sources, limit + 4)) if request else None


def web_reference_answer(message, *, query=None, search=None, limit=4):
    """Investiga con los mismos límites y filtros de privacidad que el modelo."""
    from django.conf import settings
    from .literary_research import public_research_queries
    if not getattr(settings, 'LITMATE_AI_USE_WEB', True):
        return None
    queries = public_research_queries(query or message)
    if not queries or has_excerpt(message) or obvious_rejection(message) or requires_exact_text(message):
        return None
    if search is None:
        from .literary_search import retrieve_web
        search = retrieve_web
    try:
        found = search(queries[0])
    except (TimeoutError, OSError, ValueError):
        return None
    return reference_answer(message, found, query=queries[0], limit=limit)


def implicit_authorship(message):
    value = request_text(message).strip(' ¿?¡!.,')
    return bool(re.fullmatch(
        r'(?:y )?(?:quien )?(?:(?:es|fue) (?:su|el|la) autor(?:a)?|(?:lo|la) (?:escribio|ha escrito))', value))


def authorship_title(message, *, strip_work_prefix=True):
    value = request_text(message).strip(' ¿?¡!.,')
    # Una atribución de oídas puede acompañar a la pregunta; no es parte del título.
    value = re.sub(r'\?\s*me (?:dijeron|contaron) que (?:fue escrit[oa] por|(?:lo|la) escribio) '
                   r'[\w .\'\-]{2,100}(?:\s*¿?es cierto)?$', '', value)
    value = re.sub(r'^((?:y )?quien es (?:el autor|la autora)) del ', r'\1 de el ', value)
    match = re.fullmatch(
        r'(?:(?:y )?quien (?:escribio|ha escrito|es (?:el autor|la autora)(?: de)?)|de quien es|'
        r'who (?:wrote|has written)|quem escreveu|qui a ecrit)\s+(.+)',
        value)
    if not match:
        match = re.fullmatch(r'(.{2,160}?)(?:\s*[,:]\s*|\s+)¿?\s*quien (?:lo|la) (?:escribio|ha escrito)', value)
    if not match:
        return ''
    title = re.sub(r'^(?:el libro|la novela|la obra)\s+', '', match[1]) if strip_work_prefix else match[1]
    return title.strip(' «»“”"\'') if strip_work_prefix else title.strip()


def reviewed_authorship_clue(message):
    """Sugiere una autor\u00eda s\u00f3lo si coinciden una errata m\u00ednima y la pista de la obra."""
    from rapidfuzz.distance import DamerauLevenshtein

    from .literary_identity import normalize_identity, same_work, title_matches

    if has_excerpt(message) or obvious_rejection(message):
        return None
    parts = re.fullmatch(r'([^?!;]{8,160})\?\s*(?:(?:el|la)(?: del?| con)|el que tiene|la que tiene)'
                         r'\s+(?:el |la |un |una )?([a-z]+(?: [a-z]+){0,3})[.? ]*',
                         request_text(message).strip(' \u00bf\u00a1'))
    if not parts:
        return None
    wanted = normalize_identity(authorship_title(parts[1]))
    clue = parts[2]
    if len(wanted) < 8 or any(len(word) < 3 for word in clue.split()):
        return None
    records = _bundled()
    if any(title_matches(wanted, book) for book in records):
        return None
    matches = []
    for book in records:
        if (DamerauLevenshtein.distance(wanted, normalize_identity(book['title']), score_cutoff=1) == 1
                and re.search(r'\b' + re.escape(clue) + r'\b', normalize_identity(book['description']))
                and not any(same_work(book, known) for known in matches)):
            matches.append(book)
    if len(matches) != 1:
        return None
    result = _validated_result(message, matches)
    if result is not None:
        result.text = f"Si te refieres a **{matches[0]['title']}**, su autor es **{matches[0]['author']}**.\n\n" + result.text
        result.intent = 'author'
    return result


def publisher_authorship_answer(message, sources):
    """Extract the exact title and author from an attributed page."""
    from .literary_authority import _licensed_page
    from .literary_identity import _verified_web_work
    from .literary_web import public_text_has_injection

    wanted = authorship_title(message)
    if not wanted:
        return None
    matches = {}
    for source in sources:
        if (source.get('kind') != 'web' or not source.get('url') or source.get('injection_detected')
                or source.get('conflicts_with')):
            continue
        identity = source.get('identity_text', '')
        if public_text_has_injection(identity) or forbidden_output(identity):
            continue
        work = _verified_web_work(source) if _licensed_page(source) else {}
        if work:
            title, author = work['title'], work['author']
        else:
            url = urlsplit(source['url'])
            if (source.get('read_mode') != 'pasaje de página pública' or url.scheme != 'https'
                    or url.netloc not in {'planetadelibros.com', 'www.planetadelibros.com'}
                    or not re.fullmatch(r'/libro-[a-z0-9-]+/\d+/?', url.path)):
                continue
            published = re.match(r'^(.{2,180}?)\s+-\s+([^|<>\d]{3,100}?)\s+\|\s+PlanetadeLibros\b',
                                 identity, re.I)
            if not published:
                continue
            title, author = (part.strip() for part in published.groups())
        pair = normalized(title), normalized(author)
        if wanted in {pair[0], pair[0] + ' de ' + pair[1]}:
            matches[pair] = (source, title, author)
    if len(matches) != 1:
        return None
    source, title, author = next(iter(matches.values()))
    return ChatResult(f'**{title}** es una obra de **{author}**.\n\nFuente: {source["url"]}', 'answered', True,
                      [source], basis='sources', intent='author',
                      diagnostics={'publisher_authorship': True})
