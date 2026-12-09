"""Perfil HTTPS para el despliegue aislado mediante Docker Compose."""
import os
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from .production_settings import *  # noqa: F403


# La imagen puede seleccionar un perfil local reversible sin editar el archivo
# de secretos del despliegue. Una elección explícita del verificador se conserva.
container_chat_model = os.environ.get("LITMATE_CONTAINER_CHAT_MODEL", "").strip()
if container_chat_model:
    LITMATE_LOCAL_MODEL = container_chat_model
    if not os.environ.get("LITMATE_LOCAL_GUARD_MODEL"):
        LITMATE_LOCAL_GUARD_MODEL = container_chat_model

if os.environ.get("LITMATE_CONTAINER_CHAT_CONTEXT"):
    LITMATE_LOCAL_CONTEXT = min(16384, max(8192, int(os.environ["LITMATE_CONTAINER_CHAT_CONTEXT"])))

# La espera de precarga sólo se aplica al monitor, fuera de las consultas.
LITMATE_LOCAL_PRELOAD_SECONDS = min(60, max(15, int(os.environ.get("LITMATE_LOCAL_PRELOAD_SECONDS", "15"))))


cache_url = os.environ.get("CACHE_URL")
if cache_url != "redis://redis:6379/0":
    raise ImproperlyConfigured("El perfil de contenedor requiere el Redis privado de Compose.")

CACHES = {"default": {
    "BACKEND": "django.core.cache.backends.redis.RedisCache",
    "LOCATION": cache_url,
    "KEY_PREFIX": "litmate",
    "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
}}
LITMATE_AI_LOCK_BACKEND = "redis"
LITMATE_CHAT_LLAMA_CPP_URL = os.environ.get("LITMATE_CONTAINER_CHAT_LLAMA_CPP_URL", "").strip()
LITMATE_PRIVATE_SERVICE_ORIGINS = frozenset(
    origin.rstrip("/") for origin in (LITMATE_OLLAMA_URL, LITMATE_SEARXNG_URL, LITMATE_CHAT_LLAMA_CPP_URL)
    if urlsplit(origin).hostname in {"host.docker.internal", "ollama", "searxng"}
)

if PRODUCTION.testing:
    if (not USE_SQLITE or DATABASES["accounts"]["ENGINE"] != "django.db.backends.sqlite3"
            or not DATABASES["default"]["NAME"].resolve().is_relative_to(BASE_DIR / ".testtmp")):
        raise ImproperlyConfigured("El ensayo requiere dos bases SQLite propias en .testtmp.")
else:
    if os.environ.get("DB_MYSQL_DRIVER") != "pymysql":
        raise ImproperlyConfigured("Define DB_MYSQL_DRIVER=pymysql para MySQL con TLS verificado.")
    for alias, host_key, port_key, ca_key in (
        ("default", "DB_HOST", "DB_PORT", "DB_SSL_CA"),
        ("accounts", "LITMATE_ACCOUNTS_MYSQL_HOST", "LITMATE_ACCOUNTS_MYSQL_PORT",
         "LITMATE_ACCOUNTS_MYSQL_SSL_CA"),
    ):
        database = DATABASES[alias]
        host = os.environ.get(host_key)
        ca = os.environ.get(ca_key)
        if database["ENGINE"] != "django.db.backends.mysql" or not host or not ca:
            raise ImproperlyConfigured("Configura ambos almacenes MySQL privados y la CA de MySQL.")
        database.update(HOST=host, PORT=os.environ.get(port_key) or "3306")
        database["OPTIONS"].pop("ssl", None)
        database["OPTIONS"].update(ssl_ca=ca, ssl_verify_cert=True, ssl_verify_identity=True)

    catalog = DATABASES["default"]
    accounts = DATABASES["accounts"]
    if catalog["NAME"] == accounts["NAME"] or catalog["USER"] == accounts["USER"]:
        raise ImproperlyConfigured("Catálogo y cuentas requieren bases y usuarios independientes.")

    if os.environ.get('LITMATE_NATIVE_RESEARCH') == '1':
        from deploy.linux.research_connection import django_config
        DATABASES['research'] = django_config('reader')
        DATABASES['research_control'] = django_config('operator')
        LITMATE_MYSQL_RESEARCH_ALIAS = 'research'
        LITMATE_MYSQL_RESEARCH_CONTROL_ALIAS = 'research_control'
        LITMATE_AI_STREAM_BACKEND = 'redis'
        LITMATE_AI_DISABLE_DISK_ANSWER_CACHE = True
        LITMATE_AUTO_ENRICHMENT = False
        if os.environ.get('LITMATE_MYSQL_MEMORY_ENABLED') == '1':
            DATABASES['public_memory'] = django_config('reader', schema='litmate_memory')
            LITMATE_MYSQL_MEMORY_ALIAS = 'public_memory'
            if os.environ.get('LITMATE_BLOCK_SQLITE') == '1':
                from deploy.linux.storage_policy import forbid_sqlite
                forbid_sqlite()

# The private metasearch instance has only the engines verified for this profile.
# Wikipedia remains available through the separately bounded official adapter.
LITMATE_SEARXNG_ACTIVE_ENGINES = ('mwmbl', 'openlibrary')
LITMATE_SEARXNG_WEB_ENGINES = ('mwmbl',)
LITMATE_SEARXNG_ENGINES = ('openlibrary', 'mwmbl')
LITMATE_AI_USE_DUCKDUCKGO = False
