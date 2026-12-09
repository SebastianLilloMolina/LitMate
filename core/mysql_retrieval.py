"""Lexical RAG on the licensed MySQL corpus, independent of SQLite indexes."""
import json
import re

from django.conf import settings
from django.db import DatabaseError, connections

from .literary_corpus import DATASET, LICENSE, POLICY
from .literary_identity import normalize_identity
from .literary_web import public_text_has_injection


_STOP = frozenset('recuerdo libro historia novela personaje donde sobre cerca quien ejemplo the from with about that story book named character'.split())


def catalogue_ids_for_alias(title):
    """Return editions explicitly linked to a verified corpus alias."""
    alias = getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', '')
    key = normalize_identity(title[:220])
    if not alias or len(key) < 4:
        return []
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute("""SELECT DISTINCT CAST(e.record->>'$.catalogue_id' AS UNSIGNED)
                FROM mem_memory_aliases a JOIN research_evidence e
                ON e.id=a.work_id AND e.requirement='metadata'
                WHERE a.title_key=%s AND e.record->>'$.policy'='cmu-catalogue-pointer-v1'
                AND e.record->'$.work_binding_verified'=CAST('true' AS JSON)
                LIMIT 20""", (key,))
            return [identifier for identifier, in cursor if identifier]
    except DatabaseError:
        return []


def _sources(row, passage):
    work_id,title,author,url,credited,_ = row[:6]
    if not passage or public_text_has_injection(passage):
        return []
    attribution = {'authors':credited,'title':title,'url':url,'license_url':LICENSE,
                   'dataset_url':DATASET,'changes':'Selección literal del argumento archivado'}
    pair = {'title':title,'author':author,'work_id':work_id,'source':'CMU Book Summary Dataset',
            'url':url,'memory_verified':True,'kind':'book','license':'CC-BY-SA-3.0-US'}
    if len(row) > 6 and row[6]:
        data = row[6]
        try:
            genres = json.loads(data) if isinstance(data, (str, bytes)) else data
        except (TypeError, ValueError):
            genres = {}
        if isinstance(genres, dict):
            pair['categories'] = [value for value in genres.values() if isinstance(value, str)][:20]
    source = {**pair,'kind':'web','author':'Fuente web','work_title':title,'work_author':author,
              'work_binding_verified':True,'policy':POLICY,'language':'en','description':passage,
              'evidence_scope':'summary','attribution':attribution,
              'read_mode':'extracto literal del argumento archivado en inglés'}
    return [pair,source]


def _passage(plot, terms):
    from .mysql_translation import excerpt_for_plot, sentence_spans
    if not terms:
        return excerpt_for_plot(plot)
    plot = plot[:48_000].rstrip()
    spans = list(sentence_spans(plot))
    best = (0,0,0,'')
    for position,(start,_) in enumerate(spans):
        for _,right in spans[position:position+3]:
            if not 35<=right-start<=750:
                continue
            passage = plot[start:right]
            score = len(set(normalize_identity(passage).split()) & terms)
            best = max(best,(score,start*-1,(right-start)*-1,passage))
    return best[-1] if best[0] else ''


def _narrative_passage(plot):
    """Pair the premise with a later passage, leaving the ending out."""
    from .mysql_semantic import cmu_excerpt
    from .mysql_translation import sentence_spans

    opening = _passage(plot, set()) or cmu_excerpt(plot)
    if not opening or len(plot) < 1000:
        return opening
    for start, end in sentence_spans(plot):
        if start >= len(plot) * .34 and end <= len(plot) * .70 and 90 <= end - start <= 440:
            later = plot[start:end]
            if not public_text_has_injection(later):
                return opening + '\n\n' + later
    return opening


