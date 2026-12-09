from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .auth_limits import auth_limit
from .models import NotificationPreference, ReaderNotification
from .notifications import LABELS, SOCIAL_TOPICS, _address, destination, email_available, request_verification, verify_address


@never_cache
@login_required
@require_safe
def inbox(request):
    notices = ReaderNotification.objects.filter(recipient=request.user).select_related('recipient').order_by('-created_at', '-pk')
    page = Paginator(notices.exclude(kind__in=('verify', 'recovery')), 20).get_page(request.GET.get('page'))
    for notice in page:
        notice.label = LABELS.get(notice.kind, 'Actividad de LitMate')
        notice.link = destination(notice)
    return render(request, 'accounts/notifications/inbox.html', {'notices':page})


@never_cache
@login_required
@require_POST
def mark_read(request, pk=None):
    notices = ReaderNotification.objects.filter(recipient=request.user)
    if pk is not None:
        notice = get_object_or_404(notices, pk=pk)
        notices = notices.filter(pk=notice.pk)
    notices.filter(read_at=None).update(read_at=timezone.now())
    return redirect('reader_notifications')


@never_cache
@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
def preferences(request):
    if request.method == 'POST':
        selected = set(request.POST.getlist('topics')) & SOCIAL_TOPICS.keys()
        NotificationPreference.objects.update_or_create(
            user=request.user, defaults={'email_topics':sorted(selected)})
        messages.success(request, 'Guardamos tus preferencias de correo.')
        return redirect('reader_notification_preferences')
    current = NotificationPreference.objects.filter(user=request.user).values_list('email_topics', flat=True).first()
    return render(request, 'accounts/notifications/preferences.html', {
        'topics':SOCIAL_TOPICS.items(), 'selected':current or [],
        'address':_address(request.user), 'email_available':email_available(),
    })


@never_cache
@login_required
@require_POST
@auth_limit(3)
def resend(request):
    if request_verification(request.user):
        messages.info(request, 'Solicitaste un enlace de verificación. Revisa tu correo.')
    return redirect('reader_notification_preferences')


@never_cache
@auth_limit(8)
@require_http_methods(['GET', 'HEAD', 'POST'])
@sensitive_variables('token')
def verify(request, token):
    valid = verify_address(token, apply=request.method == 'POST')
    if request.method == 'POST' and valid:
        messages.success(request, 'Tu dirección de correo quedó verificada.')
        return redirect('reader_notification_preferences' if request.user.is_authenticated else 'login')
    response = render(request, 'accounts/notifications/verify.html', {'valid':valid},
                      status=200 if valid else 400)
    # Los formularios de navegación con no-referrer pueden enviar Origin: null.
    # El navegador comunica solo el origen, sin exponer la ruta con el token.
    response['Referrer-Policy'] = 'strict-origin'
    return response
