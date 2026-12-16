"""Cola de envio: agrupa DTE encolados en sobres, los valida y los sube al SII.

Por que una cola y no enviar dentro del request HTTP:
  * El SII se cae (503), tarda, o responde con el token expirado. El ERP no puede quedar esperando.
  * Un sobre admite hasta 2.000 DTE (500 boletas): agrupar baja el numero de uploads y de tokens.
  * El reintento con backoff y el estado por documento necesitan persistencia, no memoria.

Regla de oro: los bytes que se suben se guardan tal cual (envio.xml) junto a su sha256. Si el SII
responde STATUS 99 (envio repetido) sabemos que ese mismo sobre ya habia entrado, por hash.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from lxml import etree
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from sii_toolkit import envio as envio_sii
from sii_toolkit.dte import construir_envio_boleta, construir_envio_dte, serializar
from sii_toolkit.validar import chequeos_previos, validar

from ..config import settings
from ..errors import ErrorConector, ErrorSii, ErrorValidacionSii, NoEncontrado, SolicitudInvalida
from ..models import (
    Canal,
    Dte,
    Empresa,
    Envio,
    EstadoDte,
    EstadoEnvio,
    Evento,
    EventoSii,
    nuevo_id,
)
from ..secretos import certificado_de
from . import limites, webhooks
from .emision import caratula, sha256_hex
from .tokens import ambiente_de, invalidar, obtener_token

log = logging.getLogger(__name__)


# --------------------------------------------------------------------- helpers
def _backoff(intentos: int) -> datetime:
    """Espera exponencial con techo de 30 minutos: 30s, 1m, 2m, 4m, ... 30m."""
    segundos = min(30 * (2 ** max(intentos - 1, 0)), 1800)
    return datetime.now(UTC) + timedelta(seconds=segundos)


def _registrar(session: Session, *, envio_id: str | None = None, dte_id: str | None = None,
               cliente_id: str | None = None, fuente: str, estado: str | None, glosa: str | None,
               detalle: dict | None = None) -> None:
    session.add(
        EventoSii(cliente_id=cliente_id, envio_id=envio_id, dte_id=dte_id, fuente=fuente,
                  estado=estado, glosa=(glosa or "")[:4000], detalle=detalle)
    )


# --------------------------------------------------------------------- documentos sin enviar
MOTIVO_SIMULADO = (
    "No enviado al SII: el conector tiene el envío deshabilitado (SII_ENVIO_HABILITADO=false). "
    "Se enviará cuando se habilite."
)


def motivo_no_enviado(sobre: Envio | None) -> str | None:
    """Por qué los documentos de un sobre siguen sin llegar al SII, dicho para quien usa el ERP.

    None mientras no haya nada que contar: un sobre recién armado o uno que ya tiene TRACKID.
    """
    if sobre is None or sobre.track_id:
        return None
    if sobre.estado == EstadoEnvio.SIMULADO.value:
        return MOTIVO_SIMULADO
    if sobre.estado == EstadoEnvio.ERROR.value:
        return (
            f"No se pudo enviar al SII tras {sobre.intentos} intentos: {sobre.glosa_sii}. "
            "Revise la configuración de la empresa (certificado, resolución, ambiente) y reintente el envío."
        )
    if sobre.estado == EstadoEnvio.PENDIENTE.value and sobre.intentos > 0 and sobre.glosa_sii:
        return f"No se pudo enviar al SII: {sobre.glosa_sii}. Se reintentará automáticamente."
    return None


def anotar(session: Session, documentos: list[Dte], motivo: str,
           track_id: str | None = None) -> None:
    """Deja el motivo en cada documento y le avisa al ERP, solo de los que no lo tenían ya.

    Antes el motivo quedaba únicamente en el sobre: el documento seguía ENCOLADO sin glosa y el ERP
    lo mostraba "en cola" para siempre, sin un error ni un aviso. Se avisa una vez por situación
    (simulado, reintentando, agotado, sobre que no se arma) y no en cada ciclo de la cola.
    """
    nuevos = [d for d in documentos if d.glosa_sii != motivo]
    for d in nuevos:
        d.glosa_sii = motivo
    session.flush()
    if nuevos:
        webhooks.avisar_documentos(session, nuevos, Evento.ENVIO_ERROR.value, track_id)


def _anotar_sobre(session: Session, sobre: Envio) -> None:
    motivo = motivo_no_enviado(sobre)
    if motivo:
        anotar(session, list(session.scalars(select(Dte).where(Dte.envio_id == sobre.id))), motivo)


# --------------------------------------------------------------------- armado del sobre
def armar_sobre(session: Session, emp: Empresa, canal: str, documentos: list[Dte]) -> Envio:
    """Construye y firma el sobre (EnvioDTE / EnvioBOLETA) con los DTE ya firmados.

    Los `<DTE>` se re-parsean desde los bytes guardados: nunca se regeneran. El toolkit
    firma cada `<DTE>` como documento independiente (sin `xmlns:xsi`), que es como se valida al
    extraerlo del sobre.
    """
    if not documentos:
        raise ValueError("No hay documentos para armar el sobre")

    cert = certificado_de(emp)
    elementos = [etree.fromstring(d.xml) for d in documentos]
    es_boleta = canal == Canal.BOLETA.value
    constructor = construir_envio_boleta if es_boleta else construir_envio_dte
    raiz = constructor(elementos, caratula(emp), cert)
    xml = serializar(raiz)

    problemas = chequeos_previos(xml)
    if problemas:
        raise ErrorValidacionSii("El sobre no cumple las reglas de formato del SII", problemas)
    ok, errores = validar(xml, str(settings.xsd_dir))
    if not ok:
        raise ErrorValidacionSii(
            f"El sobre no valida contra el XSD ({'EnvioBOLETA_v11' if es_boleta else 'EnvioDTE_v10'})",
            errores[:10],
        )

    sobre = Envio(
        id=nuevo_id(),
        cliente_id=emp.cliente_id,
        empresa_id=emp.id,
        canal=canal,
        tipo_sobre="EnvioBOLETA" if es_boleta else "EnvioDTE",
        nro_documentos=len(documentos),
        xml=xml,
        hash=sha256_hex(xml),
        estado=EstadoEnvio.PENDIENTE.value,
    )
    session.add(sobre)
    session.flush()
    for d in documentos:
        d.envio_id = sobre.id
    session.flush()
    limites.contar_sobre(session, emp.cliente_id)
    return sobre


# --------------------------------------------------------------------- despacho
def despachar(session: Session, sobre: Envio) -> Envio:
    """Sube un sobre al SII. Idempotente por hash; reintenta con backoff ante fallas."""
    emp = session.get(Empresa, sobre.empresa_id)
    if emp is None:  # pragma: no cover
        raise NoEncontrado(f"El envio {sobre.id} apunta a una empresa inexistente")

    if not settings.envio_habilitado:
        sobre.estado = EstadoEnvio.SIMULADO.value
        sobre.glosa_sii = "SII_ENVIO_HABILITADO=false: sobre armado y validado, no enviado."
        _registrar(session, envio_id=sobre.id, cliente_id=sobre.cliente_id, fuente="upload", estado="SIMULADO",
                   glosa=sobre.glosa_sii, detalle={"hash": sobre.hash, "bytes": len(sobre.xml)})
        session.flush()
        _anotar_sobre(session, sobre)
        log.info("sobre %s simulado (%s documentos, %s bytes)", sobre.id, sobre.nro_documentos, len(sobre.xml))
        return sobre

    sobre.intentos += 1
    amb = ambiente_de(emp)
    try:
        token = obtener_token(session, emp, sobre.canal)
        if sobre.canal == Canal.BOLETA.value:
            res = envio_sii.enviar_boletas(
                amb, token, sobre.xml, rut_envia=emp.rut_envia, rut_emisor=emp.rut,
                nombre_archivo=f"{sobre.id}.xml", timeout=settings.timeout_sii,
            )
            track_id = str(res.get("trackid") or res.get("trackId") or "") or None
            estado_sii = str(res.get("estado") or "")
            glosa = str(res.get("descripcion") or res.get("glosa") or "")
            detalle = {k: v for k, v in res.items() if k != "_headers"}
            ok = bool(track_id)
        else:
            res = envio_sii.enviar_dte(
                amb, token, sobre.xml, rut_envia=emp.rut_envia, rut_emisor=emp.rut,
                nombre_archivo=f"{sobre.id}.xml", timeout=settings.timeout_sii,
            )
            track_id, estado_sii, glosa = res.track_id, res.status, res.glosa
            detalle = {"status": res.status, "glosa": res.glosa, "errores": res.detalle,
                       "timestamp": res.timestamp}
            ok = res.ok
            if res.status == "5":          # token invalido o expirado
                invalidar(session, emp, sobre.canal)
            if res.status == "99":         # envio repetido: el SII ya lo tenia
                ok = True
    except Exception as exc:  # noqa: BLE001
        # Un error del conector (token, certificado) ocurre antes de subir nada; cualquier otro pudo
        # cortar la subida a medias.
        return _fallar(session, sobre, f"{type(exc).__name__}: {exc}",
                       incierto=not isinstance(exc, ErrorConector))

    sobre.estado_sii = estado_sii
    sobre.glosa_sii = glosa
    sobre.respuestas = {**(sobre.respuestas or {}), f"upload_{sobre.intentos}": detalle}
    _registrar(session, envio_id=sobre.id, cliente_id=sobre.cliente_id, fuente="upload",
               estado=estado_sii, glosa=glosa, detalle=detalle)

    if not ok:
        return _fallar(session, sobre, f"El SII rechazo el upload: STATUS={estado_sii} {glosa}")

    sobre.track_id = track_id
    sobre.estado = EstadoEnvio.ENVIADO.value
    sobre.proximo_intento = datetime.now(UTC) + timedelta(seconds=settings.intervalo_estados)
    documentos = list(session.scalars(select(Dte).where(Dte.envio_id == sobre.id)))
    for d in documentos:
        d.estado = EstadoDte.ENVIADO.value
        # Lo que explicaba por qué no salía (simulado, reintento, sobre inválido) ya no aplica.
        d.glosa_sii = None
    session.flush()
    webhooks.avisar_documentos(session, documentos, Evento.DTE_ENVIADO.value, track_id)
    log.info("sobre %s enviado, TRACKID=%s", sobre.id, track_id)
    return sobre


def _fallar(session: Session, sobre: Envio, motivo: str, incierto: bool = False) -> Envio:
    agotado = sobre.intentos >= settings.reintentos_max
    sobre.estado = EstadoEnvio.ERROR.value if agotado else EstadoEnvio.PENDIENTE.value
    sobre.glosa_sii = motivo
    sobre.proximo_intento = None if agotado else _backoff(sobre.intentos)
    _registrar(session, envio_id=sobre.id, cliente_id=sobre.cliente_id, fuente="upload",
               estado=sobre.estado, glosa=motivo,
               detalle={"intento": sobre.intentos, "agotado": agotado, "incierto": incierto})
    session.flush()
    _anotar_sobre(session, sobre)
    log.warning("sobre %s intento %s fallo: %s", sobre.id, sobre.intentos, motivo)
    if agotado:
        log.error("sobre %s agoto los reintentos: requiere intervencion manual", sobre.id)
        webhooks.encolar(
            session,
            sobre.cliente_id,
            Evento.ENVIO_ERROR.value,
            {
                "evento": Evento.ENVIO_ERROR.value,
                "envio_id": sobre.id,
                "tipo_sobre": sobre.tipo_sobre,
                "nro_documentos": sobre.nro_documentos,
                "intentos": sobre.intentos,
                "motivo": motivo[:500],
            },
        )
    return sobre


# --------------------------------------------------------------------- cola
def procesar_cola(session: Session, cliente_id: str | None = None) -> dict:
    """Arma y despacha los sobres pendientes. Es el job principal del worker.

    1. Reintenta los sobres PENDIENTE cuyo `proximo_intento` ya vencio.
    2. Agrupa los DTE ENCOLADO por (empresa, canal) y arma sobres nuevos.

    **Equidad entre clientes**: por ciclo se arman como maximo `SII_SOBRES_POR_CICLO` sobres por
    cada (empresa, canal), y los grupos se atienden empezando por el documento mas antiguo. Sin
    ese tope, un cliente con 10.000 boletas monopolizaria el worker y los demas verian sus
    facturas detenidas. Lo que no alcanza en este ciclo entra en el siguiente, segundos despues.

    `cliente_id` limita el proceso a un cliente (lo usa su endpoint manual).
    """
    resultado: dict = {"sobres_creados": 0, "documentos_encolados": 0, "enviados": 0,
                       "errores": [], "envios": []}
    ahora = datetime.now(UTC)

    # --- 1. reintentos pendientes. Si el envio acaba de habilitarse, tambien se despachan los
    #        sobres que quedaron SIMULADO: asi se drena lo armado durante el desarrollo.
    estados_reintentables = [EstadoEnvio.PENDIENTE.value]
    if settings.envio_habilitado:
        estados_reintentables.append(EstadoEnvio.SIMULADO.value)
    q = select(Envio).where(Envio.estado.in_(estados_reintentables), Envio.track_id.is_(None))
    if cliente_id:
        q = q.where(Envio.cliente_id == cliente_id)
    # Bloqueados hasta el commit: nadie puede anular un documento mientras su sobre se sube.
    for sobre in list(session.scalars(q.with_for_update(skip_locked=True))):
        if sobre.proximo_intento and sobre.proximo_intento.replace(tzinfo=UTC) > ahora:
            continue
        despachar(session, sobre)
        resultado["envios"].append(sobre)
        if sobre.estado == EstadoEnvio.ENVIADO.value:
            resultado["enviados"] += 1

    # --- 2. documentos recien encolados, por (empresa, canal) y por antiguedad
    grupos_q = (
        select(Dte.empresa_id, Dte.canal, func.count(), func.min(Dte.created_at))
        .where(Dte.estado == EstadoDte.ENCOLADO.value, Dte.envio_id.is_(None))
        .group_by(Dte.empresa_id, Dte.canal)
        .order_by(func.min(Dte.created_at))
    )
    if cliente_id:
        grupos_q = grupos_q.where(Dte.cliente_id == cliente_id)

    for empresa_id, canal, cuantos, _desde in session.execute(grupos_q).all():
        emp = session.get(Empresa, empresa_id)
        if emp is None:
            continue
        tope = settings.max_boletas_por_sobre if canal == Canal.BOLETA.value else settings.max_dte_por_sobre
        resultado["documentos_encolados"] += cuantos
        for _ in range(settings.sobres_por_ciclo):
            documentos = list(
                session.scalars(
                    select(Dte)
                    .where(
                        Dte.empresa_id == empresa_id,
                        Dte.canal == canal,
                        Dte.estado == EstadoDte.ENCOLADO.value,
                        Dte.envio_id.is_(None),
                    )
                    # En el orden en que se emitieron: el SII revisa cada set de pruebas en el orden de sus casos.
                    .order_by(Dte.created_at, Dte.tipo_dte, Dte.folio)
                    .limit(tope)
                    .with_for_update(skip_locked=True)
                )
            )
            if not documentos:
                break
            try:
                sobre = armar_sobre(session, emp, canal, documentos)
            except SQLAlchemyError:
                raise
            except ErrorValidacionSii as exc:
                # Un sobre que no valida no se envia: se marca el lote para revision manual.
                msg = f"empresa {emp.rut} canal {canal}: {exc.mensaje} {exc.detalle}"
                resultado["errores"].append(msg)
                log.error("no se pudo armar el sobre: %s", msg)
                anotar(session, documentos, f"Sobre invalido: {exc.mensaje}")
                break
            except Exception as exc:  # noqa: BLE001
                # Cualquier otra falla al armar (un certificado que no carga, por ejemplo) se queda en
                # esta empresa. Antes subía hasta el job y deshacía el ciclo completo de la cola, el de
                # todos los clientes, sin dejar rastro en ningún documento. Ocurre antes de persistir
                # nada (las fallas de la BD se relanzan arriba), así que la sesión sigue utilizable.
                msg = f"empresa {emp.rut} canal {canal}: {type(exc).__name__}: {exc}"
                resultado["errores"].append(msg)
                log.error("no se pudo armar el sobre: %s", msg)
                anotar(session, documentos,
                        f"No se pudo armar el sobre para el SII: {exc}. Revise la configuración de la "
                        "empresa en el conector (certificado, resolución).")
                break
            resultado["sobres_creados"] += 1
            despachar(session, sobre)
            resultado["envios"].append(sobre)
            if sobre.estado == EstadoEnvio.ENVIADO.value:
                resultado["enviados"] += 1
            if len(documentos) < tope:
                break
    return resultado


def enviar_juntos(session: Session, dte_ids: list[str], cliente_id: str) -> Envio:
    """Sube estos documentos, y solo estos, en un sobre y en el orden pedido.

    Es lo que exige el SII en la certificacion: cada set de pruebas va completo en UN envio. Los
    documentos se emiten con `encolar=false`, asi la cola no los toma y el worker puede seguir
    andando. Si todos ya salieron juntos devuelve ese sobre: repetir la llamada no los reenvia.
    """
    if len(set(dte_ids)) != len(dte_ids):
        raise SolicitudInvalida("Hay documentos repetidos en el envio.")
    if len(dte_ids) > settings.max_dte_por_sobre:
        raise SolicitudInvalida(f"Un sobre lleva como maximo {settings.max_dte_por_sobre} documentos.")
    filas = {d.id: d for d in session.scalars(
        select(Dte).where(Dte.id.in_(dte_ids), Dte.cliente_id == cliente_id).order_by(Dte.id)
        .with_for_update().execution_options(populate_existing=True))}
    faltan = [i for i in dte_ids if i not in filas]
    if faltan:
        raise NoEncontrado(f"No existe el DTE {faltan[0]}")
    documentos = [filas[i] for i in dte_ids]

    envio_id = documentos[0].envio_id
    if envio_id and all(d.envio_id == envio_id for d in documentos):
        sobre = session.get(Envio, envio_id)
        if sobre is not None and sobre.nro_documentos == len(documentos):
            return sobre
    for d in documentos:
        if d.envio_id or d.estado != EstadoDte.GENERADO.value:
            raise SolicitudInvalida(
                f"El documento tipo {d.tipo_dte} folio {d.folio} esta {d.estado}: solo se envian juntos "
                "documentos emitidos con encolar=false que todavia no salieron."
            )
    if len({(d.empresa_id, d.canal) for d in documentos}) != 1:
        raise SolicitudInvalida("Los documentos de un sobre son de una misma empresa y no mezclan "
                                "boletas con otros tipos.")

    emp = session.get(Empresa, documentos[0].empresa_id)
    for d in documentos:
        d.estado = EstadoDte.ENCOLADO.value
    return despachar(session, armar_sobre(session, emp, documentos[0].canal, documentos))


def reintentar(session: Session, envio_id: str, cliente_id: str) -> Envio:
    sobre = session.get(Envio, envio_id, with_for_update=True, populate_existing=True)
    if sobre is None or sobre.cliente_id != cliente_id:
        raise NoEncontrado(f"No existe el envio {envio_id}")
    if sobre.estado == EstadoEnvio.ANULADO.value:
        raise SolicitudInvalida(f"El envio {envio_id} se retiro de la cola: sus documentos van en otro.")
    if sobre.track_id:
        raise ErrorSii(
            f"El envio {envio_id} ya tiene TRACKID {sobre.track_id}: reenviarlo produciria "
            "STATUS 99 (envio repetido). Consulte su estado en vez de reenviar."
        )
    sobre.estado = EstadoEnvio.PENDIENTE.value
    sobre.proximo_intento = datetime.now(UTC)
    # Un reintento manual llega después de corregir algo (el certificado, la resolución): arranca una
    # ronda nueva. Con el contador heredado, un sobre agotado volvía a ERROR a la primera falla, sin
    # los reintentos automáticos que cubren una caída pasajera del SII.
    sobre.intentos = 0
    session.flush()
    return despachar(session, sobre)
