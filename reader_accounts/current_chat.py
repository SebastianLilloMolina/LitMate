"""Restauración y borrado explícito del chat activo, acotados a su propietario."""
import secrets

from django.db import DatabaseError, connections, transaction
from django.http import Http404, JsonResponse
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from core.literary_ai import ChatResult, MAX_HISTORY, sanitized_history
from core.literary_ai_views import HISTORY_KEY, STREAM_NONCE_KEY
from core.models import ConversacionIA, MensajeIA
from .models import QueryOperation
from .locking import reader_lock


def active_conversation(request):
    state = request.session.get(HISTORY_KEY, {})
    if not request.user.is_authenticated or not isinstance(state, dict):
        return None
    if state.get('owner') != 'user:' + str(request.user.pk):
        return None
    return ConversacionIA.objects.filter(
        pk=state.get('conversation_id'), usuario=request.user,
    ).first()


@never_cache
@require_GET
def current(request):
    try:
        conversation = active_conversation(request)
        messages = []
        truncated = False
        if conversation:
            rows = list(conversation.mensajes.order_by('-id')[:201])
            truncated = len(rows) > 200
            for row in reversed(rows[:200]):
                if row.rol in {'user', 'assistant'}:
                    item = {'role': row.rol, 'text': row.contenido,
                        'books': row.metadata_json.get('display_books', row.metadata_json.get('books', [])),
                        'status': row.metadata_json.get('delivery_status', 'completed')}
                    if row.rol == 'user' and item['status'] == 'failed':
                        item['error_message'] = row.metadata_json.get('delivery_message', '')
                    messages.append(item)
        elif not request.user.is_authenticated:
            state = request.session.get(HISTORY_KEY, {})
            for turn in state.get('turns', []) if isinstance(state, dict) else []:
                messages.extend([{'role': 'user', 'text': turn.get('question', '')},
                    {'role': 'assistant', 'text': turn.get('answer', ''),
                     'books': turn.get('display_books') or turn.get('books', [])}])
        return JsonResponse({'conversation_id': conversation.pk if conversation else None,
            'messages': messages, 'truncated': truncated})
    except DatabaseError:
        return JsonResponse({'response': 'No pudimos recuperar la conversación. Vuelve a intentarlo.'}, status=503)


def restored_context(conversation):
    from core.genre_recommendations import remember_recommendations
    from core.literary_conversation import remember_topic, resolve_topic_context
    from core.literary_focus import prepare_focus, remember_focus
    from core.literary_identity import work_identity
    from core.literary_inquiry import prepare_inquiry

    state = {'owner': 'user:' + str(conversation.usuario_id), 'conversation_id': conversation.pk,
             'turns': []}
    messages = conversation.mensajes.filter(rol__in=['user', 'assistant'])
    recent = list(messages.order_by('-pk')[:161])
    rows = list(reversed(recent[:160]))
    # Anclas tempranas para historiales largos. No se envía el prefijo al
    # modelo: el historial efectivo sigue limitado por MAX_HISTORY.
    if len(recent) > 160:
        rows = list(messages.filter(pk__lt=rows[0].pk).order_by('pk')[:24]) + rows
    pending = {}
    legacy = None
    for row in rows:
        metadata = row.metadata_json if isinstance(row.metadata_json, dict) else {}
        operation = metadata.get('reader_operation')
        if row.rol == 'user':
            state.setdefault('first_question', row.contenido)
            if type(operation) is int:
                pending[operation] = row
                legacy = None
            else:
                legacy = row
            continue
        question = pending.pop(operation, None) if type(operation) is int else legacy
        legacy = None
        if question is None:
            continue
        turn_question = question.contenido
        if not prepare_inquiry(state, turn_question):
            prepare_focus(state, turn_question)
        original_time = question.fecha_envio.timestamp()
        context = resolve_topic_context(turn_question, state, now=original_time)
        remember_topic(state, turn_question, context, now=original_time)
        diagnostics = metadata.get('diagnostics') or {}
        if diagnostics.get('inquiry_options') and state.get('work_inquiry'):
            state['work_inquiry']['options'] = diagnostics['inquiry_options']
        status = metadata.get('status')
        if status not in {'answered', 'answer'}:
            remember_recommendations(state, turn_question, context,
                                     ChatResult('', status or '', intent=row.intencion_detectada or ''))
            continue
        sources = [source for source in (metadata.get('sources') or [])[:8] if isinstance(source, dict)]
        by_id = {source.get('id'): source for source in sources}
        books = [{**book, **work_identity(by_id.get(book.get('source_id'), book))}
                 for book in (metadata.get('books') or [])[:6] if isinstance(book, dict)]
        turns = sanitized_history([{'question': turn_question, 'answer': row.contenido,
                                    'accepted': True, 'intent': row.intencion_detectada or '',
                                    'basis': metadata.get('basis', ''), 'sources': sources, 'books': books}])
        if not turns:
            continue
        turn = turns[0]
        turn['intent'] = (row.intencion_detectada or '')[:60]
        remember_recommendations(state, turn_question, context, ChatResult(
            row.contenido, 'answered', intent=turn['intent'], sources=sources, books=books))
        if diagnostics.get('inquiry_selected') and state.get('work_inquiry'):
            state['work_inquiry']['selected'] = diagnostics['inquiry_selected']
        if diagnostics.get('author_entity'):
            turn['author_entity'] = diagnostics['author_entity']
        if books and (row.intencion_detectada == 'bibliography' or len(books)>1 and (
                diagnostics.get('comparison_premises') or diagnostics.get('compound_questions'))):
            turn['ordered_books'] = True
        remember_focus(state, turn, on_date=timezone.localdate(row.fecha_envio))
        state['turns'] = (state['turns'] + [turn])[-MAX_HISTORY:]
    state.pop('_inquiry_turn', None)
    state.pop('_focus_selected', None)
    state.pop('_focus_navigation', None)
    state.pop('_focus_navigation_followup', None)
    return state


