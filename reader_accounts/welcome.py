"""Correo de alta persistente, procesado fuera de la petición de registro."""
from datetime import timedelta
import logging
import smtplib
import time
from threading import Event, Thread

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import close_old_connections, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import salted_hmac
from urllib.parse import urlsplit

from .models import WelcomeEmail


logger = logging.getLogger('litmate')
_wake = Event()


def enabled():
    return getattr(settings, 'LITMATE_WELCOME_EMAIL_ENABLED', False)


def enqueue(user):
    if not enabled() or not user.email or user.email.casefold().endswith('.invalid'):
        return
    WelcomeEmail.objects.using('accounts').get_or_create(
        user=user, defaults={'next_attempt': timezone.now()})
    wake_worker()


def wake_worker():
    transaction.on_commit(_wake.set, using='accounts')


def _claim():
    now = timezone.now()
    queue = WelcomeEmail.objects.using('accounts')
    # Si el proceso cayó tras entregar el mensaje a SMTP, asumir incertidumbre
    # evita repetir un correo que podría haber llegado.
    queue.filter(state='sending', updated_at__lt=now - timedelta(minutes=5)).update(state='uncertain')
    with transaction.atomic(using='accounts'):
        job = queue.select_for_update().filter(
            state='pending', next_attempt__lte=now).order_by('next_attempt', 'pk').first()
        if job is None:
            return None
        job.state = 'sending'
        job.attempts += 1
        job.save(update_fields=['state', 'attempts', 'updated_at'], using='accounts')
        return job.pk


def trace_headers(kind, pk):
    host = urlsplit(settings.LITMATE_PUBLIC_ORIGIN).hostname
    value = salted_hmac('litmate.mail.message-id.v1', f'{kind}:{pk}', algorithm='sha256').hexdigest()
    return {'Message-ID': f'<{value}@{host}>'}


def _message(job, connection):
    user = job.user
    origin = settings.LITMATE_PUBLIC_ORIGIN.rstrip('/')
    from .notifications import verification_path
    path = verification_path(user)
    title = 'Tu próxima historia comienza aquí'
    context = {'name': user.first_name or user.username, 'origin': origin, 'title': title,
               'description': 'Te damos la bienvenida a LitMate. Descubre libros con el asistente, organiza tus lecturas y comparte tus reseñas.',
               'action': 'Explorar LitMate', 'url': origin + '/',
               'verify_url': origin + path if path else ''}
    email = EmailMultiAlternatives(
        'Te damos la bienvenida a LitMate',
        render_to_string('accounts/notifications/email.txt', context),
        settings.DEFAULT_FROM_EMAIL, [user.email], connection=connection,
        headers=trace_headers('welcome', job.pk))
    email.attach_alternative(render_to_string('accounts/notifications/email.html', context), 'text/html')
    return email


def process_one():
    if not enabled() or (job_id := _claim()) is None:
        return False
    try:
        job = WelcomeEmail.objects.using('accounts').select_related('user').get(pk=job_id)
    except WelcomeEmail.DoesNotExist:
        return True
    if not job.user.is_active or not job.user.email or job.user.email.casefold().endswith('.invalid'):
        WelcomeEmail.objects.using('accounts').filter(pk=job_id, state='sending').update(state='failed')
        return True
    state = deliver(lambda connection: _message(job, connection), job.attempts, trace=('welcome', job.pk))
    WelcomeEmail.objects.using('accounts').filter(pk=job_id, state='sending').update(
        state=state, next_attempt=timezone.now() + timedelta(minutes=5 * job.attempts))
    return True


def deliver(make_message, attempts, *, trace):
    """Reintenta fallos definitivos de red y evita reenvíos con entrega incierta."""
    started_send = False
    smtp_code = None
    phase = 'connection'
    try:
        connection = get_connection(fail_silently=False)
        connection.open()
        try:
            message = make_message(connection)
            started_send = True
            phase = 'submission'
            state = 'sent' if message.send() == 1 else 'uncertain'
        finally:
            try:
                connection.close()
            except (OSError, smtplib.SMTPException):
                pass
    except smtplib.SMTPResponseException as exc:
        smtp_code = exc.smtp_code
        state = 'pending' if 400 <= exc.smtp_code < 500 and attempts < 4 else 'failed'
    except smtplib.SMTPRecipientsRefused as exc:
        smtp_code = next((error[0] for error in exc.recipients.values()), None)
        temporary = smtp_code is not None and 400 <= smtp_code < 500
        state = 'pending' if temporary and attempts < 4 else 'failed'
    except (OSError, smtplib.SMTPException):
        state = 'uncertain' if started_send else 'pending' if attempts < 4 else 'failed'
    # «sent» confirma la respuesta SMTP positiva. La bandeja se verifica aparte.
    log = logger.info if state == 'sent' else logger.warning
    log('Correo SMTP: evento=%s trabajo=%s intento=%s etapa=%s estado=%s codigo=%s',
        *trace, attempts, phase, 'accepted' if state == 'sent' else state, smtp_code)
    return state


def start_worker():
    from .notifications import email_available, process_one as process_notification, queue_expirations
    if not enabled() and not email_available():
        return

    def work():
        next_scan = 0.
        while True:
            try:
                close_old_connections()
                if time.monotonic() >= next_scan:
                    next_scan = time.monotonic() + 600
                    queue_expirations()
                if process_one() or process_notification():
                    continue
            except Exception as exc:
                logger.warning('Correo transaccional: tarea no disponible (%s)', type(exc).__name__)
            finally:
                close_old_connections()
            _wake.wait(20)
            _wake.clear()

    Thread(target=work, daemon=True, name='litmate-welcome-mail').start()
