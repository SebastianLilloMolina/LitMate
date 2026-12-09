"""Plan and execute the author/works branch before the general-purpose classifier."""
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait

from django.db import Error as DatabaseConnectionError, close_old_connections

from .ai_budget import BudgetExpired, budget_timeout, request_budget, submit_with_budget
from .ai_progress import emit_phase, measure_stage
from .books_google import public_query
from .literary_ai import ChatResult, canonical_sources, clean_text
from .literary_genres import TAXONOMY, classify_categories
from .literary_identity import normalize_identity, same_author_name, same_work
from .literary_search import search_openlibrary_author, search_wikipedia
from .literary_web import public_text_has_injection
from .literary_wikidata import author_authorities, author_highlights
from .mysql_bibliography import author_works, find_authors, lookup_titles, stored_authorities


_WORKS = r'libros?|obras?|novelas?|cuentos?|relatos?|bibliografia'
_LIST = re.compile(r'^(?:(?:por favor|dime|dame|muestrame|lista|busca|recomiendame|'
                   r'algunos|algunas|los|las|que|cuales son|quiero leer) )*'
                   r'(?:'+_WORKS+r') (?:escrit[oa]s? por|de|del autor|de la autora|escribio|ha escrito) (.+)$')
_BIO = re.compile(r'^(?:ahora )?(?:(?:quien es|quien fue|hablame (?:de|sobre)|'
                  r'cuentame (?:de|sobre)|biografia de|informacion sobre) )(.+)$')
_BACK = re.compile(r'^(?:volvamos|regresemos|retomemos|vuelve) (?:al|a la) (?:autor|autora) anterior$')
_CONTEXTUAL = re.compile(r'^(?:(?:y|dime|dame|muestrame|algunos|algunas|que|cuales son|los|las) )*'
                         r'(?:'+_WORKS+r') (?:(?:que )?(?:escribio|ha escrito)|'
                         r'de (?:el|ella|ese autor|esa autora)|suy[oa]s)$|^(?:y )?sus (?:'+_WORKS+r')$')
_SUMMARY = re.compile(r'\s+y (?:de que tratan?|de que van?|sus argumentos|con (?:una )?sinopsis)$')
_GENRE = re.compile(r'\s+(?:(?:que sean|que tengan|del genero|de genero) (?:de )?|de tipo )(.+)$')
_ORDINAL_SUMMARY = re.compile(r'^(?:y )?(?:de que trata|de que va|cuentame de) (?:el|la) '
                              r'(?:primer[oa]?|segund[oa]|tercer[oa]?|cuart[oa]|quint[oa])(?: libro| obra| novela)?$')
_CONTEXT_YEAR = re.compile(r'^(?:y )?(?:de que ano es|cuando se publico|en que ano se publico)'
                           r'(?: (?:el|la) (?:primer[oa]?|segund[oa]|tercer[oa]?|cuart[oa]|quint[oa])'
                           r'| (?:es[ea]|est[ea]) (?:libro|novela|obra))?$')
_NOT_NAMES = re.compile(r'\b(?:ayuda|recomienda\w*|investiga\w*|explica\w*|escribe\w*|crea\w*|busca\w*|'
                        r'hola|gracias|puedes|por que|como|cuando|donde|quien|escribio|cual\w*|quiero|libros?|'
                        r'segund[oa]|tercer[oa]?|protagonista|personajes|autor anterior|tema|trama|'
                        r'soy|me llamo|mi nombre|vivo|trabajo|correo|telefono|contrasena|password|confidencial)\b')
_EXTERNAL_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix='litmate-bibliography')


def _genre(value):
    return next((code for code, entry in TAXONOMY.items() if value in entry['aliases']), '')


def _valid_name(value):
    return (2 <= len(value) <= 75 and len(value.split()) <= 7 and public_query(value)==value
            and not _NOT_NAMES.search(value) and not re.match(r'^(?:mi|mis|tus|nuestro|nuestra) ',value)
            and any(part.isalpha() for part in value.split()))


def _history_authors(history):
    names = []
    for turn in reversed(history):
        name = turn.get('author_entity','')
        if name and not any(same_author_name(name,previous) for previous in names):
            names.append(name)
    return names


