def presentation(request):
    from django.conf import settings
    from core.ai_budget import CHAT_FINALIZE_SECONDS, chat_timeout
    from .simulated_checkout import checkout_available, enabled
    from .webpay import public_integration, production_ready
    production=hasattr(settings,'PRODUCTION')
    unread = 0
    if request.user.is_authenticated:
        from django.db import DatabaseError
        from .models import ReaderNotification
        try:
            unread = ReaderNotification.objects.filter(recipient=request.user, read_at=None).exclude(
                kind__in=('verify', 'recovery')).count()
        except DatabaseError:
            pass
    return {'reader_accounts_enabled':True, 'unread_notifications':unread, 'simulated_checkout_enabled': enabled(),
            'simulated_checkout_available': checkout_available(request.user), 'production_mode':production,
            'commercial_checkout': production_ready(),
            'public_webpay_test': public_integration(),
            'community_enabled': settings.LITMATE_COMMUNITY_ENABLED,
            'social_login_enabled':not production,
            'chat_server_voice': getattr(settings, 'LITMATE_TTS_ENABLED', False),
            'chat_wait_ms': str(int((chat_timeout(settings) + CHAT_FINALIZE_SECONDS) * 1000))}
