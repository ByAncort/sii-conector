"""Aislamiento entre clientes y avisos al ERP.

Estos son los tests que hacen falta para dormir tranquilo con varios clientes en la misma base:
si alguno de ellos falla, un cliente puede ver o tocar datos de otro.
"""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from conftest import RUT_EMPRESA, RUT_EMPRESA_B, caf_de_prueba, crear_inquilino, emitir_dte

from sii_conector.config import settings
from sii_conector.errors import NoEncontrado
from sii_conector.models import Cliente, Dte, EstadoWebhook, Evento, Webhook
from sii_conector.secretos import descifrar
from sii_conector.services import clientes as svc_clientes
from sii_conector.services import emision, sobres, webhooks


# ------------------------------------------------------------------ aislamiento en servicios
def test_un_cliente_no_alcanza_la_empresa_del_otro(db, cliente_a, cliente_b):
    assert emision.empresa_por_rut(db, RUT_EMPRESA, cliente_a.id).rut == RUT_EMPRESA
    with pytest.raises(NoEncontrado):
        emision.empresa_por_rut(db, RUT_EMPRESA_B, cliente_a.id)
    with pytest.raises(NoEncontrado):
        emision.empresa_por_rut(db, RUT_EMPRESA, cliente_b.id)


def test_el_mismo_rut_en_dos_clientes_no_se_mezcla(db):
    """Dos contadores distintos pueden tener cargada la misma empresa: cada uno ve la suya."""
    a = crear_inquilino(db, "contador-uno", RUT_EMPRESA, tipos=((33, 1, 10),))
    b = crear_inquilino(db, "contador-dos", RUT_EMPRESA, tipos=((33, 500, 510),))
    assert a.empresa.id != b.empresa.id

    dte_a = emitir_dte_de(db, a, idempotency_key="a-1")
    assert dte_a.folio == 1
    assert dte_a.cliente_id == a.id

    emp_b = emision.empresa_por_rut(db, RUT_EMPRESA, b.id)
    assert emp_b.id == b.empresa.id


def emitir_dte_de(db, inquilino, **extra) -> Dte:
    return emitir_dte(
        db,
        {
            "empresa_rut": inquilino.rut,
            "tipo_dte": 33,
            "forma_pago": 1,
            "receptor": {"rut": "77777777-7", "razon_social": "CLIENTE LTDA",
                         "direccion": "Calle 1", "comuna": "Santiago"},
            "detalle": [{"nombre": "Servicio", "cantidad": 1, "precio": 10000}],
            **extra,
        },
    )


def test_folios_independientes_por_cliente(db, cliente_a, cliente_b):
    a1 = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    b1 = emitir_dte_de(db, cliente_b, idempotency_key="b-1")
    a2 = emitir_dte_de(db, cliente_a, idempotency_key="a-2")
    assert (a1.folio, a2.folio) == (1, 2)
    assert b1.folio == 1          # el folio 1 de B es otro documento, de otra empresa
    assert a1.cliente_id != b1.cliente_id


def test_idempotencia_no_cruza_clientes(db, cliente_a, cliente_b):
    """La misma clave de idempotencia en dos clientes son dos documentos distintos."""
    a = emitir_dte_de(db, cliente_a, idempotency_key="VENTA-1")
    b = emitir_dte_de(db, cliente_b, idempotency_key="VENTA-1")
    assert a.id != b.id
    assert a.cliente_id != b.cliente_id


def test_anular_un_dte_ajeno_es_404(db, cliente_a, cliente_b):
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1", encolar=False)
    with pytest.raises(NoEncontrado):
        emision.anular_dte(db, dte.id, "intento", cliente_b.id)


def test_la_cola_de_un_cliente_no_toca_al_otro(db, cliente_a, cliente_b):
    emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    emitir_dte_de(db, cliente_b, idempotency_key="b-1")

    res = sobres.procesar_cola(db, cliente_a.id)
    assert res["sobres_creados"] == 1
    assert res["envios"][0].cliente_id == cliente_a.id

    # lo de B sigue en la cola, intacto
    pendientes = sobres.procesar_cola(db, cliente_b.id)
    assert pendientes["sobres_creados"] == 1
    assert pendientes["envios"][0].cliente_id == cliente_b.id


