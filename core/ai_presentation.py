"""Tarjetas del chat construidas con fichas, nunca con HTML o enlaces del modelo."""
import re
from urllib.parse import urlencode, urlsplit
from .literary_ai import clean_text, normalized, safe_source_url
from .books_google import readable_synopsis

GOOGLE_HOSTS = {'books.google.com', 'books.google.cl', 'books.google.es', 'play.google.com',
                'books.google.com.ar', 'books.google.com.mx', 'books.google.co.uk'}
COVER_HOSTS = GOOGLE_HOSTS | {'books.googleusercontent.com', 'covers.openlibrary.org'}
PUBLISHER_COVER_PREFIX = {
    'anayamultimedia.es': '/imagenes/libros/',
    'www.akal.com': '/media/akal/images/thumbs/',
    'www.penguinlibros.com': ('/cl/', '/mx/', '/es/'),
    'proassetspdlcom.cdnstatics2.com': '/usuaris/libros/thumbs/',
}


def allowed_url(value, hosts):
    url = safe_source_url(value)
    return url if url and urlsplit(url).hostname.lower() in hosts else ''


def cover_url(value):
    url = safe_source_url(value)
    if not url:
        return ''
    if publisher_cover_url(url):
        return url
    host = urlsplit(url).hostname.lower()
    return url if host in COVER_HOSTS or host.endswith('.googleusercontent.com') else ''


def publisher_cover_url(value):
    url = safe_source_url(value)
    if not url:
        return ''
    parts = urlsplit(url)
    prefix = PUBLISHER_COVER_PREFIX.get(parts.hostname)
    if prefix and parts.path.startswith(prefix) and parts.path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
        return url
    return ''


def edition_cover(source):
    from .literary_identity import _isbn_values

    verified = _isbn_values(source)
    isbn13 = {isbn for isbn in verified if len(isbn) == 13}
    identifiers = isbn13 or verified
    if len(identifiers) != 1:
        return ''
    return 'https://covers.openlibrary.org/b/isbn/' + next(iter(identifiers)) + '-M.jpg?default=false'


