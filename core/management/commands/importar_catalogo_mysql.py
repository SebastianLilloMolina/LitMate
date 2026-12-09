"""Import official Gutenberg metadata into the existing native knowledge store."""
import csv
import gzip
import json
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import Error as DatabaseError, close_old_connections

from core.literary_gutenberg import MAX_DOWNLOAD, _bounded_lines, catalog_record


class Command(BaseCommand):
    help = 'Incorpora títulos, autores, idiomas y materias del CSV oficial Gutenberg a MySQL.'

    def add_arguments(self, parser):
        parser.add_argument('archive', type=Path)
        parser.add_argument('--maximum', type=int, default=1000)
        parser.add_argument('--language', choices=['es', 'en'], default='es')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        from core.ai_concurrency import lease_active
        from core.literary_identity import stable_work_id
        from core.literary_web import public_text_has_injection
        from core.mysql_public_memory import remember

        path = options['archive']
        maximum = options['maximum']
        if (not getattr(settings, 'LITMATE_MYSQL_RESEARCH_CONTROL_ALIAS', '') or not 1 <= maximum <= 6000
                or path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_DOWNLOAD):
            raise CommandError('Archivo oficial o configuración MySQL inválida.')
        deadline = time.monotonic() + 180
        seen, batch = set(), []
        written = scanned = 0

        def save_batch():
            if not options['apply']:
                return 0
            while lease_active('litmate_local_inference_lock'):
                if time.monotonic() >= deadline:
                    raise CommandError('El chat mantiene la prioridad. Repite el lote para continuar.')
                time.sleep(1)
            try:
                return remember(batch, batch)['changed']
            finally:
                close_old_connections()

        try:
            with gzip.open(path, 'rt', encoding='utf-8-sig', newline='') as stream:
                for row in csv.DictReader(_bounded_lines(stream, deadline)):
                    scanned += 1
                    record = catalog_record(row)
                    if not record or options['language'] not in record['languages']:
                        continue
                    book = record['book']
                    if public_text_has_injection(' '.join([book['title'], book['author'], *book['categories']])):
                        continue
                    identifier = stable_work_id(book['title'], book['author'])
                    if identifier in seen:
                        continue
                    seen.add(identifier)
                    batch.append(book)
                    if len(batch) == 16:
                        written += save_batch()
                        batch.clear()
                    if len(seen) >= maximum:
                        break
                if batch:
                    written += save_batch()
        except (OSError, ValueError, DatabaseError) as exc:
            raise CommandError(f'Importación detenida ({type(exc).__name__}).') from None
        self.stdout.write(json.dumps({'scanned': scanned, 'accepted': len(seen), 'inserted_evidence': written,
                                      'language': options['language'], 'applied': options['apply']}))
