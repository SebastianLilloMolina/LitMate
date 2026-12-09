"""Wikidata oficial: entidades de obras y personajes, sin SPARQL abierto ni cargos."""
import hashlib
import re
from urllib.parse import urlencode
from django.core.cache import cache
from .literary_web import read_public_json
from .literary_sources import SearchResults, cooldown_seconds, error_status, record_research_event
from .books_google import public_query
from .literary_identity import normalize_identity


def _action(params):
    from .ai_progress import emit_phase
    emit_phase('external_sources')
    record_research_event('http_request', 'Wikidata', 'started')
    result = read_public_json('https://www.wikidata.org/w/api.php?' + urlencode({'format':'json', 'maxlag':5, **params}),
        timeout=5, headers={'User-Agent':'LitMate/1.0 (https://litmate.cl/contact/)'})
    if 'error' in result:
        if result['error'].get('code') in {'maxlag', 'ratelimited'}:
            cache.set('litmate_wikidata_cooldown', True, 30)
            raise TimeoutError('Wikidata temporarily limited')
        raise ValueError('Invalid Wikidata response')
    record_research_event('http_request', 'Wikidata', 'ok')
    return result


def _claim_values(entity, property_id):
    return [row.get('mainsnak', {}).get('datavalue', {}).get('value')
            for row in entity.get('claims', {}).get(property_id, [])[:24]
            if isinstance(row, dict) and row.get('rank') != 'deprecated']


def _claim_ids(entity, property_id):
    return list(dict.fromkeys(value['id'] for value in _claim_values(entity,property_id)
                if isinstance(value, dict) and re.fullmatch(r'Q[1-9]\d{0,12}', value.get('id',''))))


def _language_value(entity, field, language='es'):
    entries = entity.get(field, {})
    return next((entries[code].get('value','') for code in (language, 'es','en','mul') if code in entries), '')


def _entities(identifiers, properties):
    return _action({'action':'wbgetentities','ids':'|'.join(identifiers[:40]),
                    'props':properties,'languages':'es|en|mul','sitefilter':'eswiki|enwiki'}).get('entities', {}) if identifiers else {}


def author_authorities(query):
    """Resolve aliases against humans in a literary occupation and return attributed statements."""
    from .literary_identity import same_author_name
    from .literary_web import public_text_has_injection

    key = normalize_identity(query)
    if not key or public_query(query) != query or cache.get('litmate_wikidata_cooldown'):
        return SearchResults(status='disabled')
    cache_key = 'litmate_authorities_v1:'+hashlib.sha256(key.encode()).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return SearchResults(cached, providers={'Wikidata':'cached'})
    if not cache.add('litmate_wikidata_author_slot', True, timeout=1):
        return SearchResults(status='rate_limited')
    try:
        hits = _action({'action':'wbsearchentities','search':query,'language':'es','limit':8}).get('search', [])
        identifiers = [hit['id'] for hit in hits if re.fullmatch(r'Q[1-9]\d{0,12}', hit.get('id',''))]
        entities = _entities(identifiers, 'labels|aliases|descriptions|claims|sitelinks')
        candidates = []
        for hit in hits:
            identifier = hit.get('id','')
            entity = entities.get(identifier,{})
            label = _language_value(entity,'labels')
            names = [label, hit.get('match', {}).get('text',''), hit.get('label',''),
                     *[value for value in _claim_values(entity,'P742') if isinstance(value,str)],
                     *[row.get('value','') for values in entity.get('aliases',{}).values() for row in values]]
            if not label or not any(normalize_identity(name)==key or same_author_name(name,query) for name in names):
                continue
            if public_text_has_injection(label):
                continue
            description = _language_value(entity,'descriptions')
            occupations = set(_claim_ids(entity,'P106'))
            human = 'Q5' in _claim_ids(entity,'P31')
            descriptive_role = re.search(r'\b(?:escritor\w*|novelist\w*|writer|author|poet\w*|dramaturg\w*|'
                                         r'cartoonist|historietist\w*|mangaka|guionista|ilustrador\w*)\b',
                                         normalize_identity(description))
            literary = human and (descriptive_role or bool(occupations & {
                'Q36180','Q6625963','Q49757','Q214917','Q245068','Q715301','Q331432','Q1930187','Q28389'}))
            if literary:
                candidates.append({'id':identifier, 'name':label, 'names':list(dict.fromkeys(names))[:18],
                                   'description':description if not public_text_has_injection(description) else '',
                                   'notable':_claim_ids(entity,'P800')[:9],
                                   'genres':_claim_ids(entity,'P136')[:10],
                                   'url':'https://www.wikidata.org/wiki/'+identifier})
            elif set(_claim_ids(entity,'P31')) & {'Q7889','Q7058673','Q95074','Q1667921'}:
                if description and not public_text_has_injection(description):
                    candidates.append({'id':identifier,'name':label,'description':description,
                        'public_entity':True,'url':'https://www.wikidata.org/wiki/'+identifier})
        if any(not candidate.get('public_entity') for candidate in candidates):
            candidates = [candidate for candidate in candidates if not candidate.get('public_entity')]
        cache.set(cache_key,candidates,86400 if candidates else 120)
        return SearchResults(candidates, providers={'Wikidata':'ok' if candidates else 'empty'})
    except (OSError,ValueError,TimeoutError) as error:
        status = error_status(error)
        if status == 'rate_limited':
            cache.set('litmate_wikidata_cooldown',True,cooldown_seconds(error))
        return SearchResults(status=status,providers={'Wikidata':status})


