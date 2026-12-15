"""El DTE declara ISO-8859-1 y sus bytes tienen que serlo: el SII lo lee así, y la firma y el timbre
se calcularon sobre esa codificación. Una "ñ" en UTF-8 (C3 B1) rompe el digest de la firma."""
from lxml import etree

from conftest import emitir_dte

NS = "{http://www.sii.cl/SiiDte}"


def _con_enie(venta: dict) -> dict:
    return {**venta, "detalle": [{"nombre": "Pañuelo AFECTO", "cantidad": 2, "precio": 7568}]}


def test_el_dte_guardado_esta_en_iso_8859_1(db, empresa, venta):
    dte = emitir_dte(db, _con_enie(venta))

    assert dte.xml.startswith(b'<?xml version="1.0" encoding="ISO-8859-1"?>')
    assert "Pañuelo".encode("iso-8859-1") in dte.xml
    assert "Pañuelo".encode("utf-8") not in dte.xml
    raiz = etree.fromstring(dte.xml)
    assert raiz.findtext(f"{NS}Documento/{NS}Detalle/{NS}NmbItem") == "Pañuelo AFECTO"


def test_la_descarga_devuelve_los_mismos_bytes(db, empresa, venta, cliente):
    dte = emitir_dte(db, _con_enie(venta))
    db.commit()

    r = cliente.get(f"/v1/dte/{dte.id}/xml")

    assert r.status_code == 200
    assert r.content == dte.xml
    assert "Pañuelo".encode("utf-8") not in r.content


def test_el_descuento_por_linea_informa_el_monto_que_valida_el_sii(db, empresa, venta):
    """Caso 5236802-2: el SII valida MontoItem = QtyItem * PrcItem - DescuentoMonto. Con solo
    DescuentoPct deja reparo "Valor Detalle Distinto a Precio * Cantidad" (folio 18)."""
    detalle = [
        # Como lo manda el ERP: porcentaje y el monto de la línea ya calculado.
        {"nombre": "Pañuelo AFECTO", "cantidad": 983, "precio": 7568, "descuento_pct": 12, "monto": 6546623},
        # Sin monto: lo calcula el conector.
        {"nombre": "ITEM 2 AFECTO", "cantidad": 936, "precio": 6613, "descuento_pct": 30},
    ]
    dte = emitir_dte(db, {**venta, "detalle": detalle})

    lineas = etree.fromstring(dte.xml).findall(f"{NS}Documento/{NS}Detalle")
    for d in lineas:
        bruto = int(d.findtext(f"{NS}QtyItem")) * int(d.findtext(f"{NS}PrcItem"))
        assert bruto - int(d.findtext(f"{NS}DescuentoMonto")) == int(d.findtext(f"{NS}MontoItem"))
    assert [d.findtext(f"{NS}DescuentoMonto") for d in lineas] == ["892721", "1856930"]
    assert [d.findtext(f"{NS}MontoItem") for d in lineas] == ["6546623", "4332838"]
    assert dte.mnt_neto == 10879461