def _ending_passage(plot, *, include_unclassified=False):
    """Select a verifiable ending cue within the last part of a licensed summary."""
    from .mysql_translation import sentence_spans

    plot = plot.rstrip()
    spans = list(sentence_spans(plot))
    for index in range(len(spans) - 1, -1, -1):
        start, end = spans[index]
        if start < len(plot) * .55:
            break
        sentence = plot[start:end].strip()
        if not 35 <= len(sentence) <= 450 or not re.match(
                r'^(?:in the end|at the end|finally|the novel ends|the story ends|'
                r'the book ends|the final scene|ultimately|al final|finalmente|'
                r'en el desenlace|la novela termina|la historia termina)\b', normalize_identity(sentence)):
            continue
        _, following_end = spans[min(index + 2, len(spans) - 1)]
        passage = plot[start:following_end].strip()
        if len(passage) <= 750 and not public_text_has_injection(passage):
            return passage, sentence
        if not public_text_has_injection(sentence):
            return sentence, sentence
    # Typical summaries conclude without a marker. Supply complete last
    # sentences for evaluation, but do not label them as a verified ending.
    if not include_unclassified:
        return '', ''
    tail = [(start, end) for start, end in spans if start >= len(plot) * .55
            and 35 <= end - start <= 450][-3:]
    if tail:
        end = tail[-1][1]
        start = next((start for start, _ in tail if end - start <= 750), end)
        passage = plot[start:end].strip()
        if len(passage) >= 55 and not public_text_has_injection(passage):
            return passage, ''
    return '', ''


_COLUMNS = ('w.work_id,w.title,w.author,p.article_url,p.credited_to,p.original_plot,p.genres '
            'FROM cmu_plot p JOIN bibliographic_work w USING(work_id) ')


def _passage_provenance(source):
    return (source.get('url'), source.get('policy'), source.get('license'),
            source.get('evidence_scope'), source.get('work_binding_verified'))


def merge_ranked(*collections):
    """Fuse ranks by verified work while retaining complementary proof."""
    scores, records = {}, {}
    for collection in collections:
        positions = {}
        for source in collection:
            identity = source['work_id']
            positions.setdefault(identity, len(positions) + 1)
            key = (source['kind'], source.get('description', ''),
                   _passage_provenance(source) if source['kind'] == 'web' else ())
            records.setdefault(identity, {}).setdefault(key, source)
        for identity, rank in positions.items():
            scores[identity] = scores.get(identity, 0) + 1 / (8 + rank)
    ordered = sorted(scores, key=scores.get, reverse=True)
    fused = []
    for identity in ordered:
        sources = records[identity].values()
        for source in sources:
            passage = source.get('description')
            if (source['kind'] == 'web' and source.get('policy') == POLICY
                    and source.get('memory_verified') is True and source.get('url') and passage
                    and any(other['kind'] == 'web' and other.get('memory_verified') is True
                            and _passage_provenance(other) == _passage_provenance(source)
                            and len(other.get('description') or '') > len(passage)
                            and passage in other['description'] for other in sources)):
                continue
            fused.append(source)
    return fused


def _lexical_rows(alias, query):
    with connections[alias].cursor() as cursor:
        cursor.execute('SELECT '+_COLUMNS+
            'WHERE p.release_url=%s AND p.license_url=%s AND MATCH(p.original_plot) AGAINST(%s) '
            'ORDER BY MATCH(p.original_plot) AGAINST(%s) DESC,p.article_id LIMIT 6',
            (DATASET, LICENSE, query, query))
        return cursor.fetchall()


def mysql_rag_candidates(query, *, expand_recall=False):
    alias = getattr(settings,'LITMATE_MYSQL_RESEARCH_ALIAS','')
    if not alias:
        return []
    from .books_google import public_query
    query = public_query(query)
    terms = set(dict.fromkeys(term for term in re.findall(r'\w{4,}',normalize_identity(query))
                              if term not in _STOP))
    if not 1<=len(terms)<=18:
        return []
    try:
        rows = _lexical_rows(alias, query)
    except DatabaseError:
        rows = []
    lexical = [item for row in rows for item in _sources(row, _passage(row[5], terms))]
    if not expand_recall:
        return lexical

    from .literary_research import _clues
    from .recall_vocabulary import query_terms
    expanded = query_terms(_clues(query))
    if not expanded:
        return lexical
    try:
        rows = _lexical_rows(alias, ' '.join(expanded))
    except DatabaseError:
        return lexical
    bilingual = [item for row in rows for item in _sources(row, _passage(row[5], set(expanded)))]
    return merge_ranked(lexical, bilingual)


