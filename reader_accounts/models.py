from django.conf import settings
from django.db import models
from .checkout_models import SimulatedOrder, WebpayTransaction
from .moderation_models import AccountRestriction, AdministrativeEvent
from .social_models import (
    AnnualReading, Follow, PostLike, ProfileCover, SharedList, SharedReading, SocialComment,
    SocialPost, SocialProfile, SocialReport,
)


class AccountEmail(models.Model):
    """Unicidad transaccional del correo, sin cambiar auth.User existente."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    normalized = models.CharField(max_length=254, unique=True)
    verified_at = models.DateTimeField(null=True, blank=True)


class WelcomeEmail(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    state = models.CharField(max_length=12, default='pending')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['state', 'next_attempt'], name='welcome_email_queue')]


class UsageBucket(models.Model):
    actor = models.CharField(max_length=80)
    period = models.CharField(max_length=10)
    used = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['actor', 'period'], name='reader_actor_period')]


class QueryOperation(models.Model):
    bucket = models.ForeignKey(UsageBucket, on_delete=models.PROTECT)
    actor = models.CharField(max_length=80)
    request_id = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=12, default='pending')
    stream_token = models.CharField(max_length=128, null=True, unique=True)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['actor', 'request_id'], name='reader_actor_request')]
        indexes = [models.Index(fields=['actor', 'status', 'expires_at'], name='reader_pending_expiry')]


class PaymentEvent(models.Model):
    """Idempotencia de confirmaciones verificadas; no guarda tarjetas ni payloads."""
    provider = models.CharField(max_length=50)
    event_id = models.CharField(max_length=100)
    digest = models.CharField(max_length=64)
    payment = models.ForeignKey('suscripciones.HistorialPago', on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['provider', 'event_id'], name='reader_provider_event')]

class NotificationPreference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    email_topics = models.JSONField(default=list, blank=True)


class ReaderNotification(models.Model):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    kind = models.CharField(max_length=24)
    event = models.CharField(max_length=100)
    target = models.CharField(max_length=36, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    email_state = models.CharField(max_length=10, default='off')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['recipient', 'event'], name='reader_notify_dedup')]
        indexes = [
            models.Index(fields=['recipient', '-created_at'], name='reader_notify_inbox'),
            models.Index(fields=['email_state', 'next_attempt'], name='reader_notify_delivery'),
        ]
