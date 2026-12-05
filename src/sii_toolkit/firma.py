"""Firma XMLDSig con las restricciones del SII.

Reglas (Instructivo técnico, Anexo 3.3.1 y manual de autenticación):
  - CanonicalizationMethod : http://www.w3.org/TR/2001/REC-xml-c14n-20010315 (inclusiva)
  - SignatureMethod        : http://www.w3.org/2000/09/xmldsig#rsa-sha1
  - DigestMethod           : http://www.w3.org/2000/09/xmldsig#sha1
  - KeyInfo                : KeyValue/RSAKeyValue (Modulus, Exponent) + X509Data/X509Certificate

Dos variantes:
  1. firmar_por_id(): Reference URI="#ID" (DTE -> Documento ID, EnvioDTE -> SetDTE ID). La firma se
     inserta como HERMANA del elemento referenciado (dentro del padre), con Transform c14n.
  2. firmar_enveloped(): Reference URI="" con Transform enveloped-signature. Se usa para la
     semilla (getToken) y para respuestas de intercambio.

IMPORTANTE: SignedInfo se canonicaliza EN SU POSICIÓN FINAL dentro del documento para que los
namespaces en ámbito (p.ej. xmlns:xsi del root de EnvioDTE) coincidan con lo que calculará el SII.
"""
from __future__ import annotations

import base64
import hashlib

from lxml import etree

from .certificado import Certificado
from .config import DSIG_NS

C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
RSA_SHA1 = "http://www.w3.org/2000/09/xmldsig#rsa-sha1"
SHA1 = "http://www.w3.org/2000/09/xmldsig#sha1"
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"


def c14n(el: etree._Element) -> bytes:
    """Canonicalización inclusiva (C14N 1.0) sin comentarios, la que usa el SII.

    ATENCIÓN (bug de lxml/libxml2): `etree.tostring(sub_elemento, method="c14n")` sobre un SUB-ÁRBOL
    agrega declaraciones espurias xmlns="" a los nietos del ápice cuando el namespace por defecto fue
    declarado en un ancestro externo al sub-árbol (caso típico: <Documento> dentro de <EnvioDTE>, o
    <SignedInfo> dentro de <Signature>). Esa salida NO es C14N válida y el SII (Java/xmlsec) calcularía
    otro digest -> "firma inválida" (RFR). Solución: re-serializar el sub-árbol como documento propio,
    donde lxml declara en la raíz TODOS los namespaces en ámbito (los mismos que la C14N debe emitir en
    el ápice), y canonicalizar ese documento completo.
    """
    if el.getparent() is None:
        return etree.tostring(el, method="c14n", exclusive=False, with_comments=False)
    fragmento = etree.fromstring(etree.tostring(el, with_tail=False))
    if dict(fragmento.nsmap) != dict(el.nsmap):  # nsmap de lxml = namespaces EN ÁMBITO (heredados incluidos)
        raise RuntimeError("No se pudieron preservar los namespaces en ámbito al canonicalizar el sub-árbol.")
    return etree.tostring(fragmento, method="c14n", exclusive=False, with_comments=False)


def _digest_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha1(data).digest()).decode("ascii")


def _build_signature(digest_b64: str, uri: str, transform: str, cert: Certificado) -> etree._Element:
    """Construye <Signature> sin SignatureValue (se calcula luego, ya insertada en el documento)."""
    nsmap = {None: DSIG_NS}
    sig = etree.Element(f"{{{DSIG_NS}}}Signature", nsmap=nsmap)
    si = etree.SubElement(sig, f"{{{DSIG_NS}}}SignedInfo")
    etree.SubElement(si, f"{{{DSIG_NS}}}CanonicalizationMethod", Algorithm=C14N)
    etree.SubElement(si, f"{{{DSIG_NS}}}SignatureMethod", Algorithm=RSA_SHA1)
    ref = etree.SubElement(si, f"{{{DSIG_NS}}}Reference", URI=uri)
    tr = etree.SubElement(ref, f"{{{DSIG_NS}}}Transforms")
    etree.SubElement(tr, f"{{{DSIG_NS}}}Transform", Algorithm=transform)
    etree.SubElement(ref, f"{{{DSIG_NS}}}DigestMethod", Algorithm=SHA1)
    etree.SubElement(ref, f"{{{DSIG_NS}}}DigestValue").text = digest_b64
    etree.SubElement(sig, f"{{{DSIG_NS}}}SignatureValue")
    ki = etree.SubElement(sig, f"{{{DSIG_NS}}}KeyInfo")
    kv = etree.SubElement(ki, f"{{{DSIG_NS}}}KeyValue")
    rkv = etree.SubElement(kv, f"{{{DSIG_NS}}}RSAKeyValue")
    etree.SubElement(rkv, f"{{{DSIG_NS}}}Modulus").text = cert.modulus_b64()
    etree.SubElement(rkv, f"{{{DSIG_NS}}}Exponent").text = cert.exponent_b64()
    xd = etree.SubElement(ki, f"{{{DSIG_NS}}}X509Data")
    etree.SubElement(xd, f"{{{DSIG_NS}}}X509Certificate").text = cert.x509_b64()
    return sig


