"""Datos del traslado en la guia de despacho (formato DTE 2.5, Res. Ex. SII 144/2026)."""
from __future__ import annotations

import pytest
from conftest import caf_de_prueba, emitir_dte
from lxml import etree
from pydantic import ValidationError

from sii_conector.schemas import TransporteIn
from sii_conector.services import folios as svc_folios
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.validar import validar

NS = f"{{{SIIDTE_NS}}}"
XSD = "src/sii_toolkit/xsd"
ENC = f"{NS}Documento/{NS}Encabezado"


@pytest.fixture()
def con_guias(db, empresa):
    svc_folios.registrar_caf(db, empresa, caf_de_prueba(52, 501, 530))
    db.commit()
    return empresa


TRANSPORTE = {
    "patente": "ABCD12",
    "patente_carro": "JK1234",
    "rut_transportista": "76.000.000-0",
    "rut_chofer": "11111111-1",
    "nombre_chofer": "Juan Perez",
    "direccion_destino": "Bodega B 456",
    "comuna_destino": "Quilicura",
    "ciudad_destino": "Santiago",
    "fecha_salida": "2026-11-20",
    "hora_salida": "08:30:00",
    "fecha_llegada": "2026-11-20",
}


def guia(db, venta, **cambios):
    return emitir_dte(db, {**venta, "tipo_dte": 52, "forma_pago": None, "indicador_traslado": 5,
                           "fecha_emision": "2026-11-20", **cambios})


def test_traslado_interno_con_transporte_valida_contra_xsd(db, con_guias, venta):
    dte = guia(db, venta, transporte=TRANSPORTE,
               origen={"direccion": "Bodega A 123", "comuna": "Pudahuel", "ciudad": "Santiago"})

    ok, errores = validar(dte.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores

    raiz = etree.fromstring(dte.xml)
    t = raiz.find(f"{ENC}/{NS}Transporte")
    assert [etree.QName(e).localname for e in t] == [
        "Patente", "PatenteCarro", "RUTTrans", "Chofer", "DirDest", "CmnaDest", "CiudadDest",
        "FchSalida", "HraSalida", "FchLlegada"]
    assert t.findtext(f"{NS}RUTTrans") == "76000000-0"
    assert t.findtext(f"{NS}Chofer/{NS}NombreChofer") == "Juan Perez"
    # Transporte va despues del Receptor y antes de Totales.
    hijos = [etree.QName(e).localname for e in raiz.find(ENC)]
    assert hijos.index("Receptor") < hijos.index("Transporte") < hijos.index("Totales")
    # El origen efectivo reemplaza la direccion de la empresa.
    assert raiz.findtext(f"{ENC}/{NS}Emisor/{NS}DirOrigen") == "Bodega A 123"
    assert raiz.findtext(f"{ENC}/{NS}Emisor/{NS}CmnaOrigen") == "Pudahuel"


def test_transporte_diferido_sin_chofer_valida(db, con_guias, venta):
    dte = guia(db, venta, transporte={"patente": "DIFERIDO", "direccion_destino": "Bodega B 456",
                                      "comuna_destino": "Quilicura", "fecha_salida": "2026-11-20"})

    ok, errores = validar(dte.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores
    t = etree.fromstring(dte.xml).find(f"{ENC}/{NS}Transporte")
    assert t.findtext(f"{NS}Patente") == "DIFERIDO"
    assert t.find(f"{NS}Chofer") is None


def test_chofer_exige_rut_y_nombre():
    with pytest.raises(ValidationError):
        TransporteIn(nombre_chofer="Juan Perez")


def test_rut_de_transportista_invalido_se_rechaza():
    with pytest.raises(ValidationError):
        TransporteIn(rut_transportista="76000000-9")
