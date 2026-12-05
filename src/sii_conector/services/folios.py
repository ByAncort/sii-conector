"""Administracion de folios y CAF.

Decisiones:
  * Al cargar un CAF se materializa un registro por folio. Cuesta espacio (una fila por folio)
    pero regala: reserva atomica con una sola sentencia, stock exacto, deteccion de huecos y
    cuadratura mensual contra el SII sin recalcular rangos.
  * La reserva es **atomica**: en PostgreSQL con `FOR UPDATE SKIP LOCKED`; en SQLite con
    `BEGIN IMMEDIATE` (ver db.py). Nunca se entrega el mismo folio dos veces.
  * Un folio reservado cuyo DTE falla NO se reutiliza: queda ANULADO y se informa en el RVD /
    libro. Reutilizar folios es una de las causas tipicas de rechazo del SII.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session

from sii_toolkit.ted import CAF

from ..db import soporta_skip_locked
from ..errors import ConfiguracionInvalida, SinFolios
from ..models import Caf, Empresa, EstadoFolio, Folio
from ..secretos import cargar_caf, cifrar

MAX_FOLIOS_MATERIALIZAR = 200_000


# --------------------------------------------------------------------- carga de CAF
def registrar_caf(session: Session, empresa: Empresa, xml_caf: bytes) -> Caf:
    """Valida un CAF del SII, lo guarda cifrado y materializa sus folios.

    Validaciones de arranque (vault: "Ambiente como parametro unico"):
      - el CAF pertenece a la empresa indicada;
      - el IDK corresponde al ambiente **de esa empresa** (100 certificacion / 300 produccion);
      - RSASK y RSAPK son el mismo par de llaves.
    """
    empresa_id, rut_empresa = empresa.id, empresa.rut
    try:
        caf = CAF.desde_bytes(xml_caf)
    except Exception as exc:  # noqa: BLE001
        raise ConfiguracionInvalida(f"El archivo no es un CAF (AUTORIZACION) valido: {exc}") from exc

    if caf.rut_emisor != rut_empresa:
        raise ConfiguracionInvalida(
            f"El CAF pertenece a {caf.rut_emisor} y la empresa es {rut_empresa}."
        )
    if caf.ambiente != empresa.ambiente:
        raise ConfiguracionInvalida(
            f"El CAF es de ambiente {caf.ambiente} (IDK={caf.idk}) y la empresa {rut_empresa} esta "
            f"en {empresa.ambiente}. Cargar un CAF de certificacion en produccion (o al reves) "
            f"produce documentos rechazados."
        )
    if not caf.verificar_par_llaves():
        raise ConfiguracionInvalida("El CAF tiene RSASK y RSAPK inconsistentes: no sirve para timbrar.")

    cantidad = caf.folio_hasta - caf.folio_desde + 1
    if cantidad > MAX_FOLIOS_MATERIALIZAR:
        raise ConfiguracionInvalida(
            f"El CAF trae {cantidad} folios; el limite configurado es {MAX_FOLIOS_MATERIALIZAR}. "
            "Pida rangos mas pequenos al SII (es ademas lo recomendable: los CAF vencen a los 6 meses)."
        )

    ya = session.scalar(
        select(Caf).where(
            Caf.empresa_id == empresa_id,
            Caf.tipo_dte == caf.tipo_dte,
            Caf.folio_desde == caf.folio_desde,
        )
    )
    if ya is not None:
        raise ConfiguracionInvalida(
            f"Ese CAF ya estaba cargado (tipo {caf.tipo_dte}, folios {caf.folio_desde}-{caf.folio_hasta})."
        )

    fila = Caf(
        cliente_id=empresa.cliente_id,
        empresa_id=empresa_id,
        tipo_dte=caf.tipo_dte,
        folio_desde=caf.folio_desde,
        folio_hasta=caf.folio_hasta,
        fecha_autorizacion=date.fromisoformat(caf.fecha_autorizacion),
        idk=caf.idk,
        ambiente=caf.ambiente,
        xml_cifrado=cifrar(xml_caf),
        activo=True,
    )
    session.add(fila)
    session.flush()

    session.execute(
        insert(Folio),
        [
            {
                "cliente_id": empresa.cliente_id,
                "empresa_id": empresa_id,
                "caf_id": fila.id,
                "tipo_dte": caf.tipo_dte,
                "folio": n,
                "estado": EstadoFolio.DISPONIBLE.value,
            }
            for n in range(caf.folio_desde, caf.folio_hasta + 1)
        ],
    )
    return fila


def caf_vencido(fecha_autorizacion: date, hoy: date | None = None, meses: int = 6) -> bool:
    """El SII no acepta folios de CAF con mas de 6 meses de antiguedad."""
    hoy = hoy or date.today()
    return fecha_autorizacion + timedelta(days=30 * meses) < hoy


# --------------------------------------------------------------------- reserva
def reservar_folio(session: Session, empresa_id: str, tipo_dte: int) -> tuple[Folio, Caf]:
    """Toma el folio disponible mas bajo de un CAF vigente. Atomico.

    Devuelve (folio, caf). El folio queda en estado `reservado`; `confirmar_folio` lo pasa a
    `emitido` cuando el DTE quedo firmado y persistido.
    """
    stmt = (
        select(Folio)
        .join(Caf, Caf.id == Folio.caf_id)
        .where(
            Folio.empresa_id == empresa_id,
            Folio.tipo_dte == tipo_dte,
            Folio.estado == EstadoFolio.DISPONIBLE.value,
            Caf.activo.is_(True),
        )
        .order_by(Folio.folio)
        .limit(1)
    )
    if soporta_skip_locked():
        stmt = stmt.with_for_update(skip_locked=True, of=Folio)

    folio = session.scalars(stmt).first()
    if folio is None:
        raise SinFolios(
            f"No hay folios disponibles para el tipo {tipo_dte}. Solicite un CAF al SII y carguelo "
            f"en POST /v1/empresas/{{rut}}/caf."
        )

    caf = session.get(Caf, folio.caf_id)
    if caf is None:  # pragma: no cover - integridad referencial
        raise ConfiguracionInvalida(f"El folio {folio.folio} apunta a un CAF inexistente.")
    if caf_vencido(caf.fecha_autorizacion):
        caf.activo = False
        session.flush()
        raise SinFolios(
            f"El CAF del tipo {tipo_dte} (folios {caf.folio_desde}-{caf.folio_hasta}) vencio el "
            f"{caf.fecha_autorizacion + timedelta(days=180):%Y-%m-%d}. Se desactivo; solicite un CAF nuevo."
        )

    folio.estado = EstadoFolio.RESERVADO.value
    folio.reservado_at = datetime.now(UTC)
    session.flush()
    return folio, caf


def confirmar_folio(session: Session, folio: Folio, dte_id: str) -> None:
    folio.estado = EstadoFolio.EMITIDO.value
    folio.dte_id = dte_id
    session.flush()


def anular_folio(session: Session, empresa_id: str, tipo_dte: int, numero: int, motivo: str = "") -> Folio:
    """Marca un folio como anulado (no se reutiliza; se informa en RVD/libro)."""
    folio = session.scalar(
        select(Folio).where(
            Folio.empresa_id == empresa_id, Folio.tipo_dte == tipo_dte, Folio.folio == numero
        )
    )
    if folio is None:
        raise SinFolios(f"El folio {numero} del tipo {tipo_dte} no pertenece a esta empresa.")
    folio.estado = EstadoFolio.ANULADO.value
    session.flush()
    return folio


def liberar_reservas_huerfanas(session: Session, minutos: int = 30) -> int:
    """Folios reservados sin DTE asociado por mas de N minutos (caida a mitad de la emision).

    Se marcan ANULADOS, no disponibles: el timbre pudo haberse generado y el folio no debe
    reutilizarse. Quedan visibles para la cuadratura.
    """
    limite = datetime.now(UTC) - timedelta(minutes=minutos)
    res = session.execute(
        update(Folio)
        .where(
            Folio.estado == EstadoFolio.RESERVADO.value,
            Folio.dte_id.is_(None),
            Folio.reservado_at < limite,
        )
        .values(estado=EstadoFolio.ANULADO.value)
    )
    return int(res.rowcount or 0)


# --------------------------------------------------------------------- consultas
def stock_por_tipo(session: Session, empresa_id: str) -> list[dict]:
    filas = session.execute(
        select(Folio.tipo_dte, Folio.estado, func.count())
        .where(Folio.empresa_id == empresa_id)
        .group_by(Folio.tipo_dte, Folio.estado)
    ).all()
    por_tipo: dict[int, dict] = {}
    for tipo, estado, n in filas:
        d = por_tipo.setdefault(
            tipo,
            {"tipo_dte": tipo, "disponibles": 0, "reservados": 0, "emitidos": 0, "anulados": 0},
        )
        d[{"disponible": "disponibles", "reservado": "reservados",
           "emitido": "emitidos", "anulado": "anulados"}[estado]] = n
    for tipo, d in por_tipo.items():
        d["proximo_folio"] = session.scalar(
            select(func.min(Folio.folio)).where(
                Folio.empresa_id == empresa_id,
                Folio.tipo_dte == tipo,
                Folio.estado == EstadoFolio.DISPONIBLE.value,
            )
        )
        d["ultimo_folio_autorizado"] = session.scalar(
            select(func.max(Folio.folio)).where(Folio.empresa_id == empresa_id, Folio.tipo_dte == tipo)
        )
    return [por_tipo[t] for t in sorted(por_tipo)]


def resumen_cafs(session: Session, empresa_id: str) -> list[dict]:
    out = []
    for caf in session.scalars(
        select(Caf).where(Caf.empresa_id == empresa_id).order_by(Caf.tipo_dte, Caf.folio_desde)
    ):
        disponibles = session.scalar(
            select(func.count()).where(Folio.caf_id == caf.id, Folio.estado == EstadoFolio.DISPONIBLE.value)
        )
        emitidos = session.scalar(
            select(func.count()).where(Folio.caf_id == caf.id, Folio.estado == EstadoFolio.EMITIDO.value)
        )
        out.append(
            {
                "id": caf.id,
                "tipo_dte": caf.tipo_dte,
                "folio_desde": caf.folio_desde,
                "folio_hasta": caf.folio_hasta,
                "fecha_autorizacion": caf.fecha_autorizacion,
                "ambiente": caf.ambiente,
                "activo": caf.activo,
                "folios_disponibles": disponibles or 0,
                "folios_emitidos": emitidos or 0,
                "vencido": caf_vencido(caf.fecha_autorizacion),
            }
        )
    return out


def cargar_caf_de_fila(session: Session, fila: Caf) -> CAF:
    """Descifra el CAF de una fila ya cargada (la que entrego `reservar_folio`)."""
    return cargar_caf(fila.id, fila.xml_cifrado)


def caf_para_tipo(session: Session, empresa_id: str, tipo_dte: int) -> CAF:
    """Devuelve el objeto CAF (descifrado) que cubre los folios vigentes de un tipo."""
    fila = session.scalar(
        select(Caf)
        .where(Caf.empresa_id == empresa_id, Caf.tipo_dte == tipo_dte, Caf.activo.is_(True))
        .order_by(Caf.folio_desde)
    )
    if fila is None:
        raise SinFolios(f"No hay CAF cargado para el tipo {tipo_dte}.")
    return cargar_caf(fila.id, fila.xml_cifrado)
