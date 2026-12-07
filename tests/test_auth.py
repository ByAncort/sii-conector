"""Respuestas SOAP del SII (getSeed / getToken): la glosa tiene que llegar legible.

El .jws devuelve el XML de la respuesta como texto escapado dentro del SOAP, con su propia
declaración (encoding="ISO-8859-1"). Re-codificar ese texto y dejar que la declaración lo
decodificara otra vez rompía las tildes: "XML Inválido" llegaba como "XML InvÃ¡lido".
"""
from __future__ import annotations

from sii_toolkit import auth

GLOSA = "XML Inválido, elemento Certificate no existe, función getCertificado"

SOAP = f"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">
<soapenv:Body><ns1:getTokenResponse xmlns:ns1="http://DefaultNamespace"><getTokenReturn>\
&lt;?xml version="1.0" encoding="ISO-8859-1"?&gt;&lt;SII:RESPUESTA xmlns:SII="http://www.sii.cl/XMLSchema"&gt;\
&lt;SII:RESP_HDR&gt;&lt;ESTADO&gt;10&lt;/ESTADO&gt;&lt;GLOSA&gt;{GLOSA}&lt;/GLOSA&gt;&lt;/SII:RESP_HDR&gt;\
&lt;/SII:RESPUESTA&gt;</getTokenReturn></ns1:getTokenResponse></soapenv:Body></soapenv:Envelope>"""


class RespuestaFalsa:
    status_code = 200
    text = SOAP
    content = SOAP.encode("utf-8")

    def raise_for_status(self) -> None:
        pass


def test_las_tildes_de_la_glosa_del_sii_llegan_intactas(monkeypatch):
    monkeypatch.setattr(auth.requests, "post", lambda *_a, **_k: RespuestaFalsa())

    resp = auth.soap_call("https://sii.test/GetTokenFromSeed.jws", "getToken", reintentos=1)

    assert auth._estado(resp) == ("10", GLOSA)
