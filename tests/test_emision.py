"""Emision: totales, timbre, firma y validacion contra los XSD oficiales del SII."""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from conftest import emitir_dte
from lxml import etree

from sii_conector.errors import SolicitudInvalida
from sii_conector.models import Canal, EstadoDte, EstadoFolio, Folio
from sii_conector.schemas import EmitirDteIn
from sii_conector.services import emision
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.firma import verificar
from sii_toolkit.ted import verificar_ted
from sii_toolkit.validar import validar

NS = f"{{{SIIDTE_NS}}}"
DSIG = "{http://www.w3.org/2000/09/xmldsig#}"
XSD = "src/sii_toolkit/xsd"


def emitir(db, venta: dict, **cambios):
    return emitir_dte(db, {**venta, **cambios})


def test_factura_afecta_totales_y_estructura(db, empresa, venta):
    dte = emitir(db, venta)

    assert dte.tipo_dte == 33
    assert dte.folio == 1
    assert (dte.mnt_neto, dte.iva, dte.mnt_total) == (100000, 19000, 119000)
    assert dte.canal == Canal.DTE.value
    assert dte.estado == EstadoDte.ENCOLADO.value
    assert len(dte.hash_documento) == 64

    # el folio queda EMITIDO y apuntando al documento
    folio = db.query(Folio).filter(Folio.tipo_dte == 33, Folio.folio == 1).one()
    assert folio.estado == EstadoFolio.EMITIDO.value
    assert folio.dte_id == dte.id

    # XML: declaracion ISO-8859-1 y raiz <DTE>
    assert dte.xml.startswith(b'<?xml version="1.0" encoding="ISO-8859-1"?>')
    raiz = etree.fromstring(dte.xml)
    assert raiz.tag == NS + "DTE"
    assert raiz.findtext(f"{NS}Documento/{NS}Encabezado/{NS}IdDoc/{NS}Folio") == "1"
    assert raiz.findtext(f"{NS}Documento/{NS}Encabezado/{NS}Emisor/{NS}RznSoc") == "EMPRESA DE PRUEBA SPA"


def test_firma_y_timbre_validan(db, empresa, venta):
    dte = emitir(db, venta)
    raiz = etree.fromstring(dte.xml)
    documento = raiz.find(NS + "Documento")

    ok, msg = verificar(raiz.find(DSIG + "Signature"), documento)
    assert ok, f"firma invalida: {msg}"

    ok, msg = verificar_ted(documento.find(NS + "TED"))
    assert ok, f"timbre invalido: {msg}"


