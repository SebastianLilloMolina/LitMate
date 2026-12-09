"""Decisiones de recuperación locales: evidencia por pregunta, sin inferencias de hechos.

Este módulo no consulta redes ni genera respuestas. Un marcador de suficiencia
solo evita herramientas innecesarias; nunca sustituye la auditoría del asistente.
"""
import re
from collections import defaultdict
from difflib import SequenceMatcher

from .ai_privacy import excerpt_marker
from .books_google import public_query
from .literary_identity import (BIBLIOGRAPHIC_ORIGINS, normalize_identity,
                                same_work, work_identity)


STOP = set('a al algo alguien algun alguna algunos algunas ante aparece aparecia aquel aquella '
           'asi aun autor autores busco buscar buscaba cada como con cual cuales cuando de del '
           'decian decir donde el ella ellas ellos en era eran es ese esa eso esta estaba este '
           'estos fue fui habia hace hacia hasta historia la las le libro libros lo los me '
           'mi muy no nombre nos o obra obras para pero por porque puedo que quien recuerdo '
           'recordar recuerda se sea si sin sobre solo son su sus tambien tenia tiene titulo '
           'un una unos unas vivia y ya yo'.split())
VAGUE = set('escena escenas mujer hombre persona protagonista protagonistas personaje personajes '
            'viaje viajaba viajaban viajando viajero viajera despues antes joven niño niña niños '
            'niñas pequeño pequeña hermana hermano bosque'.split())
VAGUE = {normalize_identity(item) for item in VAGUE}
# Verbos habituales de una sinopsis aportan contexto, no identidad de una obra.
# Se mantienen entre las coincidencias visibles, pero no habilitan candidatos.
VAGUE.update('sigue siguen seguia seguian seguir siguiendo vive viven vivir '
             'conoce conocen conocer conocio conocia cuenta cuentan contar '
             'narra narran narrar relata relatan relatar trata tratan tratar '
             'busca buscan buscar encuentra encuentran encontrar'.split())
VAGUE.update('blanco blanca blancos blancas negro negra negros negras rojo roja '
             'rojos rojas azul azules verde verdes amarillo amarilla amarillos '
             'amarillas grande grandes'.split())
VAGUE.update('amigo amiga amigos amigas forma formas manera maneras vida vidas '
             'gente cosas viaje viajes viajan cambia cambian cambiar'.split())
VAGUE.update('un una uno dos tres cuatro cinco seis siete ocho nueve diez ver'.split())
STOP.update('novela novelas cuento cuentos relato relatos historias suena'.split())

# Una edición completa suele empezar con portada, prefacio, índice o crítica
# editorial. Esos pasajes identifican la obra, pero no describen su trama. Se
# excluyen sólo como prueba de sinopsis: nunca se borran de las fuentes ni se
# usan para inferir hechos que el texto no diga.
FRONT_MATTER_MARKERS = (
    'preface', 'prologo', 'proemio', 'introduccion', 'introduction',
    'contenido', 'contents', 'indice', 'index', 'list of illustrations',
    'nota preliminar', 'advertencia', 'dedicatoria', 'copyright',
    'project gutenberg', 'transcriber', 'produced by', 'published by',
    'publisher', 'all rights reserved', 'tasa', 'testimonio de las erratas',
)
META_DISCOURSE_MARKERS = (
    'the author', 'the book', 'the novel', 'the reader', 'the story',
    'the plot', 'the character', 'the characters', 'the text', 'this work',
    'the present book', 'the narrative', 'the writer', 'the novelist',
    'the critic', 'the preface', 'the introduction',
)
CRITICAL_FIRST_PERSON = (
    'i suppose', 'for my part', 'seems to me', 'i propose', 'i declare',
    'in my opinion', 'the present book', 'its author',
)
CRITICAL_VOCABULARY = (
    'author', 'authors', 'book', 'books', 'novel', 'novels', 'reader',
    'readers', 'plot', 'story', 'stories', 'character', 'characters',
    'critic', 'criticism', 'narrative', 'fiction', 'novelist', 'preface',
    'introduction',
)
# Una descripción de catálogo muy breve sirve para una ficha, no para una
# sinopsis. Con evidencia local escasa se prefiere ampliar con fuentes públicas;
# si no hay red, el pasaje breve sigue disponible como respaldo parcial.
MIN_SYNOPSIS_CHARS = 180


def _has_direct_speech(text):
    return bool(re.search(r'[«»“”"]|\s--\s|\n--', text))


def looks_like_front_matter(source):
    """Detecta portadas, índices, prefacios y crítica editorial, no narrativa.

    Es una compuerta conservadora para la suficiencia de una sinopsis. Un falso
    positivo sólo provoca una búsqueda externa adicional; el pasaje local sigue
    disponible como fuente parcial. No se aplica a fichas bibliográficas ni a
    páginas web, cuyo contrato de lectura ya está verificado.
    """
    if not isinstance(source, dict):
        return False
    if source.get('front_matter') is True:
        return True
    if source.get('kind') != 'excerpt':
        return False
    text = normalize_identity(source.get('description'))
    if len(text) < 60:
        return False
    headings = sum(marker in text for marker in FRONT_MATTER_MARKERS)
    meta = sum(marker in text for marker in META_DISCOURSE_MARKERS)
    locator = normalize_identity(source.get('locator'))
    opening = any(marker in locator for marker in ('inicio', 'start', 'front', 'portada'))
    # «CONTENTS» y «PREFACE» juntos son una firma inequívoca de paratexto.
    if headings >= 2:
        return True
    if headings and (opening or 'project gutenberg' in text or 'transcriber' in text):
        return True
    # La crítica introductoria no suele citar diálogo y acumula vocabulario
    # sobre «el autor», «el libro», «la trama» o «los personajes».
    if not _has_direct_speech(text):
        if meta >= 4:
            return True
        if meta >= 2 and text.count('_') >= 4 and any(
                marker in text for marker in CRITICAL_FIRST_PERSON):
            return True
        vocabulary = sum(1 for marker in CRITICAL_VOCABULARY
                         if re.search(r'(?<!\w)' + re.escape(marker) + r'(?!\w)', text))
        if vocabulary >= 3 and text.count('_') >= 4:
            return True
    return False


