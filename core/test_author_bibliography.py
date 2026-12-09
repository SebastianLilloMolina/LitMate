import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from .ai_entities import _author_with_repeated_letter, _merge, _plan, answer_entity
from .ai_presentation import build_book_cards


class AuthorBibliographyTests(SimpleTestCase):
    def test_publication_year_uses_same_wikidata_work_for_an_alternate_title(self):
        from .mysql_quick_answers import _edition_year

        url = 'https://www.wikidata.org/wiki/Q123'
        metadata = {'provider': 'wikidata', 'kind': 'book', 'author': 'Ana Silva', 'url': url}
        date = {'provider': 'wikidata', 'kind': 'book', 'url': url, 'work_binding_verified': True,
                'work_author': 'Ana Silva', 'year': '1987', 'description': 'First published in 1987.'}
        db = MagicMock()
        cursor = db.cursor.return_value.__enter__.return_value
        cursor.__iter__.side_effect = [iter(()), iter([(json.dumps(metadata),)]), iter([(json.dumps(date),)])]
        result = _edition_year(db, ('sample', 'Título traducido', 'Ana Silva'))
        self.assertIn('**1987**', result.text)
        self.assertIn('**Título traducido**', result.text)
        self.assertIn(url, result.text)

    def test_author_conflict_blocks_publication_from_a_linked_record(self):
        from .mysql_quick_answers import _linked_publication_records

        url = 'https://www.wikidata.org/wiki/Q123'
        cursor = MagicMock()
        cursor.__iter__.side_effect = [iter([(json.dumps({'provider': 'wikidata', 'kind': 'book',
            'author': 'Ana Silva', 'url': url}),)]), iter([(json.dumps({'provider': 'wikidata',
            'work_author': 'Raúl Vega', 'work_binding_verified': True, 'url': url}),)])]
        self.assertEqual(_linked_publication_records(cursor, ('sample', 'Título traducido', 'Ana Silva')), [])

    def test_author_and_filter_are_separate_from_the_book_task(self):
        self.assertEqual(_plan('Dime libros de Clarice Lispector que sean de terror y de qué tratan',[]),
                         ('works','clarice lispector','horror',True))
        self.assertIsNone(_plan('Libros de fantasía',[]))
        self.assertIsNone(_plan('¿Quién escribió El túnel?',[]))
        self.assertIsNone(_plan('Soy María Camila',[]))
        self.assertIsNone(_plan('Gracias por tu ayuda',[]))

    def test_contextual_author_and_previous_author_are_distinct(self):
        turns = [{'author_entity':'Haruki Murakami'}, {'author_entity':'Yukio Mishima'}]
        self.assertEqual(_plan('dime algunos libros que escribió',turns)[1], 'Yukio Mishima')
        self.assertEqual(_plan('volvamos al autor anterior',turns)[1], 'Haruki Murakami')

    def test_repeated_letter_only_selects_a_unique_catalogued_surname(self):
        with patch('core.ai_entities.find_authors', return_value=['Isabel Allende']) as find:
            self.assertEqual(_author_with_repeated_letter('alllende'), ('allende', 'Isabel Allende'))
            find.assert_called_once_with('allende')
        with patch('core.ai_entities.find_authors', return_value=['Ana Pereira', 'Luis Pereira']):
            self.assertIsNone(_author_with_repeated_letter('peereira'))

    def test_year_followup_uses_external_publication_with_matching_title_and_byline(self):
        book = {'kind': 'book', 'title': 'El túnel', 'author': 'Ernesto Sabato'}
        history = [{'books': [book], 'accepted': True}]
        authority = {**book, 'year': '1948', 'source': 'Wikidata', 'url': 'https://www.wikidata.org/wiki/Q1'}
        with patch('core.mysql_quick_answers.mysql_quick_answer', return_value=None), \
             patch('core.literary_wikidata.search_wikidata', return_value=[authority]):
            result = answer_entity('y de qué año es', history)
        self.assertEqual(result.status, 'answered')
        self.assertIn('1948', result.text)
        self.assertIn(authority['url'], result.text)

    def test_merge_uses_confirmed_title_links_and_omits_conflicting_year(self):
        local = {'title':'Title in English','author':'A. Writer','source':'CMU Book Summary Dataset',
                 'year':'1970','url':'https://en.wikipedia.org/wiki/Some_book','year_label':'Fecha del corpus'}
        authority = {**local,'source':'Wikidata','title':'Título publicado','spanish_title':'Título publicado',
                     'confirmed_aliases':[{'title':'Title in English','source_url':'https://www.wikidata.org/wiki/Q100'}],
                     'year':'1971','year_label':'Fecha de Wikidata','url':'https://www.wikidata.org/wiki/Q100'}
        result = _merge([authority,local])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], 'Título publicado')
        self.assertEqual(result[0]['year'], '')
        self.assertTrue(result[0]['local'])

    def test_partial_local_bibliography_uses_an_independent_external_catalogue(self):
        author = 'Ana Escritora'
        local = {'title':'Primera obra','author':author,'kind':'book','source':'Catálogo LitMate',
                 'catalogue_url':'https://litmate.cl/libros/?q=Primera+obra','url':'https://litmate.cl/libros/?q=Primera+obra'}
        external = {'title':'Segunda obra','author':author,'kind':'book','source':'Open Library','bylines':[author],
                    'url':'https://openlibrary.org/works/OL123W','book_id':'/works/OL123W'}
        with patch('core.ai_entities.find_authors',return_value=[author]), \
             patch('core.ai_entities.author_works',return_value=[local]), \
             patch('core.ai_entities.author_authorities',return_value=[]), \
             patch('core.ai_entities.search_openlibrary_author',return_value=[external]):
            result = answer_entity('libros de Ana Escritora',[])

        self.assertEqual(result.intent,'bibliography')
        self.assertEqual([card['title'] for card in build_book_cards(result)], ['Primera obra','Segunda obra'])
        self.assertEqual(result.diagnostics['author_local'], 1)
        self.assertEqual(result.diagnostics['author_external'], 1)
