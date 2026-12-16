"""Construcción de DTE (facturas, notas, guías) y boletas, más el sobre de envío.

Uso típico (ver ejemplos/):

    doc = {
      "TipoDTE": 33, "Folio": 1, "FchEmis": "2026-09-14",
      "Emisor":   {"RUTEmisor": "76000000-0", "RznSoc": "Mi Empresa SpA", "GiroEmis": "Software",
                   "Acteco": 620200, "DirOrigen": "Av. Siempre Viva 123", "CmnaOrigen": "Santiago",
                   "CiudadOrigen": "Santiago"},
      "Receptor": {"RUTRecep": "66666666-6", "RznSocRecep": "Cliente Ltda", "GiroRecep": "Comercio",
                   "DirRecep": "Calle 1", "CmnaRecep": "Providencia", "CiudadRecep": "Santiago"},
      "Detalle":  [{"NmbItem": "Servicio de desarrollo", "QtyItem": 1, "PrcItem": 100000}],
      "Referencia": [ {"TpoDocRef": "SET", "FolioRef": "1", "FchRef": "2026-09-14", "RazonRef": "CASO 1234-1"} ],
    }
    dte_el = construir_dte(doc, caf, cert)              # <DTE> firmado (con TED)
    envio  = construir_envio_dte([dte_el], caratula, cert)
    xml    = serializar(envio)                          # bytes ISO-8859-1 listos para subir

Documentos con otra estructura (la raíz dentro de <DTE> no es <Documento>):

  * Exportación (110, 111, 112): <Exportaciones>. Se emite en la moneda de la operación, con decimales
    y sin IVA, e informa además el total en pesos. `doc["Moneda"]` trae {"TpoMoneda", "TpoCambio"}.
  * Liquidación factura (43): <Liquidacion>. Cada línea dice qué documento liquida (TpoDocLiq), los
    montos pueden ser negativos y `doc["Comisiones"]` trae lo que se descuenta del total.
"""
from __future__ import annotations

import copy
from collections.abc import Iterable
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from lxml import etree

from .certificado import Certificado
from .config import SIIDTE_NS, XSI_NS
from .firma import firmar_por_id
from .ted import CAF, generar_ted

NS = f"{{{SIIDTE_NS}}}"
ENCODING = "ISO-8859-1"
TASA_IVA = Decimal("19")

# Orden de los elementos según los XSD oficiales (DTE_v10.xsd / EnvioBOLETA_v11.xsd).
ORDEN_IDDOC = ["TipoDTE", "Folio", "FchEmis", "IndNoRebaja", "TipoDespacho", "IndTraslado", "TpoImpresion",
               "IndServicio", "MntBruto", "TpoTranCompra", "TpoTranVenta", "FmaPago", "FmaPagExp", "FchCancel",
               "MntCancel", "SaldoInsol", "MntPagos", "PeriodoDesde", "PeriodoHasta", "MedioPago", "TpoCtaPago",
               "NumCtaPago", "BcoPago", "TermPagoCdg", "TermPagoGlosa", "TermPagoDias", "FchVenc", "TipoFactEsp"]
ORDEN_IDDOC_BOLETA = ["TipoDTE", "Folio", "FchEmis", "IndServicio", "IndMntNeto", "PeriodoDesde", "PeriodoHasta",
                      "FchVenc", "MedioPago"]
ORDEN_EMISOR = ["RUTEmisor", "RznSoc", "GiroEmis", "Telefono", "CorreoEmisor", "Acteco", "GuiaExport", "Sucursal",
                "CdgSIISucur", "DirOrigen", "CmnaOrigen", "CiudadOrigen", "CdgVendedor", "IdAdicEmisor",
                "RUTProveedor", "RznSocProveedor"]
ORDEN_EMISOR_BOLETA = ["RUTEmisor", "RznSocEmisor", "GiroEmisor", "CdgSIISucur", "DirOrigen", "CmnaOrigen",
                       "CiudadOrigen"]
ORDEN_RECEPTOR = ["RUTRecep", "CdgIntRecep", "RznSocRecep", "Extranjero", "GiroRecep", "Contacto", "CorreoRecep",
                  "DirRecep", "CmnaRecep", "CiudadRecep", "DirPostal", "CmnaPostal", "CiudadPostal"]
