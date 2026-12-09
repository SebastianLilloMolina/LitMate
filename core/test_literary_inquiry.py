from django.test import SimpleTestCase
from unittest.mock import patch

from .ai_conversation_repair import everyday_answer
from .literary_inquiry import _rank, answer_inquiry, prepare_inquiry


class LiteraryInquiryTests(SimpleTestCase):
    def run_inquiry(self, state, text):
        self.assertTrue(prepare_inquiry(state, text))
        return answer_inquiry(text, state)

    def test_disambiguation_uses_narrative_clues_and_answers_original_question(self):
        state = {}
        initial = self.run_inquiry(state, 'y el libro de el túnel')
        self.assertEqual(initial.status, 'clarification')
        self.assertIn('Sabato', initial.text)
        result = self.run_inquiry(state, 'es de un niño que molestaba a su hermana y después se convirtió en piedra')
        self.assertEqual(result.status, 'answered')
        self.assertEqual([book['author'] for book in result.books], ['Anthony Browne'])
        self.assertIn('piedra', result.text)
        self.assertEqual(state['work_inquiry']['title'], 'el tunel')

    def test_a_colloquial_ordinal_can_select_the_offered_work(self):
        state = {}
        result = self.run_inquiry(state, 'y el libro de el túnel')
        state['work_inquiry']['options'] = result.diagnostics['inquiry_options']
        selected = self.run_inquiry(state, 'me tinca el segundo')
        self.assertEqual([book['author'] for book in selected.books], ['Ernesto Sabato'])

    def test_question_about_an_ordinal_leaves_title_search_to_the_list_resolver(self):
        for message in ('Y el segundo de qué trata?', 'De q trata la segunda novela?'):
            for state in ({}, {'work_inquiry': {'title': 'El túnel', 'options': ['first', 'second']}}):
                with self.subTest(message=message, inquiry=bool(state)):
                    self.assertFalse(prepare_inquiry(state, message))
                    self.assertNotIn('_inquiry_turn', state)
        self.assertTrue(prepare_inquiry({}, '«El segundo sexo» de qué trata'))

    def test_correction_and_parenthetical_style_keep_related_books_separate(self):
        state = {}
        self.run_inquiry(state, 'bien quiero saber de que trata el libro de jack')
        self.run_inquiry(state, 'era de el extraño mundo de jack')
        self.assertEqual(state['work_inquiry']['title'], 'el extrano mundo de jack')
        result = self.run_inquiry(state, 'de q trata a grandes rasgos')
        self.assertEqual({book['author'] for book in result.books}, {'Tim Burton', 'Megan Shepherd'})
        self.assertIn('novelización', result.text)

    def test_transposed_title_and_edition_claims_require_evidence(self):
        state = {}
        self.run_inquiry(state, 'la polilla en el baúl de qué trata')
        self.run_inquiry(state, 'no sé, es un libro para niños')
        result = self.run_inquiry(state, 'ya me acordé era de Alfaguara')
        self.assertIn('descubridor.minvu.cl', result.text)
        self.assertIn('Alfaguara', result.text)
        result = self.run_inquiry(state, 'era de Editorial Inventada')
        self.assertNotIn('Editorial Inventada', result.text)

    def test_new_unrelated_queries_do_not_inherit_prior_clues(self):
        state = {'work_inquiry': {'title': 'El viaje antiguo', 'clues': ['barco'], 'hints': ['infantil']}}
        self.assertFalse(prepare_inquiry(state, 'Recomiéndame un libro de historia del Perú'))
        self.assertNotIn('work_inquiry', state)
        self.assertFalse(prepare_inquiry(state, '¿Qué ocurre al final?'))

    def test_a_complete_catalogue_title_keeps_its_format_words(self):
        work = {'title': 'El libro de las campanas', 'author': 'Mara Vera'}
        with patch('core.ai_quick_answers._bundled', return_value=[work]):
            self.assertFalse(prepare_inquiry({}, '¿De qué trata El libro de las campanas?'))

    def test_punctuation_does_not_turn_summary_style_into_a_title(self):
        state = {'active_work': {'title': 'La guerra de los mundos', 'author': 'H. G. Wells'}}
        result = self.run_inquiry(state, 'Y de qué trata, a grandes rasgos')
        self.assertIn('Marte', result.text)
        result = self.run_inquiry({}, '¿De qué trata, en pocas palabras?')
        self.assertEqual(result.status, 'clarification')
        self.assertEqual(result.books, [])

    def test_new_recollection_has_a_separate_goal_from_the_active_work(self):
        state = {'active_work': {'title': 'La metamorfosis', 'author': 'Franz Kafka'}}
        self.assertTrue(prepare_inquiry(state, 'Recuerdo una historia sobre una nave cerca de Marte'))
        self.assertEqual(state['_inquiry_turn'], 'recall')
        self.assertIn('marte', state['work_inquiry']['clues'])
        self.assertNotIn('kafka', state['work_inquiry']['clues'])
        result = self.run_inquiry(state, 'no recuerdo nada más')
        self.assertEqual(result.books, [])
        self.assertNotIn('Kafka', result.text)

    def test_a_declared_interest_does_not_hide_a_literal_authorship_question(self):
        from .ai_quick_answers import catalogue_lookup_answer

        result = catalogue_lookup_answer('Me interesa la novela corta. ¿Quién escribió La metamorfosis?', [], lambda _: [])
        self.assertIn('Kafka', result.text)

    def test_candidate_ranking_generalizes_to_other_homonyms_and_editions(self):
        works = [dict(title='Ceniza Azul', author='Aurora Cruz', description='Una niña descubre un observatorio lunar.'),
                 dict(title='Ceniza Azul', author='Mar Gómez', description='Un capitán abandona su paracaídas en un cerro.',
                      edition_publishers=['Ediciones Zorzal'])]
        chosen = _rank(dict(title='la ceniza del azul', clues=['paracaidas'], hints=['ediciones zorzal']), works)
        self.assertEqual(chosen[0][3]['author'], 'Mar Gómez')
        self.assertGreater(chosen[0][0] - chosen[1][0], 12)

    def test_an_incomplete_utterance_can_be_clarified_without_a_scope_refusal(self):
        result, _ = everyday_answer('una yaha', [], None)
        self.assertEqual(result.status, 'clarification')
        self.assertEqual(result.intent, 'conversation')
        self.assertNotIn('ámbito', result.text)

    def test_casual_provider_failure_preserves_the_conversation(self):
        from .literary_ai import ProviderUnavailable

        with patch('core.literary_ai.build_assistant', side_effect=ProviderUnavailable('tiempo_total_agotado')):
            result, _ = everyday_answer('hoy estoy cansado', [], None)
        self.assertEqual(result.status, 'clarification')
        self.assertEqual(result.intent, 'conversation')
