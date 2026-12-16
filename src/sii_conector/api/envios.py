"""Cola de envio: sobres subidos al SII, reintentos y consulta de estados."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import NoEncontrado
from ..models import Cliente, Empresa, Envio
from ..schemas import EnviarJuntosIn, EnvioOut, ResultadoCola
from ..services import estados, sobres
from .deps import ClienteActual, ClienteEmisor, DbSession

router = APIRouter(prefix="/v1", tags=["envios"])


def envio_out(db: Session, fila: Envio) -> EnvioOut:
    emp = db.get(Empresa, fila.empresa_id)
    return EnvioOut(
        id=fila.id,
        empresa_rut=emp.rut if emp else "",
        canal=fila.canal,
        tipo_sobre=fila.tipo_sobre,
        nro_documentos=fila.nro_documentos,
        track_id=fila.track_id,
        estado=fila.estado,
        estado_sii=fila.estado_sii,
        glosa_sii=fila.glosa_sii,
        intentos=fila.intentos,
        hash=fila.hash,
        respuestas=fila.respuestas,
    )


def _buscar(db: Session, envio_id: str, cliente: Cliente) -> Envio:
    fila = db.get(Envio, envio_id)
    if fila is None or fila.cliente_id != cliente.id:
        raise NoEncontrado(f"No existe el envio {envio_id}")
    return fila


@router.get("/envios", response_model=list[EnvioOut])
def listar_envios(
    db: DbSession,
    cliente: ClienteActual,
    empresa_rut: Annotated[str | None, Query()] = None,
    estado: Annotated[
        str | None,
        Query(description="PENDIENTE|SIMULADO|ENVIADO|PROCESADO|REPARO|RECHAZADO|ERROR"),
    ] = None,
    track_id: Annotated[str | None, Query()] = None,
    limite: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[EnvioOut]:
    q = select(Envio).where(Envio.cliente_id == cliente.id)
    if empresa_rut:
        emp = db.scalar(
            select(Empresa).where(Empresa.rut == empresa_rut, Empresa.cliente_id == cliente.id)
        )
        if emp is None:
            raise NoEncontrado(f"La empresa {empresa_rut} no esta configurada en esta cuenta.")
        q = q.where(Envio.empresa_id == emp.id)
    if estado:
        q = q.where(Envio.estado == estado.upper())
    if track_id:
        q = q.where(Envio.track_id == track_id)
    q = q.order_by(Envio.created_at.desc()).limit(limite)
    return [envio_out(db, f) for f in db.scalars(q)]


@router.post("/envios", response_model=EnvioOut)
def enviar_juntos(datos: EnviarJuntosIn, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Envia unos documentos concretos en un solo sobre, en el orden pedido (los sets de certificacion).

    Los documentos tienen que haberse emitido con `encolar: false`. Repetir la llamada con los mismos
    documentos devuelve el sobre que ya salio.
    """
    fila = sobres.enviar_juntos(db, datos.dte_ids, cliente.id)
    db.commit()
    return envio_out(db, fila)


@router.get("/envios/{envio_id}", response_model=EnvioOut)
def obtener_envio(envio_id: str, db: DbSession, cliente: ClienteActual) -> EnvioOut:
    return envio_out(db, _buscar(db, envio_id, cliente))


@router.get("/envios/{envio_id}/xml", response_class=Response)
def descargar_sobre(envio_id: str, db: DbSession, cliente: ClienteActual) -> Response:
    """Bytes exactos del sobre subido al SII: lo que hay que mostrar ante una discrepancia."""
    fila = _buscar(db, envio_id, cliente)
    nombre = f"{fila.tipo_sobre}_{fila.track_id or fila.id}.xml"
    return Response(
        content=fila.xml,
        media_type="application/xml; charset=ISO-8859-1",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"'},
    )


@router.post("/envios/{envio_id}/reintentar", response_model=EnvioOut)
def reintentar(envio_id: str, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Reintenta un sobre que fallo. Si ya tiene TRACKID se rechaza (seria un envio repetido)."""
    fila = sobres.reintentar(db, envio_id, cliente.id)
    db.commit()
    return envio_out(db, fila)


@router.post("/envios/{envio_id}/consultar", response_model=EnvioOut)
def consultar(envio_id: str, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Fuerza una consulta de estado al SII (QueryEstUp o la API de boletas)."""
    fila = estados.consultar_envio(db, _buscar(db, envio_id, cliente))
    db.commit()
    return envio_out(db, fila)


@router.post("/cola/procesar", response_model=ResultadoCola)
def procesar_cola(db: DbSession, cliente: ClienteEmisor) -> ResultadoCola:
    """Dispara el ciclo de la cola a mano.

    Util en desarrollo, en pruebas de certificacion y como endpoint de un cron externo si prefiere
    no levantar el worker. Es el MISMO codigo que corre el worker.
    """
    res = sobres.procesar_cola(db, cliente.id)
    db.commit()
    return ResultadoCola(
        sobres_creados=res["sobres_creados"],
        documentos_encolados=res["documentos_encolados"],
        enviados=res["enviados"],
        errores=res["errores"],
        envios=[envio_out(db, e) for e in res["envios"]],
    )


@router.post("/cola/consultar-estados")
def consultar_estados(db: DbSession, cliente: ClienteEmisor) -> dict:
    """Reconsulta todos los sobres enviados sin estado final."""
    res = estados.consultar_pendientes(db, cliente.id)
    db.commit()
    return res
