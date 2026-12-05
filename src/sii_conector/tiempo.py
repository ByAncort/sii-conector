"""Hora de Chile: define cuando cierra el dia (RVD) y cuando empieza el mes (cuotas).

Usar la hora del servidor seria un error silencioso: un contenedor en UTC cerraria el dia a las
21:00 de Chile y cobraria el consumo del 1 de cada mes al cliente del mes anterior.
"""
from __future__ import annotations

from datetime import datetime

try:
    from zoneinfo import ZoneInfo

    TZ_CHILE: ZoneInfo | None = ZoneInfo("America/Santiago")
except Exception:  # pragma: no cover - sin tzdata se usa la hora local del servidor
    TZ_CHILE = None


def ahora_local() -> datetime:
    """Ahora en hora de Chile (o la del servidor si falta la base de zonas horarias)."""
    return datetime.now(TZ_CHILE) if TZ_CHILE else datetime.now()


def periodo_actual() -> str:
    """Periodo de facturacion del consumo: 'AAAA-MM' en hora de Chile."""
    return f"{ahora_local():%Y-%m}"