ORDEN_RECEPTOR_BOLETA = ["RUTRecep", "CdgIntRecep", "RznSocRecep", "Contacto", "CorreoRecep", "TelefonoRecep",
                         "DirRecep", "CmnaRecep", "CiudadRecep", "DirPostal", "CmnaPostal", "CiudadPostal"]
# Transporte (formato DTE 2.5): Chofer es un dict {"RUTChofer", "NombreChofer"} en ese orden.
ORDEN_TRANSPORTE = ["Patente", "PatenteCarro", "RUTTrans", "Chofer", "DirDest", "CmnaDest", "CiudadDest",
                    "Aduana", "FchSalida", "HraSalida", "FchLlegada"]
# Datos de la exportación, con los códigos de las tablas de Aduana.
ORDEN_ADUANA = ["CodModVenta", "CodClauVenta", "TotClauVenta", "CodViaTransp", "NombreTransp", "RUTCiaTransp",
                "NomCiaTransp", "IdAdicTransp", "Booking", "Operador", "CodPtoEmbarque", "IdAdicPtoEmb",
                "CodPtoDesemb", "IdAdicPtoDesemb", "Tara", "CodUnidMedTara", "PesoBruto", "CodUnidPesoBruto",
                "PesoNeto", "CodUnidPesoNeto", "TotItems", "TotBultos", "TipoBultos", "MntFlete", "MntSeguro",
                "CodPaisRecep", "CodPaisDestin"]
ORDEN_TOTALES = ["MntNeto", "MntExe", "MntBase", "MntMargenCom", "TasaIVA", "IVA", "IVAProp", "IVATerc",
                 "ImptoReten", "IVANoRet", "CredEC", "GrntDep", "Comisiones", "MntTotal", "MontoNF",
                 "MontoPeriodo", "SaldoAnterior", "VlrPagar"]
ORDEN_TOTALES_EXPORTACION = ["TpoMoneda", "MntExe", "MntTotal"]
ORDEN_OTRA_MONEDA = ["TpoMoneda", "TpoCambio", "MntExeOtrMnda", "MntTotOtrMnda"]
ORDEN_TOTALES_BOLETA = ["MntNeto", "MntExe", "IVA", "MntTotal", "MontoNF", "TotalPeriodo", "SaldoAnterior",
                        "VlrPagar"]
ORDEN_DETALLE = ["NroLinDet", "CdgItem", "TpoDocLiq", "IndExe", "Retenedor", "NmbItem", "DscItem", "QtyRef", "UnmdRef", "PrcRef",
                 "QtyItem", "Subcantidad", "FchElabor", "FchVencim", "UnmdItem", "PrcItem", "OtrMnda",
                 "DescuentoPct", "DescuentoMonto", "SubDscto", "RecargoPct", "RecargoMonto", "SubRecargo",
                 "CodImpAdic", "MontoItem"]
ORDEN_DETALLE_BOLETA = ["NroLinDet", "CdgItem", "IndExe", "ItemEspectaculo", "RUTMandante", "NmbItem", "InfoTicket",
                        "DscItem", "QtyItem", "UnmdItem", "PrcItem", "DescuentoPct", "DescuentoMonto",
                        "RecargoPct", "RecargoMonto", "MontoItem"]
ORDEN_DSCRCG = ["NroLinDR", "TpoMov", "GlosaDR", "TpoValor", "ValorDR", "ValorDROtrMnda", "IndExeDR"]
ORDEN_COMISION = ["NroLinCom", "TipoMovim", "Glosa", "TasaComision", "ValComNeto", "ValComExe", "ValComIVA"]
ORDEN_REFERENCIA = ["NroLinRef", "TpoDocRef", "IndGlobal", "FolioRef", "RUTOtr", "FchRef", "CodRef", "RazonRef"]
ORDEN_REFERENCIA_BOLETA = ["NroLinRef", "TpoDocRef", "FolioRef", "CodRef", "RazonRef", "CodVndor", "CodCaja"]

