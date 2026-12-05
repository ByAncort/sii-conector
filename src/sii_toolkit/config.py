"""URLs y constantes de los ambientes del SII.

Ambientes:
  - certificacion: maullin.sii.cl (DTE, SOAP + upload), apicert/pangal (boletas REST)
  - produccion   : palena.sii.cl  (DTE, SOAP + upload), api/rahue (boletas REST)
"""
from dataclasses import dataclass

# User-Agent: el SII exige que contenga "PROG" para responder en XML (upload) y en la API de boletas.
USER_AGENT = "Mozilla/4.0 (compatible; PROG 1.0; Windows NT)"

# RUT del SII como receptor de los envíos de DTE (Carátula/RutReceptor).
RUT_SII = "60803000-K"

# IDK del CAF por ambiente (identificador de la llave pública del SII que firma el CAF).
CAF_IDK = {"certificacion": 100, "produccion": 300}

SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
SOAP_ENC = "http://schemas.xmlsoap.org/soap/encoding/"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
DSIG_NS = "http://www.w3.org/2000/09/xmldsig#"
SIIDTE_NS = "http://www.sii.cl/SiiDte"
# Namespace del body SOAP en los WSDL reales publicados hoy por el SII (rpc/encoded).
SII_WS_NS = "http://DefaultNamespace"


@dataclass(frozen=True)
class Ambiente:
    nombre: str
    host_dte: str          # maullin.sii.cl | palena.sii.cl
    host_api: str          # apicert.sii.cl | api.sii.cl  (REST boletas: semilla, token, consultas)
    host_api_envio: str    # pangal.sii.cl  | rahue.sii.cl (REST boletas: SOLO envío)
    wsdl_registro_reclamo: str

    # ---- Servicios DTE (SOAP, .jws) ----
    @property
    def ws_crseed(self) -> str:
        return f"https://{self.host_dte}/DTEWS/CrSeed.jws"

    @property
    def ws_gettoken(self) -> str:
        return f"https://{self.host_dte}/DTEWS/GetTokenFromSeed.jws"

    @property
    def ws_queryestup(self) -> str:
        return f"https://{self.host_dte}/DTEWS/QueryEstUp.jws"

    @property
    def ws_queryestdte(self) -> str:
        return f"https://{self.host_dte}/DTEWS/QueryEstDte.jws"

    @property
    def ws_queryestdteav(self) -> str:
        return f"https://{self.host_dte}/DTEWS/services/QueryEstDteAv"

    @property
    def ws_dtecorreo(self) -> str:
        return f"https://{self.host_dte}/DTEWS/services/wsDTECorreo"

    # ---- Upload de DTE / libros / RVD (multipart, cookie TOKEN) ----
    @property
    def url_upload_dte(self) -> str:
        return f"https://{self.host_dte}/cgi_dte/UPL/DTEUpload"

    # ---- API REST boletas ----
    @property
    def api_semilla(self) -> str:
        return f"https://{self.host_api}/recursos/v1/boleta.electronica.semilla"

    @property
    def api_token(self) -> str:
        return f"https://{self.host_api}/recursos/v1/boleta.electronica.token"

    @property
    def api_envio_boleta(self) -> str:
        return f"https://{self.host_api_envio}/recursos/v1/boleta.electronica.envio"

    def api_estado_envio_boleta(self, rut: int, dv: str, trackid: int) -> str:
        return f"https://{self.host_api}/recursos/v1/boleta.electronica.envio/{rut}-{dv}-{trackid}"

    def api_estado_boleta(self, rut: int, dv: str, tipo: int, folio: int) -> str:
        return f"https://{self.host_api}/recursos/v1/boleta.electronica/{rut}-{dv}-{tipo}-{folio}/estado"


CERTIFICACION = Ambiente(
    nombre="certificacion",
    host_dte="maullin.sii.cl",
    host_api="apicert.sii.cl",
    host_api_envio="pangal.sii.cl",
    wsdl_registro_reclamo="https://ws2.sii.cl/WSREGISTRORECLAMODTECERT/registroreclamodteservice?wsdl",
)

PRODUCCION = Ambiente(
    nombre="produccion",
    host_dte="palena.sii.cl",
    host_api="api.sii.cl",
    host_api_envio="rahue.sii.cl",
    wsdl_registro_reclamo="https://ws1.sii.cl/WSREGISTRORECLAMODTE/registroreclamodteservice?wsdl",
)

AMBIENTES = {"certificacion": CERTIFICACION, "produccion": PRODUCCION}


def ambiente(nombre: str) -> Ambiente:
    try:
        return AMBIENTES[nombre]
    except KeyError:
        raise ValueError(f"Ambiente desconocido: {nombre!r}. Use 'certificacion' o 'produccion'.")
