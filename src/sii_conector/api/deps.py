"""Dependencias comunes de la API: autenticacion, identidad del cliente y sesion de BD.

Toda la seguridad multi-cliente descansa en una idea: **el cliente no se nombra en el request, se
deduce de la clave de API**. Los endpoints reciben un objeto `Cliente` ya resuelto y filtran por
`cliente.id`; no existe un parametro que permita pedir datos de otra cuenta.
"""
from __future__ import annotations

import logging
import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Cliente
from ..services import limites
from ..services.clientes import cliente_por_clave

log = logging.getLogger(__name__)

CABECERA = "X-API-Key"


def _resolver(db: Session, x_api_key: str | None) -> Cliente:
    if settings.auth_deshabilitada and not settings.es_produccion:
        # Solo para desarrollo: toma el primer cliente activo (ver SII_AUTH_DESHABILITADA).
        cliente = db.scalars(select(Cliente).where(Cliente.activo.is_(True)).order_by(Cliente.created_at)).first()
        if cliente is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="No hay clientes registrados. Cree uno con la clave de administracion.",
            )
        return cliente

    cliente = cliente_por_clave(db, x_api_key or "")
    if cliente is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Falta o es invalida la cabecera {CABECERA}.",
            headers={"WWW-Authenticate": CABECERA},
        )
    return cliente


def _publicar(response: Response, clase: str, restantes: float, capacidad: float) -> None:
    """Cabeceras estandar para que el ERP sepa cuanto le queda sin tener que preguntar."""
    if capacidad == float("inf"):
        return
    response.headers["X-RateLimit-Clase"] = clase
    response.headers["X-RateLimit-Limit"] = str(int(capacidad))
    response.headers["X-RateLimit-Remaining"] = str(int(restantes))


def cliente_actual(
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    x_api_key: Annotated[str | None, Header(alias=CABECERA)] = None,
) -> Cliente:
    """Resuelve la clave de API a su cliente y le cobra un token de ritmo general.

    Se aplica a TODOS los endpoints autenticados: ningun cliente puede saturar la instancia con
    requests, ni siquiera de lectura. Los endpoints caros agregan `ClienteEmisor` encima.
    """
    cliente = _resolver(db, x_api_key)
    restantes, capacidad = limites.cobrar_api(cliente)
    _publicar(response, limites.CLASE_API, restantes, capacidad)
    return cliente


def cliente_emisor(
    response: Response,
    cliente: Annotated[Cliente, Depends(cliente_actual)],
) -> Cliente:
    """Ritmo de los endpoints caros (firmar, armar sobres): limite propio y mas bajo.

    Cada emision cuesta firmas RSA y validacion XSD; el limite general por minuto no alcanza para
    proteger la CPU si un cliente dispara todo su presupuesto contra `POST /v1/dte`.
    """
    restantes, capacidad = limites.cobrar_emision(cliente)
    _publicar(response, limites.CLASE_EMISION, restantes, capacidad)
    return cliente


def verificar_admin(x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None) -> str:
    """Clave de administracion: da de alta clientes y emite sus claves. No permite emitir DTE."""
    if not settings.admin_key:
        if settings.es_produccion:  # pragma: no cover - validar_arranque ya lo impide
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="SII_ADMIN_KEY no esta configurada.",
            )
        log.warning("SII_ADMIN_KEY no definida: la administracion esta abierta (solo desarrollo)")
        return "desarrollo"
    if not x_admin_key or not secrets.compare_digest(x_admin_key, settings.admin_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Falta o es invalida la cabecera X-Admin-Key."
        )
    return x_admin_key


DbSession = Annotated[Session, Depends(get_db)]
ClienteActual = Annotated[Cliente, Depends(cliente_actual)]
ClienteEmisor = Annotated[Cliente, Depends(cliente_emisor)]
AdminKey = Annotated[str, Depends(verificar_admin)]