def _plan(message, history):
    # Only the probable public name can reach a provider. The full turn, private
    # history and all free-form suffixes are kept in the application.
    from .literary_language import request_text

    if not isinstance(message, str) or len(message) > 180 or '\n' in message:
        return None
    value = request_text(message)
    if not re.fullmatch(r"[\w\s¿?¡!.,'’«»\"-]+", value):
        return None
    value = normalize_identity(value)
    if profile := _genre(value):
        return 'genre',value,profile,False
    authors = _history_authors(history)
    if _BACK.fullmatch(value):
        return ('bio',authors[1], '',False) if len(authors)>1 else None
    show_summary = bool(_SUMMARY.search(value))
    request = _SUMMARY.sub('',value)
    if _CONTEXTUAL.fullmatch(request) and authors:
        return 'works',authors[0],'',show_summary
    if match := _LIST.fullmatch(request):
        name, category = match[1], ''
        if _genre(name):
            return None
        qualifier = _GENRE.search(name)
        if not qualifier:
            qualifier = re.search(r' de (.+)$',name)
        if qualifier and (category := _genre(qualifier[1])):
            name = name[:qualifier.start()]
        elif qualifier and _GENRE.search(name):
            return None
        if _valid_name(name):
            return 'works',name,category,show_summary
    if match := _BIO.fullmatch(value):
        if _valid_name(match[1]):
            return 'bio',match[1],'',False
        return None
    if _valid_name(value) and not re.search(r'\b(?:de que|que es|que tal|no|sobre|ayudame|hemos|existe)\b',value):
        return 'entity',value,'',False
    return None


def _timed_external(operation):
    with measure_stage('author_provider'):
        try:
            return operation()
        except (BudgetExpired, TimeoutError, OSError, ValueError, DatabaseConnectionError):
            return None


def _author_with_repeated_letter(name):
    """A single extra letter is a correction only for one catalogued surname."""
    if len(name) < 6 or not name.isalpha():
        return None
    variants = dict.fromkeys(name[:pair.start()] + name[pair.start() + 1:]
                            for pair in re.finditer(r'(.)\1', name))
    choices = [(variant, author) for variant in variants for author in find_authors(variant)]
    if len(choices) == 1:
        return choices[0]
    return None


_VOLUME_SUBTITLE = re.compile(r'\bvolume \d+ of \d+ (?=or\b)')


def _keys(book):
    titles = [book['title'], *(alias['title'] for alias in book.get('confirmed_aliases', []) if alias.get('title'))]
    keys = {re.sub(r'^(?:the|las|los|el|la) ', '', normalize_identity(title)) for title in titles}
    return keys | {_VOLUME_SUBTITLE.sub('', title) for title in keys}


def _merge(records):
    """Merge candidates on a confirmed title or alias inside one author's records."""
    groups = []
    for record in records:
        labels = _keys(record)
        group = next((entry for entry in groups if entry['keys'] & labels), None)
        if group is None:
            groups.append({'keys':labels, 'records':[record]})
        else:
            group['keys'].update(labels)
            group['records'].append(record)
    books = []
    for group in groups:
        choices = group['records']
        primary = next((book for book in choices if book.get('spanish_title')), None)
        if primary is None:
            primary = next((book for book in choices if not _VOLUME_SUBTITLE.search(normalize_identity(book['title']))),
                           choices[0])
        book = dict(primary)
        for field in ('image_url','catalogue_url','synopsis','work_id','synopsis_source_url','genre_source_url'):
            if not book.get(field):
                book[field] = next((entry[field] for entry in choices if entry.get(field)), '')
        date_sources = [entry for entry in choices if re.fullmatch(r'\d{4}',entry.get('year',''))]
        years = {entry['year'] for entry in date_sources}
        if len(years) == 1:
            book.update(year=date_sources[0]['year'],year_label=date_sources[0].get('year_label') or 'Año registrado por la fuente',
                        year_source_url=date_sources[0].get('year_source_url') or date_sources[0]['url'])
        else:
            book['year'] = ''
        book['categories'] = list(dict.fromkeys(item for entry in choices for item in entry.get('categories',[])))
        book['confirmed_aliases'] = [alias for entry in choices for alias in entry.get('confirmed_aliases',[])
                                     if normalize_identity(alias.get('title')) != normalize_identity(book['title'])][:8]
        book['notable_rank'] = min(entry.get('notable_rank', 100) for entry in choices)
        book['editions'] = max(entry.get('editions',0) for entry in choices)
        book['local'] = any(entry['source'] in {'Catálogo LitMate','CMU Book Summary Dataset'} for entry in choices)
        book['description'] = f'{book["title"]}, de {book["author"]}.'
        books.append(book)
    return sorted(books,key=lambda book:(book['notable_rank']>=100,
                 book['notable_rank']>0 and not book['local'],book['notable_rank'],-book['editions']))