def test_la_cola_global_atiende_a_los_dos(db, cliente_a, cliente_b):
    emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    emitir_dte_de(db, cliente_b, idempotency_key="b-1")
    res = sobres.procesar_cola(db)
    assert res["sobres_creados"] == 2
    assert {e.cliente_id for e in res["envios"]} == {cliente_a.id, cliente_b.id}


def test_salud_solo_habla_de_las_empresas_propias(db, cliente_a, cliente_b):
    from sii_conector.services import salud

    propios = salud.chequear(db, cliente_a.id)
    texto = " ".join(c["asunto"] + c["detalle"] for c in propios)
    assert RUT_EMPRESA in texto
    assert RUT_EMPRESA_B not in texto


# ------------------------------------------------------------------ aislamiento por HTTP
def test_la_clave_de_api_decide_lo_que_se_ve(http, cliente_a, cliente_b, db):
    emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    emitir_dte_de(db, cliente_b, idempotency_key="b-1")
    db.commit()

    r = http.get("/v1/dte", headers={"X-API-Key": cliente_a.clave})
    assert r.status_code == 200
    assert [d["empresa_rut"] for d in r.json()] == [RUT_EMPRESA]

    r = http.get("/v1/dte", headers={"X-API-Key": cliente_b.clave})
    assert [d["empresa_rut"] for d in r.json()] == [RUT_EMPRESA_B]


def test_pedir_un_dte_ajeno_responde_404(http, cliente_a, cliente_b, db):
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    db.commit()

    assert http.get(f"/v1/dte/{dte.id}", headers={"X-API-Key": cliente_a.clave}).status_code == 200
    r = http.get(f"/v1/dte/{dte.id}", headers={"X-API-Key": cliente_b.clave})
    assert r.status_code == 404
    assert r.json()["error"] == "no_encontrado"
    # tampoco se puede descargar su XML ni su timbre
    for sufijo in ("/xml", "/timbre.png", "/ted.xml"):
        r = http.get(f"/v1/dte/{dte.id}{sufijo}", headers={"X-API-Key": cliente_b.clave})
        assert r.status_code == 404


def test_emitir_para_la_empresa_de_otro_es_404(http, cliente_a, cliente_b):
    r = http.post(
        "/v1/dte",
        json={
            "empresa_rut": RUT_EMPRESA_B,          # la empresa es de B
            "tipo_dte": 33,
            "receptor": {"rut": "77777777-7", "razon_social": "X", "direccion": "Y", "comuna": "Z"},
            "detalle": [{"nombre": "Servicio", "cantidad": 1, "precio": 1000}],
        },
        headers={"X-API-Key": cliente_a.clave},    # pero la clave es de A
    )
    assert r.status_code == 404


def test_cargar_un_caf_en_la_empresa_de_otro_es_404(http, cliente_a, cliente_b):
    r = http.post(
        f"/v1/empresas/{RUT_EMPRESA_B}/caf",
        files={"archivo": ("caf.xml", caf_de_prueba(33, 900, 910, RUT_EMPRESA_B), "text/xml")},
        headers={"X-API-Key": cliente_a.clave},
    )
    assert r.status_code == 404


def test_un_envio_ajeno_no_se_reintenta(http, cliente_a, cliente_b, db):
    emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    db.commit()
    sobre = sobres.procesar_cola(db, cliente_a.id)["envios"][0]
    db.commit()
    r = http.post(f"/v1/envios/{sobre.id}/reintentar", headers={"X-API-Key": cliente_b.clave})
    assert r.status_code == 404


def test_clave_revocada_deja_de_servir(http, db, cliente_a):
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).status_code == 200
    svc_clientes.revocar_clave(db, cliente_a.cliente, cliente_a.clave[: svc_clientes.LARGO_PREFIJO])
    db.commit()
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).status_code == 401


def test_cliente_desactivado_deja_de_servir(http, db, cliente_a):
    cliente_a.cliente.activo = False
    db.commit()
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).status_code == 401


def test_la_clave_no_se_guarda_en_claro(db, cliente_a):
    fila = db.scalars(
        __import__("sqlalchemy").select(Cliente).where(Cliente.id == cliente_a.id)
    ).one()
    assert fila.slug == "cliente-a"
    guardadas = [c.hash for c in fila.claves]
    assert cliente_a.clave not in guardadas
    assert hashlib.sha256(cliente_a.clave.encode()).hexdigest() in guardadas


def test_rotacion_de_claves(http, db, cliente_a):
    _, segunda = svc_clientes.emitir_clave(db, cliente_a.cliente, "erp-nuevo")
    db.commit()
    # conviven: asi se rota sin cortar el servicio
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).status_code == 200
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": segunda}).status_code == 200


