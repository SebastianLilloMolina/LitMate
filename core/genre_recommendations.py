"""Recomendaciones por materias existentes; comparte identidad, sesión y auditoría."""
import re
import time
from .literary_genres import requested_categories,matches_categories,classify_categories,excluded_categories
from .literary_identity import normalize_identity,same_work,work_identity,same_author_name
from .literary_language import request_text


def excluded_authors(message):
    from .books_google import public_query
    match=re.search(r'(?:que no sea(?:n)? de|no me recomiendes (?:a|libros de)|excepto (?:el autor )?)\s*(.{2,100})',message,re.I)
    if not match:return []
    value=match[1].strip('¿?¡!., ')
    return [value] if public_query(value)==value and len(value.split())<=6 else []


def rejected_titles(message):
    from .books_google import public_query
    match=re.fullmatch(r'ya le[ií]\s+(.{2,180})',message.strip('¿?¡!., '),re.I)
    if not match or normalize_identity(match[1]) in {'ese','esa','esos','esas'}:return []
    return [match[1]] if public_query(match[1])==match[1] else []


def local_genre_sources(codes):
    from urllib.parse import urlencode
    from django.utils.timezone import localdate
    from .literary_search import catalogue_book_source
    from .models import Libro,Genero
    names=[name for name in Genero.objects.values_list('nombre',flat=True) if matches_categories({'categories':[name]},codes)]
    if not names:return []
    rows=(Libro.objects.filter(generos__nombre__in=names).exclude(fecha_publicacion__gt=localdate())
          .distinct().select_related('autor').prefetch_related('generos').order_by('id')[:60])
    return [{**catalogue_book_source(book),
             'preview_url': 'https://books.google.com/books?' + urlencode({'q': book.titulo + ' ' + book.autor.nombre})}
            for book in rows]


def feedback_books(message, history):
    """Preferencias explícitas privadas, resueltas contra la lista anterior."""
    from .literary_identity import resolve_followup_context
    clauses = re.split(r'\s+y\s+(?=no me|ya lei)', normalize_identity(message))
    feedback = {'read': [], 'rejected': []}
    for clause in clauses:
        match = re.fullmatch(r'(ya lei|no me interesa|no me gusto|rechazo) (?:el|la) '
            r'(primero|primera|segundo|segunda|tercero|tercera|cuarto|cuarta|quinto|quinta)', clause)
        if not match:
            return None
        selected = resolve_followup_context('el ' + match[2], history)
        if selected.get('ambiguous') or len(selected.get('books', [])) != 1:
            return {'read': [], 'rejected': []}
        key = 'read' if match[1] == 'ya lei' else 'rejected'
        feedback[key].append(selected['books'][0])
    return feedback


def reading_feedback_answer(message, history):
    from .literary_ai import ChatResult
    feedback = feedback_books(message, history)
    if feedback is None:
        return None
    if not any(feedback.values()):
        return ChatResult('¿Qué libro quieres marcar como leído o descartar? No tengo una lista '
            'anterior que permita resolver esa posición.', 'clarification', intent='conversation')
    return ChatResult('Lo tendré en cuenta: excluiré esas lecturas de las próximas recomendaciones '
        'de esta conversación.', 'social', intent='conversation', diagnostics={'reading_feedback': True})


def introductory_guide_answer(message, history):
    """Compara el nivel sólo cuando el título lo anuncia de forma explícita."""
    if not re.fullmatch(r'cual (?:es mejor|recomiendas) para '
                        r'(?:empezar|alguien que empieza|principiantes)', normalize_identity(message)):
        return None
    turn = next((item for item in reversed(history) if item.get('accepted') is True
                 and item.get('intent') == 'recommend' and item.get('books')), None)
    if turn is None:
        return None
    from .literary_ai import ChatResult, canonical_sources
    sources = canonical_sources([source for source in turn.get('sources', []) if source.get('kind') == 'book'
                                 and any(same_work(source, book) for book in turn['books'])], 5)
    if not sources:
        return None
    introductions = [source for source in sources if re.search(
        r'\b(?:for (?:the complete )?beginners?|para principiantes|introduccion a|introduction to)\b',
        normalize_identity(source['title']))]
    if len(introductions) == 1:
        source = introductions[0]
        return ChatResult(f'Empezaría por **{source["title"]}**. Su título indica que es una introducción '
                          'o que está dirigido a principiantes.',
                          'answered', True, [source], basis='sources', intent='analysis')
    titles = ' y '.join(f'**{source["title"]}**' for source in sources[:2])
    return ChatResult(f'Entre {titles}, las fichas disponibles no indican con claridad cuál requiere '
                      'menos experiencia. Con el índice o la descripción de la editorial puedo ayudarte '
                      'a comparar qué conocimientos exige cada uno.',
                      'clarification', sources=sources[:2], basis='sources', intent='analysis')