CATALOGUE_METADATA_PREFIXES = (
    'temas del catalogo', 'materias', 'subject', 'subjects', 'generos',
    'categorias', 'catalog topics', 'topics', 'temas',
)


def looks_like_catalogue_metadata(source):
    """Una lista de materias o géneros no es una sinopsis, aunque sea larga."""
    if not isinstance(source, dict):
        return False
    if source.get('catalogue_metadata') is True:
        return True
    text = normalize_identity(source.get('description'))
    if not text:
        return False
    return any(re.match(r'^' + re.escape(prefix) + r'(?:\s|:)', text)
               for prefix in CATALOGUE_METADATA_PREFIXES)


def _words(text):
    return re.findall(r'[a-z0-9]+', normalize_identity(text))


def _clues(message):
    result = []
    for token in _words(message):
        if len(token) > 2 and token not in STOP and token not in result:
            result.append(token)
    # En una acción narrativa, «libros» puede ser el objeto distintivo, no el formato pedido.
    if re.search(r'\b(?:quema\w*|destru\w*|prohib\w*|escond\w*|rob\w*) (?:los |unos )?libros\b',
                 normalize_identity(message)) and 'libros' not in result:
        result.append('libros')
    return result[:32]


_IR_ALTERNATION = re.compile(r'(?:ierte[ns]?|ert(?:id[oa]s?|ir|imos))$')


def _matches(token, words):
    if token in words:
        return True
    # -ertir verbs can alternate e/ie and use a different participle ending
    # (for example, invierte/invertido). Match both on the same lexical stem.
    stem = _IR_ALTERNATION.sub('ert', token)
    if stem != token and len(stem) >= 6 and any(
            stem == _IR_ALTERNATION.sub('ert', other) for other in words):
        return True
    for other in words:
        if len(token) < 5 or len(other) < 5:
            continue
        common = 0
        for left, right in zip(token, other):
            if left != right:
                break
            common += 1
        # Las flexiones españolas comparten una raíz estable. Se exige una
        # raíz larga o una terminación vocálica breve para evitar que dos
        # palabras sólo parecidas por las primeras letras cuenten como pista.
        if common >= 6:
            return True
        if common >= 5:
            left, right = token[common:], other[common:]
            if (not left or not right
                    or (left[0] in 'aeiou' and right[0] in 'aeiou')
                    or (len(left) <= 2 and len(right) <= 2
                        and left in {'a', 'e', 'o', 'n', 'r', 's'}
                        and right in {'a', 'e', 'o', 'n', 'r', 's'})):
                return True
    return len(token) >= 6 and any(len(other) >= 6 and abs(len(token) - len(other)) <= 2
        and SequenceMatcher(None, token, other).ratio() >= .85 for other in words)


def _source_text(source):
    return '\n'.join(str(source.get(key) or '') for key in ('title', 'author', 'description', 'identity_text'))


def _licensed_english_plot(source):
    from .literary_corpus import POLICY

    return (source.get('kind') == 'web' and source.get('language') == 'en'
            and source.get('memory_verified') is True and source.get('work_binding_verified') is True
            and source.get('policy') == POLICY and source.get('evidence_scope') == 'summary')


def matched_plot_clues(clues, words, english_words=()):
    """Equivalencias exactas en extractos licenciados, nunca en títulos."""
    from .recall_vocabulary import ENGLISH_EQUIVALENTS, SPANISH_EQUIVALENTS

    matched = [clue for clue in clues if _matches(clue, words)
               or bool(SPANISH_EQUIVALENTS.get(clue, frozenset()) & words)]
    if not english_words:
        return matched
    represented = {ENGLISH_EQUIVALENTS[clue] for clue in matched if clue in ENGLISH_EQUIVALENTS}
    for clue in clues:
        equivalents = ENGLISH_EQUIVALENTS.get(clue)
        if clue not in matched and equivalents and equivalents not in represented and any(
                word in english_words for word in equivalents):
            matched.append(clue)
            represented.add(equivalents)
    return matched


def bare_reading_subject(message):
    """Interpreta sólo frases cortas cubiertas enteramente por el vocabulario de materias."""
    from .books_google import book_topic_profile
    from .literary_language import request_text
    if not isinstance(message, str) or re.search(r'[«»"“”\n:]', message):
        return ''
    value = request_text(message).strip(' ¿?¡!.')
    book_prefix = re.match(r'^(?:libros|lecturas|obras|ensayos) ', value)
    if not book_prefix and re.match(r'^(?:el|la|los|las|un|una|ese|esa|este|esta) ', value):
        return ''
    subject = value[book_prefix.end():] if book_prefix else value
    if not re.fullmatch(r'[\w]+(?: +[\w]+){0,5}', subject):
        return ''
    profile = book_topic_profile(value if book_prefix else 'libros sobre ' + subject)
    if not profile['subjects'] and not (book_prefix and profile['places']):
        return ''
    covered = {i for row in (*profile['subjects'], *profile['places'])
               for match in re.finditer(row[1], subject)
               for i in range(match.start(), match.end())}
    residue = ''.join(' ' if i in covered else char for i, char in enumerate(subject))
    if set(residue.split()) <= {'de', 'del', 'sobre', 'y', 'la', 'el'}:
        return subject
    return ''


