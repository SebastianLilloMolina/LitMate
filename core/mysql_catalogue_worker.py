"""Incremental enrichment restricted to a frozen inventory of existing books."""
import hashlib
import json
import re
import uuid
from time import monotonic

from .ai_budget import request_budget
from .literary_corpus import DATASET, LICENSE
from .literary_identity import normalize_identity, same_author_name
from .literary_learning import _bibliographic_query, _covers_requirement, _fetch_public_metadata
from .literary_memory import _projection
from .literary_sources import error_status, research_scope
from .literary_web import public_text_has_injection
from .mysql_cmu import _explicit_roles
from .mysql_research import _finish_job, _locally_covered
from .mysql_translation import excerpt_for_plot, sentence_spans


SCOPE = 'local_profile'
PRIORITIES = {'summary': 80, 'publication': 65, 'characters': 61, 'genres': 59,
              'ending': 57, 'themes': 55, 'setting': 53}
TRANSIENT = {'timeout', 'rate_limited', 'cooldown', 'unavailable', 'invalid_response'}
PLANS = {'summary': ('wikipedia', 'wiki_title'),
         'publication': ('wikidata', 'wikidata_en'),
         'characters': ('wikidata', 'wikipedia'),
         'genres': ('wikidata', 'openlibrary'),
         'ending': ('wikipedia', 'wiki_title'),
         'themes': ('wikipedia', 'wiki_title'),
         'setting': ('wikipedia', 'wiki_title')}
EXTERNAL_FOCUS = ('summary','summary','publication','summary','characters','genres',
                  'summary','ending','themes','setting')
SPOILER = re.compile(r'\b(?:finally|ultimately|at the end|in the end|ending|dies|death|killed|'
                     r'discovers? that|turns out|is revealed|al final|finalmente|muere|'
                     r'desenlace|se revela|resulta ser)\b', re.I)
OPENING = re.compile(r'^(?:(?:the (?:novel|story|plot|book)|it) (?:opens|begins|follows|'
                     r'tells the story|starts|centers|centres)|the protagonist|'
                     r'(?:la (?:novela|obra|historia)|el (?:libro|relato)) '
                     r'(?:comienza|empieza|sigue|narra|cuenta la historia|se centra))\b', re.I)
ENDING = re.compile(r'^(?:the (?:novel|story|book|narrative) (?:ends|concludes)|'
                    r'(?:in|during) the final (?:scene|chapter)(?: of the (?:novel|story|book))?|'
                    r'la (?:novela|obra|historia) (?:termina|concluye)|en (?:la escena|el cap[ií]tulo) final)\b', re.I)
SETTING = re.compile(r'^(?:the (?:novel|story|book|narrative) (?:is set|takes place) in |'
                     r'la (?:novela|obra|acci[oó]n|historia) (?:se ambienta|transcurre|se desarrolla) en )', re.I)
THEMES = re.compile(r'^(?:the (?:novel|story|book) (?:explores|addresses|deals with) (?:the )?themes? of|'
                    r'the (?:main|major|central) themes? (?:of the (?:novel|book) )?(?:is|are)|'
                    r'la (?:novela|obra|historia) (?:explora|aborda) (?:los )?temas de|'
                    r'los temas (?:principales|centrales) (?:de la (?:novela|obra) )?son)\b', re.I)
GENERIC = {'', 'general', 'literatura', 'sin clasificar', 'sin genero informado'}
NONFICTION = {'informatica', 'programacion', 'ingenieria', 'manual', 'matematicas', 'derecho',
              'divulgacion cientifica', 'ensayo', 'economia', 'no ficcion', 'filosofia', 'autoayuda'}
OPEN_LIBRARY_GENRES = {'fiction','ficcion','science fiction','ciencia ficcion','fantasy','fantasia',
                       'horror','terror','mystery','misterio','suspense','thriller','romance',
                       'historical fiction','novela historica','poetry','poesia','drama','essays','ensayo',
                       'short stories','cuentos','novels','novela','biography','biografia','manga'}


def register_scope(db, rows):
    """Idempotently register existing catalogue identities, without creating books."""
    with db.cursor() as cursor:
        cursor.executemany('INSERT IGNORE INTO research_work(id,title,author) VALUES(%s,%s,%s)',
                           [row[:3] for row in rows])
        cursor.executemany('''INSERT IGNORE INTO research_job(id,requirement,priority,available)
            VALUES (%s,'local_profile',%s,UTC_TIMESTAMP(6))''',
                           [(identifier, 100 if priority else 75) for identifier, _, _, _, priority in rows])
        inserted = cursor.rowcount
    db.commit()
    return inserted