def _label(category):
    return {'magical_realism':'realismo mágico','science_fiction':'ciencia ficción',
            'fantasy':'fantasía','poetry':'poesía','historical_fiction':'ficción histórica',
            'epic_fantasy':'fantasía épica','urban_fantasy':'fantasía urbana',
            'dark_fantasy':'fantasía oscura','nonfiction':'no ficción',
            'graphic_novel':'novela gráfica','children':'literatura infantil'}.get(category, TAXONOMY[category]['aliases'][0])


def _wikipedia_profile(name):
    from .literary_identity import ambiguous_work_page
    from .literary_search import search_searx
    from urllib.parse import unquote, urlsplit

    published = list(search_wikipedia(f'"{name}"',languages=('es',)))
    if not published:
        discovered = search_searx(name+' autor biografia Wikipedia',web=True,bibliographic=True)
        for candidate in discovered:
            page = urlsplit(candidate.get('url',''))
            title = unquote(page.path.removeprefix('/wiki/')).replace('_',' ')
            if page.hostname=='es.wikipedia.org' and same_author_name(name,title):
                published = list(search_wikipedia(f'"{title}"',languages=('es',)))
                break
    for source in published:
        page_title = re.sub(r'\s+\([^()]+\)$','',source.get('title',''))
        if not same_author_name(name,page_title) or ambiguous_work_page(source):
            continue
        paragraph = clean_text(source.get('identity_text',''),720)
        if (source.get('attribution') and not public_text_has_injection(paragraph)
                and re.search(r'\b(?:fue|es)\s+(?:un[a]?\s+)?(?:\w+\s+){0,2}(?:escritor\w*|novelista|'
                              r'poet\w*|historietista|dramaturg\w*)\b',normalize_identity(paragraph))):
            first = re.split(r'(?<=[.!?])\s+(?=[A-ZÁÉÍÓÚÑ])',paragraph,maxsplit=1)[0]
            if len(first)>55:
                return ChatResult(first+'\n\n¿Quieres ver sus obras?\n\nFuente: '+source['url'],
                    'answered',True,canonical_sources([source]),[],'sources','author_profile',
                    {'author_entity':page_title,'author_lookup':True,'author_external':1})
    return None


def _narrative(book):
    from .literary_learning import _covers_requirement
    from .literary_memory import _projection
    from .mysql_quick_answers import mysql_quick_answer

    titles = [book['title'], *(alias['title'] for alias in book.get('confirmed_aliases',[])[:4] if alias.get('title'))]
    for title in titles:
        native = mysql_quick_answer(f'¿De qué trata {title}, de {book["author"]}?', [])
        if native:
            return next((source for source in native.sources if source.get('description')), None)
    from .literary_sources import research_scope

    emit_phase('external_sources')
    with research_scope(2,5,1):
        found = search_wikipedia(f'"{book["title"]}" {book["author"]} argumento')
    return next((projected for source in found if same_work(source,book) and
                 (projected := _projection(source,book)) and _covers_requirement(book,[book],[projected],'summary')),None)


def _plot_passage(source):
    passage = next((fact.get('evidence','') for fact in source.get('literary_facts',[])
                    if fact.get('topic') in {'plot','summary'} and 55<=len(fact.get('evidence',''))<=650),'')
    if not passage and source.get('read_mode') == 'traducción revisada del fragmento inicial':
        passage = source.get('description','')
    return passage if not public_text_has_injection(passage) else ''