# ------------------------------------------------------------------ ambiente por empresa
def test_empresas_en_ambientes_distintos_conviven(db, monkeypatch):
    """Lo que hace posible incorporar clientes: uno certifica mientras otro ya factura."""
    monkeypatch.setattr(settings, "ambiente", "produccion")
    cert = crear_inquilino(db, "en-certificacion", RUT_EMPRESA, ambiente="certificacion",
                           tipos=((33, 1, 10),))
    assert cert.empresa.ambiente == "certificacion"

    from sii_conector.services.tokens import ambiente_de

    assert ambiente_de(cert.empresa).host_dte == "maullin.sii.cl"
    cert.empresa.ambiente = "produccion"
    assert ambiente_de(cert.empresa).host_dte == "palena.sii.cl"


def test_caf_de_otro_ambiente_que_la_empresa_se_rechaza(db, cliente_a):
    from sii_conector.errors import ConfiguracionInvalida
    from sii_conector.services import folios

    produccion = caf_de_prueba(33, 700, 710).replace(b"<IDK>100</IDK>", b"<IDK>300</IDK>")
    with pytest.raises(ConfiguracionInvalida, match="ambiente"):
        folios.registrar_caf(db, cliente_a.empresa, produccion)


# ------------------------------------------------------------------ webhooks
def configurar(db, inquilino, url="https://erp.ejemplo.cl/sii", eventos=None) -> str:
    _, secreto = svc_clientes.configurar_webhook(db, inquilino.cliente, url, eventos or [])
    db.commit()
    return secreto


def test_sin_webhook_no_se_encola_nada(db, cliente_a):
    emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    sobres.procesar_cola(db, cliente_a.id)
    assert db.query(Webhook).count() == 0


def test_webhook_url_interna_se_permite_solo_fuera_de_produccion(db, cliente_a, monkeypatch):
    from sii_conector.errors import SolicitudInvalida

    configurar(db, cliente_a, "http://localhost:9000/hook")   # en certificacion, vale
    monkeypatch.setattr(settings, "ambiente", "produccion")
    with pytest.raises(SolicitudInvalida, match="interna o local"):
        svc_clientes.configurar_webhook(db, cliente_a.cliente, "https://10.0.0.5/hook", [])
    with pytest.raises(SolicitudInvalida, match="https"):
        svc_clientes.configurar_webhook(db, cliente_a.cliente, "http://erp.ejemplo.cl/hook", [])


