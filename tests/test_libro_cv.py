"""Libros de Compras y Ventas (IECV): el set de libros de la certificación."""
from __future__ import annotations

from datetime import date

import pytest
from conftest import emitir_dte
from lxml import etree

from sii_conector.errors import SolicitudInvalida
from sii_conector.models import EstadoEnvio
from sii_conector.schemas import LibroComprasIn
from sii_conector.services import libro_cv as svc
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.validar import chequeos_previos, validar

NS = f"{{{SIIDTE_NS}}}"
XSD = "src/sii_toolkit/xsd"
PERIODO = date.today().strftime("%Y-%m")
HOY = date.today().isoformat()


def totales(xml: bytes) -> dict[str, etree._Element]:
    raiz = etree.fromstring(xml)
    return {t.findtext(f"{NS}TpoDoc"): t for t in raiz.iter(f"{NS}TotalesPeriodo")}


def test_libro_de_ventas_con_los_documentos_del_set(db, empresa, venta):
    f1 = emitir_dte(db, venta)
    f2 = emitir_dte(db, {**venta, "detalle": [
        {"nombre": "Afecto", "cantidad": 2, "precio": 1000},
        {"nombre": "Exento", "cantidad": 1, "precio": 500, "exento": True}]})
    nc = emitir_dte(db, {**venta, "tipo_dte": 61, "forma_pago": None, "referencias": [
        {"tipo_documento": "33", "folio": str(f1.folio), "codigo": 1, "razon": "Anula"}]})
    emitir_dte(db, venta)                         # no es del set: no va

    sobre = svc.generar_libro_ventas(db, empresa.rut, PERIODO, 1, empresa.cliente_id,
                                     [(33, f1.folio), (33, f2.folio), (61, nc.folio)])

    assert sobre.tipo_sobre == "LibroCompraVenta"
    assert sobre.estado == EstadoEnvio.SIMULADO.value
    assert chequeos_previos(sobre.xml) == []
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    raiz = etree.fromstring(sobre.xml)
    car = raiz.find(f".//{NS}Caratula")
    assert car.findtext(f"{NS}TipoOperacion") == "VENTA"
    assert car.findtext(f"{NS}TipoLibro") == "ESPECIAL"
    assert car.findtext(f"{NS}FolioNotificacion") == "1"
    assert [d.findtext(f"{NS}NroDoc") for d in raiz.iter(f"{NS}Detalle")] == [
        str(f1.folio), str(f2.folio), str(nc.folio)]
    t = totales(sobre.xml)
    assert t["33"].findtext(f"{NS}TotDoc") == "2"
    assert t["33"].findtext(f"{NS}TotMntExe") == "500"
    assert t["33"].findtext(f"{NS}TotMntNeto") == str(f1.mnt_neto + f2.mnt_neto)
    assert t["33"].findtext(f"{NS}TotMntTotal") == str(f1.mnt_total + f2.mnt_total)
    assert t["61"].findtext(f"{NS}TotMntTotal") == str(nc.mnt_total)


def test_un_documento_en_cero_informa_sus_montos(db, empresa, venta):
    """El SII rechazo el libro 266205986: "Falta [MntNeto MntExe MntIVA]" en las notas que van en cero."""
    f = emitir_dte(db, venta)
    nc = emitir_dte(db, {**venta, "tipo_dte": 61, "forma_pago": None,
                         "detalle": [{"nombre": "Afecto", "cantidad": 1, "precio": 0}],
                         "referencias": [{"tipo_documento": "33", "folio": str(f.folio), "codigo": 2,
                                          "razon": "CORRIGE GIRO"}]})
    assert nc.mnt_total == 0
    sobre = svc.generar_libro_ventas(db, empresa.rut, PERIODO, 1, empresa.cliente_id, [(33, f.folio), (61, nc.folio)])
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    detalle = {d.findtext(f"{NS}TpoDoc"): d for d in etree.fromstring(sobre.xml).iter(f"{NS}Detalle")}
    assert [detalle["61"].findtext(f"{NS}{c}") for c in ("TasaImp", "MntNeto", "MntIVA", "MntTotal")] == ["0"] * 4
    assert detalle["33"].findtext(f"{NS}MntNeto") == str(f.mnt_neto)
    assert totales(sobre.xml)["61"].findtext(f"{NS}TotMntTotal") == "0"


