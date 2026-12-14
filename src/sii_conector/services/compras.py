"""Compras ante el SII: el Registro de Compras (RCV) y la aceptacion o reclamo de facturas recibidas.

Las compras reales solo existen en produccion: los proveedores emiten en palena, no en maullin. Por
eso el RCV se consulta siempre con un token de produccion, y la aceptacion o el reclamo van por
omision a produccion. `ambiente` permite forzar certificacion para probar el web service de reclamos
con documentos de prueba.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from sii_toolkit import rcv as rcv_sii
from sii_toolkit import reclamo as reclamo_sii
from sii_toolkit.config import PRODUCCION, Ambiente
from sii_toolkit.config import ambiente as ambiente_sii

from ..errors import ErrorSii, SolicitudInvalida
from ..models import Empresa
from .tokens import invalidar, obtener_token

log = logging.getLogger(__name__)

PLAZO_RECLAMO = timedelta(days=8)


def _ambiente(nombre: str | None) -> Ambiente:
    return PRODUCCION if not nombre else ambiente_sii(nombre)


def _plazo(fila: dict) -> None:
    """Agrega `vence_reclamo` y `dias_para_reclamar` a una compra pendiente (8 dias desde la recepcion)."""
    fila["vence_reclamo"] = None
    fila["dias_para_reclamar"] = None
    if fila.get("estado") != "PENDIENTE" or not fila.get("fecha_recepcion"):
        return
    vence = datetime.fromisoformat(fila["fecha_recepcion"]) + PLAZO_RECLAMO
    fila["vence_reclamo"] = vence.isoformat()
    restante = vence - datetime.now()
    fila["dias_para_reclamar"] = max(0, restante.days + (1 if restante.seconds else 0)) if restante.total_seconds() > 0 else 0


def compras_rcv(session: Session, emp: Empresa, periodo: str) -> dict:
    """Las compras del periodo tal como las tiene el SII, con el plazo para reclamar las pendientes."""
    token = obtener_token(session, emp, amb=PRODUCCION)
    try:
        filas = rcv_sii.compras_del_periodo(token, emp.rut, periodo)
    except rcv_sii.RcvError as exc:
        if "401" in str(exc):
            invalidar(session, emp, amb=PRODUCCION)
        raise ErrorSii(str(exc)) from exc
    for f in filas:
        _plazo(f)
    filas.sort(key=lambda f: (f.get("fecha_emision") or "", f["folio"]), reverse=True)
    return {
        "empresa_rut": emp.rut,
        "periodo": periodo,
        "consultado_at": datetime.now(UTC).isoformat(),
        "documentos": filas,
    }


def ventas_rcv(session: Session, emp: Empresa, periodo: str) -> dict:
    """Las ventas del periodo tal como las registro el SII (para cuadrar contra el ERP)."""
    token = obtener_token(session, emp, amb=PRODUCCION)
    try:
        filas = rcv_sii.ventas_del_periodo(token, emp.rut, periodo)
    except rcv_sii.RcvError as exc:
        if "401" in str(exc):
            invalidar(session, emp, amb=PRODUCCION)
        raise ErrorSii(str(exc)) from exc
    filas.sort(key=lambda f: (f["tipo_dte"], f["folio"]))
    return {"empresa_rut": emp.rut, "periodo": periodo, "consultado_at": datetime.now(UTC).isoformat(),
            "documentos": filas}


def registrar_accion(session: Session, emp: Empresa, *, rut_emisor: str, tipo_dte: int, folio: int,
                     accion: str, ambiente: str | None = None) -> dict:
    """Acepta o reclama ante el SII un documento recibido. Lanza ErrorSii si el SII no lo registra."""
    if accion not in reclamo_sii.ACCIONES:
        raise SolicitudInvalida(f"Accion desconocida {accion!r}. Use {', '.join(reclamo_sii.ACCIONES)}.")
    if tipo_dte not in reclamo_sii.TIPOS_RECLAMABLES:
        raise SolicitudInvalida(f"El tipo {tipo_dte} no se acepta ni se reclama: solo facturas (33, 34, 43, 46).")
    amb = _ambiente(ambiente)
    token = obtener_token(session, emp, amb=amb)
    try:
        res = reclamo_sii.ingresar_accion(amb, token, rut_emisor, tipo_dte, folio, accion)
    except reclamo_sii.ReclamoError as exc:
        raise ErrorSii(str(exc)) from exc
    res["accion"] = accion
    res["accion_glosa"] = reclamo_sii.ACCIONES[accion]
    res["ambiente"] = amb.nombre
    res["registrado"] = res.get("codigo") == 0
    log.info("compra %s %s-%s folio %s: %s -> %s %s", amb.nombre, rut_emisor, tipo_dte, folio, accion,
             res.get("codigo"), res.get("descripcion"))
    return res


def eventos(session: Session, emp: Empresa, *, rut_emisor: str, tipo_dte: int, folio: int,
            ambiente: str | None = None) -> dict:
    """Historial de aceptaciones y reclamos de un documento recibido, y su fecha de recepcion en el SII."""
    amb = _ambiente(ambiente)
    token = obtener_token(session, emp, amb=amb)
    try:
        res = reclamo_sii.listar_eventos(amb, token, rut_emisor, tipo_dte, folio)
        recepcion = reclamo_sii.fecha_recepcion_sii(amb, token, rut_emisor, tipo_dte, folio)
    except reclamo_sii.ReclamoError as exc:
        raise ErrorSii(str(exc)) from exc
    res["fecha_recepcion"] = recepcion
    res["vence_reclamo"] = ((datetime.fromisoformat(recepcion) + PLAZO_RECLAMO).isoformat() if recepcion else None)
    res["ambiente"] = amb.nombre
    return res
