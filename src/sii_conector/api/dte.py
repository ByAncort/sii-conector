"""Emision y consulta de documentos tributarios electronicos."""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Body, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import NoEncontrado
from ..models import Cliente, Dte, Empresa, EstadoDte
from ..schemas import DteOut, EmitirDteIn, Totales
from ..services import emision, impresion, sobres
from .deps import ClienteActual, ClienteEmisor, DbSession

router = APIRouter(prefix="/v1/dte", tags=["dte"])


def dte_out(db: Session, fila: Dte) -> DteOut:
    emp = db.get(Empresa, fila.empresa_id)
    return DteOut(
        id=fila.id,
        empresa_rut=emp.rut if emp else "",
        canal=fila.canal,
        tipo_dte=fila.tipo_dte,
        folio=fila.folio,
        fecha_emision=fila.fecha_emision,
        receptor_rut=fila.rut_receptor,
        totales=Totales(
            neto=fila.mnt_neto, exento=fila.mnt_exe, iva=fila.iva, total=fila.mnt_total
        ),
        estado=fila.estado,
        estado_sii=fila.estado_sii,
        glosa_sii=_glosa(fila),
        track_id=fila.envio.track_id if fila.envio else None,
        envio_id=fila.envio_id,
        hash_documento=fila.hash_documento,
        idempotency_key=fila.idempotency_key,
        enlaces={
            "xml": f"/v1/dte/{fila.id}/xml",
            "timbre_png": f"/v1/dte/{fila.id}/timbre.png",
            "timbre_svg": f"/v1/dte/{fila.id}/timbre.svg",
            "ted_xml": f"/v1/dte/{fila.id}/ted.xml",
            "envio": f"/v1/envios/{fila.envio_id}" if fila.envio_id else "",
        },
    )


def _glosa(fila: Dte) -> str | None:
    """La glosa del documento o, si sigue en cola sin una propia, por qué su sobre no salió.

    Cubre los documentos que quedaron en un sobre sin enviar antes de que el motivo se copiara a
    cada documento: sin esto, consultarlos seguía diciendo solo "ENCOLADO".
    """
    if fila.glosa_sii or fila.estado != EstadoDte.ENCOLADO.value:
        return fila.glosa_sii
    return sobres.motivo_no_enviado(fila.envio)


def _buscar(db: Session, dte_id: str, cliente: Cliente) -> Dte:
    """Un DTE de otro cliente responde 404: no se confirma que exista en otra cuenta."""
    fila = db.get(Dte, dte_id)
    if fila is None or fila.cliente_id != cliente.id:
        raise NoEncontrado(f"No existe el DTE {dte_id}")
    return fila


@router.post("", response_model=DteOut, status_code=status.HTTP_201_CREATED)
def emitir_dte(datos: EmitirDteIn, db: DbSession, cliente: ClienteEmisor) -> DteOut:
    """Emite un DTE: reserva folio, timbra, firma, valida y lo deja en la cola de envio.

    Es sincrono y rapido: devuelve el documento listo para imprimir. El envio al SII lo hace
    el worker. Use `idempotency_key` con el id de la venta en el ERP: reintentar el POST no
    consume otro folio **ni cuota**.

    Limites: cuenta contra el ritmo de emision (`X-RateLimit-*`) y contra la cuota del mes. Si la
    cuota esta agotada responde 429 con `error: cuota_excedida` y **no** consume folio.
    """
    fila = emision.emitir(db, datos, cliente.id)
    db.commit()
    return dte_out(db, fila)


