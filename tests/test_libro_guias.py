"""Libro de Guias de Despacho (LibroGuia) y anulacion de guias ya enviadas."""
from __future__ import annotations

from datetime import date

import pytest
from conftest import caf_de_prueba, emitir_dte
from lxml import etree

from sii_conector.errors import SolicitudInvalida
from sii_conector.models import Envio, EstadoDte, EstadoEnvio, EstadoFolio, Folio
from sii_conector.services import emision
from sii_conector.services import folios as svc_folios
from sii_conector.services import libro_guias as svc
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.validar import chequeos_previos, validar

NS = f"{{{SIIDTE_NS}}}"
XSD = "src/sii_toolkit/xsd"


@pytest.fixture()
def con_guias(db, empresa):
    svc_folios.registrar_caf(db, empresa, caf_de_prueba(52, 501, 530))
    db.commit()
    return empresa


def guia(db, venta, indicador: int = 1, **cambios):
    return emitir_dte(db, {**venta, "tipo_dte": 52, "forma_pago": None,
                           "indicador_traslado": indicador, **cambios})


def marcar_enviado(db, dte, track_id: str = "123456"):
    """Simula que el sobre del documento ya llego al SII."""
    sobre = Envio(cliente_id=dte.cliente_id, empresa_id=dte.empresa_id, tipo_sobre="EnvioDTE",
                  nro_documentos=1, xml=b"<x/>", hash="h" * 64, track_id=track_id,
                  estado=EstadoEnvio.ENVIADO.value)
    db.add(sobre)
    db.flush()
    dte.envio_id = sobre.id
    dte.estado = EstadoDte.ENVIADO.value
    db.flush()
    return sobre


def detalle_por_folio(xml: bytes) -> dict[int, etree._Element]:
    raiz = etree.fromstring(xml)
    return {int(d.findtext(f"{NS}Folio")): d for d in raiz.iter(f"{NS}Detalle")}


def test_libro_del_periodo_valida_y_cuadra(db, con_guias, venta):
    venta_ = guia(db, venta, 1)                       # guia de venta, se factura
    interna = guia(db, venta, 5)                      # traslado interno
    sin_enviar = guia(db, venta, 1, encolar=False)    # se anula antes de llegar al SII
    enviada = guia(db, venta, 1)                      # se anula despues de llegar al SII
    emision.anular_dte(db, sin_enviar.id, "error de digitacion", sin_enviar.cliente_id)
    marcar_enviado(db, enviada)
    emision.anular_dte(db, enviada.id, "la mercaderia no salio", enviada.cliente_id)
    factura = emitir_dte(db, {**venta, "referencias": [
        {"tipo_documento": "52", "folio": str(venta_.folio), "razon": "Guia de despacho"}]})

    periodo = date.today().strftime("%Y-%m")
    sobre = svc.generar_libro_guias(db, con_guias.rut, periodo, 9001, con_guias.cliente_id)

    assert sobre.tipo_sobre == "LibroGuia"
    assert sobre.canal == "dte"
    assert sobre.estado == EstadoEnvio.SIMULADO.value
    assert chequeos_previos(sobre.xml) == []
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores

    raiz = etree.fromstring(sobre.xml)
    car = raiz.find(f".//{NS}Caratula")
    assert car.findtext(f"{NS}TipoLibro") == "ESPECIAL"
    assert car.findtext(f"{NS}FolioNotificacion") == "9001"
    assert car.findtext(f"{NS}PeriodoTributario") == periodo

    res = raiz.find(f".//{NS}ResumenPeriodo")
    assert res.findtext(f"{NS}TotFolAnulado") == "1"
    assert res.findtext(f"{NS}TotGuiaAnulada") == "1"
    assert res.findtext(f"{NS}TotGuiaVenta") == "1"
    assert res.findtext(f"{NS}TotMntGuiaVta") == str(venta_.mnt_total)
    tras = res.find(f"{NS}TotTraslado")
    assert (tras.findtext(f"{NS}TpoTraslado"), tras.findtext(f"{NS}CantGuia")) == ("5", "1")

    det = detalle_por_folio(sobre.xml)
    assert det[venta_.folio].findtext(f"{NS}TpoOper") == "1"
    assert det[venta_.folio].findtext(f"{NS}TpoDocRef") == "33"
    assert det[venta_.folio].findtext(f"{NS}FolioDocRef") == str(factura.folio)
    assert det[interna.folio].findtext(f"{NS}TpoOper") == "5"
    assert det[interna.folio].find(f"{NS}TpoDocRef") is None
    assert det[sin_enviar.folio].findtext(f"{NS}Anulado") == "1"
    assert det[sin_enviar.folio].find(f"{NS}MntTotal") is None
    assert det[enviada.folio].findtext(f"{NS}Anulado") == "2"


