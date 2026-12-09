"""Equivalencias léxicas acotadas para buscar en el corpus narrativo en inglés."""

_GROUPS = (
    ('animales animal', 'animal animals'),
    ('bengala', 'bengal'),
    ('bebe bebes guagua guaguas', 'baby babies infant infants'),
    ('bote botes lancha lanchas', 'boat boats'),
    ('boton botones', 'button buttons'),
    ('canon canones', 'cannon cannons'),
    ('catacumba catacumbas', 'catacomb catacombs'),
    ('cifra cifrado cifrada criptograma', 'cipher ciphers cryptogram cryptograms'),
    ('cirujano cirujana', 'surgeon surgeons'),
    ('dorado dorada', 'gold golden'),
    ('enterrado enterrada', 'buried'),
    ('armario ropero', 'wardrobe closet cupboard'),
    ('ballena ballenas', 'whale whales'),
    ('cicatriz marca', 'scar'),
    ('colegio escuela academia', 'school academy'),
    ('frente', 'forehead brow'),
    ('insecto insectos', 'insect insects vermin bug'),
    ('magia mago maga hechizos', 'magic magical wizard witch spells'),
    ('quema queman quemaban', 'burn burning burned burnt'),
    ('rayo relampago', 'lightning bolt'),
    ('escarabajo escarabajos', 'beetle beetles scarab scarabs'),
    ('fantasma fantasmas espectro espectros', 'ghost ghosts apparition apparitions'),
    ('faro faros', 'lighthouse lighthouses'),
    ('farero farera', 'keeper lightkeeper'),
    ('humanos humanas', 'human humans'),
    ('institutriz institutrices', 'governess governesses'),
    ('isla islas', 'island islands'),
    ('luna', 'moon'),
    ('mansion mansiones', 'mansion mansions manor manors'),
    ('monasterio monasterios abadia abadias convento conventos', 'monastery monasteries abbey abbeys convent convents'),
    ('asesinato asesinatos crimen crimenes', 'murder murders murdered killings'),
    ('prohibido prohibidos prohibida prohibidas', 'forbidden prohibited banned'),
    ('biblioteca bibliotecas', 'library libraries'),
    ('aprendiz novicio novicios discipulo discipulos', 'apprentice apprentices novice novices disciple disciples'),
    ('mensaje mensajes', 'message messages'),
    ('naufrago naufraga naufragos naufragio', 'castaway castaways shipwreck shipwrecked'),
    ('nino nina ninos ninas', 'child children'),
    ('oceano oceanos', 'ocean oceans'),
    ('ojo ojos', 'eye eyes'),
    ('proyectil proyectiles', 'projectile projectiles'),
    ('retrato retratos', 'portrait portraits painting'),
    ('rima rimas', 'rhyme rhymes'),
    ('salvavidas', 'lifeboat lifeboats'),
    ('tesoro tesoros', 'treasure treasures'),
    ('tigre tigres', 'tiger tigers'),
    ('vino vinos', 'wine wines'),
    ('envejece envejecia envejecido envejecimiento envejecer', 'ages aged ageing aging grow old older'),
)

ENGLISH_EQUIVALENTS = {
    word: tuple(english.split())
    for spanish, english in _GROUPS
    for word in spanish.split()
}

_SPANISH_GROUPS = ('cabro chico chamaco muchacho nino', 'cabrita chica muchacha nina',
                   'escuela colegio academia', 'magia poderes hechizos hechiceria',
                   'armario ropero', 'relampago rayo', 'insecto bicho',
                   'bebe guagua lactante', 'cicatriz marca',
                   'criatura monstruo', 'crea creado crear da vida', 'convento monasterio abadia',
                   'quema queman quemaban destruyen destruir incineran',
                   'cientifico investigador ciencias', 'muertes crimenes asesinatos',
                   'aprendiz alumno pupilo discipulo novicio')
SPANISH_EQUIVALENTS = {word: frozenset(group.split()) for group in _SPANISH_GROUPS for word in group.split()}


GENERAL_PLOT_CONCEPTS = frozenset('animal animales humano humana humanos humanas isla islas'.split())


def query_terms(clues):
    """Exige dos conceptos distintos antes de ampliar la consulta léxica."""
    groups = dict.fromkeys(ENGLISH_EQUIVALENTS[clue] for clue in clues if clue in ENGLISH_EQUIVALENTS)
    return tuple(dict.fromkeys(term for group in groups for term in group)) if len(groups) >= 2 else ()
