"""Resumen de Ventas Diarias (RVD, ex Consumo de Folios).

Obligatorio para quien emite boletas electronicas (39/41): un envio por dia, **incluso los dias
sin ventas** (con cantidades y montos en cero). Se sube por el mismo DTEUpload que los DTE.

El resumen se calcula desde la BD del conector (los documentos que efectivamente se emitieron),
no desde el ERP: asi cuadra con lo que el SII recibio.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from sii_toolkit.otros_envios import construir_rvd
from sii_toolkit.validar import chequeos_previos, validar

from ..config import settings
from ..errors import ErrorValidacionSii, SolicitudInvalida
from ..models import Canal, Dte, Empresa, Envio, EstadoDte, EstadoEnvio, EstadoFolio, Folio, nuevo_id
from ..secretos import certificado_de
from ..tiempo import ahora_local
from .emision import empresa_por_rut, sha256_hex
from .sobres import despachar

log = logging.getLogger(__name__)

TIPOS_BOLETA = (39, 41)


def rangos(folios: Iterable[int]) -> list[tuple[int, int]]:
    """[1,2,3,7,8,10] -> [(1,3),(7,8),(10,10)]"""
    out: list[tuple[int, int]] = []
    for n in sorted(set(folios)):
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def resumenes_del_dia(session: Session, emp: Empresa, fecha: date) -> list[dict]:
    """Un `Resumen` por tipo de documento, con montos, conteos y rangos de folios."""
    resumenes: list[dict] = []
    for tipo in TIPOS_BOLETA:
        documentos = list(
            session.scalars(
                select(Dte).where(
                    Dte.empresa_id == emp.id,
                    Dte.tipo_dte == tipo,
                    Dte.fecha_emision == fecha,
                    Dte.estado != EstadoDte.ANULADO.value,
                )
            )
        )
        anulados = [
            f.folio
            for f in session.scalars(
                select(Folio).where(
                    Folio.empresa_id == emp.id,
                    Folio.tipo_dte == tipo,
                    Folio.estado == EstadoFolio.ANULADO.value,
                )
            )
            if f.reservado_at and f.reservado_at.date() == fecha
        ]
        if not documentos and not anulados:
            continue

        emitidos = [d.folio for d in documentos]
        resumen: dict = {
            "TipoDocumento": tipo,
            "MntTotal": sum(d.mnt_total for d in documentos),
            "FoliosEmitidos": len(emitidos),
            "FoliosAnulados": len(anulados),
            "FoliosUtilizados": len(emitidos) + len(anulados),
            "RangoUtilizados": rangos(emitidos + anulados),
            "RangoAnulados": rangos(anulados),
        }
        neto = sum(d.mnt_neto for d in documentos)
        iva = sum(d.iva for d in documentos)
        exento = sum(d.mnt_exe for d in documentos)
        if tipo == 39 and neto:
            resumen["MntNeto"] = neto
            resumen["MntIva"] = iva
            resumen["TasaIVA"] = 19
        if exento:
            resumen["MntExento"] = exento
        resumenes.append(resumen)

    if not resumenes:
        # Dia sin ventas: el SII igual exige el envio.
        resumenes.append(
            {
                "TipoDocumento": 39,
                "MntTotal": 0,
                "FoliosEmitidos": 0,
                "FoliosAnulados": 0,
                "FoliosUtilizados": 0,
                "RangoUtilizados": [],
                "RangoAnulados": [],
            }
        )
    return resumenes


def generar_rvd(session: Session, empresa_rut: str, fecha: date, cliente_id: str,
                secuencia: int = 1, enviar: bool = True) -> Envio:
    """Construye, valida, persiste y (si corresponde) sube el RVD de un dia."""
    emp = empresa_por_rut(session, empresa_rut, cliente_id)
    if fecha > date.today():
        raise SolicitudInvalida("No se puede generar el RVD de un dia futuro.")

    if secuencia == 1:
        previos = session.scalars(
            select(Envio).where(
                Envio.empresa_id == emp.id,
                Envio.tipo_sobre == "ConsumoFolios",
                Envio.estado.in_(
                    [EstadoEnvio.ENVIADO.value, EstadoEnvio.PROCESADO.value, EstadoEnvio.REPARO.value]
                ),
            )
        )
        ya = next((e for e in previos if (e.respuestas or {}).get("fecha") == fecha.isoformat()), None)
        if ya is not None:
            raise SolicitudInvalida(
                f"El RVD del {fecha} ya fue enviado (TRACKID {ya.track_id}). "
                "Para corregirlo use secuencia >= 2."
            )

    cert = certificado_de(emp)
    caratula = {
        "RutEmisor": emp.rut,
        "RutEnvia": emp.rut_envia,
        "FchResol": emp.fch_resol.isoformat(),
        "NroResol": emp.nro_resol,
        "FchInicio": fecha.isoformat(),
        "FchFinal": fecha.isoformat(),
        "SecEnvio": secuencia,
    }
    resumenes = resumenes_del_dia(session, emp, fecha)
    xml = construir_rvd(caratula, resumenes, cert)

    problemas = chequeos_previos(xml)
    if problemas:
        raise ErrorValidacionSii("El RVD no cumple las reglas de formato del SII", problemas)
    ok, errores = validar(xml, str(settings.xsd_dir))
    if not ok:
        raise ErrorValidacionSii("El RVD no valida contra ConsumoFolio_v10.xsd", errores[:10])

    sobre = Envio(
        id=nuevo_id(),
        cliente_id=emp.cliente_id,
        empresa_id=emp.id,
        canal=Canal.DTE.value,          # el RVD se sube por DTEUpload, no por la API de boletas
        tipo_sobre="ConsumoFolios",
        nro_documentos=sum(r["FoliosEmitidos"] for r in resumenes),
        xml=xml,
        hash=sha256_hex(xml),
        estado=EstadoEnvio.PENDIENTE.value,
        respuestas={"fecha": fecha.isoformat(), "secuencia": secuencia, "resumenes": _serializable(resumenes)},
    )
    session.add(sobre)
    session.flush()
    log.info("RVD %s generado para %s (%s folios)", fecha, emp.rut, sobre.nro_documentos)
    if enviar:
        despachar(session, sobre)
    return sobre


def _serializable(resumenes: list[dict]) -> list[dict]:
    return [
        {k: ([list(r) for r in v] if isinstance(v, list) else v) for k, v in res.items()}
        for res in resumenes
    ]


def rvd_pendiente_de_hoy(session: Session, emp: Empresa, hoy: date | None = None) -> bool:
    """True si la empresa emitio boletas hoy y aun no hay RVD enviado."""
    hoy = hoy or ahora_local().date()
    hubo_boletas = session.scalar(
        select(Dte.id).where(
            Dte.empresa_id == emp.id,
            Dte.canal == Canal.BOLETA.value,
            Dte.fecha_emision == hoy,
        ).limit(1)
    )
    if not hubo_boletas:
        return False
    enviados = session.scalars(
        select(Envio).where(Envio.empresa_id == emp.id, Envio.tipo_sobre == "ConsumoFolios")
    )
    return not any((e.respuestas or {}).get("fecha") == hoy.isoformat() for e in enviados)
