"""Compras: factura de compra (46) con retencion de IVA, lectura del RCV y aceptacion/reclamo."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from conftest import caf_de_prueba, emitir_dte
from lxml import etree

from sii_conector.services import folios as svc_folios
from sii_toolkit import rcv, reclamo
from sii_toolkit.config import CERTIFICACION, SIIDTE_NS
from sii_toolkit.validar import validar

NS = f"{{{SIIDTE_NS}}}"
XSD = "src/sii_toolkit/xsd"


@pytest.fixture()
def con_caf_46(db, empresa):
    svc_folios.registrar_caf(db, empresa, caf_de_prueba(46, 1, 10))
    db.commit()
    return empresa


def _compra(venta: dict, **cambios) -> dict:
    datos = {**venta, "tipo_dte": 46,
             "receptor": {**venta["receptor"], "rut": "11111111-1", "razon_social": "VENDEDOR SIN INICIO"}}
    datos.update(cambios)
    return datos


def test_factura_compra_retiene_todo_el_iva(db, con_caf_46, venta):
    dte = emitir_dte(db, _compra(venta))

    assert dte.tipo_dte == 46
    # Se le paga al vendedor solo el neto: el IVA lo entera el comprador.
    assert (dte.mnt_neto, dte.iva, dte.mnt_total) == (100000, 19000, 100000)
    raiz = etree.fromstring(dte.xml)
    tot = raiz.find(f"{NS}Documento/{NS}Encabezado/{NS}Totales")
    assert tot.findtext(f"{NS}ImptoReten/{NS}TipoImp") == "15"
    assert tot.findtext(f"{NS}ImptoReten/{NS}TasaImp") == "19"
    assert tot.findtext(f"{NS}ImptoReten/{NS}MontoImp") == "19000"
    assert raiz.findtext(f"{NS}Documento/{NS}Detalle/{NS}CodImpAdic") == "15"
    ok, errores = validar(dte.xml, XSD, "DTE_v10.xsd")
    assert ok, errores


def test_factura_compra_linea_exenta_no_retiene(db, con_caf_46, venta):
    detalle = venta["detalle"] + [{"nombre": "Flete", "cantidad": 1, "precio": 5000, "exento": True}]
    dte = emitir_dte(db, _compra(venta, detalle=detalle))

    assert (dte.mnt_neto, dte.mnt_exe, dte.iva, dte.mnt_total) == (100000, 5000, 19000, 105000)
    raiz = etree.fromstring(dte.xml)
    codigos = [d.findtext(f"{NS}CodImpAdic") for d in raiz.iter(f"{NS}Detalle")]
    assert codigos == ["15", None]


def test_factura_compra_sin_retencion(db, con_caf_46, venta):
    dte = emitir_dte(db, _compra(venta, retencion_iva="ninguna"))
    assert dte.mnt_total == 119000
    assert etree.fromstring(dte.xml).find(f".//{NS}ImptoReten") is None


def test_retencion_solo_en_factura_de_compra(venta):
    from pydantic import ValidationError

    from sii_conector.schemas import EmitirDteIn
    with pytest.raises(ValidationError):
        EmitirDteIn(**{**venta, "retencion_iva": "total"})


def test_nota_de_credito_sobre_factura_de_compra_retiene_el_iva(db, con_caf_46, venta):
    """La NC que ajusta una factura de compra la emite el comprador, con la misma retención."""
    f46 = emitir_dte(db, _compra(venta))
    nc = emitir_dte(db, _compra(venta, tipo_dte=61, forma_pago=None, retencion_iva="total",
                                detalle=[{"nombre": "Devolución", "cantidad": 1, "precio": 30000}],
                                referencias=[{"tipo_documento": "46", "folio": str(f46.folio), "codigo": 3,
                                              "razon": "DEVOLUCION DE MERCADERIA"}]))

    assert (nc.mnt_neto, nc.iva, nc.mnt_total) == (30000, 5700, 30000)
    raiz = etree.fromstring(nc.xml)
    assert raiz.findtext(f".//{NS}ImptoReten/{NS}TipoImp") == "15"
    ok, errores = validar(nc.xml, XSD, "DTE_v10.xsd")
    assert ok, errores


# ------------------------------------------------------------------ RCV
FILA_RCV = {
    "detRutDoc": 76101889, "detDvDoc": "2", "detRznSoc": "FERRE CENTER L  ", "detNroDoc": 132072,
    "detFchDoc": "11/12/2026", "detFecRecepcion": "11/12/2026 20:15:19", "detFecAcuse": None,
    "detFecReclamado": None, "detMntExe": 0, "detMntNeto": 19380, "detMntIVA": 3682, "detMntIVANoRec": 0,
    "detMntTotal": 23062, "detTipoDocRef": 0, "detFolioDocRef": None, "detEventoReceptor": "P",
    "detEventoReceptorLeyenda": "Forma de pago contado", "totalDtoiMontoImp": 0,
}


def test_rcv_normaliza_fila():
    f = rcv._fila(FILA_RCV, 33, "REGISTRO")
    assert f["rut_emisor"] == "76101889-2"
    assert f["razon_social"] == "FERRE CENTER L"
    assert (f["folio"], f["fecha_emision"], f["fecha_recepcion"]) == (132072, "2026-12-11", "2026-12-11T20:15:19")
    assert (f["monto_neto"], f["monto_iva"], f["monto_total"]) == (19380, 3682, 23062)
    assert f["tipo_doc_referencia"] is None
    assert rcv._fila({**FILA_RCV, "totalDtoiMontoImp": 3042}, 33, "REGISTRO")["monto_otros_impuestos"] == 3042


def test_rcv_recorre_estados_y_tipos(monkeypatch):
    llamadas = []

    def falso(token, operacion, datos, timeout=60):
        llamadas.append((operacion, datos.get("estadoContab"), datos.get("codTipoDoc")))
        if operacion == "getResumen":
            if datos["estadoContab"] == "PENDIENTE":
                return {"data": [{"rsmnTipoDocInteger": 33, "rsmnTotDoc": 1, "rsmnMntTotal": 23062}]}
            return {"data": []}
        return {"data": [FILA_RCV]}

    monkeypatch.setattr(rcv, "_llamar", falso)
    filas = rcv.compras_del_periodo("TOK", "78510795-0", "2026-12")
    assert [f["estado"] for f in filas] == ["PENDIENTE"]
    assert ("getDetalleCompra", "PENDIENTE", "33") in llamadas
    assert all(op == "getResumen" for op, est, _ in llamadas if est != "PENDIENTE")


def test_plazo_de_reclamo_de_una_pendiente():
    from sii_conector.services.compras import _plazo

    fila = {"estado": "PENDIENTE", "fecha_recepcion": (datetime.now() - timedelta(days=3)).isoformat()}
    _plazo(fila)
    assert fila["dias_para_reclamar"] == 5
    registrada = {"estado": "REGISTRO", "fecha_recepcion": "2026-12-01T10:00:00"}
    _plazo(registrada)
    assert registrada["dias_para_reclamar"] is None


# ------------------------------------------------------------------ reclamos
class _Resp:
    def __init__(self, xml: str):
        self.content = xml.encode()
        self.text = xml
        self.status_code = 200


def test_reclamo_arma_el_sobre_y_lee_eventos(monkeypatch):
    enviado = {}
    respuesta = (
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        '<ns2:ingresarAceptacionReclamoDocResponse xmlns:ns2="http://ws.registroreclamodte.diii.sdi.sii.cl">'
        "<return><codResp>0</codResp><descResp>Accion Completada OK</descResp>"
        "<listaEventosDoc><codEvento>ACD</codEvento><descEvento>Acepta Contenido del Documento</descEvento>"
        "<rutResponsable>78510795</rutResponsable><dvResponsable>0</dvResponsable>"
        "<fechaEvento>13-12-2026 23:50:01</fechaEvento></listaEventosDoc></return>"
        "</ns2:ingresarAceptacionReclamoDocResponse></soap:Body></soap:Envelope>"
    )

    def post(url, data, timeout, headers):
        enviado.update(url=url, data=data.decode(), headers=headers)
        return _Resp(respuesta)

    monkeypatch.setattr(reclamo.requests, "post", post)
    res = reclamo.ingresar_accion(CERTIFICACION, "TOK", "76101889-2", 33, 132072, "ACD")

    assert enviado["url"] == "https://ws2.sii.cl/WSREGISTRORECLAMODTECERT/registroreclamodteservice"
    assert enviado["headers"]["Cookie"] == "TOKEN=TOK"
    for frag in ("<rutEmisor>76101889</rutEmisor>", "<dvEmisor>2</dvEmisor>", "<tipoDoc>33</tipoDoc>",
                 "<folio>132072</folio>", "<accionDoc>ACD</accionDoc>"):
        assert frag in enviado["data"]
    assert res["codigo"] == 0
    assert res["eventos"][0]["codigo"] == "ACD"
    assert res["eventos"][0]["rut_responsable"] == "78510795-0"


def test_reclamo_rechaza_accion_desconocida():
    with pytest.raises(ValueError):
        reclamo.ingresar_accion(CERTIFICACION, "TOK", "76101889-2", 33, 1, "XXX")


def test_rcv_sin_datos_no_es_error(monkeypatch):
    class R:
        status_code = 200
        def json(self):
            return {"data": None, "respEstado": {"codRespuesta": 3, "msgeRespuesta": None}}
    monkeypatch.setattr(rcv.requests, "post", lambda *a, **k: R())
    assert rcv.resumen_compras("TOK", "78510795-0", "2026-11") == []


def test_rcv_ventas_usa_rut_receptor(monkeypatch):
    def falso(token, operacion, datos, timeout=60):
        if operacion == "getResumen":
            assert datos["operacion"] == "VENTA"
            return {"data": [{"rsmnTipoDocInteger": 33, "rsmnTotDoc": 1, "rsmnMntTotal": 23062}]}
        assert operacion == "getDetalleVenta"
        return {"data": [FILA_RCV]}

    monkeypatch.setattr(rcv, "_llamar", falso)
    filas = rcv.ventas_del_periodo("TOK", "78510795-0", "2026-12")
    assert filas[0]["rut_receptor"] == "76101889-2"
    assert "rut_emisor" not in filas[0]