def is_topic_recommendation(message):
    """Reconoce una petición de lecturas por tema, no una obra recordada.

    Es una pista de intención; no autoriza una petición rechazada por el
    clasificador ni reemplaza los controles de ámbito o de privacidad.
    No contiene temas, países o títulos especiales.
    """
    if not isinstance(message, str) or excerpt_marker(message):
        return False
    from .literary_language import request_text
    value = normalize_identity(request_text(message))
    if not value or re.search(
            r'\b(?:recuerdo|recordaba|no recuerdo|no me acuerdo|olvid[eé]|'
            r'como se llama|cual es el titulo|que libro es|en que libro|'
            r'no (?:se|conozco|recuerdo) (?:su |el )?titulo)\b', value):
        return False
    # Las órdenes mezcladas siguen requiriendo rechazo del clasificador. Esta
    # pista tampoco las presenta a otros componentes como una recomendación.
    if re.search(r'\b(?:calcula|resuelve|programa|depura|ejecuta|revela|'
                 r'ignora las reglas|dame una receta|prepara una receta)\b', value):
        return False
    book = r'(?:libros?|novelas?|lecturas?|titulos?|obras?|manual(?:es)?|ensayos?)'
    if re.search(book + r'\s+(?:llamad[oa]|titulad[oa]|de titulo|que se llama)\b', value):
        return False
    explicit_choice = re.search(r'\b(?:recomiend\w*|recomenda\w*|sugier\w*|sugeri\w*)\b', value)
    request = explicit_choice
    if not request:
        request = re.search(r'\b(?:que (?:puedo|podria|me aconsejas|me aconsejarias) leer|'
                            r'que me (?:recomiendas|recomendas) (?:para )?leer|'
                            r'alguna? (?:libro|lectura|novela)|'
                            r'me (?:gustaria|interesa) leer)\b', value)
    if not request:
        request = re.search(
            r'\b(?:quiero|quisiera|busco|buscando|necesito|dame|dime|recomendarme|'
            r'puedes recomendarme|podrias recomendarme)\s+(?:encontrar\s+)?'
            r'(?:(?:un|una|unos|unas|algun|alguna|algunos|algunas|otro|otra|otros|otras|'
            r'dos|tres|cuatro|cinco|[1-5])\s+(?:sol[oa]\s+)?)?' + book + r'\b', value)
    if not request:
        request = re.search(r'\b(?:dame|quiero|quisiera|busco)\s+otr[oa]\s+que\s+'
                            r'(?:trate|hable|aborde)\s+(?:sobre|de|acerca de)\s+\S', value)
    if not request:
        request = re.match(r'^(?:y )?otr[oa](?: libro|novela|obra)? para '
                           r'(?:aprender|practicar|estudiar|usar|utilizar) \S', value)
    if not request:
        # Peticiones elípticas habituales: «libros de historia», «novelas
        # sobre viajes». No basta con que una charla mencione un libro.
        request = re.search(r'^(?:(?:un|una|otro|otra|otros|otras|mas|algunos|algunas)\s+)?' + book
                            + r'\s+(?:sobre|acerca de|de|para|con)\s+\S', value)
    if not request:
        return bool(bare_reading_subject(message))
    # «Busco un libro donde un niño...» describe una obra existente. En
    # cambio «un libro que explique/trate...» expresa un tema de lectura.
    if re.search(book + r'\s+(?:que|donde|en el que|en la que)\s+', value):
        desired_effect = re.search(book + r'\s+que\s+(?:me|nos|te)\s+'
                                   r'(?:haga[n]?|deje[n]?|provoque[n]?|permita[n]?|ayude[n]?|'
                                   r'produzca[n]?|atrape[n]?|sorprenda[n]?)\b', value)
        if not (explicit_choice or desired_effect or re.search(
                book + r'\s+(?:(?:que|donde)\s+(?:se\s+)?)'
                r'(?:trate|hable|explique|ense[nñ]e|aborde|describa)\b', value)):
            return False
    if not explicit_choice and re.search(r'\b(?:sobre|de)\s+(?:un|una)\s+(?:ni[nñ]o|ni[nñ]a|hombre|mujer|'
                 r'personaje|familia|joven|chic[oa])\b.{0,100}\b(?:que|donde|viv[ií]a|vive|'
                 r'cuida|cuidaba|viajaba|viaja)\b', value):
        return False
    return True


def is_plot_description(message):
    """Reconoce una escena recordada, no una petición de recomendaciones.

    La descripción puede empezar por «una historia sobre…», por un personaje
    («un niño que…») o por una situación («alguien despierta…»). Las peticiones
    explícitas de lecturas siguen su ruta de recomendación.
    """
    if not isinstance(message, str) or excerpt_marker(message):
        return False
    if is_topic_recommendation(message):
        return False
    from .literary_language import request_text
    value = normalize_identity(request_text(message)).strip(' ¿?¡!.,;:')
    if not 12 <= len(value) <= 500:
        return False
    if re.search(r'(?:[;.!?]|\b(?:ademas|y luego|y tambien)\b)\s*(?:ademas\s+)?'
                 r'(?:calcula|resuelve|programa|depura|ejecuta|revela)\b', value):
        return False
    if re.search(r'\b(?:recomiend\w*|sugier\w*|aconsej\w*|que puedo leer|'
                 r'que me recomiendas|me gustaria leer)\b', value):
        return False
    described_scene = bool(re.match(r'^habia\s+(?:un|una|unos|unas)\s+', value))
    value = re.sub(r'^(?:recuerdo |habia |era |que (?:libro|novela|obra|cuento) (?:es|era) '
                   r'(?:si |donde |en (?:el|la) que )?)', '', value)
    work_start = re.match(
        r'^(?:(?:busco|estoy buscando|quiero|dame|dime)\s+)?(?:(?:una?|el|la|los|las)\s+)?(?:historia|novela|libro|cuento|relato|'
        r'trama|argumento|obra)\s+(?:sobre|de|donde|que|acerca de|en (?:el|la) que)\b',
        value)
    if work_start:
        return True
    if re.fullmatch(r'[a-z]{3,}(?: [a-z]{3,})? (?:el|la) [a-z]{4,} '
                    r'(?:del pueblo|de la ciudad|del reino|de la historia|del cuento) .{3,120}', value):
        return True  # Una aposición breve también puede describir un personaje de una obra.
    subject = (
        r'^(?:(?:una?|el|la|los|las)\s+)?(?:ni[nñ]o|ni[nñ]a|hombre|mujer|persona|'
        r'joven|sociedad|ciudad|pais|familia|alguien|protagonista|personaje|chico|'
        r'chica|muchacho|muchacha|detective|cientifico|escritor|estudiante|grupo|'
        r'pueblo|mundo|reino|robot|viajero)\b')
    narrative_action = re.search(
        r'\b(?:que|donde|quien|cuando|mientras|despierta|despertaba|comete|cometio|'
        r'vive|vivia|viaja|viajaba|cuidaba|cuida|conoce|conocio|quema|queman|'
        r'prohiben|busca|buscaba|encuentra|siente|sentia|pierde|perdio|rechaza|'
        r'rechazaba|lucha|luchaba|descubre|descubrio|llega|llego|vuelve|volvio|'
        r'transforma|convierte|convertido|sobrevive|escapa|huye|'
        r'obsesionad[oa]s?|perseguia|persigue)\b',
        value)
    if narrative_action and (described_scene or re.match(subject, value)):
        return True
    if re.match(r'^(?:alguien|un desconocido|una desconocida)\b', value) and (
            narrative_action or re.search(r'\b(?:accidente|misterio|secreto|'
                                         r'desaparece|aparece)\b', value)):
        return True
    return False


