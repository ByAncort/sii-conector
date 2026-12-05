"""Limites por cliente: ritmo (requests por minuto) y cuotas (volumen del periodo).

Son dos problemas distintos y se resuelven distinto, a proposito:

**Ritmo** — proteger el servicio. Cubeta de tokens **en memoria del proceso**: cuesta cero I/O y
se puede evaluar en cada request. Cada cliente tiene su cubeta; su capacidad es el limite por
minuto (permite una rafaga de un minuto) y se rellena de forma continua.

    Limitacion honesta: el estado vive en el proceso. Con N replicas de la API el limite efectivo
    es N veces el configurado, y un reinicio rellena las cubetas. Para un tope global exacto, el
    lugar correcto es el ingress/API gateway (o Redis) delante del conector; aqui el objetivo es
    que ningun cliente pueda saturar la instancia, no cobrar por request.

**Cuota** — cuanto puede emitir un cliente en el mes. Contador **en la base de datos**,
incrementado en la MISMA transaccion que crea el documento: si la emision falla, el contador se
deshace con ella. Es exacto, sobrevive reinicios y no depende de cuantas replicas haya. Por eso la
cuota se verifica en el servicio de emision y no solo en la puerta HTTP: no hay forma de saltarla.

0 significa *sin limite* (clientes internos o de confianza).
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import settings
from ..errors import CuotaExcedida, LimiteDeTasa
from ..models import Cliente, Consumo, Empresa
from ..tiempo import periodo_actual

log = logging.getLogger(__name__)

CLASE_API = "api"
CLASE_EMISION = "emision"

# Se evitan cubetas eternas de clientes que ya no llaman.
_MAX_CUBETAS = 10_000
_TTL_CUBETA = 3600.0


# --------------------------------------------------------------------- ritmo
@dataclass
class Cubeta:
    """Token bucket: `capacidad` tokens que se rellenan a `tasa` por segundo."""

    capacidad: float
    tasa: float
    tokens: float = field(default=0.0)
    ultimo: float = field(default_factory=time.monotonic)

    def consumir(self, n: float = 1.0, ahora: float | None = None) -> tuple[bool, float, float]:
        """Intenta tomar `n` tokens. Devuelve (permitido, espera_segundos, tokens_restantes)."""
        ahora = time.monotonic() if ahora is None else ahora
        self.tokens = min(self.capacidad, self.tokens + (ahora - self.ultimo) * self.tasa)
        self.ultimo = ahora
        if self.tokens >= n:
            self.tokens -= n
            return True, 0.0, self.tokens
        falta = n - self.tokens
        return False, falta / self.tasa if self.tasa else float("inf"), self.tokens


class Regulador:
    """Registro de cubetas por (cliente, clase). Seguro entre hilos."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cubetas: dict[tuple[str, str], Cubeta] = {}
        # Rechazos por ritmo: se cuentan en memoria a proposito. Escribirlos en la BD seria un
        # INSERT por request rechazado, justo cuando el cliente esta inundando el servicio.
        self._rechazos: dict[tuple[str, str], int] = {}

    def _cubeta(self, cliente_id: str, clase: str, limite_minuto: int) -> Cubeta:
        clave = (cliente_id, clase)
        with self._lock:
            cubeta = self._cubetas.get(clave)
            capacidad = float(limite_minuto)
            if cubeta is None:
                # Arranca llena: un cliente nuevo no deberia encontrarse limitado de inmediato.
                cubeta = Cubeta(capacidad=capacidad, tasa=capacidad / 60.0, tokens=capacidad)
                if len(self._cubetas) >= _MAX_CUBETAS:
                    self._purgar()
                self._cubetas[clave] = cubeta
            elif cubeta.capacidad != capacidad:
                # El plan cambio en caliente. Al SUBIRLO se acredita la diferencia: si el operador
                # amplia el plan de un cliente que esta siendo rechazado, el alivio es inmediato y
                # no hay que esperar a que la cubeta se rellene.
                anterior = cubeta.capacidad
                cubeta.capacidad = capacidad
                cubeta.tasa = capacidad / 60.0
                if capacidad > anterior:
                    cubeta.tokens = min(capacidad, cubeta.tokens + (capacidad - anterior))
                else:
                    cubeta.tokens = min(cubeta.tokens, capacidad)
            return cubeta

    def _purgar(self) -> None:
        limite = time.monotonic() - _TTL_CUBETA
        viejas = [k for k, c in self._cubetas.items() if c.ultimo < limite]
        for k in viejas:
            del self._cubetas[k]
        log.info("regulador: purgadas %s cubetas inactivas", len(viejas))

    def consumir(self, cliente: Cliente, clase: str, limite_minuto: int) -> tuple[float, float]:
        """Cobra un token. Levanta LimiteDeTasa si no hay. Devuelve (restantes, capacidad)."""
        if not settings.limites_habilitados or limite_minuto <= 0:
            return (float("inf"), float("inf"))
        cubeta = self._cubeta(cliente.id, clase, limite_minuto)
        with self._lock:
            ok, espera, restantes = cubeta.consumir()
        if not ok:
            with self._lock:
                self._rechazos[(cliente.id, clase)] = self._rechazos.get((cliente.id, clase), 0) + 1
            raise LimiteDeTasa(
                f"Limite de {limite_minuto} request/min ({clase}) alcanzado. "
                f"Reintente en {espera:.0f}s.",
                espera=espera,
                detalle={"clase": clase, "limite_minuto": limite_minuto},
            )
        return restantes, cubeta.capacidad

    def estado(self, cliente: Cliente, clase: str, limite_minuto: int) -> dict:
        """Saldo actual sin cobrar nada (para GET /v1/mi-cuenta/consumo)."""
        if not settings.limites_habilitados or limite_minuto <= 0:
            return {"clase": clase, "limite_minuto": 0, "disponibles": None,
                "rechazados_en_este_proceso": 0}
        cubeta = self._cubeta(cliente.id, clase, limite_minuto)
        with self._lock:
            ahora = time.monotonic()
            disponibles = min(cubeta.capacidad, cubeta.tokens + (ahora - cubeta.ultimo) * cubeta.tasa)
        return {
            "clase": clase,
            "limite_minuto": limite_minuto,
            "disponibles": int(disponibles),
            "rechazados_en_este_proceso": self._rechazos.get((cliente.id, clase), 0),
        }

    def reiniciar(self) -> None:
        """Solo para pruebas."""
        with self._lock:
            self._cubetas.clear()
            self._rechazos.clear()


