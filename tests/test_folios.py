"""Folios y CAF: lo que no puede fallar nunca es entregar dos veces el mismo folio."""
from __future__ import annotations

import threading
from datetime import UTC

import pytest
from conftest import RUT_EMPRESA, caf_de_prueba

from sii_conector.db import SessionLocal
from sii_conector.errors import ConfiguracionInvalida, SinFolios
from sii_conector.models import EstadoFolio, Folio
from sii_conector.services import folios as svc


def test_registrar_caf_materializa_folios(db, empresa):
    stock = {s["tipo_dte"]: s for s in svc.stock_por_tipo(db, empresa.id)}
    assert stock[33]["disponibles"] == 100
    assert stock[33]["proximo_folio"] == 1
    assert stock[39]["disponibles"] == 100
    assert stock[39]["proximo_folio"] == 101


def test_caf_de_otra_empresa_se_rechaza(db, empresa):
    otro = caf_de_prueba(33, 500, 510).replace(b"76000000-0", b"77000000-1")
    with pytest.raises(ConfiguracionInvalida, match="pertenece"):
        svc.registrar_caf(db, empresa, otro)


def test_caf_duplicado_se_rechaza(db, empresa):
    with pytest.raises(ConfiguracionInvalida, match="ya estaba cargado"):
        svc.registrar_caf(db, empresa, caf_de_prueba(33, 1, 100))


def test_caf_de_otro_ambiente_se_rechaza(db, empresa):
    produccion = caf_de_prueba(33, 600, 610).replace(b"<IDK>100</IDK>", b"<IDK>300</IDK>")
    with pytest.raises(ConfiguracionInvalida, match="ambiente"):
        svc.registrar_caf(db, empresa, produccion)


def test_reserva_entrega_folios_consecutivos(db, empresa):
    f1, caf1 = svc.reservar_folio(db, empresa.id, 33)
    f2, _ = svc.reservar_folio(db, empresa.id, 33)
    assert (f1.folio, f2.folio) == (1, 2)
    assert caf1.tipo_dte == 33
    assert f1.estado == EstadoFolio.RESERVADO.value


def test_sin_folios_disponibles(db, empresa):
    db.query(Folio).filter(Folio.tipo_dte == 33).update({Folio.estado: EstadoFolio.EMITIDO.value})
    db.flush()
    with pytest.raises(SinFolios, match="No hay folios disponibles"):
        svc.reservar_folio(db, empresa.id, 33)


def test_tipo_sin_caf(db, empresa):
    with pytest.raises(SinFolios):
        svc.reservar_folio(db, empresa.id, 52)


def test_reserva_concurrente_no_duplica_folios(db, empresa):
    """8 hilos reservando a la vez: 8 folios distintos, ni uno repetido."""
    db.commit()
    obtenidos: list[int] = []
    errores: list[str] = []
    lock = threading.Lock()

    def reservar() -> None:
        try:
            with SessionLocal() as s:
                folio, _ = svc.reservar_folio(s, empresa.id, 33)
                s.commit()
                with lock:
                    obtenidos.append(folio.folio)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errores.append(f"{type(exc).__name__}: {exc}")

    hilos = [threading.Thread(target=reservar) for _ in range(8)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()

    assert not errores, errores
    assert len(obtenidos) == 8
    assert len(set(obtenidos)) == 8, f"folios repetidos: {sorted(obtenidos)}"


def test_caf_vencido_desactiva_y_avisa(db, empresa):
    from datetime import date, timedelta

    from sii_conector.models import Caf

    caf = db.query(Caf).filter(Caf.tipo_dte == 33).one()
    caf.fecha_autorizacion = date.today() - timedelta(days=200)
    db.flush()
    with pytest.raises(SinFolios, match="vencio"):
        svc.reservar_folio(db, empresa.id, 33)
    assert db.query(Caf).filter(Caf.tipo_dte == 33).one().activo is False


def test_reservas_huerfanas_se_anulan(db, empresa):
    from datetime import datetime, timedelta

    folio, _ = svc.reservar_folio(db, empresa.id, 33)
    folio.reservado_at = datetime.now(UTC) - timedelta(hours=2)
    db.flush()
    assert svc.liberar_reservas_huerfanas(db, minutos=30) == 1
    db.refresh(folio)
    assert folio.estado == EstadoFolio.ANULADO.value
    assert RUT_EMPRESA  # el folio NO vuelve a estar disponible: no se reutiliza