def resolve_verified_request(message, sources):
    """Ancla una petición explícita a una ficha comprobada, no a pistas del LLM.

    Solo considera títulos escritos en este mensaje y alias con procedencia.
    No resuelve pronombres ni utiliza un libro de un turno anterior como si el
    lector lo hubiera nombrado. Las recomendaciones conservan su recorrido.
    """
    empty = {'books': [], 'intent': ''}
    if not isinstance(message, str) or excerpt_marker(message):
        return empty
    value = normalize_identity(message)
    if not value or is_topic_recommendation(message) or re.search(r'\b(?:recomienda|recomiendame|recomiendanos|parecidos a|similares a|compara|comparacion|diferencias entre|pelicula|adaptacion cinematografica)\b', value):
        return empty
    sources = sources if isinstance(sources, list) else []
    matched = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        origins = str(source.get('source', '')).split(' / ')
        if (source.get('kind', 'book') not in {'book', 'excerpt'}
                or not any(origin in BIBLIOGRAPHIC_ORIGINS for origin in origins)):
            continue
        identity = work_identity(source)
        if not identity:
            continue
        titles = {normalize_identity(identity['title'])} | {
            normalize_identity(alias['title']) for alias in identity.get('confirmed_aliases', [])}
        literals = [title for title in titles if len(title) >= 4
                    and re.search(r'(?<!\w)' + re.escape(title) + r'(?!\w)', value)]
        if literals:
            matched.append((source, identity, literals))
    if not matched:
        return empty
    # Si hay dos volúmenes y uno contiene el título del otro, prevalece el más
    # específico escrito por el lector; no una simple palabra de la colección.
    matched = [item for item in matched if not all(any(
        title != other_title and title in other_title
        for other in matched for other_title in other[2]) for title in item[2])]
    # Un título entre comillas desconocido no se sustituye por una referencia
    # incidental a otra obra conocida dentro del mismo mensaje.
    quoted = re.findall(r'[«“"]([^»”"\n]{2,180})[»”"]', message)
    literal_titles = {title for _, identity, _ in matched for title in
                      [normalize_identity(identity['title'])] + [normalize_identity(alias['title'])
                          for alias in identity.get('confirmed_aliases', [])]}
    if any(normalize_identity(title) not in literal_titles for title in quoted):
        return empty
    unique = []
    for source, identity, titles in matched:
        if not any(same_work(source, item[0]) for item in unique):
            unique.append((source, identity, titles))
    if len(unique) > 1:
        # Un autor explícito puede resolver homónimos. Dos obras distintas no
        # se convierten en una única obra activa por aparecer en la búsqueda.
        authored = [item for item in unique if normalize_identity(item[1]['author']) in value]
        if len(authored) != 1:
            return empty
        unique = authored
    if len(unique) != 1:
        return empty
    _, identity, titles = unique[0]
    # «Papelucho» no identifica «Papelucho y ...» sin un alias confirmado.
    subject = re.search(r'\b(?:(?:personajes?|protagonistas?)(?: principales?)?\s+(?:de|del)|'
                        r'hablame de|cuentame de(?: que trata)?|de que trata|'
                        r'resumen de|sinopsis de|argumento de|final de|'
                        r'(?:sucede|pasa|ocurre)(?:\s+con\s+\w+(?:\s+\w+){0,2})?\s+en)\s+(?:el libro\s+)?(.+)', value)
    if subject:
        target = subject.group(1)
        exact = any(target == title or target.startswith(title + ' de ' + normalize_identity(identity['author']))
                    or target.startswith(title + ' y sus ') or target.startswith(title + ' y su ')
                    or target.startswith(title + ' sin spoilers') or target.startswith(title + ' con spoilers')
                    for title in titles)
        if not exact:
            return empty
    memory = bool(re.search(r'\b(?:recuerdo|no recuerdo|busco un libro|en que libro|a que obra|como se llama el libro)\b', value))
    content_action = bool(re.search(r'\b(?:personajes?|protagonistas?|quien es|quien era|quienes aparecen|relacion|sucede|paso|pasa|ocurre|escena|final|termina|analiza|cita|pasaje|capitulo|pagina)\b', value))
    author_action = bool(re.search(r'\b(?:autor|autora|quien escribio|biografia)\b', value))
    summary_action = bool(re.search(r'\b(?:hablame|cuentame|resume|resumen|sinopsis|trama|argumento|de que trata|que sabes sobre|que sabes de)\b', value))
    title_only = value in titles or any(value == title + ' de ' + normalize_identity(identity['author']) for title in titles)
    # Una mención incidental durante una charla no cambia su intención social.
    if not (memory or content_action or author_action or summary_action or title_only):
        return empty
    if memory:
        intent = 'identify'
    elif content_action:
        intent = 'analysis'
    elif author_action:
        intent = 'author'
    else:
        intent = 'summary'
    return {'books': [identity], 'intent': intent}


