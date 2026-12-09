"""Objetivo bibliográfico privado y recuperable a lo largo de varios turnos."""
import re
import time

from .literary_identity import book_named_in_message, normalize_identity, same_author_name, same_work, title_matches, work_identity
from .literary_language import request_text


_QUESTION = r'de (?:que|q|ke) (?:se )?trata'
_BOOK = r'(?:(?:el|la|un|una) )?(?:libro|novela|cuento|obra|album)(?: de| del| sobre)? '
_PREFACE = r'^(?:(?:bien|bueno|vale|ok|ya|y)[,. ]+)?(?:(?:quiero|quisiera|me gustaria) saber )?'
_STYLE = re.compile(r'(?:\s|^)(?:mas o meno\w*|aproximadamente|a grandes rasgos|'
                    r'en (?:breve|general|resumen|pocas palabras)|por (?:encima|favor)|'
                    r'mas (?:corto|simple|sencillo)|un poco)[?.! ]*$')
_UNKNOWN = re.compile(r'(?:no\s*se(?: mucho)?|ni idea|no mucho|no (?:lo )?recuerdo(?: nada mas)?|'
                      r'no (?:me )?acuerdo(?: de nada mas)?)')
_YES = re.compile(r'(?:si(?:po| pues)?|sip|exacto|ese mismo|esa misma|correcto)(?:[, ]+(?:ese|esa)(?: mism[oa])?)?')
_CHOICE = re.compile(r'(?:(?:me tinca|me quedo con|elijo|prefiero) )?(?:el|la) '
                     r'(primer[oa]?|segund[oa]|tercer[oa]?|otr[oa])(?: libro| novela| obra| opcion)?')
_NARRATIVE = re.compile(r'^(?:(?:tambien |y )?(?:recuerdo|tenia|habia|aparecia|salia)|'
                        r'(?:es|era) (?:de|sobre|como (?:de|sobre))|trataba (?:de|sobre))\b')
_RECALL = re.compile(r'^(?:recuerdo|recordaba|no recuerdo el titulo|no (?:me|m) acuerdo del (?:nombre|titulo)|'
                     r'ando buscando (?:un libro|uno que lei))\b')
_RECALL_SCENE = re.compile(r'^(?:habia|era) (?:un|una) .+\b(?:que|donde|con)\b')
_RECALL_DETAIL = re.compile(r'^(?:(?:y|tambien|ademas)\s+(?:que\s+)?|'
                            r'(?:usa|usaba|estudia|estudiaba|vive|vivia|era|tiene|tenia|llevaba|iba|podia|'
                            r'visitaba|entraba|dormia|vestia|trabajaba|se llamaba)\s+)')
_REJECT_RECALL = re.compile(r'^(?:(?:no[, ]+|naa+ )?(?:ese|esa|ningun[oa]) no era\b|'
                            r'no (?:era|es)\b|ningun[oa](?: de (?:es[oa]s|las opciones))?$|'
                            r'no era ningun[oa]\b)')
_STOP = frozenset('el la los las un una unos unas de del a al en y o para por es son se me lo le que q era como'
                  ' titulo libro cuento novela historia obra capitulo mas menos mismo otra otro tipo'.split())


def _terms(text):
    return [word for word in normalize_identity(text).split() if len(word) > 2 and word not in _STOP]


