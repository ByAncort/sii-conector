"""Acceso a base de datos (SQLAlchemy 2.0, sincrono).

Sincrono a proposito: todas las llamadas al SII son HTTP bloqueante (`requests`) y la firma es
CPU-bound. FastAPI ejecuta los endpoints `def` en su threadpool, asi que no se bloquea el event
loop y el codigo queda legible y depurable. Si algun dia hace falta async, el punto de cambio es
este modulo mas los endpoints, no las reglas de negocio.

SQLite (desarrollo): WAL + BEGIN IMMEDIATE para que la reserva de folios sea atomica entre hilos.
PostgreSQL (produccion): se usa SELECT ... FOR UPDATE SKIP LOCKED, ver services/folios.py.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from .config import settings
from .models import Base


def _crear_engine() -> Engine:
    url = settings.database_url
    if url.startswith("sqlite"):
        eng = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30},
            pool_pre_ping=True,
            future=True,
        )

        @event.listens_for(eng, "connect")
        def _pragmas(dbapi_con, _record):  # noqa: ANN001
            # Se desactiva el BEGIN implicito de pysqlite para poder emitir BEGIN IMMEDIATE
            # nosotros (receta oficial de SQLAlchemy para control transaccional en SQLite).
            dbapi_con.isolation_level = None
            cur = dbapi_con.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        @event.listens_for(eng, "begin")
        def _begin_immediate(con):  # noqa: ANN001
            # El driver sqlite3 abre las transacciones en modo DEFERRED: dos reservas de folio
            # simultaneas podrian leer el mismo folio disponible. IMMEDIATE toma el lock de
            # escritura al abrir la transaccion y serializa los escritores.
            con.exec_driver_sql("BEGIN IMMEDIATE")

        return eng
    return create_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=20, future=True)


engine = _crear_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def crear_tablas() -> None:
    """Crea el esquema si no existe.

    Suficiente para desarrollo y para un despliegue de una sola instancia. Para evolucionar el
    esquema en produccion use Alembic (ver ARQUITECTURA.md, seccion "Operacion").
    """
    Base.metadata.create_all(engine)


@contextmanager
def sesion() -> Iterator[Session]:
    """Sesion transaccional para servicios y worker: commit al salir, rollback ante excepcion."""
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def get_db() -> Iterator[Session]:
    """Dependencia de FastAPI: una sesion por request, sin commit implicito."""
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def soporta_skip_locked() -> bool:
    return engine.dialect.name in {"postgresql", "oracle"}
