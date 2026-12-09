"""Checkout ficticio privado y comprobantes protegidos por propietario."""
from functools import wraps
from uuid import uuid4
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from django.utils import timezone
from suscripciones.models import HistorialPago, PlanSuscripcion, SuscripcionUsuario
from .checkout_models import SimulatedOrder, WebpayTransaction
from . import simulated_checkout as service
from .webpay import active_provider, public_integration
from .social_policy import action_limit
from .views import usage_context
from .locking import reader_lock
from .privacy import ConfirmPasswordForm
from .usage import cancelled_period_ended
from .notifications import money


SWITCH_SCOPE = 'litmate-switch-free'


def gate(view, *, new_order=False):
    @never_cache
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not (service.checkout_available(request.user) if new_order else service.enabled() or service.checkout_available(request.user)):
            raise Http404
        try:
            return view(request, *args, **kwargs)
        except service.CheckoutError as error:
            return render(request, 'accounts/checkout/error.html', {'error': str(error)}, status=409)
        except DatabaseError:
            return render(request, 'accounts/checkout/error.html',
                {'error': 'No se pudo guardar la operación. Puedes reintentar el mismo pedido.'}, status=503)
    return guarded


def new_order_gate(view):
    return gate(view, new_order=True)


def resume_selection(request):
    slug = request.session.pop('simulated_checkout_plan', None)
    if slug and service.checkout_available(request.user) and service.paid_plan(slug):
        return reverse('sim_checkout', args=[slug])
    return reverse('suscripciones:planes')


class MethodForm(forms.Form):
    submission_id = forms.UUIDField(widget=forms.HiddenInput)
    method = forms.ChoiceField(label='Método ficticio', choices=SimulatedOrder.METHODS, widget=forms.RadioSelect)
    renew = forms.BooleanField(label='Confirmo extender voluntariamente el período del mismo plan', required=False)
    scenario = forms.ChoiceField(label='Escenario del entorno de pruebas', choices=service.SCENARIOS, required=False)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['method'].choices = service.available_methods(user)
        if not service.local_scenarios():
            self.fields.pop('method')
        if not service.scenarios_allowed():
            self.fields.pop('scenario')


def validate_fields(request, names):
    if set(request.POST) - set(names) - {'csrfmiddlewaretoken'}:
        raise service.CheckoutError('La solicitud contiene campos inesperados.')
    if any(len(request.POST.getlist(name)) != 1 for name in request.POST):
        raise service.CheckoutError('La solicitud contiene campos repetidos.')


@new_order_gate
@require_safe
def checkout(request, plan_slug):
    plan = service.paid_plan(plan_slug)
    if plan is None:
        raise Http404
    if not request.user.is_authenticated:
        request.session['simulated_checkout_plan'] = plan.slug
        return redirect('login')
    current = service.subscription(request.user)
    if not service.local_scenarios() and service.paid_reduction(current, plan):
        return redirect('schedule_pro')
    if (service.local_scenarios() or public_integration()) and service.trial_restricted(current):
        raise service.CheckoutError('Revisa el período pagado o la verificación pendiente desde Mi suscripción.')
    same = bool(current and current.plan_id == plan.pk and current.es_valida)
    return render(request, 'accounts/checkout/summary.html', {'plan': plan, 'same_plan': same, 'current': current})


@new_order_gate
@login_required
@action_limit('checkout', 30)
@require_http_methods(['GET', 'HEAD', 'POST'])
def methods(request, plan_slug):
    plan = service.paid_plan(plan_slug)
    if plan is None:
        raise Http404
    current = service.subscription(request.user)
    if not service.local_scenarios() and service.paid_reduction(current, plan):
        return redirect('schedule_pro')
    if (service.local_scenarios() or public_integration()) and service.trial_restricted(current):
        raise service.CheckoutError('Revisa el período pagado o la verificación pendiente desde Mi suscripción.')
    same = bool(current and current.plan_id == plan.pk and current.es_valida)
    form = MethodForm(request.POST if request.method == 'POST' else None, user=request.user,
                      initial={'submission_id': uuid4(), 'scenario': 'approved'})
    if request.method == 'POST':
        validate_fields(request, form.fields)
        if form.is_valid():
            order = service.create_order(request.user, plan, method=form.cleaned_data.get('method', 'webpay'),
                submission_id=form.cleaned_data['submission_id'], renew=form.cleaned_data['renew'],
                scenario=form.cleaned_data.get('scenario') or 'approved')
            return redirect('sim_order', order_id=order.pk)
    return render(request, 'accounts/checkout/methods.html', {'form': form, 'plan': plan, 'same_plan': same,
                  'uses_webpay': service.webpay_available(request.user)},
                  status=400 if form.is_bound else 200)


