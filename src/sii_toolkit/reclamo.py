"""Registro de aceptacion o reclamo de un DTE recibido (Ley 19.983).

Web service SOAP `RegistroReclamoDteService` (rpc/literal), autenticado con la cookie TOKEN del
canal DTE del mismo ambiente (maullin -> ws2 ...CERT, palena -> ws1).

El receptor tiene 8 dias corridos desde la recepcion en el SII para responder; si no lo hace, la
factura queda aceptada. Acciones (accionDoc):

    ACD  Acepta el contenido del documento
    RCD  Reclamo al contenido del documento
    ERM  Otorga recibo de mercaderias o servicios (Ley 19.983)
    RFP  Reclamo por falta parcial de mercaderias
    RFT  Reclamo por falta total de mercaderias
"""
from __future__ import annotations

from xml.sax.saxutils import escape

import requests
from lxml import etree

from .config import Ambiente
from .envio import split_rut

NS_WS = "http://ws.registroreclamodte.diii.sdi.sii.cl"
NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"

ACCIONES = {
    "ACD": "Acepta el contenido del documento",
    "RCD": "Reclamo al contenido del documento",
    "ERM": "Otorga recibo de mercaderias o servicios",
    "RFP": "Reclamo por falta parcial de mercaderias",
    "RFT": "Reclamo por falta total de mercaderias",
}
# Tipos que admiten aceptacion o reclamo (facturas; las notas y guias no).
TIPOS_RECLAMABLES = {33, 34, 43, 46}


class ReclamoError(RuntimeError):
    pass


def _endpoint(amb: Ambiente) -> str:
    return amb.wsdl_registro_reclamo.split("?", 1)[0]


def _llamar(amb: Ambiente, token: str, operacion: str, params: dict[str, str],
            timeout: int = 60) -> etree._Element:
    cuerpo = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in params.items())
    sobre = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{NS_SOAP}" xmlns:ws="{NS_WS}"><soapenv:Header/>'
        f"<soapenv:Body><ws:{operacion}>{cuerpo}</ws:{operacion}></soapenv:Body></soapenv:Envelope>"
    )
    try:
        r = requests.post(_endpoint(amb), data=sobre.encode("utf-8"), timeout=timeout,
                          headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": "",
                                   "Cookie": f"TOKEN={token}"})
    except requests.RequestException as exc:
        raise ReclamoError(f"No se pudo conectar con el servicio de reclamos del SII: {exc}") from exc
    try:
        root = etree.fromstring(r.content)
    except etree.XMLSyntaxError as exc:
        raise ReclamoError(f"Respuesta no XML del SII (HTTP {r.status_code}): {r.text[:300]}") from exc
    falla = root.find(f".//{{{NS_SOAP}}}Fault")
    if falla is not None:
        raise ReclamoError(f"El SII respondio un error: {falla.findtext('faultstring') or 'sin detalle'}")
    return root


def _respuesta(root: etree._Element) -> dict:
    ret = root.find(".//return")
    if ret is None:
        raise ReclamoError("El SII no devolvio respuesta.")
    eventos = [
        {
            "codigo": e.findtext("codEvento"),
            "descripcion": e.findtext("descEvento"),
            "rut_responsable": f"{e.findtext('rutResponsable')}-{e.findtext('dvResponsable')}",
            "fecha": e.findtext("fechaEvento"),
        }
        for e in ret.findall("listaEventosDoc")
    ]
    cod = ret.findtext("codResp")
    return {"codigo": int(cod) if cod and cod.lstrip("-").isdigit() else None,
            "descripcion": ret.findtext("descResp"), "eventos": eventos}


def _doc(rut_emisor: str, tipo_dte: int, folio: int) -> dict[str, str]:
    rut, dv = split_rut(rut_emisor)
    return {"rutEmisor": rut, "dvEmisor": dv, "tipoDoc": str(tipo_dte), "folio": str(folio)}


def ingresar_accion(amb: Ambiente, token: str, rut_emisor: str, tipo_dte: int, folio: int, accion: str) -> dict:
    """Acepta o reclama un DTE recibido. codigo 0 = registrado."""
    if accion not in ACCIONES:
        raise ValueError(f"Accion desconocida {accion!r}. Use {', '.join(ACCIONES)}.")
    root = _llamar(amb, token, "ingresarAceptacionReclamoDoc", {**_doc(rut_emisor, tipo_dte, folio), "accionDoc": accion})
    return _respuesta(root)


def listar_eventos(amb: Ambiente, token: str, rut_emisor: str, tipo_dte: int, folio: int) -> dict:
    """Historial de aceptaciones y reclamos del documento. codigo 15 = con eventos, 16 = sin eventos."""
    return _respuesta(_llamar(amb, token, "listarEventosHistDoc", _doc(rut_emisor, tipo_dte, folio)))


def fecha_recepcion_sii(amb: Ambiente, token: str, rut_emisor: str, tipo_dte: int, folio: int) -> str | None:
    """'13-12-2026 23:27:32' -> '2026-12-13T23:27:32' (desde ahi corren los 8 dias)."""
    root = _llamar(amb, token, "consultarFechaRecepcionSii", _doc(rut_emisor, tipo_dte, folio))
    texto = (root.findtext(".//return") or "").strip()
    if len(texto) < 19 or texto[2] != "-":
        return None
    d, m, rest = texto[:2], texto[3:5], texto[6:]
    return f"{rest[:4]}-{m}-{d}T{rest[5:13]}"
