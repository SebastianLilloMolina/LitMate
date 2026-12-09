"""Adaptador ficticio del ciclo comercial. No contacta servicios de pago."""
import hashlib
import hmac
import json
from pathlib import Path
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from suscripciones.models import HistorialPago, PlanSuscripcion, SuscripcionUsuario
from .checkout_models import SimulatedOrder
from .payment_lifecycle import prepare_checkout, apply_provider_event, cancel_local_renewal
from .payments import SALT, verified_payment
from .locking import reader_lock

PROVIDER = 'litmate-simulation'
FREE_CHANGE_PROVIDER = 'litmate-plan-change'
WEBPAY_PROVIDER = 'webpay-plus'
WEBPAY_TEST_PROVIDER = 'webpay-integration'
SIMULATION_SALT = SALT + '.simulation'
SCENARIOS = [('approved', 'Aprobar'), ('rejected', 'Rechazar'), ('temporary', 'Error temporal en el primer intento')]


class CheckoutError(ValueError):
    pass


def enabled():
    return getattr(settings, 'LITMATE_SIMULATED_CHECKOUT_ENABLED', False)


def checkout_available(user=None):
    if user is not None and user.is_authenticated and not user.is_active:
        return False
    from .webpay import enabled as webpay_enabled
    if local_scenarios():
        return enabled()
    return webpay_enabled()


def webpay_available(user):
    from .webpay import enabled as webpay_enabled
    return bool(webpay_enabled() and user and user.is_authenticated and user.is_active)


def local_scenarios():
    production = getattr(settings, 'PRODUCTION', None)
    return production is None or production.testing


def available_methods(user):
    if not user or not user.is_authenticated or not user.is_active or not checkout_available(user):
        return []
    methods = dict(SimulatedOrder.METHODS)
    if local_scenarios():
        if getattr(settings, 'LITMATE_WEBPAY_INTEGRATION_ONLY', False):
            return [('webpay', 'Webpay Plus de integración')] if webpay_available(user) else []
        return [(key, label) for key, label in methods.items() if key != 'webpay' or webpay_available(user)]
    if not webpay_available(user):
        return []
    from .webpay import public_integration
    return [('webpay', 'Webpay Plus de integración' if public_integration() else 'Webpay Plus')]


def scenarios_allowed():
    name = str(settings.DATABASES['accounts']['NAME'])
    path = Path(name).resolve()
    memory_test = settings.DATABASES['accounts']['ENGINE'] == 'django.db.backends.sqlite3' and name.startswith('file:memorydb_')
    return (enabled() and local_scenarios() and getattr(settings, 'LITMATE_CHECKOUT_TEST_SCENARIOS', False)
            and (memory_test or path.is_relative_to(Path(settings.BASE_DIR) / '.testtmp')))


def paid_plan(slug):
    return PlanSuscripcion.objects.filter(slug=slug, activo=True, precio__gt=0, moneda='CLP', periodo='mensual').first()


def subscription(user):
    return SuscripcionUsuario.objects.select_related('plan').filter(usuario=user).first()


def is_simulated(sub):
    return bool(sub and isinstance(sub.metadatos, dict) and sub.metadatos.get('simulation_receipt'))


def subscription_reference(sub):
    if sub is None:
        return ''
    details = sub.metadatos if isinstance(sub.metadatos, dict) else {}
    return sub.id_suscripcion_externa or details.get('plan_change_reference', '')


def trial_restricted(sub):
    return bool(sub and sub.es_valida and sub.plan.precio > 0
                and (sub.auto_renovar or not is_simulated(sub) or not verified_payment(sub)))


def paid_reduction(current, plan):
    return bool(current and current.es_valida and verified_payment(current)
                and 0 < plan.precio < current.plan.precio)