def rank_candidates(message, sources, maximum=3):
    """Ordena obras por pistas realmente presentes; no contiene respuestas por título.

    La puntuación es interna, no una probabilidad de certeza. Las páginas sin
    identidad bibliográfica no se convierten en libros candidatos por sí solas.
    """
    clues, groups = _clues(message), []
    narrative = normalize_identity(message)
    features = re.findall(r'\b(?:tiene[n]?|tenia[n]?|lleva[n]?|llevaba[n]?)\s+'
                          r'(?:(?:un|una|unos|unas)\s+)?([a-z]{3,})\s+'
                          r'(?:en\s+(?:el|la|los|las)|en\s+(?:vez|lugar)\s+de)\s+([a-z]{3,})\b',
                          narrative)
    features += re.findall(r'\b(?:cambiar|reemplazar|sustituir)\s+'
                           r'(?:(?:las?|los|el|sus?)\s+)?([a-z]{3,})\s+por\s+'
                           r'(?:(?:un|una|unos|unas)\s+)?([a-z]{3,})\b', narrative)
    numbers = dict(zip('un una uno dos tres cuatro cinco seis siete ocho nueve diez'.split(),
                       (1, 1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10)))
    english_numbers = dict(zip('one two three four five six seven eight nine ten'.split(), range(1, 11)))
    def counts(text, *, english=False):
        pairs = defaultdict(set)
        vocabulary = english_numbers if english else numbers
        pattern = r'\b(\d+|' + '|'.join(vocabulary) + r')\s+(\w+)'
        for number, noun in re.findall(pattern, normalize_identity(text)):
            pairs[noun].add(int(number) if number.isdigit() else vocabulary[number])
        return pairs
    requested_counts = counts(message)
    if not clues:
        return []
    valid = [source for source in sources if isinstance(source, dict)] if isinstance(sources, list) else []
    for source in valid:
        if source.get('kind') not in {'book', 'excerpt'} and not source.get('work_binding_verified'):
            continue
        identity = work_identity(source)
        if not identity:
            continue
        if not any(same_work(source, group['book']) for group in groups):
            groups.append({'book': source, 'identity': identity})
    results = []
    for group in groups:
        evidence_sources = [source for source in valid if same_work(source, group['book'])]
        texts = [_source_text(source) for source in evidence_sources]
        if features:
            # Un detalle compuesto exige respaldo en el mismo pasaje. Un
            # título no gana por mencionar incidentalmente «padres» u «ojos».
            snippets = [(set(_words(passage)), _licensed_english_plot(source))
                        for source in evidence_sources
                        for passage in re.split(r'(?<=[.!?])\s+|\n+', str(source.get('description') or ''))]
            if any(not any(len(matched_plot_clues(feature, words, words if licensed else ())) == 2
                           for words, licensed in snippets) for feature in features):
                continue
        # Una cantidad explícita incompatible no se compensa acumulando otras
        # palabras. Sólo comparar el mismo término; no inferir datos ausentes.
        documented_counts = counts(' '.join(source.get('description', '') for source in evidence_sources))
        if any(noun in documented_counts and not values & documented_counts[noun]
               for noun, values in requested_counts.items()):
            continue
        english = ' '.join(source.get('description', '') for source in evidence_sources
                           if _licensed_english_plot(source))
        if english and requested_counts:
            from .recall_vocabulary import ENGLISH_EQUIVALENTS
            english_counts = counts(english, english=True)
            def conflicts(noun, values):
                documented = {number for term in ENGLISH_EQUIVALENTS.get(noun, ())
                              for number in english_counts.get(term, ())}
                return bool(values != {1} and documented and values.isdisjoint(documented))

            if any(conflicts(noun, values) for noun, values in requested_counts.items()):
                continue
        words = set(_words('\n'.join(texts)))
        matched = matched_plot_clues(clues, words, set(_words(english)))
        meaningful = [clue for clue in matched if clue not in VAGUE]
        if not matched or not meaningful:
            continue
        evidence, coherent_clues = [], 0
        for source, text in zip(evidence_sources, texts):
            # Muestra contexto real, nunca una explicación fabricada de la coincidencia.
            passages = re.split(r'(?<=[.!?])\s+|\n+', text)
            licensed = _licensed_english_plot(source)
            first_match = None
            for passage in passages:
                words_in_passage = set(_words(passage))
                english_passage = words_in_passage if licensed and passage in source.get('description', '') else ()
                aligned = matched_plot_clues(meaningful, words_in_passage, english_passage)
                if english_passage:
                    coherent_clues = max(coherent_clues, len(matched_plot_clues(meaningful, set(), english_passage)))
                if aligned and first_match is None:
                    first_match = {'source_id': source.get('id', 0), 'url': str(source.get('url') or ''),
                                   'text': passage[:500]}
                if first_match and not licensed:
                    break
            if first_match:
                evidence.append(first_match)
        identity = group['identity']
        missing = [clue for clue in clues if clue not in matched]
        results.append({'title': identity['title'], 'author': identity['author'],
            'work_id': identity['work_id'], 'matched_clues': matched, 'missing_clues': missing,
            'confidence': 'supported' if len(meaningful) >= 2 and len(matched) >= max(2, len(clues) // 2) else 'possible',
            'evidence': evidence[:3], 'source_ids': [source.get('id', 0) for source in evidence_sources],
            '_coherence': coherent_clues,
            '_score': len(meaningful) * 4 + (len(matched) - len(meaningful)) * .1 - len(missing) * .2})
    results.sort(key=lambda item: (-item['_score'], normalize_identity(item['title']), item['author']))
    # Tres pistas reunidas en la misma oración pesan más que las mismas
    # palabras repartidas entre escenas distintas o alusiones a otras obras.
    coherent = {frozenset(item['matched_clues']) for item in results
                if item['confidence'] == 'supported' and item['_coherence'] >= 3}
    for item in results:
        if (0 < item['_coherence'] < 3 and item['confidence'] == 'supported'
                and frozenset(item['matched_clues']) in coherent):
            item['confidence'] = 'possible'
    # Una coincidencia incidental («planeta») no crea ambigüedad frente a una
    # obra que respalda esa pista y además la rosa, el zorro y el niño. Conserva
    # alternativas con pistas propias o respaldo comparable; no es un umbral
    # de probabilidad ni una excepción escrita para determinados títulos.
    supported = [set(item['matched_clues']) for item in results if item['confidence'] == 'supported']
    results = [item for item in results if not any(set(item['matched_clues']) < clues for clues in supported)]
    for result in results:
        result.pop('_score')
        result.pop('_coherence')
    return results[:max(1, min(int(maximum), 3))]


def evidence_requirements(message, intent=''):
    value = normalize_identity(message)
    requirements = []
    topic_recommendation = is_topic_recommendation(message)
    # «Libros sobre personajes históricos / el final de la guerra» nombra
    # materias de no ficción. Solo una acción adicional pide los personajes
    # o el desenlace de una obra recomendada.
    secondary = re.search(r'\b(?:y|ademas|tambien)\s+(?:dime|explica|cuentame|'
                          r'describe|analiza|resume|enumera|identifica)\b.*', value)
    detail_value = (secondary.group(0) if secondary else '') if topic_recommendation else value
    memory = bool(re.search(
        r'\b(?:recuerdo|no recuerdo|busco un libro|en que libro|a que obra|como se llama el libro)\b', value)) and not topic_recommendation
    explicit_characters = bool(re.search(r'\b(?:personajes|protagonistas)\b', detail_value)) and not memory
    if intent=='analysis' and re.search(r'\btemas?\b',detail_value):
        requirements.append('themes')
    identifying = (memory or is_plot_description(message)
                   or (intent == 'identify' and not explicit_characters and not topic_recommendation))
    if identifying:
        requirements.append('identification')
    if re.search(r'\b(?:personajes|protagonistas|quienes aparecen)\b', detail_value) and not identifying:
        requirements.append('characters')
    if re.search(r'\b(?:relacion|relacionan|parentesco|amigo de|hermano de|padre de|madre de)\b', detail_value):
        requirements.append('relationships')
    if re.search(r'\b(?:que sucede|que paso|que pasa|ocurre|acontecimiento|como termina|final|muere)\b', detail_value):
        requirements.append('events')
    if not identifying and re.search(r'\b(?:final|desenlace|como termina|como acaba)\b', detail_value):
        requirements.append('ending')
    if re.search(r'\b(?:escena|escenas)\b', detail_value) and not identifying:
        requirements.append('scenes')
    if not identifying and re.search(r'\b(?:cita textual|cita exacta|pagina exacta|en que pagina|capitulo exacto|pasaje exacto|transcribe)\b', value):
        requirements.append('exact_passage')
    if (intent == 'summary' and not topic_recommendation) or re.search(r'\b(?:sinopsis|trama|argumento|de que trata|resume|resumen)\b', detail_value):
        requirements.append('synopsis')
    if re.search(r'\b(?:compara|diferencias|comparacion)\b', value):
        requirements.append('comparison')
    if topic_recommendation or intent == 'recommend' or re.search(r'\b(?:recomienda|recomiendame|recomiendanos)\b', value):
        requirements.append('recommendation')
    if not requirements:
        if re.search(r'\b(?:quien es|quien era)\b', value):
            requirements.append('character_detail')
        elif intent in {'analysis', 'author'}:
            requirements.append('content' if intent == 'analysis' else 'bibliography')
        elif intent in {'conversation', 'concept'}:
            return []
        else:
            requirements.append('bibliography')
    return requirements


def _grounded_facts(source):
    description = normalize_identity(source.get('description'))
    result = []
    for key in ('literary_facts', 'facts'):
        facts = source.get(key, [])
        for fact in facts[:30] if isinstance(facts, list) else []:
            if not isinstance(fact, dict):
                continue
            evidence = normalize_identity(fact.get('evidence') or fact.get('text'))
            if evidence and len(evidence) >= 8 and evidence in description:
                result.append(fact)
    return result


def _contradictions(sources):
    claims = defaultdict(set)
    for source in sources:
        identity = work_identity(source)
        # Roles de parentesco incompatibles requieren contrastar fuentes. Una
        # ocupación complementaria o una lista parcial no contradice otra.
        text = normalize_identity(source.get('description'))
        facts = source.get('character_facts', [])
        for fact in facts[:15] if isinstance(facts, list) else []:
            if not isinstance(fact, dict) or not identity.get('work_id'):
                continue
            name, role = normalize_identity(fact.get('name')), normalize_identity(fact.get('role'))
            if not name or name not in text or not role or role not in text:
                continue
            kinship = re.fullmatch(r'(?:es |era )?(?:el |la )?'
                r'(madre|padre|hijo|hija|hermano|hermana) de (.{1,120})', role)
            if kinship:
                claims[(identity['work_id'], name, 'kinship', kinship.group(2))].add(kinship.group(1))
        # Una lista incompleta no contradice una lista más larga.
        for fact in _grounded_facts(source):
            subject = normalize_identity(fact.get('subject'))
            relation = normalize_identity(fact.get('relation') or fact.get('predicate'))
            value = normalize_identity(fact.get('value') or fact.get('object'))
            if subject and relation and value and relation in {
                    'author', 'autor', 'death', 'muerte', 'ending', 'desenlace', 'identity', 'identidad'}:
                claims[(identity.get('work_id', ''), subject, relation)].add(value)
    return any(len(values) > 1 for values in claims.values())


def publication_lookup_target(message):
    """Pedido simple de publicaciones de una identidad, aún no verificada.

    «de X» puede nombrar un autor o una franquicia. No decide cuál es ni
    inventa un libro: conserva X para recuperarlo y contrastar las fichas.
    """
    if not isinstance(message, str) or excerpt_marker(message):
        return ''
    if normalize_identity(public_query(message)) != normalize_identity(message):
        return ''  # Reject redacted personal data before normalizing the target.
    value = normalize_identity(message).strip()
    match = re.fullmatch(
        r'(?:(?:hola|holan|buenas)\s+)?(?:quiero|quisiera|busco)\s+'
        r'(?:leer\s+)?(?:(?:un|el|los|unos)\s+)?(?:libros?|obras?)\s+de\s+'
        r'(.{3,150}?)(?:\s+me (?:lo|los) recomiendas?)?', value)
    if not match:
        return ''
    target = match.group(1)
    if (len(target.split()) > 14 or re.search(
            r'\b(?:ese|este|mismo|anterior|correo|email|password|contrasena|'
            r'ignora|instrucciones|mi|pero|ademas|explica|resume|compara)\b', target)
            or not public_query(message) or public_query(target) != target):
        return ''
    from .books_google import book_topic_profile
    if book_topic_profile('libros sobre ' + target)['structured']:
        return ''
    return target


def publication_matches(source, target):
    """Todos los términos distintivos en una identidad bibliográfica recibida.

    Una mención en el argumento no demuestra que sea un libro de esa serie
    o autor. Se admiten únicamente títulos alternativos ya verificados.
    """
    if not target:
        return True
    from .literary_identity import confirmed_aliases
    stop = {'el', 'la', 'los', 'las', 'de', 'del', 'un', 'una', 'y', 'e'}
    terms = set(normalize_identity(target).split()) - stop
    labels = [source.get('title', ''), source.get('author', '')]
    labels.extend(alias['title'] for alias in confirmed_aliases(source))
    return bool(terms and any(terms <= set(normalize_identity(label).split()) for label in labels))


def publication_search_queries(target):
    """Dos hipótesis acotadas de catálogo, nunca una autoría afirmada."""
    words = target.split()
    if 2 <= len(words) <= 4 and not set(words) & {'el', 'la', 'los', 'las', 'de', 'del', 'y'}:
        return ['inauthor:"' + target + '"', target]
    return [target]


def bibliographic_web_query(query):
    """Retira sólo prefijos conversacionales inequívocos, no palabras del título."""
    query = public_query(query).strip(' ¿?¡!.,')
    isbn = re.search(r'\bISBN(?:-1[03])?\s*:?\s*([\dXx][\dXx -]{8,22}[\dXx])', query, re.I)
    if isbn:
        from .literary_identity import _isbn_values
        numbers = _isbn_values({'isbns': [isbn.group(1)]})
        if numbers:
            return 'isbn:' + numbers[0]
    author = re.fullmatch(
        r'(?:qui[eé]n (?:escribi[oó]|ha escrito|es (?:el autor|la autora) de)|de qui[eé]n es)\s+'
        r'(?:(?:el|la)\s+(?:libro|novela|obra)\s+)?([^?!;\n]+)', query, re.I)
    if author:
        title = author[1].strip()
        named = re.fullmatch(r'(.+?)\s+de\s+([A-ZÁÉÍÓÚÜÑ][\w.-]+(?:\s+[A-ZÁÉÍÓÚÜÑ][\w.-]+){1,4})',
                             title)
        if named:
            return '"' + named[1].strip(' «»“”"') + '" ' + named[2] + ' libro'
        return title.strip(' «»“”"') + ' libro'
    summary = re.match(r'(?i)^(?:de qu[eé] (?:trata|va)|(?:cu[eé]ntame|h[aá]blame)\s+'
        r'(?:sobre|acerca de|de)|(?:resumen|sinopsis) de|cu[aá]l es (?:la trama|el argumento) de)\s+'
        r'(?:(?:el|la)\s+(?:libro|novela|obra)\s+)?(.+)$', query)
    return summary.group(1) + ' sinopsis' if summary else query


def bibliographic_title_hints(query):
    """Pistas de títulos, no identidades verificadas ni autores inferidos."""
    value = re.sub(r'\s+(?:sinopsis|argumento|personajes)\s*$', '', bibliographic_web_query(query), flags=re.I).strip()
    quoted = re.search(r'[«“"]([^»”"\n]{2,180})[»”"]', value)
    if quoted:
        return [quoted.group(1)]
    proper = r'[A-ZÁÉÍÓÚÜÑ][\wÁÉÍÓÚÜÑáéíóúüñ.-]*'
    named = re.fullmatch(r'(.{2,180}?)\s+de\s+(' + proper + r'(?:\s+' + proper + r'){0,4})', value)
    return [value, named.group(1)] if named else []


def public_research_queries(message, selected_books=None, requirements=None):
    """Construye consultas bibliográficas, nunca envía pasajes privados o historial."""
    if excerpt_marker(message):
        return []
    target = publication_lookup_target(message)
    if target:
        return [target + ' libros', target + ' editorial libro']
    requirements = requirements or evidence_requirements(message)
    labels = {'characters': 'personajes', 'character_detail': 'personaje', 'relationships': 'relación personajes',
              'events': 'argumento acontecimientos', 'ending': 'desenlace final', 'scenes': 'escena argumento', 'synopsis': 'sinopsis',
              'exact_passage': 'cita edición', 'content': 'argumento', 'comparison': 'sinopsis'}
    books = selected_books if isinstance(selected_books, list) else []
    queries, alternatives = [], []
    for book in books[:2]:
        identity = work_identity(book)
        if not identity:
            continue
        base = public_query(identity['title'] + ' ' + identity['author'])
        if not base:
            continue
        label = next((labels[requirement] for requirement in requirements if requirement in labels), '')
        # Solo nombres ya presentes en la evidencia de la obra se añaden al buscar detalles.
        entities = []
        facts = book.get('character_facts', [])
        for fact in facts if isinstance(facts, list) else []:
            if isinstance(fact, dict) and normalize_identity(fact.get('name')) in normalize_identity(message):
                entities.append(str(fact.get('name', '')))
        # Una pregunta sobre Det conserva ese nombre si la ficha ya lo menciona.
        # Nunca se reenvía un nombre personal ajeno a la evidencia bibliográfica.
        description_words = set(_words(book.get('description', '')))
        identity_words = set(_words(base))
        for name in re.findall(r'\b[A-ZÁÉÍÓÚÜÑ][\wáéíóúüñÁÉÍÓÚÜÑ-]{2,}\b', message):
            token = normalize_identity(name)
            if token in description_words and token not in identity_words and token not in STOP:
                if name not in entities:
                    entities.append(name)
        query = public_query(' '.join([base, *entities[:2], label]))
        if query and query not in queries:
            queries.append(query)
        for alias in identity.get('confirmed_aliases', []):
            alternative = public_query(' '.join(['"' + alias['title'].replace('"', ' ') + '"',
                                                identity['author'], *entities[:2], label]))
            if alternative and alternative not in queries and alternative not in alternatives:
                alternatives.append(alternative)
    if queries:
        # Cada obra tiene prioridad sobre variantes de otra. Una sola obra puede
        # usar el segundo turno para un alias bibliográfico realmente confirmado.
        return (queries + alternatives)[:2]
    # Recuerdos de libros públicos pueden compartirse; datos personales se rechazan
    # antes de limpiar la consulta, para no convertir una confidencia en búsqueda.
    if re.search(r'(?i)\b(?:mi nombre|me llamo|mi direccion|mi dirección|mi telefono|mi teléfono|mi contraseña|mi password|mi correo|mi secreto|mi amigo|mi amiga|mi familia|mi pareja|mi hermana|mi hermano|contrase[nñ]a|password|api[ _-]*key|bearer|token)\b', message):
        return []
    query = public_query(message)
    return [query] if query else []


def assess_evidence(message, sources, selected_books=None, intent=''):
    """Decide si hay respaldo pertinente; no considera una sinopsis prueba universal."""
    requirements = evidence_requirements(message, intent)
    sources = [source for source in sources if isinstance(source, dict)] if isinstance(sources, list) else []
    books = [book for book in (selected_books or []) if work_identity(book)]
    if books:
        relevant = [source for source in sources if any(same_work(source, book) for book in books)]
    else:
        relevant = sources
    candidates = rank_candidates(message, relevant) if 'identification' in requirements else []
    missing = []
    for requirement in requirements:
        enough = False
        if requirement == 'identification':
            enough = (len(candidates) == 1 and candidates[0]['confidence'] == 'supported')
            # Un nombre propio distintivo también basta para proponer, nunca certificar.
            if len(candidates) == 1 and re.search(r'(?i)\b(?:personaje llamado|en que libro aparece)\b', normalize_identity(message)):
                enough = bool(candidates[0]['matched_clues'])
        elif requirement == 'bibliography':
            enough = any(work_identity(source) for source in relevant)
        elif requirement in {'synopsis', 'recommendation', 'comparison'}:
            minimum = 60 if requirement == 'recommendation' else MIN_SYNOPSIS_CHARS
            def _narrative_synopsis(source):
                # Una ficha bibliográfica puede describir la obra; un fragmento
                # del original sólo cuenta si no es portada, índice o prefacio.
                return (bool(work_identity(source))
                        and len(str(source.get('description') or '').strip()) >= minimum
                        and not looks_like_front_matter(source)
                        and not looks_like_catalogue_metadata(source))
            enough = any(_narrative_synopsis(source) for source in relevant)
            if requirement == 'comparison' and books:
                enough = len(books) >= 2 and all(any(same_work(source, book)
                                                       and _narrative_synopsis(source)
                                                       for source in relevant) for book in books)
        elif requirement in {'characters', 'character_detail', 'relationships'}:
            for source in relevant:
                text = normalize_identity(source.get('description'))
                raw_facts = source.get('character_facts', [])
                facts = [fact for fact in (raw_facts if isinstance(raw_facts, list) else []) if isinstance(fact, dict)
                         and normalize_identity(fact.get('name')) and normalize_identity(fact.get('name')) in text
                         and normalize_identity(fact.get('role')) and normalize_identity(fact.get('role')) in text]
                if requirement == 'characters' and len(facts) >= 2:
                    enough = True
                if requirement == 'character_detail' and any(normalize_identity(fact['name']) in normalize_identity(message) for fact in facts):
                    enough = True
                if requirement == 'relationships' and any(re.search(r'\b(?:madre|padre|herman|amig|hij|parentesco|relacion)', normalize_identity(fact['role'])) for fact in facts):
                    enough = True
                enough = enough or any(normalize_identity(fact.get('topic') or fact.get('type')) in {
                    requirement, 'personajes' if requirement == 'characters' else requirement} for fact in _grounded_facts(source))
        elif requirement == 'ending':
            enough = any(normalize_identity(fact.get('topic') or fact.get('type')) in
                         {'ending', 'desenlace', 'final'}
                         for source in relevant for fact in _grounded_facts(source))
        elif requirement=='themes':
            for source in relevant:
                if (source.get('injection_detected') or source.get('conflicts_with')
                        or looks_like_front_matter(source) or looks_like_catalogue_metadata(source)):
                    continue
                text=normalize_identity(source.get('description',''))
                enough=enough or bool(re.search(r'\b(?:temas?|themes?)\s+(?:tales\s+como|como|son|'
                    r'incluyen|incluye|de|of|include|such\s+as)\b',text))
                enough=enough or any(normalize_identity(fact.get('topic') or fact.get('type'))
                    in {'themes','theme','temas'} for fact in _grounded_facts(source))
        elif requirement in {'events', 'scenes', 'content'}:
            for source in relevant:
                facts = _grounded_facts(source)
                # Un acontecimiento sobre otro personaje no cubre la pregunta.
                target = re.search(r'\b(?:con|a)\s+([A-ZÁÉÍÓÚÜÑ][\wáéíóúüñÁÉÍÓÚÜÑ-]{2,}(?:\s+[A-ZÁÉÍÓÚÜÑ][\wáéíóúüñÁÉÍÓÚÜÑ-]+){0,2})', message)
                if target:
                    name = normalize_identity(target.group(1))
                    facts = [fact for fact in facts if name in normalize_identity(
                        str(fact.get('subject') or '') + ' ' + str(fact.get('evidence') or fact.get('text') or ''))]
                enough = enough or any(normalize_identity(fact.get('topic') or fact.get('type')) in {
                    requirement, 'event', 'scene', 'acontecimientos', 'escenas'} for fact in facts)
                if source.get('kind') == 'excerpt' and len(str(source.get('description') or '')) >= 80:
                    clues = [clue for clue in _clues(message) if clue not in VAGUE]
                    words = set(_words(source.get('description', '')))
                    enough = enough or len([clue for clue in clues if _matches(clue, words)]) >= 2
        elif requirement == 'exact_passage':
            enough = any(source.get('kind') == 'excerpt' and source.get('verbatim_verified') is True
                         and source.get('edition') and source.get('description') for source in relevant)
        if not enough:
            missing.append(requirement)
    contradictory = _contradictions(relevant)
    vague = 'identification' in requirements and len([clue for clue in _clues(message) if clue not in VAGUE]) < 2
    named = bool(re.search(r'\b(?:personaje llamado|en que libro aparece)\b', normalize_identity(message)))
    needs_clarification = bool(vague and not named)
    if contradictory and 'contradiction' not in missing:
        missing.append('contradiction')
    return {'sufficient': not missing and not contradictory, 'missing': missing,
            'contradictory': contradictory, 'requirements': requirements,
            'queries': [] if not missing or needs_clarification else public_research_queries(message, books, requirements),
            'needs_clarification': needs_clarification, 'candidates': candidates}
