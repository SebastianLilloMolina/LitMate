"""Exact native-MySQL answers for a configured catalogue candidate."""
import json
import re
from dataclasses import asdict
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, connections

from .literary_ai import ChatResult, canonical_sources, compound_literary_request, has_excerpt, requires_exact_text
from .literary_identity import normalize_identity, same_author_name
from .literary_language import request_text


_PUBLICATION = re.compile(r'^(?:y )?(?:(?:en qu[eé] a[ñn]o|cu[aá]ndo) (?:se public[oó]|fue publicad[oa])'
                          r'|de qu[eé] a[ñn]o es)(?: (.{2,200}))?$', re.I)
_GENRE = re.compile(r'^(?:y )?(?:de qu[eé] g[eé]nero es|qu[eé] g[eé]nero tiene'
                    r'|a qu[eé] g[eé]nero pertenece|cu[aá]l es el g[eé]nero(?: de)?)(?: (.{2,200}))?$', re.I)


def _extract_title(expression):
    title, separator, byline = expression.partition(', de ')
    if not separator:
        parts = re.fullmatch(r'(.{2,175}) de ([A-ZÁÉÍÓÚÑ][\w.\-]+(?: [A-ZÁÉÍÓÚÑ][\w.\-]+){1,5})', title)
        if parts:
            return parts[1].strip(' «»"'), parts[2]
    return title.strip(' «»"'), byline.strip() if separator else ''


def _matches(db, title, author):
    key = normalize_identity(title)
    with db.cursor() as cursor:
        cursor.execute("""SELECT w.id,w.title,w.author FROM research_work w JOIN (
            SELECT work_id FROM bibliographic_work WHERE title_key=%s
            UNION SELECT work_id FROM mem_memory_aliases WHERE title_key=%s
            ) matched ON matched.work_id=w.id LIMIT 12""",(key,key))
        matches = [row for row in cursor.fetchall() if not author or same_author_name(author, row[2])]
        if matches:
            return matches
        # An approved public source can introduce a title before the catalogue
        # or its alias index has a corresponding edition.
        cursor.execute("""SELECT w.id,w.title,w.author FROM research_work w
            WHERE w.title COLLATE utf8mb4_0900_ai_ci=%s AND EXISTS (
                SELECT 1 FROM research_evidence e WHERE e.id=w.id AND e.requirement='metadata'
                AND JSON_UNQUOTE(JSON_EXTRACT(e.record,'$.kind'))='book'
                AND (JSON_UNQUOTE(JSON_EXTRACT(e.record,'$.provider')) IN ('wikidata','openlibrary','gutenberg')
                    OR (JSON_UNQUOTE(JSON_EXTRACT(e.record,'$.policy'))='curated-original-v1'
                        AND JSON_UNQUOTE(JSON_EXTRACT(e.record,'$.indexing_authorized'))='true'))
            ) LIMIT 12""", (title,))
        return [row for row in cursor.fetchall() if normalize_identity(row[1]) == key
                and (not author or same_author_name(author, row[2]))]


