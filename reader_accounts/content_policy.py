"""Filtro proporcional de términos ofensivos para reseñas y comentarios."""
import re
import unicodedata

from django.conf import settings
from django.core.exceptions import ValidationError


DEFAULT_TERMS = ('mierda', 'puta', 'puto', 'putas', 'putos', 'culiao', 'culiaos',
                 'culiado', 'culiados', 'weon', 'weona', 'weones', 'huevon',
                 'huevona', 'huevones', 'conchetumare', 'ctm', 'maricon',
                 'maricones', 'gilipollas', 'cabron', 'cabrona')


def normalized_words(text):
    text = unicodedata.normalize('NFKD', text.casefold())
    text = ''.join(character for character in text if not unicodedata.combining(character))
    text = text.translate(str.maketrans({'0': 'o', '1': 'i', '3': 'e', '4': 'a', '5': 's', '7': 't', '@': 'a', '$': 's'}))
    words = re.findall(r'[a-z]+', text)
    # Reconoce también intentos sencillos de separar una palabra por puntos o espacios.
    joined = re.sub(r'(?<![a-z])(?:[a-z][\W_]+){2,}[a-z](?![a-z])',
                    lambda match: re.sub('[^a-z]', '', match.group()), text)
    return set(words + re.findall('[a-z]+', joined))


_QUOTED = re.compile(r'«[^»\n]{1,600}»|“[^”\n]{1,600}”|"[^"\n]{1,600}"')
_DIRECT = re.compile(r'\b(?:tu eres|usted es|vos sos|eres|sos|sois|callate|vete|pareces)\b')
_THREAT = re.compile(r'\bte (?:voy a matar|matare|hare dano)\b')
_DISCUSSION = re.compile(r'\b(?:novela|obra|libro|cuento|capitulo|escena|personajes?|protagonista|'
                         r'narrador|personaje|dialogo|pasaje|autor|autora|cita|expresion|termino|'
                         r'guion|trama|conflicto|insulto)\b')


def validate_reader_text(value):
    terms = {term.casefold() for term in getattr(settings, 'LITMATE_REVIEW_PROHIBITED_TERMS', DEFAULT_TERMS)}
    directed_terms = terms | {'idiota', 'imbecil', 'estupido', 'estupida'}
    from core.literary_identity import normalize_identity

    for sentence in re.split(r'(?<=[.!?])\s+|[;\n]+', value):
        unquoted = _QUOTED.sub(' ', sentence)
        normalized = normalize_identity(unquoted)
        direct = bool(_DIRECT.search(normalized) or re.search(r'(?<!\w)@[\w.-]+', unquoted))
        offensive = bool(normalized_words(unquoted) & terms)
        abusive = direct and bool(normalized_words(sentence) & directed_terms)
        bare_insult = (offensive and len(normalized.split()) <= 4 and not _DISCUSSION.search(normalized))
        if _THREAT.search(normalized) or abusive or bare_insult:
            raise ValidationError('Revisa los insultos o amenazas dirigidos a otras personas antes de publicar.',
                                  code='offensive_language')
