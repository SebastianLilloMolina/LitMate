"""Reader-selected work in the existing session, separate from factual evidence.

A requested title can be remembered before its author is verified. It is a
search target, never a bibliographic record or a source for factual answers.
"""
import copy
import re
from datetime import timedelta

from .literary_identity import (normalize_identity, refers_to_previous_work, same_author_name,
                               same_work, title_matches, work_identity)


_DATED_ORDINAL = re.compile(r'\b(?:el|la) (primer[oa]?|segund[oa]|tercer[oa]?|cuart[oa]|quint[oa])'
                            r'(?: libro| novela| lectura| obra)? de ayer\b')
_NAVIGATION_VERBS = r'(?:volvamos|regresemos|retomemos|vuelve|regresa|retoma|volviendo|regresando|retomando)'
_NAVIGATION_TARGET = (r'(?: a| al| a la)? (?:(?:el|la) )?'
                      r'(?:(primer(?:o|a)?|anterior|ese|esa)(?: libro| novela| obra)?|'
                      r'(?:libro|novela|obra) (anterior))')
_NAVIGATION_REQUEST = re.compile(
    r'^\s*(?P<navigation>' + _NAVIGATION_VERBS + _NAVIGATION_TARGET + r')\s*[,.:;]\s*(?P<followup>\S.*)$', re.I)


def split_navigation_request(message):
    match = _NAVIGATION_REQUEST.fullmatch(message)
    return (match['navigation'], match['followup']) if match else (message, '')


def first_question_requested(message):
    return bool(re.fullmatch(
        r'(?:y )?(?:que te pregunte (?:al (?:comienzo|principio|inicio)|primero)|'
        r'cual (?:fue|era) mi primera pregunta)(?: en (?:este chat|esta conversacion))?',
        normalize_identity(message)))


def first_author_requested(message):
    return bool(re.fullmatch(
        r'(?:y )?(?:que autor(?:a)? (?:mencione|mencionamos)|'
        r'(?:te acuerdas de|recuerdas) (?:el|del|la) autor(?:a)? que (?:mencione|mencionamos)) '
        r'al (?:comienzo|principio|inicio)(?: del (?:chat|hilo))?', normalize_identity(message)))


def previous_day_recommendations(state, message):
    """Localiza una sola lista fechada, o devuelve [] si falta o es ambigua."""
    if not _DATED_ORDINAL.search(normalize_identity(message)):
        return None
    from django.utils import timezone

    yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
    lists = [entry['books'] for entry in state.get('dated_recommendations', []) if entry.get('day') == yesterday]
    return lists[0] if len(lists) == 1 else []


def focus_history(state, message=''):
    """Build worker input without rewriting an earlier answer's book cards."""
    turns = copy.deepcopy(state.get('turns', []))
    dated = previous_day_recommendations(state, message)
    if dated is not None:
        # Las listas de otros días no compiten con la lista fechada pedida.
        return [{'accepted': True, 'question': '', 'answer': '', 'books': copy.deepcopy(dated),
                 'sources': [], 'intent': 'recommend', 'ordered_books': True}] if dated else []
    previous = state.get('previous_work')
    if previous and refers_to_previous_work(message):
        turns.append({'accepted': True, 'question': '', 'answer': '', 'books': [], 'sources': [],
                      'context_work': dict(previous), 'context_only': True, 'previous_work_reference': True})
    active = state.get('active_work')
    if isinstance(active, dict) and active.get('title'):
        last_focus = turns[-1].get('context_work', {}) if turns else {}
        if (normalize_identity(last_focus.get('title')) == normalize_identity(active['title'])
                and normalize_identity(last_focus.get('author')) == normalize_identity(active.get('author'))):
            return turns
        last_books = turns[-1].get('books', []) if turns else []
        if (len(last_books) == 1
                and normalize_identity(last_books[0].get('title')) == normalize_identity(active['title'])
                and normalize_identity(last_books[0].get('author')) == normalize_identity(active.get('author'))):
            return turns
        turns.append({'accepted': True, 'question': '', 'answer': '',
                      'books': [], 'sources': [], 'context_work': dict(active),
                      'context_only': True})
    return turns