def test_aviso_de_rechazo_se_encola_y_viene_firmado(db, cliente_a):
    secreto = configurar(db, cliente_a)
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    sobre = sobres.procesar_cola(db, cliente_a.id)["envios"][0]

    # el SII rechazo el sobre: se propaga al documento y se avisa al ERP
    from sii_conector.models import EstadoDte

    dte.estado = EstadoDte.RECHAZADO.value
    dte.estado_sii = "RCH"
    db.flush()
    webhooks.avisar_documentos(db, [dte], Evento.DTE_RECHAZADO.value, sobre.track_id)
    db.commit()

    # El ciclo de la cola (simulado en los tests) ya avisó que el documento no salió: acá interesa
    # solo el aviso del rechazo.
    aviso = db.query(Webhook).filter(Webhook.evento == Evento.DTE_RECHAZADO.value).one()
    assert aviso.evento == "dte.rechazado"
    assert aviso.estado == EstadoWebhook.PENDIENTE.value
    assert aviso.payload["folio"] == dte.folio
    assert aviso.payload["empresa_rut"] == RUT_EMPRESA
    assert aviso.payload["enlace_xml"] == f"/v1/dte/{dte.id}/xml"
    # el aviso lleva identificadores y estado, nunca el XML ni material sensible
    crudo = json.dumps(aviso.payload)
    assert "<?xml" not in crudo and "<DTE" not in crudo and "Signature" not in crudo

    # la firma que recibira el ERP es verificable con el secreto que se le entrego
    cuerpo = json.dumps({"id": aviso.id, "creado": None, **aviso.payload},
                        ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    esperada = "sha256=" + hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
    assert webhooks.firmar(secreto, cuerpo) == esperada
    assert descifrar(cliente_a.cliente.webhook_secreto).decode() == secreto


def test_solo_se_avisan_los_eventos_suscritos(db, cliente_a):
    configurar(db, cliente_a, eventos=["dte.aceptado"])
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    assert webhooks.encolar(db, cliente_a.id, Evento.DTE_RECHAZADO.value, {"x": 1}) is None
    assert webhooks.encolar(db, cliente_a.id, Evento.DTE_ACEPTADO.value,
                            webhooks.payload_dte(dte, Evento.DTE_ACEPTADO.value)) is not None


def test_el_aviso_de_un_cliente_no_llega_al_otro(db, cliente_a, cliente_b):
    configurar(db, cliente_a)
    configurar(db, cliente_b, url="https://otro-erp.ejemplo.cl/sii")
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    webhooks.avisar_documentos(db, [dte], Evento.DTE_ACEPTADO.value)
    db.commit()

    avisos = db.query(Webhook).all()
    assert len(avisos) == 1
    assert avisos[0].cliente_id == cliente_a.id
    assert avisos[0].url == "https://erp.ejemplo.cl/sii"


def test_entrega_con_reintento_y_fallo_definitivo(db, cliente_a, monkeypatch):
    configurar(db, cliente_a)
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    aviso = webhooks.encolar(db, cliente_a.id, Evento.DTE_ACEPTADO.value,
                             webhooks.payload_dte(dte, Evento.DTE_ACEPTADO.value))
    monkeypatch.setattr(settings, "webhook_reintentos_max", 2)

    llamadas: list[dict] = []

    class RespuestaFalsa:
        status_code = 500
        text = "boom"

    def post_falso(url, data=None, headers=None, timeout=None):  # noqa: ANN001
        llamadas.append({"url": url, "headers": headers, "data": data})
        return RespuestaFalsa()

    monkeypatch.setattr(webhooks.requests, "post", post_falso)

    webhooks.entregar(db, aviso)
    assert aviso.estado == EstadoWebhook.PENDIENTE.value   # reintentara
    assert aviso.proximo_intento is not None
    webhooks.entregar(db, aviso)
    assert aviso.estado == EstadoWebhook.FALLIDO.value     # agoto reintentos
    assert "HTTP 500" in aviso.respuesta

    cabeceras = llamadas[0]["headers"]
    assert cabeceras["X-SII-Evento"] == "dte.aceptado"
    assert cabeceras["X-SII-Entrega"] == aviso.id
    assert cabeceras["X-SII-Firma"].startswith("sha256=")


def test_entrega_exitosa(db, cliente_a, monkeypatch):
    configurar(db, cliente_a)
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    webhooks.encolar(db, cliente_a.id, Evento.DTE_ACEPTADO.value,
                     webhooks.payload_dte(dte, Evento.DTE_ACEPTADO.value))

    class Ok:
        status_code = 204
        text = ""

    monkeypatch.setattr(webhooks.requests, "post", lambda *a, **k: Ok())
    res = webhooks.entregar_pendientes(db)
    assert res == {"entregados": 1, "reintentos": 0, "fallidos": 0}
    assert db.query(Webhook).one().estado == EstadoWebhook.ENTREGADO.value


def test_entregas_visibles_para_el_cliente(http, db, cliente_a, monkeypatch):
    configurar(db, cliente_a)
    dte = emitir_dte_de(db, cliente_a, idempotency_key="a-1")
    webhooks.encolar(db, cliente_a.id, Evento.DTE_ACEPTADO.value,
                     webhooks.payload_dte(dte, Evento.DTE_ACEPTADO.value))
    db.commit()
    r = http.get("/v1/mi-cuenta/webhook/entregas", headers={"X-API-Key": cliente_a.clave})
    assert r.status_code == 200
    assert r.json()[0]["evento"] == "dte.aceptado"
    assert r.json()[0]["estado"] == "PENDIENTE"


def test_configurar_webhook_por_http_entrega_el_secreto(cliente):
    r = cliente.put(
        "/v1/mi-cuenta/webhook",
        json={"url": "https://erp.ejemplo.cl/sii", "eventos": ["dte.aceptado", "dte.rechazado"]},
    )
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["url"] == "https://erp.ejemplo.cl/sii"
    assert cuerpo["eventos"] == ["dte.aceptado", "dte.rechazado"]
    assert cuerpo["secreto"]

    # borrarlo deja al cliente sin avisos
    r = cliente.put("/v1/mi-cuenta/webhook", json={"url": None})
    assert r.json()["url"] is None
    assert r.json()["secreto"] is None
