"""Worker: scheduler propio y ciclo completo offline."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from conftest import emitir_dte

from sii_conector.db import SessionLocal
from sii_conector.models import Envio, EstadoEnvio, JobRun
from sii_conector.worker import Job, ejecutar_vencidos, job_cola, jobs


# --------------------------------------------------------------- scheduler
def test_job_por_intervalo():
    job = Job("x", job_cola, cada_segundos=60)
    ahora = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    assert job.vencido(None, ahora) is True
    assert job.vencido(ahora - timedelta(seconds=30), ahora) is False
    assert job.vencido(ahora - timedelta(seconds=61), ahora) is True


def test_job_diario_respeta_la_hora():
    job = Job("rvd", job_cola, hora_diaria="23:55")
    antes = datetime(2026, 11, 24, 23, 54, tzinfo=UTC)
    despues = datetime(2026, 11, 24, 23, 56, tzinfo=UTC)
    assert job.vencido(None, antes) is False
    assert job.vencido(None, despues) is True
    # ya corrio hoy despues de la hora objetivo: no se repite
    assert job.vencido(datetime(2026, 11, 24, 23, 55, 30, tzinfo=UTC), despues) is False
    # corrio ayer: toca de nuevo
    assert job.vencido(datetime(2026, 11, 23, 23, 56, tzinfo=UTC), despues) is True


def test_todos_los_jobs_tienen_horario():
    for job in jobs():
        assert (job.cada_segundos is None) != (job.hora_diaria is None), job.nombre


# --------------------------------------------------------------- ejecucion
def test_ejecutar_vencidos_registra_el_resultado(db, empresa, venta):
    emitir_dte(db, {**venta, "idempotency_key": "w-1"})
    db.commit()

    resultados = ejecutar_vencidos()
    assert "cola" in resultados
    assert "sobres=1" in resultados["cola"]
    assert not any(v.startswith("ERROR") for v in resultados.values()), resultados

    with SessionLocal() as s:
        fila = s.get(JobRun, "cola")
        assert fila is not None and fila.ultima_ejecucion is not None
        sobre = s.query(Envio).one()
        assert sobre.estado == EstadoEnvio.SIMULADO.value
        assert sobre.nro_documentos == 1


def test_estados_se_omite_sin_envio_habilitado(db, empresa):
    db.commit()
    resultados = ejecutar_vencidos([j for j in jobs() if j.nombre == "estados"])
    assert resultados["estados"].startswith("omitido")


def forzar(nombre: str) -> Job:
    """Un job diario solo corre pasada su hora: para probarlo se fuerza su turno."""
    job = next(j for j in jobs() if j.nombre == nombre)
    job.hora_diaria, job.cada_segundos = None, 0
    return job


def test_job_de_salud_no_revienta(db, empresa):
    db.commit()
    resultados = ejecutar_vencidos([forzar("salud")])
    assert resultados["salud"].startswith("errores=")


def test_job_rvd_sin_boletas(db, empresa):
    db.commit()
    resultados = ejecutar_vencidos([forzar("rvd")])
    assert resultados["rvd"] == "sin boletas que resumir"


def test_job_rvd_con_boletas(db, empresa, venta):
    emitir_dte(
        db,
        {
            **venta,
            "tipo_dte": 39,
            "forma_pago": None,
            "detalle": [{"nombre": "Cafe", "cantidad": 1, "precio": 1190}],
        },
    )
    db.commit()
    resultados = ejecutar_vencidos([forzar("rvd")])
    assert resultados["rvd"] == f"{empresa.rut}:SIMULADO"

    with SessionLocal() as s:
        sobre = s.query(Envio).filter(Envio.tipo_sobre == "ConsumoFolios").one()
        assert sobre.nro_documentos == 1
