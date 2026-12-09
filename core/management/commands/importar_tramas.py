import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core.literary_corpus import import_plots


class Command(BaseCommand):
    help = 'Cruza tramas con obras conocidas e importa en SQLite auxiliar el corpus autorizado de CMU.'

    def add_arguments(self, parser):
        parser.add_argument('archive', type=Path)
        parser.add_argument('--database', type=Path)
        parser.add_argument('--with-catalog', action='store_true')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        catalog = ()
        if options['with_catalog']:
            from core.models import Libro
            catalog = Libro.objects.order_by().values_list('titulo', 'autor__nombre').iterator(chunk_size=2000)
        try:
            report = import_plots(options['archive'], catalog=catalog, database=options['database'],
                                  apply=options['apply'])
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(report))
