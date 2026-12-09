"""Bandeja privada y avisos persistentes procesados por el trabajador de correo."""
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.dateparse import parse_datetime

from .models import AccountEmail, NotificationPreference, ReaderNotification


SOCIAL_TOPICS = {
    'comment': 'Comentarios en mis reseñas', 'reply': 'Respuestas a mis comentarios',
    'mention': 'Menciones', 'like': 'Me gusta', 'follow': 'Nuevos seguidores',
}
LABELS = {
    'review': 'Tu reseña quedó guardada', 'comment': 'Comentaron tu reseña',
    'reply': 'Respondieron a tu comentario', 'mention': 'Te mencionaron en una reseña',
    'like': 'A un lector le gustó tu reseña', 'follow': 'Un lector comenzó a seguirte',
    'moderated': 'Una reseña fue retirada por moderación',
    'moderated_comment': 'Un comentario fue retirado por moderación',
    'approved': 'Suscripción de prueba confirmada', 'rejected': 'Pago de prueba rechazado',
    'payment_approved': 'Pago Webpay confirmado', 'payment_rejected': 'Pago Webpay rechazado',
    'scheduled_pro': 'Preferencia de cambio a Lector Pro',
    'cancelled': 'Cancelación programada', 'reactivated': 'Cancelación anulada',
    'free_change': 'Cambio a Gratuito confirmado',
    'ending': 'Tu suscripción está por vencer', 'expired': 'Tu suscripción terminó',
    'password': 'Tu contraseña cambió', 'verify': 'Verifica tu correo de LitMate',
    'recovery': 'Restablece tu contraseña de LitMate',
}
REVIEW_EVENTS = {'review', 'comment', 'reply', 'mention', 'like'}
PAYMENT_EVENTS = {'approved', 'rejected', 'payment_approved', 'payment_rejected'}
SUBSCRIPTION_EVENTS = {'cancelled', 'reactivated', 'ending', 'expired', 'scheduled_pro'}
VERIFY_SALT = 'litmate.verify-account.v1'


def money(amount, currency):
    return ('$' + format(amount, ',.0f').replace(',', '.') if currency == 'CLP'
            else format(amount, '.2f')) + ' ' + currency


def email_available():
    backend = settings.EMAIL_BACKEND
    return not backend.endswith('.dummy.EmailBackend') and bool(
        getattr(settings, 'LITMATE_WELCOME_EMAIL_ENABLED', False)
        or getattr(settings, 'LITMATE_READER_EMAIL_ENABLED', False))


def _address(user):
    if not user.is_active or not user.email or user.email.casefold().endswith('.invalid'):
        return None
    return AccountEmail.objects.filter(user=user, normalized=user.email.strip().casefold()).first()


def _proof(record):
    return salted_hmac(VERIFY_SALT, record.normalized, algorithm='sha256').hexdigest()


def verification_path(user):
    record = _address(user)
    if record and record.verified_at is None:
        return reverse('reader_verify_email', args=[signing.dumps([record.pk, _proof(record)], salt=VERIFY_SALT)])
    return ''


def verify_address(token, *, apply=False):
    from django.utils.crypto import constant_time_compare

    try:
        pk, proof = signing.loads(token, salt=VERIFY_SALT, max_age=86400)
        if not isinstance(pk, int) or not isinstance(proof, str):
            return False
    except (signing.BadSignature, TypeError, ValueError):
        return False
    record = AccountEmail.objects.select_related('user').filter(pk=pk, user__is_active=True, verified_at=None).first()
    if (not record or record.normalized != record.user.email.strip().casefold()
            or not constant_time_compare(proof, _proof(record))):
        return False
    if not apply:
        return True
    return bool(AccountEmail.objects.filter(pk=pk, normalized=record.normalized, verified_at=None)
                .update(verified_at=timezone.now()))


