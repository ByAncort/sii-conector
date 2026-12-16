"""Libros de Compras y Ventas (IECV, LibroCompraVenta).

Desde 2017 el Registro de Compras y Ventas (RCV) reemplazó a los libros mensuales: el SII los pide
en la certificación (set de libro de ventas y set de libro de compras) y, después, solo con una
notificación. Por eso se generan a pedido, como libro ESPECIAL con el folio de esa notificación.

  * Ventas: se arma con lo que el conector emitió. Sin lista de documentos van todos los del
    período (facturas, notas, exportación y liquidaciones; no boletas, guías ni facturas de
    compra); con lista, solo esos, en ese orden: es lo que pide el set (los documentos del set
    básico).
  * Compras: los documentos recibidos no están en el conector, así que el detalle llega en la
    solicitud. En la certificación son los datos del set de compras.
"""
from __future__ import annotations

import logging
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from sii_toolkit.otros_envios import construir_libro_cv
from sii_toolkit.validar import chequeos_previos, validar

from ..config import settings
from ..errors import ErrorValidacionSii, SolicitudInvalida
from ..models import Canal, Dte, Empresa, Envio, EstadoDte, EstadoEnvio, nuevo_id
from ..secretos import certificado_de
from .emision import empresa_por_rut, sha256_hex
from .libro_guias import limites_periodo
from .sobres import despachar

log = logging.getLogger(__name__)

TASA_IVA = 19
# Lo que va en el libro de ventas. Las boletas van en el RVD, las guías en su libro y la factura de
# compra (46) en el libro de compras de quien la emite.
TIPOS_VENTA = (30, 32, 33, 34, 43, 55, 56, 60, 61, 101, 104, 106, 110, 111, 112)


def detalle_venta(d: Dte) -> dict:
    anulado = d.estado == EstadoDte.ANULADO.value and not (d.envio is not None and d.envio.track_id)
    if anulado:
        # Folio que nunca llegó al SII: se declara anulado, sin montos.
        return {"TpoDoc": d.tipo_dte, "NroDoc": d.folio, "Anulado": "A"}
    if d.mnt_neto:
        montos = {"TasaImp": TASA_IVA, "MntExe": d.mnt_exe or None, "MntNeto": d.mnt_neto, "MntIVA": d.iva or None}
    elif d.mnt_exe:
        montos = {"TasaImp": TASA_IVA, "MntExe": d.mnt_exe, "MntNeto": 0, "MntIVA": 0}
    else:
        # Una nota que corrige texto (y la que la anula) va en cero, pero el SII exige que el libro lo
        # diga: sin montos responde "Error en Detalle - Falta [MntNeto MntExe MntIVA]".
        montos = {"TasaImp": 0, "MntNeto": 0, "MntIVA": 0}
    return {
        "TpoDoc": d.tipo_dte,
        "NroDoc": d.folio,
        "FchDoc": d.fecha_emision.isoformat(),
        "RUTDoc": d.rut_receptor,
        "RznSoc": (d.razon_social_receptor or "")[:50] or None,
        **montos,
        "MntTotal": d.mnt_total,
    }


def detalles_ventas(session: Session, emp: Empresa, periodo: str,
                    documentos: list[tuple[int, int]] | None) -> list[dict]:
    desde, hasta = limites_periodo(periodo)
    if documentos:
        salida = []
        for tipo, folio in documentos:
            d = session.scalar(select(Dte).where(Dte.empresa_id == emp.id, Dte.tipo_dte == tipo, Dte.folio == folio))
            if d is None:
                raise SolicitudInvalida(f"No hay un DTE tipo {tipo} folio {folio} de la empresa {emp.rut}.")
            if not (desde <= d.fecha_emision < hasta):
                raise SolicitudInvalida(f"El DTE tipo {tipo} folio {folio} es del {d.fecha_emision}, fuera de {periodo}.")
            salida.append(detalle_venta(d))
        return salida
    dtes = session.scalars(
        select(Dte).where(
            Dte.empresa_id == emp.id,
            Dte.tipo_dte.in_(TIPOS_VENTA),
            Dte.fecha_emision >= desde,
            Dte.fecha_emision < hasta,
        ).order_by(Dte.tipo_dte, Dte.folio)
    ).all()
    return [detalle_venta(d) for d in dtes]


def _generar(session: Session, emp: Empresa, periodo: str, operacion: str, folio_notificacion: int,
             detalles: list[dict], fct_prop: float | None, enviar: bool) -> Envio:
    desde, _ = limites_periodo(periodo)
    if desde > date.today():
        raise SolicitudInvalida("No se puede generar el libro de un periodo futuro.")
    if not detalles:
        raise SolicitudInvalida(f"El libro de {operacion.lower()}s de {periodo} no tiene documentos.")
    caratula = {
        "RutEmisorLibro": emp.rut,
        "RutEnvia": emp.rut_envia,
        "PeriodoTributario": periodo,
        "FchResol": emp.fch_resol.isoformat(),
        "NroResol": emp.nro_resol,
        "TipoOperacion": operacion,
        "FolioNotificacion": folio_notificacion,
    }
    try:
        xml = construir_libro_cv(caratula, detalles, certificado_de(emp), fct_prop=fct_prop)
    except (ValueError, KeyError) as exc:
        raise SolicitudInvalida(f"No se pudo armar el libro de {operacion.lower()}s: {exc}") from exc

    problemas = chequeos_previos(xml)
    if problemas:
        raise ErrorValidacionSii("El libro no cumple las reglas de formato del SII", problemas)
    ok, errores = validar(xml, str(settings.xsd_dir))
    if not ok:
        raise ErrorValidacionSii("El libro no valida contra LibroCV_v10.xsd", errores[:10])

    sobre = Envio(
        id=nuevo_id(),
        cliente_id=emp.cliente_id,
        empresa_id=emp.id,
        canal=Canal.DTE.value,          # se sube por DTEUpload, igual que los DTE
        tipo_sobre="LibroCompraVenta",
        nro_documentos=len(detalles),
        xml=xml,
        hash=sha256_hex(xml),
        estado=EstadoEnvio.PENDIENTE.value,
        respuestas={"periodo": periodo, "operacion": operacion, "folio_notificacion": folio_notificacion},
    )
    session.add(sobre)
    session.flush()
    log.info("Libro de %s %s generado para %s (%s documentos)", operacion, periodo, emp.rut, len(detalles))
    if enviar:
        despachar(session, sobre)
    return sobre


def generar_libro_ventas(session: Session, empresa_rut: str, periodo: str, folio_notificacion: int,
                         cliente_id: str, documentos: list[tuple[int, int]] | None = None,
                         enviar: bool = True) -> Envio:
    emp = empresa_por_rut(session, empresa_rut, cliente_id)
    detalles = detalles_ventas(session, emp, periodo, documentos)
    return _generar(session, emp, periodo, "VENTA", folio_notificacion, detalles, None, enviar)


def generar_libro_compras(session: Session, empresa_rut: str, periodo: str, folio_notificacion: int,
                          cliente_id: str, detalles: list[dict], fct_prop: float | None = None,
                          enviar: bool = True) -> Envio:
    emp = empresa_por_rut(session, empresa_rut, cliente_id)
    return _generar(session, emp, periodo, "COMPRA", folio_notificacion, detalles, fct_prop, enviar)