def _edition_year(db, work):
    with db.cursor() as cursor:
        cursor.execute("SELECT record FROM research_evidence WHERE id=%s AND requirement='publication' LIMIT 15",(work[0],))
        records = [json.loads(row[0]) for row in cursor]
        if not records:
            records = _linked_publication_records(cursor, work)
    years = {item['year'] for item in records if item.get('provider')=='wikidata'
             and re.fullmatch(r'\d{4}',str(item.get('year',''))) and item['year'] in item.get('description','')}
    title, author = work[1:]
    if len(years) == 1:
        year, = years
        source = next(item for item in records if item.get('year')==year and item.get('provider')=='wikidata')
        text = f'Wikidata registra **{year}** como año de publicación de **{title}**, de **{author}**.'
        return _result(work, source, text, intent='analysis')
    if years:
        return None
    imported = [source for source in records if source.get('policy') == 'litmate-bulk-publication-v1'
                and source.get('work_binding_verified') is True and source.get('work_title') == title
                and same_author_name(source.get('work_author'), author)
                and re.fullmatch(r'\d{4}', str(source.get('year', '')))]
    scopes = {
        'original': 'La referencia bibliográfica sitúa la primera publicación de',
        'first_recorded': 'Open Library registra como primera fecha disponible de',
        'corpus_year': 'El corpus de-Corp asigna como año bibliográfico de',
    }
    for scope, label in scopes.items():
        scoped = [source for source in imported if source.get('publication_scope') == scope]
        if len({source['year'] for source in scoped}) == 1:
            source = scoped[0]
            if scope == 'original' and source.get('verification_url'):
                source = {**source, 'url': source['verification_url']}
            text = f'{label} **{title}**, de **{author}**, el año **{source["year"]}**.'
            if scope != 'original':
                text += ' La referencia disponible puede corresponder a una edición posterior o a una fecha estimada.'
            return _result(work, source, text, intent='analysis', partial=scope != 'original')
    from .literary_corpus import DATASET, LICENSE
    with db.cursor() as cursor:
        cursor.execute("""SELECT DISTINCT LEFT(release_date,4),release_author
            FROM cmu_plot WHERE work_id=%s AND release_url=%s AND license_url=%s
                AND release_date IS NOT NULL""", (work[0],DATASET,LICENSE))
        archived = {year for year, writer in cursor.fetchall()
                    if year.isascii() and year.isdecimal() and 0 < int(year) <= 2012 and same_author_name(author,writer)}
    if len(archived) != 1:
        return None
    year, = archived
    text = (f'El corpus de Carnegie Mellon registra **{year}** como año de **{title}**, de **{author}**. '
            'Ese dato bibliográfico requiere otra fuente para confirmar que corresponde a la primera edición.')
    return _result(work, {'kind':'web','title':title,'author':'Fuente web','url':DATASET,
                          'source':'CMU Book Summary Dataset','description':text,'license':'CC-BY-SA-3.0-US'},
                   text, intent='analysis', partial=True)


def _linked_publication_records(cursor, work):
    """A shared Wikidata identifier joins translated titles to the same work."""
    cursor.execute("SELECT record FROM research_evidence WHERE id=%s AND requirement='metadata' LIMIT 15", (work[0],))
    urls = {source['url'] for (payload,) in cursor if (source := json.loads(payload)).get('provider') == 'wikidata'
            and source.get('kind') == 'book' and same_author_name(work[2], source.get('author'))
            and re.fullmatch(r'https://www\.wikidata\.org/wiki/Q[1-9]\d*', source.get('url',''))}
    if len(urls) != 1:
        return []
    url, = urls
    cursor.execute("""SELECT record FROM research_evidence WHERE requirement='publication'
        AND JSON_UNQUOTE(JSON_EXTRACT(record,'$.url'))=%s LIMIT 24""", (url,))
    return [source for (payload,) in cursor if (source := json.loads(payload)).get('provider') == 'wikidata'
            and source.get('work_binding_verified') is True
            and same_author_name(work[2], source.get('work_author'))]


def _authority_records(db, work, requirement):
    with db.cursor() as cursor:
        cursor.execute("""SELECT record FROM research_evidence WHERE id=%s AND requirement=%s
            ORDER BY incorporated DESC LIMIT 12""", (work[0],requirement))
        records = [json.loads(row[0]) for row in cursor.fetchall()]
    return [item for item in records if item.get('provider')=='wikidata' and item.get('work_binding_verified')
            and item.get('work_title')==work[1] and same_author_name(item.get('work_author'),work[2])
            and re.fullmatch(r'https://www\.wikidata\.org/wiki/Q[1-9][0-9]+',item.get('url',''))]


def _registered_characters(db, work):
    from .literary_web import public_text_has_injection

    for source in _authority_records(db,work,'characters'):
        names = list(dict.fromkeys(name for name in source.get('character_names',[])
                      if isinstance(name,str) and 2 <= len(name) <= 100
                      and any(char.isalpha() for char in name) and not public_text_has_injection(name)))[:10]
        if names:
            text = f'Wikidata registra estos personajes para **{work[1]}**: ' + ', '.join(names) + '.'
            return _result(work,source,text,intent='analysis',partial=True)
    return None


