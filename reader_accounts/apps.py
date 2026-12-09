from django.apps import AppConfig


class ReaderAccountsConfig(AppConfig):
    name = 'reader_accounts'
    default_auto_field = 'django.db.models.BigAutoField'

    def ready(self):
        from django.contrib.auth.signals import user_logged_in
        from django.db.backends.signals import connection_created
        from .restrictions import mark_session
        from .router import protect_catalogue
        connection_created.connect(protect_catalogue,weak=False,dispatch_uid='reader-catalogue-readonly')
        user_logged_in.connect(mark_session, dispatch_uid='reader-moderation-session')
