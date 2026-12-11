"""Material FALSO para probar sin credenciales del SII: certificados `.pfx` y CAF.

Todo sale firmado con llaves generadas aqui. El XML se arma, se timbra, se firma y valida contra
los XSD oficiales, pero **el SII rechaza cualquier documento hecho con esto**: el certificado no
lo emite una entidad acreditada y la firma `FRMA` del CAF no es la del SII. Solo sirve para
desarrollo, demos e integracion del ERP con SII_ENVIO_HABILITADO=false.
"""
from __future__ import annotations

import base64
from datetime import UTC, date, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from sii_toolkit.certificado import OID_RUT_CL

IDK_CERTIFICACION = 100


def generar_caf(rut: str, razon_social: str, tipo: int, desde: int, hasta: int,
                idk: int = IDK_CERTIFICACION) -> str:
    """CAF (`AUTORIZACION`) con la estructura exacta del SII y fecha de hoy.

    Llave RSA de 1024 bits como las del SII; IDK 100 = certificacion, asi que el conector no deja
    cargarlo en una empresa de produccion.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pub = key.public_key().public_numbers()
    m_b64 = base64.b64encode(pub.n.to_bytes((pub.n.bit_length() + 7) // 8, "big")).decode()
    e_b64 = base64.b64encode(pub.e.to_bytes((pub.e.bit_length() + 7) // 8, "big")).decode()
    rsask = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,  # "BEGIN RSA PRIVATE KEY", como el SII
        serialization.NoEncryption(),
    ).decode()
    rsapubk = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    frma_falsa = base64.b64encode(b"FIRMA-SII-FALSA-SOLO-PRUEBAS-LOCALES" * 3).decode()
    return (
        '<?xml version="1.0"?>\n'
        "<AUTORIZACION>\n"
        '<CAF version="1.0">\n'
        f"<DA><RE>{rut}</RE><RS>{razon_social}</RS><TD>{tipo}</TD><RNG><D>{desde}</D><H>{hasta}</H></RNG>"
        f"<FA>{date.today().isoformat()}</FA><RSAPK><M>{m_b64}</M><E>{e_b64}</E></RSAPK><IDK>{idk}</IDK></DA>\n"
        f'<FRMA algoritmo="SHA1withRSA">{frma_falsa}</FRMA>\n'
        "</CAF>\n"
        f"<RSASK>{rsask}</RSASK>\n"
        f"<RSAPUBK>{rsapubk}</RSAPUBK>\n"
        "</AUTORIZACION>\n"
    )


def generar_pfx(rut_titular: str, nombre: str, clave: str, dias: int = 365) -> bytes:
    """Certificado autofirmado en `.pfx`, con el RUT del titular donde lo pone el SII.

    El RUT va en el SubjectAltName como otherName OID 1.3.6.1.4.1.8321.1 (IA5String), igual que
    en los certificados de las entidades acreditadas, asi que el conector lo lee y valida contra
    el `rut_firmante` de la empresa.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sujeto = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "CL"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CERTIFICADO DE PRUEBA - NO VALIDO ANTE EL SII"),
        x509.NameAttribute(NameOID.COMMON_NAME, nombre),
    ])
    rut = rut_titular.encode("ascii")
    rut_der = bytes([0x16, len(rut)]) + rut  # IA5String
    ahora = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(sujeto)
        .issuer_name(sujeto)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ahora - timedelta(days=1))
        .not_valid_after(ahora + timedelta(days=dias))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.OtherName(x509.ObjectIdentifier(OID_RUT_CL), rut_der),
            ]),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                          data_encipherment=False, key_agreement=False, key_cert_sign=False,
                          crl_sign=False, encipher_only=False, decipher_only=False),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(
        name=nombre.encode("utf-8"),
        key=key,
        cert=cert,
        cas=None,
        encryption_algorithm=serialization.BestAvailableEncryption(clave.encode("utf-8")),
    )