def _available_fields(records):
    fields = set()
    for requirement, source in records:
        if source.get('conflicts_with') or source.get('injection_detected'):
            continue
        if source.get('character_names') or source.get('character_facts'):
            fields.add('characters')
        if source.get('categories'):
            fields.add('genres')
        if (requirement == 'publication' and re.fullmatch(r'\d{4}', str(source.get('year', '')))
                and (source.get('provider') == 'wikidata' or source.get('publication_scope') == 'original')):
            fields.add('publication')
        if requirement == 'summary' and source.get('description') and source.get('evidence_scope') in {'summary', 'plot'}:
            fields.add('summary')
        if source.get('spoiler_free_summary'):
            fields.add('synopsis')
        values = source.get('fields') or {}
        fields.update(key for key in ('ending', 'themes', 'setting', 'characters') if values.get(key))
        if values.get('genre'):
            fields.add('genres')
        if values.get('synopsis'):
            fields.add('synopsis')
        literary = {fact.get('topic') for fact in source.get('literary_facts', []) if isinstance(fact, dict)}
        fields.update(literary & {'ending', 'themes', 'setting'})
    return fields


def extract_fields(plot, missing, *, fictional=True, scoped_ending=False):
    """Keep explicit assertions and safe openings, with no generative inference."""
    if public_text_has_injection(plot):
        return {}
    fields = {}
    if 'synopsis' in missing:
        opening = excerpt_for_plot(plot)
        if OPENING.match(opening) and 120 <= len(opening) <= 440 and not SPOILER.search(opening):
            fields['synopsis'] = opening
    if fictional and 'characters' in missing:
        roles = _explicit_roles(plot)
        if roles:
            fields['characters'] = sorted({name for name, _ in roles})[:10]
    for start, end in sentence_spans(plot):
        if not 24 <= end-start <= 440:
            continue
        sentence = plot[start:end]
        for name, pattern in (('setting', SETTING), ('themes', THEMES), ('ending', ENDING)):
            if name not in missing or name in fields or (not fictional and name != 'themes'):
                continue
            if (name == 'ending' and not scoped_ending and start < len(plot)*.55) or not pattern.match(sentence):
                continue
            fields[name] = sentence
    return fields


def _store_fields(cursor, identifier, record, fields):
    raw = json.dumps({**record, 'policy': 'litmate-catalogue-incremental-v1', 'fields': fields,
                      'spoiler_fields': ['ending'] if 'ending' in fields else []}, ensure_ascii=False, sort_keys=True)
    cursor.execute('INSERT IGNORE INTO research_evidence(id,requirement,digest,record) VALUES(%s,%s,%s,%s)',
                   (identifier, 'metadata', hashlib.sha256(raw.encode()).hexdigest(), raw))
    return cursor.rowcount


def _insert_fields(cursor, identifier, title, author, article, fields):
    article_id, plot, url, credit, _ = article
    record = {'kind': 'book', 'source': 'CMU Book Summary Dataset', 'provider': 'cmu_books',
              'title': title, 'author': author, 'work_title': title, 'work_author': author,
              'work_id': identifier, 'work_binding_verified': True, 'url': url, 'license_url': LICENSE,
              'dataset_url': DATASET, 'archive_article_id': article_id, 'language': 'en',
              'attribution': {'authors': credit, 'license_url': LICENSE, 'url': url}}
    inserted = _store_fields(cursor, identifier, record, fields)
    if 'characters' in fields:
        cursor.executemany('''INSERT IGNORE INTO cmu_character(article_id,name,narrative_role,evidence)
                              VALUES (%s,%s,%s,%s)''',
                           [(article_id, name, role, passage) for (name, role), passage in
                            _explicit_roles(plot).items() if name in fields['characters']])
    return inserted