def _summary_in_worker(book):
    close_old_connections()
    try:
        return _timed_external(lambda: _narrative(book))
    finally:
        close_old_connections()


def _add_summaries(books):
    candidates = [book for book in books if not book.get('synopsis')][:3]
    if not candidates:
        return []
    emit_phase('bibliographic_evidence')
    jobs = {submit_with_budget(_EXTERNAL_POOL, _summary_in_worker, book): book
            for book in candidates}
    done, pending = wait(jobs,timeout=budget_timeout(6))
    for future in pending:
        future.cancel()
    evidence = []
    for future in done:
        source = future.result()
        if not source:
            continue
        if passage := _plot_passage(source):
            jobs[future].update(synopsis=passage,synopsis_source_url=source['url'],description_source=source['source'])
            evidence.append(source)
    return evidence


def _result(text, intent, records, *, author='', metrics=None, evidence=()):
    selected = [book for book in records if not public_text_has_injection(book['title'])][:5]
    sources = canonical_sources(selected+list(evidence), 9)
    books = [{'title':source['title'],'author':source['author'],'source_id':source['id']}
             for source in sources[:len(selected)] if source['kind']=='book']
    diagnostics = dict(metrics or {})
    if author:
        diagnostics['author_entity'] = author
    return ChatResult(text,'answered',True,sources,books,'sources',intent,diagnostics)


def _context_publication(history, selected):
    if len(selected) != 1 or not selected[0].get('author'):
        return None
    book, = selected
    for turn in reversed(history):
        anchor = next((source for source in turn.get('sources', [])
                       if source.get('year') and source.get('year_source_url') and source['kind'] == 'book'
                       and same_work(source, book)), None)
        if anchor:
            label = anchor.get('year_label') or 'Fecha registrada por la fuente'
            return _result(f'**{anchor["title"]}** figura con **{anchor["year"]}**. '
                           f'{label}.\n\nFuente: {anchor["year_source_url"]}', 'analysis', [anchor])
    from .literary_sources import research_scope
    from .literary_wikidata import search_wikidata
    from .mysql_quick_answers import mysql_quick_answer

    native = mysql_quick_answer(f'¿En qué año se publicó {book["title"]}, de {book["author"]}?', [])
    if native:
        return native
    emit_phase('external_sources')
    with request_budget(time.monotonic() + budget_timeout(5)), research_scope(2, 4, 1):
        sources = _timed_external(lambda: search_wikidata(book['title'], author=book['author'])) or []
    matches = [source for source in sources if source['kind'] == 'book' and same_work(source, book)
               and re.fullmatch(r'\d{4}', str(source.get('year', '')))]
    if len(matches) == 1:
        source, = matches
        return _result(f'Wikidata registra **{source["year"]}** como año de publicación de '
                       f'**{book["title"]}**, de **{book["author"]}**.\n\nFuente: {source["url"]}',
                       'analysis', [source], metrics={'author_external': 1})
    return ChatResult(f'Por el contexto te refieres a **{book["title"]}**. '
                      'Las fuentes consultadas no me permiten confirmar su año de publicación.',
                      'clarification', intent='analysis')