def create_order(user, plan, *, method, submission_id, scenario='approved', renew=False,
                 kind=None, at=None):
    if method not in dict(available_methods(user)):
        raise CheckoutError('El medio de pago no está disponible para esta cuenta.')
    if method not in dict(SimulatedOrder.METHODS) or scenario not in dict(SCENARIOS):
        raise CheckoutError('Método o escenario inválido.')
    if scenario != 'approved' and not scenarios_allowed():
        raise CheckoutError('El escenario requiere el entorno de pruebas protegido.')
    submission_id = UUID(str(submission_id))
    provider = PROVIDER
    if method == 'webpay':
        from .webpay import active_provider
        provider = active_provider()
        if not provider or scenario != 'approved':
            raise CheckoutError('Webpay no está disponible para este pedido.')
    with reader_lock('u:' + str(user.pk)), transaction.atomic(using='accounts'):
        previous = SimulatedOrder.objects.select_related('payment').filter(user=user, submission_id=submission_id).first()
        if previous:
            if (previous.payment.plan_id != plan.pk or previous.payment.metodo_pago != provider
                    or previous.method != method or previous.scenario != scenario):
                raise CheckoutError('El identificador corresponde a otra selección.')
            return previous
        current = subscription(user)
        if provider != WEBPAY_PROVIDER and trial_restricted(current):
            raise CheckoutError('Gestiona primero el período pagado o la verificación pendiente desde Mi suscripción.')
        if provider == WEBPAY_PROVIDER and current and current.es_valida and current.plan.precio > 0:
            if current.auto_renovar or not verified_payment(current):
                raise CheckoutError('Revisa la suscripción activa antes de contratar otro período.')
            if paid_reduction(current, plan):
                raise CheckoutError('La reducción se gestiona al vencimiento del período actual.')
        now = at or timezone.now()
        same_active = (current and current.plan_id == plan.pk and current.estado == 'activa'
                       and (current.fecha_fin is None or current.fecha_fin > now) and verified_payment(current))
        if same_active and not renew:
            raise CheckoutError('Ya tienes este plan. Confirma expresamente una renovación voluntaria.')
        if not paid_plan(plan.slug):
            raise CheckoutError('Selecciona un plan mensual disponible.')
        payment = prepare_checkout(user, plan, provider=provider, adapter_authorized=True,
                                   idempotency_key='sim-' + submission_id.hex)
        return SimulatedOrder.objects.create(user=user, payment=payment, submission_id=submission_id,
            method=method, scenario=scenario, plan_name=plan.nombre, period=plan.periodo,
            kind=kind or ('manual_renewal' if same_active else 'purchase'),
            source_reference=subscription_reference(current))


def process_order(user, order_id, *, cancel=False, at=None):
    if not cancel and not (enabled() and local_scenarios() and checkout_available(user)):
        raise CheckoutError('La contratación de prueba solo existe en el entorno aislado.')
    now = at or timezone.now()
    with reader_lock('u:' + str(user.pk)), transaction.atomic(using='accounts'):
        order = SimulatedOrder.objects.select_related('payment__plan').get(pk=order_id, user=user)
        if order.state in ('approved', 'rejected', 'cancelled'):
            return order
        if not cancel and order.method not in dict(available_methods(user)):
            raise CheckoutError('El medio de prueba ya no está disponible. Puedes cancelar el pedido.')
        if order.method == 'webpay' and not cancel:
            raise CheckoutError('Completa la verificación en Webpay para conocer el resultado.')
        payment = order.payment
        plan = payment.plan
        if not plan or (not cancel and (not plan.activo or payment.monto != plan.precio
                or payment.moneda != plan.moneda or order.period != plan.periodo)):
            raise CheckoutError('El plan cambió. Cancela este pedido y revisa una nueva contratación.')
        current = subscription(user)
        reference = subscription_reference(current)
        if not cancel and (reference != order.source_reference or trial_restricted(current)):
            raise CheckoutError('Tu suscripción cambió desde que abriste el pedido. Revisa una nueva contratación.')
        order.attempts += 1
        if not cancel and order.scenario == 'temporary' and order.attempts == 1:
            order.state = 'temporary_error'
            order.save(update_fields=['state', 'attempts'])
            return order
        state = 'cancelled' if cancel else ('failed' if order.scenario == 'rejected' else 'confirmed')
        payload = {'event_id': 'sim-result-' + order.pk.hex, 'timestamp': now.timestamp(),
            'payment_id': payment.pk, 'reference': payment.referencia_transaccion,
            'amount': format(payment.monto, '.2f'), 'currency': payment.moneda,
            'state': state, 'user_id': user.pk, 'plan_id': plan.pk, 'period': order.period}
        raw = json.dumps(payload, sort_keys=True).encode()
        secret = signing.Signer(salt='litmate-simulation-adapter').signature(order.pk.hex).encode()
        # La clave derivada permanece en servidor. Se usa el contrato interno existente.
        secret = hashlib.sha256(secret).digest()
        signature = hmac.new(secret, raw, hashlib.sha256).hexdigest()
        apply_provider_event(raw, signature, provider=payment.metodo_pago, secret=secret, at=at)
        order.state = 'cancelled' if cancel else ('rejected' if state == 'failed' else 'approved')
        if order.state == 'approved':
            sub = subscription(user)
            claims = signing.loads(sub.metadatos['provider_receipt'], salt=SALT)
            sub.metadatos = {'simulation_receipt': signing.dumps(claims, salt=SIMULATION_SALT),
                             'simulation_order': str(order.pk)}
            sub.save(update_fields=['metadatos'])
            order.activated_at = sub.fecha_inicio
            order.access_until = sub.fecha_fin
        order.save(update_fields=['state', 'attempts', 'activated_at', 'access_until'])
        if order.state in {'approved', 'rejected'}:
            from .notifications import emit
            emit(user.pk, order.state, f'payment:{order.pk}', order.pk)
        return order


