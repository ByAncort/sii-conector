"""Salud del servicio y alertas operativas."""
from __future__ import annotations

from fastapi import APIRouter
from sqlalchemy import text

from .. import __version__
from ..config import settings
from ..db import engine
from ..schemas import ChequeoSalud, SaludOut
from ..services import salud as svc_salud
from .deps import ClienteActual, DbSession

router = APIRouter(tags=["salud"])


@router.get("/health")
def health() -> dict:
    """Liveness/readiness sin autenticacion: para el orquestador."""
    try:
        with engine.connect() as con:
            con.execute(text("SELECT 1"))
        bd = "ok"
    except Exception as exc:  # noqa: BLE001
        bd = f"error: {exc}"
    return {
        "estado": "ok" if bd == "ok" else "degradado",
        "version": __version__,
        "ambiente": settings.ambiente,
        "envio_habilitado": settings.envio_habilitado,
        "base_datos": bd,
    }


@router.get("/v1/salud", response_model=SaludOut)
def salud(db: DbSession, cliente: ClienteActual) -> SaludOut:
    """Chequeos que importan en operacion: certificado, CAF, stock de folios, RVD y cola.

    Conecte esto a su monitoreo: un `error` aqui significa que manana no se puede facturar.
    """
    chequeos = svc_salud.chequear(db, cliente.id)
    return SaludOut(
        ambiente=settings.ambiente,
        envio_habilitado=settings.envio_habilitado,
        base_datos=engine.dialect.name,
        version=__version__,
        chequeos=[ChequeoSalud(**c) for c in chequeos],
    )