def _target(value):
    """Reconoce el lugar del título sin tomar el estilo solicitado como entidad."""
    cleaned = re.sub(_PREFACE, '', value, count=1)
    cleaned = re.sub(r'^(?:hablemos|conversemos|(?:empecemos|sigamos) hablando) del (?=libro |cuento |album )', '', cleaned)
    prefix = re.fullmatch(_QUESTION + r'(?:[\s,:]+(.+))?', cleaned)
    if prefix:
        body = prefix[1] or ''
        candidate = _STYLE.sub('', body).strip(' ,.:«»“”"')
        marked = re.match(_BOOK, candidate)
        if marked:
            from .ai_quick_answers import _bundled
            if any(title_matches(candidate, source) for source in _bundled()):
                # Un nombre registrado puede empezar por «El libro de…».
                # El resolvedor ordinario conserva el título y su contenido.
                return candidate, False
        return (candidate[marked.end():] if marked else candidate,
                bool(marked or not candidate or cleaned != value or candidate != body))
    suffix = re.fullmatch(r'(.{2,160}?)\s+' + _QUESTION, cleaned)
    if suffix:
        return suffix[1].strip(' «»“”"'), True
    book = re.fullmatch(r'(?:y )?' + _BOOK + r'(.{2,160})', cleaned)
    return (book[1].strip(' «»“”"'), True) if book else ('', False)


def _has_multiple_tasks(value):
    return bool(re.search(r'[?;]\s*\S|\b(?:y|tambien) (?:que|quien|dime|como|cuando|por que)\b'
                          r'|\b(?:spoilers?|compara|analiza|desenlace|final|isbn|traduce)\b', value))


def latest_recall_candidates(state, rejected=()):
    for turn in reversed(state.get('turns', [])):
        if turn.get('intent') != 'identify':
            continue
        return [book for book in turn.get('books', []) if work_identity(book)
                and not any(same_work(book, old) for old in rejected)]
    return []


def remember_unresolved_inquiry(state, message, result):
    """Continúa una identificación incluso si su primer turno no dio título."""
    from .literary_research import is_plot_description

    if result.status == 'clarification' and result.diagnostics.get('inquiry_title'):
        options = [work_identity(source) for source in result.sources if source.get('kind') == 'book']
        if len(options) > 1 and all(options):
            state['work_inquiry'] = {'title': result.diagnostics['inquiry_title'], 'goal': 'summary',
                                     'clues': [], 'hints': [], 'options': [work['work_id'] for work in options],
                                     'homonym_authors': [work['author'] for work in options]}
        return
    if state.get('work_inquiry') or result.status not in {'clarification', 'answered'} or result.intent != 'identify':
        return
    value = request_text(message).strip(' ¿?¡!.,')
    if (_RECALL.match(value) or _RECALL_SCENE.match(value) or
            re.search(r'\b(?:busco un libro|no me acuerdo)\b', value) or is_plot_description(message)):
        state['work_inquiry'] = {'title': '', 'goal': 'identify', 'clues': _terms(value)[-18:],
                                 'reader_clues': [message], 'hints': []}