def _select(state, work, *, refine=False):
    work = {key: value for key, value in work.items() if key in {
        'title', 'author', 'work_id', 'confirmed_aliases', 'isbns', 'identity_status', 'source', 'url'}}
    if not work.get('title'):
        return
    active = state.get('active_work', {})
    same_title = normalize_identity(active.get('title')) == normalize_identity(work['title'])
    different_authors = (active.get('author') and work.get('author')
                         and not same_author_name(active['author'], work['author']))
    if (not refine and active.get('title')
            and (different_authors or (not same_title and not same_work(active, work)))):
        state['previous_work'] = dict(active)
    state['active_work'] = work
    if work.get('author') and work.get('identity_status') != 'reader_request':
        state.setdefault('first_work', dict(work))
    order = state.setdefault('work_order', [])
    for index, old in enumerate(order):
        if normalize_identity(old.get('title')) != normalize_identity(work['title']):
            continue
        if (old.get('author') and work.get('author')
                and not same_author_name(old['author'], work['author'])):
            continue
        if work.get('author') and work.get('identity_status') != 'reader_request':
            order[index] = dict(work)
        break
    else:
        order.append(dict(work))
    state['work_order'] = order[-24:]


def prepare_focus(state, message):
    """Resolve user intent before workers, including failed/clarification turns."""
    from .ai_narrative_answers import request_for as narrative_request
    from .ai_character_answers import request_for as character_request
    navigation_message, followup = split_navigation_request(message)
    value = normalize_identity(navigation_message)
    value = re.sub(r'^(?:no me gusto el cambio de tema|no me referia a eso|mejor) '
                   r'(?=' + _NAVIGATION_VERBS + r'\b)', '', value)
    state['_focus_selected'] = False
    state.pop('_focus_navigation', None)
    state.pop('_focus_navigation_followup', None)
    order = state.get('work_order', [])
    navigation = re.fullmatch(_NAVIGATION_VERBS + _NAVIGATION_TARGET, value)
    selected = None
    if navigation:
        word = navigation.group(1) or navigation.group(2)
        selected = ((state.get('first_work') or (order[0] if order else None)) if word.startswith('primer') else
                    state.get('previous_work') if word == 'anterior' else state.get('active_work'))
    else:
        named = re.fullmatch(r'(?:volvamos|regresemos|retomemos|vuelve|regresa|retoma) (a|al) (.{2,180})', value)
        if named:
            title = named.group(2)
            qualified = re.fullmatch(r'(.+?) (?:el de|la de|del autor|de la autora) (.+)', title)
            if qualified:
                title = qualified[1]
            titles = {title, 'el ' + title} if named.group(1) == 'al' else {title}
            matching = [work for work in order if any(title_matches(label, work) for label in titles)
                        and (not qualified or same_author_name(qualified[2], work.get('author', '')))]
            if not matching and title.startswith(('de ', 'del autor ', 'de la autora ')):
                author = re.sub(r'^(?:de la autora|del autor|de) ', '', title)
                matching = [work for work in order if work.get('author')
                            and work.get('identity_status') != 'reader_request'
                            and (same_author_name(author, work['author'])
                                 or len(author) >= 4 and normalize_identity(work['author']).endswith(' ' + author))]
            if len(matching) == 1:
                selected = matching[0]
    if selected:
        _select(state, selected)
        state['_focus_selected'] = True
        if followup:
            state['_focus_navigation_followup'] = True
        else:
            state['_focus_navigation'] = True
        state.pop('pending_clarification', None)
        return
    if navigation or refers_to_previous_work(message):
        return
    history = focus_history(state)
    # Summary/title requests take priority over "tell me about <character>".
    narrative = narrative_request(message, history)
    character = character_request(message, history)
    request = narrative or character
    if (narrative and character and character.get('task') == 'character'
            and character.get('title') and character.get('names')):
        # "Háblame de X" can describe a known character, not a new work.
        # Use existing, bound facts to disambiguate; no inference/model call.
        from .ai_character_answers import _bound, _facts, _name_in
        sources = [source for turn in history for source in turn.get('sources', [])]
        facts = _facts(character, _bound(character, sources))
        if any(_name_in(name, fact['name']) for name in character['names'] for fact in facts):
            request = character
    if not request or not request.get('title') or request.get('ambiguous'):
        return
    title = request['title']
    if re.fullmatch(r'(?:(?:el|la) )?(?:primer[oa]?|segund[oa]|tercer[oa]?|anterior)'
                    r'(?: libro| novela| obra)?', normalize_identity(title)):
        return  # Unresolved reference, not a new book named "segundo".
    targets = request.get('targets', [])
    identity = work_identity(targets[0]) if len(targets) == 1 else {}
    work = identity or {'title': title, 'author': request.get('author_hint', ''),
                        'identity_status': 'reader_request'}
    old = state.get('active_work', {})
    if (not identity and not request.get('format') and normalize_identity(old.get('title')) == normalize_identity(title)
            and (not work.get('author') or normalize_identity(work['author']) == normalize_identity(old.get('author')))):
        work = dict(old)
    if normalize_identity(old.get('title')) != normalize_identity(work['title']):
        state.pop('pending_clarification', None)
    _select(state, work)
    state['_focus_selected'] = True


