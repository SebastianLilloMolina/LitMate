from datetime import timedelta

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.core.exceptions import ObjectDoesNotExist

from .admin import OperationalReadOnlyAdmin, ReaderUserAdmin
from .models import AccountRestriction, SocialComment, SocialPost
from .restrictions import change_account, enabled, record
from .administrative_policies import ROLES, assign_role


class RestrictionForm(forms.Form):
    action = forms.ChoiceField(label='Acción', choices=AccountRestriction.Status.choices)
    hours = forms.IntegerField(label='Duración en horas', required=False, min_value=1, max_value=8760,
                               help_text='Solo para suspensiones temporales.')
    reason = forms.CharField(label='Motivo', min_length=5, max_length=300, widget=forms.Textarea(attrs={'rows': 3}))
    confirm = forms.BooleanField(label='Confirmo el cambio y la revocación de las sesiones anteriores.')

    def clean_hours(self):
        hours = self.cleaned_data.get('hours')
        if self.cleaned_data.get('action') == AccountRestriction.Status.SUSPENDED and not hours:
            raise forms.ValidationError('Indica la duración de la suspensión.')
        return hours


class ContentActionForm(forms.Form):
    action = forms.ChoiceField(label='Acción', choices=[('hide', 'Retirar'), ('restore', 'Restaurar')])
    reason = forms.CharField(label='Motivo', min_length=5, max_length=300, widget=forms.Textarea(attrs={'rows': 3}))
    confirm = forms.BooleanField(label='Confirmo el cambio de visibilidad.')


class RoleForm(forms.Form):
    role = forms.ChoiceField(label='Rol', choices=[(role,name) for role,(name,_) in ROLES.items()])
    reason = forms.CharField(label='Motivo', min_length=5, max_length=300, widget=forms.Textarea(attrs={'rows':3}))
    confirm = forms.BooleanField(label='Confirmo el cambio de permisos y la revocación de las sesiones anteriores.')


def action_page(model_admin, request, title, form, **context):
    return TemplateResponse(request, 'admin/litmate_moderation.html',
        {**model_admin.admin_site.each_context(request), 'title': title, 'form': form, **context})


class OperationsUserAdmin(ReaderUserAdmin):
    list_display = ReaderUserAdmin.list_display + ('last_login', 'account_access', 'is_staff')
    list_filter = ('is_active', 'is_staff')
    readonly_fields = ReaderUserAdmin.readonly_fields + ('last_login', 'account_access',
        'restriction_link', 'role_link')
    fields = readonly_fields

    def get_queryset(self, request):
        records = super().get_queryset(request)
        return records.select_related('accountrestriction') if enabled() else records

    @admin.display(description='Estado de acceso')
    def account_access(self, user):
        if not user.is_active:
            return 'Desactivada'
        if enabled():
            try:
                restriction = user.accountrestriction
            except ObjectDoesNotExist:
                restriction = None
            if restriction and restriction.blocked:
                return restriction.get_status_display()
        return 'Habilitada'

    def get_urls(self):
        return [path('<int:pk>/restriccion/', self.admin_site.admin_view(self.manage_restriction),
                     name='reader_manage_restriction'),
                path('<int:pk>/rol/', self.admin_site.admin_view(self.manage_role),
                     name='reader_manage_role'), *super().get_urls()]

    @admin.display(description='Rol y permisos')
    def role_link(self, user):
        if not enabled() or user.is_superuser:
            return '—'
        return format_html('<a href="{}">Gestionar rol</a>', reverse('operations:reader_manage_role',args=[user.pk]))

    def manage_role(self, request, pk):
        if not enabled() or not request.user.is_superuser:
            raise PermissionDenied
        if request.method not in {'GET','POST'}:
            return HttpResponseNotAllowed(['GET','POST'])
        target = get_object_or_404(User.objects.filter(is_superuser=False), pk=pk)
        current = list(target.groups.values_list('name',flat=True))
        role = next((role for role,(name,_) in ROLES.items() if name in current),'reader')
        form = RoleForm(request.POST if request.method == 'POST' else None, initial={'role':role})
        if request.method == 'POST' and form.is_valid():
            try:
                assign_role(request.user, target.pk, form.cleaned_data['role'], form.cleaned_data['reason'])
            except ValidationError as error:
                form.add_error(None,error)
            else:
                messages.success(request,'Rol guardado y sesiones anteriores revocadas.')
                return redirect('operations:auth_user_change',object_id=target.pk)
        return action_page(self,request,'Gestionar rol',form,subject=target.get_username(),
                           current_status=', '.join(current) or 'Lector')

    @admin.display(description='Suspensión y sesiones')
    def restriction_link(self, user):
        if not enabled() or user.is_staff:
            return '—'
        return format_html('<a href="{}">Gestionar acceso</a>',
                           reverse('operations:reader_manage_restriction', args=[user.pk]))

    def manage_restriction(self, request, pk):
        if not enabled() or not request.user.has_perm('reader_accounts.change_accountrestriction'):
            raise PermissionDenied
        if request.method not in {'GET', 'POST'}:
            return HttpResponseNotAllowed(['GET', 'POST'])
        target = get_object_or_404(User.objects.filter(is_staff=False), pk=pk)
        form = RestrictionForm(request.POST if request.method == 'POST' else None)
        if request.method == 'POST' and form.is_valid():
            data = form.cleaned_data
            status = data['action']
            expiry = (timezone.now() + timedelta(hours=data['hours'])
                      if status == AccountRestriction.Status.SUSPENDED else None)
            change_account(request.user, target, status, expiry, data['reason'])
            messages.success(request, 'Acceso actualizado y sesiones anteriores revocadas.')
            return redirect('operations:auth_user_change', object_id=target.pk)
        restriction = AccountRestriction.objects.filter(user=target).first()
        status = restriction.get_status_display() if restriction and restriction.blocked else 'Cuenta habilitada'
        return action_page(self, request, 'Gestionar acceso', form, subject=target.get_username(),
                           current_status=status, expires_at=restriction.expires_at if restriction else None)


