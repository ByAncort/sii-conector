"""Limites por cliente: ritmo (requests/minuto) y cuotas (volumen del periodo)."""
from __future__ import annotations

import pytest
from conftest import RUT_EMPRESA, RUT_FIRMANTE, emitir_dte

from sii_conector.config import settings
from sii_conector.errors import CuotaExcedida
from sii_conector.models import EstadoFolio, Folio
from sii_conector.services import limites
from sii_conector.services.limites import Cubeta


# ------------------------------------------------------------------ la cubeta
def test_cubeta_entrega_hasta_su_capacidad():
    c = Cubeta(capacidad=3, tasa=3 / 60, tokens=3, ultimo=0.0)
    assert [c.consumir(ahora=0.0)[0] for _ in range(3)] == [True, True, True]
    permitido, espera, restantes = c.consumir(ahora=0.0)
    assert permitido is False
    assert restantes == 0
    assert espera == pytest.approx(20.0)      # 3 por minuto = 1 cada 20 s


def test_cubeta_se_rellena_con_el_tiempo():
    c = Cubeta(capacidad=60, tasa=1.0, tokens=0, ultimo=0.0)
    assert c.consumir(ahora=0.0)[0] is False
    assert c.consumir(ahora=5.0)[0] is True   # 5 segundos = 5 tokens
    assert c.consumir(ahora=5.0)[0] is True


def test_cubeta_no_acumula_mas_que_su_capacidad():
    c = Cubeta(capacidad=10, tasa=10 / 60, tokens=0, ultimo=0.0)
    c.consumir(ahora=100_000.0)               # muchisimo tiempo despues
    assert c.tokens == pytest.approx(9.0)


# ------------------------------------------------------------------ ritmo por HTTP
def plan(db, inquilino, **campos):
    for k, v in campos.items():
        setattr(inquilino.cliente, k, v)
    db.commit()


def test_limite_general_devuelve_429_con_retry_after(http, db, cliente_a):
    plan(db, cliente_a, limite_api_minuto=3)
    cab = {"X-API-Key": cliente_a.clave}

    for i in range(3):
        r = http.get("/v1/mi-cuenta", headers=cab)
        assert r.status_code == 200, f"request {i + 1}"
        assert r.headers["X-RateLimit-Limit"] == "3"
        assert r.headers["X-RateLimit-Remaining"] == str(2 - i)

    r = http.get("/v1/mi-cuenta", headers=cab)
    assert r.status_code == 429
    assert r.json()["error"] == "limite_de_tasa"
    assert int(r.headers["Retry-After"]) >= 1


def test_el_limite_es_por_cliente(http, db, cliente_a, cliente_b):
    plan(db, cliente_a, limite_api_minuto=1)
    plan(db, cliente_b, limite_api_minuto=1)

    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).status_code == 200
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).status_code == 429
    # el cliente B no paga por la inundacion de A
    assert http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_b.clave}).status_code == 200


def test_emision_tiene_su_propio_presupuesto(http, db, cliente_a, venta):
    """Emitir cuesta firmas RSA: su limite es aparte y mas bajo que el de lectura."""
    plan(db, cliente_a, limite_api_minuto=100, limite_emision_minuto=1)
    cab = {"X-API-Key": cliente_a.clave}

    r = http.post("/v1/dte", json={**venta, "idempotency_key": "v1"}, headers=cab)
    assert r.status_code == 201
    assert r.headers["X-RateLimit-Clase"] == "emision"

    r = http.post("/v1/dte", json={**venta, "idempotency_key": "v2"}, headers=cab)
    assert r.status_code == 429
    assert r.json()["error"] == "limite_de_tasa"

    # y las lecturas siguen funcionando: el presupuesto general esta intacto
    assert http.get("/v1/dte", headers=cab).status_code == 200