def emit(user_id, kind, event, target='', *, actor_id=None):
    """Usa claves estables. El correo sale después del commit de la operación."""
    if actor_id == user_id or not user_id:
        return
    send = email_available()
    if kind in SOCIAL_TOPICS and send:
        topics = NotificationPreference.objects.filter(user_id=user_id).values_list('email_topics', flat=True).first()
        send = kind in (topics or [])
    _, created = ReaderNotification.objects.get_or_create(
        recipient_id=user_id, event=event, defaults={
            'kind': kind, 'target': str(target), 'email_state': 'pending' if send else 'off',
            'next_attempt': timezone.now() if send else None,
        })
    if created and send:
        from .welcome import wake_worker
        wake_worker()


def request_verification(user):
    if not email_available():
        return False
    record = _address(user)
    if record is None or record.verified_at is not None:
        return False
    period = int(timezone.now().timestamp()) // 900
    emit(user.pk, 'verify', f'verify:{period}')
    return True


def _recovery_fingerprint(user):
    return salted_hmac('litmate.recovery-queue.v1', user.password + '\n' + user.email).hexdigest()[:32]


def request_recovery(user):
    slot = int(timezone.now().timestamp()) // 300
    fingerprint = _recovery_fingerprint(user)
    emit(user.pk, 'recovery', f'recovery:{slot}:{fingerprint}', fingerprint)


def _recovery_path(notice):
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    user = notice.recipient
    if (notice.target != _recovery_fingerprint(user)
            or (timezone.now() - notice.created_at).total_seconds() >= settings.PASSWORD_RESET_TIMEOUT):
        return ''
    return reverse('password_reset_confirm', args=[urlsafe_base64_encode(force_bytes(user.pk)),
                                                   default_token_generator.make_token(user)])


def destination(notice, *, for_email=False):
    if notice.kind == 'free_change':
        payment = _free_change(notice)
        return reverse('sim_free_receipt', args=[payment.pk]) if payment else ''
    if notice.kind in PAYMENT_EVENTS | REVIEW_EVENTS | {'follow'}:
        try:
            UUID(notice.target)
        except (ValueError, TypeError):
            return ''
    if notice.kind in PAYMENT_EVENTS:
        from .checkout_models import SimulatedOrder
        if SimulatedOrder.objects.filter(pk=notice.target, user=notice.recipient).exists():
            return reverse('sim_receipt', args=[notice.target])
    if notice.kind in SUBSCRIPTION_EVENTS:
        return reverse('sim_subscription')
    if notice.kind in REVIEW_EVENTS:
        post, actor, comment = _social_context(notice)
        if post is not None and (not for_email or notice.kind == 'review' or actor is not None):
            suffix = f'?comentario={comment.pk}#comentario-{comment.pk}' if comment else ''
            return reverse('social_post', args=[post.pk]) + suffix
    if notice.kind == 'follow':
        from .models import Follow
        from .social_policy import public_profiles
        followers = public_profiles().filter(public_id=notice.target)
        if Follow.objects.filter(follower__in=followers, target__user=notice.recipient).exists():
            return reverse('social_public_profile', args=[notice.target])
    if notice.kind in {'moderated', 'moderated_comment', 'password'}:
        return reverse('perfil')
    if notice.kind == 'verify':
        return verification_path(notice.recipient)
    if notice.kind == 'recovery' and for_email:
        return _recovery_path(notice)
    return ''


def _local_date(value):
    from zoneinfo import ZoneInfo
    return value.astimezone(ZoneInfo('America/Santiago')).strftime('%d/%m/%Y %H:%M') if value else ''


def _free_change(notice):
    from suscripciones.models import HistorialPago
    from .simulated_checkout import FREE_CHANGE_PROVIDER

    if not notice.target.isascii() or not notice.target.isdecimal():
        return None
    return HistorialPago.objects.filter(pk=notice.target, usuario=notice.recipient,
        metodo_pago=FREE_CHANGE_PROVIDER, estado='completado', monto=0).first()