regulador = Regulador()


def limite_api(cliente: Cliente) -> int:
    return cliente.limite_api_minuto or settings.limite_api_minuto


def limite_emision(cliente: Cliente) -> int:
    return cliente.limite_emision_minuto or settings.limite_emision_minuto


def cobrar_api(cliente: Cliente) -> tuple[float, float]:
    return regulador.consumir(cliente, CLASE_API, limite_api(cliente))


def cobrar_emision(cliente: Cliente) -> tuple[float, float]:
    return regulador.consumir(cliente, CLASE_EMISION, limite_emision(cliente))


# --------------------------------------------------------------------- cuotas
def cuota_documentos(cliente: Cliente) -> int:
    return cliente.cuota_documentos_mes or settings.cuota_documentos_mes


def cuota_empresas(cliente: Cliente) -> int:
    return cliente.cuota_empresas or settings.cuota_empresas


def consumo(session: Session, cliente_id: str, periodo: str | None = None) -> Consumo:
    """Registro de consumo del periodo, creandolo si es el primero del mes."""
    periodo = periodo or periodo_actual()
    fila = session.scalar(
        select(Consumo).where(Consumo.cliente_id == cliente_id, Consumo.periodo == periodo)
    )
    if fila is not None:
        return fila
    fila = Consumo(cliente_id=cliente_id, periodo=periodo)
    session.add(fila)
    try:
        session.flush()
    except IntegrityError:
        # Otra transaccion creo el periodo primero: se reusa el suyo.
        session.rollback()
        fila = session.scalar(
            select(Consumo).where(Consumo.cliente_id == cliente_id, Consumo.periodo == periodo)
        )
        if fila is None:  # pragma: no cover
            raise
    return fila