def test_cero_significa_sin_limite(http, db, cliente_a, monkeypatch):
    monkeypatch.setattr(settings, "limite_api_minuto", 0)
    plan(db, cliente_a, limite_api_minuto=0)
    cab = {"X-API-Key": cliente_a.clave}
    for _ in range(25):
        assert http.get("/v1/mi-cuenta", headers=cab).status_code == 200
    assert "X-RateLimit-Limit" not in http.get("/v1/mi-cuenta", headers=cab).headers


def test_el_interruptor_general_apaga_los_limites(http, db, cliente_a, monkeypatch):
    plan(db, cliente_a, limite_api_minuto=1)
    monkeypatch.setattr(settings, "limites_habilitados", False)
    cab = {"X-API-Key": cliente_a.clave}
    for _ in range(5):
        assert http.get("/v1/mi-cuenta", headers=cab).status_code == 200


def test_health_nunca_se_limita(http, db, cliente_a):
    plan(db, cliente_a, limite_api_minuto=1)
    http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave})
    for _ in range(10):
        assert http.get("/health").status_code == 200


def test_cambiar_el_plan_en_caliente(http, db, cliente_a):
    plan(db, cliente_a, limite_api_minuto=1)
    cab = {"X-API-Key": cliente_a.clave}
    assert http.get("/v1/mi-cuenta", headers=cab).status_code == 200
    assert http.get("/v1/mi-cuenta", headers=cab).status_code == 429

    plan(db, cliente_a, limite_api_minuto=100)
    assert http.get("/v1/mi-cuenta", headers=cab).status_code == 200


def test_rechazos_por_ritmo_quedan_a_la_vista(http, db, cliente_a):
    plan(db, cliente_a, limite_api_minuto=1)
    cab = {"X-API-Key": cliente_a.clave}
    http.get("/v1/mi-cuenta", headers=cab)
    for _ in range(3):
        http.get("/v1/mi-cuenta", headers=cab)

    plan(db, cliente_a, limite_api_minuto=1000)
    ritmo = {r["clase"]: r for r in http.get("/v1/mi-cuenta/consumo", headers=cab).json()["ritmo"]}
    assert ritmo["api"]["rechazados_en_este_proceso"] == 3


# ------------------------------------------------------------------ cuota de documentos
def test_cuota_mensual_corta_la_emision(db, cliente_a, venta):
    plan(db, cliente_a, cuota_documentos_mes=2)
    emitir_dte(db, {**venta, "idempotency_key": "v1"})
    emitir_dte(db, {**venta, "idempotency_key": "v2"})
    with pytest.raises(CuotaExcedida, match="Cuota mensual agotada"):
        emitir_dte(db, {**venta, "idempotency_key": "v3"})


def test_la_cuota_agotada_no_consume_folio(http, db, cliente_a, venta):
    """Un folio gastado no lo devuelve el SII: la cuota se cobra antes de reservarlo."""
    plan(db, cliente_a, cuota_documentos_mes=1)
    cab = {"X-API-Key": cliente_a.clave}

    assert http.post("/v1/dte", json={**venta, "idempotency_key": "v1"}, headers=cab).status_code == 201
    r = http.post("/v1/dte", json={**venta, "idempotency_key": "v2"}, headers=cab)
    assert r.status_code == 429
    assert r.json()["error"] == "cuota_excedida"
    assert r.json()["detalle"]["cuota"] == 1

    disponibles = db.query(Folio).filter(
        Folio.tipo_dte == 33, Folio.estado == EstadoFolio.DISPONIBLE.value
    ).count()
    assert disponibles == 99          # solo se gasto el folio del documento que si se emitio


def test_reintento_idempotente_no_gasta_cuota(db, cliente_a, venta):
    plan(db, cliente_a, cuota_documentos_mes=1)
    primero = emitir_dte(db, {**venta, "idempotency_key": "SO-1"})
    segundo = emitir_dte(db, {**venta, "idempotency_key": "SO-1"})
    assert primero.id == segundo.id
    assert limites.consumo(db, cliente_a.id).documentos == 1