@never_cache
@login_required
@require_POST
@csrf_protect
def resume(request, pk):
    try:
        with reader_lock(request.reader_actor), transaction.atomic(using='accounts'):
            conversation = ConversacionIA.objects.filter(pk=pk, usuario=request.user).first()
            if conversation is None:
                raise Http404
            if QueryOperation.objects.filter(actor=request.reader_actor, status='pending',
                                             expires_at__gt=timezone.now()).exists():
                return JsonResponse({'response': 'Espera a que termine la consulta en curso.'}, status=409)
            request.session[HISTORY_KEY] = restored_context(conversation)
            request.session[STREAM_NONCE_KEY] = secrets.token_urlsafe(32)
            request.session.modified = True
    except DatabaseError:
        return JsonResponse({'response': 'No pudimos retomar la conversación. Vuelve a intentarlo.'}, status=503)
    return redirect('chatbot_page')


@never_cache
@require_POST
@csrf_protect
def clear(request):
    if request.POST.get('confirm') != 'delete-current-conversation':
        return JsonResponse({'response': 'Confirma que deseas borrar la conversación actual.'}, status=400)
    try:
        with reader_lock(request.reader_actor), transaction.atomic(using='accounts'):
            if QueryOperation.objects.filter(actor=request.reader_actor, status='pending',
                                             expires_at__gt=timezone.now()).exists():
                return JsonResponse({'response': 'Espera a que termine la consulta antes de borrar el chat.'}, status=409)
            conversation = active_conversation(request)
            # Una pestaña antigua no debe borrar el chat que otra acaba de abrir.
            expected = request.POST.get('conversation_id', '')
            if expected != (str(conversation.pk) if conversation else ''):
                return JsonResponse({'response': 'El chat cambió en otra pestaña. Recarga antes de borrarlo.'}, status=409)
            if conversation:
                operation_ids = [row.get('reader_operation') for row in
                    conversation.mensajes.values_list('metadata_json', flat=True)]
                QueryOperation.objects.filter(actor=request.reader_actor, pk__in=[
                    value for value in operation_ids if value is not None]).update(
                        result={'response': 'Esta conversación fue eliminada.', 'books': []}, stream_token=None)
                # El Collector de Django también intenta actualizar un log del
                # catálogo que vive en otra base. El borrado privado se limita
                # a estas dos tablas, ambas verificadas por propietario.
                connection = connections['accounts']
                quote = connection.ops.quote_name
                with connection.cursor() as cursor:
                    cursor.execute(f'DELETE FROM {quote(MensajeIA._meta.db_table)} WHERE conversacion_id = %s',
                                   [conversation.pk])
                    cursor.execute(f'DELETE FROM {quote(ConversacionIA._meta.db_table)} WHERE id = %s AND usuario_id = %s',
                                   [conversation.pk, request.user.pk])
        request.session.pop(HISTORY_KEY, None)
        request.session[STREAM_NONCE_KEY] = secrets.token_urlsafe(32)
        request.session.modified = True
        return JsonResponse({'cleared': True})
    except DatabaseError:
        return JsonResponse({'response': 'No pudimos borrar la conversación. Vuelve a intentarlo.'}, status=503)
