"""Resolve scoped questions against reviewed facts stored in MySQL."""
import re
from types import SimpleNamespace

from .literary_ai import (ChatResult, avoids_spoilers, canonical_sources,
                          compound_literary_request, has_excerpt, requires_exact_text)
from .literary_identity import normalize_identity, resolve_followup_context, same_work
from .literary_knowledge import _records, _terms, knowledge_sources, lookup_facts, search_knowledge


TOPICS = {
    'ending': r'\b(?:como (?:termina|acaba)|(?:el )?(?:final|desenlace)(?: de| del|$))\b',
    'motivation': r'^(?:(?:y|entonces) )?(?:por que|que (?:motiva|lleva)|cual es la motivacion)\b',
    'themes': r'^(?:(?:y|dime) )?(?:que temas|cuales son (?:los|sus) temas|temas de)\b',
    'technical': r'^(?:(?:y|dime) )?(?:que (?:trae|cubre|incluye|ensena)|que (?:capitulos|materias|conceptos|tecnologias))\b',
    'setting': r'^(?:(?:y|dime) )?(?:donde (?:ocurre|transcurre|sucede)|cual es la ambientacion)\b',
    'publication': r'^(?:(?:y|dime) )?(?:(?:cuando|en que ano) (?:se publico|fue publicad[oa])|de que ano es)\b',
    'characters': r'^(?:(?:y|dime) )?(?:quienes son (?:los|sus) personajes|personajes (?:de|del|principales))\b',
    'relationships': r'\b(?:que relacion|cual es la relacion|relacion entre)\b',
    'symbolism': r'^(?:que (?:simboliza|representa)|simbolismo de)\b',
    'series': r'\b(?:orden (?:de lectura|de publicacion|para leer)|a que saga pertenece|que (?:va|sigue) despues de)\b',
}
REVIEWED_BATCHES = {'revision_fuentes_20261208', 'revision_narrativa_20261208', 'rellenado_narrativo_20261208'}
PROTAGONIST = r'^(?:(?:y|dime) )?(?:quien es|cual es|quien era) (?:el|la|su) protagonista\b'
CHARACTER_FRAMING = frozenset(
    'personajes personaje documentados documentado registrado registrados menciona presenta '
    'relato novela historia destaca entre figura figuran incluye aparecen siguientes '.split()
)


def _character_terms(text):
    words = set(_terms(text, maximum=None)) - CHARACTER_FRAMING
    return {word[:-1] if len(word)>4 and word.endswith('s') else word for word in words}


def _character_expansion(text, work, facts):
    """Reviewed lists are partial. A verified name proves no other participants."""
    body = re.split(r'\n\s*(?:Fuente|Fuentes)(?:\s|:)', text, maxsplit=1)[0]
    supported = ' '.join([work['title'], work['author'], *(fact['text'] for fact in facts)])
    return _character_terms(body) - _character_terms(supported)


def _mentions(text, work):
    titles = [work['title'], *(item['title'] for item in work.get('confirmed_aliases', []))]
    return any(re.search(r'(?<!\w)' + re.escape(title) + r'(?!\w)', text)
               for value in titles if (title := normalize_identity(value)))


def _contextual_work(text, history):
    works, _ = _records(include_facts=False)
    direct = [work for work in works if _mentions(text, work)]
    if direct:
        if len(direct) > 1:
            # A named story can also mention the longer collection title in its byline.
            return None
        return direct[0]
    if re.fullmatch(r'(?:y )?como (?:termina|acaba)', text):
        text = 'y final'
    remembered = resolve_followup_context(text, history).get('books', [])
    matches = [work for work in works if any(same_work(work, book) for book in remembered)]
    return matches[0] if len(matches) == 1 else None


def _motivation_matches(text, fact):
    # When the reader names the target of an action, that target must also appear
    # in the evidence. A known actor alone does not verify a different event.
    keys = set(_terms(' '.join(fact.get('keywords', []))))
    verbs = keys | {'asesina', 'mato', 'mata', 'asesino', 'rechaza', 'rechazo', 'lleva', 'llevo'}
    target = next((match for match in re.finditer(
        r'\b([a-z]+)\s+a\s+(.+?)(?:\s+en\s+|$)', text) if match[1] in verbs), None)
    if target and set(target[2].split()) <= {'el','la','las','los','un','una','su','a','ella'}:
        target = None
    known = set(_terms(' '.join(fact.get('keywords', []) + [fact['text']]), maximum=None))
    if target and (content := set(_terms(target[2]))) and not content <= known:
        return False
    return bool(set(_terms(text)) & keys)


