"""Entorno de pruebas: todo corre OFFLINE (SII_ENVIO_HABILITADO=false).

Los tests no contactan al SII: generan, timbran, firman y validan contra los XSD oficiales, que
es donde esta el 90% de los errores de una integracion con el SII. El `.pfx` es autofirmado y los
CAF se generan al vuelo con la fecha de hoy (un CAF de mas de 6 meses se considera vencido).

Multi-cliente: cada test tiene dos clientes (`cliente_a` y `cliente_b`) con su propia clave de
API, su empresa y sus folios, para poder probar el aislamiento de verdad.
"""
from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

RAIZ = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
sys.path.insert(0, str(RAIZ / "src"))
sys.path.insert(0, str(FIXTURES))

# --- la configuracion se lee al importar sii_conector: hay que fijarla ANTES -----------------
_TMP = Path(tempfile.mkdtemp(prefix="sii-conector-test-"))
os.environ.update(
    {
        "SII_AMBIENTE": "certificacion",
        # SII_TEST_DATABASE_URL: correr la suite contra PostgreSQL, que es lo de produccion. OJO: cada
        # test borra todas las tablas, asi que tiene que ser una base desechable.
        "SII_DATABASE_URL": os.environ.get("SII_TEST_DATABASE_URL")
        or f"sqlite:///{(_TMP / 'test.db').as_posix()}",
        "SII_DATOS_DIR": str(_TMP),
        "SII_SECRET_KEY": Fernet.generate_key().decode(),
        "SII_ADMIN_KEY": "admin-de-prueba",
        "SII_ENVIO_HABILITADO": "false",
        "SII_WORKER_EN_PROCESO": "false",
        "SII_AUTH_DESHABILITADA": "false",
        "SII_LOG_LEVEL": "WARNING",
    }
)

from generar_caf_prueba import main as generar_caf  # noqa: E402

from sii_conector.db import SessionLocal, engine  # noqa: E402
from sii_conector.models import Base, Cliente, Empresa  # noqa: E402
from sii_conector.secretos import cifrar, limpiar_cache  # noqa: E402
from sii_conector.services import clientes as svc_clientes  # noqa: E402
from sii_conector.services import folios as svc_folios  # noqa: E402
from sii_conector.services import limites as svc_limites  # noqa: E402

CERT = FIXTURES / "certificado_prueba.pfx"
CERT_PASS = "prueba123"
RUT_EMPRESA = "76000000-0"
RUT_EMPRESA_B = "77000000-9"
RUT_FIRMANTE = "11111111-1"
ADMIN_KEY = "admin-de-prueba"


def caf_de_prueba(tipo: int, desde: int, hasta: int, rut: str = RUT_EMPRESA) -> bytes:
    """CAF falso con la fecha de hoy (el generador vive en tests/fixtures)."""
    return generar_caf(rut, "EMPRESA DE PRUEBA SPA", tipo, desde, hasta).encode("utf-8")


@dataclass
class Inquilino:
    """Un cliente del conector listo para usar en los tests."""

    cliente: Cliente
    empresa: Empresa
    clave: str

    @property
    def id(self) -> str:
        return self.cliente.id

    @property
    def rut(self) -> str:
        return self.empresa.rut


@pytest.fixture(autouse=True)
def _bd_limpia():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    limpiar_cache()
    svc_limites.regulador.reiniciar()   # las cubetas de ritmo viven en memoria del proceso
    yield


@pytest.fixture()
def db():
    with SessionLocal() as s:
        yield s
        s.commit()


def crear_inquilino(
    session,
    slug: str,
    rut: str = RUT_EMPRESA,
    ambiente: str = "certificacion",
    tipos: tuple[tuple[int, int, int], ...] = ((33, 1, 100), (39, 101, 200), (61, 301, 320)),
) -> Inquilino:
    cliente, clave = svc_clientes.crear_cliente(session, slug, f"Cliente {slug}")
    emp = Empresa(
        cliente_id=cliente.id,
        rut=rut,
        ambiente=ambiente,
        razon_social="EMPRESA DE PRUEBA SPA",
        giro="Servicios informaticos",
        acteco=620200,
        dir_origen="Av. Providencia 1234",
        cmna_origen="Providencia",
        ciudad_origen="Santiago",
        correo="intercambio@ejemplo.cl",
        fch_resol=date(2026, 1, 15),
        nro_resol=0,
        rut_envia=RUT_FIRMANTE,
        certificado_path=str(CERT),
        certificado_password=cifrar(CERT_PASS),
    )
    session.add(emp)
    session.flush()
    for tipo, desde, hasta in tipos:
        svc_folios.registrar_caf(session, emp, caf_de_prueba(tipo, desde, hasta, rut))
    session.commit()
    return Inquilino(cliente=cliente, empresa=emp, clave=clave)


@pytest.fixture()
def cliente_a(db) -> Inquilino:
    return crear_inquilino(db, "cliente-a", RUT_EMPRESA)


@pytest.fixture()
def cliente_b(db) -> Inquilino:
    return crear_inquilino(db, "cliente-b", RUT_EMPRESA_B)


@pytest.fixture()
def empresa(cliente_a) -> Empresa:
    """Atajo para los tests que solo necesitan una empresa operativa."""
    return cliente_a.empresa


@pytest.fixture()
def http():
    """TestClient sin autenticar: cada test pone su cabecera."""
    from fastapi.testclient import TestClient

    from sii_conector.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture()
def cliente(http, cliente_a):
    """TestClient autenticado como cliente_a (el caso habitual)."""
    http.headers.update({"X-API-Key": cliente_a.clave})
    return http


@pytest.fixture()
def admin(http):
    """TestClient con la clave de administracion (alta de clientes)."""
    http.headers.update({"X-Admin-Key": ADMIN_KEY})
    return http


@pytest.fixture()
def venta() -> dict:
    """Cuerpo tipico de POST /v1/dte: una factura afecta de $100.000 neto."""
    return {
        "empresa_rut": RUT_EMPRESA,
        "tipo_dte": 33,
        "forma_pago": 1,
        "receptor": {
            "rut": "77777777-7",
            "razon_social": "CLIENTE LTDA",
            "giro": "Comercio",
            "direccion": "Los Leones 100",
            "comuna": "Providencia",
            "ciudad": "Santiago",
        },
        "detalle": [
            {"nombre": "Servicio de desarrollo", "cantidad": 1, "precio": 100000, "unidad": "UN"}
        ],
    }


# --------------------------------------------------------------------- helpers
def emitir_dte(session, datos: dict):
    """Emite resolviendo el cliente desde el RUT del payload (en la API lo da la clave de API)."""
    from sqlalchemy import select

    from sii_conector.schemas import EmitirDteIn
    from sii_conector.services import emision

    entrada = EmitirDteIn(**datos)
    emp = session.scalar(select(Empresa).where(Empresa.rut == entrada.empresa_rut))
    assert emp is not None, f"la empresa {entrada.empresa_rut} no esta en la BD de prueba"
    return emision.emitir(session, entrada, emp.cliente_id)
