"""Envío de documentos al SII y consultas de estado.

DTE / libros / RVD  -> POST multipart a https://{maullin|palena}.sii.cl/cgi_dte/UPL/DTEUpload
                       (cookie TOKEN, User-Agent con "PROG"). Respuesta XML <RECEPCIONDTE> con STATUS y TRACKID.
Estado del envío    -> SOAP QueryEstUp.getEstUp(RutCompania, DvCompania, TrackId, Token)
Estado de un DTE    -> SOAP QueryEstDte.getEstDte(...)  /  QueryEstDteAv.getEstDteAv(... FirmaDte ...)
Boletas             -> REST: POST /boleta.electronica.envio (pangal|rahue), GET estado envío / estado boleta.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import requests
from lxml import etree

from .auth import soap_call
from .config import USER_AGENT, Ambiente

STATUS_UPLOAD = {
    "0": "Upload OK",
    "1": "El sender no tiene permiso para enviar",
    "2": "Error en tamaño del archivo (muy grande o muy chico)",
    "3": "Archivo cortado (tamaño <> parámetro size)",
    "5": "No está autenticado (token inválido/expirado)",
    "6": "Empresa no autorizada a enviar archivos",
    "7": "Esquema inválido",
    "8": "Firma del documento inválida",
    "9": "Sistema bloqueado",
    "99": "Envío ya recibido previamente (repetido)",
}

ESTADOS_ENVIO = {
    "REC": "Envío recibido", "SOK": "Schema validado", "CRT": "Carátula OK", "FOK": "Firma de envío validada",
    "PDR": "Envío en proceso", "PRD": "Envío en proceso", "EPR": "Envío procesado (revisar aceptados/rechazados/reparos)",
    "RSC": "Rechazado por error en schema", "RFR": "Rechazado por error en firma", "RCT": "Rechazado por error en carátula",
    "RCH": "Rechazado por errores en información", "RCO": "Rechazado por consistencia", "RPT": "Envío repetido rechazado",
    "VOF": "No se encontró el archivo .xml", "RPR": "Aceptado con reparos", "RLV": "Aceptado con reparos leves",
    "LOK": "Libro aceptado", "DOK": "Documento aceptado",
}

ESTADOS_DTE = {
    "DOK": "Documento recibido por el SII. Datos coinciden con los registrados",
    "DNK": "Documento recibido por el SII pero datos NO coinciden con los registrados",
    "FAU": "Documento no recibido por el SII",
    "FNA": "Documento no autorizado",
    "FAN": "Documento anulado",
    "EMP": "Empresa no autorizada a emitir DTE",
    "TMD": "Existe nota de débito que modifica textos del documento",
    "TMC": "Existe nota de crédito que modifica textos del documento",
    "MMD": "Existe nota de débito que modifica montos del documento",
    "MMC": "Existe nota de crédito que modifica montos del documento",
    "AND": "Existe nota de débito que anula el documento",
    "ANC": "Existe nota de crédito que anula el documento",
}


class SiiEnvioError(RuntimeError):
    pass


def split_rut(rut: str) -> tuple[str, str]:
    """'76.000.000-0' -> ('76000000', '0')"""
    limpio = rut.replace(".", "").strip().upper()
    m = re.fullmatch(r"(\d{1,8})-?([\dK])", limpio)
    if not m:
        raise ValueError(f"RUT inválido: {rut!r}")
    return m.group(1), m.group(2)


def dv_rut(cuerpo: str | int) -> str:
    """Dígito verificador módulo 11."""
    s, m = 0, 2
    for ch in reversed(str(cuerpo)):
        s += int(ch) * m
        m = 2 if m == 7 else m + 1
    r = 11 - (s % 11)
    return {10: "K", 11: "0"}.get(r, str(r))


@dataclass
class ResultadoUpload:
    status: str
    track_id: str | None
    rut_sender: str | None
    rut_company: str | None
    file: str | None
    timestamp: str | None
    detalle: list[str]
    xml: str

    @property
    def ok(self) -> bool:
        return self.status == "0" and bool(self.track_id)

    @property
    def glosa(self) -> str:
        return STATUS_UPLOAD.get(self.status, f"Estado desconocido {self.status}")


# ------------------------------------------------------------------ upload DTE / libros / RVD
def enviar_dte(amb: Ambiente, token: str, xml_bytes: bytes, rut_envia: str, rut_emisor: str,
               nombre_archivo: str = "envio.xml", timeout: int = 120) -> ResultadoUpload:
    """Sube un EnvioDTE / LibroGuia / ConsumoFolios / EnvioRecibos ... firmado, en ISO-8859-1.

    rut_envia  : RUT del firmante (titular del certificado) -> rutSender/dvSender
    rut_emisor : RUT de la empresa                          -> rutCompany/dvCompany
    """
    rs, ds = split_rut(rut_envia)
    rc, dc = split_rut(rut_emisor)
    files = {"archivo": (nombre_archivo, xml_bytes, "text/xml")}
    data = {"rutSender": rs, "dvSender": ds, "rutCompany": rc, "dvCompany": dc}
    headers = {"User-Agent": USER_AGENT, "Cookie": f"TOKEN={token}", "Referer": f"https://{amb.host_dte}/"}
    r = requests.post(amb.url_upload_dte, data=data, files=files, headers=headers, timeout=timeout)
    texto = r.text
    if r.status_code >= 500 or "Error 500" in texto[:200]:
        raise SiiEnvioError(f"SII respondió HTTP {r.status_code}: {texto[:300]}")
    try:
        root = etree.fromstring(r.content)
    except etree.XMLSyntaxError:
        raise SiiEnvioError(f"Respuesta no XML del upload (¿User-Agent sin 'PROG'? ¿token inválido?): {texto[:500]}")
    if root.tag != "RECEPCIONDTE":
        raise SiiEnvioError(f"Respuesta inesperada: {texto[:500]}")
    return ResultadoUpload(
        status=(root.findtext("STATUS") or "").strip(),
        track_id=(root.findtext("TRACKID") or "").strip() or None,
        rut_sender=root.findtext("RUTSENDER"),
        rut_company=root.findtext("RUTCOMPANY"),
        file=root.findtext("FILE"),
        timestamp=root.findtext("TIMESTAMP"),
        detalle=[(e.text or "").strip() for e in root.iter("ERROR")],
        xml=texto,
    )


# ------------------------------------------------------------------ consultas SOAP
def estado_envio(amb: Ambiente, token: str, rut_emisor: str, track_id: str | int) -> dict:
    """QueryEstUp.getEstUp -> dict con ESTADO, GLOSA, TRACKID, NUM_ATENCION, estadística y detalle si viene."""
    rc, dc = split_rut(rut_emisor)
    resp = soap_call(amb.ws_queryestup, "getEstUp",
                     [("RutCompania", rc), ("DvCompania", dc), ("TrackId", str(track_id)), ("Token", token)])
    return _respuesta_a_dict(resp)


def estado_dte(amb: Ambiente, token: str, rut_consultante: str, rut_emisor: str, rut_receptor: str,
               tipo_dte: int, folio: int, fecha_emision: str, monto_total: int) -> dict:
    """QueryEstDte.getEstDte. fecha_emision en AAAA-MM-DD (se convierte a DDMMAAAA)."""
    rq, dq = split_rut(rut_consultante)
    rc, dc = split_rut(rut_emisor)
    rr, dr = split_rut(rut_receptor)
    a, m, d = fecha_emision.split("-")
    resp = soap_call(amb.ws_queryestdte, "getEstDte", [
        ("RutConsultante", rq), ("DvConsultante", dq), ("RutCompania", rc), ("DvCompania", dc),
        ("RutReceptor", rr), ("DvReceptor", dr), ("TipoDte", str(tipo_dte)), ("FolioDte", str(folio)),
        ("FechaEmisionDte", f"{d}{m}{a}"), ("MontoDte", str(int(monto_total))), ("Token", token)])
    return _respuesta_a_dict(resp)


def estado_dte_avanzado(amb: Ambiente, token: str, rut_emisor: str, rut_receptor: str, tipo_dte: int,
                        folio: int, fecha_emision: str, monto_total: int, firma_dte: str) -> dict:
    """QueryEstDteAv.getEstDteAv. firma_dte = texto de DTE/Signature/SignatureValue. Fecha DD-MM-AAAA."""
    rc, dc = split_rut(rut_emisor)
    rr, dr = split_rut(rut_receptor)
    a, m, d = fecha_emision.split("-")
    resp = soap_call(amb.ws_queryestdteav, "getEstDteAv", [
        ("RutEmpresa", rc), ("DvEmpresa", dc), ("RutReceptor", rr), ("DvReceptor", dr),
        ("TipoDte", str(tipo_dte)), ("FolioDte", str(folio)), ("FechaEmisionDte", f"{d}-{m}-{a}"),
        ("MontoDte", str(int(monto_total))), ("FirmaDte", "".join(firma_dte.split())), ("Token", token)])
    return _respuesta_a_dict(resp)


def reenviar_correo(amb: Ambiente, token: str, rut_emisor: str, track_id: str | int) -> dict:
    """wsDTECorreo.reenvioCorreo: pide al SII reenviar el mail con el diagnóstico de un track id."""
    rc, dc = split_rut(rut_emisor)
    resp = soap_call(amb.ws_dtecorreo, "reenvioCorreo",
                     [("Token", token), ("RutEmpresa", rc), ("DvEmpresa", dc), ("TrackId", str(track_id))])
    return _respuesta_a_dict(resp)


def _respuesta_a_dict(resp: etree._Element) -> dict:
    out: dict = {"raw": etree.tostring(resp, encoding="unicode")}
    for el in resp.iter():
        if isinstance(el.tag, str) and el.text and el.text.strip() and len(el) == 0:
            tag = el.tag.split("}", 1)[-1]
            out.setdefault(tag, el.text.strip())
    estado = out.get("ESTADO")
    if estado in ESTADOS_ENVIO:
        out["GLOSA_ESTADO"] = ESTADOS_ENVIO[estado]
    elif estado in ESTADOS_DTE:
        out["GLOSA_ESTADO"] = ESTADOS_DTE[estado]
    return out


# ------------------------------------------------------------------ boletas (REST)
def enviar_boletas(amb: Ambiente, token: str, xml_bytes: bytes, rut_envia: str, rut_emisor: str,
                   nombre_archivo: str = "boletas.xml", timeout: int = 120) -> dict:
    """POST multipart a pangal (cert) / rahue (prod). Devuelve el JSON del SII (trackid, estado REC, ...)."""
    rs, ds = split_rut(rut_envia)
    rc, dc = split_rut(rut_emisor)
    files = {"archivo": (nombre_archivo, xml_bytes, "text/xml")}
    data = {"rutSender": rs, "dvSender": ds, "rutCompany": rc, "dvCompany": dc}
    headers = {"User-Agent": USER_AGENT, "Cookie": f"TOKEN={token}", "Accept": "application/json"}
    r = requests.post(amb.api_envio_boleta, data=data, files=files, headers=headers, timeout=timeout)
    if r.status_code != 200:
        raise SiiEnvioError(f"Envío de boletas HTTP {r.status_code}: {r.text[:500]}")
    res = r.json()
    res["_headers"] = {k: v for k, v in r.headers.items() if k.lower().startswith("x-")}
    return res


def estado_envio_boletas(amb: Ambiente, token: str, rut_emisor: str, track_id: int, timeout: int = 60) -> dict:
    rc, dc = split_rut(rut_emisor)
    url = amb.api_estado_envio_boleta(int(rc), dc, int(track_id))
    r = requests.get(url, headers={"User-Agent": USER_AGENT, "Cookie": f"TOKEN={token}", "Accept": "application/json"},
                     timeout=timeout)
    if r.status_code != 200:
        raise SiiEnvioError(f"Estado envío boletas HTTP {r.status_code}: {r.text[:500]}")
    return r.json()


def estado_boleta(amb: Ambiente, token: str, rut_emisor: str, tipo: int, folio: int, rut_receptor: str | None = None,
                  monto: int | None = None, fecha_emision: str | None = None, timeout: int = 60) -> dict:
    """GET /boleta.electronica/{rut}-{dv}-{tipo}-{folio}/estado  (fecha en DD-MM-AAAA)."""
    rc, dc = split_rut(rut_emisor)
    params = {}
    if rut_receptor:
        rr, dr = split_rut(rut_receptor)
        params.update({"rut_receptor": rr, "dv_receptor": dr})
    if monto is not None:
        params["monto"] = int(monto)
    if fecha_emision:
        a, m, d = fecha_emision.split("-")
        params["fechaEmision"] = f"{d}-{m}-{a}"
    url = amb.api_estado_boleta(int(rc), dc, tipo, folio)
    r = requests.get(url, params=params, headers={"User-Agent": USER_AGENT, "Cookie": f"TOKEN={token}"}, timeout=timeout)
    if r.status_code != 200:
        raise SiiEnvioError(f"Estado boleta HTTP {r.status_code}: {r.text[:500]}")
    return r.json()
