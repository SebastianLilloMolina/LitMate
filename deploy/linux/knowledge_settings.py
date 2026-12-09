"""Proceso bibliográfico sin sesiones ni credenciales MySQL."""
from secrets import token_urlsafe

from litmate_project.settings import *  # noqa: F403


DEBUG = False
SECRET_KEY = token_urlsafe(48)
CACHES = {'default': {
    'BACKEND': 'django.core.cache.backends.redis.RedisCache',
    'LOCATION': 'redis://redis:6379/0',
    'KEY_PREFIX': 'litmate',
    'OPTIONS': {'socket_connect_timeout': 2, 'socket_timeout': 2},
}}
LITMATE_AI_LOCK_BACKEND = 'redis'
LITMATE_OLLAMA_URL = 'http://host.docker.internal:11434'
LITMATE_PRIVATE_SERVICE_ORIGINS = {LITMATE_OLLAMA_URL}
LOGGING = {}
