"""Representacion impresa: codigo PDF417 del timbre.

Reglas del SII (Instructivo tecnico A.2.5): contenido = el string `<TED>...</TED>` completo en
bytes ISO-8859-1 y modo binario, nivel de correccion 5, relacion alto/ancho de fila 3:1,
maximo recomendado 3 cm x 9 cm impreso a 300 dpi.

El conector entrega el PNG/SVG del timbre; el diseno del papel (logo, glosas, "SET DE PRUEBAS")
es del ERP, que es quien conoce su formato.
"""
from __future__ import annotations

from io import BytesIO

from lxml import etree

from sii_toolkit.ted import ted_para_pdf417

from ..errors import ConfiguracionInvalida


def _codigos(ted_xml: str, columnas: int):
    try:
        from pdf417gen import encode
    except ImportError as exc:  # pragma: no cover
        raise ConfiguracionInvalida(
            "Falta la dependencia opcional de impresion. Instale:  pip install 'sii-conector[impresion]'"
        ) from exc
    datos = ted_para_pdf417(etree.fromstring(ted_xml.encode("utf-8")))
    return encode(datos, columns=columnas, security_level=5)


def pdf417_png(ted_xml: str, columnas: int = 15, escala: int = 3, ratio: int = 3) -> bytes:
    from pdf417gen import render_image

    img = render_image(_codigos(ted_xml, columnas), scale=escala, ratio=ratio, padding=10)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def pdf417_svg(ted_xml: str, columnas: int = 15, escala: int = 3, ratio: int = 3) -> bytes:
    from pdf417gen import render_svg

    # render_svg devuelve un ElementTree de la stdlib: se serializa con su propio .write()
    svg = render_svg(_codigos(ted_xml, columnas), scale=escala, ratio=ratio)
    buf = BytesIO()
    svg.write(buf, xml_declaration=True, encoding="utf-8")
    return buf.getvalue()