def remember_recommendations(state,message,context,result):
    from .literary_focus import focus_history
    feedback = feedback_books(message, focus_history(state))
    if context.get('intent')!='recommend' and result.intent!='recommend' and feedback is None:return
    previous=state.get('recommendations',{})
    seen=list(previous.get('seen',[]))[-195:]
    names=list(previous.get('excluded_authors',[]))[-20:]
    names.extend(name for name in excluded_authors(message) if name not in names)
    rejected=list(previous.get('rejected_titles',[]))[-20:]
    read=list(previous.get('read_titles',[]))[-20:]
    if feedback:
        read.extend(book['title'] for book in feedback['read'] if book['title'] not in read)
        rejected.extend(book['title'] for book in feedback['rejected'] if book['title'] not in rejected)
    if feedback is None:
        rejected.extend(title for title in rejected_titles(message) if title not in rejected)
    if result.status=='answered' and result.intent=='recommend':
        lookup={s.get('id'):s for s in result.sources}
        for card in result.books:
            raw=lookup.get(card.get('source_id'),card)
            identity=work_identity(raw)
            if identity and not any(same_work(identity,old) for old in seen):seen.append(identity)
    from .literary_constraints import recommendation_constraints
    from .literary_research import publication_lookup_target
    constraints = dict(previous.get('constraints', {}))
    new_topic = not context.get('followup') and (context.get('reset_work_context') or context.get('subject'))
    if new_topic or context.get('explicit_change') or publication_lookup_target(message):
        constraints = {}
    constraints.update({key: value for key, value in recommendation_constraints(message).items() if value})
    from .literary_identity import resolve_followup_context
    reference = resolve_followup_context(message, focus_history(state))
    related_reference = previous.get('related_reference')
    if reference.get('reason') == 'similar' and len(reference.get('books', [])) == 1:
        related_reference = reference['books'][0]
    if context.get('reset_work_context') or publication_lookup_target(message):
        related_reference = None
    state['recommendations']={'seen':seen[-200:],'excluded_authors':names[-20:],
                             'rejected_titles':rejected[-20:],'read_titles':read[-20:],
                             'constraints':constraints, 'related_reference':related_reference}


def national_literature_answer(message, context):
    from .ai_quick_answers import _bundled, _validated_result
    from .books_google import literary_origin, topic_matches, source_synopsis
    from .literary_ai import has_excerpt, requested_book_count, requires_exact_text
    from .literary_research import is_topic_recommendation

    query = message if literary_origin(message) else context.get('query') or message
    origin = literary_origin(query)
    if not origin or has_excerpt(message) or requires_exact_text(message):
        return None
    if not is_topic_recommendation(message) and context.get('intent') != 'recommend':
        return None
    codes = requested_categories(query)
    seen = [*context.get('recommendation_state', {}).get('seen', [])] if context.get('followup') else []
    chosen = []
    for item in _bundled():
        synopsis = source_synopsis(item)
        if (not synopsis or len(synopsis) > 300 or not topic_matches(item, query)
                or (codes and not matches_categories(item, codes))
                or any(same_work(item, previous) for previous in [*seen, *chosen])
                or any(same_author_name(item['author'], old['author']) for old in chosen)):
            continue
        chosen.append({**item, 'description': synopsis})
        if len(chosen) >= min(5, requested_book_count(message) or 3):
            break
    if not chosen:
        return None
    answer = _validated_result(message, chosen, recommendation=True)
    if answer:
        answer.text = answer.text.removeprefix('¡Claro!\n\n')
    return answer


