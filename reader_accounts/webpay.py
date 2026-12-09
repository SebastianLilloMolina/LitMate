"""Adaptador Webpay Plus REST. Separa producción de la integración aislada."""
import hashlib
import hmac
import json
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from .checkout_models import SimulatedOrder, WebpayTransaction
from .payment_lifecycle import apply_provider_event
from .simulated_checkout import (CheckoutError, WEBPAY_PROVIDER, WEBPAY_TEST_PROVIDER, local_scenarios,
                                  subscription, subscription_reference, webpay_available)
from .locking import reader_lock

# Credenciales públicas de integración publicadas por Transbank.
HOST = 'https://webpay3gint.transbank.cl'
COMMERCE_CODE = '597055555532'
INTEGRATION_KEY = '579B532A7440BB0C9079DED94D31EA1615BACEB56610332264630D42D0A36B1C'
PRODUCTION_HOST = 'https://webpay3g.transbank.cl'
TRANSACTIONS = '/rswebpaytransaction/api/webpay/v1.2/transactions'
OPEN_STATES = ('pending', 'temporary_error')
TEST_ORDER_WINDOW = timedelta(minutes=15)
PROVIDER_STATUS_WINDOW = timedelta(days=7)


class ReviewOrder(CheckoutError):
    def __init__(self, order_id, message):
        super().__init__(message)
        self.order_id = order_id


def public_origin():
    origin = getattr(settings, 'LITMATE_PUBLIC_ORIGIN', '').rstrip('/')
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        return ''
    if (parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password
            and port in (None, 443) and not (parsed.path or parsed.query or parsed.fragment)):
        return origin
    if (local_scenarios() and parsed.scheme == 'http' and parsed.hostname == '127.0.0.1'
            and not parsed.username and not parsed.password and port not in (None, 0, 8003)
            and port == getattr(getattr(settings, 'PRODUCTION', None), 'port', None)
            and not (parsed.path or parsed.query or parsed.fragment)):
        return origin
    return ''


def production_ready():
    code = getattr(settings, 'LITMATE_WEBPAY_COMMERCE_CODE', '').strip()
    key = getattr(settings, 'LITMATE_WEBPAY_API_KEY', '').strip()
    return bool(getattr(settings, 'LITMATE_WEBPAY_PRODUCTION_ENABLED', False)
                and not local_scenarios() and public_origin()
                and re.fullmatch(r'[0-9]{12}', code) and code != COMMERCE_CODE
                and key and key != INTEGRATION_KEY and key.isascii() and not any(ch.isspace() for ch in key))


def active_provider():
    if production_ready():
        return WEBPAY_PROVIDER
    if getattr(settings, 'LITMATE_WEBPAY_INTEGRATION_ENABLED', False) and (
            local_scenarios() or (getattr(settings, 'LITMATE_PUBLIC_WEBPAY_INTEGRATION', False)
                                  and public_origin())):
        return WEBPAY_TEST_PROVIDER
    return ''


def public_integration():
    return not local_scenarios() and active_provider() == WEBPAY_TEST_PROVIDER


def enabled():
    return bool(active_provider())


def payment_host():
    return PRODUCTION_HOST if active_provider() == WEBPAY_PROVIDER else HOST