def verificar_y_cobrar_documento(session: Session, cliente_id: str) -> Consumo:
    """Cobra un documento de la cuota del mes. Levanta CuotaExcedida si ya no queda.

    Se llama DENTRO de la transaccion de emision, antes de reservar el folio: si el cliente no
    tiene cuota, no se le consume un folio (que es un recurso que el SII no devuelve).
    """
    cliente = session.get(Cliente, cliente_id)
    if cliente is None:  # pragma: no cover - lo garantiza la autenticacion
        raise CuotaExcedida("El cliente no existe")
    fila = consumo(session, cliente_id)
    tope = cuota_documentos(cliente)
    if settings.limites_habilitados and tope and fila.documentos >= tope:
        log.warning("cuota agotada: cliente=%s periodo=%s %s/%s", cliente.slug, fila.periodo,
                    fila.documentos, tope)
        raise CuotaExcedida(
            f"Cuota mensual agotada: {fila.documentos} de {tope} documentos en {fila.periodo}. "
            "Se renueva el primer dia del mes (hora de Chile).",
            detalle={"periodo": fila.periodo, "emitidos": fila.documentos, "cuota": tope},
        )
    fila.documentos += 1
    session.flush()
    return fila


def contar_sobre(session: Session, cliente_id: str) -> None:
    """Los sobres no consumen cuota (son agrupacion, no emision); se cuentan para el informe."""
    fila = consumo(session, cliente_id)
    fila.sobres += 1
    session.flush()


def contar_rechazo_sii(session: Session, cliente_id: str, cuantos: int = 1) -> None:
    """Documentos que el SII rechazo: visibles en el consumo, no descuentan cuota de nuevo."""
    fila = consumo(session, cliente_id)
    fila.documentos_rechazados += cuantos
    session.flush()


def verificar_cuota_empresas(session: Session, cliente: Cliente) -> None:
    tope = cuota_empresas(cliente)
    if not settings.limites_habilitados or not tope:
        return
    actuales = session.scalar(
        select(func.count()).select_from(Empresa).where(Empresa.cliente_id == cliente.id)
    )
    if (actuales or 0) >= tope:
        raise CuotaExcedida(
            f"El plan permite {tope} empresa(s) y ya hay {actuales}.",
            detalle={"empresas": actuales, "cuota": tope},
        )


# --------------------------------------------------------------------- informe
def resumen(session: Session, cliente: Cliente) -> dict:
    """Lo que el ERP necesita para no chocar con sus limites."""
    fila = consumo(session, cliente.id)
    tope_doc = cuota_documentos(cliente)
    empresas = session.scalar(
        select(func.count()).select_from(Empresa).where(Empresa.cliente_id == cliente.id)
    )
    tope_emp = cuota_empresas(cliente)
    return {
        "periodo": fila.periodo,
        "documentos_emitidos": fila.documentos,
        "cuota_documentos_mes": tope_doc,
        "documentos_disponibles": max(tope_doc - fila.documentos, 0) if tope_doc else None,
        "documentos_rechazados_por_sii": fila.documentos_rechazados,
        "sobres_enviados": fila.sobres,
        "empresas": empresas or 0,
        "cuota_empresas": tope_emp,
        "ritmo": [
            regulador.estado(cliente, CLASE_API, limite_api(cliente)),
            regulador.estado(cliente, CLASE_EMISION, limite_emision(cliente)),
        ],
    }


def porcentaje_consumido(session: Session, cliente: Cliente) -> int | None:
    tope = cuota_documentos(cliente)
    if not tope:
        return None
    fila = consumo(session, cliente.id)
    return int(fila.documentos * 100 / tope)