def build_book_cards(result):
    """Conserva orden de respuesta y exige la misma identidad que en la fuente."""
    if result.status != 'answered' or result.intent in {'conversation', 'greeting'}:
        return []
    presentation = result.diagnostics.get('language_presentation', {})
    localized = {(card.get('id'), card.get('title'), card.get('author')): card.get('synopsis', '')
                 for card in presentation.get('cards', []) if isinstance(card, dict)}
    sources = {source.get('id'): source for source in result.sources if isinstance(source, dict)}
    cards, seen = [], set()
    for book in result.books[:5]:
        if not isinstance(book, dict):
            continue
        source = sources.get(book.get('source_id'))
        if not source or source.get('kind') not in {'book', 'excerpt'}:
            continue
        title, author = clean_text(source.get('title'), 220), clean_text(source.get('author'), 220)
        identity = normalized(title), normalized(author)
        if (not title or identity in seen or identity !=
                (normalized(book.get('title')), normalized(book.get('author')))):
            continue
        seen.add(identity)
        links = []
        query = title + (' ' + author if author and author != 'Autor no informado' else '')
        google_url = allowed_url(source.get('url'), GOOGLE_HOSTS)
        google_url = google_url or allowed_url(source.get('preview_url'), GOOGLE_HOSTS)
        original = allowed_url(source.get('url'), {'openlibrary.org', 'www.wikidata.org', 'wikidata.org','www.gutenberg.org'})
        if not google_url and original:
            # A catalogue record permits a clearly labelled search, never a
            # fabricated Google volume ID or a claim of product availability.
            google_url = 'https://books.google.com/books?' + urlencode({'q': query})
        if google_url:
            links.append({'label': 'Google Books', 'url': google_url})
        if original:
            labels={'openlibrary.org':'Open Library','www.gutenberg.org':'Project Gutenberg'}
            links.append({'label':labels.get(urlsplit(original).hostname,'Wikidata'),'url':original})
        bibliography = result.intent in {'bibliography','author_profile'}
        if bibliography:
            links = []
            for value in (source.get('catalogue_url'),source.get('url'),source.get('year_source_url'),
                          source.get('genre_source_url'),source.get('synopsis_source_url')):
                link = allowed_url(value,{'litmate.cl','openlibrary.org','www.wikidata.org','wikidata.org',
                                          'es.wikipedia.org','en.wikipedia.org','www.memoriachilena.gob.cl',
                                          'memoriachilena.gob.cl','theses.gla.ac.uk','ujcontent.uj.ac.za'})
                if link:
                    provider = {'litmate.cl':'Catálogo LitMate','openlibrary.org':'Open Library',
                                'www.memoriachilena.gob.cl':'Memoria Chilena','memoriachilena.gob.cl':'Memoria Chilena',
                                'theses.gla.ac.uk':'Universidad de Glasgow','ujcontent.uj.ac.za':'Universidad de Johannesburgo',
                                'es.wikipedia.org':'Wikipedia','en.wikipedia.org':'Wikipedia'}.get(urlsplit(link).hostname,'Wikidata')
                    if all(item['label']!=provider for item in links):
                        links.append({'label':provider,'url':link})
        else:
            links.extend([
                {'label': 'Amazon', 'url': 'https://www.amazon.com/s?' + urlencode({'k': query, 'i': 'stripbooks'})},
                {'label': 'Buscalibre', 'url': 'https://www.buscalibre.cl/libros/search?' + urlencode({'q': query})},
            ])
        # La tarjeta puede recibir una descripción editorial verificada sin
        # un campo synopsis separado. No usar materias ni texto arbitrario.
        synopsis = source.get('synopsis') or (source.get('research_summary')
                    if source.get('synopsis_source_url') else '')
        if not synopsis and source.get('policy') != 'openlibrary-minimal-metadata-v1':
            description = str(source.get('description') or '')
            if (source.get('description_source') and set(str(source.get('source') or '').split(' / ')) & {
                    'Open Library', 'Google Books API', 'Catálogo LitMate'}
                    or 'sinopsis editorial:' in description.lower() and
                    set(str(source.get('source') or '').split(' / ')) & {'Google Books API', 'Open Library'}):
                from .books_google import source_synopsis
                synopsis = source_synopsis(source)
        card_id = str(source.get('book_id') or source.get('id', ''))
        # Sólo sustituir el campo narrativo. Identidad, portada y enlaces
        # siguen pasando todas las comprobaciones originales en cada lectura.
        synopsis = readable_synopsis(localized.get((card_id, title, author), synopsis), 420)
        provenance = safe_source_url(source.get('synopsis_source_url'))
        if provenance and not bibliography and all(link['url'] != provenance for link in links):
            links.append({'label': 'Fuente de la sinopsis', 'url': provenance})
        primary_cover = cover_url(source.get('image_url'))
        exact_edition = edition_cover(source)
        cards.append({'id': card_id,
                      'title': title, 'author': author,
                      'synopsis': synopsis,
                      'image_url': primary_cover or exact_edition,
                      'fallback_image_url': exact_edition if primary_cover and primary_cover != exact_edition else '',
                      **({'year':source['year'],'year_label':source.get('year_label',''),
                          'genre':source.get('display_genre','')} if bibliography else {}),
                      'links': links})
    return cards


