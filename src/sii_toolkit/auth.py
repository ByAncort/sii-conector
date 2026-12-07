"""Autenticación automática en el SII: semilla -> semilla firmada -> token.

Dos canales distintos (¡los tokens NO son intercambiables!):

  * DTE (facturas, notas, guías, libros, RVD): web services SOAP en maullin/palena
      - CrSeed.getSeed()                     -> <SEMILLA>
      - GetTokenFromSeed.getToken(pszXml)    -> <TOKEN>
  * Boletas electrónicas: API REST en apicert/api
      - GET  /recursos/v1/boleta.electronica.semilla
      - POST /recursos/v1/boleta.electronica.token   (body = XML firmado)

El XML a firmar es siempre:

    <getToken><item><Semilla>NNNNNNNNNNNN</Semilla></item></getToken>

firmado con XMLDSig enveloped (URI="", rsa-sha1, c14n inclusiva). La semilla dura 2 minutos;
el token ~1 hora (se renueva con cada uso). Se envía como cookie:  Cookie: TOKEN=xxxxxxxxxxxxx
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import requests
from lxml import etree

from .certificado import Certificado
from .config import SII_WS_NS, SOAP_ENC, SOAP_NS, USER_AGENT, XSD_NS, XSI_NS, Ambiente
from .firma import firmar_enveloped

SII_RESP_NS = "http://www.sii.cl/XMLSchema"


class SiiAuthError(RuntimeError):
    pass


# ------------------------------------------------------------------ SOAP util
def soap_envelope(operacion: str, params: list[tuple[str, str]] | None = None) -> bytes:
    """Envelope SOAP 1.1 rpc/encoded como lo esperan los .jws del SII."""
    nsmap = {"SOAP-ENV": SOAP_NS, "SOAP-ENC": SOAP_ENC, "xsi": XSI_NS, "xsd": XSD_NS}
    env = etree.Element(f"{{{SOAP_NS}}}Envelope", nsmap=nsmap)
    env.set(f"{{{SOAP_NS}}}encodingStyle", SOAP_ENC)
    body = etree.SubElement(env, f"{{{SOAP_NS}}}Body")
    op = etree.SubElement(body, f"{{{SII_WS_NS}}}{operacion}", nsmap={"m": SII_WS_NS})
    for nombre, valor in params or []:
        p = etree.SubElement(op, nombre)
        p.set(f"{{{XSI_NS}}}type", "xsd:string")
        p.text = valor
    return etree.tostring(env, encoding="UTF-8", xml_declaration=True)


def soap_call(url: str, operacion: str, params: list[tuple[str, str]] | None = None,
              timeout: int = 60, reintentos: int = 3, cookies: dict | None = None) -> etree._Element:
    """Llama a un .jws del SII y devuelve el XML interno (SII:RESPUESTA) ya des-escapado."""
    data = soap_envelope(operacion, params)
    headers = {"Content-Type": "text/xml;charset=UTF-8", "SOAPAction": '""', "User-Agent": USER_AGENT}
    ultimo = None
    for intento in range(1, reintentos + 1):
        try:
            r = requests.post(url, data=data, headers=headers, timeout=timeout, cookies=cookies)
            if r.status_code == 503 or "Service Unavailable" in r.text[:300]:
                raise SiiAuthError(f"SII 503 Service Unavailable ({url})")
            r.raise_for_status()
            env = etree.fromstring(r.content)
            ret = env.find(f".//{{{SOAP_NS}}}Body/*/*")
            if ret is None or not (ret.text or "").strip():
                fault = env.find(f".//{{{SOAP_NS}}}Fault")
                raise SiiAuthError(f"Respuesta SOAP sin retorno: {etree.tostring(fault or env)[:500]!r}")
            return _parsear_interno(ret.text)  # el .jws devuelve el XML como string escapado
        except (requests.RequestException, SiiAuthError, etree.XMLSyntaxError) as exc:
            ultimo = exc
            time.sleep(0.5 * intento)
    raise SiiAuthError(f"Sin respuesta de {url} tras {reintentos} intentos: {ultimo}")


_DECLARACION_XML = re.compile(r"^\s*<\?xml[^>]*\?>")


def _parsear_interno(interno: str | bytes) -> etree._Element:
    """El XML interno de la respuesta, que dentro del SOAP ya viene decodificado como texto.

    Se parsea como texto y sin su declaración. Re-codificarlo a UTF-8 y dejar que la declaración
    (encoding="ISO-8859-1") lo decodificara de nuevo rompía las tildes de las glosas del SII: un
    "Inválido" llegaba como "InvÃ¡lido", y lo que el SII ya mandaba dañado, como "Invï¿½lido".
    """
    if isinstance(interno, bytes):
        return etree.fromstring(interno)
    return etree.fromstring(_DECLARACION_XML.sub("", interno, count=1))


def _estado(resp: etree._Element) -> tuple[str, str]:
    estado = resp.findtext(f"{{{SII_RESP_NS}}}RESP_HDR/ESTADO") or resp.findtext(".//ESTADO") or ""
    glosa = resp.findtext(f"{{{SII_RESP_NS}}}RESP_HDR/GLOSA") or resp.findtext(".//GLOSA") or ""
    return estado.strip(), glosa.strip()


# ------------------------------------------------------------------ semilla firmada
def xml_get_token(semilla: str, cert: Certificado) -> bytes:
    """<getToken><item><Semilla>..</Semilla></item><Signature/></getToken> firmado (UTF-8, 2 líneas)."""
    root = etree.Element("getToken")
    item = etree.SubElement(root, "item")
    etree.SubElement(item, "Semilla").text = semilla
    firmar_enveloped(root, cert)
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True)


# ------------------------------------------------------------------ canal DTE (SOAP)
def obtener_semilla(amb: Ambiente) -> str:
    resp = soap_call(amb.ws_crseed, "getSeed")
    estado, glosa = _estado(resp)
    semilla = resp.findtext(f"{{{SII_RESP_NS}}}RESP_BODY/SEMILLA") or resp.findtext(".//SEMILLA")
    if estado != "00" or not semilla:
        raise SiiAuthError(f"getSeed falló: ESTADO={estado} GLOSA={glosa}")
    return semilla.strip()


def obtener_token(amb: Ambiente, cert: Certificado) -> str:
    semilla = obtener_semilla(amb)
    xml = xml_get_token(semilla, cert).decode("utf-8")
    resp = soap_call(amb.ws_gettoken, "getToken", [("pszXml", xml)])
    estado, glosa = _estado(resp)
    token = resp.findtext(f"{{{SII_RESP_NS}}}RESP_BODY/TOKEN") or resp.findtext(".//TOKEN")
    if estado != "00" or not token:
        raise SiiAuthError(f"getToken falló: ESTADO={estado} GLOSA={glosa}")
    return token.strip()


# ------------------------------------------------------------------ canal boletas (REST)
def obtener_semilla_boleta(amb: Ambiente, timeout: int = 60) -> str:
    r = requests.get(amb.api_semilla, headers={"User-Agent": USER_AGENT, "Accept": "application/xml"}, timeout=timeout)
    r.raise_for_status()
    resp = etree.fromstring(r.content)
    estado, glosa = _estado(resp)
    semilla = resp.findtext(f"{{{SII_RESP_NS}}}RESP_BODY/SEMILLA")
    if estado != "00" or not semilla:
        raise SiiAuthError(f"semilla boleta falló: ESTADO={estado} {glosa} :: {r.text[:300]}")
    return semilla.strip()


def obtener_token_boleta(amb: Ambiente, cert: Certificado, timeout: int = 60) -> str:
    semilla = obtener_semilla_boleta(amb, timeout)
    xml = xml_get_token(semilla, cert)
    r = requests.post(amb.api_token, data=xml,
                      headers={"User-Agent": USER_AGENT, "Content-Type": "application/xml", "Accept": "application/xml"},
                      timeout=timeout)
    if r.status_code >= 500:
        raise SiiAuthError(f"token boleta HTTP {r.status_code}: {r.text[:300]}")
    resp = etree.fromstring(r.content)
    estado, glosa = _estado(resp)
    token = resp.findtext(f"{{{SII_RESP_NS}}}RESP_BODY/TOKEN")
    if estado != "00" or not token:
        raise SiiAuthError(f"token boleta falló: ESTADO={estado} GLOSA={glosa}")
    return token.strip()


# ------------------------------------------------------------------ caché simple de tokens
@dataclass
class TokenCache:
    """Reutiliza el token mientras esté vigente (SII: ~1 hora renovable). Un token por (ambiente, canal, RUT cert)."""
    ttl_segundos: int = 50 * 60
    _tokens: dict = field(default_factory=dict)

    def get(self, amb: Ambiente, cert: Certificado, canal: str = "dte") -> str:
        key = (amb.nombre, canal, cert.rut or cert.nombre)
        tok, exp = self._tokens.get(key, (None, 0))
        if tok and time.time() < exp:
            return tok
        tok = obtener_token(amb, cert) if canal == "dte" else obtener_token_boleta(amb, cert)
        self._tokens[key] = (tok, time.time() + self.ttl_segundos)
        return tok

    def invalidar(self, amb: Ambiente, cert: Certificado, canal: str = "dte") -> None:
        self._tokens.pop((amb.nombre, canal, cert.rut or cert.nombre), None)
