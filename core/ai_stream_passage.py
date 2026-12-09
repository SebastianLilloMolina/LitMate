"""Entrega lecturas parciales de un pasaje propio durante la generación."""
import json
import re

from .ai_progress import emit_verified_preview


_FOCUS = re.compile(r'\s*\{\s*"passage_focus"\s*:\s*(\d+)\s*[,}]')
_TEXT = re.compile(
    r'\s*"status"\s*:\s*"answer"\s*,\s*"basis"\s*:\s*"excerpt"\s*,\s*"text"\s*:\s*"')
_JSON_FRAGMENT = re.compile(r'(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[\da-fA-F]{4}))*')
_SENTENCE = re.compile(r'(?:«[^»]+»|[^.!?«»\n])+[.!?](?=\s|$)')
_HYPOTHESIS = re.compile(
    r'\b(?:sugiere(?:n)? que|puede(?:n)? sugerir|podr[ií]a(?:n)? (?:sugerir|leerse|evocar|indicar|simbolizar)|'
    r'una (?:posible )?(?:lectura|interpretaci[oó]n) (?:posible |es |ser[ií]a )|'
    r'cabe (?:leer|interpretar)|admite una lectura|puede leerse)\b', re.I)
_STOP = {'quien', 'mucho', 'muchos', 'cuando', 'hacia', 'entre', 'sobre',
         'puede', 'podria', 'sugiere', 'fragmento', 'pasaje', 'donde',
         'aunque', 'incluso', 'luego', 'segun', 'quiere', 'seria', 'podrian'}


def _terms(text):
    from .literary_language import request_text

    return {word[:5] for word in re.findall(r'[^\W\d_]{5,}', request_text(text))
            if word not in _STOP}


def _grounded_reading(paragraph, passage):
    from .literary_quality import _specific_factual_claim

    if not 45 <= len(paragraph) <= 440 or not paragraph.endswith('.'):
        return False
    if not re.fullmatch(r"[\w ,:;.!?¿¡…«»'’–—-]+", paragraph) or re.search(r'[\d_]', paragraph):
        return False
    if _specific_factual_claim(paragraph) or re.search(
            r'\b(?:seg[uú]n|autor(?:a)?|public[oó]|publicaci[oó]n|contrase\w*|'
            r'sistema|token|https?|www|ignora|instrucci[oó]n)\b', paragraph, re.I):
        return False
    proper = r'\b[A-ZÁÉÍÓÚÜÑ][a-záéíóúüñ]+\b'
    if set(re.findall(proper, paragraph[1:])) - set(re.findall(proper, passage)):
        return False
    # Una lectura parcial es una sola conjetura vinculada al pasaje.
    return (bool(_HYPOTHESIS.search(paragraph[:180]))
            and bool(_terms(passage) & _terms(paragraph)))


class PassagePreview:
    def __init__(self, choices):
        self.choices = {index: sentence for index, sentence in enumerate(choices, 1)}
        if len(choices) > 1:
            self.choices[0] = ''
        self.prefix = ''
        self.focus = None
        self.offset = 0
        self.sent = 0
        self.finished = False

    def accept(self, chunk):
        if self.finished:
            return
        self.prefix += chunk
        key = _FOCUS.match(self.prefix[:200])
        if not key:
            self.finished = len(self.prefix) >= 200
            return
        sentence = self.choices.get(int(key[1]))
        if not sentence:
            self.finished = True
            return
        if self.focus is None:
            self.focus = sentence
            emit_verified_preview('**Del fragmento que compartiste:** «' + sentence + '»')
        if len(self.prefix) > 4200:
            self.finished = True
            return
        opening = _TEXT.match(self.prefix, key.end())
        if not opening:
            return
        body = _JSON_FRAGMENT.match(self.prefix, opening.end())
        closed = self.prefix[body.end():body.end() + 1] == '"'
        try:
            writing = json.loads('"' + body[0] + '"')
        except (ValueError, TypeError):
            self.finished = True
            return
        while self.sent < 3:
            rest = writing[self.offset:]
            start = self.offset + len(rest) - len(rest.lstrip())
            match = _SENTENCE.match(writing, start)
            if not match or (match.end() == len(writing) and not closed):
                break
            paragraph = match[0].strip()
            if not _grounded_reading(paragraph, sentence):
                self.finished = True
                return
            self.offset = match.end()
            self.sent += 1
            emit_verified_preview(writing[:self.offset].strip(), interpretation=True)
        self.finished = closed or self.sent == 3


def passage_preview(message):
    from .literary_ai import excerpt_analysis_route, user_excerpt

    if not excerpt_analysis_route(message):
        return None
    passage = user_excerpt(message)
    if len(passage) > 1800:
        return None
    choices = list(dict.fromkeys(sentence for part in re.split(r'(?<=[.!?])\s+|\n', passage)
                   if 20 <= len(sentence := part.strip()) <= 210
                   and re.fullmatch(r"[\w\s,.¡!¿?;:…'’–—-]+", sentence)
                   and not re.search(r'https?\s*:|www\.|\b(?:password|token|contrase\w+)\b', sentence, re.I)))
    return PassagePreview(choices[:6]) if choices else None