def _social_context(notice):
    from .models import PostLike
    from .social_policy import public_profiles, visible_comments, visible_posts

    post = visible_posts(notice.recipient).filter(pk=notice.target).first()
    if post is None or notice.kind == 'review':
        return post, None, None
    # En correos solo se incluyen detalles de interacciones públicas que aún existen.
    if post.visibility != post.Visibility.PUBLIC:
        return post, None, None
    parts = notice.event.split(':')
    if notice.kind == 'like' and len(parts) == 3 and parts[0] == 'like' and parts[2].isdigit():
        actor = public_profiles().filter(pk=int(parts[2])).first()
        if actor and PostLike.objects.filter(author=actor, post=post).exists():
            return post, actor, None
    if notice.kind in {'comment', 'reply', 'mention'} and len(parts) == 2 and parts[0] == 'comment':
        try:
            comment_id = UUID(parts[1])
        except ValueError:
            return post, None, None
        comment = visible_comments(post, notice.recipient).filter(pk=comment_id).first()
        if comment and public_profiles().filter(pk=comment.author_id).exists():
            return post, comment.author, comment
    return post, None, None


def _book_title(post):
    from core.models import Libro

    if not post or not post.catalogue_id:
        return ''
    try:
        return Libro.objects.filter(pk=post.catalogue_id).values_list('titulo', flat=True).first() or ''
    except DatabaseError:
        return ''


def _benefits(plan):
    if plan is None:
        return []
    return [('Consultas diarias', str(plan.limite_consultas_ia_diarias or 'Ilimitadas')),
            ('Libros guardados', f'Hasta {plan.limite_favoritos}' if plan.limite_favoritos else 'Sin límite')]


