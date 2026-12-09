"""Narrow, reversible administrative changes on the accounts database."""
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from suscripciones.models import PlanSuscripcion
from .models import AccountRestriction
from .restrictions import record


ROLES = {
    'reader': ('Lector', ()),
    'moderator': ('LitMate · Moderación', (
        'reader_accounts.view_socialpost', 'reader_accounts.change_socialpost',
        'reader_accounts.view_socialcomment', 'reader_accounts.change_socialcomment',
        'reader_accounts.view_socialreport', 'reader_accounts.change_socialreport',
    )),
    'catalogue': ('LitMate · Catálogo', ('core.view_libro',)),
}
MANAGED_GROUPS = tuple(name for role,(name,_) in ROLES.items() if role != 'reader')


@transaction.atomic(using='accounts')
def assign_role(actor, user_id, role, reason):
    if not actor.is_superuser or actor.pk == user_id or role not in ROLES:
        raise PermissionDenied
    user = User.objects.select_for_update().get(pk=user_id)
    if user.is_superuser:
        raise PermissionDenied
    current = list(user.groups.values_list('name', flat=True))
    managed = [name for name in current if name in MANAGED_GROUPS]
    if set(current) - set(managed) or user.user_permissions.exists() or (user.is_staff and not managed):
        raise ValidationError('Esta cuenta tiene permisos externos a los roles gestionados por LitMate.')
    restriction, _ = AccountRestriction.objects.select_for_update().get_or_create(user=user)
    if role != 'reader' and (restriction.blocked or not user.is_active):
        raise ValidationError('Habilita el acceso de la cuenta antes de asignarle un rol administrativo.')
    name, rules = ROLES[role]
    if rules:
        criterion = Q()
        for rule in rules:
            app, codename = rule.split('.')
            criterion |= Q(content_type__app_label=app, codename=codename)
        desired = list(Permission.objects.filter(criterion).values_list('pk', flat=True))
        if len(desired) != len(rules):
            raise ValidationError('Los permisos de este rol todavía no están disponibles.')
        group, created = Group.objects.select_for_update().get_or_create(name=name)
        if created:
            group.permissions.set(desired)
        elif set(group.permissions.values_list('pk', flat=True)) != set(desired):
            raise ValidationError('El grupo contiene permisos distintos al rol gestionado.')
        user.groups.set([group])
    else:
        user.groups.clear()
    user.is_staff = role != 'reader'
    user.save(update_fields=['is_staff'])
    restriction.revoked_at = timezone.now()
    restriction.save(update_fields=['revoked_at'])
    record(actor, 'role_'+role, 'account', user.pk, ', '.join(managed)[:40] or 'reader', reason)


@transaction.atomic(using='accounts')
def change_plan_limits(actor, plan_id, queries, favorites, reason):
    if not actor.is_superuser:
        raise PermissionDenied
    if not (0 <= queries <= 10000 and 0 <= favorites <= 10000):
        raise ValidationError('Revisa los límites del plan.')
    plan = PlanSuscripcion.objects.select_for_update().get(pk=plan_id)
    previous = f'{plan.limite_consultas_ia_diarias}/{plan.limite_favoritos}'
    plan.limite_consultas_ia_diarias = queries
    plan.limite_favoritos = favorites
    plan.save(update_fields=['limite_consultas_ia_diarias','limite_favoritos'])
    record(actor, 'plan_limits', 'plan', plan.pk, previous, reason)
