"""Contrato HTTP: el recorrido que hace el ERP de punta a punta."""
from __future__ import annotations

from conftest import CERT, CERT_PASS, RUT_EMPRESA, RUT_FIRMANTE, caf_de_prueba


def test_health_sin_autenticacion(http):
    r = http.get("/health")
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["estado"] == "ok"
    assert cuerpo["ambiente"] == "certificacion"
    assert cuerpo["envio_habilitado"] is False


def test_falta_api_key(http):
    assert http.get("/v1/empresas").status_code == 401
    assert http.get("/v1/empresas", headers={"X-API-Key": "equivocada"}).status_code == 401


def test_openapi_se_genera(http):
    r = http.get("/openapi.json")
    assert r.status_code == 200
    rutas = r.json()["paths"]
    for esperada in (
        "/v1/dte", "/v1/empresas", "/v1/envios", "/v1/cola/procesar", "/v1/rvd",
        "/v1/admin/clientes", "/v1/mi-cuenta", "/v1/mi-cuenta/webhook",
    ):
        assert esperada in rutas


def test_onboarding_completo_de_un_cliente(admin, http):
    """Recorrido real de incorporacion: cliente -> clave -> empresa -> certificado -> CAF."""
    r = admin.post("/v1/admin/clientes", json={"slug": "ferreteria-lopez", "nombre": "Ferreteria Lopez"})
    assert r.status_code == 201, r.text
    clave = r.json()["clave"]
    assert clave and clave.startswith("sii_")

    erp = {"X-API-Key": clave}
    alta = {
        "rut": "76500000-9",
        "razon_social": "FERRETERIA LOPEZ SPA",
        "giro": "Venta de materiales",
        "acteco": 471100,
        "direccion": "Av. Matta 500",
        "comuna": "Santiago",
        "ciudad": "Santiago",
        "fecha_resolucion": "2026-01-15",
        "numero_resolucion": 0,
        "rut_firmante": RUT_FIRMANTE,
    }
    r = http.post("/v1/empresas", json=alta, headers=erp)
    assert r.status_code == 201, r.text
    assert r.json()["ambiente"] == "certificacion"
    assert r.json()["certificado_cargado"] is False

    # el certificado se sube por API y queda cifrado en la base
    with open(CERT, "rb") as fh:
        r = http.post(
            "/v1/empresas/76500000-9/certificado",
            files={"archivo": ("firmante.pfx", fh.read(), "application/x-pkcs12")},
            data={"password": CERT_PASS},
            headers=erp,
        )
    assert r.status_code == 200, r.text
    assert r.json()["certificado_cargado"] is True
    assert r.json()["certificado_vigente_hasta"]

    r = http.post(
        "/v1/empresas/76500000-9/caf",
        files={"archivo": ("caf33.xml", caf_de_prueba(33, 1, 50, "76500000-9"), "text/xml")},
        headers=erp,
    )
    assert r.status_code == 201, r.text
    assert r.json()["folios_disponibles"] == 50

    # y ya puede emitir con el certificado que subio
    r = http.post(
        "/v1/dte",
        json={
            "empresa_rut": "76500000-9",
            "tipo_dte": 33,
            "receptor": {"rut": "77777777-7", "razon_social": "CLIENTE LTDA",
                         "direccion": "X 1", "comuna": "Santiago"},
            "detalle": [{"nombre": "Fierro", "cantidad": 3, "precio": 5000}],
        },
        headers=erp,
    )
    assert r.status_code == 201, r.text
    assert r.json()["folio"] == 1
    assert r.json()["totales"]["total"] == 17850


def test_clave_de_admin_obligatoria(http):
    r = http.post("/v1/admin/clientes", json={"slug": "sin-permiso", "nombre": "Cliente X"})
    assert r.status_code == 401
    r = http.post(
        "/v1/admin/clientes",
        json={"slug": "sin-permiso", "nombre": "Cliente X"},
        headers={"X-Admin-Key": "equivocada"},
    )
    assert r.status_code == 401


def test_clave_de_cliente_no_sirve_para_admin(cliente):
    assert cliente.post("/v1/admin/clientes", json={"slug": "intruso", "nombre": "Cliente X"}).status_code == 401


def test_slug_duplicado(admin):
    assert admin.post("/v1/admin/clientes", json={"slug": "duplicado", "nombre": "Cliente A"}).status_code == 201
    r = admin.post("/v1/admin/clientes", json={"slug": "duplicado", "nombre": "Cliente B"})
    assert r.status_code == 409


def test_empresa_en_produccion_se_rechaza_en_certificacion(cliente):
    """Un despliegue de certificacion no debe poder emitir documentos reales."""
    r = cliente.post(
        "/v1/empresas",
        json={
            "rut": "76900000-3",
            "razon_social": "OTRA SPA",
            "giro": "Giro",
            "direccion": "Calle 1",
            "comuna": "Santiago",
            "fecha_resolucion": "2026-01-15",
            "rut_firmante": RUT_FIRMANTE,
            "ambiente": "produccion",
        },
    )
    assert r.status_code == 409
    assert "no admite empresas en produccion" in r.json()["mensaje"]