def _details(notice):
    if notice.kind in REVIEW_EVENTS:
        post, actor, comment = _social_context(notice)
        title = _book_title(post)
        book = f' de {title}' if title else ''
        if notice.kind == 'review':
            return f'Tu reseña{book} quedó guardada. Puedes revisarla en LitMate.', []
        name = actor.name if actor else 'Otro lector'
        messages = {'comment': f'{name} comentó tu reseña{book}.',
                    'reply': f'{name} respondió a tu comentario en la reseña{book}.',
                    'mention': f'{name} te mencionó en la reseña{book}.',
                    'like': f'A {name} le gustó tu reseña{book}.'}
        return messages[notice.kind], []
    if notice.kind == 'follow':
        from .social_policy import public_profiles
        profile = public_profiles().filter(public_id=notice.target).first()
        return f'{profile.name if profile else "Un lector"} comenzó a seguirte en LitMate.', []
    if notice.kind in {'moderated', 'moderated_comment'}:
        from .models import SocialComment, SocialPost
        if notice.kind == 'moderated_comment':
            comment = SocialComment.objects.filter(pk=notice.target, author__user=notice.recipient,
                                                   moderated=True).select_related('post').first()
            post = comment.post if comment else None
        else:
            post = SocialPost.objects.filter(pk=notice.target, author__user=notice.recipient,
                                             moderated=True).first() if notice.target else None
        title = _book_title(post)
        content = ('Tu comentario', 'retirado') if notice.kind == 'moderated_comment' else ('Tu reseña', 'retirada')
        book = f' sobre {title}' if title else ''
        return f'{content[0]}{book} se ha {content[1]} por moderación.', []
    if notice.kind == 'free_change':
        change = _free_change(notice)
        if change:
            return ('El plan Gratuito se aplicó inmediatamente. Conservamos tus datos y el consumo de hoy.',
                    [('Plan actual', change.plan.nombre), ('Precio mensual', money(change.monto, change.moneda)),
                     ('Fecha del cambio', _local_date(change.fecha_pago)), *_benefits(change.plan)])
    if notice.kind in PAYMENT_EVENTS:
        from .checkout_models import SimulatedOrder
        order = SimulatedOrder.objects.filter(pk=notice.target, user=notice.recipient).select_related('payment__plan').first()
        if order:
            from suscripciones.models import HistorialPago
            from .simulated_checkout import WEBPAY_PROVIDER
            commercial = order.payment.metodo_pago == WEBPAY_PROVIDER
            amount_label = ('Importe pagado' if order.state == 'approved' else 'Importe solicitado') if commercial else 'Importe de prueba'
            values = [('Plan', order.plan_name), (amount_label, money(order.payment.monto, order.payment.moneda)),
                      ('Estado', order.get_state_display()), ('Activación', _local_date(order.activated_at)),
                      ('Vencimiento', _local_date(order.access_until))]
            if order.source_reference:
                previous = HistorialPago.objects.filter(usuario=notice.recipient,
                    referencia_transaccion=order.source_reference).values_list('plan__nombre', flat=True).first()
                if previous:
                    values.insert(0, ('Plan anterior', previous))
            if order.state == 'approved':
                values.extend(_benefits(order.payment.plan))
            message = ('Webpay confirmó tu pago. El período tiene vencimiento y no programa cargos automáticos.'
                       if order.state == 'approved' else 'Webpay rechazó el pedido. Tu plan anterior se conserva.') if commercial else (
                           f'Webpay de integración confirmó tu plan {order.plan_name}. Esta operación no realizó ningún cobro.'
                           if order.state == 'approved' else
                           'Webpay de integración rechazó la operación. Tu plan anterior se conserva. No se realizó ningún cobro.')
            return message, [item for item in values if item[1]]
    if notice.kind in SUBSCRIPTION_EVENTS:
        from .checkout_models import SimulatedOrder
        from suscripciones.models import SuscripcionUsuario
        subscription = SuscripcionUsuario.objects.filter(usuario=notice.recipient).select_related('plan').first()
        end = parse_datetime(notice.target) if notice.target else None
        if end and timezone.is_naive(end):
            end = None
        plan_name = None
        if subscription and end == subscription.fecha_fin:
            plan_name = subscription.plan.nombre
        elif end:
            plan_name = (SimulatedOrder.objects.filter(user=notice.recipient, state='approved', access_until=end)
                         .values_list('plan_name', flat=True).first())
        values = [('Plan', plan_name)] if plan_name else []
        if end:
            values.append(('Vencimiento', _local_date(end)))
        descriptions = {
            'scheduled_pro': 'Guardaste tu preferencia por Lector Pro. Para activarlo al vencer el período anterior, confirma una nueva operación con Webpay.',
            'cancelled': 'Programaste la cancelación para el vencimiento indicado. Conservas los beneficios de ese período hasta esa fecha.',
            'expired': 'Terminó el período y se aplican las cuotas de Gratuito. Tus datos siguen en tu cuenta.',
            'ending': 'Tu período actual está por terminar. Puedes elegir tu próximo plan desde Mi suscripción.',
            'reactivated': 'Anulaste la cancelación programada. El período conserva su fecha original de vencimiento.',
        }
        return descriptions[notice.kind], values
    if notice.kind == 'password':
        return 'Si no reconoces este cambio, usa la recuperación de contraseña o contacta al equipo de LitMate.', []
    if notice.kind == 'verify':
        return 'Confirma tu dirección con el enlace de un solo uso. Está disponible durante 24 horas.', []
    if notice.kind == 'recovery':
        return 'Solicitaste restablecer tu contraseña. El enlace deja de funcionar al cambiarla. Si no lo solicitaste, puedes ignorar este correo.', []
    return 'Abre LitMate para consultar esta actividad en tu cuenta.', []


