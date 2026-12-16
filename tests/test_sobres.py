"""Cola de envio: armado del sobre, agrupacion, validacion XSD y firmas dentro del sobre."""
from __future__ import annotations

import re

import pytest
from conftest import emitir_dte
from lxml import etree

from sii_conector.config import settings
from sii_conector.errors import ErrorSii, NoEncontrado, SolicitudInvalida
from sii_conector.models import Dte, EstadoDte, EstadoEnvio
from sii_conector.services import sobres
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.dte import aislar_dte
from sii_toolkit.firma import verificar
from sii_toolkit.validar import chequeos_previos, validar

NS = f"{{{SIIDTE_NS}}}"
DSIG = "{http://www.w3.org/2000/09/xmldsig#}"
XSD = "src/sii_toolkit/xsd"


def emitir_varios(db, venta: dict, cuantos: int, prefijo: str = "v", **cambios) -> list[Dte]:
    return [
        emitir_dte(db, {**venta, **cambios, "idempotency_key": f"{prefijo}-{i}"})
        for i in range(cuantos)
    ]


def test_cola_arma_un_sobre_con_todos_los_documentos(db, empresa, venta):
    emitir_varios(db, venta, 3)
    res = sobres.procesar_cola(db)

    assert res["sobres_creados"] == 1
    assert res["documentos_encolados"] == 3
    assert res["errores"] == []

    sobre = res["envios"][0]
    assert sobre.tipo_sobre == "EnvioDTE"
    assert sobre.nro_documentos == 3
    # Sin credenciales no se envia nada: queda armado, validado y trazable.
    assert sobre.estado == EstadoEnvio.SIMULADO.value
    assert sobre.track_id is None
    assert len(sobre.hash) == 64


def test_sobre_cumple_formato_y_xsd(db, empresa, venta):
    emitir_varios(db, venta, 2)
    sobre = sobres.procesar_cola(db)["envios"][0]

    assert chequeos_previos(sobre.xml) == []
    lineas = sobre.xml.split(b"\n")
    assert lineas[0].startswith(b"<?xml")
    assert b"schemaLocation" in lineas[1]

    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    assert etree.fromstring(sobre.xml).tag == NS + "EnvioDTE"


def test_firmas_de_cada_dte_siguen_validas_dentro_del_sobre(db, empresa, venta):
    """El SII valida cada DTE como documento propio: extraido del sobre y sin el xsi del EnvioDTE."""
    emitir_varios(db, venta, 2)
    sobre = sobres.procesar_cola(db)["envios"][0]
    raiz = etree.fromstring(sobre.xml)

    dtes = raiz.findall(f"{NS}SetDTE/{NS}DTE")
    assert len(dtes) == 2
    for dte in map(aislar_dte, dtes):
        assert "xsi" not in dte.nsmap
        documento = dte.find(NS + "Documento")
        ok, msg = verificar(dte.find(DSIG + "Signature"), documento)
        assert ok, f"firma del DTE {documento.get('ID')} invalida dentro del sobre: {msg}"

    setdte = raiz.find(NS + "SetDTE")
    ok, msg = verificar(raiz.find(DSIG + "Signature"), setdte)
    assert ok, f"firma del sobre invalida: {msg}"


def test_cada_dte_valida_con_los_bytes_exactos_del_sobre(db, empresa, venta):
    """DTE-3-505: el <DTE> copiado tal cual del sobre, sin heredar nada de el, tiene que validar."""
    emitir_varios(db, venta, 2)
    sobre = sobres.procesar_cola(db)["envios"][0]
    crudos = re.findall(rb"<DTE[ >].*?</DTE>", sobre.xml, re.S)
    assert len(crudos) == 2
    for crudo in crudos:
        dte = etree.fromstring(b'<?xml version="1.0" encoding="ISO-8859-1"?>' + crudo)
        ok, msg = verificar(dte.find(DSIG + "Signature"), dte.find(NS + "Documento"))
        assert ok, msg


def test_caratula_declara_los_subtotales(db, empresa, venta):
    emitir_varios(db, venta, 2)
    sobre = sobres.procesar_cola(db)["envios"][0]
    car = etree.fromstring(sobre.xml).find(f"{NS}SetDTE/{NS}Caratula")
    assert car.findtext(f"{NS}RutEmisor") == empresa.rut
    assert car.findtext(f"{NS}RutEnvia") == empresa.rut_envia
    assert car.findtext(f"{NS}RutReceptor") == "60803000-K"
    assert car.findtext(f"{NS}SubTotDTE/{NS}TpoDTE") == "33"
    assert car.findtext(f"{NS}SubTotDTE/{NS}NroDTE") == "2"


def test_boletas_van_en_envio_boleta(db, empresa, venta):
    emitir_varios(db, venta, 2, tipo_dte=39, forma_pago=None,
                  detalle=[{"nombre": "Cafe", "cantidad": 1, "precio": 2500}])
    res = sobres.procesar_cola(db)
    sobre = res["envios"][0]
    assert sobre.tipo_sobre == "EnvioBOLETA"
    assert sobre.canal == "boleta"
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    assert etree.fromstring(sobre.xml).tag == NS + "EnvioBOLETA"


def test_dte_y_boletas_van_en_sobres_distintos(db, empresa, venta):
    emitir_varios(db, venta, 1)
    emitir_varios(db, venta, 1, prefijo="b", tipo_dte=39, forma_pago=None,
                  detalle=[{"nombre": "Cafe", "cantidad": 1, "precio": 2500}])
    res = sobres.procesar_cola(db)
    assert res["sobres_creados"] == 2
    assert {e.tipo_sobre for e in res["envios"]} == {"EnvioDTE", "EnvioBOLETA"}