def genre_answer(message,history,context,*,candidates=None,technical_title_evidence=False):
    from .literary_ai import (ChatResult,canonical_sources,requested_book_count,
                             validate_draft,validate_recommendation_text,has_excerpt,requires_exact_text)
    from .literary_research import evidence_requirements,is_topic_recommendation
    from .literary_constraints import recommendation_constraints, constraints_match, split_title_exclusion
    if has_excerpt(message) or requires_exact_text(message):return None
    subject, _ = split_title_exclusion(request_text(context.get('subject') or message))
    codes=requested_categories(subject)
    if not codes or not (context.get('intent')=='recommend' or is_topic_recommendation(message)):return None
    from .literary_genres import TAXONOMY
    remainder=normalize_identity(subject)
    aliases=sorted({alias for row in TAXONOMY.values() for alias in row['aliases']},key=len,reverse=True)
    for alias in aliases:remainder=re.sub(r'(?<!\w)'+re.escape(alias)+r'(?!\w)',' ',remainder)
    technical=any(TAXONOMY[code]['axis']=='subject' for code in codes)
    if technical:
        # Describe la petición, no atribuye al libro un nivel que no está catalogado.
        remainder=re.sub(r'\b(?:para|a|aprender|empezar|programar|programacion|con|manual(?:es)?|guias?|practicar|estudiar|usar|utilizar)\b',' ',remainder)
    beginner_request = technical and re.search(r'\b(?:principiantes?|sin saber programar|desde cero)\b',
                                               request_text(message))
    if beginner_request:
        remainder = re.sub(r'\b(?:principiantes?|sin saber|desde cero)\b', ' ', remainder)
    remainder=re.sub(r'\b(?:recomiendame|recomienda|quiero|dame|busco|necesito|libros?|novelas?|obras?|'
        r'de|sobre|del|la|el|los|las|y|o|en|con|sin|excepto|un|una|uno|dos|tres|cuatro|cinco|algunos|mas|otros?|otras?|'
        r'espanol|ingles|frances|aleman|portugues|japones)\b|\d+',' ',remainder)
    topic_query = ''
    if remainder.strip():
        from .books_google import book_topic_profile

        profile = book_topic_profile(remainder)
        # Conserva materias y lugares documentados además del género.
        # Un criterio libre sin clasificar conserva la ruta de búsqueda general.
        covered = set()
        for row in (*profile['subjects'], *profile['places']):
            for match in re.finditer(row[1], remainder):
                covered.update(range(match.start(), match.end()))
        unknown = ''.join(char for index, char in enumerate(remainder) if index not in covered).strip()
        if not profile['structured'] or unknown:
            return None
        topic_query = subject
    if evidence_requirements(message,'recommend')!=['recommendation'] and not context.get('followup'):return None
    from .ai_quick_answers import _bundled
    from .bibliographic_repository import genre_sources,digest
    memory=context.get('recommendation_state',{})
    previous=[*memory.get('seen',[]),*(book for turn in history for book in turn.get('books',[]))]
    request_constraints = recommendation_constraints(message)
    wants_new = bool(re.search(r'\b(?:mas|otro|otra|otros|otras|diferentes|lei|ninguno|sin repetir)\b',
                              normalize_identity(message)))
    repeated = wants_new or (context.get('followup') and not request_constraints.get('language'))
    from urllib.parse import urlsplit
    excluded_ids=set()
    for book in previous if repeated else ():
        parts=urlsplit(str(book.get('url','')))
        if parts.hostname=='www.gutenberg.org' and re.fullmatch(r'/ebooks/\d+',parts.path):
            excluded_ids.add(digest('gutenberg',parts.path.rsplit('/',1)[-1]))
    if candidates is None:
        bundled = _bundled()
        local = local_genre_sources(codes)
        if technical:
            # Vincula la descripción editorial al registro existente sólo si
            # coincide el ISBN de esa edición. Conserva ficha, portada y enlaces.
            reviewed = {isbn: item for item in bundled if item.get('publication_scope') == 'edition'
                        for isbn in item.get('isbns', [])}
            for source in local:
                description = next((reviewed[isbn] for isbn in source.get('isbns', []) if isbn in reviewed), None)
                if description and same_work(source, description):
                    source.update(description=description['description'], synopsis=description['synopsis'],
                                  url=description['url'], read_mode=description['read_mode'],
                                  year=description.get('year') or source.get('year'))
        pool = [*local, *genre_sources(codes, exclude_records=tuple(sorted(excluded_ids))[:200]), *bundled]
    else:
        pool = list(candidates)
    query=context.get('query') or message
    constraints=recommendation_constraints(query)
    if context.get('followup') and not context.get('explicit_change'):
        constraints.update(memory.get('constraints', {}))
    constraints.update({key:value for key,value in request_constraints.items() if value})
    forbidden=excluded_categories(query)|excluded_categories(message)
    rejected=[*memory.get('excluded_authors',[]),*excluded_authors(message)]
    rejected_labels={normalize_identity(title) for title in
        [*memory.get('rejected_titles',[]),*memory.get('read_titles',[]),*rejected_titles(message)]}
    count=requested_book_count(message) or (1 if re.match(r'^(?:y )?otr[oa]\b',normalize_identity(message)) else 3)
    count=min(5,count)
    from .books_google import topic_matches

    valid=[]
    for source in pool:
        title_proves_subject = (technical_title_evidence and technical and all(any(
            len(alias.split()) >= 2 and re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)',
                                               normalize_identity(source.get('title')))
            for alias in TAXONOMY[code]['aliases']) for code in codes))
        if (source.get('kind','book')!='book' or not (matches_categories(source,codes) or title_proves_subject)
                or (topic_query and not topic_matches(source, topic_query))
                or (beginner_request and 'Introducción a la programación' not in source.get('categories', []))
                or forbidden & set(classify_categories(source.get('categories',[])))
                or not constraints_match(source,constraints) or any(same_author_name(source.get('author'),name) for name in rejected)
                or normalize_identity(source.get('title')) in rejected_labels
                or (repeated and any(same_work(source,old) for old in previous))):continue
        if any(same_work(source,old) for old in valid):continue
        valid.append(source)
    from .books_google import content_coverage
    valid.sort(key=lambda s:(-content_coverage(s),{'es':0,'en':1}.get(s.get('language'),2),not bool(s.get('image_url')),
                             not bool(s.get('synopsis')),normalize_identity(s.get('title'))))
    if technical:
        # Prioriza manuales explícitos frente a actas/informes. Son señales de
        # selección, nunca una afirmación de haber revisado su contenido o nivel.
        def technical_order(source):
            title=normalize_identity(source.get('title'))
            categories=normalize_identity(' '.join(source.get('categories',[])))
            proceedings=bool(re.search(r'\b(?:conference|proceedings|congresses|dissertation|thesis)\b',title+' '+categories))
            direct=any(re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', title)
                       for code in codes for alias in TAXONOMY[code]['aliases'])
            if 'programming' in codes:
                direct |= bool(re.search(r'\b(?:programar|python|java|javascript|sql|algorithms|software|coding|fortran|cobol|pascal)\b', title))
            tutorial=bool(re.search(r'\b(?:learn|learning|beginner|beginners|tutorial|teach|introduction|introduccion|aprende|principles|handbook)\b',title))
            year=str(source.get('year') or '')
            return (proceedings,not direct,not tutorial,-int(year) if re.fullmatch(r'\d{4}',year) else 0)
        valid.sort(key=technical_order)
    # Primera pasada por autores; sólo usa más obras del mismo autor si faltan opciones.
    chosen=[]
    for diversity in (2,1,0):
        for source in valid:
            if source in chosen:continue
            if diversity and any(same_author_name(source['author'],book['author']) for book in chosen):continue
            if diversity==2 and repeated and any(same_author_name(source['author'],book.get('author')) for book in previous):continue
            chosen.append(source)
            if len(chosen)>=count:break
        if len(chosen)>=count:break
    if not chosen:
        if beginner_request:
            return None
        if technical and candidates is None:
            return None  # La búsqueda general aún puede verificar otra edición.
        if candidates is None and len(codes) == 1:
            from .ai_budget import BudgetExpired, budget_timeout, request_budget
            from .literary_search import search_openlibrary

            subject = TAXONOMY[codes[0]]['aliases'][-1]
            try:
                with request_budget(time.monotonic() + budget_timeout(5)):
                    external = search_openlibrary(f'subject:"{subject}"', details=False)
            except (BudgetExpired, OSError, ValueError):
                external = []
            if external:
                return genre_answer(message, history, context, candidates=external)
        return ChatResult('No encontré otras obras con una clasificación comprobada que cumpla lo que buscas. '
            '¿Quieres probar con un género cercano?','unavailable',False,intent='recommend')
    # La normalización limita las materias de cada ficha. Anteponer las que
    # justifican esta selección evita perder SQL/JavaScript tras cinco materias
    # genéricas ordenadas alfabéticamente. Se conservan los textos de fuente.
    chosen=[{**source,'categories':sorted(source.get('categories',[]),
        key=lambda category:not bool(set(classify_categories([category])) & set(codes)))} for source in chosen]
    sources=canonical_sources(chosen,5)
    lines=[f'{index}. **{s["title"]}** — {s["author"]}.' for index,s in enumerate(sources,1)]
    cards=[{'title':s['title'],'author':s['author'],'source_id':s['id']} for s in sources]
    intro = 'Estas referencias corresponden a la materia que buscas.' if technical else '¡Claro!'
    if technical and not any(source.get('synopsis') for source in sources):
        intro += ' Dispongo de sus metadatos bibliográficos, no del texto completo.'
    text = intro + '\n\n' + '\n\n'.join(lines)
    if technical and len({source.get('year') for source in sources if source.get('year')}) > 1:
        text+='\n\nComprueba la edición y la versión de la tecnología antes de elegir.'
    if len(chosen)<count:
        text+='\n\nPude verificar '+str(len(chosen))+(' opción que cumple' if len(chosen)==1 else ' opciones que cumplen')+' esos criterios.'
    text+='\n\n¿Cuál te interesa más?'
    draft={'status':'answer','basis':'sources','text':'\n\n'.join(lines),'citations':[s['id'] for s in sources],
        'books':cards,'needs_web':False}
    from .literary_quality import validate_audit,required_fact_statements
    from .literary_evidence import validate_evidence
    plan={'questions':[message],'search_queries':[],'needs_contents':False,'needs_fresh_sources':False,'spoilers_requested':False}
    claims=[]
    for source,line in zip(sources,lines):
        # Un título corto («1984», «Dune») sigue siendo identidad bibliográfica,
        # pero no alcanza el mínimo literal del auditor. Usar el campo de
        # identidad más largo disponible sin inventar contenido.
        proof=next((str(source.get(field) or '') for field in ('title','author','description')
                    if 8<=len(str(source.get(field) or ''))<=300),'')
        if not proof:
            return None
        claims.extend({'statement':statement,'verdict':'supported','source_id':source['id'],'evidence':proof}
                      for statement in required_fact_statements(line) or [line])
    audit={'decision':'approve','only_books':True,'coverage':[{'question_id':1,'status':'uncertain' if len(chosen)<count else 'answered'}],
        'claims':claims,'search_queries':[],'issues':[]}
    try:
        validate_draft(draft,sources);validate_recommendation_text(draft,sources)
        validate_evidence(draft,sources,message);validate_audit(audit,plan,draft,sources,message,strict_facts=True)
    except (ValueError,TypeError) as error:
        import logging
        logging.getLogger(__name__).warning('Clasificación: lista no publicable (%s)',str(error))
        return None
    from .literary_genres import VERSION
    return ChatResult(text,'answered',True,sources,cards,'sources','recommend',{
        'genre_recommendation':True,'audit':audit,'taxonomy_version':VERSION,'candidates':len(valid),
        'classification_evidence':[{'title':s['title'],'source':s.get('url'),
            'original_categories':s.get('categories',[]),'classification':classify_categories(s.get('categories',[]))} for s in sources]})


