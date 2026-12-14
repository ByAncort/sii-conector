"""Cache de tokens del SII en base de datos.

El SII entrega un token por **canal** y por **firmante**, no por empresa:
    canal dte    : CrSeed.getSeed + GetTokenFromSeed.getToken  (SOAP, maullin/palena)
    canal boleta : /boleta.electronica.semilla + .token         (REST, apicert/api)
Los tokens no son intercambiables entre canales. Duran ~1 hora; se cachean 50 minutos.

El cache vive en la BD (no en memoria) para que la API y el worker compartan el mismo token y no
pidan semillas en paralelo: el SII limita la frecuencia de getSeed.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from sii_toolkit import auth
from sii_toolkit.config import Ambiente
from sii_toolkit.config import ambiente as ambiente_sii

from ..errors import ErrorSii
from ..models import Canal, Empresa, TokenSii
from ..secretos import certificado_de

log = logging.getLogger(__name__)

TTL = timedelta(minutes=50)
MARGEN = timedelta(seconds=60)


def ambiente_de(emp: Empresa) -> Ambiente:
    """Hosts del SII de ESTA empresa: un cliente puede estar certificando y otro en produccion."""
    return ambiente_sii(emp.ambiente)


def _aware(dt: datetime) -> datetime:
    """SQLite devuelve datetimes naive; se asumen UTC (es como se guardaron)."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def obtener_token(session: Session, emp: Empresa, canal: str = Canal.DTE.value,
                  amb: Ambiente | None = None) -> str:
    """Token del firmante de la empresa. `amb` fuerza el ambiente: el RCV, por ejemplo, solo existe
    en produccion aunque la empresa todavia este certificando."""
    amb = amb or ambiente_de(emp)
    ahora = datetime.now(UTC)

    fila = session.scalar(
        select(TokenSii).where(
            TokenSii.ambiente == amb.nombre,
            TokenSii.canal == canal,
            TokenSii.rut_firmante == emp.rut_envia,
        )
    )
    if fila is not None and _aware(fila.expira) - MARGEN > ahora:
        return fila.token

    cert = certificado_de(emp)
    try:
        token = (
            auth.obtener_token(amb, cert)
            if canal == Canal.DTE.value
            else auth.obtener_token_boleta(amb, cert)
        )
    except Exception as exc:  # noqa: BLE001  (SiiAuthError, requests.*, lxml)
        raise ErrorSii(f"No se pudo autenticar en el SII (canal {canal}): {exc}") from exc

    expira = ahora + TTL
    if fila is None:
        session.add(
            TokenSii(ambiente=amb.nombre, canal=canal, rut_firmante=emp.rut_envia, token=token, expira=expira)
        )
    else:
        fila.token = token
        fila.expira = expira
    session.flush()
    log.info("token %s renovado para %s (%s)", canal, emp.rut_envia, amb.nombre)
    return token


def invalidar(session: Session, emp: Empresa, canal: str = Canal.DTE.value,
              amb: Ambiente | None = None) -> None:
    """Se llama cuando el SII responde STATUS 5 (no autenticado): fuerza una semilla nueva."""
    fila = session.scalar(
        select(TokenSii).where(
            TokenSii.ambiente == (amb.nombre if amb else emp.ambiente),
            TokenSii.canal == canal,
            TokenSii.rut_firmante == emp.rut_envia,
        )
    )
    if fila is not None:
        session.delete(fila)
        session.flush()