def _character_answer(db, work, task):
    from .literary_corpus import DATASET, LICENSE
    from .literary_web import public_text_has_injection

    role_names = {'protagonist':'Protagonista','antagonist':'Antagonista','main character':'Personaje principal'}
    with db.cursor() as cursor:
        cursor.execute("""SELECT p.article_url,p.original_plot,c.name,c.narrative_role,c.evidence
            FROM cmu_plot p JOIN cmu_character c USING(article_id)
            WHERE p.work_id=%s AND p.release_url=%s AND p.license_url=%s
            ORDER BY p.article_id,c.name LIMIT 8""",(work[0],DATASET,LICENSE))
        rows = cursor.fetchall()
    valid = [(url,name,role,proof) for url,plot,name,role,proof in rows
             if role in role_names and (task!='protagonist' or role=='protagonist')
             and proof in plot and name in proof and role in proof and not public_text_has_injection(proof)]
    if not valid:
        return None
    url,name,role,proof = valid[0]
    title,author=work[1:]
    result = _result(work,{'kind':'web','title':title,'author':'Fuente web','url':url,
                           'description':proof,'source':'CMU Book Summary Dataset','license':'CC-BY-SA-3.0-US',
                           'work_title':title,'work_author':author,'work_binding_verified':True},
                     f'**{name}** · {role_names[role]} de **{title}**.',intent='analysis',partial=True)
    if result is not None:
        result.text += f'\nWikipedia contributors · CC BY-SA 3.0 US: {LICENSE}\nCorpus: {DATASET}'
    return result


def _genre_answer(db,work):
    from .literary_corpus import DATASET, LICENSE

    with db.cursor() as cursor:
        cursor.execute("""SELECT article_url,genres FROM cmu_plot WHERE work_id=%s AND release_url=%s
            AND license_url=%s AND JSON_LENGTH(genres)>0 ORDER BY article_id LIMIT 1""",
            (work[0],DATASET,LICENSE))
        row=cursor.fetchone()
    if not row:
        return _catalogue_genre(work)
    genres = json.loads(row[1])
    if not isinstance(genres,dict):
        return None
    labels=list(dict.fromkeys(label for label in genres.values() if isinstance(label,str)
                              and re.fullmatch(r'[\w \-./]{2,100}',label)))[:5]
    if not labels:
        return None
    translations={'Science Fiction':'ciencia ficción','Science fiction':'ciencia ficción',
                  'Novel':'novela','Fiction':'ficción','Speculative fiction':'ficción especulativa',
                  'Fantasy':'fantasía','Historical novel':'novela histórica','Mystery':'misterio'}
    title,author=work[1:]
    listed=', '.join(translations.get(label,label) for label in labels)
    return _result(work,{'kind':'book','title':title,'author':author,'url':row[0],
                        'description':', '.join(labels),'source':'CMU Book Summary Dataset'},
                   f'En el corpus bibliográfico, **{title}** aparece con estas categorías: {listed}.',intent='analysis')


def _catalogue_genre(work):
    from .models import Libro

    _, title, author = work
    books = Libro.objects.filter(titulo__iexact=title).values_list(
        'titulo', 'autor__nombre', 'genero', 'sinopsis')[:12]
    candidates = [(genre, link[0]) for stored_title, writer, genre, text in books
                  if normalize_identity(stored_title) == normalize_identity(title)
                  and same_author_name(author, writer)
                  and normalize_identity(genre) not in {'', 'sin clasificar'}
                  and (link := re.search(
                      r'https://(?:www\.gutenberg\.org/ebooks/[1-9]\d*|openlibrary\.org/works/OL[1-9]\d*W)\b',
                      text or ''))]
    if len({genre for genre, _ in candidates}) != 1:
        return None
    genre, url = candidates[0]
    return _result(work, {'kind':'book', 'title':title, 'author':author, 'url':url,
                          'description':genre, 'source':'Catálogo LitMate'},
                   f'El catálogo clasifica **{title}**, de **{author}**, en **{genre}**.',
                   intent='analysis')