def test_la_cuota_es_por_cliente(db, cliente_a, cliente_b, venta):
    plan(db, cliente_a, cuota_documentos_mes=1)
    plan(db, cliente_b, cuota_documentos_mes=1)
    emitir_dte(db, {**venta, "idempotency_key": "a1"})
    with pytest.raises(CuotaExcedida):
        emitir_dte(db, {**venta, "idempotency_key": "a2"})

    # B tiene su propia cuota intacta
    from conftest import RUT_EMPRESA_B

    emitir_dte(db, {**venta, "empresa_rut": RUT_EMPRESA_B, "idempotency_key": "b1"})
    assert limites.consumo(db, cliente_b.id).documentos == 1


def test_la_cuota_se_renueva_con_el_periodo(db, cliente_a, venta, monkeypatch):
    plan(db, cliente_a, cuota_documentos_mes=1)
    monkeypatch.setattr(limites, "periodo_actual", lambda: "2026-11")
    emitir_dte(db, {**venta, "idempotency_key": "v1"})
    with pytest.raises(CuotaExcedida):
        emitir_dte(db, {**venta, "idempotency_key": "v2"})

    monkeypatch.setattr(limites, "periodo_actual", lambda: "2026-12")
    emitir_dte(db, {**venta, "idempotency_key": "v3"})
    assert limites.consumo(db, cliente_a.id, "2026-11").documentos == 1
    assert limites.consumo(db, cliente_a.id, "2026-12").documentos == 1


def test_sin_cuota_configurada_no_hay_tope(db, cliente_a, venta):
    plan(db, cliente_a, cuota_documentos_mes=0)
    for i in range(5):
        emitir_dte(db, {**venta, "idempotency_key": f"v{i}"})
    assert limites.consumo(db, cliente_a.id).documentos == 5


# ------------------------------------------------------------------ cuota de empresas
def test_cuota_de_empresas(http, db, cliente_a):
    plan(db, cliente_a, cuota_empresas=1)    # ya tiene una registrada
    r = http.post(
        "/v1/empresas",
        json={
            "rut": "76900000-3",
            "razon_social": "SEGUNDA SPA",
            "giro": "Giro",
            "direccion": "Calle 1",
            "comuna": "Santiago",
            "fecha_resolucion": "2026-01-15",
            "rut_firmante": RUT_FIRMANTE,
        },
        headers={"X-API-Key": cliente_a.clave},
    )
    assert r.status_code == 429
    assert r.json()["error"] == "cuota_excedida"
    assert "1 empresa(s)" in r.json()["mensaje"]


# ------------------------------------------------------------------ informe de consumo
def test_consumo_informa_lo_gastado_y_lo_disponible(http, db, cliente_a, venta):
    plan(db, cliente_a, cuota_documentos_mes=10, cuota_empresas=3)
    cab = {"X-API-Key": cliente_a.clave}
    for i in range(2):
        http.post("/v1/dte", json={**venta, "idempotency_key": f"v{i}"}, headers=cab)
    http.post("/v1/cola/procesar", headers=cab)

    cuerpo = http.get("/v1/mi-cuenta/consumo", headers=cab).json()
    assert cuerpo["documentos_emitidos"] == 2
    assert cuerpo["cuota_documentos_mes"] == 10
    assert cuerpo["documentos_disponibles"] == 8
    assert cuerpo["sobres_enviados"] == 1
    assert cuerpo["empresas"] == 1
    assert cuerpo["cuota_empresas"] == 3
    assert {r["clase"] for r in cuerpo["ritmo"]} == {"api", "emision"}


def test_sin_cuota_el_consumo_no_promete_un_disponible(http, cliente_a):
    cuerpo = http.get("/v1/mi-cuenta/consumo", headers={"X-API-Key": cliente_a.clave}).json()
    assert cuerpo["cuota_documentos_mes"] == 0
    assert cuerpo["documentos_disponibles"] is None


