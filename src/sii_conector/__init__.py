"""Conector SII (Chile): puente entre un sistema de negocio y el Servicio de Impuestos Internos.

Capas:
    api/        FastAPI: contrato HTTP que consume el ERP/POS.
    services/   reglas del puente: folios, emision, sobres, estados, RVD, tokens.
    models.py   persistencia (el XML firmado es la fuente de verdad).
    sii_toolkit import del toolkit de bajo nivel (XML, TED, XMLDSig, SOAP/REST del SII).
"""

__version__ = "0.1.0"
