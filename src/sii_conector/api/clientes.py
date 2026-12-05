"""Administracion de clientes (inquilinos) y la cuenta propia de cada cliente.

Dos niveles de acceso, a proposito separados:

  * `X-Admin-Key` (tu ERP, el operador del conector): da de alta clientes y emite sus claves.
    No puede emitir documentos.
  * `X-API-Key` (cada cliente): opera sus propias empresas y ve su propia cuenta. No puede
    crear clientes ni mirar otra cuenta.
"""
from __future__ import annotations

from fastapi import APIRouter, status

from ..models import Webhook
from ..schemas import (
    ClaveApiOut,
    ClienteIn,
    ClienteOut,
    ConsumoOut,
    LimitesIn,
    LimitesOut,
    WebhookIn,
    WebhookOut,
)
from ..services import clientes as svc
from ..services import limites as svc_limites
from .deps import AdminKey, ClienteActual, DbSession

admin = APIRouter(prefix="/v1/admin/clientes", tags=["admin"])
cuenta = APIRouter(prefix="/v1/mi-cuenta", tags=["cuenta"])


# --------------------------------------------------------------------- admin
@admin.post("", response_model=ClaveApiOut, status_code=status.HTTP_201_CREATED)
def crear_cliente(datos: ClienteIn, db: DbSession, _: AdminKey) -> ClaveApiOut:
    """Da de alta un cliente y devuelve su primera clave de API.

    **La clave se muestra una sola vez**: en la base queda solo su hash. Si se pierde, emita otra.
    """
    cliente, clave = svc.crear_cliente(db, datos.slug, datos.nombre)
    db.commit()
    return ClaveApiOut(prefijo=clave[: svc.LARGO_PREFIJO], nombre="erp", clave=clave)


@admin.get("", response_model=list[ClienteOut])
def listar_clientes(db: DbSession, _: AdminKey) -> list[ClienteOut]:
    from sqlalchemy import select

    from ..models import Cliente

    return [
        ClienteOut(**svc.resumen(db, c))
        for c in db.scalars(select(Cliente).order_by(Cliente.slug))
    ]


@admin.post("/{slug}/claves", response_model=ClaveApiOut, status_code=status.HTTP_201_CREATED)
def emitir_clave(slug: str, db: DbSession, _: AdminKey, nombre: str = "erp") -> ClaveApiOut:
    """Emite una clave adicional (para rotar sin cortar el servicio: conviven las dos)."""
    cliente = svc.obtener_cliente(db, slug)
    fila, clave = svc.emitir_clave(db, cliente, nombre)
    db.commit()
    return ClaveApiOut(prefijo=fila.prefijo, nombre=fila.nombre, clave=clave)


@admin.delete("/{slug}/claves/{prefijo}", response_model=ClaveApiOut)
def revocar_clave(slug: str, prefijo: str, db: DbSession, _: AdminKey) -> ClaveApiOut:
    cliente = svc.obtener_cliente(db, slug)
    fila = svc.revocar_clave(db, cliente, prefijo)
    db.commit()
    return ClaveApiOut(prefijo=fila.prefijo, nombre=fila.nombre)


@admin.put("/{slug}/limites", response_model=LimitesOut)
def fijar_limites(slug: str, datos: LimitesIn, db: DbSession, _: AdminKey) -> LimitesOut:
    """Define el plan del cliente: ritmo por minuto y cuotas del periodo. 0 = sin limite.

    Toma efecto en el siguiente request: la cubeta de ritmo se reajusta sin perder el saldo, y la
    cuota se compara contra el contador del mes en curso (no se reinicia al cambiar el plan).
    """
    cliente = svc.obtener_cliente(db, slug)
    svc.fijar_limites(db, cliente, datos.model_dump(exclude_none=True))
    db.commit()
    return LimitesOut(**svc.limites_de(cliente))


@admin.get("/{slug}/consumo", response_model=ConsumoOut)
def consumo_de_cliente(slug: str, db: DbSession, _: AdminKey) -> ConsumoOut:
    """Consumo del periodo de un cliente: lo que hay que mirar para facturarle o subirle el plan."""
    cliente = svc.obtener_cliente(db, slug)
    datos = svc_limites.resumen(db, cliente)
    db.commit()
    return ConsumoOut(**datos)


@admin.post("/{slug}/desactivar", response_model=ClienteOut)
def desactivar_cliente(slug: str, db: DbSession, _: AdminKey) -> ClienteOut:
    """Corta el acceso del cliente sin borrar nada: sus documentos deben conservarse 6 anos."""
    cliente = svc.obtener_cliente(db, slug)
    cliente.activo = False
    db.commit()
    return ClienteOut(**svc.resumen(db, cliente))


# --------------------------------------------------------------------- cuenta propia
@cuenta.get("", response_model=ClienteOut)
def mi_cuenta(db: DbSession, cliente: ClienteActual) -> ClienteOut:
    """Lo que el ERP puede saber de si mismo: sus empresas, su webhook y sus claves activas."""
    return ClienteOut(**svc.resumen(db, cliente))


@cuenta.get("/consumo", response_model=ConsumoOut)
def mi_consumo(db: DbSession, cliente: ClienteActual) -> ConsumoOut:
    """Lo gastado y lo disponible del periodo, para que el ERP no choque con sus limites.

    `ritmo` trae el saldo de cada cubeta; ese saldo es **de este proceso de API**: con varias
    replicas, el total disponible es mayor (ver ARQUITECTURA.md).
    """
    datos = svc_limites.resumen(db, cliente)
    db.commit()
    return ConsumoOut(**datos)


@cuenta.put("/webhook", response_model=WebhookOut)
def configurar_webhook(datos: WebhookIn, db: DbSession, cliente: ClienteActual) -> WebhookOut:
    """Define la URL a la que el conector avisa los cambios de estado.

    Devuelve el **secreto HMAC una sola vez**: con el se verifica la cabecera `X-SII-Firma`
    (`sha256=hmac_sha256(secreto, cuerpo_exacto)`). Reconfigurar el webhook genera otro secreto.
    """
    cliente, secreto = svc.configurar_webhook(db, cliente, datos.url, datos.eventos)
    db.commit()
    return WebhookOut(
        url=cliente.webhook_url,
        eventos=[e for e in cliente.webhook_eventos.split(",") if e],
        secreto=secreto,
    )


@cuenta.get("/webhook/entregas")
def entregas_webhook(db: DbSession, cliente: ClienteActual, limite: int = 50) -> list[dict]:
    """Ultimas entregas de webhook: para depurar por que el ERP no se enteró de algo."""
    from sqlalchemy import select

    filas = db.scalars(
        select(Webhook)
        .where(Webhook.cliente_id == cliente.id)
        .order_by(Webhook.created_at.desc())
        .limit(min(limite, 200))
    )
    return [
        {
            "id": f.id,
            "evento": f.evento,
            "estado": f.estado,
            "intentos": f.intentos,
            "respuesta": f.respuesta,
            "creado": f.created_at.isoformat() if f.created_at else None,
        }
        for f in filas
    ]
