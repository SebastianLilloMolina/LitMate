from django.conf import settings
from django.db import models
from django.utils import timezone


class AccountRestriction(models.Model):
    class Status(models.TextChoices):
        ACTIVE = 'active', 'Cuenta habilitada'
        SUSPENDED = 'suspended', 'Suspensión temporal'
        BANNED = 'banned', 'Bloqueo permanente'

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.ACTIVE)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = 'Restricción de cuenta'
        verbose_name_plural = 'Restricciones de cuentas'
        constraints = [models.CheckConstraint(
            condition=(models.Q(status='suspended', expires_at__isnull=False) |
                       models.Q(status__in=['active', 'banned'], expires_at__isnull=True)),
            name='restriction_valid_expiry')]

    @property
    def blocked(self):
        return self.status == self.Status.BANNED or (
            self.status == self.Status.SUSPENDED and self.expires_at > timezone.now())


class AdministrativeEvent(models.Model):
    actor_id = models.PositiveBigIntegerField()
    action = models.CharField(max_length=50)
    resource = models.CharField(max_length=30)
    resource_id = models.CharField(max_length=40)
    previous = models.CharField(max_length=40, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = 'Evento de auditoría'
        verbose_name_plural = 'Auditoría administrativa'
