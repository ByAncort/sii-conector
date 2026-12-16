"""Código de Autorización de Folios (CAF) y Timbre Electrónico del DTE (TED).

Estructura del archivo de folios que entrega el SII (Instructivo técnico, Anexo 1):

    <AUTORIZACION>
      <CAF version="1.0">
        <DA> RE, RS, TD, RNG(D,H), FA, RSAPK(M,E), IDK </DA>
        <FRMA algoritmo="SHA1withRSA">firma del SII sobre DA</FRMA>
      </CAF>
      <RSASK>-----BEGIN RSA PRIVATE KEY----- ... </RSASK>   (llave privada para timbrar)
      <RSAPUBK>-----BEGIN PUBLIC KEY----- ... </RSAPUBK>    (misma llave pública que RSAPK)
    </AUTORIZACION>

Timbre (Anexo 2):

    <TED version="1.0">
      <DD> RE, TD, F, FE, RR, RSR, MNT, IT1, CAF(tal cual), TSTED </DD>
      <FRMT algoritmo="SHA1withRSA">firma RSA/SHA1 (PKCS#1) de <DD>...</DD> aplanado</FRMT>
    </TED>

El digest de FRMT se calcula sobre el string <DD>...</DD> SIN saltos de línea ni espacios entre
tags, codificado ISO-8859-1, con el CAF incluido exactamente como lo entregó el SII.
"""
from __future__ import annotations

import base64
import copy
from dataclasses import dataclass
from datetime import datetime

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from lxml import etree

from .config import SIIDTE_NS

ENCODING = "ISO-8859-1"


def _strip_ws(el: etree._Element) -> None:
    """Elimina whitespace entre tags (text/tail sólo-blanco) de todo el subárbol."""
    for e in el.iter():
        if e.text is not None and not e.text.strip() and len(e):
            e.text = None
        if e.tail is not None and not e.tail.strip():
            e.tail = None


@dataclass
class CAF:
    xml: etree._Element           # nodo <CAF> (sin namespace) tal cual vino del SII
    private_key: rsa.RSAPrivateKey
    public_key: rsa.RSAPublicKey

    @classmethod
    def desde_archivo(cls, ruta: str) -> CAF:
        with open(ruta, "rb") as fh:
            return cls.desde_bytes(fh.read())

    @classmethod
    def desde_bytes(cls, data: bytes) -> CAF:
        parser = etree.XMLParser(remove_blank_text=False)
        root = etree.fromstring(data, parser)
        if root.tag != "AUTORIZACION":
            raise ValueError("El archivo no es una AUTORIZACION de folios del SII.")
        caf = root.find("CAF")
        rsask = root.findtext("RSASK").strip().encode("ascii")
        rsapubk = root.findtext("RSAPUBK").strip().encode("ascii")
        priv = serialization.load_pem_private_key(rsask, password=None)
        pub = serialization.load_pem_public_key(rsapubk)
        return cls(xml=caf, private_key=priv, public_key=pub)

    # ----------------------------------------------------------------- datos
    @property
    def rut_emisor(self) -> str:
        return self.xml.findtext("DA/RE")

    @property
    def razon_social(self) -> str:
        return self.xml.findtext("DA/RS")

    @property
    def tipo_dte(self) -> int:
        return int(self.xml.findtext("DA/TD"))

    @property
    def folio_desde(self) -> int:
        return int(self.xml.findtext("DA/RNG/D"))

    @property
    def folio_hasta(self) -> int:
        return int(self.xml.findtext("DA/RNG/H"))

    @property
    def fecha_autorizacion(self) -> str:
        return self.xml.findtext("DA/FA")

    @property
    def idk(self) -> int:
        return int(self.xml.findtext("DA/IDK"))

    @property
    def ambiente(self) -> str:
        return {100: "certificacion", 300: "produccion"}.get(self.idk, f"desconocido(IDK={self.idk})")

    def contiene(self, folio: int) -> bool:
        return self.folio_desde <= folio <= self.folio_hasta

    def verificar_par_llaves(self) -> bool:
        """Comprueba que RSASK y RSAPK/RSAPUBK sean el mismo par (paso 1.4 del instructivo)."""
        msg = b"prueba de llaves CAF"
        sig = self.private_key.sign(msg, padding.PKCS1v15(), hashes.SHA1())
        try:
            self.public_key.verify(sig, msg, padding.PKCS1v15(), hashes.SHA1())
        except Exception:  # noqa: BLE001
            return False
        # Además, la llave pública del PEM debe coincidir con RSAPK(M,E) del CAF.
        m = int.from_bytes(base64.b64decode(self.xml.findtext("DA/RSAPK/M")), "big")
        e = int.from_bytes(base64.b64decode(self.xml.findtext("DA/RSAPK/E")), "big")
        nums = self.public_key.public_numbers()
        return nums.n == m and nums.e == e

    def vigente_para_emitir(self, hoy: datetime | None = None, meses: int = 6) -> bool:
        """Desde 2019 el SII considera vencidos los CAF con más de 6 meses (Res. 80/2014 y siguientes).
        Devuelve False si la fecha de autorización es más antigua que `meses`."""
        from datetime import timedelta
        hoy = hoy or datetime.now()
        fa = datetime.strptime(self.fecha_autorizacion, "%Y-%m-%d")
        return fa + timedelta(days=30 * meses) >= hoy

    def firmar(self, data: bytes) -> bytes:
        return self.private_key.sign(data, padding.PKCS1v15(), hashes.SHA1())