def own_order(request, order_id):
    return get_object_or_404(SimulatedOrder.objects.select_related('payment__plan'), pk=order_id, user=request.user)


@gate
@login_required
@require_safe
def order(request, order_id):
    entry = own_order(request, order_id)
    if entry.state in ('approved', 'rejected', 'cancelled'):
        return redirect('sim_receipt', order_id=entry.pk)
    payment_session = getattr(entry, 'webpay', None)
    can_continue = entry.method in dict(service.available_methods(request.user))
    if entry.method == 'webpay':
        can_continue = can_continue and entry.payment.metodo_pago == active_provider()
    return render(request, 'accounts/checkout/confirm.html', {
        'order': entry, 'current': service.subscription(request.user),
        'commercial': entry.payment.metodo_pago == service.WEBPAY_PROVIDER,
        'amount_label': money(entry.payment.monto, entry.payment.moneda),
        'payment_session': payment_session, 'can_continue': can_continue,
    })


@new_order_gate
@login_required
@require_POST
@action_limit('checkout', 30)
def confirm(request, order_id):
    validate_fields(request, [])
    entry = own_order(request, order_id)
    if entry.state in ('approved', 'rejected', 'cancelled'):
        return redirect('sim_receipt', order_id=entry.pk)
    if entry.method == 'webpay':
        from .webpay_views import start
        return start(request, order_id)
    entry = service.process_order(request.user, order_id)
    return redirect('sim_order' if entry.state == 'temporary_error' else 'sim_receipt', order_id=entry.pk)


@gate
@login_required
@require_POST
@action_limit('checkout', 30)
def refresh_order(request, order_id):
    from . import webpay

    validate_fields(request, [])
    entry = own_order(request, order_id)
    payment = get_object_or_404(WebpayTransaction, order=entry)
    status = webpay.complete(payment.token, check_only=True)
    if status.state in webpay.OPEN_STATES:
        messages.info(request, 'El pedido sigue pendiente. Puedes retomarlo o cancelarlo.')
        return redirect('sim_order', order_id=entry.pk)
    return redirect('sim_receipt', order_id=entry.pk)


@gate
@login_required
@require_POST
@action_limit('checkout', 30)
def cancel_order(request, order_id):
    validate_fields(request, ['confirm'])
    entry = own_order(request, order_id)
    if request.POST.get('confirm') != 'yes':
        raise service.CheckoutError('Confirma que quieres cancelar este pedido.')
    if entry.state == 'approved':
        raise service.CheckoutError('La operación ya fue aprobada. Gestiona el plan desde Mi suscripción.')
    if entry.method == 'webpay':
        from . import webpay
        webpay.cancel(request.user, order_id)
    else:
        service.process_order(request.user, order_id, cancel=True)
    return redirect('sim_receipt', order_id=order_id)


@gate
@login_required
@require_safe
def receipt(request, order_id):
    operations_staff = request.user.is_staff and request.user.has_perm('suscripciones.view_historialpago')
    queryset = SimulatedOrder.objects.select_related('payment')
    entry = get_object_or_404(queryset if operations_staff else queryset.filter(user=request.user), pk=order_id)
    if entry.state in ('pending', 'temporary_error'):
        if entry.user_id != request.user.pk:
            raise Http404
        return redirect('sim_order', order_id=entry.pk)
    current = service.subscription(entry.user) if entry.payment.metodo_pago == service.WEBPAY_PROVIDER else None
    masked_card = (current.metadatos.get('card_tail') if current
                   and current.id_suscripcion_externa == entry.payment.referencia_transaccion else '')
    return render(request, 'accounts/checkout/receipt.html', {
        'order': entry, 'is_order_owner': entry.user_id == request.user.pk, 'masked_card': masked_card,
        'commercial': entry.payment.metodo_pago == service.WEBPAY_PROVIDER,
        'webpay_test_receipt': entry.payment.metodo_pago == service.WEBPAY_TEST_PROVIDER,
        'webpay_entry': getattr(entry, 'webpay', None),
        'amount_label': money(entry.payment.monto, entry.payment.moneda),
    })


