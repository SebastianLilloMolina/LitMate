from django.test import SimpleTestCase
from unittest.mock import MagicMock, patch

from .mysql_narrative_graph import _request, extract_edges
from .mysql_retrieval import _narrative_passage, merge_ranked
from .mysql_semantic import cmu_excerpt
from .mysql_translation import fidelity_issue


class NarrativeGraphTests(SimpleTestCase):
    def test_literal_links_reject_negation_quotation_and_one_edition_duplicates(self):
        body = ('Alicia Robles ayudó a Bruno Fuentes durante el viaje. '
                'Bruno Fuentes llegó a Valparaíso una mañana. '
                'Elena Robles no ayudó a Bruno Fuentes esa noche. '
                '«Alicia Robles conoció a Marta Silva» escribió Ana. '
                'Si Alicia Robles llegó a Santiago, estaría muy cansada.')
        location = f'capítulo/sección 3: III; caracteres 10–{len(body)+10}'
        edges = extract_edges([('uno',location,body),('dos',location,body)])
        self.assertEqual([edge[4] for edge in edges],['social','location','participation'])
        for edge in edges:
            self.assertEqual(body[edge[2]-10:edge[2]-10+len(edge[7])],edge[7])
        self.assertEqual(edges[0][5:7],('Alicia Robles','Bruno Fuentes'))

    def test_spoiler_and_desired_ending_are_distinct(self):
        self.assertEqual(_request('¿Cómo termina Niebla?',[])[0],'ending')
        self.assertEqual(_request('Resumen de Niebla sin spoilers',[])[0],'spoiler_free')
        self.assertIsNone(_request('¿Qué película adapta Niebla?',[]))

    def test_relationship_question_keeps_both_names_and_the_work(self):
        slot, request = _request('¿Qué relación tienen Alicia Robles y Bruno Fuentes en Cuaderno lunar?', [])
        self.assertEqual(slot,'relationships')
        self.assertEqual(request['title'],'cuaderno lunar')
        self.assertEqual(request['pair'],{'alicia robles','bruno fuentes'})

    def test_authors_with_the_same_title_ask_for_disambiguation(self):
        from .mysql_quick_answers import mysql_quick_answer

        identities = [('uno','Cuaderno lunar','Alicia Robles'),('dos','Cuaderno lunar','Laura Vega')]
        with patch('core.mysql_quick_answers._matches', return_value=identities):
            answer = mysql_quick_answer('¿Quién escribió Cuaderno lunar?', [], db=MagicMock())
        self.assertEqual(answer.status,'clarification')
        self.assertIn('Alicia Robles',answer.text)
        self.assertIn('Laura Vega',answer.text)

    def test_hybrid_ranking_combines_evidence_and_favors_agreement(self):
        works = [{'work_id': str(i), 'kind':'book'} for i in range(3)]
        passage = {**works[1], 'kind':'web', 'description':'Pasaje documentado'}
        sources = merge_ranked(works, [works[1], passage, works[2]])
        self.assertEqual(sources[:2], [works[1], passage])
        self.assertEqual(len(sources), 4)

    def test_explicit_recollection_reaches_semantic_search_but_generic_themes_do_not(self):
        from .literary_candidates import _memory_candidates
        from django.test import override_settings

        with override_settings(LITMATE_MYSQL_RESEARCH_ALIAS='research'), \
                patch('core.mysql_public_memory.database_alias', return_value=''), \
                patch('core.mysql_retrieval.mysql_rag_candidates', return_value=[]) as lexical, \
                patch('core.mysql_semantic.retrieve', return_value=[]) as semantic:
            message = 'Recuerdo una novela con un proyectil disparado por un cañón hacia la Luna'
            _memory_candidates(message)
            lexical.assert_called_once_with(message, expand_recall=True)
            semantic.assert_called_once_with(message)
            _memory_candidates('Recomiéndame una novela sobre viajes a la Luna')
            semantic.assert_called_once()

    def test_bilingual_clues_require_bound_licensed_evidence_and_respect_counts(self):
        from .literary_research import rank_candidates
        from .mysql_retrieval import _sources

        plot = 'A governess cares for two children who see ghosts in the old manor.'
        primary = _sources(('work', 'The manor', 'Example Author', 'https://example.org/book',
                            'Corpus contributors', plot), plot)
        question = 'Recuerdo una institutriz que cuida a dos niños y ve fantasmas en una mansión'
        ranked = rank_candidates(question, primary)
        self.assertEqual(ranked[0]['confidence'], 'supported')
        self.assertTrue({'institutriz', 'fantasmas', 'mansion'} <= set(ranked[0]['matched_clues']))
        self.assertIn(plot, [item['text'] for item in ranked[0]['evidence']])
        self.assertEqual(rank_candidates(question.replace('dos', 'tres'), primary), [])
        self.assertFalse(rank_candidates(question, [primary[0], {**primary[1], 'policy': ''}]))

    def test_query_expansion_counts_alternative_spellings_as_one_concept(self):
        from .recall_vocabulary import query_terms

        self.assertEqual(query_terms(['bote', 'lancha']), ())
        self.assertIn('lifeboat', query_terms(['bote', 'salvavidas']))

    def test_same_sentence_outweighs_clues_scattered_across_a_sequel(self):
        from .literary_research import rank_candidates
        from .mysql_retrieval import _sources

        opening = 'They fire a projectile from a cannon on a voyage to the moon.'
        sequel = 'They remember an earlier trip to the moon. A cannon launches a projectile into the mountains.'
        evidence = _sources(('first', 'First Journey', 'Example Author', 'https://example.org/first',
                             'Corpus authors', opening), opening)
        evidence += _sources(('sequel', 'Second Journey', 'Example Author', 'https://example.org/second',
                              'Corpus authors', sequel), sequel)
        ranked = rank_candidates('Recuerdo un proyectil y un cañón que llegan a la Luna', evidence)
        self.assertEqual([candidate['title'] for candidate in ranked if candidate['confidence'] == 'supported'],
                         ['First Journey'])

    def test_index_selection_distinguishes_a_short_plot_from_commentary(self):
        self.assertEqual(cmu_excerpt(' Many critics found fault with the plot. '), '')
        self.assertIn('accident-prone',cmu_excerpt(' The novel concerns a man who is unnaturally accident-prone.'))
        self.assertNotIn('it:',cmu_excerpt(' A researcher loses his instruments while crossing the mountains. it:Libro'))

    def test_english_source_selects_middle_evidence_without_adding_an_ending(self):
        opening = 'Anna enters the village to find her sister and studies the trail near the river. '
        middle = 'Together the siblings compare the letters hidden in the abandoned school and find a different date. '
        plot = opening * 8 + middle * 12 + 'At last the villain dies in the final hours of travel. ' * 7
        passage = _narrative_passage(plot)
        self.assertIn(opening.strip(),passage)
        self.assertIn(middle.strip(),passage)
        self.assertNotIn('villain dies',passage)

    def test_licensed_ending_requires_an_explicit_late_signal(self):
        from .mysql_retrieval import _ending_passage

        opening = 'Finally, Elena arrives at the starting point of her journey. '
        middle = ('A cart carries the old letters down the road and she tries to follow it. ' * 9)
        closing = 'In the end, Elena brings the letters back to the village archive. '
        passage, proof = _ending_passage(opening + middle + closing)
        self.assertIn('village archive', passage)
        self.assertTrue(passage.startswith(proof))
        self.assertEqual(_ending_passage(opening + middle), ('', ''))

    def test_translation_diagnostics_distinguish_numeric_changes_and_negation(self):
        self.assertEqual(fidelity_issue('He did not leave the cabin in 1910.',
            'El viajero salió de la cabaña de la montaña en 1910.'),'possible_negation_loss')
        self.assertEqual(fidelity_issue('He did not leave the cabin in 1910.',
            'El viajero no salió de la cabaña de la montaña en 1920.'),'numeric_mismatch')
        self.assertEqual(fidelity_issue('He did not leave the cabin in 1910.',
            'El viajero no salió de la cabaña de la montaña en 1910.'),'')

    def test_foreign_passage_stays_literal_inside_spanish_presentation(self):
        from core.literary_ai import ChatResult
        from core.literary_presentation_language import localize_result

        original = 'Pasaje original en inglés.\n\n- **Chapter 3**. «I could not tell her, “but I tried”.»'
        result = ChatResult(original,'answered',intent='analysis',
                            diagnostics={'literal_original_excerpt':True})
        client = MagicMock()
        localize_result(result,'Busca un pasaje de esta obra',client,'qwen')
        self.assertEqual(result.text,original)
        self.assertEqual(result.status,'answered')
        client.assert_not_called()

    def test_summary_cannot_turn_point_of_departure_into_destination(self):
        from .literary_quality import unsupported_transport_destination

        self.assertTrue(unsupported_transport_destination(
            'La pieza fue llevada a Londres en la mañana.',
            'She brought the piece from London early that morning.'))
        self.assertFalse(unsupported_transport_destination(
            'La pieza fue llevada a Londres en la mañana.',
            'She brought the piece to London early that morning.'))