def _translated_plot(db, work):
    from .literary_corpus import DATASET, POLICY, LICENSE
    from .mysql_translation import content_hash
    from .literary_web import public_text_has_injection

    with db.cursor() as cursor:
        cursor.execute("""SELECT p.article_url,p.original_plot,p.credited_to,t.source_sha,t.source_excerpt,t.translated
            FROM cmu_plot p JOIN cmu_translation t USING(article_id)
            JOIN cmu_translation_review v ON v.article_id=t.article_id AND v.source_sha=t.source_sha
                AND v.language=t.language AND v.text_sha=SHA2(t.translated,256)
            WHERE p.work_id=%s AND t.status='reviewed' AND t.language='es'
            AND p.license_url=%s AND p.release_url=%s ORDER BY v.reviewed_at DESC LIMIT 1""",
            (work[0],LICENSE,DATASET))
        row = cursor.fetchone()
    if not row:
        return None
    url, plot, credited, digest, excerpt, translated = row
    if (not translated or len(translated)>620 or not excerpt or excerpt not in plot
            or content_hash(excerpt)!=digest or public_text_has_injection(translated)):
        return None
    title, author = work[1:]
    result = _result(work, {
        'kind':'web','title':title,'author':'Fuente web','source':'CMU Book Summary Dataset',
        'url':url,'description':translated,'policy':POLICY,'license':'CC-BY-SA-3.0-US',
        'work_title':title,'work_author':author,'work_binding_verified':True,'evidence_scope':'summary',
        'read_mode':'traducción revisada del fragmento inicial','language':'es',
        'attribution':{'authors':credited,'url':url,'license_url':LICENSE,'dataset_url':DATASET,
                       'title':title,'changes':'Traducción al español del fragmento inicial'},
    }, translated, intent='summary', partial=True)
    if result is not None:
        result.text += f'\n{credited}. Traducción del fragmento inicial · CC BY-SA 3.0 US: {LICENSE}\nCorpus: {DATASET}'
    return result


def _researched_plot(db, work):
    from .literary_web import public_text_has_injection

    with db.cursor() as cursor:
        cursor.execute("""SELECT record FROM research_evidence WHERE id=%s AND requirement='summary'
            ORDER BY incorporated DESC LIMIT 8""", (work[0],))
        sources = [json.loads(item[0]) for item in cursor.fetchall()]
    title, author = work[1:]
    for source in sources:
        url = source.get('url', '')
        attribution = source.get('attribution', {})
        if (source.get('policy') == 'curated-original-v1' and source.get('provider') == 'curated'
                and source.get('indexing_authorized') is True and source.get('spoiler_free_summary') is True
                and source.get('work_binding_verified') is True and source.get('work_title') == title
                and same_author_name(source.get('work_author'), author)):
            summary = source.get('description', '')
            if 55 <= len(summary) <= 440 and not public_text_has_injection(summary):
                return _result(work, source, f'**{title}**, de **{author}**. {summary}', intent='summary')
        if (urlsplit(url).hostname != 'es.wikipedia.org'
                or source.get('policy') != 'wikipedia-cc-by-sa-4.0-v1'
                or source.get('work_title') != title or source.get('work_author') != author
                or not source.get('work_binding_verified')
                or attribution.get('url') != url or not str(attribution.get('revision_id', '')).isdigit()
                or attribution.get('license_url') != 'https://creativecommons.org/licenses/by-sa/4.0/'):
            continue
        descriptions = [
            fact.get('evidence', '') for fact in source.get('literary_facts', [])
            if fact.get('topic') in {'plot', 'summary'}
            and fact.get('evidence', '') in source.get('description', '')
        ]
        text = next((item for item in descriptions if 55 <= len(item) <= 620
                     and not public_text_has_injection(item)), '')
        if text:
            return _result(work, source, f'**{title}**, de **{author}**. '
                f'Este fragmento documenta parte de la trama:\n\n{text}\n\n'
                'Wikipedia contributors · CC BY-SA 4.0: https://creativecommons.org/licenses/by-sa/4.0/',
                intent='summary', partial=True)
    return None


def _plot_epoch(work_id):
    return f'litmate:public-plot:revision:{work_id}'


def invalidate_plot(work_id):
    """Deja caducar los resultados previos sin invalidar todas las obras."""
    if work_id:
        try:
            cache.set(_plot_epoch(work_id), uuid4().hex, timeout=3600)
        except Exception:
            pass


