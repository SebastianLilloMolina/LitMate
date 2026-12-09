"""La revisión se limita a contenido reportado mediante la comunidad."""
from django.conf import settings
from django.contrib import admin
from django.db import transaction

from .models import SocialComment, SocialPost
from .notifications import emit
from .restrictions import enabled, record


class SocialReportAdmin(admin.ModelAdmin):
    list_display = ('pk', 'created_at', 'resolved')
    list_filter = ('resolved',)
    fields = ('reason', 'reported_text', 'created_at', 'resolved')
    readonly_fields = fields
    list_select_related = ('post__author', 'comment__post__author', 'comment__author')
    actions = ('withdraw_content', 'resolve_reports')

    def has_module_permission(self, request):
        return settings.LITMATE_COMMUNITY_ENABLED and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return settings.LITMATE_COMMUNITY_ENABLED and super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return settings.LITMATE_COMMUNITY_ENABLED and super().has_change_permission(request, obj)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='Texto reportado')
    def reported_text(self, report):
        post = report.post if report.post_id else report.comment.post
        if post.visibility != SocialPost.Visibility.PUBLIC or not post.author.published:
            return 'El contenido pasó a ser privado.'
        if report.comment_id and (not post.allow_comments or not report.comment.author.published):
            return 'El comentario dejó de estar disponible.'
        return (report.comment if report.comment_id else post).body

    @admin.action(description='Retirar contenido reportado y cerrar reportes', permissions=['change'])
    def withdraw_content(self, request, queryset):
        with transaction.atomic(using='accounts'):
            reports = list(queryset.select_for_update())
            post_ids = {report.post_id for report in reports if report.post_id}
            comment_ids = {report.comment_id for report in reports if report.comment_id}
            posts = SocialPost.objects.filter(pk__in=post_ids, visibility=SocialPost.Visibility.PUBLIC)
            comments = SocialComment.objects.filter(pk__in=comment_ids,
                post__visibility=SocialPost.Visibility.PUBLIC)
            for content in (posts, comments):
                candidates = list(content.filter(moderated=False).select_for_update().values_list('pk', 'author__user_id'))
                content.filter(pk__in=[target for target, _ in candidates]).update(moderated=True)
                kind = 'moderated' if content.model is SocialPost else 'moderated_comment'
                for target, owner in candidates:
                    emit(owner, kind, f'moderated:{target}', target)
                    if enabled():
                        record(request.user, 'hide_on_report', content.model._meta.model_name, target, 'visible')
            if enabled():
                for report in reports:
                    if not report.resolved:
                        record(request.user, 'close_report', 'report', report.pk, 'open')
            count = queryset.update(resolved=True)
        self.message_user(request, f'Reportes cerrados: {count}.')

    @admin.action(description='Cerrar reportes revisados', permissions=['change'])
    def resolve_reports(self, request, queryset):
        with transaction.atomic(using='accounts'):
            if enabled():
                for report in queryset.filter(resolved=False).select_for_update():
                    record(request.user, 'close_report', 'report', report.pk, 'open')
            count = queryset.update(resolved=True)
        self.message_user(request, f'Reportes cerrados: {count}.')
