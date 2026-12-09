"""Valida ejemplos sintéticos revisados y exporta una partición explícita."""
import hashlib
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core.literary_identity import normalize_identity, same_author_name, same_work
from core.literary_language import request_text
from core.literary_knowledge import _public_reference


SPLITS = ('train', 'validation', 'test')
FIXTURE = Path(__file__).resolve().parents[2] / 'data' / 'reviewed_dialogues.json'
READINGS = FIXTURE.with_name('verified_readings.json')
_HELD_OUT_AUTHORS = (
    'Mary Shelley', 'J. R. R. Tolkien', 'Ai Yazawa', 'Émile Zola', 'Dante Alighieri',
    'Edgar Allan Poe', 'Henry James', 'Yann Martel',
)
_OPENERS = (
    '¿De qué trata «{title}», de {author}? Sin adelantar el final.',
    'Oye, de q va «{title}» de {author}? La idea general nomás.',
    'Me propusieron leer «{title}» de {author}. ¿Me orientas antes de empezar?',
    'Buenas, hoy quiero saber si ubico bien «{title}» de {author}. ¿Cuál es su premisa?',
)
_AUTHORSHIP = (
    'kien escrivio «{title}»? El catálogo me dice {author}.',
    'Una rápida, ¿de quién es «{title}»? En la ficha veo a {author}.',
    'Me recomendaron «{title}», que me dijeron que es de {author}. ¿Es de esa persona?',
    '¿Me ayudas a verificar si {author} escribió «{title}»?',
)
_NEXT = (
    ('¿Dónde puedo contrastar eso?', 'Puedes consultar la ficha revisada en {url}.'),
    ('¿Y si necesito una cita de una página concreta?',
     'Necesitaría el pasaje y la edición. La ficha describe la obra y la paginación cambia entre ediciones.'),
    ('Ya, pasemos a otra cosa. ¿Qué puedes hacer con un párrafo que escribí yo?',
     'Puedo comentar su voz, sus imágenes o las distintas lecturas que permite. Puedes pegar el párrafo aquí.'),
    ('¿Y cómo se llamaba el libro del que te hablé recién?', 'Hablábamos de {title}, de {author}.'),
)


def _generated_dialogues():
    """Deriva conversaciones sintéticas exclusivamente de las fichas revisadas."""
    rows = json.loads(READINGS.read_text(encoding='utf-8'))
    if not rows.get('license', '').startswith('CC0-1.0'):
        raise ValueError('Las fichas derivadas requieren redacción original autorizada.')
    seen = []
    for work in rows['works']:
        title, author, url = (work.get(key, '') for key in ('title', 'author', 'url'))
        description = work.get('description', '')
        if (not title or not author or not _public_reference(url)
                or any(same_author_name(author, known) for known in _HELD_OUT_AUTHORS)
                or any(same_work(work, old) for old in seen)):
            continue
        seen.append(work)
        group = normalize_identity(author)
        digest = hashlib.sha256(group.encode()).digest()
        split = 'test' if digest[0] < 36 else 'validation' if digest[0] < 72 else 'train'
        summary = (55 <= len(description) <= 800 and work.get('language') == 'es'
                   and work.get('spoiler_free_summary') is True)
        answer = f'{title}, de {author}. {description}' if summary else f'{title} es una obra de {author}.'
        topic = 'summary' if summary else 'authorship'
        for variant, opener in enumerate(_OPENERS if summary else _AUTHORSHIP):
            followup, reply = _NEXT[variant]
            turns = [(opener.format(title=title, author=author), answer),
                     (followup, reply.format(title=title, author=author, url=url))]
            if variant == 3:
                turns += [('El título me sonaba por una adaptación. ¿Es la misma edición?',
                           'Para determinar si es la misma edición necesitaría los datos de esa versión. '
                           'La ficha que comentamos identifica la obra.'),
                          ('¿Me recuerdas el nombre de quien la escribió?', f'La escribió {author}.')]
            messages = [{'role': role, 'content': text} for user, assistant in turns
                        for role, text in (('user', user), ('assistant', assistant))]
            yield {'split': split, 'work_group': f'author:{group}', 'origin': 'synthetic-evidence',
                   'skills': [topic, 'followup'], 'messages': messages}


def reviewed_dialogues(*, expand=True):
    entries = json.loads(FIXTURE.read_text(encoding='utf-8'))
    if expand:
        entries.extend(_generated_dialogues())
    subjects, prompts = {}, {}
    splits = {split: [] for split in SPLITS}
    for entry in entries:
        split, identity = entry['split'], entry['work_group']
        if not identity or subjects.setdefault(identity, split) != split:
            raise ValueError('Un grupo de obras aparece en más de una partición.')
        if entry['origin'] not in {'synthetic-reviewed', 'synthetic-evidence'} or not entry['skills']:
            raise ValueError('Los ejemplos requieren procedencia revisada y habilidades evaluadas.')
        messages = entry['messages']
        if not 2 <= len(messages) <= 16 or len(messages) % 2:
            raise ValueError('Cada conversación requiere pares completos de turnos.')
        for index, message in enumerate(messages):
            role = ('user', 'assistant')[index % 2]
            if message['role'] != role or not 1 <= len(message['content'].strip()) <= 3000:
                raise ValueError('Rol o longitud de mensaje incorrectos.')
            if role == 'user':
                prefix = '\n'.join(request_text(turn['content']) for turn in messages[:index + 1])
                fingerprint = hashlib.sha256(prefix.encode()).hexdigest()
                if fingerprint in prompts:
                    raise ValueError(f'Introducción conversacional duplicada en el grupo {identity}.')
                prompts[fingerprint] = split
        output = {'messages': messages}
        splits[split].append(output)
    if not all(splits.values()):
        raise ValueError('Faltan ejemplos en una partición.')
    return splits


class Command(BaseCommand):
    help = 'Comprueba el conjunto revisado de LitMate y exporta una partición como JSONL.'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--split', choices=SPLITS)
        parser.add_argument('--solo-revisados', action='store_true')

    def handle(self, *args, **options):
        try:
            splits = reviewed_dialogues(expand=not options['solo_revisados'])
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CommandError(str(error)) from error
        if options['split']:
            for dialogue in splits[options['split']]:
                self.stdout.write(json.dumps(dialogue, ensure_ascii=False))
        else:
            self.stdout.write(json.dumps({key: len(rows) for key, rows in splits.items()}))