TIPOS_BOLETA = {39, 41}
# Retención total del IVA (factura de compra 46, cambio de sujeto): CodImpAdic / TipoImp 15.
CODIGO_IVA_RETENIDO_TOTAL = 15
TIPOS_EXENTOS = {34, 41}
TIPOS_EXPORTACION = {110, 111, 112}
TIPO_LIQUIDACION = 43
# Forma de pago de exportación "sin pago" (tabla de Aduana): el documento no mueve dinero.
PAGO_EXPORTACION_SIN_PAGO = 21
PESO_CHILENO = "PESO CL"


# ------------------------------------------------------------------ helpers
def _sub(parent: etree._Element, tag: str, text: Any = None) -> etree._Element:
    el = etree.SubElement(parent, NS + tag)
    if text is not None:
        el.text = str(text)
    return el


def _emit_ordenado(parent: etree._Element, datos: dict, orden: list[str]) -> None:
    """Agrega los hijos presentes en `datos` respetando el orden del XSD (listas => repetición)."""
    for tag in orden:
        if tag not in datos or datos[tag] is None:
            continue
        val = datos[tag]
        vals = val if isinstance(val, (list, tuple)) else [val]
        for v in vals:
            if isinstance(v, dict):
                el = _sub(parent, tag)
                # El orden de los hijos lo trae el dict; Aduana tiene el suyo porque es larga.
                _emit_ordenado(el, v, ORDEN_ADUANA if tag == "Aduana" else list(v))
            else:
                _sub(parent, tag, v)
    extra = set(datos) - set(orden)
    if extra:
        raise ValueError(f"Tags no soportados/desconocidos en {parent.tag.split('}')[1]}: {sorted(extra)}")


def _round(d: Decimal) -> int:
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _decimal(d: Decimal, decimales: int = 4) -> int | str:
    """Monto en moneda extranjera: hasta `decimales`, sin ceros de más ni notación científica."""
    d = d.quantize(Decimal(1).scaleb(-decimales), rounding=ROUND_HALF_UP)
    return int(d) if d == d.to_integral_value() else f"{d:f}".rstrip("0")


def raiz_de_tipo(tipo_dte: int) -> str:
    """Nombre del elemento que va dentro de <DTE> según el tipo de documento."""
    if tipo_dte in TIPOS_EXPORTACION:
        return "Exportaciones"
    return "Liquidacion" if tipo_dte == TIPO_LIQUIDACION else "Documento"


def documento_de(dte: etree._Element) -> etree._Element | None:
    """El <Documento>, <Exportaciones> o <Liquidacion> de un <DTE>."""
    for raiz in ("Documento", "Exportaciones", "Liquidacion"):
        el = dte.find(NS + raiz)
        if el is not None:
            return el
    return None


def calcular_totales_exportacion(detalle: list[dict], moneda: dict, forma_pago: int | None = None,
                                 dsc_rcg_global: list[dict] | None = None) -> tuple[dict, dict | None]:
    """Totales de un documento de exportación: (en su moneda, en pesos).

    Todo es exento. El total en pesos es obligatorio desde 2017 (formato DTE, cambios del 31/05/2017);
    si la exportación es sin pago (muestras, forma de pago 21) va en cero, porque no hay venta.
    """
    items = sum((Decimal(str(it["MontoItem"])) for it in detalle), Decimal(0))
    total = items
    for dr in dsc_rcg_global or []:
        valor = Decimal(str(dr["ValorDR"]))
        delta = items * valor / 100 if dr["TpoValor"] == "%" else valor
        total += -delta if dr["TpoMov"] == "D" else delta
    total = total.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if total < 0:
        raise ValueError("El total de un documento de exportación no puede ser negativo.")
    totales = {"TpoMoneda": moneda["TpoMoneda"], "MntExe": _decimal(total), "MntTotal": _decimal(total)}
    if moneda["TpoMoneda"] == PESO_CHILENO:
        return totales, None
    cambio = Decimal(str(moneda["TpoCambio"]))
    pesos = 0 if forma_pago == PAGO_EXPORTACION_SIN_PAGO else _round(total * cambio)
    return totales, {"TpoMoneda": PESO_CHILENO, "TpoCambio": _decimal(cambio),
                     "MntExeOtrMnda": pesos, "MntTotOtrMnda": pesos}


