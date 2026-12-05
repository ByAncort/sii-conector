"""Resumen de Ventas Diarias (ConsumoFolios)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from conftest import emitir_dte
from lxml import etree

from sii_conector.errors import SolicitudInvalida
from sii_conector.models import EstadoEnvio
from sii_conector.services import rvd as svc
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.validar import chequeos_previos, validar

NS = f"{{{SIIDTE_NS}}}"
XSD = "src/sii_toolkit/xsd"


def test_rangos_agrupa_consecutivos():
    assert svc.rangos([1, 2, 3, 7, 8, 10]) == [(1, 3), (7, 8), (10, 10)]
    assert svc.rangos([]) == []
    assert svc.rangos([5]) == [(5, 5)]
    assert svc.rangos([3, 1, 2]) == [(1, 3)]


def emitir_boletas(db, venta, cuantas: int, precio: int = 2500):
    for i in range(cuantas):
        emitir_dte(
            db,
            {
                **venta,
                "tipo_dte": 39,
                "forma_pago": None,
                "idempotency_key": f"b-{i}",
                "detalle": [{"nombre": "Cafe", "cantidad": 1, "precio": precio}],
            },
        )


def test_rvd_del_dia_valida_contra_xsd(db, empresa, venta):
    emitir_boletas(db, venta, 3)
    sobre = svc.generar_rvd(db, empresa.rut, date.today(), empresa.cliente_id)

    assert sobre.tipo_sobre == "ConsumoFolios"
    assert sobre.canal == "dte"          # el RVD se sube por DTEUpload, no por la API de boletas
    assert sobre.estado == EstadoEnvio.SIMULADO.value
    assert chequeos_previos(sobre.xml) == []

    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores

    raiz = etree.fromstring(sobre.xml)
    assert raiz.tag == NS + "ConsumoFolios"
    resumen = raiz.find(f".//{NS}Resumen")
    assert resumen.findtext(f"{NS}TipoDocumento") == "39"
    assert resumen.findtext(f"{NS}FoliosEmitidos") == "3"
    assert resumen.findtext(f"{NS}MntTotal") == "7500"
    assert resumen.findtext(f"{NS}RangoUtilizados/{NS}Inicial") == "101"
    assert resumen.findtext(f"{NS}RangoUtilizados/{NS}Final") == "103"


def test_rvd_sin_ventas_se_envia_en_cero(db, empresa, venta):
    sobre = svc.generar_rvd(db, empresa.rut, date.today(), empresa.cliente_id)
    ok, errores = validar(sobre.xml, XSD)
    assert ok, errores
    resumen = etree.fromstring(sobre.xml).find(f".//{NS}Resumen")
    assert resumen.findtext(f"{NS}FoliosEmitidos") == "0"
    assert resumen.findtext(f"{NS}MntTotal") == "0"


def test_rvd_duplicado_exige_secuencia(db, empresa, venta):
    emitir_boletas(db, venta, 1)
    primero = svc.generar_rvd(db, empresa.rut, date.today(), empresa.cliente_id)
    primero.estado = EstadoEnvio.ENVIADO.value   # simula que el SII lo acepto
    primero.track_id = "999"
    db.flush()

    with pytest.raises(SolicitudInvalida, match="secuencia"):
        svc.generar_rvd(db, empresa.rut, date.today(), empresa.cliente_id)

    correccion = svc.generar_rvd(db, empresa.rut, date.today(), empresa.cliente_id, secuencia=2)
    assert correccion.respuestas["secuencia"] == 2
    assert etree.fromstring(correccion.xml).findtext(f".//{NS}SecEnvio") == "2"


def test_rvd_de_dia_futuro_se_rechaza(db, empresa):
    with pytest.raises(SolicitudInvalida, match="futuro"):
        svc.generar_rvd(db, empresa.rut, date.today() + timedelta(days=1), empresa.cliente_id)


def test_pendiente_de_hoy(db, empresa, venta):
    assert svc.rvd_pendiente_de_hoy(db, empresa) is False
    emitir_boletas(db, venta, 1)
    assert svc.rvd_pendiente_de_hoy(db, empresa) is True
    svc.generar_rvd(db, empresa.rut, date.today(), empresa.cliente_id)
    assert svc.rvd_pendiente_de_hoy(db, empresa) is False
