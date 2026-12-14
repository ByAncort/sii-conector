"""Aplicacion FastAPI del conector.

    uvicorn sii_conector.main:app --reload          # API
    python -m sii_conector.worker                   # cola + jobs (proceso aparte)

La API es la parte sincrona (emitir, consultar, imprimir); el worker es la asincrona (enviar al
SII, seguir estados, RVD). Comparten base de datos y codigo: ver ARQUITECTURA.md.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .api import clientes, compras, consultas, dte, empresas, envios, salud
from .config import settings
from .db import crear_tablas
from .errors import ErrorConector, LimiteDeTasa

log = logging.getLogger("sii_conector")

DESCRIPCION = """
Puente entre un sistema de negocio (ERP/POS) y el **Servicio de Impuestos Internos** de Chile.

* `POST /v1/dte` emite un documento: reserva folio, timbra (TED), firma (XMLDSig), valida contra
  los XSD oficiales y lo deja en la cola. Responde en milisegundos con el XML y el timbre.
* El envio al SII es **asincrono** (worker): agrupa en sobres, sube por `DTEUpload` o por la API
  REST de boletas, sigue el `TRACKID` con `QueryEstUp` y actualiza el estado de cada documento.
* `SII_ENVIO_HABILITADO=false` arma y valida todo sin contactar al SII: asi se desarrolla y se
  corre CI sin credenciales.

**Multi-cliente.** Cada cliente del ERP es un inquilino con sus empresas, certificados, CAF y
folios. La cabecera `X-API-Key` identifica al cliente y **todas** las consultas filtran por el:
no existe parametro para nombrar otra cuenta, y un recurso ajeno responde 404. El conector avisa
los cambios de estado por webhook firmado con HMAC (`PUT /v1/mi-cuenta/webhook`).

**Limites por cliente.** Ritmo (requests/minuto, con `X-RateLimit-*` y `Retry-After` en el 429) y
cuota de volumen del mes. `GET /v1/mi-cuenta/consumo` muestra lo gastado y lo disponible; un 429
con `error: cuota_excedida` significa que el plan se agoto, no que haya que reintentar.
"""


def configurar_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ANN201
    configurar_logging()
    crear_tablas()
    problemas = settings.validar_arranque()
    for p in problemas:
        log.error("configuracion: %s", p)
    if problemas and settings.es_produccion:
        raise RuntimeError("Configuracion invalida para produccion: " + "; ".join(problemas))
    if not settings.secret_key:
        log.warning(
            "SII_SECRET_KEY no definida: se usa una llave de DESARROLLO. "
            "Los CAF y las claves de certificado quedan cifrados con una llave publica y conocida."
        )
    log.info(
        "conector %s arriba | ambiente=%s (permitidos: %s) envio_habilitado=%s bd=%s",
        __version__, settings.ambiente, ",".join(sorted(settings.ambientes_permitidos)),
        settings.envio_habilitado, settings.database_url.split("://")[0],
    )
    if not settings.admin_key:
        log.warning(
            "SII_ADMIN_KEY no definida: los endpoints /v1/admin estan ABIERTOS. "
            "Solo para desarrollo."
        )

    hilo = None
    if settings.worker_en_proceso:
        from .worker import iniciar_en_hilo

        hilo = iniciar_en_hilo()
        log.info("worker embebido iniciado en el mismo proceso (SII_WORKER_EN_PROCESO=true)")
    try:
        yield
    finally:
        if hilo is not None:
            hilo.detener()
            log.info("worker embebido detenido")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Conector SII (Chile)",
        version=__version__,
        description=DESCRIPCION,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "admin", "description": "Alta de clientes y claves de API (X-Admin-Key)"},
            {"name": "cuenta", "description": "La cuenta del propio cliente y su webhook"},
            {"name": "dte", "description": "Emision y consulta de documentos"},
            {"name": "empresas", "description": "Emisores, certificados y CAF"},
            {"name": "envios", "description": "Cola de envio y estados del SII"},
            {"name": "consultas", "description": "Consultas al SII y RVD"},
            {"name": "salud", "description": "Estado del servicio y alertas"},
        ],
    )

    @app.exception_handler(ErrorConector)
    async def _error_dominio(request: Request, exc: ErrorConector) -> JSONResponse:
        if exc.http >= 500:
            log.error("%s en %s: %s", exc.codigo, request.url.path, exc.mensaje)
        else:
            log.info("%s en %s: %s", exc.codigo, request.url.path, exc.mensaje)
        cabeceras = {"Retry-After": str(exc.espera)} if isinstance(exc, LimiteDeTasa) else None
        return JSONResponse(status_code=exc.http, content=exc.as_dict(), headers=cabeceras)

    app.include_router(clientes.admin)
    app.include_router(clientes.cuenta)
    for modulo in (empresas, dte, envios, consultas, compras, salud):
        app.include_router(modulo.router)
    app.include_router(compras.router_ventas)

    return app


app = create_app()