@never_cache
@login_required
@require_safe
def subscription(request):
    current = service.subscription(request.user)
    from .payments import verified_payment
    payment_verified = bool(current and (current.plan.precio == 0 or verified_payment(current)))
    active_order = None
    if current and payment_verified:
        active_order = SimulatedOrder.objects.filter(user=request.user,
            payment__referencia_transaccion=current.id_suscripcion_externa, state='approved').first()
    return render(request, 'accounts/checkout/subscription.html', {
        'subscription': current, 'active_order': active_order,
        'payment_verified': payment_verified, 'free_after_end': cancelled_period_ended(current, timezone.now()),
        'can_cancel': can_manage_period(current, verified=payment_verified) and not current.fecha_cancelacion,
        'can_reactivate': can_manage_period(current, verified=payment_verified, reactivate=True),
        'can_switch_free': service.can_switch_to_free(current),
        'prefers_pro': bool(current and current.metadatos.get('next_plan') == 'lector-pro'),
        'can_schedule_pro': can_schedule_pro(current),
        'pending_orders': SimulatedOrder.objects.filter(user=request.user, webpay__isnull=False,
            state__in=('pending', 'temporary_error')).order_by('-created_at')[:5],
        **usage_context(request)})


def can_schedule_pro(sub):
    plan = service.paid_plan('lector-pro')
    return bool(plan and sub and not sub.auto_renovar and sub.fecha_fin
                and service.paid_reduction(sub, plan) and sub.metadatos.get('next_plan') != plan.slug)


def can_manage_period(sub, *, verified, reactivate=False):
    if not (sub and sub.es_valida and sub.fecha_fin and sub.plan.precio > 0 and verified):
        return False
    if reactivate:
        return bool(sub.fecha_cancelacion and not sub.auto_renovar)
    # An externally recurring contract needs its own authorized adapter.
    return not sub.auto_renovar


@never_cache
@login_required
@sensitive_post_parameters('password')
@action_limit('subscription-reauth', 5)
@require_http_methods(['GET', 'HEAD', 'POST'])
def cancel_subscription(request, *, reactivate=False, prefer_pro=False):
    from .payments import verified_payment

    current = service.subscription(request.user)
    if not can_manage_period(current, verified=bool(current and verified_payment(current)), reactivate=reactivate):
        messages.info(request, 'Esta suscripción no admite ese cambio desde LitMate.')
        return redirect('sim_subscription')
    if (prefer_pro and not can_schedule_pro(current)) or (not reactivate and not prefer_pro and current.fecha_cancelacion):
        return redirect('sim_subscription')
    form = ConfirmPasswordForm(request.POST if request.method == 'POST' else None, user=request.user)
    if request.method == 'POST':
        try:
            validate_fields(request, ['password'])
        except service.CheckoutError as error:
            return render(request, 'accounts/checkout/error.html', {'error': str(error)}, status=400)
        if request.user.has_usable_password() and form.is_valid():
            with reader_lock('u:' + str(request.user.pk)), transaction.atomic(using='accounts'):
                sub = (SuscripcionUsuario.objects.select_for_update().select_related('plan')
                       .filter(usuario=request.user).first())
                same_period = sub and (sub.id_suscripcion_externa, sub.fecha_fin) == (
                    current.id_suscripcion_externa, current.fecha_fin)
                if not same_period or not can_manage_period(sub, verified=verified_payment(sub), reactivate=reactivate):
                    messages.warning(request, 'El período cambió. Revisa el estado antes de volver a confirmar.')
                    return redirect('sim_subscription')
                from .notifications import emit
                if reactivate:
                    cancelled_at = sub.fecha_cancelacion
                    sub.fecha_cancelacion = None
                    sub.metadatos.pop('next_plan', None)
                    sub.save(update_fields=['fecha_cancelacion', 'metadatos'])
                    emit(sub.usuario_id, 'reactivated', f'reactivated:{sub.pk}:{cancelled_at.isoformat()}', sub.fecha_fin.isoformat())
                elif prefer_pro and can_schedule_pro(sub):
                    sub.fecha_cancelacion = sub.fecha_cancelacion or timezone.now()
                    sub.metadatos['next_plan'] = 'lector-pro'
                    sub.save(update_fields=['fecha_cancelacion', 'metadatos'])
                    emit(sub.usuario_id, 'scheduled_pro', f'scheduled-pro:{sub.pk}:{sub.fecha_cancelacion.isoformat()}',
                         sub.fecha_fin.isoformat())
                elif not prefer_pro and not sub.fecha_cancelacion:
                    sub.fecha_cancelacion = timezone.now()
                    sub.save(update_fields=['fecha_cancelacion'])
                    emit(sub.usuario_id, 'cancelled', f'cancelled:{sub.pk}:{sub.fecha_cancelacion.isoformat()}', sub.fecha_fin.isoformat())
            if prefer_pro:
                messages.success(request, 'Preferencia guardada. Conservas VIP hasta el vencimiento; Pro requiere un nuevo pago confirmado.')
            elif reactivate:
                messages.success(request, 'Anulaste la cancelación de este período. No hay cobros programados.')
            else:
                messages.success(request, 'Cancelación registrada. Conservas tus beneficios hasta el vencimiento.')
            return redirect('sim_subscription')
    return render(request, 'accounts/checkout/cancel.html', {
        'subscription': current, 'form': form, 'reactivate': reactivate, 'prefer_pro': prefer_pro,
    }, status=400 if request.method == 'POST' else 200)