def _message(notice, path, connection):
    from .welcome import trace_headers

    description, details = _details(notice)
    origin = settings.LITMATE_PUBLIC_ORIGIN.rstrip('/')
    title = LABELS[notice.kind]
    action = {'verify': 'Verificar mi correo', 'recovery': 'Elegir una nueva contraseña', 'follow': 'Ver perfil',
              'comment': 'Ver comentario', 'reply': 'Ver respuesta', 'mention': 'Ver mención',
              'review': 'Ver mi reseña', 'like': 'Ver reseña', 'password': 'Ir a mi cuenta',
              'moderated': 'Ir a mi cuenta', 'moderated_comment': 'Ir a mi cuenta'}.get(notice.kind, 'Ir a Mi suscripción')
    if notice.kind in PAYMENT_EVENTS:
        action = 'Consultar comprobante' if notice.kind in {'approved', 'payment_approved'} else 'Ver resultado'
    context = {'name': notice.recipient.first_name or notice.recipient.username, 'title': title, 'action': action,
               'origin': origin, 'description': description, 'details': details,
               'url': origin + (path or reverse('reader_notifications')),
               'subscription_url': origin + reverse('sim_subscription') if notice.kind in PAYMENT_EVENTS | {'free_change'} else '',
               'optional': notice.kind in SOCIAL_TOPICS}
    if notice.kind in {'comment', 'reply', 'mention'}:
        post, actor, comment = _social_context(notice)
        if actor and comment and not post.spoiler:
            context['quote_author'] = actor.name
            context['quote'] = comment.body[:220] + ('…' if len(comment.body) > 220 else '')
    message = EmailMultiAlternatives(title, render_to_string('accounts/notifications/email.txt', context),
                                     settings.DEFAULT_FROM_EMAIL, [notice.recipient.email], connection=connection,
                                     headers=trace_headers(notice.kind, notice.pk))
    message.attach_alternative(render_to_string('accounts/notifications/email.html', context), 'text/html')
    return message


def queue_expirations():
    from suscripciones.models import SuscripcionUsuario
    from .payments import verified_payment

    now = timezone.now()
    rows = SuscripcionUsuario.objects.filter(estado='activa', plan__precio__gt=0,
        fecha_fin__gt=now-timedelta(days=2), fecha_fin__lte=now+timedelta(days=2)).select_related('plan')
    for sub in rows:
        kind = 'expired' if sub.fecha_fin <= now else 'ending'
        source = sub.fecha_fin.isoformat()
        if verified_payment(sub):
            emit(sub.usuario_id, kind, f'{kind}:{sub.pk}:{source}', source)


def process_one():
    if not email_available():
        return False
    now = timezone.now()
    pending = ReaderNotification.objects
    pending.filter(email_state='sending', updated_at__lt=now-timedelta(minutes=5)).update(email_state='uncertain')
    with transaction.atomic(using='accounts'):
        notice = pending.select_for_update().filter(email_state='pending', next_attempt__lte=now).order_by(
            'next_attempt', 'pk').first()
        if notice is None:
            return False
        notice.email_state = 'sending'
        notice.attempts += 1
        notice.save(update_fields=['email_state', 'attempts', 'updated_at'])
    address = _address(notice.recipient)
    path = destination(notice, for_email=True) if address else ''
    allowed = address and (notice.kind == 'verify' or address.verified_at is not None)
    if allowed and notice.kind in SOCIAL_TOPICS:
        topics = NotificationPreference.objects.filter(user=notice.recipient).values_list('email_topics', flat=True).first()
        allowed = bool(path and notice.kind in (topics or []))
    if allowed and notice.kind in {'approved', 'rejected'}:
        from .simulated_checkout import WEBPAY_TEST_PROVIDER, local_scenarios
        from .checkout_models import SimulatedOrder
        allowed = bool(path and (local_scenarios() or SimulatedOrder.objects.filter(
            pk=notice.target, user=notice.recipient, state=notice.kind,
            payment__metodo_pago=WEBPAY_TEST_PROVIDER).exists()))
    if allowed and notice.kind in PAYMENT_EVENTS | {'verify', 'recovery', 'free_change', 'review'}:
        allowed = bool(path)
    if allowed and notice.kind in {'ending', 'expired'}:
        from suscripciones.models import SuscripcionUsuario
        current = SuscripcionUsuario.objects.filter(usuario=notice.recipient, plan__precio__gt=0).first()
        allowed = bool(current and current.fecha_fin and current.fecha_fin.isoformat() == notice.target)
    state = 'off'
    if allowed:
        from .welcome import deliver
        state = deliver(lambda connection: _message(notice, path, connection), notice.attempts,
                        trace=(notice.kind, notice.pk))
    pending.filter(pk=notice.pk, email_state='sending').update(
        email_state=state, next_attempt=now + timedelta(minutes=5 * notice.attempts))
    return True