class ModeratedContentAdmin(OperationalReadOnlyAdmin):
    def get_urls(self):
        return [path('<uuid:pk>/moderar/', self.admin_site.admin_view(self.moderate),
                     name=f'{self.model._meta.model_name}_moderate'), *super().get_urls()]

    @admin.display(description='Moderación')
    def moderation_link(self, obj):
        if not enabled():
            return '—'
        return format_html('<a href="{}">Gestionar visibilidad</a>',
                           reverse(f'operations:{self.model._meta.model_name}_moderate', args=[obj.pk]))

    def moderate(self, request, pk):
        permission = f'reader_accounts.change_{self.model._meta.model_name}'
        if not enabled() or not request.user.has_perm(permission):
            raise PermissionDenied
        if request.method not in {'GET', 'POST'}:
            return HttpResponseNotAllowed(['GET', 'POST'])
        form = ContentActionForm(request.POST if request.method == 'POST' else None)
        if request.method == 'POST' and form.is_valid():
            with transaction.atomic(using='accounts'):
                target = get_object_or_404(self.get_queryset(request).select_for_update(), pk=pk)
                hide = form.cleaned_data['action'] == 'hide'
                if target.moderated != hide:
                    previous = 'hidden' if target.moderated else 'visible'
                    target.moderated = hide
                    target.save(update_fields=['moderated'])
                    if hide and isinstance(target, SocialPost):
                        from .notifications import emit
                        kind = 'moderated' if isinstance(target, SocialPost) else 'moderated_comment'
                        emit(target.author.user_id, kind, f'moderated:{target.pk}', target.pk)
                    record(request.user, form.cleaned_data['action'], self.model._meta.model_name,
                           target.pk, previous, form.cleaned_data['reason'])
            messages.success(request, 'Visibilidad guardada.')
            return redirect(f'operations:reader_accounts_{self.model._meta.model_name}_change', object_id=pk)
        target = get_object_or_404(self.get_queryset(request), pk=pk)
        return action_page(self, request, 'Moderar contenido público', form, subject=target.pk,
                           current_status='Retirado' if target.moderated else 'Visible')


class ReviewAdmin(ModeratedContentAdmin):
    list_display = ('pk', 'catalogue_id', 'rating', 'created_at', 'moderated')
    readonly_fields = ('id', 'catalogue_id', 'rating', 'created_at', 'moderated', 'body', 'moderation_link')
    fields = readonly_fields
    list_filter = ('moderated', 'rating')

    def get_queryset(self, request):
        return super().get_queryset(request).filter(
            is_review=True, visibility=SocialPost.Visibility.PUBLIC, author__published=True)


class CommentAdmin(ModeratedContentAdmin):
    list_display = ('pk', 'post_id', 'created_at', 'moderated')
    readonly_fields = ('id', 'post_id', 'created_at', 'moderated', 'body', 'moderation_link')
    fields = readonly_fields
    list_filter = ('moderated',)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(author__published=True, post__is_review=True, post__allow_comments=True,
            post__visibility=SocialPost.Visibility.PUBLIC, post__author__published=True)


class AuditAdmin(OperationalReadOnlyAdmin):
    list_display = ('created_at', 'actor_id', 'action', 'resource', 'resource_id')
    readonly_fields = list_display + ('previous', 'reason')
    fields = readonly_fields
    list_filter = ('resource', 'action')

    def has_view_permission(self, request, obj=None):
        return enabled() and request.user.is_superuser
