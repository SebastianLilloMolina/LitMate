"""Detección compartida de texto aportado que debe permanecer en el servidor."""
import re

# Admite calificativos cortos: fragmento de ficción, pasaje del libro, texto privado.
EXCERPT_MARKER = (
    r'\b(?:fragmento|pasaje|extracto|texto)(?:\s+[\wáéíóúüñÁÉÍÓÚÜÑ-]+){0,6}\s*[:«“"]\s*'
    r'|^\s*(?P<quoted_command>analiza|interpreta|comenta|explica)\s*:\s*(?=[«“"])'
)


def excerpt_marker(message):
    return re.search(EXCERPT_MARKER, str(message or ''), re.I)


def _quoted_excerpt(message):
    """Recupera un pasaje cuando el lector lo introduce con una frase natural.

    El marcador estricto exige dos puntos cerca de «fragmento». Muchas personas
    escriben «Lee este fragmento y dime...: \"...\"»; en ese caso el bloque
    entrecomillado es la evidencia y no debe perderse.
    """
    text = str(message or '')
    if not re.search(r'\b(?:lee|analiza|comenta|interpreta|revisa)\s+'
                     r'(?:este|el)\s+(?:fragmento|pasaje|extracto|texto)\b', text, re.I):
        return ''
    quoted = re.search(r'"([^"]+)"|“([^”]+)”|«([^»]+)»', text, re.S)
    if not quoted:
        return ''
    passage = quoted.group(quoted.lastindex).strip()
    return passage if len(passage) >= 20 else ''


def user_excerpt(message):
    quoted = _quoted_excerpt(message)
    if quoted:
        return quoted
    match = excerpt_marker(message)
    if not match:
        return ''
    tail=str(message)[match.end():].strip()
    # Una instrucción después del cierre no forma parte de la prueba literal.
    # Los pasajes sin delimitador conservan el comportamiento anterior.
    pairs={'«':'»','“':'”','"':'"'}
    if tail[:1] in pairs:
        end=tail.find(pairs[tail[0]],1)
        if end>1:return tail[1:end].strip()
    if match.group('quoted_command'):
        return ''
    return tail.rstrip('»”"')
