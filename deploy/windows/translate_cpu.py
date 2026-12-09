"""Run the local English-to-Spanish model without consuming Ollama capacity."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEPLOY = ROOT.parent
MODEL = 'Helsinki-NLP/opus-mt-en-es@5bc4493'
PRESENTATION = DEPLOY/'data/production/presentacion.activa'
HEARTBEAT = DEPLOY/'data/production/runtime/translator.health'
sys.path.insert(0, str(ROOT/'translation-dependencies'))
os.environ['TOKENIZERS_PARALLELISM'] = 'false'


def bridge(action, body=None):
    credential = DEPLOY/'operacion/conocimiento/traductor'
    cert = DEPLOY/'data/tls'
    result = subprocess.run(['docker','run','--rm','-i',
        '--mount',f'type=bind,source={credential},target=/run/litmate-research/translator,readonly',
        '--mount',f'type=bind,source={cert},target=/app/data/tls,readonly',
        'litmate-deploy-app:latest','python','-m','deploy.linux.mysql_translation_bridge', action],
        input=json.dumps(body, ensure_ascii=False) if body is not None else '',
        encoding='utf-8',capture_output=True,timeout=25,check=True)
    return json.loads(result.stdout)


def chat_is_busy():
    if PRESENTATION.is_file():
        return True
    result = subprocess.run(['docker','exec','litmate-deploy-redis-1','redis-cli','EXISTS',
        'litmate:1:litmate_local_inference_lock'],capture_output=True,text=True,timeout=4)
    return result.returncode != 0 or result.stdout.strip() != '0'


def run(continuous):
    import torch
    from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    model_path = ROOT/'opus-en-es'
    tokenizer = AutoTokenizer.from_pretrained(model_path,local_files_only=True,trust_remote_code=False)
    translator = AutoModelForSeq2SeqLM.from_pretrained(model_path,local_files_only=True,
        trust_remote_code=False,use_safetensors=False).eval()
    next_seed = 0
    while True:
        delay = 45
        try:
            if chat_is_busy():
                status = 'chat_priority'
            else:
                if time.monotonic() >= next_seed:
                    bridge('seed')
                    next_seed = time.monotonic() + 3600
                jobs = bridge('claim-batch')
                status = 'idle'
                if jobs and chat_is_busy():
                    bridge('release-batch', jobs)
                    status = 'chat_priority'
                elif jobs:
                    started = time.monotonic()
                    tokens = tokenizer([job[3] for job in jobs],return_tensors='pt',padding=True,truncation=False)
                    with torch.inference_mode():
                        output = translator.generate(**tokens,max_new_tokens=180,num_beams=3)
                    translated = tokenizer.batch_decode(output,skip_special_tokens=True)
                    outcomes = bridge('save-batch', {'drafts':list(zip(jobs,translated,strict=True)),'model':MODEL})
                    status = {'drafts':outcomes.count('draft'),'for_review':outcomes.count('review'),
                              'expired':outcomes.count('expired_lease'),'seconds':round(time.monotonic()-started,2)}
                    delay = 10
            (ROOT/'actividad.estado').touch()
            heartbeat = HEARTBEAT.with_suffix('.tmp')
            heartbeat.write_text(str(int(time.time())), encoding='ascii')
            heartbeat.replace(HEARTBEAT)
            print(json.dumps({'status': status}), flush=True)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(json.dumps({'status':'retry_pending','class':type(exc).__name__}), flush=True)
            if not continuous:
                raise
        if not continuous:
            return
        time.sleep(delay)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--continuous',action='store_true')
    args = parser.parse_args()
    import msvcrt
    with (ROOT/'translation-worker.lock').open('a+b') as guard:
        try:
            msvcrt.locking(guard.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            raise SystemExit('Ya existe un traductor activo.') from None
        run(args.continuous)