def cancel_subscription(user):
    with reader_lock('u:' + str(user.pk)), transaction.atomic(using='accounts'):
        sub = subscription(user)
        if not enabled() or not is_simulated(sub) or not verified_payment(sub):
            raise CheckoutError('No se encontró una suscripción simulada verificable.')
        return sub if sub.fecha_cancelacion else cancel_local_renewal(user)


def can_switch_to_free(sub):
    return bool(enabled() and sub and sub.es_valida and sub.plan.precio > 0
                and not sub.auto_renovar and is_simulated(sub) and verified_payment(sub))


def switch_to_free(user, *, expected_reference=None):
    with reader_lock('u:' + str(user.pk)), transaction.atomic(using='accounts'):
        sub = subscription(user)
        if not can_switch_to_free(sub):
            raise CheckoutError('El cambio requiere una suscripción simulada verificable.')
        if expected_reference is not None and expected_reference != subscription_reference(sub):
            raise CheckoutError('Tu plan cambió. Revisa el nuevo período antes de confirmar.')
        plan = PlanSuscripcion.objects.filter(slug='gratis', activo=True, precio=0).first()
        if plan is None:
            raise CheckoutError('El plan gratuito no está disponible.')
        sub.plan = plan
        sub.estado = 'activa'
        sub.fecha_inicio = timezone.now()
        sub.fecha_fin = None
        sub.auto_renovar = False
        sub.fecha_cancelacion = None
        sub.motivo_cancelacion = None
        sub.id_suscripcion_externa = None
        reference = 'lm-free-' + uuid4().hex
        payment = HistorialPago.objects.create(usuario=user, suscripcion=sub, plan=plan, monto=0,
            moneda=plan.moneda, metodo_pago=FREE_CHANGE_PROVIDER, referencia_transaccion=reference)
        sub.metadatos = {'plan_change_reference': reference, 'plan_change_payment': payment.pk}
        sub.save()
        from .notifications import emit
        emit(user.pk, 'free_change', 'plan-free:' + reference, payment.pk)
        return sub


def renew_due(user, *, at, scenario='approved'):
    """Sólo lo invoca el comando de pruebas con almacenamiento sintético."""
    if not local_scenarios():
        return None
    with transaction.atomic(using='accounts'):
        sub = subscription(user)
        if (not sub or not is_simulated(sub) or sub.fecha_cancelacion or not sub.fecha_fin
                or sub.fecha_fin > at or not verified_payment(sub)):
            return None
        source = SimulatedOrder.objects.get(pk=sub.metadatos['simulation_order'], user=user)
        token = uuid5(NAMESPACE_URL, 'litmate-renew:' + sub.id_suscripcion_externa + ':' + sub.fecha_fin.isoformat())
        order = create_order(user, sub.plan, method=source.method, submission_id=token, scenario=scenario,
                             kind='scheduled_renewal', at=at)
        return process_order(user, order.pk, at=at)