def author_highlights(profile, *, expand=False):
    """Notable works must reciprocate the identity with an author or creator claim."""
    from .literary_web import public_text_has_injection

    key = 'litmate_author_highlights_v1:'+profile['id']+('expanded' if expand else '')
    stored = cache.get(key)
    if stored is not None:
        return stored
    try:
        notable = profile.get('notable',[])
        if expand and re.fullmatch(r'Q[1-9]\d{0,12}',profile['id']):
            search = _action({'action':'query','list':'search','srnamespace':0,'srlimit':14,
                             'srsearch':'haswbstatement:P50='+profile['id']})
            extra = [row['title'] for row in search.get('query',{}).get('search',[]) if re.fullmatch(
                    r'Q[1-9]\d{0,12}',row.get('title',''))]
            notable = list(dict.fromkeys([*notable,*extra]))[:17]
        records = _entities(notable, 'labels|claims|sitelinks')
        category_ids = list(dict.fromkeys([*profile.get('genres',[]),
            *(qid for entity in records.values() for prop in ('P136','P135') for qid in _claim_ids(entity,prop))]))
        categories = _entities(category_ids,'labels')
    except (OSError,ValueError,TimeoutError):
        return [], []
    genres = [_language_value(categories.get(qid,{}),'labels') for qid in profile.get('genres',[])]
    works = []
    for position, identifier in enumerate(notable):
        entity = records.get(identifier,{})
        if not entity or profile['id'] not in set(_claim_ids(entity,'P50')+_claim_ids(entity,'P170')):
            continue
        labels = [row.get('value','') for row in entity.get('labels',{}).values()]
        title = _language_value(entity,'labels')
        if not title or public_text_has_injection(title):
            continue
        url = 'https://www.wikidata.org/wiki/'+identifier
        years = {match[1] for value in _claim_values(entity,'P577') if isinstance(value,dict)
                 and value.get('precision',0)>=9 and (match:=re.match(r'^\+(\d{4})-',value.get('time','')))}
        subjects = [_language_value(categories.get(qid,{}),'labels') for prop in ('P136','P135')
                    for qid in _claim_ids(entity,prop)]
        works.append({'title':title,'author':profile['name'],'source':'Wikidata','kind':'book','url':url,
                     'book_id':identifier,'year':next(iter(years)) if len(years)==1 else '',
                     'year_label':'Publicación registrada en Wikidata','categories':[value for value in subjects if value],
                     'spanish_title':title if 'es' in entity.get('labels',{}) else '',
                     'notable_rank':position,'license':'CC0',
                     'confirmed_aliases':[{'title':alias,'source_url':url,'evidence':f'{title} / {alias}'}
                         for alias in dict.fromkeys(labels) if alias and normalize_identity(alias)!=normalize_identity(title)]})
    result = works, [genre for genre in genres if genre and not public_text_has_injection(genre)]
    if works or genres:
        cache.set(key,result,86400)
    return result


