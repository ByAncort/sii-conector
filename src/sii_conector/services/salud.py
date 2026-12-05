"""Chequeos de salud y alertas operativas.

Lo que arruina una operacion de facturacion electronica no suele ser el codigo: es un certificado
vencido, un CAF agotado o vencido, el RVD que no salio a las 23:59 o un sobre que agoto reintentos.
Estos chequeos alimentan `GET /v1/salud` y el job diario del worker.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    Caf,
    Cliente,
    Empresa,
    Envio,
    EstadoEnvio,
    EstadoFolio,
    EstadoWebhook,
    Folio,
    Webhook,
)
from ..secretos import certificado_de
from . import limites
from .folios import caf_vencido
from .rvd import rvd_pendiente_de_hoy


def _c(nivel: str, asunto: str, detalle: str) -> dict:
    return {"nivel": nivel, "asunto": asunto, "detalle": detalle}


def chequear(session: Session, cliente_id: str | None = None) -> list[dict]:
    """Chequeos de un cliente, o de todos (el job del worker los recorre completos).

    Con `cliente_id` la salida solo menciona empresas de ese cliente: el endpoint nunca filtra
    informacion de otra cuenta.
    """
    out: list[dict] = []
    hoy = date.today()

    q = select(Empresa).where(Empresa.activo.is_(True))
    if cliente_id:
        q = q.where(Empresa.cliente_id == cliente_id)
    empresas = list(session.scalars(q))
    if not empresas:
        return [_c("aviso", "configuracion", "No hay empresas configuradas: POST /v1/empresas")]

    for emp in empresas:
        # ---------------------------------------------------------- certificado
        try:
            cert = certificado_de(emp)
            vence = cert.cert.not_valid_after_utc.date()
            dias = (vence - hoy).days
            if dias < 0:
                out.append(_c("error", f"certificado {emp.rut}", f"vencido el {vence}"))
            elif dias <= settings.alerta_dias_vencimiento:
                out.append(_c("aviso", f"certificado {emp.rut}", f"vence en {dias} dias ({vence})"))
            else:
                out.append(_c("ok", f"certificado {emp.rut}", f"vigente hasta {vence}"))
            if cert.rut and cert.rut != emp.rut_envia:
                out.append(
                    _c("error", f"certificado {emp.rut}",
                       f"el RUT del titular es {cert.rut} y la empresa declara {emp.rut_envia}")
                )
        except Exception as exc:  # noqa: BLE001
            out.append(_c("error", f"certificado {emp.rut}", str(exc)))

        # ---------------------------------------------------------- CAF y folios
        cafs = list(session.scalars(select(Caf).where(Caf.empresa_id == emp.id, Caf.activo.is_(True))))
        if not cafs:
            out.append(_c("aviso", f"folios {emp.rut}", "sin CAF cargados"))
        for caf in cafs:
            if caf.ambiente != emp.ambiente:
                out.append(
                    _c("error", f"CAF {emp.rut} tipo {caf.tipo_dte}",
                       f"es de ambiente {caf.ambiente} y la empresa esta en {emp.ambiente}")
                )
            if caf_vencido(caf.fecha_autorizacion, hoy):
                out.append(
                    _c("error", f"CAF {emp.rut} tipo {caf.tipo_dte}",
                       f"vencido: autorizado el {caf.fecha_autorizacion} (el SII exige menos de 6 meses)")
                )
            elif caf.fecha_autorizacion + timedelta(days=150) < hoy:
                out.append(
                    _c("aviso", f"CAF {emp.rut} tipo {caf.tipo_dte}",
                       f"vence pronto: autorizado el {caf.fecha_autorizacion}")
                )

        filas = session.execute(
            select(Folio.tipo_dte, func.count())
            .where(
                Folio.empresa_id == emp.id,
                Folio.estado == EstadoFolio.DISPONIBLE.value,
            )
            .group_by(Folio.tipo_dte)
        ).all()
        for tipo, disponibles in filas:
            if disponibles <= settings.alerta_folios_minimos:
                out.append(
                    _c("aviso", f"folios {emp.rut} tipo {tipo}",
                       f"quedan {disponibles} folios disponibles: solicite CAF")
                )

        # ---------------------------------------------------------- RVD
        if rvd_pendiente_de_hoy(session, emp, hoy):
            out.append(
                _c("aviso", f"RVD {emp.rut}",
                   f"hay boletas del {hoy} y aun no se envio el Resumen de Ventas Diarias")
            )

    # -------------------------------------------------------------- cola
    cola = select(func.count()).select_from(Envio)
    if cliente_id:
        cola = cola.where(Envio.cliente_id == cliente_id)
    con_error = session.scalar(cola.where(Envio.estado == EstadoEnvio.ERROR.value))
    if con_error:
        out.append(_c("error", "cola de envios", f"{con_error} sobre(s) agotaron los reintentos"))

    cola_pend = select(func.count()).select_from(Envio)
    if cliente_id:
        cola_pend = cola_pend.where(Envio.cliente_id == cliente_id)
    pendientes = session.scalar(cola_pend.where(Envio.estado == EstadoEnvio.PENDIENTE.value))
    if pendientes:
        out.append(_c("aviso", "cola de envios", f"{pendientes} sobre(s) pendientes de envio"))

    out.extend(_avisos_de_cuota(session, cliente_id))

    webhooks_fallidos = _webhooks_fallidos(session, cliente_id)
    if webhooks_fallidos:
        out.append(
            _c("error", "webhooks",
               f"{webhooks_fallidos} aviso(s) al ERP no se pudieron entregar: revise la URL")
        )

    if any(e.ambiente == "produccion" for e in empresas) and not settings.envio_habilitado:
        out.append(
            _c("error", "configuracion",
               "hay empresas en produccion y SII_ENVIO_HABILITADO=false: nada se envia al SII")
        )
    return out


def _avisos_de_cuota(session: Session, cliente_id: str | None) -> list[dict]:
    """Avisa ANTES de que un cliente se quede sin poder facturar por cuota agotada."""
    q = select(Cliente).where(Cliente.activo.is_(True))
    if cliente_id:
        q = q.where(Cliente.id == cliente_id)
    avisos = []
    for cliente in session.scalars(q):
        pct = limites.porcentaje_consumido(session, cliente)
        if pct is None:
            continue
        datos = limites.consumo(session, cliente.id)
        tope = limites.cuota_documentos(cliente)
        if pct >= 100:
            avisos.append(
                _c("error", f"cuota {cliente.slug}",
                   f"agotada: {datos.documentos}/{tope} documentos en {datos.periodo}")
            )
        elif pct >= settings.aviso_cuota_pct:
            avisos.append(
                _c("aviso", f"cuota {cliente.slug}",
                   f"{pct}% consumido: {datos.documentos}/{tope} documentos en {datos.periodo}")
            )
    return avisos


def _webhooks_fallidos(session: Session, cliente_id: str | None) -> int:
    q = select(func.count()).select_from(Webhook).where(Webhook.estado == EstadoWebhook.FALLIDO.value)
    if cliente_id:
        q = q.where(Webhook.cliente_id == cliente_id)
    return int(session.scalar(q) or 0)
