"""Punto de entrada Linux del mismo perfil HTTPS de LitMate."""
import os
from pathlib import Path

from litmate_project.production_config import ProductionConfig
from reader_accounts.production_runtime import preflight
from core.production_gateway import build_production_application


config = ProductionConfig.from_environment(Path(__file__).resolve().parents[2])
application = build_production_application(config, password=os.environ.get("LITMATE_BASIC_PASSWORD"))

from django.core.cache import cache
from django.db import connections

report = preflight(config, check_dependencies=not config.testing)
try:
    cache.set("litmate:startup", "ready", timeout=15)
    if cache.get("litmate:startup") != "ready":
        report["errors"].append("redis_roundtrip")
except Exception:
    report["errors"].append("redis_unavailable")
finally:
    connections.close_all()
if report["errors"]:
    raise RuntimeError("Preflight LitMate: " + ", ".join(report["errors"]))