def test_mi_cuenta(cliente, cliente_a):
    r = cliente.get("/v1/mi-cuenta")
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["slug"] == "cliente-a"
    assert cuerpo["claves_activas"] == 1
    assert [e["rut"] for e in cuerpo["empresas"]] == [RUT_EMPRESA]


def test_caf_invalido(cliente, empresa):
    r = cliente.post(
        f"/v1/empresas/{RUT_EMPRESA}/caf",
        files={"archivo": ("basura.xml", b"<esto>no es un CAF</esto>", "text/xml")},
    )
    assert r.status_code == 409
    assert r.json()["error"] == "configuracion_invalida"


def test_emitir_consultar_y_descargar(cliente, empresa, venta):
    r = cliente.post("/v1/dte", json={**venta, "idempotency_key": "venta-1"})
    assert r.status_code == 201, r.text
    dte = r.json()
    assert dte["folio"] == 1
    assert dte["totales"] == {"neto": 100000, "exento": 0, "iva": 19000, "total": 119000}
    assert dte["estado"] == "ENCOLADO"
    assert dte["track_id"] is None

    # idempotencia a nivel HTTP: el mismo folio, no uno nuevo
    r2 = cliente.post("/v1/dte", json={**venta, "idempotency_key": "venta-1"})
    assert r2.json()["id"] == dte["id"]
    assert r2.json()["folio"] == 1

    r = cliente.get(f"/v1/dte/{dte['id']}")
    assert r.status_code == 200
    assert r.json()["hash_documento"] == dte["hash_documento"]

    r = cliente.get(dte["enlaces"]["xml"])
    assert r.status_code == 200
    assert r.content.startswith(b'<?xml version="1.0" encoding="ISO-8859-1"?>')
    assert b"<TED" in r.content
    assert "attachment" in r.headers["content-disposition"]

    r = cliente.get(dte["enlaces"]["timbre_png"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"

    r = cliente.get(dte["enlaces"]["timbre_svg"])
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in r.content

    r = cliente.get(dte["enlaces"]["ted_xml"])
    assert r.status_code == 200
    assert b"<TED" in r.content and b"<FRMT" in r.content

    r = cliente.get("/v1/dte", params={"empresa_rut": RUT_EMPRESA, "estado": "ENCOLADO"})
    assert [d["folio"] for d in r.json()] == [1]


def test_dte_inexistente(cliente, empresa):
    r = cliente.get("/v1/dte/noexiste")
    assert r.status_code == 404
    assert r.json()["error"] == "no_encontrado"


def test_sin_folios_devuelve_409(cliente, empresa, venta):
    r = cliente.post("/v1/dte", json={**venta, "tipo_dte": 52})
    assert r.status_code == 409
    assert r.json()["error"] == "sin_folios"


def test_payload_invalido_devuelve_422(cliente, empresa, venta):
    r = cliente.post("/v1/dte", json={**venta, "tipo_dte": 110})
    assert r.status_code == 422
    r = cliente.post("/v1/dte", json={**venta, "detalle": []})
    assert r.status_code == 422


def test_cola_y_envios(cliente, empresa, venta):
    for i in range(2):
        assert cliente.post("/v1/dte", json={**venta, "idempotency_key": f"v{i}"}).status_code == 201

    r = cliente.post("/v1/cola/procesar")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["sobres_creados"] == 1
    assert res["documentos_encolados"] == 2
    envio = res["envios"][0]
    assert envio["estado"] == "SIMULADO"
    assert envio["nro_documentos"] == 2

    r = cliente.get(f"/v1/envios/{envio['id']}/xml")
    assert r.status_code == 200
    assert b"EnvioDTE" in r.content

    r = cliente.get("/v1/envios", params={"estado": "SIMULADO"})
    assert len(r.json()) == 1

    # consultar estados contra el SII esta deshabilitado en este ambiente
    r = cliente.post(f"/v1/envios/{envio['id']}/consultar")
    assert r.status_code == 502
    assert "ENVIO_HABILITADO" in r.json()["mensaje"]


def test_rvd_por_api(cliente, empresa, venta):
    from datetime import date

    boleta = {**venta, "tipo_dte": 39, "forma_pago": None,
              "detalle": [{"nombre": "Cafe", "cantidad": 1, "precio": 1190}]}
    assert cliente.post("/v1/dte", json=boleta).status_code == 201

    r = cliente.post("/v1/rvd", json={"empresa_rut": RUT_EMPRESA, "fecha": date.today().isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["tipo_sobre"] == "ConsumoFolios"
    assert r.json()["estado"] == "SIMULADO"


def test_salud_reporta_chequeos(cliente, empresa):
    r = cliente.get("/v1/salud")
    assert r.status_code == 200
    cuerpo = r.json()
    assert cuerpo["ambiente"] == "certificacion"
    asuntos = {c["asunto"]: c for c in cuerpo["chequeos"]}
    assert f"certificado {RUT_EMPRESA}" in asuntos
    assert asuntos[f"certificado {RUT_EMPRESA}"]["nivel"] == "ok"


def test_anular_documento(cliente, empresa, venta):
    dte = cliente.post("/v1/dte", json={**venta, "encolar": False}).json()
    r = cliente.post(f"/v1/dte/{dte['id']}/anular", json={"motivo": "error de digitacion"})
    assert r.status_code == 200
    assert r.json()["estado"] == "ANULADO"
