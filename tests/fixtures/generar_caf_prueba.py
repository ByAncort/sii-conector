"""Genera un CAF *FALSO* (sólo para pruebas unitarias locales).

Reproduce la estructura exacta del archivo AUTORIZACION que entrega el SII al solicitar folios,
con un par de llaves RSA generado localmente. La firma <FRMA> del SII sobre <DA> NO es válida
(no tenemos la llave privada del SII): el SII RECHAZARÁ cualquier DTE timbrado con este CAF.

Sirve para probar: parseo del CAF, generación/verificación del TED, firma XMLDSig, validación XSD,
PDF417 e impresión, sin necesidad de folios reales.

Uso:  python generar_caf_prueba.py 76000000-0 "EMPRESA DE PRUEBA SPA" 33 1 100 > caf_prueba_33.xml
"""
import base64
import sys
from datetime import date

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def main(rut: str, razon_social: str, tipo: int, desde: int, hasta: int, idk: int = 100) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # el SII entrega llaves de 1024 bits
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


if __name__ == "__main__":
    rut, rs, tipo, d, h = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
    sys.stdout.write(main(rut, rs, tipo, d, h))