def prepare_inquiry(state, message):
    """Actualiza sólo la conversación del lector, conservando la consulta original."""
    from .literary_ai import has_excerpt, obvious_rejection, requires_exact_text
    from .literary_research import is_plot_description, is_topic_recommendation

    state.pop('_inquiry_turn', None)
    value = request_text(message).strip(' ¿?¡!.,')
    if (not value or len(value) > 440 or has_excerpt(message) or obvious_rejection(message)
            or requires_exact_text(message) or is_topic_recommendation(message)):
        if is_topic_recommendation(message):
            state.pop('work_inquiry', None)
        return False
    if _has_multiple_tasks(value) and not (value.startswith('y que ') and
            state.get('work_inquiry', {}).get('goal') == 'identify'):
        return False
    if re.fullmatch(_QUESTION + r' (?:el|la) (?:(?:libro|novela|obra) )?anterior', value):
        return False
    previous = state.get('work_inquiry') or {}
    if (previous.get('goal') == 'identify' and not previous.get('selected')
            and re.fullmatch(r'(?:y )?quien (?:lo|la) escribio', value)):
        state['_inquiry_turn'] = 'unresolved_author'
        return True
    title, special = _target(value)
    ordinal = _CHOICE.fullmatch(title) or re.fullmatch(
        r'(?:el|la) ultim[oa](?: libro| novela| obra| titulo)?(?: de la lista)?', title)
    if (ordinal and not re.search(r'[«»“”"]', value)
            and re.search(r'\b' + _QUESTION + r'\b', value)):
        # El ordinal de una pregunta selecciona la lista anterior; no es un título.
        return False
    if title and not special:
        # An explicit summary request goes to the normal title and author resolver.
        # Its leading "de" must not become a publisher clue in an earlier inquiry.
        state.pop('work_inquiry', None)
        return False
    new_recollection = (previous.get('goal') != 'identify'
                        or re.match(r'^recuerdo (?:otro|otra)\b', value)
                        or re.match(r'^(?:dame|dime|busco|quiero) (?:un|una|otro|otra) '
                                    r'(?:libro|novela|cuento|relato)\b', value))
    if not special and new_recollection and (_RECALL.match(value) or _RECALL_SCENE.match(value)
                                            or is_plot_description(message)):
        inquiry = {'title': '', 'goal': 'identify', 'clues': _terms(value)[-18:],
                   'reader_clues': [message], 'hints': []}
        event = 'recall'
    elif special:
        terms = _terms(title)
        if title and (not terms or len(terms) > 12):
            return False
        if title:
            inquiry = {'title': title, 'goal': 'summary', 'clues': [], 'hints': []}
        elif previous.get('title'):
            inquiry = previous
        else:
            active = state.get('active_work') or {}
            inquiry = {'title': active.get('title', ''), 'goal': 'summary', 'clues': [], 'hints': [],
                       'author': active.get('author', '')}
        event = 'request'
    elif previous.get('title') or previous.get('goal') == 'identify':
        value = re.sub(r'^(?:ya )?me acord[eé][, ]+', '', value)
        # Una editorial y un público son filtros bibliográficos; no se pasan a
        # un motor de búsqueda como si fueran identidades narrativas.
        audience = re.search(r'\b(?:para ni(?:n|ñ)[oa]s|infantil|para (?:chicos|pequenos))\b', value)
        imprint = re.fullmatch(r'(?:(?:era|es|lo public[oó]) )?(?:de (?:la editorial )?|(?:la )?editorial )'
                               r'([\w .-]{2,65})', value)
        label = imprint[1].strip() if imprint else ''
        dislikes = _REJECT_RECALL.match(value) or re.match(r'^ya no (?:era|es)\b', value)
        correction = label.startswith(('el ', 'la ')) and len(_terms(label)) >= 2
        inquiry = dict(previous)
        options = previous.get('options') or []
        choice = _CHOICE.fullmatch(value)
        medium = re.fullmatch(r'(?:es )?(?:el |la )?(manga|novela|comic|historieta)(?: por favor)?', value)
        by_author = re.fullmatch(r'(?:(?:no[, ]+)?te dije |no[, ]+)?(?:el|la) de ([a-z][a-z .-]{1,65})', value)
        if medium and previous.get('homonym_authors'):
            inquiry['format'] = medium[1]
            for key in ('author', 'chosen', 'selected'):
                inquiry.pop(key, None)
            event = 'clues'
        elif by_author and previous.get('homonym_authors'):
            name = by_author[1].strip()
            authors = [author for author in previous['homonym_authors'] if same_author_name(name, author)
                       or name == normalize_identity(author).split()[-1]]
            if len(authors) != 1:
                return False
            inquiry['author'] = authors[0]
            for key in ('format', 'chosen', 'selected'):
                inquiry.pop(key, None)
            event = 'clues'
        elif choice and options:
            word = choice[1]
            index = next((pos for pos, prefix in enumerate(('primer', 'segund', 'tercer')) if word.startswith(prefix)), None)
            alternatives = [identifier for identifier in options if identifier != previous.get('selected')]
            selected = (options[index] if index is not None and index < len(options) else
                        alternatives[0] if index is None and len(alternatives) == 1 else '')
            if not selected:
                return False
            inquiry['chosen'] = selected
            event = 'choice'
        elif previous.get('goal') == 'identify' and not previous.get('title') and dislikes:
            rejected = previous.get('rejected_books', [])
            candidates = latest_recall_candidates(state, rejected)
            named = [book for book in candidates if book_named_in_message(book, value)]
            selected = named or (candidates if len(candidates) == 1 or 'ningun' in value else [])
            if not selected and candidates:
                event = 'reject_choice'
            else:
                inquiry['rejected_books'] = [*rejected, *selected][-8:]
                for key in ('selected', 'chosen', 'options'):
                    inquiry.pop(key, None)
                event = 'reject'
        elif correction and not audience:
            inquiry = {'title': label,
                       'goal': previous.get('goal', 'summary'), 'clues': [], 'hints': []}
            event = 'request'
        elif audience or label or _NARRATIVE.match(value) or (previous.get('goal') == 'identify'
                and _RECALL_DETAIL.match(value)
                and not re.match(r'^era (?:el|la) (?:libro|novela|obra)\b', value)):
            if audience or label:
                hint = 'infantil' if audience else normalize_identity(label)
                inquiry['hints'] = list(dict.fromkeys([*previous.get('hints', []), hint]))[-6:]
            else:
                inquiry['clues'] = list(dict.fromkeys([*previous.get('clues', []), *_terms(value)]))[-22:]
            if previous.get('goal') == 'identify':
                old = previous.get('reader_clues', [])
                inquiry['reader_clues'] = [*old[:1], *old[1:][-5:], message]
            event = 'clues'
        elif _UNKNOWN.fullmatch(value):
            event = 'no_clues'
        elif _YES.fullmatch(value):
            event = 'confirm'
        elif dislikes:
            selected = previous.get('selected', '')
            if selected:
                inquiry['excluded'] = list(dict.fromkeys([*previous.get('excluded', []), selected]))[-8:]
                inquiry.pop('selected', None)
                inquiry.pop('chosen', None)
            event = 'reject'
        else:
            if title or re.search(r'\b(?:otro tema|cambiemos|volvamos|quien escribio)\b', value):
                state.pop('work_inquiry', None)
            return False
    else:
        return False

    state['work_inquiry'] = inquiry
    state['_inquiry_turn'] = event
    state['_focus_selected'] = False
    state.pop('_focus_navigation', None)
    state.pop('_focus_navigation_followup', None)
    return True