def _completar_comisiones(comisiones: list[dict], tasa_iva: Decimal = TASA_IVA) -> list[dict]:
    out = []
    for i, c in enumerate(comisiones, start=1):
        d = dict(c)
        d.setdefault("NroLinCom", i)
        d.setdefault("TipoMovim", "C")
        d.setdefault("ValComNeto", 0)
        d.setdefault("ValComExe", 0)
        d.setdefault("ValComIVA", _round(Decimal(d["ValComNeto"]) * tasa_iva / 100))
        out.append(d)
    return out


def calcular_totales_liquidacion(detalle: list[dict], comisiones: list[dict],
                                 tasa_iva: Decimal = TASA_IVA) -> dict:
    """Totales de una liquidación factura: lo vendido por cuenta del mandante menos las comisiones.

    Cualquier monto puede ser negativo (notas de crédito o liquidaciones anteriores que se descuentan).
    `comisiones` ya trae el IVA de cada línea (ver _completar_comisiones).
    """
    neto = sum(int(it["MontoItem"]) for it in detalle if str(it.get("IndExe", "")) != "1")
    exento = sum(int(it["MontoItem"]) for it in detalle if str(it.get("IndExe", "")) == "1")
    iva = _round(Decimal(neto) * tasa_iva / 100)
    tot: dict[str, Any] = {"MntNeto": neto, "MntExe": exento, "TasaIVA": str(tasa_iva), "IVA": iva}
    total = neto + exento + iva
    if comisiones:
        sumas = {k: sum(int(c[k]) for c in comisiones) for k in ("ValComNeto", "ValComExe", "ValComIVA")}
        tot["Comisiones"] = sumas
        total -= sum(sumas.values())
    tot["MntTotal"] = total
    return tot


def calcular_totales(detalle: list[dict], tipo_dte: int, tasa_iva: Decimal = TASA_IVA,
                     dsc_rcg_global: list[dict] | None = None) -> dict:
    """Calcula MntNeto / MntExe / IVA / MntTotal a partir del detalle (montos enteros en CLP).

    - Ítems con IndExe=1 suman a MntExe.
    - Documentos exentos (34, 41): todo a MntExe, sin IVA.
    - Boletas (39): los precios son con IVA incluido -> MntTotal = suma; MntNeto/IVA se derivan
      (el SII exige informar IVA en boletas afectas, Res. 74/2020).
    - Descuentos/recargos globales (TpoMov D/R, TpoValor % o $) se aplican sobre el neto (o exento si IndExeDR=1).
    """
    neto = Decimal(0)
    exento = Decimal(0)
    for it in detalle:
        monto = Decimal(str(it["MontoItem"]))
        if tipo_dte in TIPOS_EXENTOS or str(it.get("IndExe", "")) == "1":
            exento += monto
        else:
            neto += monto
    for dr in dsc_rcg_global or []:
        signo = -1 if dr["TpoMov"] == "D" else 1
        base = exento if str(dr.get("IndExeDR", "")) == "1" else neto
        valor = Decimal(str(dr["ValorDR"]))
        delta = base * valor / 100 if dr["TpoValor"] == "%" else valor
        if str(dr.get("IndExeDR", "")) == "1":
            exento += signo * delta
        else:
            neto += signo * delta
    if tipo_dte == 39:
        # Boleta afecta: precios brutos. Neto = total / 1.19 (redondeado), IVA = total - neto.
        total = _round(neto) + _round(exento)
        neto_i = _round(Decimal(_round(neto)) / (1 + tasa_iva / 100))
        iva_i = _round(neto) - neto_i
        tot = {"MntTotal": total}
        if neto_i:
            tot.update({"MntNeto": neto_i, "IVA": iva_i})
        if exento:
            tot["MntExe"] = _round(exento)
        return tot
    tot: dict[str, Any] = {}
    if neto:
        tot["MntNeto"] = _round(neto)
        tot["TasaIVA"] = str(tasa_iva)
        tot["IVA"] = _round(Decimal(_round(neto)) * tasa_iva / 100)
    if exento:
        tot["MntExe"] = _round(exento)
    tot["MntTotal"] = tot.get("MntNeto", 0) + tot.get("IVA", 0) + tot.get("MntExe", 0)
    retenido = _iva_retenido(detalle, tasa_iva, tot)
    if retenido:
        # Factura de compra (46) con retención total: el comprador entera el IVA en el F29, así que
        # se informa como impuesto retenido (código 15) y no forma parte de lo que se le paga al
        # vendedor: MntTotal = neto + exento.
        tot["ImptoReten"] = {"TipoImp": CODIGO_IVA_RETENIDO_TOTAL, "TasaImp": str(tasa_iva), "MontoImp": retenido}
        tot["MntTotal"] -= retenido
    # Orden final según XSD
    return {k: tot[k] for k in ORDEN_TOTALES if k in tot}


