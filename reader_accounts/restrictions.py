from django.conf import settings
from django.contrib.auth import logout
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from .models import AccountRestriction, AdministrativeEvent


SESSION_REVISION = 'litmate_account_signed_in_at'


def enabled():
    return getattr(settings, 'LITMATE_ACCOUNT_MODERATION', False)


def for_user(user):
    if not enabled():
        return None
    return AccountRestriction.objects.filter(user_id=user.pk).first()


def mark_session(sender, request, user, **kwargs):
    if request is not None and enabled():
        request.session[SESSION_REVISION] = timezone.now().isoformat()


class AccountRestrictionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if enabled() and request.user.is_authenticated:
            restriction = for_user(request.user)
            if restriction and (restriction.blocked or request.session.get(SESSION_REVISION, '') <
                                restriction.revoked_at.isoformat()):
                logout(request)
                raise PermissionDenied('La sesión ya no está activa. Vuelve a iniciar sesión.')
        return self.get_response(request)


def record(actor, action, resource, resource_id, previous='', reason=''):
    return AdministrativeEvent.objects.create(
        actor_id=actor.pk, action=action, resource=resource,
        resource_id=str(resource_id), previous=previous, reason=reason)


@transaction.atomic(using='accounts')
def change_account(actor, user, status, expires_at, reason):
    target = type(user).objects.select_for_update().get(pk=user.pk)
    if not actor.has_perm('reader_accounts.change_accountrestriction') or target.is_staff or target == actor:
        raise PermissionDenied
    restriction, _ = AccountRestriction.objects.select_for_update().get_or_create(user=target)
    previous = restriction.status
    restriction.status = status
    restriction.expires_at = expires_at
    restriction.revoked_at = timezone.now()
    restriction.save(update_fields=('status', 'expires_at', 'revoked_at'))
    record(actor, status, 'account', target.pk, previous, reason)