def _indexed_research_plot(db, work):
    from urllib.parse import urlsplit

    from .literary_identity import same_author_name

    identifier, title, author = work[:3]
    with db.cursor() as cursor:
        cursor.execute('''SELECT record FROM research_evidence WHERE id=%s AND requirement='summary'
                          ORDER BY incorporated DESC LIMIT 8''', (identifier,))
        records = cursor.fetchall()
    for raw, in records:
        source = json.loads(raw)
        site = urlsplit(source.get('url', '')).hostname
        passage = source.get('description', '')
        attribution = source.get('attribution') or {}
        if (source.get('policy') != 'wikipedia-cc-by-sa-4.0-v1' or source.get('provider') != 'wikipedia'
                or source.get('kind') != 'web' or site not in {'es.wikipedia.org', 'en.wikipedia.org'}
                or source.get('work_binding_verified') is not True or source.get('work_title') != title
                or not same_author_name(source.get('work_author'), author)
                or attribution.get('url') != source.get('url')
                or not str(attribution.get('revision_id', '')).isdigit()
                or attribution.get('license_url') != 'https://creativecommons.org/licenses/by-sa/4.0/'
                or source.get('conflicts_with') or source.get('injection_detected')
                or len(passage) < 60 or public_text_has_injection(passage)):
            continue
        if not any(isinstance(fact, dict) and fact.get('topic') in {'plot', 'summary'}
                   and len(fact.get('evidence', '')) >= 30 and fact['evidence'] in passage
                   for fact in source.get('literary_facts', [])):
            continue
        card = {'kind': 'book', 'work_id': identifier, 'title': title, 'author': author,
                'url': source['url'], 'source': 'Wikipedia', 'memory_verified': True}
        return [card, {**source, 'work_id': identifier, 'memory_verified': True, 'evidence_scope': 'summary'}]
    return []


def exact_plot_sources(title, author, *, ending=False, aspect='', include_unclassified=False):
    alias = getattr(settings,'LITMATE_MYSQL_RESEARCH_ALIAS','')
    if not alias:
        return []
    from .mysql_quick_answers import _matches
    db = connections[alias]
    try:
        matches = _matches(db,title,author)
        if len(matches)!=1:
            return []
        with db.cursor() as cursor:
            cursor.execute('SELECT '+_COLUMNS+
                           'WHERE p.work_id=%s AND p.release_url=%s AND p.license_url=%s '
                           'ORDER BY p.article_id LIMIT 1',(matches[0][0],DATASET,LICENSE))
            row = cursor.fetchone()
        if not row:
            return _indexed_research_plot(db, matches[0]) if not ending else []
    except DatabaseError:
        return []
    if not ending:
        terms = {term for term in normalize_identity(aspect).split() if len(term) >= 4 and term not in _STOP}
        passage = _passage(row[5], terms) if terms else ''
        return _sources(row, passage or _narrative_passage(row[5]))
    passage, proof = _ending_passage(row[5], include_unclassified=include_unclassified)
    records = _sources(row, passage)
    if records and proof:
        records[-1]['literary_facts'] = [{'topic': 'ending', 'type': 'ending', 'evidence': proof}]
        records[-1]['read_mode'] = 'pasaje del desenlace del argumento archivado en inglés'
    elif records:
        records[-1]['read_mode'] = 'tramo final del argumento archivado en inglés'
    return records