def _public_reviewed_plot(db, work, *, cacheable):
    """Reutiliza sólo evidencia nativa aprobada en español de la misma obra."""
    key = None
    if cacheable:
        try:
            from .bibliographic_repository import digest

            version = cache.get(_plot_epoch(work[0])) or ''
            key = 'litmate:public-plot:es:v1:' + digest(db.alias, *work, version)
            payload = cache.get(key)
            if isinstance(payload, dict):
                result = ChatResult(**payload)
                result.diagnostics['public_evidence_cache_hit'] = True
                return result
        except Exception:
            key = None
    result = _translated_plot(db, work) or _researched_plot(db, work)
    if result is not None and key is not None:
        try:
            cache.add(key, asdict(result), timeout=120)
        except Exception:
            pass
    return result


def _original_plot(db, work):
    """Prepare a scoped opening from MySQL for checked language presentation."""
    from .literary_corpus import DATASET, LICENSE
    from .mysql_retrieval import _sources
    from .mysql_translation import excerpt_for_plot, sentence_spans

    with db.cursor() as cursor:
        cursor.execute("""SELECT w.work_id,w.title,w.author,p.article_url,p.credited_to,p.original_plot
            FROM cmu_plot p JOIN bibliographic_work w USING(work_id)
            WHERE p.work_id=%s AND p.release_url=%s AND p.license_url=%s
            ORDER BY p.article_id LIMIT 2""", (work[0], DATASET, LICENSE))
        records = cursor.fetchall()
    if len(records) != 1:
        return None
    row, = records
    story = row[-1].lstrip()
    excerpt = excerpt_for_plot(story)
    if not excerpt:
        first_sentence = next(sentence_spans(story[:660]), None)
        if first_sentence and 60 <= first_sentence[1] <= 620:
            excerpt = story[:first_sentence[1]]
    sources = _sources(row, excerpt)
    if not sources:
        return None
    source = sources[-1]
    text = (f'**{work[1]}**, de **{work[2]}**.\n\n'
            f'{excerpt}\n\n'
            f'{row[4]} · CC BY-SA 3.0 US: {LICENSE}')
    result = _result(work, source, text, intent='summary', partial=True)
    if result is not None:
        result.diagnostics['archived_plot_needs_translation'] = True
    return result


def _result(work, source, text, *, intent, partial=False):
    from .literary_knowledge import _public_reference
    if not _public_reference(source.get('url','')):
        return None
    identifier, title, author = work
    source = {**source, 'work_id': identifier, 'memory_verified': True}
    records = [source]
    if (source['kind'] != 'book' or normalize_identity(source.get('title')) != normalize_identity(title)
            or normalize_identity(source.get('author')) != normalize_identity(author)):
        # La identidad viene del registro MySQL que acotó la consulta. La
        # traducción o el pasaje conservan su propio tipo, licencia y fuente.
        records.append({'kind': 'book', 'title': title, 'author': author, 'work_id': identifier,
                        'source': 'Catálogo LitMate', 'description': f'{title}, de {author}.',
                        'work_binding_verified': True})
    sources = canonical_sources(records)
    anchor = next((item for item in sources if item['kind'] == 'book' and item['title'] == title
                   and item['author'] == author), None)
    books = [{'title': title, 'author': author, 'source_id': anchor['id']}] if anchor else []
    return ChatResult(text+'\n\nFuente: '+source['url'],'answered',True,sources,books,'sources',intent,
                      {'native_mysql':True,'model_calls':0,'partial_evidence':partial})