def _known_item(identifier):
    """Read the public record for an already resolved item."""
    record_research_event('http_request', 'Wikidata', 'started')
    result = read_public_json(f'https://www.wikidata.org/wiki/Special:EntityData/{identifier}.json',
        timeout=4, maximum=2_000_000, allowed_domains=('www.wikidata.org',),
        headers={'User-Agent': 'LitMate/1.0 (https://litmate.cl/contact/)'})
    entities = result.get('entities', {})
    if identifier not in entities or entities[identifier].get('id') != identifier:
        return {}
    record_research_event('http_request', 'Wikidata', 'ok')
    return {identifier: entities[identifier]}


def _known_labels(identifiers):
    result = {}
    for identifier in identifiers:
        key = 'litmate_wikidata_labels_v1:' + identifier
        labels = cache.get(key)
        if labels is None:
            record_research_event('http_request', 'Wikidata', 'started')
            url = f'https://www.wikidata.org/w/rest.php/wikibase/v1/entities/items/{identifier}/labels'
            labels = read_public_json(url, timeout=3, maximum=120_000, allowed_domains=('www.wikidata.org',),
                headers={'User-Agent': 'LitMate/1.0 (https://litmate.cl/contact/)'})
            labels = {code: {'value': labels[code]} for code in ('es', 'en', 'mul')
                      if isinstance(labels.get(code), str) and 0 < len(labels[code]) <= 220}
            cache.set(key, labels, 86400)
            record_research_event('http_request', 'Wikidata', 'ok')
        result[identifier] = {'labels': labels}
    return result