def _title_match(title, source):
    from rapidfuzz.fuzz import ratio

    value = ' '.join(_terms(title))
    names = [source['title'], *source.get('related_titles', [])]
    if title_matches(title, source) or any(normalize_identity(name) == normalize_identity(title) for name in names):
        return 100
    variants = [' '.join(_terms(name)) for name in names]
    if value in variants and len(value.split()) > 1:
        return 97
    if len(value.split()) > 1:
        return max((round(ratio(value, name)) for name in variants if len(name.split()) == len(value.split())), default=0)
    return 0


def _rank(inquiry, sources):
    from .ai_narrative_answers import matches_work_format
    from .literary_research import _matches, VAGUE

    title = inquiry['title']
    short = _terms(title)
    scores = []
    for source in sources:
        identity = work_identity(source)
        if not identity or identity['work_id'] in inquiry.get('excluded', []):
            continue
        if inquiry.get('chosen') and identity['work_id'] != inquiry['chosen']:
            continue
        if inquiry.get('author') and not same_author_name(inquiry['author'], source['author']):
            continue
        if not matches_work_format(source, inquiry.get('format')):
            continue
        desc = set(_terms(source.get('description', '')))
        score = _title_match(title, source)
        if score < 84:
            # Un nombre parcial puede sugerir opciones; nunca basta para confirmar una obra.
            if len(short) != 1 or short[0] not in desc | set(_terms(source['title'])):
                continue
            score = 43 if short[0] in _terms(source['title']) else 36
        matches = [term for term in inquiry.get('clues', []) if _matches(term, desc)]
        clues = [term for term in matches if term not in VAGUE]
        context = min(8, 5 * (len(matches) - len(clues))) if clues and score >= 92 else 0
        labels = {normalize_identity(label) for label in [source['author'], *source.get('edition_publishers', []),
                                                          *source.get('categories', [])]}
        hints = [hint for hint in inquiry.get('hints', [])
                 if hint in labels or any(hint in _terms(label) for label in labels)]
        scores.append((score + min(35, 7 * len(clues)) + context + 16 * len(hints), score, len(clues), source))
    scores.sort(key=lambda row: (-row[0], -row[1], row[3]['title'], row[3]['author']))
    unique = []
    for row in scores:
        if not any(same_work(row[3], old[3]) for old in unique):
            unique.append(row)
    return unique[:5]