@gate
@login_required
@sensitive_post_parameters('password')
@action_limit('subscription-reauth', 5)
@require_http_methods(['GET', 'HEAD', 'POST'])
def switch_free(request):
    current = service.subscription(request.user)
    if not service.can_switch_to_free(current):
        return redirect('sim_subscription')
    plan = get_object_or_404(PlanSuscripcion, activo=True, precio=0, slug='gratis')
    form = ConfirmPasswordForm(request.POST if request.method == 'POST' else None, user=request.user)
    reference = service.subscription_reference(current)
    scope = [request.user.pk, reference]
    if request.method == 'POST':
        validate_fields(request, ['password', 'period'])
        try:
            if signing.loads(request.POST.get('period', ''), salt=SWITCH_SCOPE, max_age=900) != scope:
                raise signing.BadSignature
        except signing.BadSignature:
            raise service.CheckoutError('La confirmación venció o el plan cambió. Vuelve a revisar el plan actual.')
        if request.user.has_usable_password() and form.is_valid():
            changed = service.switch_to_free(request.user, expected_reference=reference)
            return redirect('sim_free_receipt', payment_id=changed.metadatos['plan_change_payment'])
    return render(request, 'accounts/checkout/cancel.html', {
        'form': form, 'subscription': current, 'free_plan': plan, 'switch_free': True,
        'period': signing.dumps(scope, salt=SWITCH_SCOPE),
    }, status=400 if request.method == 'POST' else 200)


@gate
@login_required
@require_safe
def free_receipt(request, payment_id):
    payment = get_object_or_404(HistorialPago.objects.select_related('plan'), pk=payment_id,
        usuario=request.user, metodo_pago=service.FREE_CHANGE_PROVIDER, estado='completado', monto=0)
    return render(request, 'accounts/checkout/receipt.html', {
        'free_change': payment, 'amount_label': money(payment.monto, payment.moneda),
    })


@never_cache
@login_required
@require_safe
def history(request):
    payments = HistorialPago.objects.filter(usuario=request.user).select_related('plan', 'simulated_order')
    history_test = request.GET.get('registro') == 'pruebas'
    historical_providers = {service.PROVIDER, service.WEBPAY_TEST_PROVIDER}
    simulations = Q(metodo_pago__in=historical_providers)
    historical_exists = payments.filter(simulations).exists()
    page = Paginator(payments.filter(simulations if history_test else ~simulations)
                     .order_by('-fecha_pago', '-pk'), 15).get_page(request.GET.get('page'))
    for payment in page:
        payment.amount_label = money(payment.monto, payment.moneda)
    return render(request, 'accounts/checkout/history.html',
                  {'payments': page, 'free_change_provider': service.FREE_CHANGE_PROVIDER,
                   'history_test': history_test, 'historical_exists': historical_exists})
