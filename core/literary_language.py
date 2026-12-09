"""Normalización de peticiones, no de títulos ni de evidencia del lector.

Solo corrige formas frecuentes de las órdenes. El mensaje original siempre se
conserva para la generación, la auditoría y la memoria; no se corrigen pasajes.
"""
import re
import unicodedata


_TOPIC_TRANSITION = re.compile(
    r'^\s*(?:ya\s*,\s*)?(?:cambiemos(?: de tema)?|cambiando de tema|otro tema|'
    r'(?:ahora[ ,]+)?otra cosa|por cierto|una pregunta distinta)\s*[.!,:;]\s*(?=[¿¡]?\S)',
    re.I)


def without_topic_transition(message):
    return _TOPIC_TRANSITION.sub('', message, count=1)


def _correct_topic_word(match):
    from rapidfuzz.distance import DamerauLevenshtein
    from .literary_genres import TAXONOMY

    word = match[2]
    aliases = {name for row in TAXONOMY.values() for name in row['aliases']
               if name.isalpha() and len(name) >= 7}
    near = {name for name in aliases if abs(len(name)-len(word)) <= 1
            and DamerauLevenshtein.distance(word, name, score_cutoff=1) <= 1}
    return match[1] + (next(iter(near)) if len(near) == 1 else word)


def request_text(message):
    value = ''.join(char for char in unicodedata.normalize('NFKD', str(message or ''))
                    if not unicodedata.combining(char)).casefold()
    # Un cambio de tema no forma parte de la pregunta ni del título que sigue.
    value = without_topic_transition(value)
    value = re.sub(r'^\s*(?:ya[ ,]+)?cambiando de tema[\s,:;]+(?=\S)', '', value)
    value = re.sub(r'^\s*olvida (?:la|esa) recomendacion[.!,:;]\s*(?:si )?'
                   r'(?:me acuerdo de|recuerdo)\s+', 'recuerdo ', value)
    value = re.sub(r'^(\s*[\u00bf\u00a1]?)me acuerdo de\s+', r'\1recuerdo ', value)
    value = re.sub(r'^(\s*[¿¡]?)me suena (?:que (?:habia|era) )?'
                   r'(?=(?:un|una) (?:nino|nina|chico|chica|mujer|hombre|persona|personaje|'
                   r'joven|familia|detective|protagonista) que\b)', r'\1recuerdo ', value)
    value = re.sub(r'^\s*(?:me interesa|estoy leyendo|me recomendaron|vi una resena de|'
                   r'estoy pensando en leer)\b[^!?;]{2,250}?[.!]\s*'
                   r'(?=¿?(?:quien (?:escribio|ha escrito|es el autor|es la autora)|de quien es)\b)', '', value)
    # No reinterpretar palabras dentro de un título o texto proporcionado.
    if re.search(r'[«»“”"\n]', value):
        return value
    value = re.sub(r'^\s*[¡¿]*(?:(?:oe|oye+|holi|wena|ya po|bueno po)[,!. ]+)+', '', value)
    value = re.sub(r'^([¿¡ ]*)(?:kien|qien|kiene?s)\b', r'\1quien', value)
    value = re.sub(r'^([¿¡ ]*quien)\s+(?:escrivio|eskribio|hizo(?: el libro)?)\b', r'\1 escribio', value)
    value = re.sub(r'^([¿¡ ]*quien es (?:el autor|la autora))\s+d\s+', r'\1 de ', value)
    value = re.sub(r'^([¿¡ ]*(?:y\s+)?de)\s+q\s+(trata|va)\b', r'\1 que \2', value)
    value = re.sub(r'^(?:naa+|naah)\s+(es[eo] no era)\b', r'no, \1', value)
    value = re.sub(r'^(?:(?:pero )?(?:el|la) (?:primer[oa]?|segund[oa]|tercer[oa])(?: libro)?) q (?:me )?dijiste[?.!]*$',
                   lambda match: re.sub(r'^pero\s+', '', match[0]).replace(' q ', ' que '), value)
    value = re.sub(r'^(?:cachai|cachay)\s+(?=alg[uú]n(?:a)? (?:libro|novela)\b)', 'recomiendame ', value)
    if re.match(r'^(?:recomiendame|dime|dame|algo parecido|no,)\b', value):
        value = re.sub(r'\s+po([?.!]*)$', r'\1', value)
    value = re.sub(r'^\s*[¡¿]*(?:hola|holaa|buenas|buenos dias|buenas tardes|buenas noches|oye|hey)'
                   r'\b[\s,!.:;]*(?:litmate[\s,!.:;]*)?', '', value)
    value = re.sub(r'\b(?:recomendame|recomiendame|recomiendeme|recomiendanos|'
                   r'recomiendemen|recomiendaman|recomiedame|recominedame)\b', 'recomiendame', value)
    value = re.sub(r'\b(?:porfa|porfis|porfavor)\b', 'por favor', value)
    value = re.sub(r'\bsin (?:spoilear|spoilearme)(?=[.!? ]*$)', 'sin spoilers', value)
    value = re.sub(r'^([¿¡ ]*)q\s+(?=(?:es|(?:libro|novela|obra|cuento) es)\b)', r'\1que ', value)
    value = re.sub(r'\b(?:pkt|packet|paket)\s+(?:tracer|traiser)\b', 'packet tracer', value)
    value = re.sub(r'\b(terror|horror|suspenso|thriller)\s+sico(logic[oa]s?)\b', r'\1 psico\2', value)
    value = re.sub(r'\b(libros?|otr[oa](?: libro| novela| obra)?)\s+(?:pa|pra)\s+'
                   r'(?=aprender\b|practicar\b|estudiar\b|usar\b)', r'\1 para ', value)
    if 'packet tracer' in value:
        value = re.sub(r'\b(?:pa|pra)\s+(?=aprender\b|practicar\b|q(?:ue)? sirve\b)', 'para ', value)
        value = re.sub(r'\bpara q sirve\b', 'para que sirve', value)
    value = re.sub(r'^(\s*(?:recomiendame\s+|dame\s+|busco\s+|quiero\s+)?'
                   r'(?:unos?\s+|unas?\s+)?(?:libros?|manuales?|guias?|lecturas?|novelas?)\s+'
                   r'(?:de|sobre|para aprender)\s+)([a-z]{7,})\b', _correct_topic_word, value)
    return re.sub(r'\s+', ' ', value).strip()


