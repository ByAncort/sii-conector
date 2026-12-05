"""Carga del certificado digital (.pfx / .p12) del firmante autorizado.

El certificado debe ser de una PERSONA NATURAL (el usuario autorizado por la empresa
en el SII) y emitido por un prestador acreditado (E-CertChile, Acepta, Certinet, etc.).
El RUT del titular viene en la extensión SubjectAltName (otherName, OID 1.3.6.1.4.1.8321.1).
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs12

# OID usado por las CA chilenas para incluir el RUT del titular en el SubjectAltName (otherName).
OID_RUT_CL = "1.3.6.1.4.1.8321.1"


def b64_lines(data: bytes, width: int = 76) -> str:
    """Base64 partido en líneas de 76 caracteres (RFC 2045), como exige el SII."""
    s = base64.b64encode(data).decode("ascii")
    return "\n".join(s[i:i + width] for i in range(0, len(s), width))


@dataclass
class Certificado:
    private_key: rsa.RSAPrivateKey
    cert: x509.Certificate

    @classmethod
    def desde_pfx(cls, ruta: str, password: str) -> Certificado:
        with open(ruta, "rb") as fh:
            data = fh.read()
        key, cert, _chain = pkcs12.load_key_and_certificates(data, password.encode("utf-8"))
        if key is None or cert is None:
            raise ValueError("El PFX no contiene llave privada y certificado.")
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("El SII sólo acepta llaves RSA en la firma de DTE.")
        return cls(private_key=key, cert=cert)

    @classmethod
    def desde_pem(cls, ruta_key: str, ruta_cert: str, password: str | None = None) -> Certificado:
        with open(ruta_key, "rb") as fh:
            key = serialization.load_pem_private_key(fh.read(), password.encode() if password else None)
        with open(ruta_cert, "rb") as fh:
            cert = x509.load_pem_x509_certificate(fh.read())
        return cls(private_key=key, cert=cert)

    # ------------------------------------------------------------------ datos
    @property
    def rut(self) -> str | None:
        """RUT del titular (formato 12345678-9) leído del SubjectAltName, si existe."""
        try:
            san = self.cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        except x509.ExtensionNotFound:
            return None
        for name in san:
            if isinstance(name, x509.OtherName) and name.type_id.dotted_string == OID_RUT_CL:
                # El valor viene codificado DER (IA5String): 0x16 <len> <texto>
                raw = name.value
                texto = raw[2:].decode("ascii", "ignore") if len(raw) > 2 else raw.decode("ascii", "ignore")
                m = re.search(r"(\d{1,8})-([\dkK])", texto)
                if m:
                    return f"{m.group(1)}-{m.group(2).upper()}"
        return None

    @property
    def nombre(self) -> str:
        cn = self.cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        return cn[0].value if cn else ""

    @property
    def vigente(self) -> bool:
        now = datetime.now(UTC)
        return self.cert.not_valid_before_utc <= now <= self.cert.not_valid_after_utc

    # ------------------------------------------------------------ material XML
    def modulus_b64(self) -> str:
        n = self.private_key.public_key().public_numbers().n
        return b64_lines(n.to_bytes((n.bit_length() + 7) // 8, "big"))

    def exponent_b64(self) -> str:
        e = self.private_key.public_key().public_numbers().e
        return base64.b64encode(e.to_bytes((e.bit_length() + 7) // 8, "big")).decode("ascii")

    def x509_b64(self) -> str:
        return b64_lines(self.cert.public_bytes(serialization.Encoding.DER))

    # ------------------------------------------------------------------ firma
    def firmar_sha1(self, data: bytes) -> bytes:
        """RSA PKCS#1 v1.5 + SHA-1 (único algoritmo aceptado por el SII para DTE)."""
        return self.private_key.sign(data, padding.PKCS1v15(), hashes.SHA1())
