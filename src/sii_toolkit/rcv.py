"""Registro de Compras y Ventas (RCV) del SII.

El RCV no tiene un web service publicado: es la API JSON que usa el propio portal del SII
(`consdcvinternetui`), autenticada con la cookie TOKEN del canal DTE. Solo existe en PRODUCCION
(www4.sii.cl): en certificacion no hay RCV, asi que siempre se consulta con un token de palena.

    getResumen        -> cuantos documentos hay por tipo en un periodo y estado
    getDetalleCompra  -> los documentos de un tipo (una fila por documento)

Estados del lado de compras:
    REGISTRO    registrados (aceptados o con el plazo de 8 dias vencido)
    PENDIENTE   recibidos y aun dentro del plazo para aceptar o reclamar
    NO_INCLUIR  marcados por el receptor como no incluibles
    RECLAMADO   reclamados por el receptor
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import requests

from .envio import split_rut

HOST_RCV = "www4.sii.cl"
URL_FACADE = f"https://{HOST_RCV}/consdcvinternetui/services/data/facadeService"
NAMESPACE = "cl.sii.sdi.lob.diii.consdcv.data.api.interfaces.FacadeService"
ESTADOS_COMPRA = ("REGISTRO", "PENDIENTE", "NO_INCLUIR", "RECLAMADO")
# Sin un Accept explicito de navegador el servicio responde 500 (RESTEASY001530).
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*"}


# codRespuesta con que el SII contesta un periodo o estado sin documentos: no es un error.
SIN_DATOS = 3


class RcvError(RuntimeError):
    pass


def _llamar(token: str, operacion: str, datos: dict, timeout: int = 60) -> dict:
    cuerpo = {
        "metaData": {
            "namespace": f"{NAMESPACE}/{operacion}",
            "conversationId": token,
            "transactionId": "0",
            "page": None,
        },
        "data": datos,
    }
    try:
        r = requests.post(f"{URL_FACADE}/{operacion}", json=cuerpo,
                          headers={**_HEADERS, "Cookie": f"TOKEN={token}"}, timeout=timeout)
    except requests.RequestException as exc:
        raise RcvError(f"No se pudo conectar con el RCV del SII: {exc}") from exc
    if r.status_code == 401:
        raise RcvError("El SII rechazo el token para el RCV (401): se necesita un token de produccion.")
    if r.status_code != 200:
        raise RcvError(f"El RCV del SII respondio HTTP {r.status_code}.")
    try:
        j = r.json()
    except ValueError as exc:
        raise RcvError("El RCV del SII no respondio JSON.") from exc
    estado = j.get("respEstado") or {}
    if estado.get("codRespuesta") == SIN_DATOS:
        return {**j, "data": []}
    if estado.get("codRespuesta") not in (0, None):
        raise RcvError(f"El RCV del SII respondio error {estado.get('codRespuesta')}: "
                       f"{estado.get('msgeRespuesta') or estado.get('codError')}")
    return j


def _periodo_sii(periodo: str) -> str:
    """'2026-12' -> '202612'"""
    anio, mes = periodo.split("-")
    return f"{int(anio):04d}{int(mes):02d}"


def resumen_compras(token: str, rut_empresa: str, periodo: str, estado: str = "REGISTRO") -> list[dict]:
    """[{tipo_dte, documentos, total}] del periodo en ese estado."""
    return _resumen(token, rut_empresa, periodo, "COMPRA", estado)


def _resumen(token: str, rut_empresa: str, periodo: str, operacion: str, estado: str) -> list[dict]:
    rut, dv = split_rut(rut_empresa)
    j = _llamar(token, "getResumen", {
        "rutEmisor": rut, "dvEmisor": dv, "ptributario": _periodo_sii(periodo),
        "estadoContab": estado, "operacion": operacion, "busquedaInicial": True,
    })
    return [
        {"tipo_dte": int(x["rsmnTipoDocInteger"]), "documentos": int(x.get("rsmnTotDoc") or 0),
         "total": int(x.get("rsmnMntTotal") or 0)}
        for x in (j.get("data") or []) if x.get("rsmnTipoDocInteger") is not None
    ]


def _fecha(texto: str | None) -> str | None:
    """'11/12/2026' -> '2026-12-11'."""
    if not texto:
        return None
    try:
        return datetime.strptime(texto[:10], "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


def _fecha_hora(texto: str | None) -> str | None:
    """'11/12/2026 20:15:19' -> '2026-12-11T20:15:19'."""
    if not texto:
        return None
    try:
        return datetime.strptime(texto, "%d/%m/%Y %H:%M:%S").isoformat()
    except ValueError:
        return None


def _entero(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _fila(x: dict, tipo_dte: int, estado: str) -> dict:
    rut = x.get("detRutDoc")
    return {
        "tipo_dte": tipo_dte,
        "estado": estado,
        "rut_emisor": f"{rut}-{x.get('detDvDoc')}" if rut else None,
        "razon_social": (x.get("detRznSoc") or "").strip(),
        "folio": _entero(x.get("detNroDoc")),
        "fecha_emision": _fecha(x.get("detFchDoc")),
        "fecha_recepcion": _fecha_hora(x.get("detFecRecepcion")),
        "fecha_acuse": _fecha_hora(x.get("detFecAcuse")),
        "fecha_reclamo": _fecha_hora(x.get("detFecReclamado")),
        "monto_exento": _entero(x.get("detMntExe")),
        "monto_neto": _entero(x.get("detMntNeto")),
        "monto_iva": _entero(x.get("detMntIVA")),
        "monto_iva_no_recuperable": _entero(x.get("detMntIVANoRec")),
        # Impuestos adicionales (bebidas, ILA, combustibles...): parte del total que no es neto ni IVA.
        "monto_otros_impuestos": _entero(x.get("totalDtoiMontoImp")),
        "monto_total": _entero(x.get("detMntTotal")),
        "tipo_doc_referencia": _entero(x.get("detTipoDocRef")) or None,
        "folio_referencia": _entero(x.get("detFolioDocRef")) or None,
        "evento_receptor": x.get("detEventoReceptor"),
        "evento_receptor_glosa": x.get("detEventoReceptorLeyenda"),
    }


def detalle_compras(token: str, rut_empresa: str, periodo: str, tipo_dte: int,
                    estado: str = "REGISTRO") -> list[dict]:
    """Los documentos de compra de un tipo, normalizados (ver `_fila`)."""
    rut, dv = split_rut(rut_empresa)
    j = _llamar(token, "getDetalleCompra", {
        "rutEmisor": rut, "dvEmisor": dv, "ptributario": _periodo_sii(periodo),
        "codTipoDoc": str(tipo_dte), "operacion": "COMPRA", "estadoContab": estado,
    })
    return [_fila(x, tipo_dte, estado) for x in (j.get("data") or [])]


def compras_del_periodo(token: str, rut_empresa: str, periodo: str,
                        estados: tuple[str, ...] = ESTADOS_COMPRA) -> list[dict]:
    """Todas las compras del periodo en esos estados: un getResumen por estado y un detalle por tipo."""
    filas: list[dict] = []
    for estado in estados:
        for r in resumen_compras(token, rut_empresa, periodo, estado):
            if r["documentos"]:
                filas.extend(detalle_compras(token, rut_empresa, periodo, r["tipo_dte"], estado))
    return filas


# ------------------------------------------------------------------ ventas
def detalle_ventas(token: str, rut_empresa: str, periodo: str, tipo_dte: int) -> list[dict]:
    """Los documentos de venta de un tipo. En ventas la contraparte es el receptor: `rut_receptor`."""
    rut, dv = split_rut(rut_empresa)
    j = _llamar(token, "getDetalleVenta", {
        "rutEmisor": rut, "dvEmisor": dv, "ptributario": _periodo_sii(periodo),
        "codTipoDoc": str(tipo_dte), "operacion": "VENTA", "estadoContab": "",
    })
    filas = []
    for x in j.get("data") or []:
        f = _fila(x, tipo_dte, "REGISTRO")
        f["rut_receptor"] = f.pop("rut_emisor")
        filas.append(f)
    return filas


def ventas_del_periodo(token: str, rut_empresa: str, periodo: str) -> list[dict]:
    """Todas las ventas del periodo segun el SII: un resumen y un detalle por tipo."""
    filas: list[dict] = []
    for r in _resumen(token, rut_empresa, periodo, "VENTA", "REGISTRO"):
        if r["documentos"]:
            filas.extend(detalle_ventas(token, rut_empresa, periodo, r["tipo_dte"]))
    return filas