def test_guia_enviada_se_anula_sin_liberar_ni_anular_el_folio(db, con_guias, venta):
    g = guia(db, venta)
    marcar_enviado(db, g)
    anulada = emision.anular_dte(db, g.id, "no se despacho", g.cliente_id)

    assert anulada.estado == EstadoDte.ANULADO.value
    assert "Libro de Guias" in anulada.glosa_sii
    folio = db.query(Folio).filter(Folio.tipo_dte == 52, Folio.folio == g.folio).one()
    assert folio.estado == EstadoFolio.EMITIDO.value


def test_factura_enviada_sigue_exigiendo_nota_de_credito(db, con_guias, venta):
    f = emitir_dte(db, venta)
    marcar_enviado(db, f)
    with pytest.raises(SolicitudInvalida, match="nota de credito"):
        emision.anular_dte(db, f.id, "x", f.cliente_id)


def test_libro_sin_guias_es_valido(db, con_guias):
    sobre = svc.generar_libro_guias(db, con_guias.rut, "2026-01", 1, con_guias.cliente_id)
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    assert sobre.nro_documentos == 0


def test_periodo_invalido_o_futuro(db, con_guias):
    with pytest.raises(SolicitudInvalida, match="Periodo"):
        svc.generar_libro_guias(db, con_guias.rut, "2026-13", 1, con_guias.cliente_id)
    with pytest.raises(SolicitudInvalida, match="futuro"):
        svc.generar_libro_guias(db, con_guias.rut, "2999-01", 1, con_guias.cliente_id)


def test_endpoint_libro_guias(cliente, db, con_guias, venta):
    guia(db, venta)
    db.commit()
    r = cliente.post("/v1/libros/guias", json={"empresa_rut": con_guias.rut,
                                                "periodo": date.today().strftime("%Y-%m"),
                                                "folio_notificacion": 77})
    assert r.status_code == 200, r.text
    assert r.json()["tipo_sobre"] == "LibroGuia"
    r = cliente.post("/v1/libros/guias", json={"empresa_rut": con_guias.rut, "periodo": "26-1",
                                                "folio_notificacion": 77})
    assert r.status_code == 422


def test_libro_solo_con_los_folios_pedidos(db, con_guias, venta):
    """El libro del set lleva solo sus guias, no las de un intento anterior del mismo periodo."""
    guia(db, venta, 1)
    del_set = [guia(db, venta, 5), guia(db, venta, 1)]
    periodo = date.today().strftime("%Y-%m")
    folios = [g.folio for g in del_set]
    sobre = svc.generar_libro_guias(db, con_guias.rut, periodo, 3, con_guias.cliente_id, folios=folios)
    assert sorted(detalle_por_folio(sobre.xml)) == sorted(folios)
    with pytest.raises(SolicitudInvalida, match="999"):
        svc.generar_libro_guias(db, con_guias.rut, periodo, 3, con_guias.cliente_id, folios=[999])


def test_guia_sin_precios_informa_la_cantidad(db, con_guias, venta):
    """Un traslado interno no tiene precio, pero el SII necesita saber cuanto se mueve."""
    d = guia(db, venta, 5, detalle=[{"nombre": "ITEM 1", "cantidad": 69, "precio": 0, "unidad": "KG"}])
    linea = etree.fromstring(d.xml).find(f".//{NS}Detalle")
    assert linea.findtext(f"{NS}QtyItem") == "69"
    assert linea.findtext(f"{NS}UnmdItem") == "KG"
    assert linea.find(f"{NS}PrcItem") is None
    assert linea.findtext(f"{NS}MontoItem") == "0"
    ok, errores = validar(d.xml, XSD, xsd="DTE_v10.xsd")
    assert ok, errores