def delivery_book_cards(result):
    """Resuelve las fichas una vez por respuesta, usando las filas del catálogo."""
    if hasattr(result, '_delivery_cards'):
        return result._delivery_cards
    cards = build_book_cards(result)
    answer = normalized(result.text or '')
    seen_synopses = set()
    for card in cards:
        synopsis = normalized(card['synopsis'])
        if synopsis and (synopsis in answer or synopsis in seen_synopses):
            card['synopsis'] = ''
        seen_synopses.add(synopsis)
    result._delivery_cards = cards
    from django.conf import settings
    if (result.status != 'answered' or result.intent in {'conversation', 'greeting'}
            or not getattr(settings, 'LITMATE_COMMUNITY_ENABLED', False)):
        return cards
    from django.db import DatabaseError
    from django.urls import NoReverseMatch
    try:
        _attach_catalogue_cards(result, cards)
    except (DatabaseError, NoReverseMatch):
        # Conservar la respuesta y sus fuentes si la ficha no está disponible.
        pass
    return cards


def _attach_catalogue_cards(result, cards):
    from django.db.models import Q
    from django.urls import reverse
    from .literary_identity import _isbn_values, confirmed_aliases, normalize_identity, same_author_name
    from .literary_library import curated_aliases
    from .models import Libro

    sources = {source.get('id'): source for source in result.sources if isinstance(source, dict)}
    evidence = {}
    for book in result.books:
        source = sources.get(book.get('source_id')) if isinstance(book, dict) else None
        if source and source.get('title') and source.get('author'):
            evidence[normalized(source['title']), normalized(source['author'])] = source

    refs = []
    for card in cards:
        source = evidence.get((normalized(card['title']), normalized(card['author'])), {})
        refs.append((card['title'], card['author'], source, card))

    answer = normalize_identity(result.text)
    for source in sources.values():
        title, author = source.get('title'), source.get('author')
        if (isinstance(title, str) and isinstance(author, str) and len(title) >= 3
                and f' {normalize_identity(title)} ' in f' {answer} '
                and all(normalized(title) != normalized(ref[0]) for ref in refs)):
            refs.append((title, author, source, None))
    if result.intent not in {'conversation', 'greeting'}:
        for match in re.finditer(r'\*\*([^*\n]{3,160})\*\*|(?<!\*)\*([^*\n]{3,160})\*(?!\*)', result.text):
            title = match.group(1) or match.group(2)
            if all(normalized(title) != normalized(ref[0]) for ref in refs):
                refs.append((title, '', {}, None))
    refs = refs[:12]
    if not refs:
        return
    query = Q()
    matches_to_check = []
    for title, author, source, card in refs:
        titles = [title, *(item['title'] for item in
                  confirmed_aliases(source) + curated_aliases(title, author))]
        for accepted_title in dict.fromkeys(titles):
            query |= Q(titulo__iexact=accepted_title)
        isbns = _isbn_values(source)
        if isbns:
            query |= Q(isbn_10__in=isbns) | Q(isbn_13__in=isbns)
        matches_to_check.append((title, author, {normalize_identity(value) for value in titles}, isbns, card))
    candidates = list(Libro.objects.filter(query).order_by('pk').values(
        'pk', 'titulo', 'autor__nombre', 'isbn_10', 'isbn_13', 'portada_url')[:120])
    for title, author, aliases, isbns, card in matches_to_check:
        if card is None and len(cards) >= 6:
            break
        matches = [row for row in candidates if normalize_identity(row['titulo']) in aliases
                   and (not author or same_author_name(row['autor__nombre'], author))]
        if isbns:
            matches = [row for row in matches if {row['isbn_10'], row['isbn_13']}.intersection(isbns)]
        if not matches or not matches[0]['autor__nombre'] or any(
                not same_author_name(row['autor__nombre'], matches[0]['autor__nombre']) for row in matches):
            continue
        row = min(matches, key=lambda item: (normalize_identity(item['titulo']) != normalize_identity(title), item['pk']))
        if card is None:
            card = {'id': f"db_{row['pk']}", 'title': title, 'author': row['autor__nombre'],
                    'image_url': cover_url(row['portada_url']), 'links': []}
            cards.append(card)
        card['catalogue_url'] = reverse('social_book', args=[row['pk']])
        card['links'] = [link for link in card['links'] if link['label'] != 'Catálogo LitMate']