def test_rechazos_del_sii_se_cuentan_aparte(db, cliente_a, venta):
    emitir_dte(db, {**venta, "idempotency_key": "v1"})
    limites.contar_rechazo_sii(db, cliente_a.id, 1)
    fila = limites.consumo(db, cliente_a.id)
    assert (fila.documentos, fila.documentos_rechazados) == (1, 1)


# ------------------------------------------------------------------ administracion
def test_admin_fija_el_plan(admin, http, db, cliente_a, venta):
    r = admin.put(
        "/v1/admin/clientes/cliente-a/limites",
        json={"limite_emision_minuto": 1, "cuota_documentos_mes": 5},
    )
    assert r.status_code == 200, r.text
    assert r.json()["cuota_documentos_mes"] == 5
    assert r.json()["por_defecto"]["limite_api_minuto"] == settings.limite_api_minuto

    cab = {"X-API-Key": cliente_a.clave}
    assert http.post("/v1/dte", json={**venta, "idempotency_key": "v1"}, headers=cab).status_code == 201
    assert http.post("/v1/dte", json={**venta, "idempotency_key": "v2"}, headers=cab).status_code == 429


def test_admin_ve_el_consumo_de_un_cliente(admin, db, cliente_a, venta):
    emitir_dte(db, {**venta, "idempotency_key": "v1"})
    db.commit()
    r = admin.get("/v1/admin/clientes/cliente-a/consumo")
    assert r.status_code == 200
    assert r.json()["documentos_emitidos"] == 1


def test_el_cliente_no_puede_cambiar_su_propio_plan(cliente):
    r = cliente.put("/v1/admin/clientes/cliente-a/limites", json={"cuota_documentos_mes": 999999})
    assert r.status_code == 401


def test_mi_cuenta_muestra_el_plan(http, db, cliente_a):
    plan(db, cliente_a, cuota_documentos_mes=100)
    cuerpo = http.get("/v1/mi-cuenta", headers={"X-API-Key": cliente_a.clave}).json()
    assert cuerpo["limites"]["cuota_documentos_mes"] == 100


# ------------------------------------------------------------------ salud
def test_salud_avisa_antes_de_que_se_agote_la_cuota(db, cliente_a, venta, monkeypatch):
    from sii_conector.services import salud

    monkeypatch.setattr(settings, "aviso_cuota_pct", 70)
    plan(db, cliente_a, cuota_documentos_mes=4)
    for i in range(3):
        emitir_dte(db, {**venta, "idempotency_key": f"v{i}"})

    avisos = {c["asunto"]: c for c in salud.chequear(db, cliente_a.id)}
    assert avisos["cuota cliente-a"]["nivel"] == "aviso"
    assert "75% consumido" in avisos["cuota cliente-a"]["detalle"]

    emitir_dte(db, {**venta, "idempotency_key": "v4"})
    avisos = {c["asunto"]: c for c in salud.chequear(db, cliente_a.id)}
    assert avisos["cuota cliente-a"]["nivel"] == "error"
    assert "agotada" in avisos["cuota cliente-a"]["detalle"]


def test_salud_de_un_cliente_no_menciona_la_cuota_del_otro(db, cliente_a, cliente_b, venta):
    from sii_conector.services import salud

    plan(db, cliente_b, cuota_documentos_mes=1)
    from conftest import RUT_EMPRESA_B

    emitir_dte(db, {**venta, "empresa_rut": RUT_EMPRESA_B, "idempotency_key": "b1"})

    texto = " ".join(c["asunto"] for c in salud.chequear(db, cliente_a.id))
    assert "cliente-b" not in texto
    assert RUT_EMPRESA in " ".join(c["asunto"] for c in salud.chequear(db, cliente_a.id))
