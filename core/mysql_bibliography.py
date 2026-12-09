"""Bounded, read-only bibliographic relationships for the conversational router."""
import json
from urllib.parse import quote_plus

from django.conf import settings
from django.db import DatabaseError, connections

from .literary_identity import normalize_identity, same_author_name


def _connection():
    alias = getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', '')
    return connections[alias] if alias else None


def find_authors(name):
    from .models import Autor

    key = normalize_identity(name)
    db = _connection()
    if not db or not key:
        return []
    try:
        with db.cursor() as cursor:
            reverse = ' '.join(reversed(key.split()))
            cursor.execute('SELECT DISTINCT author FROM bibliographic_work WHERE author_key IN (%s,%s) LIMIT 12', (key,reverse))
            exact = [row[0] for row in cursor]
            if not exact and ' ' not in key and len(key) >= 3:
                cursor.execute('SELECT DISTINCT author FROM bibliographic_work WHERE author_key LIKE %s LIMIT 12',
                               ('% '+key,))
                exact = [row[0] for row in cursor]
        exact.extend(Autor.objects.filter(nombre__iexact=name).values_list('nombre', flat=True)[:12])
    except DatabaseError:
        return []
    names = []
    for author in exact:
        if not any(same_author_name(author, known) for known in names):
            names.append(author)
    return names


def stored_authorities(name):
    """Read a sourced authority and its attributed works through exact names and aliases."""
    db = _connection()
    if not db:
        return []
    try:
        with db.cursor() as cursor:
            cursor.execute('''SELECT author.record FROM author_authority_name n JOIN author_authority author
                ON author.id=n.author_id WHERE n.name_key=%s LIMIT 6''', (normalize_identity(name),))
            return [json.loads(row[0]) for row in cursor]
    except DatabaseError:
        return []


def _public_books(author, titles=None):
    from .models import Libro
    from .literary_search import catalogue_book_source

    query = Libro.objects.filter(autor__nombre__iexact=author).select_related('autor').prefetch_related('generos')
    if titles is not None:
        query = query.filter(titulo__in=titles)
    books = []
    for book in query.order_by('pk')[:50]:
        source = catalogue_book_source(book)
        source.update(url='https://litmate.cl/libros/?q='+quote_plus(book.titulo), year_label='Fecha de la edición local')
        source['catalogue_url'] = source['url']
        books.append(source)
    return books


def author_works(names):
    """The CMU bibliography and the public catalogue are separate inventories."""
    db = _connection()
    requested = list(dict.fromkeys(name for name in names if name))[:8]
    keys = list(dict.fromkeys(normalize_identity(name) for name in requested))
    if not db or not keys:
        return []
    query_parameters = ','.join(['%s'] * len(keys))
    author_parameters = ','.join(['%s'] * len(requested))
    try:
        with db.cursor() as cursor:
            cursor.execute(f'''SELECT w.work_id,w.title,w.author,p.article_url,p.release_date,p.genres,p.release_author
                FROM bibliographic_work w LEFT JOIN cmu_plot p ON p.work_id=w.work_id
                WHERE w.author_key IN ({query_parameters})
                ORDER BY (p.article_id IS NULL),w.title_key,p.article_id LIMIT 100''', keys)
            rows = cursor.fetchall()
            ids = list(dict.fromkeys(row[0] for row in rows))
            aliases = _aliases(cursor, ids)
            cursor.execute(f'''SELECT w.id,e.record FROM research_work w JOIN research_evidence e ON e.id=w.id
                WHERE e.requirement='metadata' AND w.author IN ({author_parameters})
                ORDER BY e.incorporated DESC LIMIT 40''', requested)
            learned = cursor.fetchall()
        public = [book for name in names[:5] for book in _public_books(name)]
    except DatabaseError:
        return []
    records = []
    for identifier,title,author,url,date,genres,release_author in rows:
        if not url or not same_author_name(author,release_author):
            continue
        categories = json.loads(genres) if isinstance(genres, str) else genres
        records.append({'work_id':identifier, 'book_id':identifier, 'title':title, 'author':author,
                        'kind':'book', 'source':'CMU Book Summary Dataset', 'url':url,
                        'year':str(date)[:4] if date else '', 'year_label':'Fecha del corpus',
                        'confirmed_aliases':aliases.get(identifier, []),
                        'categories':list(categories.values()) if isinstance(categories, dict) else []})
    for identifier, payload in learned:
        source = json.loads(payload)
        if (source.get('kind') == 'book' and source.get('provider') in {'wikidata','openlibrary','gutenberg'}
                and source.get('url') and source.get('title') and source.get('author')):
            records.append({**source,'work_id':identifier,'year_label':'Año registrado por la fuente bibliográfica'})
    return public + records


def _aliases(cursor, identifiers):
    if not identifiers:
        return {}
    slots = ','.join(['%s'] * len(identifiers))
    cursor.execute(f'SELECT work_id,record FROM mem_memory_works WHERE work_id IN ({slots})', identifiers)
    result = {}
    for identifier, record in cursor:
        work = json.loads(record)
        if isinstance(work,dict):
            result[identifier] = [alias for alias in work.get('confirmed_aliases', []) if isinstance(alias,dict)
                                  and alias.get('title') and alias.get('source_url')]
    return result


def lookup_titles(name):
    from .models import Libro
    from .literary_search import catalogue_book_source
    db = _connection()
    if not db:
        return []
    from .mysql_quick_answers import _matches

    try:
        matches = _matches(db, name, '')
        confirmed = []
        for identifier, _, author in matches:
            exact = next((book for book in author_works([author]) if book.get('work_id') == identifier), None)
            if exact and not any(same_author_name(author,book['author']) for book in confirmed):
                confirmed.append(exact)
        if confirmed and all(any(same_author_name(row[2],book['author']) for book in confirmed) for row in matches):
            return confirmed
        if len(matches)>1:
            # The local work index may identify both homonyms before narrative evidence is available.
            return [{'work_id':identifier,'title':title,'author':author} for identifier,title,author in matches]
        books = list(Libro.objects.filter(titulo__iexact=name).select_related('autor').prefetch_related('generos')[:12])
        if books and all(same_author_name(books[0].autor.nombre,book.autor.nombre) for book in books):
            source = catalogue_book_source(books[0])
            source['catalogue_url'] = source['url'] = 'https://litmate.cl/libros/?q='+quote_plus(books[0].titulo)
            return [source]
        return []
    except DatabaseError:
        return []
