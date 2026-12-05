"""
sii_toolkit — utilidades mínimas para integrarse de forma nativa con el SII (Chile).

Módulos:
  config    : URLs de ambientes (certificación / producción) y constantes.
  certificado: carga de certificado digital (.pfx/.p12) y extracción de llaves.
  firma     : firma XMLDSig (rsa-sha1, c14n inclusiva) tal como la exige el SII.
  ted       : parseo de CAF y generación/verificación del Timbre Electrónico (TED).
  dte       : construcción del XML de un DTE y del sobre EnvioDTE.
  auth      : obtención de semilla y token (SOAP para DTE, REST para boletas).
  envio     : upload de EnvioDTE / EnvioBOLETA y consultas de estado.
  validar   : validación contra los XSD oficiales.
  pdf417    : generación del código de barras PDF417 del TED (opcional).

Dependencias: lxml, cryptography, requests (pdf417gen opcional).
"""
__version__ = "0.1.0"