def _iva_retenido(detalle: list[dict], tasa_iva: Decimal, tot: dict) -> int:
    """IVA de las líneas con CodImpAdic 15 (retención total). Si son todas las afectas, es el IVA."""
    base = sum((Decimal(str(it["MontoItem"])) for it in detalle
                if str(it.get("CodImpAdic", "")) == str(CODIGO_IVA_RETENIDO_TOTAL)
                and str(it.get("IndExe", "")) != "1"), Decimal(0))
    if not base:
        return 0
    if _round(base) == tot.get("MntNeto"):
        return tot.get("IVA", 0)
    return _round(base * tasa_iva / 100)


def _completar_detalle_exportacion(detalle: list[dict]) -> list[dict]:
    """Detalle en moneda extranjera: todo exento y con decimales.

    El SII comprueba que QtyItem * PrcItem - DescuentoMonto + RecargoMonto sea el MontoItem, sin mirar los
    porcentajes, y esos montos solo admiten enteros: se redondean antes de calcular la línea. Los de
    3 o menos van solo en porcentaje, que el SII acepta (2,7 pasó sin reparos).
    """
    out = []
    for i, it in enumerate(detalle, start=1):
        d = dict(it)
        d.setdefault("NroLinDet", i)
        d["IndExe"] = 1
        if "PrcItem" in d:
            bruto = Decimal(str(d.get("QtyItem", 1))) * Decimal(str(d["PrcItem"]))
            monto = bruto
            for pct, campo, signo in (("DescuentoPct", "DescuentoMonto", -1), ("RecargoPct", "RecargoMonto", 1)):
                valor = Decimal(str(d.get(campo) or 0))
                if d.get(pct) and not valor:
                    valor = bruto * Decimal(str(d[pct])) / 100
                    if valor > 3:
                        valor = Decimal(_round(valor))
                    if valor == valor.to_integral_value():
                        d[campo] = int(valor)
                monto += signo * valor
            d.setdefault("MontoItem", monto)
        d["MontoItem"] = _decimal(Decimal(str(d["MontoItem"])))
        out.append(d)
    return out


def _completar_detalle(detalle: list[dict]) -> list[dict]:
    out = []
    for i, it in enumerate(detalle, start=1):
        d = dict(it)
        d.setdefault("NroLinDet", i)
        if "MontoItem" not in d:
            qty = Decimal(str(d.get("QtyItem", 1)))
            prc = Decimal(str(d["PrcItem"]))
            bruto = qty * prc
            # El SII valida MontoItem = QtyItem * PrcItem - DescuentoMonto + RecargoMonto: el porcentaje
            # es solo informativo, y si se informa DescuentoPct (o RecargoPct) el monto es obligatorio.
            # Sin DescuentoMonto, el SII deja la línea con reparo "Valor Detalle Distinto a Precio *
            # Cantidad". El monto se calcula sobre el bruto de la línea y se redondea.
            if d.get("DescuentoPct") and not d.get("DescuentoMonto"):
                d["DescuentoMonto"] = _round(bruto * Decimal(str(d["DescuentoPct"])) / 100)
            if d.get("RecargoPct") and not d.get("RecargoMonto"):
                d["RecargoMonto"] = _round(bruto * Decimal(str(d["RecargoPct"])) / 100)
            monto = bruto - Decimal(str(d.get("DescuentoMonto") or 0)) + Decimal(str(d.get("RecargoMonto") or 0))
            d["MontoItem"] = _round(monto)
        elif d.get("DescuentoPct") and not d.get("DescuentoMonto") and "PrcItem" in d:
            # La línea ya trae su MontoItem (lo calculó el ERP) y solo el porcentaje: el descuento en
            # pesos es lo que falta para que cuadre, así QtyItem * PrcItem - DescuentoMonto da
            # exactamente el MontoItem informado.
            bruto = Decimal(str(d.get("QtyItem", 1))) * Decimal(str(d["PrcItem"]))
            recargo = Decimal(str(d.get("RecargoMonto") or 0))
            d["DescuentoMonto"] = _round(bruto + recargo - Decimal(str(d["MontoItem"])))
        out.append(d)
    return out


