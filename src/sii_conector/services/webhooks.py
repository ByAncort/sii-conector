"""Avisos al ERP (webhooks) con cola durable, firma HMAC y reintentos.

Por que push y no polling: con varios clientes, que cada ERP pregunte "¿ya me aceptaron el folio
1234?" multiplica requests inutiles, y el estado real del SII tarda minutos. El conector avisa.

Garantias y limites, explicitos:
  * **Al menos una vez.** Un aviso puede repetirse (p. ej. si el ERP respondio 200 pero se corto
    la conexion). El `id` del aviso es estable: use ese id para no procesar dos veces.
  * **Orden no garantizado.** Cada aviso trae el estado completo del documento, asi que el ERP
    puede quedarse con el ultimo y no necesita reconstruir una secuencia.
  * **Firma.** Cabecera `X-SII-Firma: sha256=<hex>` = HMAC-SHA256 del cuerpo con el secreto del
    cliente. El ERP debe verificarla antes de confiar en el contenido.
  * El cuerpo nunca lleva el XML ni material sensible: solo identificadores y estado. El XML se
    descarga autenticado desde `/v1/dte/{id}/xml`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Cliente, Dte, EstadoWebhook, Webhook, nuevo_id
from ..secretos import descifrar

log = logging.getLogger(__name__)


def firmar(secreto: str, cuerpo: bytes) -> str:
    return "sha256=" + hmac.new(secreto.encode("utf-8"), cuerpo, hashlib.sha256).hexdigest()


def _backoff(intentos: int) -> datetime:
    """15s, 30s, 1m, 2m, 4m, 8m... con techo de 1 hora."""
    return datetime.now(UTC) + timedelta(seconds=min(15 * (2 ** max(intentos - 1, 0)), 3600))


# --------------------------------------------------------------------- encolar
def encolar(session: Session, cliente_id: str, evento: str, payload: dict) -> Webhook | None:
    """Agrega un aviso a la cola si el cliente tiene webhook y esta suscrito al evento."""
    cliente = session.get(Cliente, cliente_id)
    if cliente is None or not cliente.escucha(evento):
        return None
    fila = Webhook(
        id=nuevo_id(),
        cliente_id=cliente_id,
        evento=evento,
        url=cliente.webhook_url or "",
        payload=payload,
        estado=EstadoWebhook.PENDIENTE.value,
        proximo_intento=datetime.now(UTC),
    )
    session.add(fila)
    session.flush()
    return fila


def payload_dte(dte: Dte, evento: str, track_id: str | None = None) -> dict:
    """Cuerpo estandar de los eventos de documento: lo que el ERP necesita para actualizar su fila."""
    return {
        "evento": evento,
        "dte_id": dte.id,
        "tipo_dte": dte.tipo_dte,
        "folio": dte.folio,
        "fecha_emision": dte.fecha_emision.isoformat(),
        "empresa_rut": dte.empresa.rut if dte.empresa is not None else None,
        "receptor_rut": dte.rut_receptor,
        "monto_total": dte.mnt_total,
        "estado": dte.estado,
        "estado_sii": dte.estado_sii,
        "glosa_sii": dte.glosa_sii,
        "track_id": track_id,
        "idempotency_key": dte.idempotency_key,
        "referencia_externa": dte.referencia_externa,
        "hash_documento": dte.hash_documento,
        "enlace_xml": f"/v1/dte/{dte.id}/xml",
    }


def avisar_documentos(session: Session, documentos: list[Dte], evento: str,
                      track_id: str | None = None) -> int:
    """Encola un aviso por documento. Devuelve cuantos quedaron encolados."""
    encolados = 0
    for dte in documentos:
        if encolar(session, dte.cliente_id, evento, payload_dte(dte, evento, track_id)) is not None:
            encolados += 1
    return encolados


# --------------------------------------------------------------------- entregar
def entregar(session: Session, fila: Webhook) -> Webhook:
    cliente = session.get(Cliente, fila.cliente_id)
    if cliente is None or not cliente.webhook_url or not cliente.webhook_secreto:
        fila.estado = EstadoWebhook.FALLIDO.value
        fila.respuesta = "el cliente ya no tiene webhook configurado"
        session.flush()
        return fila

    fila.intentos += 1
    cuerpo = json.dumps(
        {"id": fila.id, "creado": fila.created_at.isoformat() if fila.created_at else None, **fila.payload},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    secreto = descifrar(cliente.webhook_secreto).decode("utf-8")
    cabeceras = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "sii-conector/webhook",
        "X-SII-Evento": fila.evento,
        "X-SII-Entrega": fila.id,
        "X-SII-Intento": str(fila.intentos),
        "X-SII-Firma": firmar(secreto, cuerpo),
    }
    try:
        r = requests.post(
            cliente.webhook_url, data=cuerpo, headers=cabeceras, timeout=settings.webhook_timeout
        )
        exito = 200 <= r.status_code < 300
        fila.respuesta = f"HTTP {r.status_code}: {r.text[:300]}"
    except requests.RequestException as exc:
        exito = False
        fila.respuesta = f"{type(exc).__name__}: {exc}"[:300]

    if exito:
        fila.estado = EstadoWebhook.ENTREGADO.value
        fila.proximo_intento = None
    elif fila.intentos >= settings.webhook_reintentos_max:
        fila.estado = EstadoWebhook.FALLIDO.value
        fila.proximo_intento = None
        log.error(
            "webhook %s (%s) de %s agoto reintentos: %s",
            fila.id, fila.evento, cliente.slug, fila.respuesta,
        )
    else:
        fila.proximo_intento = _backoff(fila.intentos)
    session.flush()
    return fila


def entregar_pendientes(session: Session, limite: int = 100) -> dict:
    """Job del worker: entrega los avisos vencidos, repartidos entre clientes."""
    ahora = datetime.now(UTC)
    pendientes = list(
        session.scalars(
            select(Webhook)
            .where(Webhook.estado == EstadoWebhook.PENDIENTE.value)
            .order_by(Webhook.proximo_intento)
            .limit(limite)
        )
    )
    resultado = {"entregados": 0, "reintentos": 0, "fallidos": 0}
    for fila in pendientes:
        if fila.proximo_intento and fila.proximo_intento.replace(tzinfo=UTC) > ahora:
            continue
        entregar(session, fila)
        if fila.estado == EstadoWebhook.ENTREGADO.value:
            resultado["entregados"] += 1
        elif fila.estado == EstadoWebhook.FALLIDO.value:
            resultado["fallidos"] += 1
        else:
            resultado["reintentos"] += 1
    return resultado