def answer_entity(message, history):
    from .literary_identity import resolve_followup_context

    value = normalize_identity(message)
    pair = re.fullmatch(r'(?:y )?(?:el|la) primer[oa] y (?:el|la) segund[oa] '
                        r'(?:dime|quienes son) (?:los autores|las autoras)(?: de ambos| de ambas)?', value)
    if pair:
        last_list = next((turn for turn in reversed(history) if turn.get('books')
                          and (turn.get('ordered_books') or turn.get('intent') == 'recommend')), {})
        books = last_list.get('books', [])[:2]
        sources = [next((source for source in last_list.get('sources', [])
                         if source.get('kind') == 'book' and source.get('author') and same_work(source, book)), None)
                   for book in books]
        if len(sources) != 2 or any(source is None for source in sources):
            return ChatResult('Necesito una lista anterior con dos libros identificados para confirmar ambas autorías.',
                              'clarification', intent='author')
        text = '\n\n'.join(f'{position}. **{source["title"]}** — **{source["author"]}**.'
                           for position, source in enumerate(sources, 1))
        return _result(text, 'author', sources)
    if _CONTEXT_YEAR.fullmatch(value):
        last = next((turn for turn in reversed(history) if turn.get('accepted') is True
                     and not turn.get('context_only')), {})
        books = last.get('books', [])
        if last.get('intent') == 'recommend' and re.search(r'\b(?:es[ea]|est[ea]) (?:libro|novela|obra)$', value):
            if len(books) != 1:
                return ChatResult('¿De cuál de las recomendaciones quieres conocer el año de publicación?',
                                  'clarification', intent='analysis')
            selected = books
        else:
            selected = resolve_followup_context(message, history)['books']
            if not selected:
                selected = next((turn['books'] for turn in reversed(history) if turn.get('books')), [])
        if result := _context_publication(history, selected):
            return result
    if re.fullmatch(r'(?:y )?(?:el|la) (?:primer[oa]?|segund[oa]|tercer[oa]?|cuart[oa]|quint[oa])'
                    r'(?: libro| obra| novela)?', value):
        last_list = next((turn for turn in reversed(history)
                          if turn.get('ordered_books') or turn.get('intent') == 'recommend'), {})
        selected = resolve_followup_context(message, history)['books']
        anchor = next((source for source in last_list.get('sources', []) if len(selected) == 1
                       and source['kind'] == 'book' and same_work(source, selected[0])), None)
        if anchor:
            return _result(f'De esa lista, te refieres a **{anchor["title"]}**, de **{anchor["author"]}**. '
                           '¿Quieres que te cuente de qué trata?', 'analysis', [anchor])
    if _ORDINAL_SUMMARY.fullmatch(value):
        last_list = next((turn for turn in reversed(history) if turn.get('ordered_books')), {})
        selected = resolve_followup_context(message,history)['books']
        if last_list.get('author_entity') and len(selected)==1:
            book, = selected
            with request_budget(time.monotonic()+budget_timeout(8)):
                source = _timed_external(lambda: _narrative(book))
            if source and (passage := _plot_passage(source)):
                anchor = next((item for item in last_list['sources'] if item['kind']=='book' and same_work(item,book)), None)
                if anchor:
                    attribution = source.get('attribution',{})
                    credit = ('\n\n'+attribution['authors']+' · '+attribution['license_url']
                              if attribution.get('authors') and attribution.get('license_url') else '')
                    return _result(f'**{book["title"]}**, de **{book["author"]}**.\n\n{passage}'+credit+'\n\nFuente: '+source['url'],
                                   'analysis',[anchor],evidence=[source],metrics={'author_lookup':True})
    from .literary_constraints import split_title_exclusion
    planned_message, excluded_title = split_title_exclusion(message)
    if not excluded_title:
        exclusion = re.fullmatch(r'(.+?)\s+(?:que no sean?|excepto)\s+([^?!;]{2,100})[?.!]*', message, re.I)
        if exclusion:
            proposal = _plan(exclusion[1], history)
            title = exclusion[2].strip(' .')
            if proposal and proposal[0] == 'works' and public_query(title) == title and lookup_titles(title):
                planned_message, excluded_title = exclusion[1], title
    plan = _plan(planned_message, history)
    if plan is None:
        reference = re.fullmatch(r'(?:que|cuales son los) (?:libros|obras|novelas) (?:escribio|ha escrito)'
                                 r' (?:el autor|la autora) (?:del (?:libro|cuento)|de la (?:obra|novela)|de) (.+)',
                                 normalize_identity(planned_message))
        if reference and public_query(reference[1]) == reference[1]:
            from .ai_quick_answers import catalogue_lookup_answer

            identity = catalogue_lookup_answer('¿Quién escribió ' + reference[1] + '?', [],
                                               lambda title: lookup_titles(title))
            if identity and identity.status == 'answered' and len(identity.books) == 1:
                plan = ('works', normalize_identity(identity.books[0]['author']), '', False)
        if plan is None:
            return None
    action,name,category,show_summary = plan
    if action=='genre':
        from .ai_quick_answers import quick_answer
        from .literary_search import retrieve_discovery_books
        return quick_answer('Recomiéndame libros de '+name, history, search=retrieve_discovery_books)
    from .literary_sources import research_scope, research_snapshot
    with request_budget(time.monotonic()+budget_timeout(13)), research_scope(4,11,3):
        return _execute(action, name, category, show_summary, research_snapshot, excluded_title=excluded_title)


