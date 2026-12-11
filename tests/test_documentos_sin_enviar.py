"""Documentos que no llegan al SII: cada uno tiene que decir por qué, y el ERP tiene que enterarse.

El caso que motivó esto: con la configuración mala (envío deshabilitado, certificado no autorizado,
un sobre que no se arma) los documentos quedaban ENCOLADO sin glosa, el motivo vivía solo en el
sobre y el ERP los mostraba "en cola" para siempre, sin un error ni un aviso.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from conftest import emitir_dte

from sii_conector.config import settings
from sii_conector.models import Dte, EstadoDte, EstadoEnvio, Evento, Webhook
from sii_conector.services import clientes as svc_clientes
from sii_conector.services import estados, sobres
from sii_toolkit.envio import ResultadoUpload


def emitir(db, venta: dict, cuantos: int = 2, prefijo: str = "x", **cambios) -> list[Dte]:
    return [
        emitir_dte(db, {**venta, **cambios, "idempotency_key": f"{prefijo}-{i}"})
        for i in range(cuantos)
    ]


def con_webhook(db, inquilino) -> None:
    svc_clientes.configurar_webhook(db, inquilino.cliente, "https://erp.ejemplo.cl/sii", [])
    db.commit()


def avisos_de_documento(db) -> list[Webhook]:
    return [w for w in db.query(Webhook).all() if w.payload.get("dte_id")]


def test_en_simulacion_cada_documento_dice_por_que_no_salio(db, empresa, venta):
    docs = emitir(db, venta)
    sobres.procesar_cola(db)

    for d in docs:
        db.refresh(d)
        assert d.estado == EstadoDte.ENCOLADO.value
        assert d.glosa_sii == sobres.MOTIVO_SIMULADO


def test_el_erp_recibe_un_aviso_por_documento_y_una_sola_vez(db, cliente_a, venta):
    con_webhook(db, cliente_a)
    docs = emitir(db, venta)

    sobres.procesar_cola(db)
    sobres.procesar_cola(db)   # un segundo ciclo no repite el aviso

    avisos = avisos_de_documento(db)
    assert len(avisos) == 2
    assert {a.payload["dte_id"] for a in avisos} == {d.id for d in docs}
    for a in avisos:
        assert a.evento == Evento.ENVIO_ERROR.value
        assert a.payload["estado"] == EstadoDte.ENCOLADO.value
        assert a.payload["glosa_sii"] == sobres.MOTIVO_SIMULADO


def test_una_subida_que_falla_lo_anota_y_al_agotar_los_reintentos_lo_dice(
    db, cliente_a, venta, monkeypatch
):
    monkeypatch.setattr(settings, "envio_habilitado", True)
    monkeypatch.setattr(settings, "reintentos_max", 2)

    def token_rechazado(*_a, **_k):
        raise RuntimeError("el SII no reconoce el certificado")

    monkeypatch.setattr(sobres, "obtener_token", token_rechazado)
    con_webhook(db, cliente_a)
    docs = emitir(db, venta)

    sobre = sobres.procesar_cola(db)["envios"][0]
    assert sobre.estado == EstadoEnvio.PENDIENTE.value
    for d in docs:
        db.refresh(d)
        assert d.estado == EstadoDte.ENCOLADO.value
        assert "el SII no reconoce el certificado" in d.glosa_sii
        assert "Se reintentará" in d.glosa_sii

    sobre.proximo_intento = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    sobres.procesar_cola(db)
    assert sobre.estado == EstadoEnvio.ERROR.value
    for d in docs:
        db.refresh(d)
        assert "tras 2 intentos" in d.glosa_sii

    # Un aviso por documento al empezar a fallar y otro al agotar; más el del sobre, que ya existía.
    assert len(avisos_de_documento(db)) == 4
    del_sobre = [w for w in db.query(Webhook).all() if not w.payload.get("dte_id")]
    assert len(del_sobre) == 1 and del_sobre[0].payload["envio_id"] == sobre.id


def test_el_reintento_manual_de_un_sobre_agotado_arranca_una_ronda_nueva(
    db, cliente_a, venta, monkeypatch
):
    monkeypatch.setattr(settings, "envio_habilitado", True)
    monkeypatch.setattr(settings, "reintentos_max", 1)

    def token_rechazado(*_a, **_k):
        raise RuntimeError("el SII no reconoce el certificado")

    monkeypatch.setattr(sobres, "obtener_token", token_rechazado)
    doc = emitir(db, venta, cuantos=1)[0]
    sobre = sobres.procesar_cola(db)["envios"][0]
    assert sobre.estado == EstadoEnvio.ERROR.value      # agotado al primer intento

    # Se corrige la configuración y se reintenta a mano: sale.
    monkeypatch.setattr(sobres, "obtener_token", lambda *_a, **_k: "TOKEN")
    monkeypatch.setattr(
        sobres.envio_sii, "enviar_dte",
        lambda *_a, **_k: ResultadoUpload(status="0", track_id="777", rut_sender=None,
                                          rut_company=None, file=None, timestamp=None,
                                          detalle=[], xml=""),
    )
    sobres.reintentar(db, sobre.id, cliente_a.id)

    assert sobre.estado == EstadoEnvio.ENVIADO.value
    assert sobre.intentos == 1
    db.refresh(doc)
    assert doc.estado == EstadoDte.ENVIADO.value and doc.glosa_sii is None


def test_si_el_reintento_manual_vuelve_a_fallar_quedan_los_reintentos_automaticos(
    db, cliente_a, venta, monkeypatch
):
    monkeypatch.setattr(settings, "envio_habilitado", True)
    monkeypatch.setattr(settings, "reintentos_max", 2)

    def token_rechazado(*_a, **_k):
        raise RuntimeError("el SII no responde")

    monkeypatch.setattr(sobres, "obtener_token", token_rechazado)
    emitir(db, venta, cuantos=1)
    sobre = sobres.procesar_cola(db)["envios"][0]
    sobre.proximo_intento = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    sobres.procesar_cola(db)
    assert sobre.estado == EstadoEnvio.ERROR.value and sobre.intentos == 2

    sobres.reintentar(db, sobre.id, cliente_a.id)

    # Falló de nuevo, pero es el primer intento de la ronda: queda pendiente, no agotado.
    assert sobre.estado == EstadoEnvio.PENDIENTE.value
    assert sobre.intentos == 1


def test_cuando_por_fin_sale_el_motivo_anterior_se_borra(db, empresa, venta, monkeypatch):
    docs = emitir(db, venta)
    sobres.procesar_cola(db)            # simulado: queda con el motivo
    db.refresh(docs[0])
    assert docs[0].glosa_sii == sobres.MOTIVO_SIMULADO

    monkeypatch.setattr(settings, "envio_habilitado", True)
    monkeypatch.setattr(sobres, "obtener_token", lambda *_a, **_k: "TOKEN")
    monkeypatch.setattr(
        sobres.envio_sii, "enviar_dte",
        lambda *_a, **_k: ResultadoUpload(status="0", track_id="123456", rut_sender=None,
                                          rut_company=None, file=None, timestamp=None,
                                          detalle=[], xml=""),
    )
    sobres.procesar_cola(db)            # al habilitarse, el sobre simulado se despacha

    for d in docs:
        db.refresh(d)
        assert d.estado == EstadoDte.ENVIADO.value
        assert d.glosa_sii is None


def test_una_empresa_que_no_puede_armar_su_sobre_no_frena_a_las_demas(db, cliente_a, cliente_b, venta):
    docs_a = emitir(db, venta, prefijo="a")
    emitir(db, {**venta, "empresa_rut": cliente_b.rut}, prefijo="b")

    # El certificado de la empresa A deja de estar disponible después de emitir.
    cliente_a.empresa.certificado_path = None
    cliente_a.empresa.certificado_pfx = None
    db.flush()

    res = sobres.procesar_cola(db)

    assert res["sobres_creados"] == 1
    assert res["envios"][0].empresa_id == cliente_b.empresa.id
    assert len(res["errores"]) == 1 and cliente_a.rut in res["errores"][0]
    for d in docs_a:
        db.refresh(d)
        assert d.envio_id is None
        assert d.glosa_sii.startswith("No se pudo armar el sobre para el SII")
        assert "certificado" in d.glosa_sii


def test_consultar_un_documento_atascado_de_antes_devuelve_el_motivo_del_sobre(
    db, cliente, cliente_a, venta
):
    doc = emitir(db, venta, cuantos=1)[0]
    sobres.procesar_cola(db)
    db.refresh(doc)
    doc.glosa_sii = None                # como quedaban los documentos antes de este cambio
    db.commit()

    cuerpo = cliente.get(f"/v1/dte/{doc.id}").json()

    assert cuerpo["estado"] == EstadoDte.ENCOLADO.value
    assert cuerpo["glosa_sii"] == sobres.MOTIVO_SIMULADO


def test_si_el_sii_se_niega_a_informar_el_estado_el_documento_lo_dice_una_vez(
    db, cliente_a, venta, monkeypatch
):
    doc, sobre, responder = enviado(db, cliente_a, venta, monkeypatch)

    responder("106", "Usuario sin permiso de envio")
    estados.consultar_envio(db, sobre)
    estados.consultar_envio(db, sobre)

    assert doc.estado == EstadoDte.ENVIADO.value
    assert "106: Usuario sin permiso de envio" in doc.glosa_sii
    avisos = [a for a in avisos_de_documento(db) if a.evento == Evento.ENVIO_ERROR.value]
    assert len(avisos) == 1
    assert avisos[0].payload["estado"] == EstadoDte.ENVIADO.value
    assert avisos[0].payload["track_id"] == "123"

    # Corregido el permiso, el motivo desaparece y el documento sigue su curso.
    responder("SOK", "Schema validado")
    estados.consultar_envio(db, sobre)
    assert doc.glosa_sii is None
    responder("EPR", "Envio procesado")
    estados.consultar_envio(db, sobre)
    assert doc.estado == EstadoDte.ACEPTADO.value


def test_un_token_vencido_al_consultar_se_renueva_sin_avisar(db, cliente_a, venta, monkeypatch):
    doc, sobre, responder = enviado(db, cliente_a, venta, monkeypatch)
    invalidados = []
    monkeypatch.setattr(estados, "invalidar", lambda *_a: invalidados.append(1))

    responder("002", "TOKEN INACTIVO")
    estados.consultar_envio(db, sobre)

    assert invalidados == [1]
    assert doc.glosa_sii is None


def enviado(db, inquilino, venta, monkeypatch):
    """Un documento ya subido al SII y una forma de fijar qué responde el SII al consultarlo."""
    monkeypatch.setattr(settings, "envio_habilitado", True)
    monkeypatch.setattr(sobres, "obtener_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(estados, "obtener_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(sobres.envio_sii, "enviar_dte", lambda *_a, **_k: ResultadoUpload(
        status="0", track_id="123", rut_sender=None, rut_company=None,
        file=None, timestamp=None, detalle=[], xml=""))
    con_webhook(db, inquilino)
    doc = emitir(db, venta, cuantos=1)[0]
    sobre = sobres.procesar_cola(db)["envios"][0]
    db.refresh(doc)

    def responder(estado, glosa):
        monkeypatch.setattr(estados.envio_sii, "estado_envio",
                            lambda *_a, **_k: {"ESTADO": estado, "GLOSA": glosa})
    return doc, sobre, responder
