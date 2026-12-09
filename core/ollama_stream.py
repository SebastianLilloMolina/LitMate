"""Streaming local acotado, sin publicar borradores sin auditoría."""
import http.client
import json
import ssl
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from .ai_http import local_origin
from .ai_budget import budget_timeout,check_budget,BudgetExpired


class InferenceTransportTimeout(TimeoutError):
    def __init__(self,phase):
        self.phase=phase
        super().__init__('local_inference_'+phase+'_timeout')


def _llama_request(payload):
    options = payload['options']
    thinking = bool(payload.get('think'))
    request = {
        'model': payload['model'],
        'stream': True,
        'stream_options': {'include_usage': True},
        'messages': payload['messages'],
        'temperature': options['temperature'],
        'max_tokens': options['num_predict'],
        'reasoning_effort': 'low' if thinking else 'off',
        'response_format': {'type': 'json_schema',
                            'json_schema': {'name': 'litmate', 'schema': payload['format']}},
    }
    if not thinking:
        # En Qwen 4 el presupuesto de razonamiento del servidor puede
        # prevalecer si la plantilla no recibe la desactivación explícita.
        request['chat_template_kwargs'] = {'enable_thinking': False}
    return request


def _llama_event(event):
    choices = event.get('choices', [])
    if not isinstance(choices, list) or len(choices) > 1:
        raise ValueError('stream_local_invalido')
    choice = choices[0] if choices else {}
    if not isinstance(choice, dict):
        raise ValueError('stream_local_invalido')
    message = choice.get('delta') or {}
    usage = event.get('usage') or {}
    if not isinstance(message, dict) or not isinstance(usage, dict):
        raise ValueError('stream_local_invalido')
    result = {
        'message': {'content': message.get('content') or '',
                    'thinking': message.get('reasoning_content') or ''},
        'done_reason': choice.get('finish_reason'),
        'prompt_eval_count': usage.get('prompt_tokens'),
        'eval_count': usage.get('completion_tokens'),
    }
    timings = event.get('timings')
    if isinstance(timings, dict):
        for source, target in (('prompt_ms', 'prompt_eval_duration'), ('predicted_ms', 'eval_duration')):
            value = timings.get(source)
            if type(value) in {float, int} and 0 <= value <= 3_600_000:
                result[target] = round(value * 1_000_000)
    return result


def read_chat_stream(base_url,payload,*,timeout,metrics,on_content=None,llama_cpp=False):
    """No sigue redirects, no usa proxies y nunca devuelve pensamientos al chat."""
    origin=local_origin(base_url);parsed=urlsplit(origin)
    started=time.monotonic();deadline=started+budget_timeout(timeout)
    connection=(http.client.HTTPSConnection(parsed.hostname,parsed.port,timeout=budget_timeout(timeout),context=ssl.create_default_context())
                if parsed.scheme=='https' else http.client.HTTPConnection(parsed.hostname,parsed.port,timeout=budget_timeout(timeout)))
    phase='connect';response=None;parts=[];total=0;final={};thinking_chars=0
    path = '/v1/chat/completions' if llama_cpp else '/api/chat'
    def remaining():
        check_budget()
        value=deadline-time.monotonic()
        if value<=0:raise InferenceTransportTimeout(phase)
        return budget_timeout(value)
    try:
        connection.connect();metrics['connect_ms']=round((time.monotonic()-started)*1000,3)
        phase='headers'
        connection.sock.settimeout(remaining())
        body=json.dumps(_llama_request(payload) if llama_cpp else payload,ensure_ascii=False).encode('utf8')
        connection.request('POST',path,body=body,headers={'Content-Type':'application/json'})
        headers_started=time.monotonic();response=connection.getresponse()
        metrics['headers_wait_ms']=round((time.monotonic()-headers_started)*1000,3)
        if response.status!=200:raise HTTPError(origin+path,response.status,'local_provider_http_error',response.headers,None)
        phase='body'
        while True:
            # http.client puede retirar connection.sock cuando el servidor cierra
            # la conexión. La referencia del stream sigue siendo la autorizada.
            time_left = remaining()
            sock = connection.sock or getattr(getattr(response.fp, 'raw', None), '_sock', None)
            if sock is not None:
                sock.settimeout(time_left)
            line=response.readline(65537)
            check_budget()
            if not line:break
            total+=len(line)
            if len(line)>65536 or total>2_000_000:raise ValueError('stream_local_demasiado_grande')
            if not line.strip():continue
            if llama_cpp:
                if line.startswith((b':', b'event:')):
                    continue
                if not line.startswith(b'data:'):
                    raise ValueError('stream_local_invalido')
                line = line[5:].strip()
                if line == b'[DONE]':
                    final['done'] = final.get('done_reason') in {'stop', 'length'}
                    break
            event=json.loads(line)
            if not isinstance(event,dict) or event.get('error'):raise ValueError('stream_local_invalido')
            if llama_cpp:
                event = _llama_event(event)
                final.update({key: event[key] for key in ('done_reason', 'prompt_eval_count', 'eval_count',
                                                         'prompt_eval_duration', 'eval_duration')
                              if event.get(key) is not None})
            metrics.setdefault('first_event_ms',round((time.monotonic()-started)*1000,3))
            message=event.get('message') or {}
            if not isinstance(message,dict):raise ValueError('mensaje_local_invalido')
            content=message.get('content','')
            if not isinstance(content,str):raise ValueError('contenido_local_invalido')
            if content:
                metrics.setdefault('first_content_ms',round((time.monotonic()-started)*1000,3))
                parts.append(content)
                if on_content is not None:
                    on_content(content)
            thinking=message.get('thinking','')
            if isinstance(thinking,str):thinking_chars+=len(thinking)
            if event.get('done') is True:
                final=event;break
        metrics['response_bytes']=total
        metrics['thinking_chars']=thinking_chars
        result={**final,'done':final.get('done') is True,'message':{'role':'assistant','content':''.join(parts)}}
        return result
    except BudgetExpired:
        metrics['timeout_phase']='budget_or_cancellation'
        raise
    except TimeoutError as error:
        metrics['timeout_phase']=phase
        raise InferenceTransportTimeout(phase) from error
    finally:
        metrics['http_elapsed_ms']=round((time.monotonic()-started)*1000,3)
        if response is not None:response.close()
        connection.close()