def test_valida_contra_xsd_oficial(db, empresa, venta):
    dte = emitir(db, venta)
    ok, errores = validar(dte.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores


def test_idempotencia_no_consume_otro_folio(db, empresa, venta):
    primero = emitir(db, venta, idempotency_key="venta-9001")
    segundo = emitir(db, venta, idempotency_key="venta-9001")
    assert primero.id == segundo.id
    assert primero.folio == segundo.folio == 1
    disponibles = db.query(Folio).filter(
        Folio.tipo_dte == 33, Folio.estado == EstadoFolio.DISPONIBLE.value
    ).count()
    assert disponibles == 99


def test_folios_distintos_sin_idempotencia(db, empresa, venta):
    a = emitir(db, venta)
    b = emitir(db, venta)
    assert (a.folio, b.folio) == (1, 2)


def test_boleta_precios_brutos(db, empresa, venta):
    dte = emitir(
        db,
        venta,
        tipo_dte=39,
        forma_pago=None,
        detalle=[{"nombre": "Cafe", "cantidad": 2, "precio": 1500}],
    )
    assert dte.canal == Canal.BOLETA.value
    assert dte.mnt_total == 3000              # el precio de la boleta ya incluye IVA
    assert dte.mnt_neto + dte.iva == 3000
    assert dte.folio == 101                   # usa el CAF del tipo 39
    # Una boleta NO valida contra DTE_v10.xsd (ese esquema no admite el tipo 39): su esquema es
    # EnvioBOLETA_v11, y la emision ya la valido dentro de un sobre desechable. Ver test_sobres.
    ok, _ = validar(dte.xml, XSD, xsd="DTE_v10.xsd")
    assert not ok


def test_item_exento_va_a_monto_exento(db, empresa, venta):
    dte = emitir(
        db,
        venta,
        detalle=[
            {"nombre": "Servicio afecto", "cantidad": 1, "precio": 50000},
            {"nombre": "Servicio exento", "cantidad": 1, "precio": 30000, "exento": True},
        ],
    )
    assert dte.mnt_neto == 50000
    assert dte.mnt_exe == 30000
    assert dte.iva == 9500
    assert dte.mnt_total == 89500


def test_nota_de_credito_exige_referencia(db, empresa, venta):
    with pytest.raises(ValueError, match="Referencia"):
        EmitirDteIn(**{**venta, "tipo_dte": 61})


def test_nota_de_credito_con_referencia(db, empresa, venta):
    factura = emitir(db, venta)
    nc = emitir(
        db,
        venta,
        tipo_dte=61,
        referencias=[
            {
                "tipo_documento": "33",
                "folio": str(factura.folio),
                "fecha": factura.fecha_emision.isoformat(),
                "codigo": 1,
                "razon": "Anula factura",
            }
        ],
    )
    assert nc.folio == 301
    ok, errores = validar(nc.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores
    raiz = etree.fromstring(nc.xml)
    assert raiz.findtext(f".//{NS}Referencia/{NS}CodRef") == "1"
    assert raiz.findtext(f".//{NS}Referencia/{NS}FchRef") == factura.fecha_emision.isoformat()


def test_nota_de_credito_que_corrige_texto_va_en_cero_y_valida(db, empresa, venta):
    """CodRef 2: linea sin precio (el XSD exige PrcItem > 0) y MontoItem 0. Total del DTE: 0."""
    factura = emitir(db, venta)
    nc = emitir(
        db,
        venta,
        tipo_dte=61,
        detalle=[{"nombre": "Corrige giro del receptor", "cantidad": 1, "precio": 0, "monto": 0}],
        referencias=[{"tipo_documento": "33", "folio": str(factura.folio), "codigo": 2,
                      "razon": "Corrige giro del receptor"}],
    )
    ok, errores = validar(nc.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores
    raiz = etree.fromstring(nc.xml)
    item = raiz.find(f".//{NS}Detalle")
    assert item.find(f"{NS}PrcItem") is None and item.find(f"{NS}QtyItem") is None
    assert item.findtext(f"{NS}MontoItem") == "0"
    assert raiz.findtext(f".//{NS}Referencia/{NS}CodRef") == "2"
    assert nc.mnt_total == 0


def test_referencia_set_de_pruebas(db, empresa, venta):
    """Caso de certificacion: cada documento del set lleva Referencia TpoDocRef=SET."""
    dte = emitir(
        db,
        venta,
        referencias=[{"tipo_documento": "SET", "folio": "1", "razon": "CASO 1234-1"}],
    )
    ok, errores = validar(dte.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores
    assert etree.fromstring(dte.xml).findtext(f".//{NS}Referencia/{NS}TpoDocRef") == "SET"


def test_descuento_global(db, empresa, venta):
    dte = emitir(
        db,
        venta,
        descuentos_globales=[{"tipo": "D", "glosa": "Descuento comercial", "valor_tipo": "%", "valor": 10}],
    )
    assert dte.mnt_neto == 90000
    assert dte.mnt_total == 107100
    ok, errores = validar(dte.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores


def test_fecha_futura_se_rechaza(db, empresa, venta):
    manana = (date.today() + timedelta(days=1)).isoformat()
    with pytest.raises(SolicitudInvalida, match="futura"):
        emitir(db, venta, fecha_emision=manana)


def test_rut_invalido_se_rechaza(venta):
    malo = {**venta, "receptor": {**venta["receptor"], "rut": "77777777-0"}}
    with pytest.raises(ValueError, match="digito verificador"):
        EmitirDteIn(**malo)


def test_sin_encolar_queda_generado(db, empresa, venta):
    dte = emitir(db, venta, encolar=False)
    assert dte.estado == EstadoDte.GENERADO.value


def test_anular_documento_no_enviado(db, empresa, venta):
    dte = emitir(db, venta, encolar=False)
    anulado = emision.anular_dte(db, dte.id, "error de digitacion", dte.cliente_id)
    assert anulado.estado == EstadoDte.ANULADO.value
    folio = db.query(Folio).filter(Folio.tipo_dte == 33, Folio.folio == dte.folio).one()
    assert folio.estado == EstadoFolio.ANULADO.value
