from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from threading import Barrier
from time import sleep
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from .ai_progress import progress_scope
from .ai_conversation_repair import _presentation_concern
from .ai_stream_passage import passage_preview
from .literary_ai import ChatResult, local_social, requires_exact_text
from .literary_research import bibliographic_web_query, is_topic_recommendation
from .literary_search import _web_cache_key, retrieve_web
from .literary_sources import SearchResults
from .mysql_semantic import WIDTH, _search_vector


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'stream-and-public-retrieval'}})
class StreamSegmentsTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_preview_only_replays_complete_literal_selection_from_the_input(self):
        message = 'Comenta este fragmento: «Grabó un minuto entero de silencio». ¿Qué efecto busca el contraste?'
        events = []
        with progress_scope(events.append):
            selection = passage_preview(message)
            selection.accept('{"passage_focus": 1')
            self.assertFalse(events)
            selection.accept(', "text": "Afirmación sin revisar')
            selection.accept(' de la generación"}')
        self.assertEqual(events, [{'preview': '**Del fragmento que compartiste:** «Grabó un minuto entero de silencio»'}])
        self.assertIsNone(passage_preview(message + ' Luego busca otro libro.'))

    def test_short_quoted_analysis_stays_in_the_local_passage_pipeline(self):
        from .books_google import public_query
        from .literary_ai import excerpt_analysis_route, simple_research_plan, user_excerpt
        from .literary_research import public_research_queries

        passage = 'Nunca abrí el armario, dije, mientras guardaba la llave robada'
        for left, right in (('«', '»'), ('“', '”'), ('"', '"')):
            question = f'Analiza: {left}{passage}{right}. ¿Qué detalle pone en duda al narrador?'
            with self.subTest(left=left):
                self.assertEqual(user_excerpt(question), passage)
                self.assertEqual(excerpt_analysis_route(question)['intent'], 'analysis')
                self.assertTrue(passage_preview(question))
                self.assertEqual(simple_research_plan(question, 'analysis')['search_queries'], [])
                self.assertEqual(public_research_queries(question), [])
                self.assertEqual(public_query(question), '')
                self.assertIsNone(excerpt_analysis_route(question + ' Luego busca el libro.'))
                self.assertIsNone(excerpt_analysis_route(question + ' Y traduce la respuesta.'))
        unfinished = 'Analiza: «' + passage
        self.assertFalse(user_excerpt(unfinished))
        self.assertEqual(public_query(unfinished), '')
        self.assertIsNone(excerpt_analysis_route('Analiza La metamorfosis de Kafka.'))

    def test_invalid_provider_index_does_not_publish_a_preview(self):
        events = []
        with progress_scope(events.append):
            preview = passage_preview('Analiza este fragmento: «Repitió veinte veces las palabras».')
            preview.accept('{"passage_focus": 99, "text": "Afirmación"}')
        self.assertEqual(events, [])

    def test_complete_grounded_reading_is_visible_while_next_paragraph_is_unfinished(self):
        events = []
        with progress_scope(events.append):
            stream = passage_preview('Analiza este fragmento: «Guardó la carta toda la noche».')
            stream.accept('{"passage_focus":1,"status":"answer","basis":"excerpt","text":"')
            first = 'Guardar la carta puede sugerir que aún no se siente capaz de tomar una decisión.'
            stream.accept(first + r'\n')
            self.assertEqual(events[-1], {'preview': first, 'preview_kind': 'interpretation'})
            stream.accept(r'\n' + 'Prolongar la espera durante toda la noche')
            self.assertEqual(events[-1], {'preview': first, 'preview_kind': 'interpretation'})
            second = ('Prolongar la espera durante toda la noche podría sugerir '
                      'que el silencio protege al personaje de la incertidumbre.')
            stream.accept(second[len('Prolongar la espera durante toda la noche'):] + '"')
            self.assertEqual(events[-1]['preview'], first + '\n\n' + second)

    def test_unverified_claim_cannot_ride_an_approved_passage(self):
        for claim in (
            'La carta puede sugerir cómo se escribió la novela de Cervantes.',
            'La carta podría indicar que su padre murió en 1936.',
            'El viaje podría leerse como una metáfora compleja del destierro.',
        ):
            events = []
            with progress_scope(events.append):
                stream = passage_preview('Analiza este fragmento: «Guardó la carta toda la noche».')
                stream.accept('{"passage_focus":1,"status":"answer","basis":"excerpt","text":"'
                              + claim + r'\n\n')
            self.assertEqual(len(events), 1)
            self.assertNotIn('preview_kind', events[0])

    def test_public_synopsis_variants_share_only_the_same_request(self):
        def key(question):
            return _web_cache_key(bibliographic_web_query(question))

        first = '¿De qué trata Solaris de Stanisław Lem?'
        self.assertEqual(key(first), key('¿Cuál es el argumento de Solaris de Stanisław Lem?'))
        for different in ('¿Quién escribió Solaris de Stanisław Lem?',
                          '¿De qué trata Solaris de Stanisław Lem sin spoilers?',
                          '¿De qué va Solaris de Stanisław Lem en inglés?',
                          '¿Cuál es el argumento de Solaris de otro autor?'):
            self.assertNotEqual(key(first), key(different))

    def test_approved_public_plot_reused_across_phrasings_and_invalidated_when_revised(self):
        from .mysql_quick_answers import invalidate_plot, mysql_quick_answer

        db = SimpleNamespace(alias='bibliographic-test')
        work = ('01', 'Solaris', 'Stanisław Lem')
        with patch('core.mysql_quick_answers._matches', return_value=[work]), \
             patch('core.mysql_quick_answers._translated_plot', side_effect=[
                 ChatResult('Argumento anterior.', 'answered', intent='summary'),
                 ChatResult('Argumento revisado.', 'answered', intent='summary'),
             ]) as translate:
            first = mysql_quick_answer('¿De qué trata Solaris?', [], db=db)
            second = mysql_quick_answer('¿De qué va Solaris?', [], db=db)
            self.assertEqual(first.text, second.text)
            self.assertTrue(second.diagnostics['public_evidence_cache_hit'])
            translate.assert_called_once()
            invalidate_plot(work[0])
            updated = mysql_quick_answer('¿De qué trata Solaris?', [], db=db)
            self.assertEqual(updated.text, 'Argumento revisado.')
            self.assertEqual(translate.call_count, 2)

    def test_research_worker_completes_redundant_job_with_existing_catalogue_evidence(self):
        from .mysql_research import run_one

        job = ('01', 'summary', 1, 'Solaris', 'Stanisław Lem', 'lease')
        provider = Mock()
        db = object()
        with patch('core.mysql_research._claim', return_value=job), \
             patch('core.mysql_research._locally_covered', return_value=True) as covered, \
             patch('core.mysql_research._finish_job', return_value=0) as finish:
            result = run_one(db, allowed=lambda: True, fetch=provider)
        provider.assert_not_called()
        covered.assert_called_once()
        finish.assert_called_once()
        self.assertEqual((result['status'], result['provider'], result['new_sources']),
                         ('verified', 'catalogue', 0))

    def test_first_time_reader_can_ask_for_help_without_taking_over_book_requests(self):
        self.assertIn('relato corto', local_social('Wena, casi nunca leo. ¿Cómo me puedes ayudar?'))
        self.assertIn('recomendarte lecturas', local_social('¿Qué puedes hacer por mí?'))
        self.assertIsNone(local_social('No leo mucho. ¿Puedes ayudarme a entender Solaris?'))

    def test_explicit_topic_change_keeps_the_original_title_and_author(self):
        from .ai_narrative_answers import request_for

        request = request_for('Ya, cambiemos de tema. ¿De qué va Kentukis, de Samanta Schweblin?')
        self.assertEqual((request['task'], request['title'], request['author_hint']),
                         ('summary', 'Kentukis', 'Samanta Schweblin'))

    def test_opening_that_expresses_a_memory_can_lead_to_a_scene(self):
        from .literary_research import is_plot_description, rank_candidates

        question = 'Me suena una niña que cruza una puerta y le ofrecen cambiar sus ojos por botones'
        self.assertTrue(is_plot_description(question))
        self.assertFalse(is_plot_description('Me suena Kentukis, ¿quién lo escribió?'))
        partial = {'kind': 'book', 'title': 'Otro cuento', 'author': 'Autor de prueba',
                   'description': 'Una niña cruza la puerta y recoge unos botones.'}
        self.assertEqual(rank_candidates(question, [partial]), [])

    def test_colloquial_recommendation_and_exact_pagination_take_different_routes(self):
        from .ai_quick_answers import quick_answer
        from .literary_constraints import constraints_match, recommendation_constraints

        question = 'oyee recomiendame un libro pa aprender Python de cero'
        self.assertTrue(is_topic_recommendation(question))
        constraints = recommendation_constraints(question)
        self.assertTrue(constraints['beginner'])
        self.assertFalse(constraints_match({'description': 'Optimización de compiladores avanzada.'}, constraints))
        answer = quick_answer(question)
        self.assertIsNotNone(answer)
        self.assertEqual(len(answer.books), 1)
        self.assertIn('Python', answer.books[0]['title'])
        self.assertTrue(requires_exact_text('¿Cuál es la página exacta donde sale eso?'))
        self.assertFalse(requires_exact_text('Busco libros sobre páginas web accesibles'))

    def test_return_by_author_only_selects_a_unique_previously_verified_work(self):
        from .literary_focus import first_question_requested, prepare_focus

        verified = {'title': 'El sistema del tacto', 'author': 'Alejandra Costamagna'}
        unknown = {'title': 'En voz baja', 'author': 'Alejandra Costamagna',
                   'identity_status': 'reader_request'}
        other = {'title': 'Kentukis', 'author': 'Samanta Schweblin'}
        state = {'active_work': other, 'work_order': [verified, unknown, other]}
        prepare_focus(state, 'No me gustó el cambio de tema, volvamos al de Costamagna')
        self.assertEqual(state['active_work'], verified)
        self.assertTrue(state['_focus_navigation'])
        state['work_order'] = [verified, {**verified, 'title': 'En voz baja'}, other]
        prepare_focus(state, 'Volvamos al de Costamagna')
        self.assertFalse(state.get('_focus_navigation'))
        self.assertTrue(first_question_requested('¿Cuál era mi primera pregunta en este chat?'))

    def test_plan_keeps_explicit_request_to_avoid_the_ending(self):
        from .literary_ai import avoids_spoilers, simple_research_plan

        plan = simple_research_plan('¿De qué trata Solaris sin spoilers?', 'summary')
        self.assertFalse(plan['spoilers_requested'])
        self.assertTrue(avoids_spoilers('No me sapees el final. ¿Cuál es la premisa?'))
        self.assertFalse(avoids_spoilers('Cuéntame el desenlace con spoilers'))

    def test_book_club_concern_remains_a_reading_conversation(self):
        from .ai_conversation_repair import _reading_group_concern

        self.assertTrue(_reading_group_concern('por que da verguenza hablar en un club de lectura'))
        self.assertFalse(_reading_group_concern('me da miedo el club de lectura recomienda libros sobre ansiedad'))

    def test_verified_original_title_and_spanish_title_keep_the_same_identity(self):
        from .ai_narrative_answers import reviewed_narrative_answer

        for title in ('El libro de la almohada', 'Makura no Sōshi'):
            with self.subTest(title=title):
                result = reviewed_narrative_answer(f'¿De qué trata {title}?', [])
                self.assertIsNotNone(result)
                self.assertIn('Sei Shōnagon', result.text)
                self.assertIn('satoriediciones.com', result.text)

    def test_overlapping_public_lookup_uses_one_provider_call_and_isolates_results(self):
        barrier = Barrier(3)

        def lookup(_):
            barrier.wait(timeout=3)
            return retrieve_web('De qué trata Frankenstein de Mary Shelley')

        def provider(_):
            sleep(.25)
            return SearchResults([{'title': 'Frankenstein'}], status='ok')

        with patch('core.literary_search._retrieve_web', side_effect=provider) as network:
            with ThreadPoolExecutor(max_workers=3) as pool:
                rows = list(pool.map(lookup, range(3)))
        self.assertEqual(network.call_count, 1)
        rows[0][0]['title'] = 'modificado localmente'
        self.assertEqual(rows[1][0]['title'], 'Frankenstein')

    def test_vector_reused_while_chat_is_busy_and_key_keeps_negations_and_model(self):
        embedder = Mock()
        embedder.embed.return_value = [[.25] * WIDTH]
        with patch('core.mysql_semantic.make_embedder', return_value=embedder), \
                patch('core.mysql_semantic.model_key', return_value=b'a' * 32), \
                patch('core.ai_concurrency.lease_active', side_effect=[False, True, True]):
            original = _search_vector('novelas con terror', b'a' * 32)
            reused = _search_vector('novelas con terror', b'a' * 32)
            self.assertEqual(original.tolist(), reused.tolist())
            self.assertIsNone(_search_vector('novelas sin terror', b'a' * 32))
            self.assertIsNone(_search_vector('novelas con terror', b'b' * 32))
        embedder.embed.assert_called_once()

    def test_concern_can_follow_the_event_without_taking_over_a_book_request(self):
        self.assertTrue(_presentation_concern('el jueves tengo una exposicion y me da miedo quedarme en blanco'))
        self.assertTrue(_presentation_concern('estoy nerviosa porque tengo que hablar en publico'))
        self.assertFalse(_presentation_concern('me da miedo exponer, recomiendame libros sobre oratoria'))
