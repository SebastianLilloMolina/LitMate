from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('reader_accounts', '0009_welcome_email'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]

    operations = [
        migrations.AddField(model_name='accountemail', name='verified_at',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.CreateModel(name='NotificationPreference', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('email_topics', models.JSONField(blank=True, default=list)),
            ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
        ]),
        migrations.CreateModel(name='ReaderNotification', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('kind', models.CharField(max_length=24)),
            ('event', models.CharField(max_length=100)),
            ('target', models.CharField(blank=True, max_length=36)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
            ('read_at', models.DateTimeField(blank=True, null=True)),
            ('email_state', models.CharField(default='off', max_length=10)),
            ('attempts', models.PositiveSmallIntegerField(default=0)),
            ('next_attempt', models.DateTimeField(null=True)),
            ('updated_at', models.DateTimeField(auto_now=True)),
            ('recipient', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
        ], options={
            'constraints': [models.UniqueConstraint(fields=('recipient', 'event'), name='reader_notify_dedup')],
            'indexes': [models.Index(fields=['recipient', '-created_at'], name='reader_notify_inbox'),
                        models.Index(fields=['email_state', 'next_attempt'], name='reader_notify_delivery')],
        }),
    ]
