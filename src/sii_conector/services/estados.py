"""Seguimiento de estados en el SII.

Canal dte    : QueryEstUp.getEstUp(TRACKID)  -> estado del SOBRE
               QueryEstDte / QueryEstDteAv   -> estado de un DOCUMENTO puntual
Canal boleta : GET /boleta.electronica.envio/{rut}-{dv}-{trackid}

Honestidad sobre el alcance: `QueryEstUp` informa el estado del **sobre**. Un `EPR` (envio
procesado) con rechazados > 0 no dice cuales documentos fallaron; eso llega por el correo de
diagnostico del SII o se consulta documento por documento con QueryEstDte. Por eso:
  - sobre EPR sin rechazados ni reparos -> sus DTE pasan a ACEPTADO
  - sobre EPR con TODOS rechazados      -> sus DTE pasan a RECHAZADO (no hay ambiguedad)
  - otro EPR con rechazados/reparos     -> el sobre queda en REPARO y sus DTE siguen en ENVIADO
    con una glosa que pide revisar el detalle. Nunca se marca ACEPTADO lo que el SII no confirmo.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from sii_toolkit import envio as envio_sii

from ..config import settings
from ..errors import ErrorSii, NoEncontrado
from ..models import (
    Canal,
    Dte,
    Empresa,
    Envio,
    EstadoDte,
    EstadoEnvio,
    Evento,
    EventoSii,
)
from . import limites, sobres, webhooks
from .tokens import ambiente_de, invalidar, obtener_token

log = logging.getLogger(__name__)

# Estados del SII para un envio (manual de consulta de estado de envio)
EN_PROCESO = {"REC", "SOK", "CRT", "FOK", "PDR", "PRD"}
ACEPTADOS = {"EPR", "LOK", "DOK"}
CON_REPARO = {"RPR", "RLV"}
RECHAZADOS = {"RSC", "RFR", "RCT", "RCH", "RCO", "RPT", "VOF"}
# Codigos numericos: no son un estado del envio sino el SII negandose a informarlo.
TOKEN_VENCIDO = {"001", "002", "003"}
SIN_PERMISO = "106"


def _es_error_de_consulta(estado: str) -> bool:
    return estado.lstrip("-").isdigit()


def _motivo_sin_estado(emp: Empresa, estado: str, glosa: str) -> str:
    motivo = f"El SII recibió el envío pero no informa su estado ({estado}: {glosa or 'sin detalle'}). "
    if estado == SIN_PERMISO:
        return motivo + (
            f"El firmante {emp.rut_envia} debe estar autorizado en el SII ({emp.ambiente}) para la "
            f"empresa {emp.rut}."
        )
    return motivo + "Se seguirá consultando."


def _int(valor: object) -> int:
    try:
        return int(str(valor).strip())
    except (TypeError, ValueError):
        return 0


def consultar_envio(session: Session, sobre: Envio) -> Envio:
    """Consulta el estado de un sobre y propaga el resultado a sus documentos."""
    emp = session.get(Empresa, sobre.empresa_id)
    if emp is None:  # pragma: no cover
        raise NoEncontrado(f"El envio {sobre.id} apunta a una empresa inexistente")
    if not settings.envio_habilitado:
        raise ErrorSii("SII_ENVIO_HABILITADO=false: no se consultan estados reales al SII.")
    if not sobre.track_id:
        raise ErrorSii(f"El envio {sobre.id} no tiene TRACKID: todavia no fue aceptado por el SII.")

    amb = ambiente_de(emp)
    try:
        token = obtener_token(session, emp, sobre.canal)
        if sobre.canal == Canal.BOLETA.value:
            datos = envio_sii.estado_envio_boletas(amb, token, emp.rut, int(sobre.track_id))
            estado = str(datos.get("estado") or "").strip().upper()
            glosa = str(datos.get("descripcion") or datos.get("glosa") or "")
            estadistica = datos.get("estadisticas") or datos.get("estadistica") or {}
            if isinstance(estadistica, list):
                estadistica = estadistica[0] if estadistica else {}
            aceptados = _int(estadistica.get("aceptados") if isinstance(estadistica, dict) else 0)
            rechazados = _int(estadistica.get("rechazados") if isinstance(estadistica, dict) else 0)
            reparos = _int(estadistica.get("reparos") if isinstance(estadistica, dict) else 0)
            fuente = "api_boleta"
        else:
            datos = envio_sii.estado_envio(amb, token, emp.rut, sobre.track_id)
            estado = str(datos.get("ESTADO") or "").strip().upper()
            glosa = str(datos.get("GLOSA_ESTADO") or datos.get("GLOSA") or "")
            aceptados = _int(datos.get("ACEPTADOS"))
            rechazados = _int(datos.get("RECHAZADOS"))
            reparos = _int(datos.get("REPAROS"))
            fuente = "QueryEstUp"
    except ErrorSii:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ErrorSii(f"No se pudo consultar el estado del envio {sobre.track_id}: {exc}") from exc

    detalle = {k: v for k, v in datos.items() if k != "raw"} if isinstance(datos, dict) else {"respuesta": str(datos)}
    sobre.estado_sii = estado or None
    sobre.glosa_sii = glosa or None
    sobre.respuestas = {**(sobre.respuestas or {}), f"estado_{datetime.now(UTC):%Y%m%d%H%M%S}": detalle}
    session.add(
        EventoSii(cliente_id=sobre.cliente_id, envio_id=sobre.id, fuente=fuente, estado=estado,
                  glosa=glosa[:4000], detalle=detalle)
    )

    # Una guia anulada despues del envio sigue anulada aunque el SII acepte el sobre: su anulacion
    # se declara en el Libro de Guias, no cambia lo que el SII recibio.
    documentos = [d for d in session.scalars(select(Dte).where(Dte.envio_id == sobre.id))
                  if d.estado != EstadoDte.ANULADO.value]

    aviso: str | None = None
    if estado in ACEPTADOS and not rechazados and not reparos:
        sobre.estado = EstadoEnvio.PROCESADO.value
        for d in documentos:
            d.estado = EstadoDte.ACEPTADO.value
            d.estado_sii = estado
            d.glosa_sii = glosa
        aviso = Evento.DTE_ACEPTADO.value
    elif estado in ACEPTADOS and rechazados >= sobre.nro_documentos and not aceptados and not reparos:
        # Todos rechazados: no hay que adivinar cual. Quedaban ENVIADO para siempre, sin salida.
        sobre.estado = EstadoEnvio.RECHAZADO.value
        for d in documentos:
            d.estado = EstadoDte.RECHAZADO.value
            d.estado_sii = estado
            d.glosa_sii = (
                "El SII rechazo el documento. El motivo exacto llega en el correo de diagnostico del "
                "SII. Corregida la causa, puede reenviarlo con el mismo folio."
            )
        aviso = Evento.DTE_RECHAZADO.value
        limites.contar_rechazo_sii(session, sobre.cliente_id, len(documentos))
    elif estado in ACEPTADOS:
        sobre.estado = EstadoEnvio.REPARO.value
        for d in documentos:
            d.estado_sii = estado
            d.glosa_sii = (
                f"Sobre procesado: {aceptados} aceptado(s), {rechazados} rechazado(s), "
                f"{reparos} reparo(s). Revise el correo de diagnostico del SII o consulte "
                "QueryEstDte folio por folio."
            )
        aviso = Evento.DTE_REPARO.value
    elif estado in CON_REPARO:
        sobre.estado = EstadoEnvio.REPARO.value
        for d in documentos:
            d.estado = EstadoDte.REPARO.value
            d.estado_sii = estado
            d.glosa_sii = glosa
        aviso = Evento.DTE_REPARO.value
    elif estado in RECHAZADOS:
        sobre.estado = EstadoEnvio.RECHAZADO.value
        for d in documentos:
            d.estado = EstadoDte.RECHAZADO.value
            d.estado_sii = estado
            d.glosa_sii = (
                f"{glosa} | Corregida la causa, puede reenviarlo con el mismo folio."
            )
        aviso = Evento.DTE_RECHAZADO.value
        limites.contar_rechazo_sii(session, sobre.cliente_id, len(documentos))
    else:
        # En proceso (REC/SOK/CRT/FOK/PDR) o estado no catalogado: se reconsulta con backoff.
        sobre.proximo_intento = datetime.now(UTC) + timedelta(seconds=settings.intervalo_estados)
        if estado in TOKEN_VENCIDO:
            invalidar(session, emp, sobre.canal)
        elif _es_error_de_consulta(estado):
            # Sin esto el documento quedaba ENVIADO para siempre y el error solo se veia en la BD.
            sobres.anotar(session, documentos, _motivo_sin_estado(emp, estado, glosa), sobre.track_id)
        elif estado in EN_PROCESO and any(d.glosa_sii for d in documentos):
            for d in documentos:
                d.glosa_sii = None
            aviso = Evento.DTE_ENVIADO.value

    session.flush()
    if aviso:
        webhooks.avisar_documentos(session, documentos, aviso, sobre.track_id)
    log.info("envio %s TRACKID=%s estado=%s -> %s", sobre.id, sobre.track_id, estado, sobre.estado)
    return sobre


def consultar_pendientes(session: Session, cliente_id: str | None = None) -> dict:
    """Job periodico: reconsulta todos los sobres enviados que aun no tienen estado final."""
    ahora = datetime.now(UTC)
    resultado = {"consultados": 0, "finalizados": 0, "errores": []}
    q = select(Envio).where(
        Envio.estado == EstadoEnvio.ENVIADO.value,
        Envio.track_id.is_not(None),
    )
    if cliente_id:
        q = q.where(Envio.cliente_id == cliente_id)
    sobres = session.scalars(q)
    for sobre in sobres:
        if sobre.proximo_intento and sobre.proximo_intento.replace(tzinfo=UTC) > ahora:
            continue
        try:
            consultar_envio(session, sobre)
            resultado["consultados"] += 1
            if sobre.estado != EstadoEnvio.ENVIADO.value:
                resultado["finalizados"] += 1
        except ErrorSii as exc:
            resultado["errores"].append(f"{sobre.id}: {exc.mensaje}")
            sobre.proximo_intento = ahora + timedelta(seconds=settings.intervalo_estados * 2)
            session.flush()
    return resultado


def consultar_estado_documento(
    session: Session,
    emp: Empresa,
    *,
    tipo_dte: int,
    folio: int,
    rut_receptor: str,
    monto_total: int,
    fecha_emision: str,
    avanzada: bool = False,
) -> dict:
    """QueryEstDte / QueryEstDteAv: verifica un documento puntual tal como lo ve el SII."""
    if not settings.envio_habilitado:
        raise ErrorSii("SII_ENVIO_HABILITADO=false: no se consultan estados reales al SII.")
    amb = ambiente_de(emp)
    token = obtener_token(session, emp, Canal.DTE.value)
    try:
        if avanzada:
            fila = session.scalar(
                select(Dte).where(Dte.empresa_id == emp.id, Dte.tipo_dte == tipo_dte, Dte.folio == folio)
            )
            if fila is None or not fila.firma_b64:
                raise ErrorSii(
                    "La consulta avanzada necesita la firma del DTE y ese folio no esta en el conector."
                )
            return envio_sii.estado_dte_avanzado(
                amb, token, emp.rut, rut_receptor, tipo_dte, folio, fecha_emision, monto_total, fila.firma_b64
            )
        return envio_sii.estado_dte(
            amb, token, emp.rut_envia, emp.rut, rut_receptor, tipo_dte, folio, fecha_emision, monto_total
        )
    except ErrorSii:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ErrorSii(f"No se pudo consultar el estado del documento: {exc}") from exc


def reenviar_correo_diagnostico(session: Session, emp: Empresa, track_id: str) -> dict:
    """wsDTECorreo: pide al SII que reenvie el correo con el detalle de un TRACKID."""
    if not settings.envio_habilitado:
        raise ErrorSii("SII_ENVIO_HABILITADO=false: no se contacta al SII.")
    token = obtener_token(session, emp, Canal.DTE.value)
    try:
        return envio_sii.reenviar_correo(ambiente_de(emp), token, emp.rut, track_id)
    except Exception as exc:  # noqa: BLE001
        raise ErrorSii(f"No se pudo pedir el reenvio del correo: {exc}") from exc
