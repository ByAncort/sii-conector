"""Worker: la mitad asincrona del puente.

    python -m sii_conector.worker            # bucle permanente
    python -m sii_conector.worker --once     # ejecuta los jobs vencidos y termina (cron / CI)

Jobs:
    cola              cada SII_INTERVALO_COLA        arma sobres y los sube al SII
    estados           cada SII_INTERVALO_ESTADOS     QueryEstUp / API boletas de lo enviado
    webhooks          cada SII_INTERVALO_WEBHOOKS    avisa al ERP de cada cambio de estado
    folios_huerfanos  cada 10 min                    anula folios reservados sin DTE
    rvd               diario a SII_RVD_HORA          Resumen de Ventas Diarias del dia
    salud             diario 08:00                   alerta de certificado, CAF, folios y cola

Por que un scheduler propio y no Celery/APScheduler: son cinco jobs, el estado vive en la BD
(tabla `job_run`, asi un reinicio no se salta el RVD) y no se gana nada agregando un broker.
Si el volumen crece, el reemplazo natural es un worker por cola en Redis/RabbitMQ sin tocar
`services/` (ver ARQUITECTURA.md).
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import crear_tablas, sesion
from .models import Empresa, JobRun
from .services import estados, folios, salud, sobres, webhooks
from .services import rvd as svc_rvd
from .tiempo import ahora_local

log = logging.getLogger("sii_conector.worker")

# --------------------------------------------------------------------- jobs
def job_cola(db: Session) -> str:
    res = sobres.procesar_cola(db)
    if res["errores"]:
        for e in res["errores"]:
            log.error("cola: %s", e)
    return (
        f"sobres={res['sobres_creados']} documentos={res['documentos_encolados']} "
        f"enviados={res['enviados']} errores={len(res['errores'])}"
    )


def job_estados(db: Session) -> str:
    if not settings.envio_habilitado:
        return "omitido (SII_ENVIO_HABILITADO=false)"
    res = estados.consultar_pendientes(db)
    for e in res["errores"]:
        log.warning("estados: %s", e)
    return f"consultados={res['consultados']} finalizados={res['finalizados']}"


def job_webhooks(db: Session) -> str:
    res = webhooks.entregar_pendientes(db)
    return (
        f"entregados={res['entregados']} reintentos={res['reintentos']} fallidos={res['fallidos']}"
    )


def job_folios_huerfanos(db: Session) -> str:
    n = folios.liberar_reservas_huerfanas(db)
    return f"folios anulados={n}"


def job_rvd(db: Session) -> str:
    """RVD del dia que esta cerrando, para cada empresa que emitio boletas."""
    hoy = ahora_local().date()
    hechos = []
    for emp in db.scalars(select(Empresa).where(Empresa.activo.is_(True))):
        if not svc_rvd.rvd_pendiente_de_hoy(db, emp, hoy):
            continue
        try:
            sobre = svc_rvd.generar_rvd(db, emp.rut, hoy, emp.cliente_id, secuencia=1)
            hechos.append(f"{emp.rut}:{sobre.estado}")
        except Exception as exc:  # noqa: BLE001
            log.error("RVD de %s fallo: %s", emp.rut, exc)
            hechos.append(f"{emp.rut}:ERROR")
    return "sin boletas que resumir" if not hechos else " ".join(hechos)


def job_salud(db: Session) -> str:
    chequeos = salud.chequear(db)
    errores = [c for c in chequeos if c["nivel"] == "error"]
    avisos = [c for c in chequeos if c["nivel"] == "aviso"]
    for c in errores:
        log.error("salud: %s - %s", c["asunto"], c["detalle"])
    for c in avisos:
        log.warning("salud: %s - %s", c["asunto"], c["detalle"])
    return f"errores={len(errores)} avisos={len(avisos)}"


# --------------------------------------------------------------------- scheduler
@dataclass
class Job:
    nombre: str
    funcion: Callable[[Session], str]
    cada_segundos: int | None = None
    hora_diaria: str | None = None     # "HH:MM" en hora de Chile

    def vencido(self, ultima: datetime | None, ahora: datetime) -> bool:
        if self.cada_segundos is not None:
            if ultima is None:
                return True
            delta = (ahora - _aware(ultima)).total_seconds()
            return delta >= self.cada_segundos
        hh, mm = (int(x) for x in (self.hora_diaria or "00:00").split(":"))
        objetivo = datetime.combine(ahora.date(), time(hh, mm), tzinfo=ahora.tzinfo)
        if ahora < objetivo:
            return False
        return ultima is None or _aware(ultima) < objetivo


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo:
        return dt
    return dt.replace(tzinfo=UTC)


def jobs() -> list[Job]:
    return [
        Job("cola", job_cola, cada_segundos=settings.intervalo_cola),
        Job("estados", job_estados, cada_segundos=settings.intervalo_estados),
        Job("webhooks", job_webhooks, cada_segundos=settings.intervalo_webhooks),
        Job("folios_huerfanos", job_folios_huerfanos, cada_segundos=600),
        Job("rvd", job_rvd, hora_diaria=settings.rvd_hora),
        Job("salud", job_salud, hora_diaria="08:00"),
    ]


def ejecutar_vencidos(lista: list[Job] | None = None) -> dict[str, str]:
    """Ejecuta los jobs cuyo turno llego. Cada job corre en su propia transaccion."""
    resultados: dict[str, str] = {}
    ahora = ahora_local()
    for job in lista or jobs():
        try:
            with sesion() as db:
                fila = db.get(JobRun, job.nombre)
                if not job.vencido(fila.ultima_ejecucion if fila else None, ahora):
                    continue
                salida = job.funcion(db)
                if fila is None:
                    fila = JobRun(nombre=job.nombre)
                    db.add(fila)
                fila.ultima_ejecucion = datetime.now(UTC)
                fila.ultimo_resultado = salida[:2000]
            resultados[job.nombre] = salida
            if job.nombre not in {"cola", "webhooks"} or salida.count("=0") < 3:
                log.info("job %s: %s", job.nombre, salida)
        except Exception as exc:  # noqa: BLE001  - un job que falla no debe matar al worker
            log.exception("job %s fallo: %s", job.nombre, exc)
            resultados[job.nombre] = f"ERROR: {exc}"
    return resultados


class Worker:
    def __init__(self) -> None:
        self._parar = threading.Event()
        self._hilo: threading.Thread | None = None

    def bucle(self) -> None:
        paso = max(1, min(settings.intervalo_cola, 15))
        while not self._parar.is_set():
            ejecutar_vencidos()
            self._parar.wait(paso)

    def iniciar(self) -> Worker:
        self._hilo = threading.Thread(target=self.bucle, name="sii-worker", daemon=True)
        self._hilo.start()
        return self

    def detener(self, timeout: float = 5.0) -> None:
        self._parar.set()
        if self._hilo is not None:
            self._hilo.join(timeout=timeout)


def iniciar_en_hilo() -> Worker:
    """Usado por la API cuando SII_WORKER_EN_PROCESO=true (despliegue de un contenedor)."""
    return Worker().iniciar()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Worker del conector SII")
    parser.add_argument("--once", action="store_true", help="ejecuta los jobs vencidos y termina")
    parser.add_argument("--job", action="append", help="ejecuta solo estos jobs (por nombre)")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    crear_tablas()
    seleccion = [j for j in jobs() if not args.job or j.nombre in args.job]
    if args.job:
        # Ejecucion manual: se fuerza el job sin mirar su ultima ejecucion.
        for j in seleccion:
            j.cada_segundos, j.hora_diaria = 0, None

    if args.once:
        res = ejecutar_vencidos(seleccion)
        for nombre, salida in res.items():
            print(f"{nombre}: {salida}")
        return 0

    worker = Worker()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: worker.detener(0))
        except (ValueError, AttributeError):  # pragma: no cover - plataformas sin la senal
            pass
    log.info(
        "worker arriba | ambiente=%s envio=%s cola=%ss estados=%ss rvd=%s",
        settings.ambiente, settings.envio_habilitado, settings.intervalo_cola,
        settings.intervalo_estados, settings.rvd_hora,
    )
    worker.bucle()
    log.info("worker detenido")
    return 0


if __name__ == "__main__":
    sys.exit(main())
