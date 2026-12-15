"""Otros documentos electrónicos que se envían al SII o se intercambian con contribuyentes.

  * RVD / Consumo de Folios (ConsumoFolios)  -> diario, obligatorio para emisores de boletas 39/41.
      Se sube por el MISMO upload de DTE (maullin/palena /cgi_dte/UPL/DTEUpload).
  * RespuestaDTE (intercambio B2B)           -> acuse de recibo de un EnvioDTE recibido (RecepcionEnvio)
      o aceptación/rechazo comercial (ResultadoDTE). Se envía por correo al emisor, y en la etapa de
      "Intercambio" de la certificación a SII_dte_intercambio@sii.cl.
  * EnvioRecibos (Ley 19.983)                -> recibo de mercaderías/servicios.
  * LibroGuia (Libro de Guías de Despacho)   -> solo a requerimiento del SII (lleva su folio de
      notificación) y en la certificación. Se sube por el mismo DTEUpload.

Todos se firman con XMLDSig referenciando el ID del elemento interior (igual que EnvioDTE/SetDTE).
"""
from __future__ import annotations

from datetime import datetime

from lxml import etree

from .certificado import Certificado
from .config import SIIDTE_NS, XSI_NS
from .firma import firmar_por_id

NS = f"{{{SIIDTE_NS}}}"


def _root(tag: str, xsd: str) -> etree._Element:
    root = etree.Element(NS + tag, nsmap={None: SIIDTE_NS, "xsi": XSI_NS}, version="1.0")
    root.set(f"{{{XSI_NS}}}schemaLocation", f"{SIIDTE_NS} {xsd}")
    return root


def _sub(parent, tag, text=None):
    el = etree.SubElement(parent, NS + tag)
    if text is not None:
        el.text = str(text)
    return el


def _finalizar(root: etree._Element, referenced: etree._Element, cert: Certificado) -> bytes:
    etree.indent(root, space="  ")
    firmar_por_id(parent=root, referenced=referenced, ref_id=referenced.get("ID"), cert=cert)
    xml = etree.tostring(root, encoding="ISO-8859-1", xml_declaration=False)
    return b'<?xml version="1.0" encoding="ISO-8859-1"?>' + b"\n" + xml