def technical_reading_discovery(message, history, context, config):
    """Use exact subjects from a learning request to find documented manuals."""
    import time

    from .ai_budget import budget_timeout, request_budget
    from .literary_ai import requested_book_count
    from .literary_constraints import recommendation_constraints
    from .literary_genres import TAXONOMY
    from .literary_research import evidence_requirements
    from .literary_search import search_openlibrary

    text = request_text(message)
    if (not getattr(config, 'LITMATE_AI_USE_OPENLIBRARY', True)
            or evidence_requirements(message, 'recommend') != ['recommendation']
            or not re.search(r'\b(?:quiero|necesito|me gustaria) aprender (?:como|por que|de que modo)\b', text)
            or re.search(r'\b(?:sin|excepto|que no|no quiero|evita)\b', text)
            or any(recommendation_constraints(message).values())):
        return None
    codes = requested_categories(text)
    if len(codes) != 1 or TAXONOMY[codes[0]]['axis'] != 'subject':
        return None
    aliases = TAXONOMY[codes[0]]['aliases']
    # The subject is from the taxonomy, never an arbitrary search operator
    # from the original request. The local lookup receives identical criteria.
    topic = {**context, 'intent': 'recommend', 'subject': aliases[0], 'query': message}
    try:
        with request_budget(time.monotonic() + budget_timeout(5)):
            local = genre_answer(message, history, topic)
        if local is not None and local.status == 'answered':
            return local
        with request_budget(time.monotonic() + budget_timeout(6)):
            search_term = next((alias for alias in reversed(aliases) if len(alias.split()) >= 2), aliases[0])
            found = search_openlibrary(f'intitle:"{search_term}"', details=False)
            found = [source for source in found if matches_categories(source, codes) or any(
                len(alias.split()) >= 2 and re.search(
                    r'(?<!\w)' + re.escape(alias) + r'(?!\w)', normalize_identity(source['title']))
                for alias in aliases)]
            limit = requested_book_count(message) or 2
            result = genre_answer(message, history, topic, candidates=found[:limit],
                                  technical_title_evidence=True) if found else None
            if result is not None and result.status == 'answered':
                links = list(dict.fromkeys(source['url'] for source in result.sources if source.get('url')))
                if links:
                    result.text += '\n\nFichas externas de Open Library:\n' + '\n'.join(links)
            return result
    except (TimeoutError, OSError, ValueError):
        return None
