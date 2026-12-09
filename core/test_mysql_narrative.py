from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .mysql_narrative import analyze


class NarrativeIndexTests(SimpleTestCase):
    @override_settings(LITMATE_MYSQL_RESEARCH_ALIAS='research')
    def test_spoiler_free_summary_does_not_fall_back_to_unbounded_fragments(self):
        from .ai_library_router import sources_for_request

        book = {'title': 'Cuaderno lunar', 'author': 'Ana Robles', 'library_document_id': 'original'}
        request = {'title': book['title'], 'task': 'summary'}
        with patch('core.ai_library_router.library_catalogue', return_value=[book]), \
                patch('core.ai_library_router.library_fragments') as retrieve, \
                patch('core.mysql_narrative.facts_for_book', return_value=[]) as facts:
            self.assertEqual(sources_for_request('Resume Cuaderno lunar sin spoilers', request), [])
        facts.assert_called_once_with(book, spoiler_free=True)
        retrieve.assert_not_called()

    def test_explicit_relationship_and_events_retain_original_positions(self):
        original = ('Alicia Moreno era hermana de Julián Ruiz. '
                    'Alicia Moreno llegó a la estación con Julián Ruiz. '
                    'Julián Ruiz salió a buscar a Alicia Moreno. '
                    'Alicia Moreno regresó junto a Julián Ruiz.')
        rows = [('chapter-a', f'capítulo/sección 3: III; caracteres 42–{42+len(original)}', original)]
        sections, names = analyze(rows)
        self.assertEqual(names, 2)
        self.assertEqual(sections[3][0]['relation']['relation'], 'hermana')
        for evidence in sections[3]:
            start = evidence['offset'] - 42
            self.assertEqual(original[start:start+len(evidence['proof'])], evidence['proof'])
            self.assertEqual(evidence['chunk'], 'chapter-a')

    def test_paratext_and_one_off_names_do_not_become_evidence(self):
        original = 'Lucas Sánchez llegó a la estación al amanecer.'
        sections, names = analyze([('preface','capítulo/sección 1: Prólogo; caracteres 0–44',original),
                                   ('body','capítulo/sección 2: II; caracteres 0–44',original)])
        self.assertEqual(sections, {2: []})
        self.assertEqual(names, 0)

    def test_chapter_sampling_preserves_a_literal_relationship_between_events(self):
        event = 'Alicia Moreno regresó a la estación con el Sr. Julián Ruiz. '
        relation = 'Alicia Moreno, hermana de Julián Ruiz, lo acompañaba. '
        original = event * 9 + relation + event * 8
        sections, _ = analyze([('chapter', f'capítulo/sección 1: I; caracteres 0–{len(original)}', original)])
        self.assertEqual(len(sections[1]), 12)
        self.assertIn(relation.strip(), [row['proof'] for row in sections[1] if row['kind'] == 'relation'])
        self.assertIn(event.strip(), [row['proof'] for row in sections[1]])

    def test_requested_passage_uses_only_the_named_edition(self):
        from .mysql_narrative import answer_indexed

        book = {'kind': 'book', 'title': 'Cuaderno lunar', 'author': 'Ana Robles',
                'library_document_id': 'original', 'url': 'https://example.org/original'}
        proof = 'Alicia Moreno llegó a la estación durante una nevada.'
        excerpt = {**book, 'kind': 'excerpt', 'description': proof, 'locator': 'Capítulo III'}
        preface = {**excerpt, 'description': 'Texto del prólogo', 'front_matter': True}
        with patch('core.ai_library_router.library_catalogue', return_value=[book]), \
                patch('core.ai_library_router.library_fragments', return_value=[preface, excerpt]) as lookup:
            result = answer_indexed('Busca un pasaje de Cuaderno lunar sobre la llegada en invierno')
        lookup.assert_called_once_with('la llegada en invierno', [book], semantic=True, maximum=3)
        self.assertIn(proof, result.text)
        self.assertIn('Capítulo III', result.text)
        self.assertNotIn(preface['description'], result.text)

    def test_displayed_quote_preserves_the_requested_words_across_source_line_wraps(self):
        from .mysql_narrative import passage_quote

        original = 'Describía el camino con detalle. ' * 34 + 'Llegó a la Puerta de\nToledo al amanecer.'
        quote = passage_quote(original, 'la puerta de toledo')
        self.assertTrue(quote.startswith('…'))
        self.assertIn('Puerta de\nToledo', quote)
        self.assertIn(quote.strip('…'), original)

    def test_synopsis_fallback_uses_only_a_passage_from_the_authorized_edition(self):
        from .mysql_narrative import original_excerpt_fallback

        book = {'kind': 'book', 'title': 'Cuaderno lunar', 'author': 'Ana Robles',
                'library_document_id': 'original', 'original_sha256': 'a' * 64,
                'language': 'es', 'url': 'https://example.org/original'}
        entry = {**book, 'kind': 'excerpt', 'locator': 'Sección 2: II; carácter 54',
                 'description': 'Alicia Moreno regresó por la mañana.'}
        other = {**entry, 'original_sha256': 'b' * 64, 'description': 'Otra edición.'}
        req = {'task': 'summary', 'title': book['title']}
        self.assertIsNone(original_excerpt_fallback(req, [book, other]))
        result = original_excerpt_fallback(req, [book, entry, other])
        self.assertTrue(result.diagnostics['partial_evidence'])
        self.assertIn(entry['description'], result.text)
        self.assertNotIn(other['description'], result.text)
