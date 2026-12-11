"""Modelo de datos del conector.

Principio rector: **el XML firmado es la fuente de verdad**. Se persisten los bytes exactos
enviados al SII, su hash, el TRACKID y todas las respuestas. Un DTE ya enviado nunca se regenera.

Multi-cliente: el conector sirve a varios clientes del ERP a la vez, cada uno con sus empresas,
certificados, CAF y folios. Todas las tablas de negocio llevan `cliente_id` y **ninguna consulta
de la API se hace sin filtrar por el cliente autenticado** (ver api/deps.py).

Tablas:
    cliente      inquilino: un cliente del ERP (puede tener varias empresas/RUT)
    clave_api    claves de API del cliente (se guarda solo el hash)
    webhook      cola de avisos al ERP: dte.aceptado, dte.rechazado, ...
    empresa      emisor configurado (resolucion, certificado, casilla de intercambio)
    caf          CAF cifrado + rango de folios autorizado
    folio        un registro por folio (disponible/reservado/emitido/anulado)
    dte          documento emitido: XML firmado, TED, totales, estado SII y comercial
    envio        sobre subido al SII: XML, hash, TRACKID, reintentos, respuestas
    evento_sii   bitacora: upload, QueryEstUp, correo, API de boletas
    token_sii    cache de tokens por (ambiente, canal, RUT firmante)
    job_run      ultima ejecucion de cada job del worker (scheduler sin dependencias)
"""
from __future__ import annotations

import enum
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON


def ahora() -> datetime:
    return datetime.now(UTC)


def nuevo_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}


# --------------------------------------------------------------------- enums
class EstadoFolio(enum.StrEnum):
    DISPONIBLE = "disponible"
    RESERVADO = "reservado"
    EMITIDO = "emitido"
    ANULADO = "anulado"


class EstadoDte(enum.StrEnum):
    GENERADO = "GENERADO"      # timbrado y firmado, aun no encolado
    ENCOLADO = "ENCOLADO"      # esperando sobre
    ENVIADO = "ENVIADO"        # dentro de un sobre con TRACKID
    ACEPTADO = "ACEPTADO"      # el SII lo acepto (EPR sin reparos / DOK)
    REPARO = "REPARO"          # aceptado con reparos (RPR / RLV)
    RECHAZADO = "RECHAZADO"    # rechazado: se puede refirmar y reenviar con el mismo folio
    ANULADO = "ANULADO"        # anulado por nota de credito


class EstadoEnvio(enum.StrEnum):
    PENDIENTE = "PENDIENTE"
    SIMULADO = "SIMULADO"      # armado y validado, no enviado (SII_ENVIO_HABILITADO=false)
    ENVIADO = "ENVIADO"
    PROCESADO = "PROCESADO"    # EPR / LOK / DOK
    REPARO = "REPARO"
    RECHAZADO = "RECHAZADO"
    ERROR = "ERROR"            # agotados los reintentos
    ANULADO = "ANULADO"        # no se envio: se anulo uno de sus documentos y el resto se reagrupa


ESTADOS_ENVIO_FINALES = {
    EstadoEnvio.PROCESADO.value,
    EstadoEnvio.REPARO.value,
    EstadoEnvio.RECHAZADO.value,
    EstadoEnvio.ERROR.value,
    EstadoEnvio.SIMULADO.value,
    EstadoEnvio.ANULADO.value,
}


class Canal(enum.StrEnum):
    DTE = "dte"            # SOAP + DTEUpload (maullin/palena)
    BOLETA = "boleta"      # API REST (apicert+pangal / api+rahue)


class EstadoWebhook(enum.StrEnum):
    PENDIENTE = "PENDIENTE"
    ENTREGADO = "ENTREGADO"
    FALLIDO = "FALLIDO"       # agotados los reintentos


class Evento(enum.StrEnum):
    """Eventos que el conector avisa al ERP."""

    DTE_EMITIDO = "dte.emitido"
    DTE_ENVIADO = "dte.enviado"
    DTE_ACEPTADO = "dte.aceptado"
    DTE_REPARO = "dte.reparo"
    DTE_RECHAZADO = "dte.rechazado"
    ENVIO_ERROR = "envio.error"