def test_respeta_el_maximo_por_sobre(db, empresa, venta, monkeypatch):
    monkeypatch.setattr(settings, "max_dte_por_sobre", 2)
    monkeypatch.setattr(settings, "sobres_por_ciclo", 10)
    emitir_varios(db, venta, 5)
    res = sobres.procesar_cola(db)
    assert res["sobres_creados"] == 3
    assert sorted(e.nro_documentos for e in res["envios"]) == [1, 2, 2]


def test_tope_de_sobres_por_ciclo_reparte_el_trabajo(db, empresa, venta, monkeypatch):
    """Equidad: un cliente con mucha cola no monopoliza el worker; lo que sobra va al ciclo siguiente."""
    monkeypatch.setattr(settings, "max_dte_por_sobre", 2)
    monkeypatch.setattr(settings, "sobres_por_ciclo", 2)
    emitir_varios(db, venta, 5)

    primero = sobres.procesar_cola(db)
    assert primero["sobres_creados"] == 2
    assert sum(e.nro_documentos for e in primero["envios"]) == 4

    segundo = sobres.procesar_cola(db)
    assert segundo["sobres_creados"] == 1
    assert segundo["envios"][-1].nro_documentos == 1

    assert sobres.procesar_cola(db)["sobres_creados"] == 0


def test_no_reagrupa_documentos_ya_ensobrados(db, empresa, venta):
    emitir_varios(db, venta, 2)
    sobres.procesar_cola(db)
    segunda = sobres.procesar_cola(db)
    assert segunda["sobres_creados"] == 0
    assert segunda["documentos_encolados"] == 0


def test_documentos_quedan_ligados_al_sobre(db, empresa, venta):
    docs = emitir_varios(db, venta, 2)
    sobre = sobres.procesar_cola(db)["envios"][0]
    for d in docs:
        db.refresh(d)
        assert d.envio_id == sobre.id
        # En simulacion siguen ENCOLADO: nunca se marca como enviado algo que no salio.
        assert d.estado == EstadoDte.ENCOLADO.value


def test_no_se_reenvia_un_sobre_con_trackid(db, empresa, venta):
    emitir_varios(db, venta, 1)
    sobre = sobres.procesar_cola(db)["envios"][0]
    sobre.track_id = "1234567890"
    db.flush()
    with pytest.raises(ErrorSii, match="repetido"):
        sobres.reintentar(db, sobre.id, sobre.cliente_id)


def test_documentos_sin_encolar_no_entran_a_la_cola(db, empresa, venta):
    emitir_dte(db, {**venta, "encolar": False})
    res = sobres.procesar_cola(db)
    assert res["sobres_creados"] == 0


def test_bloquear_documentos_es_valido_en_postgresql():
    """PostgreSQL rechaza FOR UPDATE con un OUTER JOIN; SQLite lo ignora y no lo detecta."""
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from sii_conector.models import Dte

    sql = str(select(Dte).with_for_update(skip_locked=True).compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql
    assert "JOIN" not in sql


# --------------------------------------------------------------------- enviar juntos (sets del SII)
def test_enviar_juntos_respeta_el_orden_y_no_toca_la_cola(db, empresa, venta):
    a, b, c = emitir_varios(db, venta, 3, encolar=False)
    suelto = emitir_dte(db, {**venta, "idempotency_key": "suelto"})

    # Retenidos: el ciclo normal de la cola se lleva solo el otro documento.
    assert sobres.procesar_cola(db)["documentos_encolados"] == 1
    assert a.envio_id is None and suelto.envio_id

    sobre = sobres.enviar_juntos(db, [c.id, a.id, b.id], a.cliente_id)
    folios = [int(f.text) for f in etree.fromstring(sobre.xml).iter(f"{NS}Folio")]
    assert folios == [c.folio, a.folio, b.folio]
    assert sobre.nro_documentos == 3
    assert sobre.estado == EstadoEnvio.SIMULADO.value
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores


def test_enviar_juntos_dos_veces_devuelve_el_mismo_sobre(db, empresa, venta):
    ids = [d.id for d in emitir_varios(db, venta, 2, encolar=False)]
    cliente_id = db.get(Dte, ids[0]).cliente_id
    primero = sobres.enviar_juntos(db, ids, cliente_id)
    assert sobres.enviar_juntos(db, ids, cliente_id).id == primero.id
    with pytest.raises(SolicitudInvalida):
        sobres.enviar_juntos(db, ids[:1], cliente_id)


def test_enviar_juntos_rechaza_lo_que_no_esta_retenido_o_es_de_otro(db, empresa, venta):
    retenido, = emitir_varios(db, venta, 1, encolar=False)
    encolado = emitir_dte(db, {**venta, "idempotency_key": "cola"})
    with pytest.raises(SolicitudInvalida, match="ENCOLADO"):
        sobres.enviar_juntos(db, [retenido.id, encolado.id], retenido.cliente_id)
    with pytest.raises(SolicitudInvalida, match="repetidos"):
        sobres.enviar_juntos(db, [retenido.id, retenido.id], retenido.cliente_id)
    with pytest.raises(NoEncontrado):
        sobres.enviar_juntos(db, [retenido.id], "otro-cliente")
    assert retenido.estado == EstadoDte.GENERADO.value