def _extract_stored(cursor, identifier, title, author, records, missing, fictional):
    """Derive compact fields from previously admitted, identity-bound Wikipedia records."""
    derived = {}
    for requirement, source in records:
        attribution = source.get('attribution') or {}
        if (not missing or requirement not in {'summary','ending','themes','setting'}
                or source.get('policy') != 'wikipedia-cc-by-sa-4.0-v1'
                or source.get('work_binding_verified') is not True
                or normalize_identity(source.get('work_title')) != normalize_identity(title)
                or not same_author_name(source.get('work_author'), author)
                or attribution.get('url') != source.get('url')
                or not str(attribution.get('revision_id', '')).isdigit()
                or attribution.get('license_url') != 'https://creativecommons.org/licenses/by-sa/4.0/'
                or source.get('injection_detected') or source.get('conflicts_with')):
            continue
        fields = extract_fields(source.get('description', ''), missing, fictional=fictional,
                                scoped_ending=source.get('evidence_scope') == 'ending')
        if fields:
            record = {key: source[key] for key in ('source','provider','url','attribution','license','language')
                      if key in source}
            _store_fields(cursor, identifier, {**record, 'kind':'book','title':title,'author':author,
                          'work_title':title,'work_author':author,'work_id':identifier,
                          'work_binding_verified':True,'original_policy':source['policy']}, fields)
            derived.update(fields)
            missing -= fields.keys()
    return derived


def process_local(db, inventory, allowed, *, limit=64, prioritize=True):
    """Mark a bounded batch only after committing its evidence and follow-up jobs."""
    started = monotonic()
    counts = {'scanned': 0, 'enriched': 0, 'queued': 0, 'fields': {}}
    with db.cursor() as cursor:
        cursor.execute('''SELECT j.id,w.title,w.author FROM research_job j JOIN research_work w ON w.id=j.id
            WHERE j.requirement='local_profile' AND j.available<=UTC_TIMESTAMP(6)
            ORDER BY (j.status='pending') DESC, ((j.priority>=100)=%s) DESC,j.available,j.id LIMIT %s''',
                       (prioritize, limit))
        batch = cursor.fetchall()
        if not batch or not allowed():
            db.rollback()
            return counts
        markers = ','.join(['%s'] * len(batch))
        ids = tuple(row[0] for row in batch)
        cursor.execute(f'''SELECT work_id,article_id,LEFT(original_plot,48000),article_url,credited_to,genres
            FROM cmu_plot WHERE work_id IN ({markers}) AND release_url=%s AND license_url=%s
            AND CHAR_LENGTH(original_plot)>=60 ORDER BY article_id''', (*ids, DATASET, LICENSE))
        articles = {}
        for identifier, *article in cursor:
            articles.setdefault(identifier, []).append(article)
        cursor.execute(f'''SELECT id,requirement,record FROM research_evidence WHERE id IN ({markers})''', ids)
        evidence = {}
        for identifier, requirement, raw in cursor:
            evidence.setdefault(identifier, []).append((requirement, json.loads(raw)))
        cursor.execute(f'''SELECT DISTINCT a.work_id,a.topic,s.record FROM mem_memory_assertions a
            JOIN mem_memory_sources s USING(source_id) WHERE a.work_id IN ({markers})
            AND a.topic IN ('plot','summary','characters','themes','ending','setting')
            AND s.expires_at>UNIX_TIMESTAMP()''', ids)
        for identifier, topic, raw in cursor:
            source = json.loads(raw)
            if source.get('policy') in {'wikipedia-cc-by-sa-4.0-v1','curated-original-v1'}:
                evidence.setdefault(identifier, []).append(('summary' if topic == 'plot' else topic, source))
        completed, jobs, covered_jobs = [], [], []
        for identifier, title, author in batch:
            if monotonic() - started >= 2:
                break
            expected_title, expected_author, genre, priority = inventory.get(identifier, ('', '', '', False))
            if title != expected_title or not same_author_name(author, expected_author):
                completed.append(('outside_inventory', identifier))
                continue
            has = _available_fields(evidence.get(identifier, []))
            wanted = {'synopsis','characters','ending','themes','setting'}
            normalized_genre = normalize_identity(genre)
            fictional = normalized_genre not in NONFICTION
            fields = {}
            if normalized_genre not in GENERIC:
                has.add('genres')
            if plots := articles.get(identifier):
                has.add('summary')
                if len(plots) == 1:
                    fields = extract_fields(plots[0][1], wanted - has, fictional=fictional)
                    if fields:
                        _insert_fields(cursor, identifier, title, author, plots[0], fields)
                    has.update(fields)
            fields.update(_extract_stored(cursor, identifier, title, author, evidence.get(identifier, []),
                                          wanted - has, fictional))
            if fields:
                counts['enriched'] += 1
                for key in fields:
                    counts['fields'][key] = counts['fields'].get(key, 0) + 1
                has.update(fields)
            for requirement, weight in PRIORITIES.items():
                if requirement in has:
                    covered_jobs.append(('local_evidence', identifier, requirement))
                elif not fictional and requirement in {'characters', 'setting', 'ending'}:
                    covered_jobs.append(('not_applicable', identifier, requirement))
                else:
                    jobs.append((identifier, requirement, weight + 6 * priority))
            completed.append(('scanned', identifier))
        if completed and allowed():
            if jobs:
                cursor.executemany('''INSERT IGNORE INTO research_job(id,requirement,priority,available)
                                       VALUES (%s,%s,%s,UTC_TIMESTAMP(6))''', jobs)
                counts['queued'] = cursor.rowcount
                cursor.executemany('''UPDATE research_job SET status='pending',attempts=1,
                    outcome='alternate_queued',available=UTC_TIMESTAMP(6)
                    WHERE id=%s AND requirement=%s AND status='review' AND priority<=%s
                    AND outcome IN ('empty','no_evidence','timeout','rate_limited','cooldown',
                                    'unavailable','invalid_response')''', jobs)
                counts['queued'] += cursor.rowcount
            if covered_jobs:
                cursor.executemany('''UPDATE research_job SET status='done',outcome=%s,token=NULL
                    WHERE id=%s AND requirement=%s AND status IN ('pending','review')''', covered_jobs)
            # Local checkpoints are never leased. Keep their review count in token
            # so external retry counters retain their meaning. Old rows count once.
            cursor.executemany('''UPDATE research_job SET
                 token=CONCAT('scan:',CASE WHEN outcome='scanned'
                     THEN GREATEST(COALESCE(CAST(SUBSTRING(token,6) AS UNSIGNED),0),1)+1 ELSE 1 END),
                 status='done',outcome=%s,
                 available=UTC_TIMESTAMP(6)+INTERVAL 7 DAY WHERE id=%s AND requirement='local_profile' ''', completed)
            counts['scanned'] = sum(outcome == 'scanned' for outcome, _ in completed)
            db.commit()
        else:
            db.rollback()
            counts = {'scanned': 0, 'enriched': 0, 'queued': 0, 'fields': {}}
    return counts


