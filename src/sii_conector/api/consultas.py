"""Consultas directas al SII y Resumen de Ventas Diarias."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body

from ..schemas import ConsultaEstadoDteIn, EnvioOut, LibroGuiasIn, RvdIn
from ..services import emision, estados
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
                                                datos.folio_notificacion, cliente.id)
    db.commit()
    return envio_out(db, sobre)
