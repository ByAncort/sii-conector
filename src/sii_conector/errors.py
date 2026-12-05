"""Errores de dominio del conector.

Se traducen a respuestas HTTP en main.py. La idea es que el ERP distinga por `codigo`
(estable, legible por maquina) y no por el texto del mensaje.
"""
from __future__ import annotations


class ErrorConector(Exception):
    """Base. `codigo` viaja en el JSON de error; `http` define el status."""

    codigo = "error_conector"
    http = 500

    def __init__(self, mensaje: str, detalle: object = None) -> None:
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.detalle = detalle

    def as_dict(self) -> dict:
        d: dict = {"error": self.codigo, "mensaje": self.mensaje}
        if self.detalle is not None:
            d["detalle"] = self.detalle
        return d


class NoEncontrado(ErrorConector):
    codigo = "no_encontrado"
    http = 404


class SolicitudInvalida(ErrorConector):
    codigo = "solicitud_invalida"
    http = 422


class SinFolios(ErrorConector):
    """No hay folios disponibles para (empresa, tipo): hay que pedir CAF al SII."""

    codigo = "sin_folios"
    http = 409


class ConfiguracionInvalida(ErrorConector):
    codigo = "configuracion_invalida"
    http = 409


class ErrorValidacionSii(ErrorConector):
    """El XML no pasa los chequeos previos o los XSD oficiales: nunca se envia al SII."""

    codigo = "validacion_sii"
    http = 422


class LimiteDeTasa(ErrorConector):
    """El cliente envia requests mas rapido que su plan. Reintentable: trae `Retry-After`."""

    codigo = "limite_de_tasa"
    http = 429

    def __init__(self, mensaje: str, espera: float, detalle: object = None) -> None:
        super().__init__(mensaje, detalle)
        self.espera = max(1, int(espera + 0.999))


class CuotaExcedida(ErrorConector):
    """El cliente agoto su cuota del periodo (o su tope de empresas). No es reintentable hoy."""

    codigo = "cuota_excedida"
    http = 429


class ErrorSii(ErrorConector):
    """El SII respondio con error (upload, token, consulta) o no respondio."""

    codigo = "error_sii"
    http = 502