def mysql_quick_answer(message, history, *, db=None):
    from .ai_narrative_answers import request_for
    from .ai_quick_answers import authorship_title, implicit_authorship
    from .literary_identity import refers_to_previous_work, resolve_followup_context

    alias = getattr(settings,'LITMATE_MYSQL_RESEARCH_ALIAS','')
    if db is None and not alias:
        return None
    if has_excerpt(message) or requires_exact_text(message) or compound_literary_request(message):
        return None
    publication = _PUBLICATION.fullmatch(message.strip(' ¿?!¡.'))
    genre = _GENRE.fullmatch(message.strip(' ¿?!¡.'))
    authorship = authorship_title(message,strip_work_prefix=False)
    if not authorship and implicit_authorship(message):
        authorship = 'lo'
    if publication:
        title, author = _extract_title(publication[1] or '')
        task = 'year'
    elif genre:
        title, author = _extract_title(genre[1] or '')
        task = 'genre'
    elif authorship:
        title, author = _extract_title(authorship)
        task = 'author'
    else:
        request = request_for(message, history)
        if (not request or request.get('ambiguous') or request['task'] not in {'summary','characters','protagonist'}
                or not request['title']):
            return None
        title, author = request['title'], request['author_hint']
        task = 'plot' if request['task']=='summary' else request['task']
    if (not title or refers_to_previous_work(message)
            or normalize_identity(title) in {'el','ella','eso','lo','la','ese libro','esa novela','ese','esa'}):
        reference = resolve_followup_context(message, history)
        if reference['ambiguous'] or len(reference['books']) != 1:
            return None
        selected = reference['books'][0]
        title, author = selected['title'], selected['author']
    db = db if db is not None else connections[alias]
    try:
        matches = _matches(db,title,author)
        if not matches and author and not re.search(r',\s*de\b|\b(?:del autor|de la autora)\b',message,re.I):
            matches = _matches(db,f'{title} de {author}','')
        if task == 'author' and len(matches) > 1:
            names = []
            for match in matches:
                if not any(same_author_name(match[2], item[2]) for item in names):
                    names.append(match)
            if len(names) > 1:
                options = '\n'.join(f'- **{item[1]}**, de {item[2]}.' for item in names[:5])
                return ChatResult('El catálogo registra varias obras con ese título.\n\n' + options
                                  + '\n\n¿Cuál quieres consultar?', 'clarification', intent='author',
                                  diagnostics={'native_mysql':True})
            matches = names
        if len(matches)!=1:
            return None
        work, = matches
        if task=='year':
            return _edition_year(db,work)
        if task=='plot':
            explicit = request_for(message, ())
            plain = bool(
                explicit and explicit['task'] == 'summary' and not explicit['ambiguous']
                and explicit['title'] and not explicit.get('format')
                and normalize_identity(explicit['title']) == normalize_identity(title)
                and not re.search(r'\b(?:sin|no|excepto|pero|final|spoilers?|desenlace|version|edicion|'
                                  r'espanol|ingles|castellano|antes|despues|primero|segundo)\b',
                                  request_text(message)))
            reviewed = _public_reviewed_plot(db, work, cacheable=plain)
            safe_excerpt = re.match(r'^(?:y )?(?:de que (?:trata|va)|hablame de la trama de)\b',
                                    request_text(message).strip(' \u00bf?\u00a1!.'))
            if reviewed is None and safe_excerpt and not re.search(
                    r'\b(?:spoilers?|final|desenlace|en espanol|en castellano)\b', request_text(message)):
                return _original_plot(db, work)
            return reviewed
        if task=='genre':
            return _genre_answer(db,work)
        if task in {'characters','protagonist'}:
            result = _character_answer(db,work,task)
            if result is None and task=='characters' and not re.search(
                    r'\b(?:principales|importantes|secundarios|protagonistas|relacion)\b',request_text(message)):
                return _registered_characters(db,work)
            return result
        with db.cursor() as cursor:
            cursor.execute('SELECT article_url,release_author FROM cmu_plot WHERE work_id=%s ORDER BY article_id LIMIT 1',(work[0],))
            original = cursor.fetchone()
        if not original or not same_author_name(original[1],work[2]):
            records = _authority_records(db,work,'metadata')
            if not records:
                with db.cursor() as cursor:
                    cursor.execute("""SELECT record FROM research_evidence WHERE id=%s AND requirement='metadata'
                        AND JSON_UNQUOTE(JSON_EXTRACT(record,'$.provider'))='gutenberg' LIMIT 2""", (work[0],))
                    records = [source for row in cursor if (source := json.loads(row[0])).get('kind') == 'book'
                               and source.get('policy') == 'gutenberg-catalog-public-domain-v1'
                               and re.fullmatch(r'https://www\.gutenberg\.org/ebooks/[1-9]\d{0,8}', source.get('url', ''))
                               and same_author_name(source.get('author'), work[2])]
            if not records:
                return None
            return _result(work,records[0],f'**{work[1]}** es una obra de **{work[2]}**.',intent='author')
        title, author = work[1:]
        proof = f'{title}, de {author}.'
        return _result(work,{'kind':'book','title':title,'author':author,'url':original[0],
                            'description':proof,'source':'CMU Book Summary Dataset'},
                       f'**{title}** es una obra de **{author}**.',intent='author')
    except DatabaseError:
        return None