# --------------------------------------------------------------------- tablas
class Cliente(Base):
    """Un cliente del ERP. Es la unidad de aislamiento: todo cuelga de aqui."""

    __tablename__ = "cliente"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    slug: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    nombre: Mapped[str] = mapped_column(String(120))
    activo: Mapped[bool] = mapped_column(Boolean, default=True)

    # Aviso al ERP cuando cambia el estado de un documento.
    webhook_url: Mapped[str | None] = mapped_column(String(400), nullable=True)
    webhook_secreto: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # cifrado
    webhook_eventos: Mapped[str] = mapped_column(String(300), default="")  # vacio = todos

    # Limites del plan. 0 = sin limite (clientes internos o de confianza).
    # Ritmo: cubeta de tokens en memoria, por proceso de API (ver services/limites.py).
    limite_api_minuto: Mapped[int] = mapped_column(Integer, default=0)
    limite_emision_minuto: Mapped[int] = mapped_column(Integer, default=0)
    # Volumen: contadores exactos en la BD, por periodo AAAA-MM (hora de Chile).
    cuota_documentos_mes: Mapped[int] = mapped_column(Integer, default=0)
    cuota_empresas: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    empresas: Mapped[list[Empresa]] = relationship(back_populates="cliente", cascade="all, delete-orphan")
    claves: Mapped[list[ClaveApi]] = relationship(back_populates="cliente", cascade="all, delete-orphan")

    def escucha(self, evento: str) -> bool:
        if not self.webhook_url:
            return False
        suscritos = {e.strip() for e in self.webhook_eventos.split(",") if e.strip()}
        return not suscritos or evento in suscritos


class ClaveApi(Base):
    """Clave de API de un cliente. Se guarda el hash, nunca la clave.

    La clave se genera con 256 bits de entropia, asi que un sha256 sin salt es suficiente (no es
    una contrasena memorizable: no hay diccionario que atacar). El prefijo se guarda en claro para
    poder identificar y rotar una clave sin conocerla.
    """

    __tablename__ = "clave_api"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="CASCADE"), index=True)
    nombre: Mapped[str] = mapped_column(String(80), default="erp")
    prefijo: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    hash: Mapped[str] = mapped_column(String(64), index=True)
    activa: Mapped[bool] = mapped_column(Boolean, default=True)
    ultimo_uso: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    cliente: Mapped[Cliente] = relationship(back_populates="claves")


class Webhook(Base):
    """Cola de avisos al ERP: durable, con reintentos y firma HMAC."""

    __tablename__ = "webhook"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="CASCADE"), index=True)
    evento: Mapped[str] = mapped_column(String(30), index=True)
    url: Mapped[str] = mapped_column(String(400))
    payload: Mapped[dict] = mapped_column(JSON)
    estado: Mapped[str] = mapped_column(String(12), default=EstadoWebhook.PENDIENTE.value, index=True)
    intentos: Mapped[int] = mapped_column(Integer, default=0)
    proximo_intento: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    respuesta: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Consumo(Base):
    """Consumo de un cliente en un periodo (AAAA-MM). Un registro por cliente y mes.

    Se incrementa en la MISMA transaccion que crea el documento: si la emision falla, el contador
    tambien se deshace. Por eso es exacto y sirve para facturar, no solo para estimar.
    """

    __tablename__ = "consumo"
    __table_args__ = (UniqueConstraint("cliente_id", "periodo", name="uq_consumo_periodo"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="CASCADE"), index=True)
    periodo: Mapped[str] = mapped_column(String(7), index=True)      # AAAA-MM en hora de Chile
    documentos: Mapped[int] = mapped_column(Integer, default=0)
    documentos_rechazados: Mapped[int] = mapped_column(Integer, default=0)   # rechazados por el SII
    sobres: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Empresa(Base):
    __tablename__ = "empresa"
    __table_args__ = (UniqueConstraint("cliente_id", "rut", name="uq_empresa_cliente_rut"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="CASCADE"), index=True)
    # El RUT es unico DENTRO del cliente: el ERP siempre habla de sus propias empresas.
    rut: Mapped[str] = mapped_column(String(12), index=True)

    # Ambiente POR EMPRESA: mientras un cliente certifica en maullin, otro ya factura en palena.
    # Sin esto haria falta un despliegue por ambiente y no se podria incorporar clientes nuevos.
    ambiente: Mapped[str] = mapped_column(String(15), default="certificacion", index=True)
    razon_social: Mapped[str] = mapped_column(String(100))
    giro: Mapped[str] = mapped_column(String(80))
    acteco: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dir_origen: Mapped[str] = mapped_column(String(70))
    cmna_origen: Mapped[str] = mapped_column(String(20))
    ciudad_origen: Mapped[str | None] = mapped_column(String(20), nullable=True)
    correo: Mapped[str | None] = mapped_column(String(80), nullable=True)
    telefono: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Resolucion que autoriza a emitir documentos electronicos (va en la Caratula del sobre)
    fch_resol: Mapped[date] = mapped_column(Date)
    nro_resol: Mapped[int] = mapped_column(Integer, default=0)

    # Firmante autorizado: certificado digital de persona natural.
    # El .pfx puede venir por API (se guarda cifrado en `certificado_pfx`, lo habitual en SaaS)
    # o quedar como archivo en el servidor (`certificado_path`, para montarlo como secret).
    rut_envia: Mapped[str] = mapped_column(String(12))
    certificado_path: Mapped[str | None] = mapped_column(String(300), nullable=True)
    certificado_pfx: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)   # cifrado
    certificado_password: Mapped[bytes] = mapped_column(LargeBinary)                    # cifrada
    certificado_vence: Mapped[date | None] = mapped_column(Date, nullable=True)

    activo: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    cliente: Mapped[Cliente] = relationship(back_populates="empresas")
    cafs: Mapped[list[Caf]] = relationship(back_populates="empresa", cascade="all, delete-orphan")


