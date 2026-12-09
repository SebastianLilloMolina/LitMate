"""Gunicorn conserva el límite de concurrencia de IA por proceso."""
from pathlib import Path

from litmate_project.production_config import ProductionConfig
from reader_accounts.production_runtime import FileLease, prepare_runtime

bind = "127.0.0.1:8010"
workers = 1
worker_class = "gthread"
from core.ai_budget import CHAT_CONCURRENT_REQUESTS

threads = max(8, CHAT_CONCURRENT_REQUESTS + 8)
timeout = 90
graceful_timeout = 60
# ProductionGateway establece el esquema HTTPS tras validar el proxy local.
forwarded_allow_ips = ""
accesslog = None
errorlog = "-"
control_socket_disable = True


def on_starting(server):
    config = ProductionConfig.from_environment(Path(__file__).resolve().parents[2])
    prepare_runtime(config)
    lease = FileLease(config.runtime / "server.lock")
    lease.__enter__()
    server.litmate_lease = lease


def on_exit(server):
    lease = getattr(server, "litmate_lease", None)
    if lease is not None:
        lease.__exit__(None, None, None)


def post_worker_init(worker):
    from django.conf import settings
    from reader_accounts.welcome import start_worker
    start_worker()
    if getattr(settings, 'LITMATE_MYSQL_RESEARCH_ALIAS', ''):
        from core.ai_monitor import start_monitor
        start_monitor()