def response_language(message):
    """Idioma de la respuesta, distinto del idioma de la edición solicitada."""
    value = request_text(re.sub(r'«[^»]*»|“[^”]*”|"[^"\n]*"', ' ', str(message or '')))
    names = {'es': 'espanol|castellano|spanish', 'en': 'ingles|english',
             'fr': 'frances|french', 'pt': 'portugues|portuguese',
             'de': 'aleman|german', 'it': 'italiano|italian'}
    for code, variants in names.items():
        if re.fullmatch(r'(?:en|in)\s+(?:' + variants + r')(?:,? por favor| please)?[.!?]*', value):
            return code
        if re.search(r'\b(?:responde(?:me)?|contesta(?:me)?|explica(?:melo|me)?|'
                     r'escribe|habla(?:me)?|answer|reply|respond|write)\s+'
                     r'(?:(?:por favor|please)\s+)?(?:en|in)\s+(?:' + variants + r')\b', value):
            return code
    return 'es'


def narrative_language(text):
    """Detección conservadora sin dependencias; no usa el idioma de la edición.

    No considera URLs, títulos en negrita ni citas literales como prosa a
    traducir. Un idioma desconocido nunca se certifica como español.
    """
    value = re.sub(r'https?://\S+|\*\*[^*]+\*\*|«[^»]*»|“[^”]*”|"[^"\n]*"', ' ', str(text))
    value = request_text(value)
    words = re.findall(r'[^\W\d_]+', value)
    vocab = {
        'es': 'el la los las de del al un una unos unas es son que para por sobre historia obra sus su se trata cuenta joven con entre quien este esta autor personajes te tu tus mi mis como puedo podemos conversar quieres gustaria dia mas libro libros novela narra escrito escrita relata sigue presenta describe aborda explora estudia mundo tambien aunque pero porque cuando donde sin hasta desde fueron fue habia yo me nos lo le les',
        'en': 'the a an of and in is are this that with from for to his her their its tells story history introduction early novel follows young book explores medieval',
        'fr': 'le les du des une est sont dans avec pour ses son histoire roman raconte',
        'pt': 'os uma são não dos das pelo pela história livro conta seus',
        'de': 'der die das ein eine und ist sind mit von für geschichte buch',
        'it': 'il gli della delle uno sono nella con storia libro racconta',
    }
    markers = {code: set(request_text(terms).split()) for code, terms in vocab.items()}
    scores = {code: sum(word in terms for word in words) for code, terms in markers.items()}
    best = max(scores, key=scores.get)
    if scores[best] >= 2:
        return best
    if re.search(r'[\u3040-\u30ff\u3400-\u9fff\u0400-\u04ff]', value):
        return 'unknown'
    # Sin señales suficientes no reinterpretar nombres ni frases españolas
    # breves como prosa extranjera (y no abrir inferencias innecesarias).
    return ''