def api(method, *, token='', payload=None):
    provider = active_provider()
    if not provider:
        raise CheckoutError('Webpay no está habilitado.')
    if token and not re.fullmatch(r'[A-Za-z0-9_-]{20,128}', token):
        raise CheckoutError('La referencia de Webpay no es válida.')
    url = payment_host() + TRANSACTIONS + ('/' + token if token else '')
    code, key = (COMMERCE_CODE, INTEGRATION_KEY) if provider == WEBPAY_TEST_PROVIDER else (
        settings.LITMATE_WEBPAY_COMMERCE_CODE.strip(), settings.LITMATE_WEBPAY_API_KEY.strip())
    data = json.dumps(payload or {}).encode('utf8') if method != 'GET' else None
    request = Request(url, data=data, method=method, headers={
        'Tbk-Api-Key-Id': code, 'Tbk-Api-Key-Secret': key,
        'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read(16384))
    except (HTTPError, URLError, TimeoutError, ValueError, OSError) as error:
        raise CheckoutError('Webpay no confirmó la operación. Revisa el mismo pedido antes de reintentar.') from error
    if not isinstance(result, dict):
        raise CheckoutError('Webpay devolvió una respuesta inesperada.')
    return result


def start(user, order_id):
    if not webpay_available(user):
        raise CheckoutError('Webpay no está habilitado para esta cuenta.')
    with reader_lock('u:' + str(user.pk)):
        order = SimulatedOrder.objects.select_related('payment').get(pk=order_id, user=user)
        if order.method != 'webpay' or order.payment.metodo_pago != active_provider():
            raise CheckoutError('El pedido no admite Webpay.')
        if order.state not in OPEN_STATES:
            raise ReviewOrder(order.pk, 'El pedido ya tiene un resultado.')
        existing = WebpayTransaction.objects.filter(order=order).first()
        if existing:
            status = _complete_locked(existing.token, check_only=True)
            if status.state not in OPEN_STATES:
                raise ReviewOrder(status.pk, 'El pedido ya tiene un resultado.')
            return existing
        previous = WebpayTransaction.objects.filter(order__user=user, order__payment__metodo_pago=active_provider(),
            order__state__in=OPEN_STATES).order_by('created_at')
        for entry in previous.iterator():
            try:
                status = _complete_locked(entry.token, check_only=True)
            except CheckoutError as error:
                raise ReviewOrder(entry.order_id, str(error)) from error
            if status.state in OPEN_STATES:
                raise ReviewOrder(status.pk, 'Hay un pedido pendiente. Puedes retomarlo, consultar su estado o cancelarlo.')
            if status.state == 'approved':
                raise ReviewOrder(status.pk, 'Webpay confirmó tu pedido anterior. Revisa el resultado antes de contratar otro.')
        with transaction.atomic(using='accounts'):
            return _start_locked(user, order.pk)


def _start_locked(user, order_id):
    order = SimulatedOrder.objects.select_for_update().select_related('payment__plan').get(
        pk=order_id, user=user, method='webpay', payment__metodo_pago=active_provider(), state__in=OPEN_STATES)
    if subscription_reference(subscription(user)) != order.source_reference:
        raise CheckoutError('Tu suscripción cambió. Revisa los planes antes de iniciar otro pedido.')
    origin = public_origin()
    if not origin:
        raise CheckoutError('Configura un origen de retorno válido antes de usar Webpay.')
    plan = order.payment.plan
    if not plan or not plan.activo or plan.precio != order.payment.monto:
        raise CheckoutError('El plan cambió. Revisa una nueva contratación.')
    buy_order = 'LM' + order.pk.hex[:24]
    session_id = order.pk.hex
    result = api('POST', payload={'buy_order': buy_order, 'session_id': session_id,
        'amount': int(order.payment.monto), 'return_url': origin + '/suscripciones/webpay/retorno/'})
    # La URL suministrada por el proveedor nunca permite redirigir a otro host.
    address = urlsplit(result.get('url', ''))
    token = result.get('token', '')
    if (address.scheme != 'https' or address.hostname != urlsplit(payment_host()).hostname
            or address.username or address.password or address.port not in (None, 443)
            or address.path.rstrip('/') != '/webpayserver/initTransaction'
            or address.query or address.fragment or not isinstance(token, str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{20,128}', token)):
        raise CheckoutError('Webpay devolvió un destino de pago inesperado.')
    return WebpayTransaction.objects.create(order=order, token=token, buy_order=buy_order, session_id=session_id)


def complete(token, *, aborted=False, check_only=False):
    if not enabled() or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,128}', token):
        raise CheckoutError('La referencia de retorno no es válida.')
    user_id = WebpayTransaction.objects.values_list('order__user_id', flat=True).get(token=token)
    with reader_lock('u:' + str(user_id)):
        return _complete_locked(token, aborted=aborted, check_only=check_only)


def cancel(user, order_id):
    from .simulated_checkout import process_order

    with reader_lock('u:' + str(user.pk)):
        entry = WebpayTransaction.objects.filter(order_id=order_id, order__user=user).first()
        if entry:
            return _complete_locked(entry.token, aborted=True)
        return process_order(user, order_id, cancel=True)


def _complete_locked(token, *, aborted=False, check_only=False):
    with transaction.atomic(using='accounts'):
        entry = WebpayTransaction.objects.select_for_update().select_related('order__payment__plan').get(token=token)
        order = SimulatedOrder.objects.select_for_update().get(pk=entry.order_id)
        payment = entry.order.payment
        if payment.metodo_pago != active_provider():
            raise CheckoutError('Esta referencia pertenece a otro entorno de pago.')
        if order.state not in OPEN_STATES:
            return order
        now = timezone.now()
        test_order = payment.metodo_pago == WEBPAY_TEST_PROVIDER
        result = _provider_result(entry, aborted=aborted, check_only=check_only, test_order=test_order, now=now)
        if result is None:
            result = {}
            status = 'LOCAL_EXPIRED'
            cancelled = True
        else:
            status = result.get('status')
            _validate_result(result, entry, payment)
            if status == 'INITIALIZED':
                cancelled = test_order and (aborted or now - entry.created_at >= TEST_ORDER_WINDOW)
                if not cancelled:
                    if check_only:
                        return order
                    raise CheckoutError('La operación sigue pendiente. Puedes revisar su estado desde Mi suscripción.')
                if not aborted:
                    status = 'LOCAL_EXPIRED'
            elif status in ('FAILED', 'REVERSED', 'NULLIFIED', 'PARTIALLY_NULLIFIED', 'AUTHORIZED'):
                cancelled = aborted and status != 'AUTHORIZED'
            else:
                raise CheckoutError('Webpay todavía no entregó un resultado final reconocible.')
        approved = status == 'AUTHORIZED' and type(result.get('response_code')) is int and result['response_code'] == 0
        current = subscription(order.user)
        if approved and subscription_reference(current) != order.source_reference:
            raise CheckoutError('La cuenta cambió de plan durante el pago. Revisa el pedido con el equipo de LitMate.')
        state = 'confirmed' if approved else ('cancelled' if cancelled else 'failed')
        return _save_result(entry, order, payment, result, status, state, now)


def _provider_result(entry, *, aborted, check_only, test_order, now):
    try:
        result = api('GET', token=entry.token)
    except CheckoutError as error:
        cause = error.__cause__
        if (test_order and now - entry.created_at >= PROVIDER_STATUS_WINDOW
                and isinstance(cause, HTTPError) and cause.code in (404, 422)):
            return None
        raise
    if result.get('status') == 'INITIALIZED' and not (aborted or check_only):
        try:
            return api('PUT', token=entry.token)
        except CheckoutError:
            return api('GET', token=entry.token)
    return result


def _validate_result(result, entry, payment):
    try:
        amount = Decimal(str(result.get('amount')))
    except InvalidOperation as error:
        raise CheckoutError('Webpay devolvió un importe inválido.') from error
    if (not amount.is_finite() or amount != payment.monto or result.get('buy_order') != entry.buy_order
            or result.get('session_id') != entry.session_id):
        raise CheckoutError('La respuesta no corresponde al pedido registrado.')


def _save_result(entry, order, payment, result, status, state, now):
    approved = state == 'confirmed'
    payload = {'event_id': 'webpay-' + order.pk.hex, 'timestamp': now.timestamp(),
        'payment_id': payment.pk, 'reference': payment.referencia_transaccion,
        'amount': format(payment.monto, '.2f'), 'currency': payment.moneda,
        'state': state, 'user_id': order.user_id, 'plan_id': payment.plan_id, 'period': order.period}
    raw = json.dumps(payload, sort_keys=True).encode()
    secret = hashlib.sha256(signing.Signer(salt='webpay-integration').signature(order.pk.hex).encode()).digest()
    apply_provider_event(raw, hmac.new(secret, raw, hashlib.sha256).hexdigest(),
                         provider=payment.metodo_pago, secret=secret)
    order.state = 'approved' if approved else ('cancelled' if state == 'cancelled' else 'rejected')
    order.attempts += 1
    if approved:
        from .payments import SALT
        sub = subscription(order.user)
        if payment.metodo_pago == WEBPAY_TEST_PROVIDER:
            claims = signing.loads(sub.metadatos['provider_receipt'], salt=SALT)
            sub.metadatos = {'simulation_receipt': signing.dumps(claims, salt=SALT + '.simulation'),
                             'simulation_order': str(order.pk), 'integration_provider': 'webpay-plus'}
            sub.save(update_fields=['metadatos'])
        else:
            card_detail = result.get('card_detail')
            number = card_detail.get('card_number') if isinstance(card_detail, dict) else None
            if isinstance(number, str) and re.fullmatch(r'[0-9]{4}', number):
                sub.metadatos['card_tail'] = number
                sub.save(update_fields=['metadatos'])
        order.activated_at, order.access_until = sub.fecha_inicio, sub.fecha_fin
    order.save(update_fields=['state', 'attempts', 'activated_at', 'access_until'])
    entry.provider_status = status
    entry.response_code = result.get('response_code') if type(result.get('response_code')) is int else None
    entry.authorization_code = str(result.get('authorization_code') or '')[:20]
    entry.save(update_fields=['provider_status', 'response_code', 'authorization_code'])
    if order.state in {'approved', 'rejected'}:
        from .notifications import emit
        kind = order.state if payment.metodo_pago == WEBPAY_TEST_PROVIDER else 'payment_' + order.state
        emit(order.user_id, kind, f'payment:{order.pk}', order.pk)
    return order