def _execute(action,name,category,show_summary,research_snapshot, *, excluded_title=''):
    emit_phase('author_lookup')
    with measure_stage('knowledge_lookup'):
        local = find_authors(name)
        if action=='entity' and not any(normalize_identity(candidate)==name for candidate in local):
            works = lookup_titles(name)
            if len(works)>1:
                options = '\n'.join(f'- **{work["title"]}**, de {work["author"]}' for work in works[:4])
                return ChatResult('¿A cuál de estas obras te refieres?\n\n'+options,
                                  'clarification', sources=canonical_sources(works[:4]), intent='identify',
                                  diagnostics={'native_mysql': True, 'inquiry_title': name})
            if works:
                work, = works
                return _result(f'**{work["title"]}** es una obra de **{work["author"]}**. '
                               'Puedo contarte de qué trata o ayudarte a encontrar una edición.', 'analysis', [work],
                               metrics={'native_mysql':True,'author_local':1})
        profiles = stored_authorities(name)
        corrected = _author_with_repeated_letter(name) if not profiles and not local else None
        if corrected:
            spelling, author = corrected
            local = [author]
            profiles = stored_authorities(spelling)
    query = local[0] if len(local)==1 else name
    if not profiles and normalize_identity(query)!=normalize_identity(name):
        profiles = stored_authorities(query)
    profile_from_mysql = bool(profiles)
    if not profiles:
        profiles = _timed_external(lambda: author_authorities(query)) or []
    if len(profiles)>1 or (len(local)>1 and not profiles):
        options = [profile['name']+' ('+profile['description']+')' for profile in profiles] or local
        return ChatResult('Encontré varias personas con ese nombre: '+', '.join(options[:4])+'. ¿A cuál te refieres?',
                          'clarification',intent='bibliography')
    if not profiles and not local and action!='works':
        if biography := _timed_external(lambda: _wikipedia_profile(name)):
            return biography
        if action=='entity':
            from .literary_identity import title_matches
            from .literary_wikidata import search_wikidata
            matches = [source for source in (_timed_external(lambda: search_wikidata(name)) or [])
                       if source['kind']=='book' and title_matches(name,source)]
            if len(matches)==1:
                book, = matches
                return _result(f'**{book["title"]}** es una obra de **{book["author"]}**.\n\nFuente: {book["url"]}',
                               'analysis',[book],metrics={'author_external':1})
        return None
    profile = profiles[0] if profiles else None
    if profile and profile.get('public_entity'):
        if action=='works':
            return None
        return _result(f'**{profile["name"]}** — {profile["description"].rstrip(".")}. '
                       f'¿Te interesa su relación con la literatura?\n\nFuente: {profile["url"]}',
                       'analysis',[],metrics={'author_external':1},evidence=[{'title':profile['name'],
                       'kind':'web','source':'Wikidata','url':profile['url'],'description':profile['description']}])
    author = profile['name'] if profile else query
    with measure_stage('knowledge_lookup'):
        names = list(dict.fromkeys([author, *local, *(profile['names'] if profile else [])]))
        local_books = author_works(names)
    if profile_from_mysql:
        highlights, genres = profile.get('works',[]), profile.get('genre_labels',[])
    else:
        highlights, genres = (_timed_external(lambda: author_highlights(profile)) or ([],[])) if profile else ([],[])
    from .ai_quick_answers import _bundled

    verified = [book for book in _bundled() if action == 'works' and category
                and book.get('genre_source_url') and same_author_name(author, book['author'])
                and category in classify_categories(book['categories'])]
    found_more = []
    if action=='works' and len(verified)<3 and (
            category or len(local_books)<12 or any(not book.get('image_url') for book in highlights[:5])):
        subject = ''
        if category:
            aliases = TAXONOMY[category]['aliases']
            subject = 'magic realism' if category=='magical_realism' else aliases[-1]
        found_more = _timed_external(lambda: search_openlibrary_author(author, subject=subject)) or []
    if not profile and not local and found_more:
        author = found_more[0]['bylines'][0]
    expanded = []
    if profile and action=='works' and len(highlights)+len(local_books)+len(found_more)<3:
        expanded, _ = _timed_external(lambda: author_highlights(profile,expand=True)) or ([],[])
    if not profile and not local_books and not found_more and not verified:
        return None

    emit_phase('review')
    candidates = [*verified, *highlights, *local_books, *found_more, *expanded]
    known_titles = {normalize_identity(book['title']) for book in candidates}
    reviewed = [book for book in _bundled() if book.get('confirmed_aliases')
                and same_author_name(author, book['author']) and any(
                    normalize_identity(alias['title']) in known_titles for alias in book['confirmed_aliases'])]
    records = _merge([*reviewed, *candidates])
    metrics = {'native_mysql':bool(local_books or profile_from_mysql),'author_local':len(local_books)+(len(highlights) if profile_from_mysql else 0),
               'author_external':(0 if profile_from_mysql else len(highlights))+len(found_more)+len(expanded),'author_lookup':True,
               'external_research':research_snapshot()}
    author_source = [{'kind':'web','title':author,'author':'Fuente web','source':'Wikidata',
                      'description':profile['description'],'url':profile['url']}] if profile else []
    if action in {'bio','entity'}:
        description = clean_text(profile['description'],180) if profile else ''
        text = f'**{author}** — {description.rstrip(".")}. ' if description else f'Encontré la bibliografía de **{author}**. '
        if corrected:
            text = f'¿Te refieres a **{author}**? Por ese apellido encontré esta coincidencia en la bibliografía.\n\n' + text
        if genres:
            relevant = sorted(genres,key=lambda label:not re.search(r'\b(?:terror|horror|poesia|novela)\b',normalize_identity(label)))
            text += 'Su obra se vincula con '+', '.join(relevant[:3])+'. '
        if records:
            text += 'Entre sus obras figuran '+ ' y '.join('**'+record['title']+'**' for record in records[:2])+'. '
        text += '\n\n¿Quieres conocer su trayectoria o ver sus obras?'
        if profile:
            text += '\n\nFuente: '+profile['url']
        return _result(text,'author_profile',records[:2],author=author,metrics=metrics,evidence=author_source)
    if category:
        records = [book for book in records if category in classify_categories(book['categories'])]
    if excluded_title:
        from .literary_identity import title_matches
        main_title = re.escape(normalize_identity(excluded_title))
        alternative = re.compile(main_title + r' (?:o|or) (?:el|la|the) .+')
        records = [book for book in records if not title_matches(excluded_title, book)
                   and not alternative.fullmatch(normalize_identity(book['title']))]
    if not records:
        limitation = ('Las fuentes consultadas no confirmaron obras con ese género. Puedo mostrarte su bibliografía general.'
                      if category else 'Todavía tengo pocas fichas atribuibles a esta persona.')
        return ChatResult(f'Identifiqué a **{author}**. '+limitation,
                          'clarification',sources=canonical_sources(author_source),intent='bibliography',diagnostics=metrics)
    for book in records[:5]:
        genre = category or next((key for key in classify_categories(book['categories']) if TAXONOMY[key]['axis']=='genre'), '')
        if genre:
            book['display_genre'] = _label(genre)
    evidence = _add_summaries(records[:5]) if show_summary else []
    metrics['external_research'] = research_snapshot()
    text = f'Estas son algunas obras de **{author}**' + (f' vinculadas con **{_label(category)}**' if category else '') + '.'
    if show_summary:
        summaries = [f'- **{book["title"]}** — {book["synopsis"]}' for book in records[:5]
                     if book.get('synopsis')]
        if summaries:
            text += '\n\n' + '\n'.join(summaries)
        if len(summaries) < len(records[:5]):
            text += '\n\nAlgunas fichas aún carecen de una sinopsis respaldada.'
    if len(records)>1:
        text += '\n\nPuedes decir «el segundo» para seguir con uno de estos títulos.'
    return _result(text,'bibliography',records,author=author,metrics=metrics,evidence=[*evidence,*author_source])
