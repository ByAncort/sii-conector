"""Consultas directas al SII y Resumen de Ventas Diarias."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body

from ..schemas import ConsultaEstadoDteIn, EnvioOut, LibroComprasIn, LibroGuiasIn, LibroVentasIn, RvdIn
from ..services import emision, estados
from ..services import libro_cv as svc_libro_cv
from ..services import libro_guias as svc_libro_guias
from ..services import rvd as svc_rvd
from .deps import ClienteEmisor, DbSession
from .envios import envio_out

router = APIRouter(prefix="/v1", tags=["consultas"])


@router.post("/consultas/estado-dte")
def estado_dte(datos: ConsultaEstadoDteIn, db: DbSession, cliente: ClienteEmisor) -> dict:
    """QueryEstDte / QueryEstDteAv: como ve el SII un documento puntual.

    Sirve para cuadrar (el documento llego y los datos coinciden: `DOK`) y para detectar notas de
    credito o debito que lo modificaron (`MMC`, `ANC`, ...).
    """
    emp = emision.empresa_por_rut(db, datos.empresa_rut, cliente.id)
    res = estados.consultar_estado_documento(
        db,
        emp,
        tipo_dte=datos.tipo_dte,
        folio=datos.folio,
        rut_receptor=datos.rut_receptor,
        monto_total=datos.monto_total,
        fecha_emision=datos.fecha_emision.isoformat(),
        avanzada=datos.avanzada,
    )
    db.commit()
    return res


@router.post("/consultas/reenviar-correo")
def reenviar_correo(
    db: DbSession,
    cliente: ClienteEmisor,
    empresa_rut: Annotated[str, Body(embed=True)],
    track_id: Annotated[str, Body(embed=True)],
) -> dict:
    """Pide al SII reenviar el correo con el diagnostico detallado de un TRACKID."""
    emp = emision.empresa_por_rut(db, empresa_rut, cliente.id)
    res = estados.reenviar_correo_diagnostico(db, emp, track_id)
    db.commit()
    return res


@router.post("/rvd", response_model=EnvioOut)
def generar_rvd(datos: RvdIn, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Genera (y envia) el Resumen de Ventas Diarias de una fecha.

    El worker lo hace solo todos los dias a la hora configurada (SII_RVD_HORA). Este endpoint
    existe para reprocesar un dia o para enviar una correccion con `secuencia >= 2`.
    """
    sobre = svc_rvd.generar_rvd(db, datos.empresa_rut, datos.fecha, cliente.id, datos.secuencia)
    db.commit()
    return envio_out(db, sobre)


@router.post("/libros/guias", response_model=EnvioOut)
def generar_libro_guias(datos: LibroGuiasIn, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Genera (y envia) el Libro de Guias de Despacho de un periodo.

    El SII lo pide en la certificacion y, despues, solo por notificacion: el folio de esa
    notificacion va en la caratula. Ahi tambien quedan declaradas las guias anuladas despues de
    enviarse (Anulado=2).
    """
    sobre = svc_libro_guias.generar_libro_guias(db, datos.empresa_rut, datos.periodo,
                                                datos.folio_notificacion, cliente.id, folios=datos.folios)
    db.commit()
    return envio_out(db, sobre)


@router.post("/libros/ventas", response_model=EnvioOut)
def generar_libro_ventas(datos: LibroVentasIn, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Genera (y envia) el Libro de Ventas (IECV) ESPECIAL de un periodo.

    Con `documentos`, solo esos y en ese orden: es lo que pide el set de libro de ventas de la
    certificacion (los documentos del set basico). Sin ellos, todo lo emitido en el periodo.
    """
    documentos = [(d.tipo_dte, d.folio) for d in datos.documentos] if datos.documentos else None
    sobre = svc_libro_cv.generar_libro_ventas(db, datos.empresa_rut, datos.periodo, datos.folio_notificacion,
                                              cliente.id, documentos)
    db.commit()
    return envio_out(db, sobre)


@router.post("/libros/compras", response_model=EnvioOut)
def generar_libro_compras(datos: LibroComprasIn, db: DbSession, cliente: ClienteEmisor) -> EnvioOut:
    """Genera (y envia) el Libro de Compras (IECV) ESPECIAL de un periodo con el detalle recibido.

    Los documentos recibidos no estan en el conector, asi que llegan en la solicitud (en la
    certificacion, los del set de libro de compras). El resumen se calcula del detalle.
    """
    sobre = svc_libro_cv.generar_libro_compras(db, datos.empresa_rut, datos.periodo, datos.folio_notificacion,
                                               cliente.id, [d.a_libro() for d in datos.detalles], datos.fct_prop)
    db.commit()
    return envio_out(db, sobre)