def _fetch(work, requirement, strategy, article):
    if strategy == 'wiki_title' or requirement in {'ending', 'setting'} and strategy == 'wikipedia':
        from .literary_search import search_wikipedia

        query = _bibliographic_query(work, 'wikipedia')
        title = query[:query.rfind('"')+1]
        cue = {'summary': 'argumento', 'ending': 'desenlace', 'setting': 'trama',
               'themes': 'temas'}[requirement]
        if strategy == 'wiki_title':
            return search_wikipedia(f'{title} {cue}', languages=('en', 'es'))
        return search_wikipedia(f'{query} {cue}')
    if strategy == 'wikidata_en':
        return _fetch_public_metadata({**work, 'language': 'en'}, 'wikidata', requirement=requirement)
    if strategy == 'wikidata' and article:
        from .mysql_research import _linked_wikidata

        try:
            if linked := _linked_wikidata(article, work):
                return linked[0]
        except (OSError, TimeoutError, ValueError):
            pass
    return _fetch_public_metadata(work, strategy, requirement=requirement)


def _admit(work, requirement, sources):
    projected = []
    for original in sources[:8]:
        source = _projection(original, work)
        if not source:
            continue
        if requirement == 'genres' and source.get('provider') == 'openlibrary':
            # Arbitrary subject headings are not genre assertions.
            genres = [label for label in source.get('categories', [])
                      if normalize_identity(label) in OPEN_LIBRARY_GENRES]
            if not genres:
                continue
            source = {**source, 'categories': genres, 'description': 'Open Library: ' + ', '.join(genres) + '.'}
        if requirement == 'characters' and source.get('provider') == 'wikidata':
            names = list(dict.fromkeys(fact['name'] for fact in source.get('character_facts', [])
                                       if fact.get('name')))
            if names:
                projected.append({**source, 'character_names': names[:10]})
                continue
        if requirement in {'setting', 'themes', 'ending'}:
            if source.get('provider') != 'wikipedia':
                continue
            text = source.get('description', '').strip()
            fields = extract_fields(text, {requirement}, scoped_ending=source.get('evidence_scope') == 'ending')
            if requirement not in fields and requirement in {'themes', 'ending'}:
                # A published section can document the field without starting
                # with a formula such as "The main themes are". The adapter
                # labels a fact only when it identifies that section, and the
                # projection already verified its text and attribution.
                passage = next((fact['evidence'] for fact in source.get('literary_facts', [])
                                if fact.get('topic') == requirement
                                and 35 <= len(fact.get('evidence', '')) <= 440), '')
                if passage:
                    fields[requirement] = passage
            if requirement in fields:
                projected.append({**source, 'fields': fields,
                                  'spoiler_fields': ['ending'] if requirement == 'ending' else []})
        elif _covers_requirement(work, [work], [source], requirement):
            if requirement == 'summary' and any(fact.get('topic') == 'plot'
                                               for fact in source.get('literary_facts', [])):
                source = {**source, 'evidence_scope': 'summary'}
            projected.append(source)
    return projected


