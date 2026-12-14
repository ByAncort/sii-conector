"""Compras: Registro de Compras del SII y aceptacion o reclamo de documentos recibidos."""
from __future__ import annotations

from fastapi import APIRouter

from ..schemas import AccionCompraIn, DocumentoRecibidoIn, RcvComprasIn
from ..services import compras, emision
from .deps import ClienteActual, DbSession

router = APIRouter(prefix="/v1/compras", tags=["compras"])
router_ventas = APIRouter(prefix="/v1/ventas", tags=["compras"])


@router.post("/rcv")
def rcv(datos: RcvComprasIn, db: DbSession, cliente: ClienteActual) -> dict:
    """Las compras del periodo segun el RCV del SII (produccion): registradas, pendientes, reclamadas."""
    emp = emision.empresa_por_rut(db, datos.empresa_rut, cliente.id)
    res = compras.compras_rcv(db, emp, datos.periodo)
    db.commit()  # token cacheado
    return res


@router.post("/accion")
def accion(datos: AccionCompraIn, db: DbSession, cliente: ClienteActual) -> dict:
    """Acepta (ACD), otorga recibo (ERM) o reclama (RCD, RFP, RFT) un documento recibido."""
    emp = emision.empresa_por_rut(db, datos.empresa_rut, cliente.id)
    res = compras.registrar_accion(db, emp, rut_emisor=datos.rut_emisor, tipo_dte=datos.tipo_dte,
                                   folio=datos.folio, accion=datos.accion, ambiente=datos.ambiente)
    db.commit()
    return res


@router.post("/eventos")
def eventos(datos: DocumentoRecibidoIn, db: DbSession, cliente: ClienteActual) -> dict:
    """Historial de aceptaciones y reclamos del documento, y desde cuando corre el plazo de 8 dias."""
    emp = emision.empresa_por_rut(db, datos.empresa_rut, cliente.id)
    res = compras.eventos(db, emp, rut_emisor=datos.rut_emisor, tipo_dte=datos.tipo_dte,
                          folio=datos.folio, ambiente=datos.ambiente)
    db.commit()
    return res


@router_ventas.post("/rcv")
def rcv_ventas(datos: RcvComprasIn, db: DbSession, cliente: ClienteActual) -> dict:
    """Las ventas del periodo segun el Registro de Ventas del SII (produccion)."""
    emp = emision.empresa_por_rut(db, datos.empresa_rut, cliente.id)
    res = compras.ventas_rcv(db, emp, datos.periodo)
    db.commit()
    return res