def search_wikidata(query, *, author='', language='es', item_id=''):
    query = public_query(query)
    if not query:
        return SearchResults(status='empty')
    if cache.get('litmate_wikidata_cooldown'):
        return SearchResults(status='cooldown')
    if not cache.add('litmate_wikidata_slot', True, timeout=2):
        return SearchResults(status='rate_limited')
    fetch = _action
    def values(claims, prop):
        return [value for claim in claims.get(prop, [])[:20] if isinstance(claim, dict)
                and claim.get('rank') != 'deprecated'
                for value in [(claim.get('mainsnak', {}).get('datavalue') or {}).get('value')]
                if isinstance(value, dict)]
    def ids(claims, prop):
        return list(dict.fromkeys(str(value.get('id', '')) for value in values(claims, prop)))[:12]
    def label(entity):
        labels = entity.get('labels', {})
        return next((labels[lang].get('value', '') for lang in ('es', 'en', 'mul') if lang in labels), '')
    try:
        if item_id:
            if not re.fullmatch(r'Q[1-9]\d{0,12}',item_id) or not author:
                return SearchResults(status='invalid_identity')
            candidates = [item_id]
        else:
            found = fetch({'action': 'wbsearchentities', 'search': query[:200],
                           'language': 'en' if language == 'en' else 'es', 'limit': 3})
            candidates = [item['id'] for item in found.get('search', []) if re.fullmatch(r'Q\d+', str(item.get('id', '')))]
        if not candidates:
            return SearchResults(status='empty')
        entities = _known_item(item_id) if item_id else fetch({
            'action': 'wbgetentities', 'ids': '|'.join(candidates),
            'props': 'labels|aliases|claims', 'languages': 'es|en'}).get('entities', {})
        related = set()
        for entity in entities.values():
            claims = entity.get('claims', {})
            related.update(ids(claims, 'P50'))
        related = sorted(item for item in related if re.fullmatch(r'Q[1-9]\d{0,12}', item))
        if item_id:
            # The worker needs only P50 labels and P577 for this exact lookup.
            if len(related) > 3:
                return SearchResults(status='no_evidence')
            labels = _known_labels(related)
        else:
            linked = [item for entity in entities.values() for prop in ('P136', 'P674')
                      for item in ids(entity.get('claims', {}), prop)]
            related = list(dict.fromkeys(item for item in [*related, *linked]
                                         if re.fullmatch(r'Q[1-9]\d{0,12}', item)))[:40]
            labels = fetch({'action': 'wbgetentities', 'ids': '|'.join(related),
                            'props': 'labels', 'languages': 'es|en'}).get('entities', {}) if related else {}
        results = []
        for identifier, entity in entities.items():
            claims = entity.get('claims', {})
            authors = [label(labels.get(item, {})) for item in ids(claims, 'P50')]
            title, byline = label(entity), ', '.join(item for item in authors if item)
            # Sin autor bibliográfico no se convierte una entidad cualquiera en libro.
            if not title or not byline or (item_id and not all(authors)):
                continue
            url = 'https://www.wikidata.org/wiki/' + identifier
            published = {match[1] for value in values(claims, 'P577')
                         if value.get('precision', 0) >= 9
                         and (match := re.match(r'^\+(\d{4})-', value.get('time', '')))}
            aliases = [item.get('value', '') for items in entity.get('aliases', {}).values() for item in items]
            aliases += [item.get('value', '') for item in entity.get('labels', {}).values()]
            aliases = [{'title': alias, 'source_url': url, 'evidence': f'{title} / {alias}',
                        'author': byline} for alias in dict.fromkeys(aliases)
                       if alias and normalize_identity(alias) != normalize_identity(title)][:16]
            facts = [{'name': label(labels.get(item, {})), 'role': 'Personaje registrado para esta obra en Wikidata'}
                     for item in ids(claims, 'P674') if label(labels.get(item, {}))]
            description = title + ', de ' + byline + '.'
            if len(published) == 1:
                description += ' Año de publicación registrado en Wikidata: ' + next(iter(published)) + '.'
            identity = {'confirmed_aliases': aliases}
            results.append({'title': title, 'author': byline, 'kind': 'book', 'source': 'Wikidata',
                'url': url, 'book_id': identifier, 'work_id': 'wikidata:' + identifier,
                **identity, 'categories': [name for item in ids(claims, 'P136') if (name := label(labels.get(item, {})))],
                **({'year': next(iter(published))} if len(published) == 1 else {}),
                'description': description, 'license': 'CC0', 'permanent_index_allowed': True})
            if facts:
                results.append({'title': title, 'author': 'Fuente web', 'kind': 'web', 'source': 'Wikidata',
                    'url': url, 'description': '\n'.join(f['name'] + ': ' + f['role'] for f in facts),
                    'identity_text': description, 'character_facts': facts, 'work_title': title,
                    'work_author': byline, 'work_id': 'wikidata:' + identifier, **identity,
                    'work_binding_verified': True, 'license': 'CC0', 'read_mode': 'declaraciones de entidad de obra'})
                results[-1]['claim_verification'] = 'Wikidata statement; not independent corroboration'
        if author:
            from .literary_identity import same_author_name, title_matches
            results = [source for source in results if title_matches(query, source)
                       and same_author_name(author, source.get('work_author') or source['author'])]
        return SearchResults(results, status='ok' if results else 'empty',
                             providers={'Wikidata': 'ok' if results else 'empty'})
    except Exception as exc:
        status = error_status(exc)
        record_research_event('http_request', 'Wikidata', status)
        if status == 'rate_limited':
            cache.set('litmate_wikidata_cooldown', True, cooldown_seconds(exc))
        return SearchResults(status=status, providers={'Wikidata': status})
