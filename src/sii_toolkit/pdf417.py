"""Generación del código de barras PDF417 del timbre (representación impresa).

Reglas del SII (Instructivo técnico, A.2.5):
  - Contenido: el string <TED>...</TED> completo, en bytes ISO-8859-1, modo BINARIO (Byte Compaction).
  - Error Correction Level 5.
  - X-dim mínimo 6,7 mils; relación alto/ancho de fila 3:1; sin truncar; quiet zone 0,25".
  - Tamaño impreso máximo recomendado: 3 cm de alto x 9 cm de ancho; impresión a 300 dpi, negro.

Dependencia opcional:  pip install pdf417gen pillow
"""
from __future__ import annotations

from lxml import etree

from .ted import ted_para_pdf417


def generar_pdf417_png(ted: etree._Element, ruta_png: str, columns: int = 15, scale: int = 3, ratio: int = 3) -> str:
    try:
        from pdf417gen import encode, render_image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Instale pdf417gen y pillow: pip install pdf417gen pillow") from exc
    data = ted_para_pdf417(ted)          # bytes ISO-8859-1 -> pdf417gen usa byte compaction para bytes
    codes = encode(data, columns=columns, security_level=5)
    img = render_image(codes, scale=scale, ratio=ratio, padding=20)
    img.save(ruta_png)
    return ruta_png


def generar_pdf417_svg(ted: etree._Element, ruta_svg: str, columns: int = 15, scale: int = 3, ratio: int = 3) -> str:
    try:
        from pdf417gen import encode, render_svg
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Instale pdf417gen: pip install pdf417gen") from exc
    data = ted_para_pdf417(ted)
    codes = encode(data, columns=columns, security_level=5)
    svg = render_svg(codes, scale=scale, ratio=ratio)
    svg.write(ruta_svg)
    return ruta_svg