@router.get("", response_model=list[DteOut])
def listar_dte(
    db: DbSession,
    cliente: ClienteActual,
    empresa_rut: Annotated[str | None, Query()] = None,
    estado: Annotated[str | None, Query(description="GENERADO|ENCOLADO|ENVIADO|ACEPTADO|REPARO|RECHAZADO")] = None,
    tipo_dte: Annotated[int | None, Query()] = None,
    folio: Annotated[int | None, Query()] = None,
    desde: Annotated[date | None, Query()] = None,
    hasta: Annotated[date | None, Query()] = None,
    referencia_externa: Annotated[str | None, Query()] = None,
    limite: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DteOut]:
    q = select(Dte).where(Dte.cliente_id == cliente.id)
    if empresa_rut:
        emp = db.scalar(
            select(Empresa).where(Empresa.rut == empresa_rut, Empresa.cliente_id == cliente.id)
        )
        if emp is None:
            raise NoEncontrado(f"La empresa {empresa_rut} no esta configurada en esta cuenta.")
        q = q.where(Dte.empresa_id == emp.id)
    if estado:
        q = q.where(Dte.estado == estado.upper())
    if tipo_dte:
        q = q.where(Dte.tipo_dte == tipo_dte)
    if folio:
        q = q.where(Dte.folio == folio)
    if desde:
        q = q.where(Dte.fecha_emision >= desde)
    if hasta:
        q = q.where(Dte.fecha_emision <= hasta)
    if referencia_externa:
        q = q.where(Dte.referencia_externa == referencia_externa)
    q = q.order_by(Dte.created_at.desc()).limit(limite).offset(offset)
    return [dte_out(db, f) for f in db.scalars(q)]


@router.get("/{dte_id}", response_model=DteOut)
def obtener_dte(dte_id: str, db: DbSession, cliente: ClienteActual) -> DteOut:
    return dte_out(db, _buscar(db, dte_id, cliente))


@router.get("/{dte_id}/xml", response_class=Response)
def descargar_xml(dte_id: str, db: DbSession, cliente: ClienteActual) -> Response:
    """Bytes exactos del `<DTE>` firmado (ISO-8859-1). Es el documento legal: archivelo 6 anos."""
    fila = _buscar(db, dte_id, cliente)
    nombre = f"DTE_{fila.tipo_dte}_{fila.folio}.xml"
    return Response(
        content=fila.xml,
        media_type="application/xml; charset=ISO-8859-1",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"'},
    )


@router.get("/{dte_id}/timbre.png", response_class=Response)
def timbre_png(
    dte_id: str,
    db: DbSession,
    cliente: ClienteActual,
    columnas: Annotated[int, Query(ge=5, le=30)] = 15,
    escala: Annotated[int, Query(ge=1, le=10)] = 3,
) -> Response:
    """PDF417 del timbre para la representacion impresa."""
    fila = _buscar(db, dte_id, cliente)
    png = impresion.pdf417_png(fila.ted, columnas=columnas, escala=escala)
    return Response(content=png, media_type="image/png")


@router.get("/{dte_id}/timbre.svg", response_class=Response)
def timbre_svg(
    dte_id: str,
    db: DbSession,
    cliente: ClienteActual,
    columnas: Annotated[int, Query(ge=5, le=30)] = 15,
    escala: Annotated[int, Query(ge=1, le=10)] = 3,
) -> Response:
    """Mismo timbre en vectorial, para plantillas que imprimen SVG o PDF."""
    fila = _buscar(db, dte_id, cliente)
    return Response(
        content=impresion.pdf417_svg(fila.ted, columnas=columnas, escala=escala),
        media_type="image/svg+xml",
    )


@router.get("/{dte_id}/ted.xml", response_class=Response)
def ted_xml(dte_id: str, db: DbSession, cliente: ClienteActual) -> Response:
    """Timbre en XML, por si el ERP genera el PDF417 con su propia libreria."""
    fila = _buscar(db, dte_id, cliente)
    return Response(content=fila.ted, media_type="application/xml")


@router.post("/{dte_id}/reenviar", response_model=DteOut)
def reenviar(dte_id: str, db: DbSession, cliente: ClienteEmisor) -> DteOut:
    """Vuelve a firmar y encolar un documento RECHAZADO por el SII, con el mismo folio."""
    fila = emision.reenviar_rechazado(db, dte_id, cliente.id)
    db.commit()
    db.refresh(fila)
    return dte_out(db, fila)


@router.post("/{dte_id}/anular", response_model=DteOut)
def anular(
    dte_id: str,
    db: DbSession,
    cliente: ClienteActual,
    motivo: Annotated[str, Body(embed=True, max_length=200)] = "anulado por el ERP",
) -> DteOut:
    """Anula un documento que aun NO esta en el SII.

    Si ya fue enviado, el SII exige una nota de credito (tipo 61) con Referencia CodRef=1.
    """
    fila = emision.anular_dte(db, dte_id, motivo, cliente.id)
    db.commit()
    return dte_out(db, fila)