def answer_inquiry(message, state):
    """Discrimina entre identidad exacta, candidatos y evidencia de argumento."""
    from .ai_budget import BudgetExpired, budget_timeout, request_budget
    from .ai_quick_answers import _bundled, _validated_result
    from .books_google import source_synopsis
    from .literary_ai import ChatResult, canonical_sources
    from .literary_search import search_catalog
    from django.db import DatabaseError

    inquiry, event = state['work_inquiry'], state['_inquiry_turn']
    if event == 'reject_choice':
        return ChatResult('¿Cuál de las opciones descartas? Puedes decirme el título o indicar que no era ninguna.',
                          'clarification', intent='identify')
    if event in {'confirm', 'choice'} and inquiry.get('goal') == 'identify' and not inquiry['title']:
        candidates = latest_recall_candidates(state, inquiry.get('rejected_books', []))
        if event == 'choice':
            candidates = [candidate for candidate in candidates
                          if work_identity(candidate)['work_id'] == inquiry.get('chosen')]
        if len(candidates) == 1:
            book = candidates[0]
            sources = canonical_sources([{**book, 'kind': 'book'}])
            if sources:
                identity = work_identity(book)
                return ChatResult(f'Encontramos el libro que buscabas: **{identity["title"]}**, '
                                  f'de **{identity["author"]}**.', 'answered', True, sources,
                                  [{'title': identity['title'], 'author': identity['author'], 'source_id': sources[0]['id']}],
                                  'sources', 'conversation', {'inquiry_selected': identity['work_id']})
        if candidates:
            return ChatResult('¿Cuál de las opciones era? Puedes decirme el título o el número en la lista.',
                              'clarification', intent='identify')
    if event == 'unresolved_author':
        return ChatResult('La obra que estás buscando todavía no está identificada. '
                          '¿Recuerdas otro detalle o tienes algún título candidato para comprobar su autoría?',
                          'clarification', intent='identify')
    if event == 'no_clues':
        if inquiry.get('selected'):
            return ChatResult('Está bien, con lo que recuerdas ya podemos seguir comentando ese libro.',
                              'answered', True, intent='conversation')
        return ChatResult('Podemos dejarlo aquí. Si más adelante recuerdas otro detalle, retomamos la búsqueda.',
                          'clarification', intent='identify', diagnostics={'inquiry_pending': True})
    if inquiry['goal'] == 'identify' and not inquiry['title']:
        from .ai_identification_details import identification_recall_answer

        accumulated = message if event == 'recall' else 'Recuerdo un libro sobre ' + ' '.join(inquiry.get('clues', []))
        try:
            with request_budget(time.monotonic() + budget_timeout(2)):
                result = identification_recall_answer(accumulated)
        except BudgetExpired:
            result = None
        if result is not None and result.status == 'answered' and result.books:
            if len(result.books) == 1 and result.diagnostics.get('candidate_confidence') == 'supported':
                result.diagnostics['inquiry_selected'] = work_identity(result.books[0])['work_id']
            return result
        if event == 'recall' and result is None:
            return None
        text = 'Con las pistas que llevamos todavía no puedo confirmar una obra.'
        return ChatResult(text, 'clarification', intent='identify', diagnostics={'inquiry_pending': True})
    if not inquiry['title']:
        return ChatResult('¿De qué obra quieres un resumen? Dime el título para ubicarla.',
                          'clarification', intent='summary')
    reviewed = _bundled()
    ranked = _rank(inquiry, reviewed)
    if not ranked or (not inquiry.get('chosen') and ranked[0][1] == 100 and len(ranked) == 1
                      and len(_terms(inquiry['title'])) == 1):
        try:
            with request_budget(time.monotonic() + budget_timeout(1.2)):
                catalog = search_catalog(inquiry['title'], limit=16, allow_title_typo=True)
            ranked = _rank(inquiry, [*reviewed, *catalog])
        except (BudgetExpired, DatabaseError, OSError, ValueError):
            pass
    if ranked:
        score, title_score, clues, top = ranked[0]
        clear = bool(inquiry.get('chosen')) or (title_score >= 92 and (len(ranked) == 1 or score - ranked[1][0] >= 12))
        clear = clear or (title_score >= 84 and clues >= 2 and (len(ranked) == 1 or score - ranked[1][0] >= 12))
        premise = source_synopsis(top)
        if clear and premise and len(premise) <= 300 and premise in top.get('description', ''):
            result = _validated_result(message, [{**top, 'description': premise}])
            if result:
                publishers = {normalize_identity(item): item for item in top.get('edition_publishers', [])}
                matched = next((publishers[hint] for hint in inquiry.get('hints', []) if hint in publishers), '')
                if matched and top.get('edition_url'):
                    result.text += f'\n\nTambién hay una edición de {matched}: {top["edition_url"]}'
                result.diagnostics['inquiry_selected'] = work_identity(top)['work_id']
                return result
        # Una referencia regional puede designar una familia de publicaciones.
        # Un resumen de cada ficha se conserva asociado a su formato y autor.
        peers = [row[3] for row in ranked if score - row[0] < 12]
        if (len(peers) > 1 and all(row.get('spoiler_free_summary') is True for row in peers)
                and _target(request_text(message).strip(' ¿?¡!.,')) == ('', True)
                and title_score >= 97):
            return _validated_result(message, peers[:3])
        options = canonical_sources([row[3] for row in (ranked[:1] if clear else ranked[:3])], 3)
        labels = [f'**{source["title"]}**, de {source["author"]}' for source in options]
        if clear:
            text = 'La ficha que coincide es ' + labels[0] + '. Su registro no trae un argumento que pueda confirmar.'
        elif event == 'no_clues':
            text = 'Con las pistas disponibles, estas son las opciones más cercanas: ' + '; '.join(labels) + '.'
        elif event == 'confirm':
            text = 'Hay más de una edición u obra posible. Puedes elegir: ' + '; '.join(labels) + '.'
        elif title_score >= 84:
            text = 'Encontré estas obras relacionadas: ' + '; '.join(labels) + '. ¿Cuál quieres comentar?'
        else:
            text = 'Con ese nombre, podría ser ' + ' o '.join(labels) + '.'
        return ChatResult(text, 'clarification', sources=options, basis='sources', intent='identify',
                          diagnostics={'inquiry_pending': True,
                                       'inquiry_options': [work_identity(source)['work_id'] for source in options]})
    if event == 'request' and len(_terms(inquiry['title'])) > 1:
        # El motor de investigación habitual conserva su ruta para obras que
        # no están en las fuentes locales de esta selección.
        return None
    if event == 'no_clues':
        text = 'Guardé las pistas que diste. Por ahora no encontré una coincidencia fiable.'
    elif inquiry.get('clues') or inquiry.get('hints'):
        text = 'Sumé ese detalle a la búsqueda, aunque todavía no aparece una obra que encaje bien.'
    else:
        text = 'Con ese nombre todavía hay varias posibilidades. ¿Recuerdas una escena, el formato o la editorial?'
    return ChatResult(text, 'clarification', intent='identify', diagnostics={'inquiry_pending': True})
