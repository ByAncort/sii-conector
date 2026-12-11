"""Reenvio de un documento rechazado: mismo folio y timbre, firma nueva, sobre nuevo."""
from __future__ import annotations

import pytest
from conftest import emitir_dte
from lxml import etree

from sii_conector.config import settings
from sii_conector.errors import SolicitudInvalida
from sii_conector.models import Dte, EstadoDte, EstadoEnvio
from sii_conector.services import emision, estados, sobres
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.firma import verificar

NS = f"{{{SIIDTE_NS}}}"
DSIG = "{http://www.w3.org/2000/09/xmldsig#}"


def consultar(db, sobre, monkeypatch, aceptados, rechazados):
    monkeypatch.setattr(settings, "envio_habilitado", True)
    monkeypatch.setattr(estados, "obtener_token", lambda *_a: "t")
    monkeypatch.setattr(estados.envio_sii, "estado_envio", lambda *_a: {
        "ESTADO": "EPR", "ACEPTADOS": str(aceptados), "RECHAZADOS": str(rechazados), "REPAROS": "0"})
    sobre.track_id = "123"
    sobre.estado = EstadoEnvio.ENVIADO.value
    for d in db.query(Dte).filter(Dte.envio_id == sobre.id):
        d.estado = EstadoDte.ENVIADO.value
    db.flush()
    estados.consultar_envio(db, sobre)
    monkeypatch.setattr(settings, "envio_habilitado", False)


def test_rechazado_se_reenvia_con_el_mismo_folio(db, empresa, venta, monkeypatch):
    dte = emitir_dte(db, venta)
    folio, ted, hash_anterior = dte.folio, dte.ted, dte.hash_documento
    sobre = sobres.procesar_cola(db)["envios"][0]
    consultar(db, sobre, monkeypatch, 0, 1)
    assert dte.estado == EstadoDte.RECHAZADO.value
    assert sobre.estado == EstadoEnvio.RECHAZADO.value

    # Los documentos ya rechazados traian la firma antigua, con xmlns:xsi declarado en el <DTE>.
    dte.xml = dte.xml.replace(
        b"<DTE ", b'<DTE xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" ', 1)
    emision.reenviar_rechazado(db, dte.id, dte.cliente_id)
    assert (dte.folio, dte.ted, dte.estado) == (folio, ted, EstadoDte.ENCOLADO.value)
    assert dte.envio_id is None and dte.glosa_sii is None
    assert dte.hash_documento != hash_anterior or b"xmlns:xsi" not in dte.xml
    raiz = etree.fromstring(dte.xml)
    assert "xsi" not in raiz.nsmap
    assert verificar(raiz.find(DSIG + "Signature"), raiz.find(NS + "Documento"))[0]

    res = sobres.procesar_cola(db)
    assert res["errores"] == []
    assert res["sobres_creados"] == 1
    assert dte.envio_id not in (None, sobre.id)


def test_un_sobre_con_resultado_mixto_no_marca_rechazados(db, empresa, venta, monkeypatch):
    docs = [emitir_dte(db, {**venta, "idempotency_key": k}) for k in ("a", "b")]
    sobre = sobres.procesar_cola(db)["envios"][0]
    consultar(db, sobre, monkeypatch, 1, 1)
    assert {d.estado for d in docs} == {EstadoDte.ENVIADO.value}


@pytest.mark.parametrize("estado", ["ENVIADO", "ACEPTADO", "REPARO", "ANULADO", "ENCOLADO"])
def test_solo_se_reenvia_lo_rechazado(db, empresa, venta, estado):
    dte = emitir_dte(db, venta)
    dte.estado = estado
    db.flush()
    with pytest.raises(SolicitudInvalida, match="rechazado"):
        emision.reenviar_rechazado(db, dte.id, dte.cliente_id)


def test_factura_afecta_sin_neto_no_se_reenvia(db, empresa, venta):
    dte = emitir_dte(db, venta)
    dte.estado, dte.mnt_neto = EstadoDte.RECHAZADO.value, 0
    db.flush()
    with pytest.raises(SolicitudInvalida, match="sin ningun monto afecto"):
        emision.reenviar_rechazado(db, dte.id, dte.cliente_id)


def test_endpoint_reenviar(cliente, db, venta):
    r = cliente.post("/v1/dte", json=venta).json()
    db.get(Dte, r["id"]).estado = EstadoDte.RECHAZADO.value
    db.commit()
    res = cliente.post(f"/v1/dte/{r['id']}/reenviar")
    assert res.status_code == 200, res.text
    assert res.json()["estado"] == "ENCOLADO"
    assert res.json()["folio"] == r["folio"]