def _claim_scoped(db, preferred):
    with db.cursor() as cursor:
        cursor.execute('''SELECT j.id,j.requirement,j.attempts,w.title,w.author
            FROM research_job j JOIN research_job s ON s.id=j.id AND s.requirement='local_profile'
            JOIN research_work w ON w.id=j.id
            WHERE j.status IN ('pending','running') AND j.available<=UTC_TIMESTAMP(6)
            AND s.status='done' AND s.outcome='scanned' AND j.requirement IN
                ('summary','publication','genres','characters','ending','themes','setting')
            ORDER BY (j.requirement=%s) DESC,j.priority DESC,j.available,j.id
            LIMIT 1 FOR UPDATE OF j SKIP LOCKED''', (preferred,))
        job = cursor.fetchone()
        if not job:
            db.commit()
            return None
        token = uuid.uuid4().hex
        cursor.execute('''UPDATE research_job SET status='running',token=%s,attempts=attempts+1,
            available=UTC_TIMESTAMP(6)+INTERVAL 90 SECOND WHERE id=%s AND requirement=%s''', (token, *job[:2]))
    db.commit()
    return (*job, token)


def process_external(connect, inventory, allowed, *, preferred=''):
    """One network job per cycle, with durable alternate strategies and a retry ceiling."""
    if not allowed():
        return {'status': 'paused'}
    start = monotonic()
    with connect() as db:
        job = _claim_scoped(db, preferred)
        if not job:
            return {'status': 'idle'}
        identifier, requirement, attempts, title, author, token = job
        work = {'work_id': identifier, 'title': title, 'author': author, 'kind': 'book'}
        covered = _locally_covered(db, work, requirement)
        article = None
        if not covered and requirement in {'publication', 'characters', 'genres'} and attempts == 0:
            from .mysql_research import _archived_article

            article = _archived_article(db, work)
    identity = inventory.get(identifier)
    plan = PLANS[requirement]
    strategy = plan[min(attempts, len(plan)-1)]
    records = []
    if not identity or title != identity[0] or not same_author_name(author, identity[1]):
        outcome, state, strategy = 'outside_inventory', 'review', 'catalogue'
    elif covered:
        outcome, state, strategy = 'verified', 'done', 'catalogue'
    elif not allowed():
        with connect() as db:
            with db.cursor() as cursor:
                cursor.execute('''UPDATE research_job SET status='pending',token=NULL,
                    attempts=GREATEST(attempts-1,0),available=UTC_TIMESTAMP(6)
                    WHERE id=%s AND requirement=%s AND token=%s''', (identifier, requirement, token))
            db.commit()
        return {'status': 'paused'}
    else:
        try:
            with research_scope(2, 8, 1), request_budget(monotonic()+8):
                found = _fetch(work, requirement, strategy, article)
            records = _admit(work, requirement, found)
            status = getattr(found, 'status', 'ok' if found else 'empty')
            outcome = 'verified' if records else 'no_evidence' if status in {'ok', 'partial'} else status
        except (OSError, TimeoutError, ValueError) as exc:
            outcome = error_status(exc)
        if outcome == 'verified':
            state = 'done'
        elif attempts + 1 < len(plan) or attempts == len(plan)-1 and outcome in TRANSIENT:
            state = 'pending'
        else:
            state, outcome = 'review', 'exhausted_' + outcome[:22]
    with connect() as db:
        changed = _finish_job(db, job, records, outcome, state, strategy, True, round(monotonic()-start, 3))
        if changed and requirement == 'summary':
            with db.cursor() as cursor:
                cursor.execute('''UPDATE research_job SET available=UTC_TIMESTAMP(6)
                    WHERE id=%s AND requirement='local_profile' AND status='done' ''', (identifier,))
            db.commit()
    return {'status': outcome if changed is not None else 'expired_lease', 'provider': strategy,
            'requirement': requirement, 'new_sources': changed or 0}