def focused_evidence(message, history=()):
    from .mysql_public_memory import database_alias

    if not database_alias() or not isinstance(message, str) or len(message) > 420:
        return None
    if has_excerpt(message) or requires_exact_text(message) or compound_literary_request(message):
        return None
    text = normalize_identity(message)
    topic = next((name for name, pattern in TOPICS.items() if re.search(pattern, text)), '')
    protagonist = bool(re.search(PROTAGONIST, text))
    if protagonist:
        topic = 'characters'
    if not topic:
        return None
    if topic == 'ending' and re.search(
            r'\s+y (?:que|como|por que|cual(?:es)?)\b|\b(?:explica|interpreta|analiza)\b', text):
        return None
    work = _contextual_work(text, history)
    if not work and topic == 'motivation':
        subject = re.match(r'^¿?(?i:por qu[eé])\s+'
                           r'([A-ZÁÉÍÓÚÑ][\w’\'-]{3,}(?:\s+[A-ZÁÉÍÓÚÑ][\w’\'-]{2,}){0,3})\s',
                           message.strip())
        if subject:
            name = normalize_identity(subject[1])
            candidates = search_knowledge(message, maximum=12)
            supported = []
            for candidate in candidates:
                if candidate['kind'] != 'book':
                    continue
                stored = lookup_facts(candidate['work_id'], maximum=40)
                character = any(
                    re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)',
                              normalize_identity(item.get('name', '')))
                    for fact in stored if fact['topic'] == 'characters'
                    for item in fact.get('character_facts', []))
                if character and any(fact['topic'] == 'motivation'
                        and fact.get('provenance') in REVIEWED_BATCHES
                        and _motivation_matches(text, fact) for fact in stored):
                    supported.append(candidate)
            if len(supported) == 1:
                work = supported[0]
    if not work and topic == 'series':
        works, facts = _records()
        matches = [fact for fact in facts if fact['topic'] == 'series' and fact.get('series_anchor')
                   and any(re.search(r'(?<!\w)' + re.escape(normalize_identity(alias)) + r'(?!\w)', text)
                           for alias in fact.get('keywords', []) if normalize_identity(alias))]
        if len(matches) == 1:
            work = next((w for w in works if w['work_id'] == matches[0]['work_id']), None)
    if not work:
        return None
    stored = lookup_facts(work['work_id'], topic=topic, maximum=12)
    facts = [fact for fact in stored if fact.get('provenance') in REVIEWED_BATCHES
             and (not fact.get('spoiler') or not avoids_spoilers(message))
             and (not protagonist or 'protagonista' in normalize_identity(fact['text']).split())
             and (topic != 'motivation' or _motivation_matches(text, fact))
             and (topic not in {'relationships', 'symbolism'} or
                  any(normalize_identity(key) in text for key in fact.get('keywords', [])))]
    return (work, topic, facts[:4]) if facts else None


def _stored_answer(identity, topic, facts, sources, client, failure=None):
    prefix = '**Spoilers.** ' if any(fact.get('spoiler') for fact in facts) else ''
    body = '\n\n'.join(fact['text'] for fact in facts)
    urls = list(dict.fromkeys(fact['source_url'] for fact in facts))
    footer = '\n\nFuente: ' if len(urls) == 1 else '\n\nFuentes:\n'
    diagnostics = {'native_mysql': True, 'reviewed_fact_topic': topic,
                   'model_calls': client.calls, 'external_searches': 0}
    if failure:
        diagnostics['synthesis_fallback_reason'] = failure
    return ChatResult(prefix + body + footer + '\n'.join(urls), 'answered', True,
                      sources=sources, books=[identity], basis='sources', intent='analysis',
                      diagnostics=diagnostics)


def answer(message, history, config):
    resolved = focused_evidence(message, history)
    if not resolved:
        return None
    from .ai_narrative_answers import synthesize_answer

    work, topic, facts = resolved
    identity = {key: value for key, value in work.items() if key not in {'description', 'synopsis'}}
    sources = canonical_sources(knowledge_sources(identity, facts), maximum=6)
    if topic in {'publication', 'series', 'ending'}:
        client = SimpleNamespace(calls=0, usage={})
        return _stored_answer(identity, topic, facts, sources, client), client
    request = {'title': work['title'], 'task': 'analysis', 'targets': [work], 'ambiguous': False,
               'reviewed_evidence': True}
    result, client = synthesize_answer(message, request, sources, config)
    expanded_characters = (result.status == 'answered' and topic == 'characters'
                           and _character_expansion(result.text, work, facts))
    if result.status == 'answered' and not expanded_characters:
        result.diagnostics.update(native_mysql=True, reviewed_fact_topic=topic, model_calls=client.calls,
                                  usage=client.usage, external_searches=0)
        if any(fact.get('spoiler') for fact in facts):
            result.text = '**Spoilers.** ' + result.text
        return result, client
    # Preserve the verified evidence if the synthesis cannot pass the auditor.
    failure = ('character_claim_outside_reviewed_evidence' if expanded_characters
               else result.diagnostics.get('narrative_failure'))
    return _stored_answer(identity, topic, facts, sources, client, failure), client

