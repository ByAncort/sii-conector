"""Clientes (inquilinos) del conector y sus claves de API.

El conector sirve a varios clientes del ERP a la vez. El aislamiento se apoya en tres reglas:

  1. La clave de API **identifica al cliente**. No hay forma de nombrar un cliente en el request:
     se deduce de la clave, asi que un cliente no puede pedir datos de otro ni equivocandose.
  2. Toda consulta de negocio filtra por `cliente_id` (ver api/deps.py y los servicios).
  3. Un recurso de otro cliente responde **404**, no 403: no se confirma ni se niega que exista.

De la clave se guarda solo el hash. Si se pierde, se emite otra; no hay forma de recuperarla.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import secrets as _secrets
from datetime import UTC, datetime
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import ConfiguracionInvalida, NoEncontrado, SolicitudInvalida
from ..models import ClaveApi, Cliente, Empresa
from ..secretos import cifrar

log = logging.getLogger(__name__)

PREFIJO = "sii"
LARGO_PREFIJO = 12
RE_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$")


# --------------------------------------------------------------------- claves
def hash_clave(clave: str) -> str:
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()


def generar_clave() -> tuple[str, str]:
    """Devuelve (clave_completa, prefijo). 256 bits de entropia."""
    cuerpo = _secrets.token_urlsafe(32)
    clave = f"{PREFIJO}_{cuerpo}"
    return clave, clave[:LARGO_PREFIJO]


def emitir_clave(session: Session, cliente: Cliente, nombre: str = "erp") -> tuple[ClaveApi, str]:
    """Crea una clave nueva para el cliente. La clave en claro se devuelve UNA sola vez."""
    for _ in range(5):
        clave, prefijo = generar_clave()
        if session.scalar(select(ClaveApi).where(ClaveApi.prefijo == prefijo)) is None:
            break
    else:  # pragma: no cover - colision de prefijo 5 veces seguidas
        raise ConfiguracionInvalida("No se pudo generar un prefijo de clave unico.")
    fila = ClaveApi(cliente_id=cliente.id, nombre=nombre, prefijo=prefijo, hash=hash_clave(clave))
    session.add(fila)
    session.flush()
    log.info("clave de API %s emitida para el cliente %s", prefijo, cliente.slug)
    return fila, clave


def cliente_por_clave(session: Session, clave: str) -> Cliente | None:
    """Resuelve la clave a su cliente. Comparacion en tiempo constante."""
    if not clave or len(clave) < LARGO_PREFIJO:
        return None
    fila = session.scalar(
        select(ClaveApi).where(ClaveApi.prefijo == clave[:LARGO_PREFIJO], ClaveApi.activa.is_(True))
    )
    if fila is None:
        return None
    if not _secrets.compare_digest(fila.hash, hash_clave(clave)):
        return None
    cliente = session.get(Cliente, fila.cliente_id)
    if cliente is None or not cliente.activo:
        return None
    # Solo se actualiza una vez por minuto: no hace falta un UPDATE por request.
    ahora = datetime.now(UTC)
    if fila.ultimo_uso is None or (ahora - fila.ultimo_uso.replace(tzinfo=UTC)).total_seconds() > 60:
        fila.ultimo_uso = ahora
        session.flush()
    return cliente


def revocar_clave(session: Session, cliente: Cliente, prefijo: str) -> ClaveApi:
    fila = session.scalar(
        select(ClaveApi).where(ClaveApi.cliente_id == cliente.id, ClaveApi.prefijo == prefijo)
    )
    if fila is None:
        raise NoEncontrado(f"El cliente {cliente.slug} no tiene una clave con prefijo {prefijo}")
    fila.activa = False
    session.flush()
    log.info("clave %s revocada (cliente %s)", prefijo, cliente.slug)
    return fila


# --------------------------------------------------------------------- clientes
def crear_cliente(session: Session, slug: str, nombre: str) -> tuple[Cliente, str]:
    """Alta de un inquilino. Devuelve el cliente y su primera clave de API en claro."""
    slug = slug.strip().lower()
    if not RE_SLUG.match(slug):
        raise SolicitudInvalida(
            "El slug debe tener entre 3 y 40 caracteres: minusculas, numeros y guiones."
        )
    if session.scalar(select(Cliente).where(Cliente.slug == slug)):
        raise ConfiguracionInvalida(f"Ya existe un cliente con el slug {slug!r}.")
    cliente = Cliente(slug=slug, nombre=nombre.strip())
    session.add(cliente)
    session.flush()
    _, clave = emitir_clave(session, cliente, nombre="erp")
    log.info("cliente %s creado", slug)
    return cliente, clave


def obtener_cliente(session: Session, slug: str) -> Cliente:
    cliente = session.scalar(select(Cliente).where(Cliente.slug == slug.strip().lower()))
    if cliente is None:
        raise NoEncontrado(f"No existe el cliente {slug!r}")
    return cliente


def limites_de(cliente: Cliente) -> dict:
    """Plan del cliente mas los valores del despliegue que se usan cuando trae 0."""
    return {
        "limite_api_minuto": cliente.limite_api_minuto,
        "limite_emision_minuto": cliente.limite_emision_minuto,
        "cuota_documentos_mes": cliente.cuota_documentos_mes,
        "cuota_empresas": cliente.cuota_empresas,
        "por_defecto": {
            "limite_api_minuto": settings.limite_api_minuto,
            "limite_emision_minuto": settings.limite_emision_minuto,
            "cuota_documentos_mes": settings.cuota_documentos_mes,
            "cuota_empresas": settings.cuota_empresas,
        },
    }


def fijar_limites(session: Session, cliente: Cliente, cambios: dict) -> Cliente:
    """Cambia el plan. Toma efecto en el siguiente request (las cubetas se reajustan solas)."""
    for campo in ("limite_api_minuto", "limite_emision_minuto", "cuota_documentos_mes",
                  "cuota_empresas"):
        valor = cambios.get(campo)
        if valor is not None:
            setattr(cliente, campo, int(valor))
    session.flush()
    log.info("limites de %s: %s", cliente.slug, limites_de(cliente))
    return cliente


def resumen(session: Session, cliente: Cliente) -> dict:
    empresas = session.scalars(select(Empresa).where(Empresa.cliente_id == cliente.id)).all()
    return {
        "slug": cliente.slug,
        "nombre": cliente.nombre,
        "activo": cliente.activo,
        "empresas": [{"rut": e.rut, "razon_social": e.razon_social, "ambiente": e.ambiente} for e in empresas],
        "webhook_url": cliente.webhook_url,
        "webhook_eventos": [e for e in cliente.webhook_eventos.split(",") if e] or ["(todos)"],
        "claves_activas": session.scalar(
            select(func.count())
            .select_from(ClaveApi)
            .where(ClaveApi.cliente_id == cliente.id, ClaveApi.activa.is_(True))
        ),
        "limites": limites_de(cliente),
    }


# --------------------------------------------------------------------- webhook
def validar_url_webhook(url: str) -> str:
    """Rechaza URLs que apunten a la propia red del conector (SSRF).

    El cliente define esta URL y el worker la llama desde dentro de la infraestructura: sin este
    control, un cliente podria hacer que el conector consulte servicios internos por el.
    """
    partes = urlparse(url)
    if partes.scheme not in {"http", "https"}:
        raise SolicitudInvalida("La URL del webhook debe ser http o https.")
    host = partes.hostname or ""
    if not host:
        raise SolicitudInvalida("La URL del webhook no tiene host.")
    if settings.es_produccion and partes.scheme != "https":
        raise SolicitudInvalida("En produccion el webhook debe ser https.")

    local = host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
        local = True
    if local and settings.es_produccion:
        raise SolicitudInvalida(
            "La URL del webhook apunta a una direccion interna o local: no se permite en produccion."
        )
    return url


def configurar_webhook(
    session: Session, cliente: Cliente, url: str | None, eventos: list[str] | None = None
) -> tuple[Cliente, str | None]:
    """Define (o borra) el webhook del cliente. Devuelve el secreto HMAC en claro si es nuevo."""
    if url is None:
        cliente.webhook_url = None
        cliente.webhook_secreto = None
        cliente.webhook_eventos = ""
        session.flush()
        return cliente, None

    cliente.webhook_url = validar_url_webhook(url)
    cliente.webhook_eventos = ",".join(sorted({e.strip() for e in (eventos or []) if e.strip()}))
    secreto = _secrets.token_urlsafe(32)
    cliente.webhook_secreto = cifrar(secreto)
    session.flush()
    log.info("webhook de %s configurado: %s", cliente.slug, cliente.webhook_url)
    return cliente, secreto