def test_libro_de_ventas_rechaza_un_documento_que_no_existe(db, empresa):
    with pytest.raises(SolicitudInvalida):
        svc.generar_libro_ventas(db, empresa.rut, PERIODO, 1, empresa.cliente_id, [(33, 999)])


def set_de_compras() -> LibroComprasIn:
    """El set de libro de compras típico de la certificación."""
    return LibroComprasIn.model_validate({
        "empresa_rut": "76000000-0", "periodo": PERIODO, "folio_notificacion": 2, "fct_prop": 0.60,
        "detalles": [
            {"tipo_doc": 30, "folio": 234, "fecha": HOY, "rut": "11111111-1", "monto_neto": 25217, "iva": 4791},
            {"tipo_doc": 33, "folio": 32, "fecha": HOY, "rut": "22222222-2", "monto_exento": 9063,
             "monto_neto": 7134, "iva": 1355},
            {"tipo_doc": 30, "folio": 781, "fecha": HOY, "rut": "11111111-1", "monto_neto": 29833,
             "iva_uso_comun": 5668},
            {"tipo_doc": 60, "folio": 451, "fecha": HOY, "rut": "11111111-1", "monto_neto": 2744, "iva": 521,
             "tipo_doc_ref": 30, "folio_ref": 234},
            {"tipo_doc": 33, "folio": 67, "fecha": HOY, "rut": "22222222-2", "monto_neto": 10285,
             "iva_no_recuperable": [{"codigo": 4, "monto": 1954}]},
            {"tipo_doc": 46, "folio": 9, "fecha": HOY, "rut": "33333333-3", "monto_neto": 9704, "iva": 1844,
             "otros_impuestos": [{"codigo": 15, "tasa": 19, "monto": 1844}], "iva_retenido_total": 1844},
            {"tipo_doc": 60, "folio": 211, "fecha": HOY, "rut": "22222222-2", "monto_neto": 5028, "iva": 955,
             "tipo_doc_ref": 33, "folio_ref": 32},
        ]})


def test_libro_de_compras_del_set(db, empresa):
    datos = set_de_compras()
    sobre = svc.generar_libro_compras(db, empresa.rut, PERIODO, 2, empresa.cliente_id,
                                      [d.a_libro() for d in datos.detalles], datos.fct_prop)

    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    assert etree.fromstring(sobre.xml).findtext(f".//{NS}TipoOperacion") == "COMPRA"
    t = totales(sobre.xml)
    assert t["30"].findtext(f"{NS}TotDoc") == "2"
    assert t["30"].findtext(f"{NS}TotIVAUsoComun") == "5668"
    assert t["30"].findtext(f"{NS}FctProp") == "0.600"
    assert t["30"].findtext(f"{NS}TotCredIVAUsoComun") == "3401"
    assert t["30"].findtext(f"{NS}TotMntTotal") == str(25217 + 4791 + 29833 + 5668)
    no_rec = t["33"].find(f"{NS}TotIVANoRec")
    assert no_rec.findtext(f"{NS}CodIVANoRec") == "4" and no_rec.findtext(f"{NS}TotMntIVANoRec") == "1954"
    assert t["33"].findtext(f"{NS}TotMntTotal") == str(9063 + 7134 + 1355 + 10285 + 1954)
    assert t["46"].findtext(f"{NS}TotIVARetTotal") == "1844"
    assert t["46"].findtext(f"{NS}TotMntTotal") == "9704"
    assert t["60"].findtext(f"{NS}TotMntTotal") == str(2744 + 521 + 5028 + 955)


def test_iva_uso_comun_sin_factor_se_rechaza(db, empresa):
    datos = set_de_compras()
    with pytest.raises(SolicitudInvalida, match="proporcionalidad"):
        svc.generar_libro_compras(db, empresa.rut, PERIODO, 2, empresa.cliente_id,
                                  [d.a_libro() for d in datos.detalles], None)


def test_endpoints_de_libros(cliente, empresa):
    r = cliente.post("/v1/libros/compras", json=set_de_compras().model_dump(mode="json"))
    assert r.status_code == 200, r.text
    assert r.json()["tipo_sobre"] == "LibroCompraVenta"
    r = cliente.post("/v1/libros/ventas", json={"empresa_rut": empresa.rut, "periodo": PERIODO,
                                                "folio_notificacion": 1, "documentos": [{"tipo_dte": 33, "folio": 5}]})
    assert r.status_code in (400, 404, 422), r.text
