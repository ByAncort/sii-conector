"""Validación de XML contra los esquemas XSD oficiales del SII.

Los XSD se descargan de:
  https://www.sii.cl/factura_electronica/factura_mercado/schema_dte.zip        (EnvioDTE_v10, DTE_v10, SiiTypes_v10, xmldsignature_v10)
  https://www.sii.cl/factura_electronica/factura_mercado/schema_envio_bol.zip  (EnvioBOLETA_v11)
  https://www.sii.cl/factura_electronica/factura_mercado/ConsumoFolio_v10.xsd  (RVD ex-RCOF)
  https://www.sii.cl/factura_electronica/factura_mercado/schema_lgd.zip        (LibroGuia_v10)
  https://www.sii.cl/factura_electronica/factura_mercado/schema_iecv.zip       (LibroCV_v10)
  https://www.sii.cl/factura_electronica/factura_mercado/schema_ic.zip         (RespuestaEnvioDTE_v10)
  https://www.sii.cl/factura_electronica/factura_mercado/schema19983.zip       (EnvioRecibos_v10)

Todos los .xsd deben quedar en UNA misma carpeta (se incluyen entre sí por nombre relativo).
"""
from __future__ import annotations

import os
from functools import lru_cache

from lxml import etree

ROOT_A_XSD = {
    "EnvioDTE": "EnvioDTE_v10.xsd",
    "DTE": "DTE_v10.xsd",
    "EnvioBOLETA": "EnvioBOLETA_v11.xsd",
    "ConsumoFolios": "ConsumoFolio_v10.xsd",
    "LibroGuia": "LibroGuia_v10.xsd",
    "LibroCompraVenta": "LibroCV_v10.xsd",
    "RespuestaDTE": "RespuestaEnvioDTE_v10.xsd",
    "EnvioRecibos": "EnvioRecibos_v10.xsd",
    "LibroBoleta": "LibroBOLETA_v10.xsd",
}


@lru_cache(maxsize=32)
def _schema(ruta_xsd: str) -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(ruta_xsd))


def validar(xml: bytes | etree._Element, carpeta_xsd: str, xsd: str | None = None) -> tuple[bool, list[str]]:
    """Valida el XML contra el XSD que corresponda a su elemento raíz. Devuelve (ok, errores)."""
    doc = etree.fromstring(xml) if isinstance(xml, (bytes, bytearray)) else xml
    root_tag = doc.tag.split("}", 1)[-1]
    xsd = xsd or ROOT_A_XSD.get(root_tag)
    if not xsd:
        return False, [f"No hay XSD conocido para el elemento raíz <{root_tag}>"]
    ruta = os.path.join(carpeta_xsd, xsd)
    if not os.path.exists(ruta):
        return False, [f"No se encuentra {ruta}"]
    schema = _schema(ruta)
    ok = schema.validate(doc)
    errores = [f"línea {e.line}: {e.message}" for e in schema.error_log]
    return ok, errores


def chequeos_previos(xml_bytes: bytes) -> list[str]:
    """Reglas que el SII valida ANTES del schema (Instructivo, Anexo 3.1). Devuelve lista de problemas."""
    problemas = []
    lineas = xml_bytes.split(b"\n")
    if not lineas or not lineas[0].startswith(b"<?xml"):
        problemas.append("La línea 1 debe ser la declaración <?xml ...?>")
    if b"ISO-8859-1" not in lineas[0].upper():
        problemas.append("El encoding declarado debe ser ISO-8859-1")
    if len(lineas) < 2 or b"schemaLocation" not in lineas[1]:
        problemas.append("La línea 2 debe contener el elemento raíz con xsi:schemaLocation")
    if len(lineas) < 5:
        problemas.append("El XML no debe enviarse como un único texto sin saltos de línea")
    try:
        xml_bytes.decode("ISO-8859-1")
    except UnicodeDecodeError:
        problemas.append("El contenido no es ISO-8859-1 válido")
    for i, ln in enumerate(lineas, start=1):
        if len(ln) > 8000:
            problemas.append(f"línea {i} demasiado larga ({len(ln)} bytes): partir base64 en líneas de 76")
            break
    return problemas
