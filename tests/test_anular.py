"""Anular un documento que esta en un sobre: no puede salir igual hacia el SII."""
from __future__ import annotations

import pytest
from conftest import emitir_dte

from sii_conector.config import settings
from sii_conector.errors import ErrorSii, SolicitudInvalida
from sii_conector.models import Dte, EstadoDte, EstadoEnvio
from sii_conector.services import emision, sobres


def en_sobre(db, venta, monkeypatch, falla: Exception | None = None):
    """Dos documentos en un sobre sin enviar (simulado, o con una subida fallida)."""
    docs = [emitir_dte(db, {**venta, "idempotency_key": f"a-{i}"}) for i in range(2)]
    if falla:
        def subir(*_a, **_k):
            raise falla
        monkeypatch.setattr(settings, "envio_habilitado", True)
        monkeypatch.setattr(sobres, "obtener_token", subir)
    sobre = sobres.procesar_cola(db)["envios"][0]
    for d in docs:
        db.refresh(d)
    return docs, sobre


@pytest.mark.parametrize("falla", [None, ErrorSii("No se pudo autenticar en el SII")])
def test_el_anulado_no_se_envia_y_los_demas_van_en_otro_sobre(db, empresa, venta, monkeypatch, falla):
    (anulado, otro), sobre = en_sobre(db, venta, monkeypatch, falla)

    emision.anular_dte(db, anulado.id, "error", anulado.cliente_id)

    assert anulado.estado == EstadoDte.ANULADO.value
    assert sobre.estado == EstadoEnvio.ANULADO.value
    with pytest.raises(SolicitudInvalida, match="se retiro"):
        sobres.reintentar(db, sobre.id, sobre.cliente_id)

    nuevo = sobres.procesar_cola(db)["envios"]
    assert len(nuevo) == 1 and nuevo[0].id != sobre.id
    assert [d.id for d in db.query(Dte).filter(Dte.envio_id == nuevo[0].id)] == [otro.id]


def test_si_una_subida_quedo_sin_respuesta_no_se_anula(db, empresa, venta, monkeypatch):
    (doc, _), sobre = en_sobre(db, venta, monkeypatch, TimeoutError("sin respuesta"))

    with pytest.raises(SolicitudInvalida, match="nota de credito"):
        emision.anular_dte(db, doc.id, "error", doc.cliente_id)

    assert doc.estado == EstadoDte.ENCOLADO.value
    assert sobre.estado == EstadoEnvio.PENDIENTE.value


def test_anular_dos_veces_no_cambia_nada(db, empresa, venta):
    doc = emitir_dte(db, venta)
    emision.anular_dte(db, doc.id, "uno", doc.cliente_id)
    assert emision.anular_dte(db, doc.id, "dos", doc.cliente_id).glosa_sii.endswith("uno")