class Caf(Base):
    __tablename__ = "caf"
    __table_args__ = (UniqueConstraint("empresa_id", "tipo_dte", "folio_desde", name="uq_caf_rango"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[str] = mapped_column(ForeignKey("empresa.id", ondelete="CASCADE"), index=True)
    tipo_dte: Mapped[int] = mapped_column(Integer, index=True)
    folio_desde: Mapped[int] = mapped_column(BigInteger)
    folio_hasta: Mapped[int] = mapped_column(BigInteger)
    fecha_autorizacion: Mapped[date] = mapped_column(Date)
    idk: Mapped[int] = mapped_column(Integer)
    ambiente: Mapped[str] = mapped_column(String(15))
    xml_cifrado: Mapped[bytes] = mapped_column(LargeBinary)            # AUTORIZACION completa (Fernet)
    activo: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    empresa: Mapped[Empresa] = relationship(back_populates="cafs")


class Folio(Base):
    """Un registro por folio autorizado: permite reserva atomica y cuadratura exacta."""

    __tablename__ = "folio"
    __table_args__ = (UniqueConstraint("empresa_id", "tipo_dte", "folio", name="uq_folio"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cliente_id: Mapped[str] = mapped_column(String(32), index=True)
    empresa_id: Mapped[str] = mapped_column(ForeignKey("empresa.id", ondelete="CASCADE"), index=True)
    caf_id: Mapped[str] = mapped_column(ForeignKey("caf.id", ondelete="CASCADE"), index=True)
    tipo_dte: Mapped[int] = mapped_column(Integer, index=True)
    folio: Mapped[int] = mapped_column(BigInteger)
    estado: Mapped[str] = mapped_column(String(12), default=EstadoFolio.DISPONIBLE.value, index=True)
    dte_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reservado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Dte(Base):
    __tablename__ = "dte"
    __table_args__ = (
        UniqueConstraint("empresa_id", "idempotency_key", name="uq_dte_idempotencia"),
        UniqueConstraint("empresa_id", "tipo_dte", "folio", name="uq_dte_folio"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="RESTRICT"), index=True)
    empresa_id: Mapped[str] = mapped_column(ForeignKey("empresa.id", ondelete="RESTRICT"), index=True)
    canal: Mapped[str] = mapped_column(String(10), default=Canal.DTE.value, index=True)
    tipo_dte: Mapped[int] = mapped_column(Integer, index=True)
    folio: Mapped[int] = mapped_column(BigInteger)
    fecha_emision: Mapped[date] = mapped_column(Date, index=True)

    rut_receptor: Mapped[str] = mapped_column(String(12), index=True)
    razon_social_receptor: Mapped[str | None] = mapped_column(String(100), nullable=True)
    mnt_neto: Mapped[int] = mapped_column(BigInteger, default=0)
    mnt_exe: Mapped[int] = mapped_column(BigInteger, default=0)
    iva: Mapped[int] = mapped_column(BigInteger, default=0)
    mnt_total: Mapped[int] = mapped_column(BigInteger, default=0)

    xml: Mapped[bytes] = mapped_column(LargeBinary)                      # <DTE> firmado, ISO-8859-1
    hash_documento: Mapped[str] = mapped_column(String(64), index=True)  # sha256 del XML del DTE
    ted: Mapped[str] = mapped_column(Text)                               # <TED> para el PDF417
    firma_b64: Mapped[str | None] = mapped_column(Text, nullable=True)   # SignatureValue (QueryEstDteAv)

    estado: Mapped[str] = mapped_column(String(12), default=EstadoDte.GENERADO.value, index=True)
    estado_sii: Mapped[str | None] = mapped_column(String(10), nullable=True)
    glosa_sii: Mapped[str | None] = mapped_column(Text, nullable=True)
    estado_comercial: Mapped[str | None] = mapped_column(String(20), nullable=True)

    envio_id: Mapped[str | None] = mapped_column(ForeignKey("envio.id"), nullable=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    referencia_externa: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # selectin y no joined: el LEFT JOIN haria fallar todo SELECT ... FOR UPDATE de documentos en
    # PostgreSQL ("cannot be applied to the nullable side of an outer join").
    empresa: Mapped[Empresa] = relationship(lazy="selectin")
    envio: Mapped[Envio | None] = relationship(back_populates="documentos")


class Envio(Base):
    __tablename__ = "envio"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=nuevo_id)
    cliente_id: Mapped[str] = mapped_column(ForeignKey("cliente.id", ondelete="RESTRICT"), index=True)
    empresa_id: Mapped[str] = mapped_column(ForeignKey("empresa.id", ondelete="RESTRICT"), index=True)
    canal: Mapped[str] = mapped_column(String(10), default=Canal.DTE.value, index=True)
    tipo_sobre: Mapped[str] = mapped_column(String(20))                # EnvioDTE | EnvioBOLETA | ConsumoFolios
    nro_documentos: Mapped[int] = mapped_column(Integer, default=0)

    xml: Mapped[bytes] = mapped_column(LargeBinary)                    # bytes EXACTOS subidos al SII
    hash: Mapped[str] = mapped_column(String(64), index=True)          # sha256 -> idempotencia del upload
    track_id: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)

    estado: Mapped[str] = mapped_column(String(12), default=EstadoEnvio.PENDIENTE.value, index=True)
    estado_sii: Mapped[str | None] = mapped_column(String(10), nullable=True)
    glosa_sii: Mapped[str | None] = mapped_column(Text, nullable=True)
    respuestas: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    intentos: Mapped[int] = mapped_column(Integer, default=0)
    proximo_intento: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    documentos: Mapped[list[Dte]] = relationship(back_populates="envio")


class EventoSii(Base):
    __tablename__ = "evento_sii"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cliente_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    envio_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    dte_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    fuente: Mapped[str] = mapped_column(String(20))                    # upload | QueryEstUp | api_boleta | correo
    estado: Mapped[str | None] = mapped_column(String(15), nullable=True)
    glosa: Mapped[str | None] = mapped_column(Text, nullable=True)
    detalle: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    creado_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TokenSii(Base):
    __tablename__ = "token_sii"
    __table_args__ = (UniqueConstraint("ambiente", "canal", "rut_firmante", name="uq_token"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ambiente: Mapped[str] = mapped_column(String(15))
    canal: Mapped[str] = mapped_column(String(10))
    rut_firmante: Mapped[str] = mapped_column(String(12))
    token: Mapped[str] = mapped_column(String(120))
    expira: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class JobRun(Base):
    __tablename__ = "job_run"

    nombre: Mapped[str] = mapped_column(String(40), primary_key=True)
    ultima_ejecucion: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ultimo_resultado: Mapped[str | None] = mapped_column(Text, nullable=True)
