"""Admit a fixed, attributed plot release for independently identified works."""
import csv
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path

from . import literary_memory as memory
from .literary_identity import normalize_identity


DATASET = 'https://www.cs.cmu.edu/~dbamman/booksummaries.html'
ARCHIVE_SHA256 = '2593556158192774816102d1463565ad0e905e45f339976775fbc858ccf5e764'
MEMBER = 'booksummaries/booksummaries.txt'
LICENSE = 'https://creativecommons.org/licenses/by-sa/3.0/us/'
POLICY = 'cmu-books-cc-by-sa-3.0-us-v1'


def _release_rows(path):
    with Path(path).open('rb') as archive:
        digest = hashlib.file_digest(archive, 'sha256').hexdigest()
        if digest != ARCHIVE_SHA256:
            raise ValueError('El archivo no coincide con la edición revisada del corpus de CMU.')
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode='r:gz') as bundle:
            member = bundle.getmember(MEMBER)
            if not member.isfile() or not 0 < member.size < 96 * 1024**2:
                raise ValueError('Tamaño o formato inesperado en el corpus de CMU.')
            with io.TextIOWrapper(bundle.extractfile(member), encoding='utf-8') as stream:
                yield from csv.reader(stream, delimiter='\t', quoting=csv.QUOTE_NONE)


def _identities(database, catalog):
    """Only exact pairs and previously confirmed aliases; ambiguous pairs are skipped."""
    pairs = {}
    with memory._connection(database) as db:
        rows = (row[0] for row in db.execute('SELECT record FROM memory_works')) if db else ()
        for raw in rows:
            book = json.loads(raw)
            key = normalize_identity(book['author'])
            titles = [book['title'], *(alias['title'] for alias in book.get('confirmed_aliases', []))]
            for title in titles:
                pair = normalize_identity(title), key
                if pair not in pairs:
                    pairs[pair] = book
                elif pairs[pair] and pairs[pair]['work_id'] != book['work_id']:
                    pairs[pair] = None
    for title, author in catalog:
        book = memory._work({'title': title, 'author': author, 'source': 'Catálogo LitMate'})
        if book:
            pair = normalize_identity(title), normalize_identity(author)
            pairs.setdefault(pair, book)
    return pairs


def _projection(row, book):
    from .literary_web import public_text_has_injection

    plot = ' '.join(row[6].split())
    if not 100 <= len(plot) <= 48_000 or public_text_has_injection(plot):
        return None
    body = plot if len(plot) <= 1720 else plot[:1680].rsplit(' ', 1)[0] + ' […]'
    url = f'https://en.wikipedia.org/wiki/Special:Redirect/page/{row[0]}'
    try:
        genres = json.loads(row[5]) if row[5] else {}
    except ValueError:
        genres = {}
    genres = [name[:100] for name in genres.values() if isinstance(name, str)] if isinstance(genres, dict) else []
    sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z])', body)
    facts = [{'topic': 'plot', 'scope': 'plot_excerpt', 'evidence': sentence}
             for sentence in sentences if 60 <= len(sentence) <= 700 and sentence.endswith(('.', '!', '?'))]
    return {**book, 'title': book['title'], 'author': 'Fuente web', 'kind': 'web',
            'work_title': book['title'], 'work_author': book['author'], 'work_binding_verified': True,
            'source': 'CMU Book Summary Dataset', 'url': url, 'description': body,
            'license': 'CC-BY-SA-3.0-US', 'policy': POLICY, 'provider': 'cmu_books',
            'language': 'en', 'evidence_scope': 'summary',
            'read_mode': 'extracto de trama del corpus, en inglés',
            'dataset_publication_date': row[4] if re.fullmatch(r'\d{4}(?:-\d\d(?:-\d\d)?)?', row[4]) else '',
            'categories': list(dict.fromkeys([*book.get('categories', []), *genres]))[:12],
            'attribution': {'authors': 'Wikipedia contributors; corpus by David Bamman and Noah Smith',
                            'title': row[2], 'url': url, 'license_url': LICENSE,
                            'dataset_url': DATASET, 'snapshot_date': '2012-11-02',
                            'changes': 'Whitespace normalized; abridged when indicated'},
            'literary_facts': memory._literal_facts(facts, body, 'literary_facts')}


def import_plots(path, *, database=None, catalog=(), apply=False):
    pairs = _identities(database, catalog)
    result = dict.fromkeys(('scanned', 'matched_works', 'ambiguous_works', 'rejected',
                            'works', 'sources', 'assertions', 'skipped', 'changed'), 0)
    matches = {}
    for row in _release_rows(path):
        result['scanned'] += 1
        if len(row) != 7 or not re.fullmatch(r'[1-9]\d{0,9}', row[0]):
            result['rejected'] += 1
            continue
        pair = normalize_identity(row[2]), normalize_identity(row[3])
        book = pairs.get(pair)
        if not book:
            continue
        work_id = book['work_id']
        matches.setdefault(work_id, {})[row[0]] = (book, row)
    batch = []
    for group in matches.values():
        if len(group) != 1:
            result['ambiguous_works'] += 1
            continue
        book, row = next(iter(group.values()))
        source = _projection(row, book)
        if source:
            result['matched_works'] += 1
            if apply:
                batch.append((book, source))
        else:
            result['rejected'] += 1
    for offset in range(0, len(batch), 48):
        counts = dict.fromkeys(('works', 'sources', 'assertions', 'skipped', 'changed'), 0)
        memory._store_evidence(batch[offset:offset + 48], counts, database=database)
        for name, value in counts.items():
            result[name] += value
    return result
