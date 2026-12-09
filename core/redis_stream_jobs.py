"""Atomic private SSE handoff with server-side expiry."""
import hashlib
import json

from django.core.cache import caches
from redis.exceptions import RedisError


_TRANSITION = """
local active,job,owned,latest,quota,catalogue=unpack(KEYS)
local op,id,owner,revision,body,ttl,prefix,capacity,lane=unpack(ARGV)
if (op=='create' and lane=='catalogue') or redis.call('HGET',job,'lane')=='catalogue' then
  active=catalogue
end
if op=='create' then
  local server=redis.call('TIME')
  local now=tonumber(server[1])*1000+math.floor(tonumber(server[2])/1000)
  for _, list in ipairs({active,owned}) do
    redis.call('ZREMRANGEBYSCORE',list,'-inf',now)
  end
  if redis.call('ZCARD',active)>=tonumber(capacity) or redis.call('ZCARD',owned)>=2 then return {-1} end
  for _, pending in ipairs(redis.call('ZRANGE',owned,0,-1)) do
    if redis.call('HGET',prefix..pending,'status')=='finalizing' then return {-1} end
  end
  local expires=now+tonumber(ttl)
  redis.call('HSET',job,'owner',owner,'revision',revision,'status','pending','payload',body,'lane',lane)
  redis.call('PEXPIRE',job,ttl)
  redis.call('SET',latest,revision,'PX',ttl)
  for _, list in ipairs({active,owned}) do
    redis.call('ZADD',list,expires,id)
    if redis.call('PTTL',list)<tonumber(ttl) then redis.call('PEXPIRE',list,ttl) end
  end
  return {1}
end
if redis.call('HGET',job,'owner')~=owner then return {0} end
local status=redis.call('HGET',job,'status')
if op=='complete' and status=='pending' then
  redis.call('HSET',job,'status','ready','result',body)
  return {1}
end
if op=='discard' and status=='pending' then
  redis.call('DEL',job)
  redis.call('ZREM',active,id)
  redis.call('ZREM',owned,id)
  return {1}
end
if op=='claim' then
  local actual=redis.call('HGET',job,'revision')
  if redis.call('GET',latest)~=actual then return {-2} end
  if status~='done' then
    if status~='ready' then return {-1} end
    local left=redis.call('PTTL',job)
    if left<=0 then return {0} end
    if not redis.call('SET',quota,id,'NX','PX',left) then return {-1} end
    redis.call('HSET',job,'status','finalizing','lock',quota)
  end
  return {1,actual,status,redis.call('HGET',job,'payload'),
          redis.call('HGET',job,'result') or '',redis.call('HGET',job,'final') or ''}
end
if op=='finish' and status=='finalizing' then
  local lock=redis.call('HGET',job,'lock')
  redis.call('HSET',job,'status','done','final',body)
  if lock and redis.call('GET',lock)==id then redis.call('DEL',lock) end
  redis.call('ZREM',active,id)
  redis.call('ZREM',owned,id)
  return {1}
end
return {0}
"""


def _run(operation, token, owner, *, revision='', body='', quota_owner=None, catalogue=False):
    from .ai_budget import CHAT_CONCURRENT_REQUESTS
    from .ai_stream_jobs import TTL_SECONDS, _key

    store = caches['default']
    identifier = _key(token)
    owner_digest = hashlib.sha256(owner.encode()).hexdigest()
    quota_digest = hashlib.sha256((quota_owner or owner).encode()).hexdigest()
    prefix = store.make_key('sse:job:')
    keys = [store.make_key('sse:active'), prefix + identifier,
            store.make_key('sse:owned:' + owner_digest), store.make_key('sse:revision:' + owner_digest),
            store.make_key('sse:finalizing:' + quota_digest), store.make_key('sse:catalogue-active')]
    try:
        return store._cache.get_client(keys[1], write=True).eval(
            _TRANSITION,len(keys),*keys,operation,identifier,owner_digest,revision,body,TTL_SECONDS*1000,prefix,
            48 if catalogue else CHAT_CONCURRENT_REQUESTS + 4, 'catalogue' if catalogue else 'inference')
    except RedisError as exc:
        raise OSError('Private stream storage unavailable') from exc


def create(token, owner, revision, payload, *, catalogue=False):
    from .ai_stream_jobs import JobBusy, _dump
    if _run('create',token,owner,revision=revision,body=_dump(payload),catalogue=catalogue)[0] != 1:
        raise JobBusy()
    return token


def complete(token, owner, result):
    from .ai_stream_jobs import _dump
    return _run('complete',token,owner,body=_dump(result))[0] == 1


def discard(token, owner):
    _run('discard',token,owner)
    return True


def claim(token, owner, quota_owner):
    from .ai_stream_jobs import JobBusy, JobStale, JobUnavailable
    marker, *data = _run('claim',token,owner,quota_owner=quota_owner)
    if marker != 1:
        raise {0:JobUnavailable,-1:JobBusy,-2:JobStale}[marker]()
    revision, status, payload, result, final = data
    return {'revision':revision.decode(),'status':status.decode(),'payload':json.loads(payload),
            'result':json.loads(result) if result else None,'final':json.loads(final) if final else None}


def finish(token, owner, final):
    from .ai_stream_jobs import JobUnavailable, _dump
    if _run('finish',token,owner,body=_dump(final))[0] != 1:
        raise JobUnavailable()
    return True
