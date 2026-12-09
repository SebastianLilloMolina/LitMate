"""Centro de operación protegido de LitMate."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
from django.conf import settings
from django import forms
from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError
from django.http import HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from core.models import Libro, MensajeContacto
from .admin import OperationalReadOnlyAdmin, UsageAdmin, QueryAdmin, PaymentAdmin
from .models import AdministrativeEvent, UsageBucket, QueryOperation, PaymentEvent, SocialComment, SocialPost, SocialReport
from .moderation_admin import AuditAdmin, CommentAdmin, OperationsUserAdmin, ReviewAdmin
from .restrictions import enabled
from .administrative_policies import change_plan_limits
from .social_admin import SocialReportAdmin
from .operations import account_health
from .auth_limits import auth_limit
from suscripciones.models import PlanSuscripcion, SuscripcionUsuario, HistorialPago


class OperationsSite(admin.AdminSite):
    site_header = 'LitMate Administración'
    site_title = 'Administración de LitMate'
    index_title = 'Centro de control'
    index_template = 'admin/litmate_operations.html'
    enable_nav_sidebar = False

    def login(self, request, extra_context=None):
        return auth_limit(6)(super().login)(request, extra_context)

    def get_log_entries(self, request):
        # No consulta logs históricos del catálogo ni necesita una tabla nueva.
        return LogEntry.objects.none()

    def index(self, request, extra_context=None):
        user = request.user
        cards = []
        modules = [
            ('Usuarios', 'Cuentas y acceso', '◎', User, None, None, True),
            ('Moderación', 'Revisar reportes', '◇', SocialReport, 'Pendientes',
             lambda: SocialReport.objects.filter(resolved=False).count(), settings.LITMATE_COMMUNITY_ENABLED),
            ('Reseñas', 'Valoraciones públicas del catálogo', '☆', SocialPost, 'Visibles',
             lambda: self._registry[SocialPost].get_queryset(request).filter(moderated=False).count(),
             settings.LITMATE_COMMUNITY_ENABLED),
            ('Comentarios', 'Visibilidad de los hilos públicos', '▤', SocialComment, None, None, settings.LITMATE_COMMUNITY_ENABLED),
            ('Catálogo', 'Obras, autores y materias', '▥', Libro, 'Fichas', Libro.objects.count, True),
            ('Planes y cuotas', 'Planes y límites vigentes', '▣', PlanSuscripcion, None, None, True),
            ('Auditoría', 'Cambios administrativos registrados', '☷', AdministrativeEvent, None, None, enabled()),
            ('Contacto', 'Mensajes del formulario', '✉', MensajeContacto, None, None, True),
        ]
        for label, description, glyph, model, metric, counter, available in modules:
            if not available or not self._registry[model].has_view_permission(request):
                continue
            suffix = f'{model._meta.app_label}_{model._meta.model_name}_changelist'
            try:
                count = counter() if counter else None
            except DatabaseError:
                count = 'No disponible'
            cards.append({'label': label, 'description': description, 'glyph': glyph,
                          'url': reverse(f'{self.name}:{suffix}'), 'metric': metric,
                          'count': count})
        links = []
        if user.is_superuser:
            links.extend([
                ('Investigador', 'Cobertura, fuentes y actividad', '◉', 'knowledge_research', ''),
                ('Configuración', 'Límites y controles del investigador', '⚙', 'knowledge_research', '#research-config'),
            ])
            if getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', ''):
                links.append(('Traducciones', 'Argumentos en español y borradores', '文', 'knowledge_research', '#research-translations'))
        if user.has_perm('reader_accounts.view_usagebucket'):
            links.extend([
                ('Infraestructura', 'Estado de servicios y respaldos', '▦', 'operations_status', ''),
                ('Uso de cuotas', 'Consumo por período', '◫', 'reader_accounts_usagebucket_changelist', ''),
            ])
        if enabled() and user.has_perm('reader_accounts.change_accountrestriction'):
            links.append(('Seguridad', 'Suspensiones, bloqueos y revocación de sesiones', '◇', 'auth_user_changelist', ''))
        for label, description, glyph, name, fragment in links:
            cards.append({'label': label, 'description': description, 'glyph': glyph,
                          'url': reverse(f'{self.name}:{name}') + fragment})
        return super().index(request, {**(extra_context or {}), 'cards': cards})

    def get_urls(self):
        return [
            path('estado/', self.admin_view(self.status), name='operations_status'),
            path('investigador/', self.admin_view(self.research), name='knowledge_research'),
            path('investigador/actividad/', self.admin_view(self.research_activity), name='knowledge_activity'),
            *super().get_urls(),
        ]

    def research(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied
        if request.method not in {'GET', 'POST'}:
            return HttpResponseNotAllowed(['GET', 'POST'])
        if getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', ''):
            return self.native_research(request)
        from core import research_operations
        if request.method == 'POST':
            try:
                response = research_operations.manage(request.POST.get('action', ''), request.POST)
            except ValueError as exc:
                messages.error(request, str(exc))
            except sqlite3.Error:
                messages.error(request, 'La base auxiliar no está disponible. Intenta de nuevo.')
            else:
                messages.success(request, response)
            return redirect(f'{self.name}:knowledge_research')
        work_id = request.GET.get('obra', '')
        try:
            summary = research_operations.dashboard()
            sources = research_operations.public_sources(work_id) if work_id else []
        except sqlite3.Error:
            summary, sources = {'available': False}, []
        return TemplateResponse(request, 'admin/knowledge_research.html', {
            **self.each_context(request), 'title': 'Investigador bibliográfico',
            'research': summary, 'sources': sources, 'work_id': work_id})

    def native_research(self, request):
        from core import mysql_research_operations as research
        if request.method == 'POST':
            try:
                message = research.manage(request.POST.get('action', ''), request.POST)
            except ValueError as exc:
                messages.error(request, str(exc))
            except DatabaseError:
                messages.error(request, 'MySQL no pudo aplicar el cambio.')
            else:
                messages.success(request, message)
            return redirect(f'{self.name}:knowledge_research')
        identifier = request.GET.get('obra', '')
        try:
            data = research.dashboard()
            sources = research.sources(identifier) if identifier else []
        except DatabaseError:
            data, sources = {}, []
        return TemplateResponse(request, 'admin/native_knowledge.html', {
            **self.each_context(request), 'title': 'Investigador bibliográfico',
            'research': data, 'sources': sources, 'work_id': identifier})

    def research_activity(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied
        if request.method not in {'GET', 'HEAD'}:
            return HttpResponseNotAllowed(['GET', 'HEAD'])
        if getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', ''):
            from core.mysql_research_operations import dashboard
            try:
                summary = dashboard()
            except DatabaseError:
                return TemplateResponse(request, 'admin/native_knowledge_activity.html', {'research': {}}, status=503)
            return TemplateResponse(request, 'admin/native_knowledge_activity.html', {'research': summary})
        from core.research_operations import dashboard
        try:
            summary = dashboard()
        except sqlite3.Error:
            return TemplateResponse(request, 'admin/knowledge_activity.html', {'research': {}}, status=503)
        return TemplateResponse(request, 'admin/knowledge_activity.html', {'research': summary})

    def status(self, request):
        # Ver estado exige permiso explícito de cuotas además de is_staff.
        if not request.user.has_perm('reader_accounts.view_usagebucket'):
            raise PermissionDenied
        from core.ai_monitor import snapshot
        config = settings.PRODUCTION
        reports = {}
        for name, file in [('startup', config.runtime/'startup.json'),
                           ('backup', config.root/'backups/automatic/latest.json'),
                           ('backup_failure', config.root/'backups/automatic/failure.json')]:
            try:
                raw = json.loads(file.read_text(encoding='utf8'))
                reports[name] = {k: raw[k] for k in ('ready','errors','warnings','services','status','at','restore_verified','error_class') if k in raw}
            except (OSError, ValueError):
                reports[name] = {'status': 'no_report'}
        context = {**self.each_context(request), 'title':'Estado operativo',
            'version':settings.LITMATE_VERSION, 'environment':settings.LITMATE_ENVIRONMENT,
            'release':os.environ.get('LITMATE_RELEASE_ID'),
            'health':account_health(config.accounts), 'reports':reports, 'assistant':snapshot(),
            'free_gib':round(shutil.disk_usage(config.runtime).free/1024**3, 2)}
        return TemplateResponse(request, 'admin/operations_status.html', context)


class ContactAdmin(OperationalReadOnlyAdmin):
    list_display = ('id', 'nombre', 'email', 'fecha_envio', 'leido')
    readonly_fields = ('nombre', 'email', 'telefono', 'mensaje', 'fecha_envio', 'leido')
    fields = readonly_fields
    search_fields = ('nombre', 'email')
    list_filter = ('leido',)


class CatalogueAdmin(OperationalReadOnlyAdmin):
    list_display = ('id', 'titulo', 'autor', 'idioma', 'fecha_publicacion')
    readonly_fields = list_display + ('genero', 'isbn_13', 'isbn_10', 'sinopsis')
    fields = readonly_fields
    search_fields = ('titulo', 'autor__nombre', '=isbn_13', '=isbn_10')
    list_select_related = ('autor',)
    show_full_result_count = False


site = OperationsSite(name='operations')
site.register(MensajeContacto, ContactAdmin)
site.register(Libro, CatalogueAdmin)
site.register(SocialReport, SocialReportAdmin)
site.register(SocialPost, ReviewAdmin)
site.register(SocialComment, CommentAdmin)
site.register(AdministrativeEvent, AuditAdmin)
for model, cls in [(User,OperationsUserAdmin),(UsageBucket,UsageAdmin),
                   (QueryOperation,QueryAdmin),(PaymentEvent,PaymentAdmin)]:
    site.register(model, cls)


class PlanAdmin(OperationalReadOnlyAdmin):
    list_display = ('nombre','slug','precio','moneda','periodo','limite_consultas_ia_diarias','limite_favoritos','activo')
    readonly_fields = fields = list_display + ('limits_link',)

    def get_urls(self):
        return [path('<int:pk>/limites/',self.admin_site.admin_view(self.manage_limits),
                     name='reader_plan_limits'), *super().get_urls()]

    @admin.display(description='Cuotas del plan')
    def limits_link(self, plan):
        return format_html('<a href="{}">Ajustar límites</a>', reverse('operations:reader_plan_limits',args=[plan.pk]))

    def manage_limits(self, request, pk):
        if not enabled() or not request.user.is_superuser:
            raise PermissionDenied
        if request.method not in {'GET','POST'}:
            return HttpResponseNotAllowed(['GET','POST'])
        plan = get_object_or_404(PlanSuscripcion, pk=pk)

        class LimitsForm(forms.Form):
            queries = forms.IntegerField(label='Consultas de IA por día',min_value=0,max_value=10000)
            favorites = forms.IntegerField(label='Libros favoritos',min_value=0,max_value=10000)
            reason = forms.CharField(label='Motivo',min_length=5,max_length=300)
            confirm = forms.BooleanField(label='Confirmo el ajuste para todos los suscriptores de este plan.')

        form = LimitsForm(request.POST if request.method == 'POST' else None,initial={
            'queries':plan.limite_consultas_ia_diarias, 'favorites':plan.limite_favoritos})
        if request.method == 'POST' and form.is_valid():
            values = form.cleaned_data
            try:
                change_plan_limits(request.user,plan.pk,values['queries'],values['favorites'],values['reason'])
            except ValidationError as error:
                form.add_error(None,error)
            else:
                messages.success(request,'Límites guardados. El consumo anterior se conserva.')
                return redirect('operations:suscripciones_plansuscripcion_change',object_id=pk)
        return TemplateResponse(request,'admin/litmate_moderation.html',{
            **self.admin_site.each_context(request),'title':'Ajustar límites del plan','subject':plan.nombre,
            'current_status':'El valor 0 indica sin límite. El ajuste se registra en auditoría.','form':form,
        })


class SubscriptionAdmin(OperationalReadOnlyAdmin):
    fields = ('id','usuario_id','plan','estado','fecha_inicio','fecha_fin','auto_renovar')
    readonly_fields = list_display = fields


class HistoryAdmin(OperationalReadOnlyAdmin):
    fields = ('id','usuario_id','plan','monto','moneda','estado','fecha_pago')
    readonly_fields = list_display = fields


site.register(PlanSuscripcion, PlanAdmin)
site.register(SuscripcionUsuario, SubscriptionAdmin)
site.register(HistorialPago, HistoryAdmin)