def _sign_in_place(sig: etree._Element, cert: Certificado) -> None:
    si = sig.find(f"{{{DSIG_NS}}}SignedInfo")
    firma = cert.firmar_sha1(c14n(si))
    sv = sig.find(f"{{{DSIG_NS}}}SignatureValue")
    # Base64 en líneas de 76 caracteres (recomendación del SII para campos base64).
    b64 = base64.b64encode(firma).decode("ascii")
    sv.text = "\n".join(b64[i:i + 76] for i in range(0, len(b64), 76))


def firmar_por_id(parent: etree._Element, referenced: etree._Element, ref_id: str, cert: Certificado) -> etree._Element:
    """Firma `referenced` (que debe tener atributo ID=ref_id) y agrega <Signature> como último hijo de `parent`.

    Ej.: DTE:      firmar_por_id(parent=DTE, referenced=Documento, ref_id="F60T33")
         EnvioDTE: firmar_por_id(parent=EnvioDTE, referenced=SetDTE, ref_id="SetDoc")
    """
    if referenced.get("ID") != ref_id:
        raise ValueError(f"El elemento referenciado no tiene ID={ref_id!r}")
    digest = _digest_b64(c14n(referenced))
    sig = _build_signature(digest, f"#{ref_id}", C14N, cert)
    parent.append(sig)          # sin whitespace alrededor: no tocar .tail
    _sign_in_place(sig, cert)
    return sig


def firmar_enveloped(root: etree._Element, cert: Certificado) -> etree._Element:
    """Firma envolvente (Reference URI="") sobre el documento completo; agrega <Signature> al root."""
    # El transform enveloped-signature elimina el nodo Signature; equivale a canonicalizar ANTES de
    # insertarla, siempre que no se agregue whitespace alrededor de la firma.
    digest = _digest_b64(c14n(root))
    sig = _build_signature(digest, "", ENVELOPED, cert)
    root.append(sig)
    _sign_in_place(sig, cert)
    return sig


# --------------------------------------------------------------------- verificación local
def verificar(sig: etree._Element, referenced: etree._Element | None = None) -> tuple[bool, str]:
    """Verifica digest y firma de un <Signature> usando la llave pública embebida (X509Certificate).

    Útil en desarrollo para asegurarse de que la canonicalización coincide antes de enviar al SII.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    si = sig.find(f"{{{DSIG_NS}}}SignedInfo")
    ref = si.find(f"{{{DSIG_NS}}}Reference")
    uri = ref.get("URI", "")
    transforms = [t.get("Algorithm") for t in ref.iter(f"{{{DSIG_NS}}}Transform")]
    if referenced is None:
        if uri.startswith("#"):
            root = sig.getroottree().getroot()
            found = root.xpath(f"//*[@ID='{uri[1:]}']")
            if not found:
                return False, f"No existe elemento con ID={uri[1:]}"
            referenced = found[0]
        else:
            referenced = sig.getroottree().getroot()
    if ENVELOPED in transforms:
        # quitar temporalmente la firma para calcular el digest
        parent = sig.getparent()
        idx = parent.index(sig)
        parent.remove(sig)
        try:
            data = c14n(referenced)
        finally:
            parent.insert(idx, sig)
    else:
        data = c14n(referenced)
    esperado = ref.findtext(f"{{{DSIG_NS}}}DigestValue").strip()
    if _digest_b64(data) != esperado:
        return False, "DigestValue no coincide (canonicalización / contenido alterado)"
    cert_b64 = "".join(sig.findtext(f".//{{{DSIG_NS}}}X509Certificate").split())
    cert = x509.load_der_x509_certificate(base64.b64decode(cert_b64))
    firma = base64.b64decode("".join(sig.findtext(f"{{{DSIG_NS}}}SignatureValue").split()))
    try:
        cert.public_key().verify(firma, c14n(si), padding.PKCS1v15(), hashes.SHA1())
    except Exception as exc:  # noqa: BLE001
        return False, f"SignatureValue inválido: {exc}"
    return True, "OK"
