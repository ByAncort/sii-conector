"""Emision: reserva de folio -> XML -> timbre (TED) -> firma -> validacion -> persistencia.

Es la parte **sincrona** del puente (milisegundos): el ERP recibe el DTE firmado y su timbre para
imprimir. El envio al SII es asincrono y lo hace el worker (services/sobres.py).

Invariantes que este modulo garantiza:
  1. Un folio por documento, reservado atomicamente; si algo falla, el folio NO se reutiliza.
  2. Idempotencia: dos POST con la misma `idempotency_key` devuelven el mismo DTE (mismo folio).
  3. Nada se persiste como emitido si la firma, el timbre o el XSD no cuadran (gate previo).
  4. Se guardan los bytes exactos del `<DTE>` firmado: son la fuente de verdad.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from lxml import etree
from sqlalchemy import select
from sqlalchemy.orm import Session

from sii_toolkit.certificado import Certificado
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.dte import (
    CODIGO_IVA_RETENIDO_TOTAL,
    TIPO_LIQUIDACION,
    TIPOS_BOLETA,
    TIPOS_EXPORTACION,
    construir_dte,
    construir_envio_boleta,
    documento_de,
    refirmar_dte,
    serializar,
)
from sii_toolkit.firma import verificar
from sii_toolkit.ted import verificar_ted
from sii_toolkit.validar import chequeos_previos, validar

from ..config import settings
from ..errors import ErrorValidacionSii, NoEncontrado, SolicitudInvalida
from ..models import Canal, Dte, Empresa, Envio, EstadoDte, EstadoEnvio, EventoSii
from ..schemas import EmitirDteIn
from ..secretos import certificado_de
from . import folios, limites

log = logging.getLogger(__name__)
NS = f"{{{SIIDTE_NS}}}"


# --------------------------------------------------------------------- utilidades
def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def empresa_por_rut(session: Session, rut: str, cliente_id: str) -> Empresa:
    """Busca una empresa DENTRO del cliente autenticado.

    El filtro por `cliente_id` es la frontera del aislamiento: si el RUT pertenece a otro cliente,
    la respuesta es 404 (no se confirma que exista en otra cuenta).
    """
    emp = session.scalar(
        select(Empresa).where(Empresa.rut == rut, Empresa.cliente_id == cliente_id)
    )
    if emp is None:
        raise NoEncontrado(f"La empresa {rut} no esta configurada en esta cuenta.")
    if not emp.activo:
        raise SolicitudInvalida(f"La empresa {rut} esta desactivada.")
    return emp


def _texto(el: etree._Element | None, tag: str, defecto: int = 0) -> int:
    if el is None:
        return defecto
    v = el.findtext(NS + tag)
    return int(v) if v else defecto


def caratula(emp: Empresa) -> dict:
    """Caratula de cualquier sobre dirigido al SII (EnvioDTE / EnvioBOLETA)."""
    return {
        "RutEmisor": emp.rut,
        "RutEnvia": emp.rut_envia,
        "RutReceptor": "60803000-K",
        "FchResol": emp.fch_resol.isoformat(),
        "NroResol": emp.nro_resol,
    }


# --------------------------------------------------------------------- mapeo ERP -> SII
def _emisor_sii(emp: Empresa, es_boleta: bool) -> dict:
    d: dict = {
        "RUTEmisor": emp.rut,
        "RznSoc": emp.razon_social,
        "GiroEmis": emp.giro,
        "DirOrigen": emp.dir_origen,
        "CmnaOrigen": emp.cmna_origen,
    }
    if emp.ciudad_origen:
        d["CiudadOrigen"] = emp.ciudad_origen
    if not es_boleta:
        # En boletas el XSD de EnvioBOLETA no admite Acteco, Telefono ni CorreoEmisor.
        if emp.acteco:
            d["Acteco"] = emp.acteco
        if emp.telefono:
            d["Telefono"] = emp.telefono
        if emp.correo:
            d["CorreoEmisor"] = emp.correo
    return d


def _receptor_sii(datos: EmitirDteIn) -> dict:
    r = datos.receptor
    d: dict = {"RUTRecep": r.rut, "RznSocRecep": r.razon_social}
    if r.codigo_interno:
        d["CdgIntRecep"] = r.codigo_interno
    x = datos.exportacion
    if x and (x.id_receptor or x.nacionalidad):
        d["Extranjero"] = _sin_vacios({"NumId": x.id_receptor, "Nacionalidad": x.nacionalidad})
    if r.giro:
        d["GiroRecep"] = r.giro
    if r.contacto:
        d["Contacto"] = r.contacto
    if r.correo:
        d["CorreoRecep"] = r.correo
    if r.direccion:
        d["DirRecep"] = r.direccion
    if r.comuna and not x:  # el receptor de una exportacion esta en el extranjero: no tiene comuna
        d["CmnaRecep"] = r.comuna
    if r.ciudad:
        d["CiudadRecep"] = r.ciudad
    return d


def _transporte_sii(datos: EmitirDteIn) -> dict:
    t = datos.transporte
    d: dict = {}
    if t.patente:
        d["Patente"] = t.patente
    if t.patente_carro:
        d["PatenteCarro"] = t.patente_carro
    if t.rut_transportista:
        d["RUTTrans"] = t.rut_transportista
    if t.rut_chofer and t.nombre_chofer:
        d["Chofer"] = {"RUTChofer": t.rut_chofer, "NombreChofer": t.nombre_chofer}
    if t.direccion_destino:
        d["DirDest"] = t.direccion_destino
    if t.comuna_destino:
        d["CmnaDest"] = t.comuna_destino
    if t.ciudad_destino:
        d["CiudadDest"] = t.ciudad_destino
    if t.fecha_salida:
        d["FchSalida"] = t.fecha_salida.isoformat()
    if t.hora_salida:
        d["HraSalida"] = t.hora_salida.strftime("%H:%M:%S")
    if t.fecha_llegada:
        d["FchLlegada"] = t.fecha_llegada.isoformat()
    return d


def _sin_vacios(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _aduana_sii(datos: EmitirDteIn) -> dict:
    a = datos.exportacion.aduana if datos.exportacion else None
    if a is None:
        return {}
    return _sin_vacios({
        "CodModVenta": a.modalidad_venta, "CodClauVenta": a.clausula_venta, "TotClauVenta": _monto(a.total_clausula),
        "CodViaTransp": a.via_transporte, "NombreTransp": a.nombre_transporte, "RUTCiaTransp": a.rut_transportadora,
        "NomCiaTransp": a.nombre_transportadora, "Booking": a.booking, "CodPtoEmbarque": a.puerto_embarque,
        "CodPtoDesemb": a.puerto_desembarque, "Tara": a.tara, "CodUnidMedTara": a.unidad_tara,
        "PesoBruto": _monto(a.peso_bruto), "CodUnidPesoBruto": a.unidad_peso_bruto,
        "PesoNeto": _monto(a.peso_neto), "CodUnidPesoNeto": a.unidad_peso_neto,
        "TotItems": a.total_items, "TotBultos": a.total_bultos,
        "TipoBultos": [_sin_vacios({"CodTpoBultos": b.tipo, "CantBultos": b.cantidad, "Marcas": b.marcas,
                                    "IdContainer": b.contenedor, "Sello": b.sello, "EmisorSello": b.emisor_sello})
                       for b in a.bultos] or None,
        "MntFlete": _monto(a.flete), "MntSeguro": _monto(a.seguro),
        "CodPaisRecep": a.pais_receptor, "CodPaisDestin": a.pais_destino,
    })


def _detalle_sii(datos: EmitirDteIn) -> list[dict]:
    out: list[dict] = []
    for ln in datos.detalle:
        d: dict = {"NmbItem": ln.nombre}
        if ln.codigo:
            d["CdgItem"] = {"TpoCodigo": "INT1", "VlrCodigo": ln.codigo}
        if ln.tipo_doc_liquidado:
            d["TpoDocLiq"] = ln.tipo_doc_liquidado
        if ln.exento:
            d["IndExe"] = 1
        if ln.descripcion:
            d["DscItem"] = ln.descripcion
        if datos.tipo_dte == TIPO_LIQUIDACION:
            # La linea es el total de uno o varios documentos: lleva cantidad y monto, no precio.
            d["QtyItem"] = _numero(ln.cantidad)
            if ln.unidad:
                d["UnmdItem"] = ln.unidad
            d["MontoItem"] = int(ln.monto)
            out.append(d)
            continue
        if not ln.precio:
            # Linea sin valor (nota que corrige texto, CodRef 2): el XSD exige PrcItem > 0, asi que
            # va solo con el nombre y MontoItem 0, que es como el SII pide declararla. Una guia sin
            # precios (traslado interno) si lleva la cantidad: es lo que se esta moviendo.
            if datos.tipo_dte == 52:
                d["QtyItem"] = _numero(ln.cantidad)
                if ln.unidad:
                    d["UnmdItem"] = ln.unidad
            d["MontoItem"] = 0
            out.append(d)
            continue
        d["QtyItem"] = _numero(ln.cantidad)
        if ln.unidad:
            d["UnmdItem"] = ln.unidad
        d["PrcItem"] = _numero(ln.precio)
        if ln.descuento_pct:
            d["DescuentoPct"] = _numero(ln.descuento_pct)
        if ln.descuento_monto:
            d["DescuentoMonto"] = ln.descuento_monto
        if ln.recargo_pct:
            d["RecargoPct"] = _numero(ln.recargo_pct)
        if ln.recargo_monto:
            d["RecargoMonto"] = ln.recargo_monto
        if datos.retencion_iva == "total" and not ln.exento:
            # Factura de compra: el comprador retiene el IVA de la linea (codigo 15).
            d["CodImpAdic"] = CODIGO_IVA_RETENIDO_TOTAL
        if ln.monto is not None:
            d["MontoItem"] = _monto(ln.monto)
        out.append(d)
    return out


def _monto(v: Decimal | None) -> str | int | None:
    if v is None:
        return None
    return int(v) if v == v.to_integral_value() else f"{v.normalize():f}"


def _numero(v: float) -> str | int:
    """El SII acepta decimales con punto; se evita '1.0' cuando el valor es entero."""
    if float(v).is_integer():
        return int(v)
    return f"{v:.6f}".rstrip("0")


def _referencias_sii(datos: EmitirDteIn, fecha_emision: date) -> list[dict]:
    out = []
    for ref in datos.referencias:
        d: dict = {
            "TpoDocRef": ref.tipo_documento,
            "FolioRef": ref.folio,
            # FchRef es obligatorio en el XSD: si el ERP no la informa se usa la fecha de emision.
            "FchRef": (ref.fecha or fecha_emision).isoformat(),
        }
        if ref.rut_otro:
            d["RUTOtr"] = ref.rut_otro
        if ref.codigo is not None:
            d["CodRef"] = ref.codigo
        if ref.razon:
            d["RazonRef"] = ref.razon
        out.append(d)
    return out


def _descuentos_sii(datos: EmitirDteIn) -> list[dict]:
    out = []
    for dg in datos.descuentos_globales:
        d: dict = {
            "TpoMov": dg.tipo,
            "GlosaDR": dg.glosa,
            "TpoValor": dg.valor_tipo,
            "ValorDR": _numero(dg.valor),
        }
        if dg.exento:
            d["IndExeDR"] = 1
        out.append(d)
    return out


def documento_sii(datos: EmitirDteIn, emp: Empresa, folio: int, fecha_emision: date) -> dict:
    es_boleta = datos.tipo_dte in TIPOS_BOLETA
    doc: dict = {
        "TipoDTE": datos.tipo_dte,
        "Folio": folio,
        "FchEmis": fecha_emision.isoformat(),
        "Emisor": _emisor_sii(emp, es_boleta),
        "Receptor": _receptor_sii(datos),
        "Detalle": _detalle_sii(datos),
    }
    if datos.origen and not es_boleta:
        # El traslado sale de otro recinto: DirOrigen es el origen efectivo (Res. 144/2026).
        doc["Emisor"]["DirOrigen"] = datos.origen.direccion
        doc["Emisor"]["CmnaOrigen"] = datos.origen.comuna
        if datos.origen.ciudad:
            doc["Emisor"]["CiudadOrigen"] = datos.origen.ciudad
        else:
            doc["Emisor"].pop("CiudadOrigen", None)
    if datos.transporte and not es_boleta:
        transporte = _transporte_sii(datos)
        if transporte:
            doc["Transporte"] = transporte
    x = datos.exportacion
    if x:
        doc["Moneda"] = {"TpoMoneda": x.moneda, "TpoCambio": x.tipo_cambio}
        if x.forma_pago is not None:
            doc["FmaPagExp"] = x.forma_pago
        if x.indicador_servicio is not None:
            doc["IndServicio"] = x.indicador_servicio
        aduana = _aduana_sii(datos)
        if aduana:
            doc.setdefault("Transporte", {})["Aduana"] = aduana
    if datos.comisiones:
        doc["Comisiones"] = [
            _sin_vacios({"TipoMovim": c.tipo, "Glosa": c.glosa,
                         "TasaComision": _numero(c.tasa) if c.tasa else None,
                         "ValComNeto": c.neto, "ValComExe": c.exento, "ValComIVA": c.iva})
            for c in datos.comisiones
        ]
    if datos.referencias:
        doc["Referencia"] = _referencias_sii(datos, fecha_emision)
    if datos.descuentos_globales:
        doc["DscRcgGlobal"] = _descuentos_sii(datos)
    if not es_boleta:
        if datos.forma_pago is not None and not x:  # en exportacion va FmaPagExp
            doc["FmaPago"] = datos.forma_pago
        if datos.fecha_vencimiento:
            doc["FchVenc"] = datos.fecha_vencimiento.isoformat()
        if datos.tipo_despacho is not None:
            doc["TipoDespacho"] = datos.tipo_despacho
        if datos.indicador_traslado is not None:
            doc["IndTraslado"] = datos.indicador_traslado
    return doc


# --------------------------------------------------------------------- emision
def emitir(session: Session, datos: EmitirDteIn, cliente_id: str) -> Dte:
    """Emite un documento tributario electronico. Devuelve la fila `dte` ya persistida."""
    emp = empresa_por_rut(session, datos.empresa_rut, cliente_id)

    if datos.idempotency_key:
        ya = session.scalar(
            select(Dte).where(Dte.empresa_id == emp.id, Dte.idempotency_key == datos.idempotency_key)
        )
        if ya is not None:
            log.info("idempotencia: %s ya emitido como folio %s", datos.idempotency_key, ya.folio)
            return ya

    fecha_emision = datos.fecha_emision or date.today()
    if fecha_emision > date.today():
        raise SolicitudInvalida("No se puede emitir con fecha futura.")

    # La cuota se cobra antes de reservar el folio: un folio consumido no lo devuelve el SII.
    limites.verificar_y_cobrar_documento(session, cliente_id)

    folio_row, caf_row = folios.reservar_folio(session, emp.id, datos.tipo_dte)
    caf = folios.cargar_caf_de_fila(session, caf_row)
    cert = certificado_de(emp)

    doc = documento_sii(datos, emp, folio_row.folio, fecha_emision)
    try:
        dte_el = construir_dte(doc, caf, cert)
    except ValueError as exc:
        raise SolicitudInvalida(f"No se pudo armar el documento: {exc}") from exc
    xml = serializar(dte_el)

    _verificar_localmente(dte_el, xml, emp, cert)

    documento = documento_de(dte_el)
    totales = documento.find(f"{NS}Encabezado/{NS}Totales")
    ted_el = documento.find(f"{NS}TED")
    firma = dte_el.findtext(".//{http://www.w3.org/2000/09/xmldsig#}SignatureValue") or ""

    es_boleta = datos.tipo_dte in TIPOS_BOLETA
    fila = Dte(
        cliente_id=emp.cliente_id,
        empresa_id=emp.id,
        canal=(Canal.BOLETA if es_boleta else Canal.DTE).value,
        tipo_dte=datos.tipo_dte,
        folio=folio_row.folio,
        fecha_emision=fecha_emision,
        rut_receptor=datos.receptor.rut,
        razon_social_receptor=datos.receptor.razon_social,
        **_montos(datos, documento, totales),
        xml=xml,
        hash_documento=sha256_hex(xml),
        ted=etree.tostring(ted_el, encoding="unicode") if ted_el is not None else "",
        firma_b64="".join(firma.split()),
        estado=(EstadoDte.ENCOLADO if datos.encolar else EstadoDte.GENERADO).value,
        idempotency_key=datos.idempotency_key,
        referencia_externa=datos.referencia_externa,
    )
    session.add(fila)
    session.flush()
    folios.confirmar_folio(session, folio_row, fila.id)
    log.info(
        "emitido tipo=%s folio=%s empresa=%s total=%s estado=%s",
        fila.tipo_dte, fila.folio, emp.rut, fila.mnt_total, fila.estado,
    )
    return fila


def _montos(datos: EmitirDteIn, documento: etree._Element, totales: etree._Element) -> dict[str, int]:
    """Montos en pesos que se guardan del documento.

    Una exportacion se guarda por su total en pesos, que es como va en los libros; el monto en la
    moneda de la operacion queda en el XML.
    """
    if datos.tipo_dte in TIPOS_EXPORTACION:
        en_pesos = documento.find(f"{NS}Encabezado/{NS}OtraMoneda")
        if en_pesos is not None:
            return {"mnt_exe": _texto(en_pesos, "MntExeOtrMnda"), "mnt_total": _texto(en_pesos, "MntTotOtrMnda")}
        return {"mnt_exe": _pesos(totales, "MntExe"), "mnt_total": _pesos(totales, "MntTotal")}
    return {
        "mnt_neto": _texto(totales, "MntNeto"),
        "mnt_exe": _texto(totales, "MntExe"),
        "iva": _texto(totales, "IVA"),
        "mnt_total": _texto(totales, "MntTotal"),
    }


def _pesos(el: etree._Element, tag: str) -> int:
    return int(Decimal(el.findtext(NS + tag) or 0).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _verificar_localmente(dte_el: etree._Element, xml: bytes, emp: Empresa, cert: Certificado) -> None:
    """Gate previo: firma, timbre y XSD. Un DTE que no pasa aqui no llega nunca al SII.

    Verificar la propia firma con la llave publica embebida detecta al instante los errores de
    canonicalizacion (la causa clasica del rechazo 'RFR / firma invalida').
    """
    # chequeos_previos exige xsi:schemaLocation en la linea 2: eso aplica al SOBRE, no al DTE suelto.
    problemas = [p for p in chequeos_previos(xml) if "schemaLocation" not in p and "saltos" not in p]
    if problemas:
        raise ErrorValidacionSii("El XML del DTE no cumple las reglas de formato del SII", problemas)

    sig = dte_el.find("{http://www.w3.org/2000/09/xmldsig#}Signature")
    documento = documento_de(dte_el)
    ok, msg = verificar(sig, documento)
    if not ok:
        raise ErrorValidacionSii(f"La firma del DTE no valida localmente: {msg}")

    ted = documento.find(f"{NS}TED") if documento is not None else None
    if ted is None:
        raise ErrorValidacionSii("El DTE quedo sin timbre electronico (TED).")
    ok, msg = verificar_ted(ted)
    if not ok:
        raise ErrorValidacionSii(f"El timbre electronico no valida: {msg}")

    tipo = int(documento.findtext(f"{NS}Encabezado/{NS}IdDoc/{NS}TipoDTE") or 0)
    if tipo in TIPOS_BOLETA:
        # El XSD de boletas (EnvioBOLETA_v11) no declara <DTE> como elemento global: la unica
        # forma de validar una boleta contra el esquema oficial es dentro de su sobre. Se arma
        # uno desechable (una firma RSA extra, ~1 ms) para no descubrir el problema recien
        # cuando falle el lote completo.
        sobre = construir_envio_boleta([dte_el], caratula(emp), cert)
        ok, errores = validar(serializar(sobre), str(settings.xsd_dir), xsd="EnvioBOLETA_v11.xsd")
        esquema = "EnvioBOLETA_v11.xsd"
    else:
        ok, errores = validar(xml, str(settings.xsd_dir), xsd="DTE_v10.xsd")
        esquema = "DTE_v10.xsd"
    if not ok:
        raise ErrorValidacionSii(f"El documento no valida contra {esquema}", errores[:10])


def reenviar_rechazado(session: Session, dte_id: str, cliente_id: str) -> Dte:
    """Vuelve a firmar un DTE rechazado por el SII y lo encola en un sobre nuevo, con el MISMO folio.

    Un documento rechazado no quedo registrado en el SII, asi que su folio sigue sin usarse. Solo
    cambia la firma: si el rechazo fue por el contenido (montos, receptor), reenviarlo no lo arregla.
    """
    fila = session.get(Dte, dte_id, with_for_update=True, populate_existing=True)
    if fila is None or fila.cliente_id != cliente_id:
        raise NoEncontrado(f"No existe el DTE {dte_id}")
    if fila.estado != EstadoDte.RECHAZADO.value:
        raise SolicitudInvalida(
            f"Solo se reenvia un documento rechazado por el SII; este esta {fila.estado}."
        )
    if fila.estado_sii == "RPT":
        # Sobre repetido: el original pudo haber sido aceptado.
        raise SolicitudInvalida("El SII rechazo el sobre por repetido: revise el envio original.")
    if fila.tipo_dte == 33 and not fila.mnt_neto:
        raise SolicitudInvalida(
            "Es una factura afecta (33) sin ningun monto afecto a IVA: el SII la volveria a rechazar. "
            "Emita un documento nuevo con IVA, o una factura exenta (34)."
        )
    emp = session.get(Empresa, fila.empresa_id)
    cert = certificado_de(emp)
    dte_el = refirmar_dte(fila.xml, cert)
    xml = serializar(dte_el)
    _verificar_localmente(dte_el, xml, emp, cert)

    session.add(EventoSii(cliente_id=fila.cliente_id, dte_id=fila.id, envio_id=fila.envio_id,
                          fuente="reenvio", estado=fila.estado_sii, glosa=fila.glosa_sii,
                          detalle={"hash_anterior": fila.hash_documento}))
    fila.xml = xml
    fila.hash_documento = sha256_hex(xml)
    fila.firma_b64 = "".join(
        dte_el.findtext(".//{http://www.w3.org/2000/09/xmldsig#}SignatureValue").split()
    )
    fila.estado = EstadoDte.ENCOLADO.value
    fila.estado_sii = None
    fila.glosa_sii = None
    fila.envio_id = None
    session.flush()
    log.info("reenvio tipo=%s folio=%s empresa=%s", fila.tipo_dte, fila.folio, emp.rut)
    return fila


def _retirar_sobre(session: Session, sobre: Envio) -> None:
    """Saca de la cola un sobre que no llego al SII; sus documentos vuelven a quedar sueltos.

    El XML del sobre ya esta firmado con todos sus documentos: anular uno sin retirarlo lo enviaria
    igual. Si alguna subida quedo sin respuesta, el SII pudo haberla recibido y no se permite.
    """
    subidas = session.scalars(
        select(EventoSii).where(EventoSii.envio_id == sobre.id, EventoSii.fuente == "upload")
    )
    fallas = [e.detalle for e in subidas if e.detalle and "intento" in e.detalle]
    if sobre.track_id or any(d.get("incierto", True) for d in fallas):
        raise SolicitudInvalida(
            "No se sabe si el documento alcanzo a llegar al SII: un envio quedo sin respuesta. "
            "Reintente el envio; si llega, anulelo con una nota de credito."
        )
    sobre.estado = EstadoEnvio.ANULADO.value
    sobre.glosa_sii = "Retirado antes de enviarse: se anulo uno de sus documentos."
    sobre.proximo_intento = None
    for d in session.scalars(select(Dte).where(Dte.envio_id == sobre.id)):
        d.envio_id = None
        d.glosa_sii = None
    session.flush()


def anular_dte(session: Session, dte_id: str, motivo: str, cliente_id: str) -> Dte:
    """Marca un DTE como ANULADO en el conector.

    Importante: ante el SII un DTE emitido y aceptado NO se borra; se anula con una nota de
    credito (tipo 61, Referencia CodRef=1). Este estado es solo la contraparte local de esa nota,
    o el registro de un documento que nunca se envio.
    """
    fila = session.get(Dte, dte_id)
    if fila is None or fila.cliente_id != cliente_id:
        raise NoEncontrado(f"No existe el DTE {dte_id}")
    # Se bloquea contra el worker, en su mismo orden (sobre y despues documento): sin esto podria
    # estar subiendolo al SII mientras aqui se anula.
    envio_id = fila.envio_id
    sobre = session.get(Envio, envio_id, with_for_update=True, populate_existing=True) if envio_id else None
    session.refresh(fila, with_for_update=True)
    if fila.estado == EstadoDte.ANULADO.value:
        return fila
    if fila.envio_id != envio_id and fila.estado == EstadoDte.ENCOLADO.value:
        raise SolicitudInvalida("El documento se esta enviando al SII en este momento: reintente en unos minutos.")
    ya_en_el_sii = fila.estado in {EstadoDte.ENVIADO.value, EstadoDte.ACEPTADO.value, EstadoDte.REPARO.value}
    if ya_en_el_sii and fila.tipo_dte == 52:
        # Una guia no tiene monto que ajustar con una nota de credito: si la mercaderia no salio (o
        # volvio), se anula y se declara con Anulado=2 en el Libro de Guias. El folio ya se uso, asi
        # que no vuelve a quedar libre ni se marca como folio anulado.
        fila.estado = EstadoDte.ANULADO.value
        fila.glosa_sii = (f"Guia anulada despues de su envio al SII: {motivo}. "
                          "Se informa con Anulado=2 en el Libro de Guias del periodo.")
        session.flush()
        return fila
    if ya_en_el_sii:
        raise SolicitudInvalida(
            "El documento ya esta en el SII: anulelo emitiendo una nota de credito (tipo 61) "
            "con Referencia CodRef=1 al folio original."
        )
    if sobre is not None and fila.estado == EstadoDte.ENCOLADO.value:
        _retirar_sobre(session, sobre)
    fila.estado = EstadoDte.ANULADO.value
    fila.glosa_sii = f"Anulado localmente: {motivo}"
    folios.anular_folio(session, fila.empresa_id, fila.tipo_dte, fila.folio, motivo)
    session.flush()
    return fila
