"""Libro de Guías de Despacho (LibroGuia).

El SII ya no pide el libro de guías todos los meses: lo exige en la certificación y, después, solo
cuando lo requiere con una notificación (por eso el esquema admite un único TipoLibro, ESPECIAL, y
obliga a informar el FolioNotificacion). También es donde se declara una guía anulada después de
haberse enviado (Anulado=2): ante el SII una guía no se anula con nota de crédito, porque no tiene
monto que ajustar.

Se calcula desde la BD del conector (lo que efectivamente se emitió), igual que el RVD.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date

from lxml import etree
from sqlalchemy import select
from sqlalchemy.orm import Session

from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.otros_envios import construir_libro_guia
from sii_toolkit.validar import chequeos_previos, validar

from ..config import settings
from ..errors import ErrorValidacionSii, SolicitudInvalida
from ..models import Canal, Dte, Empresa, Envio, EstadoDte, EstadoEnvio, nuevo_id
from ..secretos import certificado_de
from .emision import empresa_por_rut, sha256_hex
from .sobres import despachar

log = logging.getLogger(__name__)

NS = f"{{{SIIDTE_NS}}}"
TIPO_GUIA = 52
TIPOS_FACTURA = (33, 34)
TASA_IVA = 19

# Anulado en el detalle del libro: 1 folio anulado (la guía nunca llegó al SII), 2 guía anulada
# después de enviarse.
FOLIO_ANULADO = 1
GUIA_ANULADA = 2


def limites_periodo(periodo: str) -> tuple[date, date]:
    """'2026-12' -> (2026-12-01, 2027-01-01)."""
    try:
        anio, mes = (int(x) for x in periodo.split("-"))
        desde = date(anio, mes, 1)
    except (ValueError, TypeError):
        raise SolicitudInvalida(f"Periodo invalido: {periodo!r}. Formato AAAA-MM.") from None
    hasta = date(anio + 1, 1, 1) if mes == 12 else date(anio, mes + 1, 1)
    return desde, hasta


def _indicador_traslado(xml: bytes) -> int | None:
    texto = etree.fromstring(xml).findtext(f"{NS}Documento/{NS}Encabezado/{NS}IdDoc/{NS}IndTraslado")
    return int(texto) if texto else None


def facturas_de_guias(session: Session, emp: Empresa, desde: date) -> dict[int, dict]:
    """Folio de guía -> la factura (33/34) vigente que la referencia con TpoDocRef 52.

    Las guías de un mes se facturan a más tardar el día 10 del siguiente, así que se miran las
    facturas emitidas desde el inicio del periodo en adelante.
    """
    facturas = session.scalars(
        select(Dte).where(
            Dte.empresa_id == emp.id,
            Dte.tipo_dte.in_(TIPOS_FACTURA),
            Dte.fecha_emision >= desde,
            Dte.estado != EstadoDte.ANULADO.value,
        ).order_by(Dte.fecha_emision, Dte.folio)
    )
    salida: dict[int, dict] = {}
    for f in facturas:
        for ref in etree.fromstring(f.xml).iter(f"{NS}Referencia"):
            if ref.findtext(f"{NS}TpoDocRef") != str(TIPO_GUIA):
                continue
            try:
                folio_guia = int(ref.findtext(f"{NS}FolioRef") or "")
            except ValueError:
                continue
            salida.setdefault(folio_guia, {"TpoDocRef": f.tipo_dte, "FolioDocRef": f.folio,
                                           "FchDocRef": f.fecha_emision.isoformat()})
    return salida


def contenido_del_periodo(session: Session, emp: Empresa, periodo: str,
                          folios: list[int] | None = None) -> tuple[dict, list[dict]]:
    """Resumen y detalle del libro de un periodo (AAAA-MM), de todas sus guías o solo de `folios`."""
    desde, hasta = limites_periodo(periodo)
    guias = session.scalars(
        select(Dte).where(
            Dte.empresa_id == emp.id,
            Dte.tipo_dte == TIPO_GUIA,
            Dte.fecha_emision >= desde,
            Dte.fecha_emision < hasta,
        ).order_by(Dte.folio)
    ).all()
    if folios:
        faltan = sorted(set(folios) - {g.folio for g in guias})
        if faltan:
            raise SolicitudInvalida(f"No hay guías con estos folios en {periodo}: {', '.join(map(str, faltan))}.")
        guias = [g for g in guias if g.folio in set(folios)]
    facturadas = facturas_de_guias(session, emp, desde)

    detalles: list[dict] = []
    folios_anulados = guias_anuladas = guias_venta = 0
    monto_venta = 0
    traslados: dict[int, dict] = defaultdict(lambda: {"CantGuia": 0, "MntGuia": 0})

    for g in guias:
        llego_al_sii = g.envio is not None and bool(g.envio.track_id)
        if g.estado == EstadoDte.ANULADO.value and not llego_al_sii:
            # Nunca llegó al SII: se informa solo el folio, que no se volverá a usar.
            detalles.append({"Folio": g.folio, "Anulado": FOLIO_ANULADO})
            folios_anulados += 1
            continue

        ind = _indicador_traslado(g.xml) or 1
        det = {
            "Folio": g.folio,
            # TpoOper del libro llega hasta 7; los traslados de exportación (8 y 9) se informan solo
            # en el resumen.
            "TpoOper": ind if ind <= 7 else None,
            "FchDoc": g.fecha_emision.isoformat(),
            "RUTDoc": g.rut_receptor,
            "RznSoc": (g.razon_social_receptor or "")[:50] or None,
            "MntNeto": g.mnt_neto or None,
            # Sin monto (un traslado interno) van en cero y no se omiten, igual que en el libro de ventas.
            "TasaImp": TASA_IVA if g.iva else 0,
            "IVA": g.iva or 0,
            "MntTotal": g.mnt_total,
        }
        if g.estado == EstadoDte.ANULADO.value:   # anulada despues de llegar al SII
            det["Anulado"] = GUIA_ANULADA
            guias_anuladas += 1
        else:
            det.update(facturadas.get(g.folio, {}))
            if ind == 1:
                guias_venta += 1
                monto_venta += g.mnt_total
            else:
                traslados[ind]["CantGuia"] += 1
                traslados[ind]["MntGuia"] += g.mnt_total
        detalles.append(det)

    resumen = {
        "TotFolAnulado": folios_anulados,
        "TotGuiaAnulada": guias_anuladas,
        "TotGuiaVenta": guias_venta,
        "TotMntGuiaVta": monto_venta,
        "TotTraslado": [{"TpoTraslado": t, **v} for t, v in sorted(traslados.items())],
    }
    return resumen, detalles


def generar_libro_guias(session: Session, empresa_rut: str, periodo: str, folio_notificacion: int,
                        cliente_id: str, enviar: bool = True, folios: list[int] | None = None) -> Envio:
    """Construye, valida, persiste y (si corresponde) sube el libro de guías de un periodo.

    `folios` lo limita a esas guías: el libro del set de pruebas lleva solo las del set, aunque en el
    periodo haya otras (las de un intento anterior, por ejemplo).
    """
    emp = empresa_por_rut(session, empresa_rut, cliente_id)
    desde, _ = limites_periodo(periodo)
    if desde > date.today():
        raise SolicitudInvalida("No se puede generar el libro de un periodo futuro.")

    resumen, detalles = contenido_del_periodo(session, emp, periodo, folios)
    caratula = {
        "RutEmisorLibro": emp.rut,
        "RutEnvia": emp.rut_envia,
        "PeriodoTributario": periodo,
        "FchResol": emp.fch_resol.isoformat(),
        "NroResol": emp.nro_resol,
        "FolioNotificacion": folio_notificacion,
    }
    xml = construir_libro_guia(caratula, resumen, detalles, certificado_de(emp))

    problemas = chequeos_previos(xml)
    if problemas:
        raise ErrorValidacionSii("El libro de guías no cumple las reglas de formato del SII", problemas)
    ok, errores = validar(xml, str(settings.xsd_dir))
    if not ok:
        raise ErrorValidacionSii("El libro de guías no valida contra LibroGuia_v10.xsd", errores[:10])

    sobre = Envio(
        id=nuevo_id(),
        cliente_id=emp.cliente_id,
        empresa_id=emp.id,
        canal=Canal.DTE.value,          # se sube por DTEUpload, igual que los DTE y el RVD
        tipo_sobre="LibroGuia",
        nro_documentos=len(detalles),
        xml=xml,
        hash=sha256_hex(xml),
        estado=EstadoEnvio.PENDIENTE.value,
        respuestas={"periodo": periodo, "folio_notificacion": folio_notificacion, "resumen": resumen},
    )
    session.add(sobre)
    session.flush()
    log.info("Libro de guías %s generado para %s (%s guías)", periodo, emp.rut, len(detalles))
    if enviar:
        despachar(session, sobre)
    return sobre