def _texto_ted(valor: str, largo: int) -> str:
    """Trunca a `largo` caracteres (RSR e IT1 max 40) y garantiza que sea representable en ISO-8859-1."""
    v = (valor or "")[:largo]
    return v.encode(ENCODING, "replace").decode(ENCODING)


def generar_ted(
    caf: CAF,
    rut_emisor: str,
    tipo_dte: int,
    folio: int,
    fecha_emision: str,          # AAAA-MM-DD
    rut_receptor: str,
    razon_social_receptor: str,
    monto_total: int | str,        # con decimales en los documentos de exportación
    nombre_item_1: str,
    timestamp: str | None = None,  # AAAA-MM-DDTHH:MM:SS
) -> etree._Element:
    """Construye y firma el <TED> (elemento en el namespace SiiDte, listo para insertar en <Documento>)."""
    if caf.tipo_dte != tipo_dte:
        raise ValueError(f"El CAF es del tipo {caf.tipo_dte}, no {tipo_dte}.")
    if not caf.contiene(folio):
        raise ValueError(f"El folio {folio} está fuera del rango del CAF ({caf.folio_desde}-{caf.folio_hasta}).")
    if caf.rut_emisor != rut_emisor:
        raise ValueError(f"El CAF pertenece a {caf.rut_emisor}, no a {rut_emisor}.")

    ns = f"{{{SIIDTE_NS}}}"
    ted = etree.Element(ns + "TED", version="1.0")
    dd = etree.SubElement(ted, ns + "DD")
    etree.SubElement(dd, ns + "RE").text = rut_emisor
    etree.SubElement(dd, ns + "TD").text = str(tipo_dte)
    etree.SubElement(dd, ns + "F").text = str(folio)
    etree.SubElement(dd, ns + "FE").text = fecha_emision
    etree.SubElement(dd, ns + "RR").text = rut_receptor
    etree.SubElement(dd, ns + "RSR").text = _texto_ted(razon_social_receptor, 40)
    etree.SubElement(dd, ns + "MNT").text = str(monto_total)
    etree.SubElement(dd, ns + "IT1").text = _texto_ted(nombre_item_1, 40)

    # El CAF se copia TAL CUAL (sin namespace propio: al insertarlo bajo SiiDte hereda el default ns
    # del documento sólo si sus tags están en ese namespace; el SII lo acepta con tags sin prefijo).
    caf_copy = copy.deepcopy(caf.xml)
    _strip_ws(caf_copy)
    # Re-etiquetar al namespace SiiDte para que el XML final valide contra el XSD (los tags se
    # escriben igual: <CAF>, <DA>, ... porque el namespace por defecto del documento es SiiDte).
    for e in caf_copy.iter():
        if isinstance(e.tag, str) and not e.tag.startswith("{"):
            e.tag = ns + e.tag
    dd.append(caf_copy)
    etree.SubElement(dd, ns + "TSTED").text = timestamp or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    # Firma: SHA1withRSA PKCS#1 v1.5 sobre el string aplanado de <DD>...</DD> en ISO-8859-1.
    dd_bytes = dd_aplanado(dd)
    firma = caf.firmar(dd_bytes)
    frmt = etree.SubElement(ted, ns + "FRMT", algoritmo="SHA1withRSA")
    frmt.text = base64.b64encode(firma).decode("ascii")
    return ted


def dd_aplanado(dd: etree._Element) -> bytes:
    """Serializa <DD> sin whitespace entre tags ni declaraciones de namespace, en ISO-8859-1.

    Es exactamente el string sobre el cual el SII calcula el digest del timbre.
    """
    d = copy.deepcopy(dd)
    _strip_ws(d)
    # quitar namespaces (el SII firma <DD><RE>..., sin xmlns)
    for e in d.iter():
        if isinstance(e.tag, str) and e.tag.startswith("{"):
            e.tag = e.tag.split("}", 1)[1]
    etree.cleanup_namespaces(d)
    return etree.tostring(d, encoding=ENCODING, xml_declaration=False)


def verificar_ted(ted: etree._Element) -> tuple[bool, str]:
    """Verifica FRMT con la llave pública RSAPK contenida en el CAF del propio timbre."""
    ns = f"{{{SIIDTE_NS}}}"
    dd = ted.find(ns + "DD")
    if dd is None:
        dd = ted.find("DD")
    frmt = ted.findtext(ns + "FRMT") or ted.findtext("FRMT")
    m_b64 = (dd.findtext(f".//{ns}M") or dd.findtext(".//M"))
    e_b64 = (dd.findtext(f".//{ns}E") or dd.findtext(".//E"))
    n = int.from_bytes(base64.b64decode(m_b64), "big")
    e = int.from_bytes(base64.b64decode(e_b64), "big")
    pub = rsa.RSAPublicNumbers(e, n).public_key()
    try:
        pub.verify(base64.b64decode("".join(frmt.split())), dd_aplanado(dd), padding.PKCS1v15(), hashes.SHA1())
        return True, "OK"
    except Exception as exc:  # noqa: BLE001
        return False, f"FRMT inválido: {exc}"


def ted_para_pdf417(ted: etree._Element) -> bytes:
    """Bytes (ISO-8859-1) del <TED> completo, que es el contenido del código PDF417 impreso."""
    t = copy.deepcopy(ted)
    _strip_ws(t)
    for el in t.iter():
        if isinstance(el.tag, str) and el.tag.startswith("{"):
            el.tag = el.tag.split("}", 1)[1]
    etree.cleanup_namespaces(t)
    return etree.tostring(t, encoding=ENCODING, xml_declaration=False)