# ------------------------------------------------------------- documento
def construir_documento(doc: dict) -> tuple[etree._Element, dict, list[dict]]:
    """Construye <Documento ID="F{folio}T{tipo}"> (o <Exportaciones>, <Liquidacion>) SIN timbre ni firma.

    Devuelve (documento, totales, detalle) para que construir_dte agregue TED y TmstFirma.
    """
    tipo = int(doc["TipoDTE"])
    folio = int(doc["Folio"])
    es_boleta = tipo in TIPOS_BOLETA
    es_exportacion = tipo in TIPOS_EXPORTACION
    doc_id = f"F{folio}T{tipo}"

    documento = etree.Element(NS + raiz_de_tipo(tipo), ID=doc_id)
    enc = _sub(documento, "Encabezado")

    # IdDoc
    iddoc_data = {"TipoDTE": tipo, "Folio": folio, "FchEmis": doc["FchEmis"]}
    for k in (ORDEN_IDDOC_BOLETA if es_boleta else ORDEN_IDDOC):
        if k in doc and k not in iddoc_data:
            iddoc_data[k] = doc[k]
    if es_boleta:
        iddoc_data.setdefault("IndServicio", 3)  # 3 = boleta de venta y servicios
    elif tipo in (33, 34, 43, 46) and "FmaPago" not in iddoc_data:
        iddoc_data["FmaPago"] = 2  # el SII asume 2 (crédito) si no viene; mejor explicitarlo
    _emit_ordenado(_sub(enc, "IdDoc"), iddoc_data, ORDEN_IDDOC_BOLETA if es_boleta else ORDEN_IDDOC)

    # Emisor / Receptor
    emisor = dict(doc["Emisor"])
    if es_boleta:
        # En boletas los tags de emisor se llaman RznSocEmisor / GiroEmisor.
        if "RznSoc" in emisor:
            emisor["RznSocEmisor"] = emisor.pop("RznSoc")
        if "GiroEmis" in emisor:
            emisor["GiroEmisor"] = emisor.pop("GiroEmis")
        emisor.pop("Acteco", None)
    _emit_ordenado(_sub(enc, "Emisor"), emisor, ORDEN_EMISOR_BOLETA if es_boleta else ORDEN_EMISOR)
    receptor = dict(doc["Receptor"])
    if es_boleta:
        receptor.pop("GiroRecep", None)
    _emit_ordenado(_sub(enc, "Receptor"), receptor, ORDEN_RECEPTOR_BOLETA if es_boleta else ORDEN_RECEPTOR)

    # Transporte: va entre Receptor (y RUTSolicita) y Totales. Las boletas no lo tienen.
    if doc.get("Transporte") and not es_boleta:
        _emit_ordenado(_sub(enc, "Transporte"), doc["Transporte"], ORDEN_TRANSPORTE)

    # Totales
    comisiones: list[dict] = []
    if es_exportacion:
        detalle = _completar_detalle_exportacion(doc["Detalle"])
        totales, en_pesos = calcular_totales_exportacion(detalle, doc["Moneda"], doc.get("FmaPagExp"),
                                                         doc.get("DscRcgGlobal"))
        _emit_ordenado(_sub(enc, "Totales"), totales, ORDEN_TOTALES_EXPORTACION)
        if en_pesos:
            _emit_ordenado(_sub(enc, "OtraMoneda"), en_pesos, ORDEN_OTRA_MONEDA)
    else:
        detalle = _completar_detalle(doc["Detalle"])
        if tipo == TIPO_LIQUIDACION:
            comisiones = _completar_comisiones(doc.get("Comisiones") or [])
            totales = calcular_totales_liquidacion(detalle, comisiones)
        else:
            totales = doc.get("Totales") or calcular_totales(detalle, tipo, dsc_rcg_global=doc.get("DscRcgGlobal"))
        if es_boleta:
            totales = {k: v for k, v in totales.items() if k in ORDEN_TOTALES_BOLETA}
        _emit_ordenado(_sub(enc, "Totales"), totales, ORDEN_TOTALES_BOLETA if es_boleta else ORDEN_TOTALES)

    # Detalle
    for it in detalle:
        _emit_ordenado(_sub(documento, "Detalle"), it, ORDEN_DETALLE_BOLETA if es_boleta else ORDEN_DETALLE)

    # Descuentos/recargos globales
    for i, dr in enumerate(doc.get("DscRcgGlobal") or [], start=1):
        d = dict(dr)
        d.setdefault("NroLinDR", i)
        _emit_ordenado(_sub(documento, "DscRcgGlobal"), d, ORDEN_DSCRCG)

    # Referencias
    for i, ref in enumerate(doc.get("Referencia") or [], start=1):
        r = dict(ref)
        r.setdefault("NroLinRef", i)
        _emit_ordenado(_sub(documento, "Referencia"), r, ORDEN_REFERENCIA_BOLETA if es_boleta else ORDEN_REFERENCIA)

    # Comisiones y otros cargos (liquidación factura)
    for c in comisiones:
        _emit_ordenado(_sub(documento, "Comisiones"), c, ORDEN_COMISION)

    return documento, totales, detalle