# ------------------------------------------------------------------ RVD (ex RCOF)
def construir_rvd(caratula: dict, resumenes: list[dict], cert: Certificado, doc_id: str = "RVD") -> bytes:
    """Resumen de Ventas Diarias.

    caratula = {RutEmisor, RutEnvia, FchResol, NroResol, FchInicio, FchFinal, SecEnvio(=1, 2 si corrige...),
                Correlativo?}
    resumenes = [{TipoDocumento: 39, MntNeto, MntIva, TasaIVA: 19, MntExento?, MntTotal,
                  FoliosEmitidos, FoliosAnulados, FoliosUtilizados,
                  RangoUtilizados: [(ini, fin), ...], RangoAnulados: [(ini, fin), ...]}, ...]
    Si no hubo ventas igual se envía, con cantidades y montos en 0 (sin rangos).
    """
    root = _root("ConsumoFolios", "ConsumoFolio_v10.xsd")
    doc = etree.SubElement(root, NS + "DocumentoConsumoFolios", ID=doc_id)
    car = etree.SubElement(doc, NS + "Caratula", version="1.0")
    for k in ("RutEmisor", "RutEnvia", "FchResol", "NroResol", "FchInicio", "FchFinal"):
        _sub(car, k, caratula[k])
    if caratula.get("Correlativo") is not None:
        _sub(car, "Correlativo", caratula["Correlativo"])
    _sub(car, "SecEnvio", caratula.get("SecEnvio", 1))
    _sub(car, "TmstFirmaEnv", caratula.get("TmstFirmaEnv") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    for r in resumenes:
        res = _sub(doc, "Resumen")
        _sub(res, "TipoDocumento", r["TipoDocumento"])
        for k in ("MntNeto", "MntIva", "TasaIVA", "MntExento"):
            if r.get(k) is not None:
                _sub(res, k, r[k])
        _sub(res, "MntTotal", r["MntTotal"])
        _sub(res, "FoliosEmitidos", r["FoliosEmitidos"])
        _sub(res, "FoliosAnulados", r.get("FoliosAnulados", 0))
        _sub(res, "FoliosUtilizados", r.get("FoliosUtilizados", r["FoliosEmitidos"] + r.get("FoliosAnulados", 0)))
        for ini, fin in r.get("RangoUtilizados", []):
            rg = _sub(res, "RangoUtilizados")
            _sub(rg, "Inicial", ini)
            _sub(rg, "Final", fin)
        for ini, fin in r.get("RangoAnulados", []):
            rg = _sub(res, "RangoAnulados")
            _sub(rg, "Inicial", ini)
            _sub(rg, "Final", fin)
    return _finalizar(root, doc, cert)


# ------------------------------------------------------------------ Libro de Guías de Despacho
def construir_libro_guia(caratula: dict, resumen: dict, detalles: list[dict], cert: Certificado,
                         doc_id: str = "LibroGuia") -> bytes:
    """Libro de Guías de Despacho (LibroGuia_v10).

    caratula = {RutEmisorLibro, RutEnvia, PeriodoTributario (AAAA-MM), FchResol, NroResol,
                FolioNotificacion, TipoEnvio? (TOTAL por omisión)}
    resumen  = {TotFolAnulado?, TotGuiaAnulada?, TotGuiaVenta, TotMntGuiaVta,
                TotTraslado: [{TpoTraslado, CantGuia, MntGuia?}, ...]}
    detalles = [{Folio, Anulado?, TpoOper?, FchDoc?, RUTDoc?, RznSoc?, MntNeto?, TasaImp?, IVA?,
                 MntTotal?, TpoDocRef?, FolioDocRef?, FchDocRef?}, ...]
    El SII solo acepta TipoLibro ESPECIAL: el libro se envía cuando lo pide (FolioNotificacion).
    """
    root = _root("LibroGuia", "LibroGuia_v10.xsd")
    env = etree.SubElement(root, NS + "EnvioLibro", ID=doc_id)
    car = _sub(env, "Caratula")
    for k in ("RutEmisorLibro", "RutEnvia", "PeriodoTributario", "FchResol", "NroResol"):
        _sub(car, k, caratula[k])
    _sub(car, "TipoLibro", "ESPECIAL")
    _sub(car, "TipoEnvio", caratula.get("TipoEnvio", "TOTAL"))
    _sub(car, "FolioNotificacion", caratula["FolioNotificacion"])

    res = _sub(env, "ResumenPeriodo")
    for k in ("TotFolAnulado", "TotGuiaAnulada"):
        if resumen.get(k):
            _sub(res, k, resumen[k])
    _sub(res, "TotGuiaVenta", resumen.get("TotGuiaVenta", 0))
    _sub(res, "TotMntGuiaVta", resumen.get("TotMntGuiaVta", 0))
    for t in resumen.get("TotTraslado", []):
        tt = _sub(res, "TotTraslado")
        _sub(tt, "TpoTraslado", t["TpoTraslado"])
        _sub(tt, "CantGuia", t["CantGuia"])
        if t.get("MntGuia") is not None:
            _sub(tt, "MntGuia", t["MntGuia"])

    orden = ("Folio", "Anulado", "Operacion", "TpoOper", "FchDoc", "RUTDoc", "RznSoc", "MntNeto",
             "TasaImp", "IVA", "MntTotal", "MntModificado", "TpoDocRef", "FolioDocRef", "FchDocRef")
    for d in detalles:
        det = _sub(env, "Detalle")
        for k in orden:
            if d.get(k) is not None:
                _sub(det, k, d[k])
    _sub(env, "TmstFirma", caratula.get("TmstFirma") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    return _finalizar(root, env, cert)


# ------------------------------------------------------------------ Libro de Compras y Ventas (IECV)
ORDEN_CV_DETALLE = ("TpoDoc", "Emisor", "IndFactCompra", "NroDoc", "Anulado", "Operacion", "TpoImp", "TasaImp",
                    "NumInt", "IndServicio", "IndSinCosto", "FchDoc", "CdgSIISucur", "RUTDoc", "RznSoc",
                    "TpoDocRef", "FolioDocRef", "MntExe", "MntNeto", "MntIVA", "MntActivoFijo",
                    "MntIVAActivoFijo", "IVANoRec", "IVAUsoComun", "IVAFueraPlazo", "IVAPropio", "IVATerceros",
                    "Ley18211", "OtrosImp", "MntSinCred", "IVARetTotal", "IVARetParcial", "CredEC", "DepEnvase",
                    "MntTotal", "IVANoRetenido", "MntNoFact", "MntPeriodo")


def _entero(v) -> int:
    return int(v or 0)


def monto_total_cv(d: dict) -> int:
    """MntTotal de una línea del libro cuando no viene: exento + neto + IVA (recuperable, de uso común
    y no recuperable) + otros impuestos que no son retenciones de IVA, menos el IVA retenido."""
    otros = sum(_entero(o.get("MntImp")) for o in d.get("OtrosImp") or [] if int(o["CodImp"]) not in (15,))
    return (_entero(d.get("MntExe")) + _entero(d.get("MntNeto")) + _entero(d.get("MntIVA"))
            + _entero(d.get("IVAUsoComun")) + sum(_entero(x.get("MntIVANoRec")) for x in d.get("IVANoRec") or [])
            + otros - _entero(d.get("IVARetTotal")) - _entero(d.get("IVARetParcial")))


def totales_cv(detalles: list[dict], fct_prop: float | None = None) -> list[dict]:
    """Resumen del período por tipo de documento (TotalesPeriodo), calculado del detalle."""
    por_tipo: dict[int, dict] = {}
    for d in detalles:
        t = por_tipo.setdefault(int(d["TpoDoc"]), {
            "TpoDoc": int(d["TpoDoc"]), "TotDoc": 0, "TotAnulado": 0, "TotOpExe": 0, "TotMntExe": 0,
            "TotMntNeto": 0, "TotOpIVARec": 0, "TotMntIVA": 0, "TotIVANoRec": {}, "TotOpIVAUsoComun": 0,
            "TotIVAUsoComun": 0, "TotOtrosImp": {}, "TotOpIVARetTotal": 0, "TotIVARetTotal": 0, "TotMntTotal": 0})
        if d.get("Anulado"):
            t["TotAnulado"] += 1
            continue
        t["TotDoc"] += 1
        if _entero(d.get("MntExe")):
            t["TotOpExe"] += 1
        t["TotMntExe"] += _entero(d.get("MntExe"))
        t["TotMntNeto"] += _entero(d.get("MntNeto"))
        if _entero(d.get("MntIVA")):
            t["TotOpIVARec"] += 1
        t["TotMntIVA"] += _entero(d.get("MntIVA"))
        for x in d.get("IVANoRec") or []:
            acc = t["TotIVANoRec"].setdefault(int(x["CodIVANoRec"]), [0, 0])
            acc[0] += 1
            acc[1] += _entero(x["MntIVANoRec"])
        if _entero(d.get("IVAUsoComun")):
            t["TotOpIVAUsoComun"] += 1
            t["TotIVAUsoComun"] += _entero(d.get("IVAUsoComun"))
        for o in d.get("OtrosImp") or []:
            t["TotOtrosImp"][int(o["CodImp"])] = t["TotOtrosImp"].get(int(o["CodImp"]), 0) + _entero(o["MntImp"])
        if _entero(d.get("IVARetTotal")):
            t["TotOpIVARetTotal"] += 1
            t["TotIVARetTotal"] += _entero(d.get("IVARetTotal"))
        t["TotMntTotal"] += _entero(d.get("MntTotal")) if d.get("MntTotal") is not None else monto_total_cv(d)

    salida = []
    for tipo in sorted(por_tipo):
        t = por_tipo[tipo]
        r: list[tuple[str, object]] = [("TpoDoc", tipo), ("TotDoc", t["TotDoc"])]
        if t["TotAnulado"]:
            r.append(("TotAnulado", t["TotAnulado"]))
        if t["TotOpExe"]:
            r.append(("TotOpExe", t["TotOpExe"]))
        r += [("TotMntExe", t["TotMntExe"]), ("TotMntNeto", t["TotMntNeto"])]
        if t["TotOpIVARec"]:
            r.append(("TotOpIVARec", t["TotOpIVARec"]))
        r.append(("TotMntIVA", t["TotMntIVA"]))
        for cod, (ops, monto) in sorted(t["TotIVANoRec"].items()):
            r.append(("TotIVANoRec", [("CodIVANoRec", cod), ("TotOpIVANoRec", ops), ("TotMntIVANoRec", monto)]))
        if t["TotOpIVAUsoComun"]:
            if fct_prop is None:
                raise ValueError("Hay IVA de uso común: falta el factor de proporcionalidad (FctProp).")
            r += [("TotOpIVAUsoComun", t["TotOpIVAUsoComun"]), ("TotIVAUsoComun", t["TotIVAUsoComun"]),
                  ("FctProp", f"{fct_prop:.3f}"),
                  ("TotCredIVAUsoComun", int(round(t["TotIVAUsoComun"] * fct_prop)))]
        for cod, monto in sorted(t["TotOtrosImp"].items()):
            r.append(("TotOtrosImp", [("CodImp", cod), ("TotMntImp", monto)]))
        if t["TotOpIVARetTotal"]:
            r += [("TotOpIVARetTotal", t["TotOpIVARetTotal"]), ("TotIVARetTotal", t["TotIVARetTotal"])]
        r.append(("TotMntTotal", t["TotMntTotal"]))
        salida.append(r)
    return salida


def construir_libro_cv(caratula: dict, detalles: list[dict], cert: Certificado, fct_prop: float | None = None,
                       doc_id: str = "LibroCV") -> bytes:
    """Libro de Compras o de Ventas (LibroCV_v10).

    caratula = {RutEmisorLibro, RutEnvia, PeriodoTributario (AAAA-MM), FchResol, NroResol,
                TipoOperacion (COMPRA|VENTA), TipoLibro (ESPECIAL por omisión), TipoEnvio (TOTAL),
                FolioNotificacion (obligatorio en ESPECIAL)}
    detalles = [{TpoDoc, NroDoc, TasaImp?, FchDoc, RUTDoc, RznSoc?, TpoDocRef?, FolioDocRef?, MntExe?,
                 MntNeto?, MntIVA?, IVANoRec: [{CodIVANoRec, MntIVANoRec}]?, IVAUsoComun?,
                 OtrosImp: [{CodImp, TasaImp, MntImp}]?, IVARetTotal?, MntTotal?}, ...]
    El resumen del período se calcula del detalle. `fct_prop` es el factor de proporcionalidad del
    IVA de uso común (libro de compras).
    """
    root = _root("LibroCompraVenta", "LibroCV_v10.xsd")
    env = etree.SubElement(root, NS + "EnvioLibro", ID=doc_id)
    car = _sub(env, "Caratula")
    for k in ("RutEmisorLibro", "RutEnvia", "PeriodoTributario", "FchResol", "NroResol", "TipoOperacion"):
        _sub(car, k, caratula[k])
    tipo_libro = caratula.get("TipoLibro", "ESPECIAL")
    _sub(car, "TipoLibro", tipo_libro)
    _sub(car, "TipoEnvio", caratula.get("TipoEnvio", "TOTAL"))
    if caratula.get("FolioNotificacion"):
        _sub(car, "FolioNotificacion", caratula["FolioNotificacion"])
    elif tipo_libro == "ESPECIAL":
        raise ValueError("Un libro ESPECIAL lleva el folio de la notificación del SII (FolioNotificacion).")

    res = _sub(env, "ResumenPeriodo")
    for fila in totales_cv(detalles, fct_prop):
        tp = _sub(res, "TotalesPeriodo")
        for k, v in fila:
            if isinstance(v, list):
                sub = _sub(tp, k)
                for k2, v2 in v:
                    _sub(sub, k2, v2)
            else:
                _sub(tp, k, v)

    for d in detalles:
        d = dict(d)
        if d.get("MntTotal") is None and not d.get("Anulado"):
            d["MntTotal"] = monto_total_cv(d)
        det = _sub(env, "Detalle")
        for k in ORDEN_CV_DETALLE:
            v = d.get(k)
            if v is None or v == []:
                continue
            if k == "IVANoRec":
                for x in v:
                    n = _sub(det, "IVANoRec")
                    _sub(n, "CodIVANoRec", x["CodIVANoRec"])
                    _sub(n, "MntIVANoRec", x["MntIVANoRec"])
            elif k == "OtrosImp":
                for x in v:
                    n = _sub(det, "OtrosImp")
                    _sub(n, "CodImp", x["CodImp"])
                    if x.get("TasaImp") is not None:
                        _sub(n, "TasaImp", x["TasaImp"])
                    _sub(n, "MntImp", x["MntImp"])
            else:
                _sub(det, k, v)
    _sub(env, "TmstFirma", caratula.get("TmstFirma") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    return _finalizar(root, env, cert)


# ------------------------------------------------------------------ Intercambio: RespuestaDTE
ESTADO_RECEP_ENV = {0: "Envio Recibido Conforme", 1: "Envio Rechazado - Error de Schema",
                    2: "Envio Rechazado - Error de Firma", 3: "Envio Rechazado - RUT Receptor No Corresponde",
                    90: "Envio Rechazado - Archivo Repetido", 91: "Envio Rechazado - Archivo Ilegible",
                    99: "Envio Rechazado - Otros"}
ESTADO_RECEP_DTE = {0: "DTE Recibido OK", 1: "DTE No Recibido - Error de Firma", 2: "DTE No Recibido - Error en RUT Emisor",
                    3: "DTE No Recibido - Error en RUT Receptor", 4: "DTE No Recibido - DTE Repetido",
                    99: "DTE No Recibido - Otros"}
ESTADO_RESULTADO_DTE = {0: "DTE Aceptado OK", 1: "DTE Aceptado con Discrepancia", 2: "DTE Rechazado"}


def construir_respuesta_recepcion(caratula: dict, envios: list[dict], cert: Certificado, res_id: str = "Resp1") -> bytes:
    """Acuse de recibo de uno o más EnvioDTE recibidos (zona RecepcionEnvio).

    caratula = {RutResponde, RutRecibe, IdRespuesta, NmbContacto?, FonoContacto?, MailContacto?}
    envios = [{NmbEnvio, FchRecep, CodEnvio, EnvioDTEID, Digest?, RutEmisor, RutReceptor, EstadoRecepEnv,
               RecepEnvGlosa?, NroDTE, RecepcionDTE: [{TipoDTE, Folio, FchEmis, RUTEmisor, RUTRecep, MntTotal,
               EstadoRecepDTE, RecepDTEGlosa?}]}]
    """
    root = _root("RespuestaDTE", "RespuestaEnvioDTE_v10.xsd")
    res = etree.SubElement(root, NS + "Resultado", ID=res_id)
    _caratula_respuesta(res, caratula, len(envios))
    for e in envios:
        re_ = _sub(res, "RecepcionEnvio")
        for k in ("NmbEnvio", "FchRecep", "CodEnvio", "EnvioDTEID"):
            _sub(re_, k, e[k])
        if e.get("Digest"):
            _sub(re_, "Digest", e["Digest"])
        for k in ("RutEmisor", "RutReceptor"):
            if e.get(k):
                _sub(re_, k, e[k])
        estado = int(e["EstadoRecepEnv"])
        _sub(re_, "EstadoRecepEnv", estado)
        _sub(re_, "RecepEnvGlosa", e.get("RecepEnvGlosa") or ESTADO_RECEP_ENV[estado])
        if e.get("NroDTE") is not None:
            _sub(re_, "NroDTE", e["NroDTE"])
        for d in e.get("RecepcionDTE", []):
            rd = _sub(re_, "RecepcionDTE")
            for k in ("TipoDTE", "Folio", "FchEmis", "RUTEmisor", "RUTRecep", "MntTotal"):
                _sub(rd, k, d[k])
            est = int(d["EstadoRecepDTE"])
            _sub(rd, "EstadoRecepDTE", est)
            _sub(rd, "RecepDTEGlosa", d.get("RecepDTEGlosa") or ESTADO_RECEP_DTE[est])
    return _finalizar(root, res, cert)


def construir_respuesta_resultado(caratula: dict, documentos: list[dict], cert: Certificado, res_id: str = "Res1") -> bytes:
    """Aceptación / rechazo comercial de DTE (zona ResultadoDTE).

    documentos = [{TipoDTE, Folio, FchEmis, RUTEmisor, RUTRecep, MntTotal, CodEnvio, EstadoDTE (0/1/2),
                   EstadoDTEGlosa?, CodRchDsc?}]
    """
    root = _root("RespuestaDTE", "RespuestaEnvioDTE_v10.xsd")
    res = etree.SubElement(root, NS + "Resultado", ID=res_id)
    _caratula_respuesta(res, caratula, len(documentos))
    for d in documentos:
        rd = _sub(res, "ResultadoDTE")
        for k in ("TipoDTE", "Folio", "FchEmis", "RUTEmisor", "RUTRecep", "MntTotal", "CodEnvio"):
            _sub(rd, k, d[k])
        est = int(d["EstadoDTE"])
        _sub(rd, "EstadoDTE", est)
        _sub(rd, "EstadoDTEGlosa", d.get("EstadoDTEGlosa") or ESTADO_RESULTADO_DTE[est])
        if d.get("CodRchDsc"):
            _sub(rd, "CodRchDsc", d["CodRchDsc"])
    return _finalizar(root, res, cert)


def _caratula_respuesta(res: etree._Element, caratula: dict, nro_detalles: int) -> None:
    car = etree.SubElement(res, NS + "Caratula", version="1.0")
    _sub(car, "RutResponde", caratula["RutResponde"])
    _sub(car, "RutRecibe", caratula["RutRecibe"])
    _sub(car, "IdRespuesta", caratula.get("IdRespuesta", 1))
    _sub(car, "NroDetalles", nro_detalles)
    for k in ("NmbContacto", "FonoContacto", "MailContacto"):
        if caratula.get(k):
            _sub(car, k, caratula[k])
    _sub(car, "TmstFirmaResp", caratula.get("TmstFirmaResp") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))


# ------------------------------------------------------------------ Recibo mercaderías (Ley 19.983)
def construir_envio_recibos(caratula: dict, recibos: list[dict], cert: Certificado, set_id: str = "SetRecibos1") -> bytes:
    """EnvioRecibos: cada <Recibo> lleva <DocumentoRecibo ID> firmado individualmente y luego el conjunto.

    recibos = [{TipoDoc, Folio, FchEmis, RUTEmisor, RUTRecep, MntTotal, Recinto, RutFirma, Declaracion?}]
    Declaración legal por defecto (Ley 19.983 art. 4 y 5).
    """
    declaracion = ("El acuse de recibo que se declara en este acto, de acuerdo a lo dispuesto en la letra b) del Art. 4, "
                   "y la letra c) del Art. 5 de la Ley 19.983, acredita que la entrega de mercaderias o servicio(s) "
                   "prestado(s) ha(n) sido recibido(s).")
    root = _root("EnvioRecibos", "EnvioRecibos_v10.xsd")
    setr = etree.SubElement(root, NS + "SetRecibos", ID=set_id)
    car = etree.SubElement(setr, NS + "Caratula", version="1.0")
    _sub(car, "RutResponde", caratula["RutResponde"])
    _sub(car, "RutRecibe", caratula["RutRecibe"])
    for k in ("NmbContacto", "FonoContacto", "MailContacto"):
        if caratula.get(k):
            _sub(car, k, caratula[k])
    _sub(car, "TmstFirmaEnv", caratula.get("TmstFirmaEnv") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    for i, r in enumerate(recibos, start=1):
        rec = etree.SubElement(setr, NS + "Recibo", version="1.0")
        doc = etree.SubElement(rec, NS + "DocumentoRecibo", ID=f"Recibo{i}")
        for k in ("TipoDoc", "Folio", "FchEmis", "RUTEmisor", "RUTRecep", "MntTotal", "Recinto", "RutFirma"):
            _sub(doc, k, r[k])
        _sub(doc, "Declaracion", r.get("Declaracion") or declaracion)
        _sub(doc, "TmstFirmaRecibo", r.get("TmstFirmaRecibo") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    etree.indent(root, space="  ")
    for rec in setr.findall(NS + "Recibo"):
        doc = rec.find(NS + "DocumentoRecibo")
        firmar_por_id(parent=rec, referenced=doc, ref_id=doc.get("ID"), cert=cert)
    firmar_por_id(parent=root, referenced=setr, ref_id=set_id, cert=cert)
    xml = etree.tostring(root, encoding="ISO-8859-1", xml_declaration=False)
    return b'<?xml version="1.0" encoding="ISO-8859-1"?>' + b"\n" + xml
