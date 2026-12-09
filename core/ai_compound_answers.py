"""Resuelve varias consultas independientes con la evidencia de cada respuesta."""

import re
import time

from django.db import DatabaseError

from .ai_budget import BudgetExpired, WorkerBusy, budget_timeout, request_budget
from .ai_progress import emit_verified_preview
from .literary_ai import ChatResult, has_excerpt, obvious_rejection, sentence_check_text
from .literary_identity import same_work, work_identity
from .literary_language import request_text


_QUOTED = re.compile(r'«[^»\n]+»|“[^”\n]+”|"[^"\n]+"')
_LEAD = (r'(?:qui[eé]n(?:es)?|qu[eé]|de qu[eé]|c[oó]mo|cu[aá]l(?:es)?|cu[aá]ntas|'
         r'a qui[eé]n pertenece (?:el )?isbn|dame una cita|menciona un personaje|nombra un personaje)\b')
_BOUNDARY = re.compile(r'(?:[?] *¿?|[.;]\s+¿?|\s+(?:y|e)\s+¿?)(?=' + _LEAD + ')', re.I)
_TASK = re.compile(
    r'(?:quien (?:escribio|ha escrito|es (?:el autor|la autora) de) .+|'
    r'quien (?:lo|la) escribio|quien es .+|quienes son (?:los |sus )?personajes.*|'
    r'de que trata(?: .+)?|como se llama (?:el|la|su) .+|'
    r'que libro (?:corresponde al|tiene(?: el)?) isbn(?:[- :]|\b).+|'
    r'a quien pertenece (?:el )?isbn(?:[- :]|\b).+|'
    r'cuantas paginas tiene (?:.*\s)?isbn(?:[- :]|\b).+|'
    r'que informacion tienes acerca de .+|'
    r'(?:menciona|nombra) un personaje (?:de|del) .+|'
    r'dame una cita (?:textual|exacta) de la pagina \d+ (?:de|del) .+)'
)


def compound_questions(message):
    """Reconoce hasta tres peticiones literarias sin cortar títulos citados."""
    if not isinstance(message, str) or has_excerpt(message) or obvious_rejection(message):
        return []
    masked = _QUOTED.sub(lambda match: ' ' * len(match[0]), message)
    boundaries = list(_BOUNDARY.finditer(masked))
    if not 1 <= len(boundaries) <= 2:
        return []
    parts = []
    start = 0
    for end, next_start in [(m.start(), m.end()) for m in boundaries] + [(len(message), len(message))]:
        part = message[start:end].strip(' ¿?¡!.;')
        start = next_start
        unquoted = _QUOTED.sub(' ', part)
        if (not _TASK.fullmatch(request_text(part))
                or re.search(r'[;\n?]|[.!]\s+\S', sentence_check_text(unquoted))):
            return []
        character = re.fullmatch(r'(?:menciona|nombra) un personaje ((?:de|del) .+)', part, re.I)
        overview = re.fullmatch(r'qu[eé] informaci[oó]n tienes acerca de (.+)', part, re.I)
        if character:
            part = 'Quién es el protagonista ' + character[1]
        elif overview:
            part = 'De qué trata ' + overview[1]
        elif re.match(r'a qui[eé]n pertenece (?:el )?isbn\b', part, re.I):
            part = re.sub(r'^a qui[eé]n pertenece (?:el )?', 'Qué libro corresponde al ', part, flags=re.I)
        parts.append('¿' + part + '?')
    return parts


def answer_compound(message, history, answer_part):
    """Conserva las respuestas verificadas aunque otra parte necesite aclaración."""
    questions = compound_questions(message)
    if not questions:
        return None

    context = list(history)
    results = []
    verified_parts, verified_results = [], []
    model_calls = 0
    deadline = time.monotonic() + max(0, budget_timeout(32) - 1)
    for index, question in enumerate(questions):
        value = request_text(_QUOTED.sub(' ', question)).strip(' ¿?')
        relative = (value in {'de que trata', 'quien lo escribio', 'quien la escribio'}
                    or re.search(r'\b(?:su protagonista|(?:esa|esta) (?:obra|novela)|'
                                 r'(?:ese|este) libro)\b', value))
        if results and results[-1].status != 'answered' and relative:
            results.append(ChatResult('Indícame el título de la obra para comprobar esta parte.',
                                      'clarification'))
            continue
        remaining = max(0, deadline - time.monotonic())
        try:
            with request_budget(time.monotonic() + remaining / (len(questions) - index)):
                result, client = answer_part(question, context, {})
                model_calls += getattr(client, 'calls', 0) or 0
        except (BudgetExpired, WorkerBusy):
            result = ChatResult('No alcancé a comprobar esta parte. Puedes consultármela por separado.',
                                'unavailable')
        except (DatabaseError, OSError):
            result = ChatResult('Tuve un problema temporal al consultar las fuentes de esta parte. '
                                'Puedes volver a preguntármela.', 'unavailable')
        if result.status in {'rejected', 'blocked_output'}:
            return result
        results.append(result)
        if result.status == 'answered' and result.basis == 'sources' and result.sources:
            verified_parts.append(f'**{index + 1}.** {result.text}')
            verified_results.append(result)
            if index + 1 < len(questions):
                emit_verified_preview('\n\n'.join(verified_parts), catalogue_results=verified_results)
        if result.status == 'answered' and result.remember:
            lookup = {source.get('id'): source for source in result.sources}
            books = [{**book, **(work_identity(lookup.get(book.get('source_id'), book)) or {})}
                     for book in result.books]
            context.append({'accepted': True, 'question': question, 'answer': result.text,
                            'sources': result.sources, 'books': books, 'intent': result.intent})

    paragraphs, sources, books = [], [], []
    for index, result in enumerate(results, 1):
        identifiers = {}
        if result.status == 'answered':
            for source in result.sources:
                identifier = len(sources) + 1
                if source.get('id') is not None:
                    identifiers[source['id']] = identifier
                sources.append({**source, 'id': identifier})
            for book in result.books:
                source_id = identifiers.get(book.get('source_id'))
                if source_id and not any(same_work(book, previous) for previous in books):
                    books.append({**book, 'source_id': source_id})
        text = re.sub(r'\[(\d+)\]', lambda m: f'[{identifiers.get(int(m[1]), m[1])}]', result.text)
        paragraphs.append(f'**{index}.** {text}')
    answered = sum(result.status == 'answered' for result in results)
    status = ('answered' if answered else 'clarification' if any(
        result.status == 'clarification' for result in results) else 'unavailable')
    return ChatResult('\n\n'.join(paragraphs), status, bool(answered), sources, books,
                      'sources' if sources else '', 'analysis',
                      {'compound_questions': len(questions), 'compound_answered': answered,
                       'partial_evidence': answered < len(questions), 'model_calls': model_calls})