def construir_dte(doc: dict, caf: CAF, cert: Certificado, timestamp: str | None = None) -> etree._Element:
    """Construye <DTE version="1.0"> = <Documento> (+TED) + <Signature> firmado con el certificado.

    El <DTE> se firma como documento INDEPENDIENTE: solo con xmlns="http://www.sii.cl/SiiDte" en
    ámbito, SIN xmlns:xsi. El SII acepta el sobre (EPR) pero rechaza el documento con "DTE-3-505 Firma
    DTE Incorrecta" si el <DTE>, extraído del sobre, no lleva exactamente los namespaces con que se
    firmó: por eso serializar() repone su xmlns. Para verificarlo hay que aislarlo: ver aislar_dte().
    """
    ts = timestamp or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    dte = etree.Element(NS + "DTE", version="1.0", nsmap={None: SIIDTE_NS})
    documento, totales, detalle = construir_documento(doc)
    dte.append(documento)
    # Indentación legible ANTES de timbrar/firmar (la firma cubre el whitespace del Documento).
    etree.indent(dte, space="  ")
    # TED compacto (sin whitespace interno) + TmstFirma, con tails coherentes con la indentación.
    ted = generar_ted(
        caf=caf,
        rut_emisor=doc["Emisor"]["RUTEmisor"],
        tipo_dte=int(doc["TipoDTE"]),
        folio=int(doc["Folio"]),
        fecha_emision=doc["FchEmis"],
        rut_receptor=doc["Receptor"]["RUTRecep"],
        razon_social_receptor=doc["Receptor"].get("RznSocRecep", ""),
        monto_total=totales["MntTotal"],
        nombre_item_1=detalle[0]["NmbItem"],
        timestamp=ts,
    )
    documento[-1].tail = "\n    "
    documento.append(ted)
    ted.tail = "\n    "
    tmst = _sub(documento, "TmstFirma", ts)
    tmst.tail = "\n  "
    firmar_por_id(parent=dte, referenced=documento, ref_id=documento.get("ID"), cert=cert)
    return dte


def aislar_dte(dte: etree._Element | bytes) -> etree._Element:
    """Copia de un <DTE> como documento independiente, sin el xmlns:xsi heredado del sobre."""
    xml = etree.tostring(dte, with_tail=False) if isinstance(dte, etree._Element) else dte
    return etree.fromstring(xml.replace(f' xmlns:xsi="{XSI_NS}"'.encode("ascii"), b"", 1))


def refirmar_dte(xml: bytes, cert: Certificado, timestamp: str | None = None) -> etree._Element:
    """Vuelve a firmar un <DTE> ya timbrado: mismo folio, contenido y TED; nueva firma y TmstFirma."""
    dte = aislar_dte(xml)
    for firma in dte.findall("{http://www.w3.org/2000/09/xmldsig#}Signature"):
        dte.remove(firma)
    documento = documento_de(dte)
    documento.find(NS + "TmstFirma").text = timestamp or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    firmar_por_id(parent=dte, referenced=documento, ref_id=documento.get("ID"), cert=cert)
    return dte


