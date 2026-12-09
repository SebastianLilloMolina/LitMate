"""Derived vectors for licensed corpus text. Evidence remains in MySQL."""
import hashlib
import hmac
import re
import time

from django.conf import settings
from django.db import DatabaseError, close_old_connections, connections

from .literary_corpus import DATASET, LICENSE
from .local_embeddings import OllamaEmbeddings


DDL = """CREATE TABLE IF NOT EXISTS cmu_semantic (
    article_id BIGINT NOT NULL PRIMARY KEY, model_key BINARY(32) NOT NULL,
    excerpt VARCHAR(1800) NOT NULL, embedding VARBINARY(1536) NOT NULL,
    indexed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY semantic_generation(model_key,article_id),
    CONSTRAINT semantic_plot FOREIGN KEY(article_id) REFERENCES cmu_plot(article_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
LIBRARY_DDL = """CREATE TABLE IF NOT EXISTS library_semantic (
    chunk_id VARCHAR(64) CHARACTER SET ascii NOT NULL,
    document_id CHAR(32) CHARACTER SET ascii NOT NULL,
    edition_sha CHAR(64) CHARACTER SET ascii NOT NULL,
    model_key BINARY(32) NOT NULL, embedding VARBINARY(1536) NOT NULL,
    indexed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY(chunk_id,model_key), KEY semantic_edition(document_id,edition_sha,model_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
WIDTH = 768
BATCH = 12
# Candidate cutoff only. The identification pipeline still checks the original
# passage against the reader's clues before proposing a title.
MIN_SEMANTIC_SCORE = .45
# The work and edition are already resolved for fragment lookups.
MIN_LIBRARY_SCORE = .42
_snapshot = None


def make_embedder():
    return OllamaEmbeddings(settings.LITMATE_OLLAMA_URL, 'embeddinggemma:latest', timeout=15, cpu_only=True)


def model_key(embedder, scope='cmu-start-v1'):
    name, digest = embedder.identity()
    return hashlib.sha256(f'{scope}:{name}:{digest}'.encode()).digest()


def encode_vector(vector):
    import numpy as np

    if len(vector) != WIDTH:
        raise ValueError('Dimensión semántica inesperada')
    return np.asarray(vector, dtype='<f2').tobytes()


def cmu_excerpt(plot):
    from .literary_web import public_text_has_injection
    from .mysql_translation import sentence_spans

    chunk = re.split(r'\s+(?:it|fi|fr|de|es|ru|pt):(?=[A-ZÁÉÍÓÚ])', plot[:1800], maxsplit=1)[0].strip()
    boundaries = [end for _, end in sentence_spans(chunk)]
    usable = chunk[:boundaries[-1]].strip() if boundaries else chunk
    if (len(usable) < 55 or re.match(r'^(?:many critics|reviewers)\b', usable, re.I)
            or public_text_has_injection(usable)):
        return ''
    return usable


def recover_unindexed(connect, embedder, allowed):
    """Repair screened excerpts while keeping every previously valid vector."""
    if not allowed():
        return 0
    generation = model_key(embedder)
    with connect() as db, db.cursor() as cursor:
        cursor.execute("""SELECT s.article_id,p.release_title,LEFT(p.original_plot,24000)
            FROM cmu_semantic s JOIN cmu_plot p USING(article_id)
            WHERE s.model_key=%s AND LENGTH(s.embedding)=0 AND p.work_id IS NOT NULL
              AND p.release_url=%s AND p.license_url=%s ORDER BY s.article_id LIMIT 12""",
                       (generation,DATASET,LICENSE))
        rows = cursor.fetchall()
    found = [(article,title,excerpt) for article,title,plot in rows if (excerpt := cmu_excerpt(plot))]
    if not found or not allowed():
        return 0
    vectors = embedder.embed([f'title: {title} | text: {excerpt}' for _, title, excerpt in found])
    updates = [(excerpt, encode_vector(vector), article, generation)
               for (article,_,excerpt), vector in zip(found, vectors, strict=True)]
    with connect() as db, db.cursor() as cursor:
        cursor.executemany("""UPDATE cmu_semantic SET excerpt=%s,embedding=%s,indexed_at=CURRENT_TIMESTAMP(6)
            WHERE article_id=%s AND model_key=%s AND LENGTH(embedding)=0""", updates)
        changed = cursor.rowcount
        db.commit()
    return changed


def index_batch(connect, embedder, allowed):
    if not allowed():
        return 0
    from .literary_web import public_text_has_injection
    from .mysql_cmu import _explicit_roles

    generation = model_key(embedder)
    with connect() as db, db.cursor() as cursor:
        cursor.execute("""SELECT p.article_id,p.release_title,LEFT(p.original_plot,24000)
            FROM cmu_plot p LEFT JOIN cmu_semantic s
              ON s.article_id=p.article_id AND s.model_key=%s
            WHERE p.work_id IS NOT NULL AND p.release_url=%s AND p.license_url=%s
              AND s.article_id IS NULL AND CHAR_LENGTH(p.original_plot)>=60
            ORDER BY p.article_id LIMIT %s""", (generation, DATASET, LICENSE, BATCH))
        rows = cursor.fetchall()
    if not rows or not allowed():
        return 0
    prepared, payload, characters = [], [], []
    for article, title, plot in rows:
        excerpt = cmu_excerpt(plot)
        if excerpt:
            prepared.append((article, title, excerpt))
        else:
            payload.append((article, generation, '', b''))
        characters.extend((article, name, role, evidence) for (name, role), evidence
                          in _explicit_roles(plot).items() if not public_text_has_injection(evidence))
    if prepared:
        vectors = embedder.embed([f'title: {title} | text: {excerpt}' for _, title, excerpt in prepared])
        payload.extend((article, generation, excerpt, encode_vector(vector))
                       for (article, _, excerpt), vector in zip(prepared, vectors, strict=True))
    with connect() as db, db.cursor() as cursor:
        if characters:
            cursor.executemany("""INSERT IGNORE INTO cmu_character(article_id,name,narrative_role,evidence)
                VALUES (%s,%s,%s,%s)""", characters)
        cursor.executemany("""INSERT INTO cmu_semantic(article_id,model_key,excerpt,embedding)
            VALUES (%s,%s,%s,%s) AS incoming
            ON DUPLICATE KEY UPDATE model_key=incoming.model_key,excerpt=incoming.excerpt,
                embedding=incoming.embedding,indexed_at=CURRENT_TIMESTAMP(6)""", payload)
        db.commit()
    return len(payload)


def index_library_batch(connect, embedder, allowed):
    from .literary_web import public_text_has_injection

    if not allowed():
        return 0
    generation = model_key(embedder, 'library-chunk-v1')
    with connect() as db, db.cursor() as cursor:
        # Cast the imported UTF-8 hashes, leaving the ASCII primary key searchable.
        cursor.execute("""SELECT c.chunk_id,i.document_id,i.sha256,c.title,c.body
            FROM library_chunks c JOIN library_library_items i ON i.document_id=c.document_id
            LEFT JOIN library_semantic s ON s.chunk_id=CONVERT(c.chunk_id USING ascii)
              AND s.edition_sha=CONVERT(i.sha256 USING ascii) AND s.model_key=%s
            WHERE i.status='active' AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.jurisdiction'))='CL'
              AND JSON_UNQUOTE(JSON_EXTRACT(i.record,'$.rights.edition_covered'))='true'
              AND s.chunk_id IS NULL ORDER BY c.legacy_rowid LIMIT %s""", (generation, BATCH))
        rows = cursor.fetchall()
    if not rows or not allowed():
        return 0
    prepared, payload = [], []
    for chunk, document, digest, title, text in rows:
        content = text[:1800].strip()
        identity = chunk, document, digest, generation
        if len(content) >= 60 and not public_text_has_injection(content):
            prepared.append((identity, f'title: {title} | text: {content}'))
        else:
            payload.append((*identity, b''))
    if prepared:
        vectors = embedder.embed([content for _, content in prepared])
        payload.extend((*identity, encode_vector(vector))
                       for (identity, _), vector in zip(prepared, vectors, strict=True))
    with connect() as db, db.cursor() as cursor:
        cursor.executemany("""INSERT INTO library_semantic
            (chunk_id,document_id,edition_sha,model_key,embedding) VALUES (%s,%s,%s,%s,%s) AS incoming
            ON DUPLICATE KEY UPDATE edition_sha=incoming.edition_sha,embedding=incoming.embedding,
              indexed_at=CURRENT_TIMESTAMP(6)""", payload)
        db.commit()
    return len(payload)


def library_matches(query, scope, limit):
    """Rank only passages of the approved editions already resolved by the reader."""
    import numpy as np
    from .ai_budget import BudgetExpired, budget_timeout, request_budget
    from .ai_concurrency import lease_active
    from .books_google import public_query
    from .literary_ai import ProviderUnavailable

    query = public_query(query)
    if not query or len(scope) != 1:
        return []
    document, book = next(iter(scope.items()))
    try:
        if lease_active('litmate_local_inference_lock'):
            return []
        embedder = make_embedder()
        with request_budget(time.monotonic() + budget_timeout(2)):
            generation = model_key(embedder, 'library-chunk-v1')
            try:
                with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
                    cursor.execute("""SELECT s.chunk_id,s.embedding
                        FROM library_semantic s JOIN library_library_items i
                        ON i.document_id=s.document_id AND i.sha256=s.edition_sha AND i.status='active'
                        WHERE s.model_key=%s AND LENGTH(s.embedding)=%s
                        AND s.document_id=%s AND s.edition_sha=%s""",
                                   (generation, WIDTH * 2, document, book.get('original_sha256')))
                    rows = cursor.fetchall()
            finally:
                close_old_connections()
            if not rows:
                return []
            vector, = embedder.embed([query], query=True)
        chunks, buffers = zip(*rows)
        matrix = np.frombuffer(b''.join(buffers), dtype='<f2').reshape(-1, WIDTH).astype(np.float32)
        scores = np.einsum('ij,j->i', matrix, np.asarray(vector, dtype=np.float32))
        return [chunks[index] for index in scores.argsort()[-limit:][::-1]
                if scores[index] >= MIN_LIBRARY_SCORE]
    except (BudgetExpired, OSError, ValueError, DatabaseError, ProviderUnavailable):
        return []


def refresh():
    """Warm an in-memory derivative outside request threads."""
    import numpy as np

    global _snapshot
    embedder = make_embedder()
    generation = model_key(embedder)
    try:
        with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
            cursor.execute("""SELECT MAX(indexed_at),COUNT(*) FROM cmu_semantic
                              WHERE model_key=%s AND LENGTH(embedding)=%s""", (generation, WIDTH * 2))
            revision = cursor.fetchone()
            if _snapshot and _snapshot[0] == (generation, revision):
                return revision[1]
            cursor.execute("""SELECT article_id,embedding FROM cmu_semantic
                WHERE model_key=%s AND LENGTH(embedding)=%s ORDER BY article_id""", (generation, WIDTH * 2))
            rows = cursor.fetchall()
    finally:
        close_old_connections()
    valid = [(identifier, vector) for identifier, vector in rows if len(vector) == WIDTH * 2]
    if not valid:
        return 0
    ids, buffers = zip(*valid)
    matrix = np.frombuffer(b''.join(buffers), dtype='<f2').reshape(-1, WIDTH).astype(np.float32)
    _snapshot = (generation, revision), ids, matrix
    return len(ids)


def retrieve(query, *, limit=5, minimum=MIN_SEMANTIC_SCORE, focus_passages=False):
    from .ai_budget import BudgetExpired, budget_timeout, request_budget
    from .books_google import public_query
    from .literary_ai import ProviderUnavailable
    from .mysql_retrieval import _passage, _sources, _STOP
    from .literary_identity import normalize_identity
    import numpy as np

    snapshot = _snapshot
    query = public_query(query)
    if not snapshot or not query:
        return []
    (generation, _), identifiers, matrix = snapshot
    try:
        with request_budget(time.monotonic() + budget_timeout(2)):
            vector = _search_vector(query, generation)
            if vector is None:
                return []
        scores = np.einsum('ij,j->i', matrix, vector)
        limit = max(1, min(limit, 14))
        positions = scores.argsort()[-limit:][::-1]
        selected = [identifiers[i] for i in positions if scores[i] >= minimum]
        if not selected:
            return []
        markers = ','.join(['%s'] * len(selected))
        with connections[settings.LITMATE_MYSQL_RESEARCH_ALIAS].cursor() as cursor:
            cursor.execute("""SELECT w.work_id,w.title,w.author,p.article_url,p.credited_to,p.original_plot,
                          s.article_id,s.excerpt,p.genres FROM cmu_semantic s JOIN cmu_plot p USING(article_id)
                          JOIN bibliographic_work w USING(work_id)
                          WHERE s.model_key=%s AND s.article_id IN (""" + markers + ')',
                           (generation, *selected))
            rows = {row[6]: row for row in cursor}
        terms = {word for word in normalize_identity(query).split() if len(word) >= 4 and word not in _STOP}
        sources = []
        for identifier in selected:
            row = rows.get(identifier)
            if not row:
                continue
            passage = _passage(row[5], terms) if focus_passages and terms else ''
            sources.extend(_sources((*row[:6], row[8]), passage or row[7]))
        return sources
    except (BudgetExpired, OSError, ValueError, DatabaseError, ProviderUnavailable):
        return []


def _search_vector(query, generation):
    """Reutiliza vectores, con la huella del modelo y sin guardar el texto."""
    import numpy as np
    from django.core.cache import cache
    from .ai_concurrency import lease_active

    digest = hmac.new(settings.SECRET_KEY.encode(), generation + query.encode(), hashlib.sha256).hexdigest()
    key = 'bibliographic-query-vector:v1:' + digest
    try:
        packed = cache.get(key)
    except Exception:
        packed = None
    if isinstance(packed, bytes) and len(packed) == WIDTH * 4:
        return np.frombuffer(packed, dtype='<f4')
    if lease_active('litmate_local_inference_lock'):
        return None
    embedder = make_embedder()
    if model_key(embedder) != generation:
        return None
    vector, = embedder.embed([query], query=True)
    if len(vector) != WIDTH:
        return None
    vector = np.asarray(vector, dtype='<f4')
    try:
        cache.set(key, vector.tobytes(), timeout=3600)
    except Exception:
        pass
    return vector