def remember_focus(state, turn, *, on_date=None):
    """Refine a selected title only with matching, identified source metadata."""
    from .literary_identity import _history_works
    from .literary_research import is_topic_recommendation
    if turn.get('intent') == 'recommend' or is_topic_recommendation(turn.get('question', '')):
        # Keep suggestion cards in this turn; they are not a reader selection.
        # Explicit ordinal/title references resolve them in the next request.
        if state.get('active_work'):
            turn['context_work'] = dict(state['active_work'])
        if turn.get('basis') == 'sources' and turn.get('books'):
            from django.utils import timezone
            identities = [work_identity(book) for book in turn['books'][:5]]
            if all(identities):
                item = {'day': (on_date or timezone.localdate()).isoformat(), 'books': identities}
                saved = state.setdefault('dated_recommendations', [])
                if item not in saved:
                    state['dated_recommendations'] = (saved + [item])[-32:]
        return
    works = _history_works(turn)
    active = state.get('active_work', {})
    if state.get('_focus_selected'):
        # Model-only cards are not authority for an author's identity.
        sources = turn.get('sources', [])
        sourced_books = [source for source in sources if source.get('kind') == 'book'
                         and work_identity(source)]
        verified = _history_works({'books': sourced_books, 'sources': sources})
        matching = [work for work in verified if _confirms_focus(active, work)]
        if len(matching) == 1:
            identity = work_identity(matching[0])
            if identity:
                # La corrección del mismo foco no cuenta como cambio de obra.
                # Su etiqueta provisional tampoco puede quedar como «el anterior».
                if state.get('work_order') and state['work_order'][-1] == active:
                    state['work_order'].pop()
                _select(state, identity, refine=True)
    elif len(works) == 1:
        _select(state, work_identity(works[0]) or works[0])
    elif works:
        state.pop('active_work', None)
    if state.get('active_work'):
        turn['context_work'] = dict(state['active_work'])


def _confirms_focus(requested, record):
    title = normalize_identity(requested.get('title'))
    author = requested.get('author', '')
    if author and not same_author_name(author, record.get('author', '')):
        return False
    if title_matches(title, record):
        return True
    # El mismo título puede pertenecer a varios autores. Sólo se separa un
    # sufijo «de [autor]» cuando la fuente confirma el título Y el nombre.
    parts = re.fullmatch(r'(.+?) (?:del autor|de la autora|de) (.+)', title)
    return bool(parts and title_matches(parts[1], record)
                and same_author_name(parts[2], record.get('author', '')))