# -------------------------------------------------------------- sobre
def _caratula(parent: etree._Element, caratula: dict, dtes: Iterable[etree._Element], boleta: bool) -> None:
    car = etree.SubElement(parent, NS + "Caratula", version="1.0")
    _sub(car, "RutEmisor", caratula["RutEmisor"])
    _sub(car, "RutEnvia", caratula["RutEnvia"])
    _sub(car, "RutReceptor", caratula.get("RutReceptor", "60803000-K"))
    _sub(car, "FchResol", caratula["FchResol"])
    _sub(car, "NroResol", caratula["NroResol"])
    _sub(car, "TmstFirmaEnv", caratula.get("TmstFirmaEnv") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    conteo: dict[str, int] = {}
    for d in dtes:
        tipo = d.findtext(f".//{NS}TipoDTE")
        conteo[tipo] = conteo.get(tipo, 0) + 1
    for tipo, n in conteo.items():
        st = _sub(car, "SubTotDTE")
        _sub(st, "TpoDTE", tipo)
        _sub(st, "NroDTE", n)


def _construir_sobre(root_tag: str, xsd: str, dtes: list[etree._Element], caratula: dict,
                     cert: Certificado, set_id: str = "SetDoc") -> etree._Element:
    root = etree.Element(NS + root_tag, nsmap={None: SIIDTE_NS, "xsi": XSI_NS}, version="1.0")
    root.set(f"{{{XSI_NS}}}schemaLocation", f"{SIIDTE_NS} {xsd}")
    setdte = etree.SubElement(root, NS + "SetDTE", ID=set_id)
    _caratula(setdte, caratula, dtes, boleta=(root_tag == "EnvioBOLETA"))
    # Indentar el esqueleto ANTES de insertar los DTE ya firmados: etree.indent() reemplaza el
    # whitespace existente y rompería las firmas de cada <Documento>.
    etree.indent(root, space="  ")
    for d in dtes:
        setdte.append(copy.deepcopy(d))
    for i, child in enumerate(setdte):
        child.tail = "\n    " if i < len(setdte) - 1 else "\n  "
    firmar_por_id(parent=root, referenced=setdte, ref_id=set_id, cert=cert)
    return root


def construir_envio_dte(dtes: list[etree._Element], caratula: dict, cert: Certificado) -> etree._Element:
    """Sobre <EnvioDTE> (facturas, notas, guías, etc.). Máximo 2.000 DTE por envío."""
    if len(dtes) > 2000:
        raise ValueError("Un EnvioDTE admite como máximo 2.000 documentos.")
    return _construir_sobre("EnvioDTE", "EnvioDTE_v10.xsd", dtes, caratula, cert)


def construir_envio_boleta(dtes: list[etree._Element], caratula: dict, cert: Certificado) -> etree._Element:
    """Sobre <EnvioBOLETA> (tipos 39/41). Máximo 500 boletas por envío (recomendado 50)."""
    if len(dtes) > 500:
        raise ValueError("Un EnvioBOLETA admite como máximo 500 boletas.")
    return _construir_sobre("EnvioBOLETA", "EnvioBOLETA_v11.xsd", dtes, caratula, cert)


def serializar(root: etree._Element) -> bytes:
    """XML final en ISO-8859-1 con declaración (primera línea) y root en la segunda, como exige el SII."""
    xml = etree.tostring(root, encoding=ENCODING, xml_declaration=False, pretty_print=False)
    # lxml quita de cada <DTE> el xmlns que ya declara el sobre, pero el DTE se firmó con él. Reponerlo
    # no altera la firma del sobre: la canonicalización descarta las declaraciones redundantes.
    xml = xml.replace(b'<DTE version="1.0">', f'<DTE xmlns="{SIIDTE_NS}" version="1.0">'.encode("ascii"))
    # lxml escribe la declaración con comillas simples; el SII muestra siempre comillas dobles.
    return b'<?xml version="1.0" encoding="ISO-8859-1"?>' + b"\n" + xml
