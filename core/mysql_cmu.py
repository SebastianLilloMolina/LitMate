"""Native MySQL corpus admission and retrieval using verified release identities."""
import json
import re
from collections import Counter, defaultdict

from .literary_corpus import DATASET, LICENSE, _release_rows
from .literary_identity import UNKNOWN_AUTHORS, normalize_identity, stable_work_id
from .literary_web import public_text_has_injection


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS bibliographic_work (
        work_id VARCHAR(32) PRIMARY KEY,
        title VARCHAR(220) NOT NULL, author VARCHAR(220) NOT NULL,
        title_key VARCHAR(255) NOT NULL, author_key VARCHAR(255) NOT NULL,
        KEY work_identity (title_key, author_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""",
    """CREATE TABLE IF NOT EXISTS cmu_plot (
        article_id BIGINT PRIMARY KEY, freebase_id VARCHAR(32) NOT NULL,
        work_id VARCHAR(32) NULL, disposition VARCHAR(24) NOT NULL,
        release_title VARCHAR(220) NOT NULL, release_author VARCHAR(220) NOT NULL,
        release_date VARCHAR(10) NULL, genres JSON NOT NULL, original_plot MEDIUMTEXT NOT NULL,
        article_url VARCHAR(180) NOT NULL, license_url VARCHAR(200) NOT NULL,
        release_url VARCHAR(200) NOT NULL, credited_to VARCHAR(150) NOT NULL,
        source_snapshot DATE NOT NULL,
        KEY plot_work (work_id), FULLTEXT KEY plot_search (original_plot),
        FOREIGN KEY (work_id) REFERENCES bibliographic_work(work_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""",
    """CREATE TABLE IF NOT EXISTS cmu_character (
        article_id BIGINT NOT NULL, name VARCHAR(160) NOT NULL,
        narrative_role VARCHAR(24) NOT NULL, evidence VARCHAR(500) NOT NULL,
        PRIMARY KEY (article_id, name, narrative_role),
        FOREIGN KEY (article_id) REFERENCES cmu_plot(article_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""",
)
NO_OVERWRITE = ' ON DUPLICATE KEY UPDATE '
_ROLE = re.compile(
    r'\b(?:[Tt]he |[Tt]his (?:story|novel)\u2019s |[Tt]he (?:story|novel)[\u2019\']s )'
    r'(?P<role>protagonist|antagonist|main character) (?:is |, )'
    r'(?P<name>[A-Z][\w’\'-]+(?: [A-Z][\w’\'-]+){1,3})(?=[,.:;]| who\b| a\b)')
_NAMED_ROLE = re.compile(
    r'(?:^|(?<=[.!?])\s+)(?P<name>[A-Z][a-z’\'-]+(?: [A-Z][a-z’\'-]+){1,3})'
    r' (?:is|was) (?:the |(?:this|the) (?:novel|story|book)[’\']s )'
    r'(?P<role>protagonist|antagonist|main character)(?=[,.:;]| of\b| in\b)')


def _explicit_roles(body):
    facts = {}
    for sentence in re.split(r'(?<=[.!?])\s+(?=[A-Z])', body):
        if len(sentence) > 500:
            continue
        for pattern in (_ROLE, _NAMED_ROLE):
            for match in pattern.finditer(sentence):
                facts.setdefault((match['name'], match['role']), sentence)
    return facts


def _pair(title, author):
    return normalize_identity(title), normalize_identity(author)


def _work(work_id, title, author):
    return (work_id, title, author, *_pair(title, author))


def _known_identities(mysql, catalog):
    known = {}
    matches = defaultdict(set)
    with mysql.cursor() as cursor:
        cursor.execute('SELECT work_id,record FROM mem_memory_works')
        for work_id, record in cursor:
            item = json.loads(record)
            known[work_id] = _work(work_id, item['title'], item['author'])
            matches[_pair(item['title'], item['author'])].add(work_id)
        cursor.execute('SELECT title_key,author_key,work_id FROM mem_memory_aliases')
        for title, author, work_id in cursor:
            if work_id in known:
                matches[(title, author)].add(work_id)
    for title, author in catalog:
        title, author = str(title).strip(), str(author).strip()
        pair = _pair(title, author)
        if (pair in matches or not pair[0] or pair[1] in UNKNOWN_AUTHORS
                or max(len(title), len(author)) > 220):
            continue
        work_id = stable_work_id(title, author)
        known.setdefault(work_id, _work(work_id, title, author))
        matches[pair].add(work_id)
    return known, matches


def import_cmu(mysql, archive, *, catalog=()):
    with mysql.cursor() as cursor:
        cursor.execute('SELECT DATABASE()')
        if cursor.fetchone() != ('litmate_knowledge_stage',):
            raise ValueError('Import only into the isolated MySQL candidate until cutover validation.')
        for statement in SCHEMA:
            cursor.execute(statement)
    known, matches = _known_identities(mysql, catalog)
    rows = list(_release_rows(archive))
    release_identities = defaultdict(set)
    for row in rows:
        if len(row) == 7:
            release_identities[_pair(row[2], row[3])].add(row[1])
    report = Counter()
    works, plots, roles = {}, [], []
    for row in rows:
        report['scanned'] += 1
        if len(row) != 7:
            report['invalid'] += 1
            continue
        article, freebase, title, author, date, genres, body = row
        title, author = title.strip(), author.strip()
        if (not re.fullmatch(r'[1-9]\d{0,9}', article) or not re.fullmatch(r'/m/[a-z0-9_]{1,20}', freebase)
                or not title or max(len(title), len(author)) > 220 or not 1 <= len(body) <= 256_000
                or public_text_has_injection(body)):
            report['invalid'] += 1
            continue
        pair = _pair(title, author)
        candidates = matches.get(pair, set())
        work_id = None
        if pair[1] in UNKNOWN_AUTHORS or not pair[0]:
            disposition = 'missing_identity'
        elif len(candidates) > 1 or len(release_identities[pair]) > 1:
            disposition = 'ambiguous_identity'
        elif candidates:
            work_id, = candidates
            disposition = 'existing_work'
        else:
            work_id = stable_work_id(title, author)
            disposition = 'new_work'
        if work_id:
            works.setdefault(work_id, known.get(work_id) or _work(work_id, title, author))
        parsed_genres = json.loads(genres) if genres else {}
        release_date = date if re.fullmatch(r'\d{4}(?:-\d\d(?:-\d\d)?)?', date) else None
        report[disposition] += 1
        report['brief_sources'] += len(body) < 60
        report['dates_in_release'] += bool(release_date)
        article_id = int(article)
        plots.append((article_id,freebase,work_id,disposition,title,author,release_date,
                      json.dumps(parsed_genres, ensure_ascii=False),body,
                      f'https://en.wikipedia.org/wiki/Special:Redirect/page/{article}',
                      LICENSE,DATASET,'Wikipedia contributors; corpus by David Bamman and Noah Smith',
                      '2012-11-02'))
        if work_id:
            roles.extend((article_id, name, role, proof)
                         for (name, role), proof in _explicit_roles(body).items())
    with mysql.cursor() as cursor:
        for table, items, keys, identifier in (
            ('bibliographic_work', list(works.values()), 5, 'work_id'),
            ('cmu_plot', plots, 14, 'article_id'), ('cmu_character', roles, 4, 'article_id')
        ):
            statement = f'INSERT INTO {table} VALUES (' + ','.join(['%s'] * keys) + ')' + NO_OVERWRITE
            if table == 'cmu_plot':
                # Refresh identity decisions without changing the source snapshot.
                statement = statement.replace(') ON DUPLICATE KEY UPDATE ', ') AS incoming ON DUPLICATE KEY UPDATE ')
                statement += 'work_id=incoming.work_id, disposition=incoming.disposition'
            else:
                statement += f'{identifier}={table}.{identifier}'
            for offset in range(0, len(items), 200):
                cursor.executemany(statement, items[offset:offset+200])
                mysql.commit()
    report.update(unique_linked_works=len(works), literal_character_roles=len(roles))
    return dict(report)


def lookup_plots(mysql, title, author=''):
    """Return plot sources only when the native identity is unambiguous."""
    conditions = 'w.title_key=%s'
    parameters = (normalize_identity(title),)
    if author:
        conditions += ' AND w.author_key=%s'
        parameters += (normalize_identity(author),)
    with mysql.cursor() as cursor:
        cursor.execute('SELECT w.work_id FROM bibliographic_work w WHERE ' + conditions + ' LIMIT 2',
                       parameters)
        identities = cursor.fetchall()
        if len(identities) != 1:
            return []
        cursor.execute('SELECT w.title,w.author,p.original_plot,p.article_url,p.license_url,'
                       'p.release_date,p.credited_to FROM cmu_plot p '
                       'JOIN bibliographic_work w USING(work_id) WHERE p.work_id=%s '
                       'AND CHAR_LENGTH(p.original_plot)>=60 ORDER BY p.article_id LIMIT 4', identities[0])
        return cursor.fetchall()
