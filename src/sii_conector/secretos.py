"""Custodia de secretos: cifrado en reposo del CAF y de la clave del certificado.

Reglas (vault: "Secretos segregados"):
  * El `.pfx` del firmante vive fuera del repositorio (`data/certs/` o un volumen/secret del
    orquestador). En la BD solo se guarda la ruta y la clave **cifrada**.
  * El XML del CAF (que contiene `RSASK`, la llave privada con la que se timbra) se guarda
    **cifrado** con Fernet; se descifra solo en memoria al emitir.
  * Este modulo es el unico que ve material sensible. No lo registre en logs ni lo devuelva por la API.

Para un despliegue con HSM/KMS basta reemplazar `cifrar`/`descifrar` y `cargar_certificado` por el
cliente correspondiente: el resto del conector no toca llaves.
"""
from __future__ import annotations

import hashlib
import threading

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12

from sii_toolkit.certificado import Certificado
from sii_toolkit.ted import CAF

from .config import settings
from .errors import ConfiguracionInvalida

_lock = threading.Lock()
_cache_cert: dict[tuple[str, str], Certificado] = {}
_cache_caf: dict[str, CAF] = {}


def _fernet() -> Fernet:
    try:
        return Fernet(settings.fernet_key())
    except Exception as exc:  # noqa: BLE001
        raise ConfiguracionInvalida(
            "SII_SECRET_KEY no es una llave Fernet valida. Genere una con: "
            'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
        ) from exc


def cifrar(data: bytes | str) -> bytes:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return _fernet().encrypt(data)


def descifrar(data: bytes) -> bytes:
    try:
        return _fernet().decrypt(data)
    except InvalidToken as exc:
        raise ConfiguracionInvalida(
            "No se pudo descifrar un secreto: la SII_SECRET_KEY no corresponde a la que cifro los datos."
        ) from exc


# --------------------------------------------------------------------- carga
def _pfx_desde_bytes(datos: bytes, password: str) -> Certificado:
    """Igual que `Certificado.desde_pfx`, pero desde memoria.

    El toolkit solo abre `.pfx` desde el disco y aqui se guarda cifrado en la BD; escribir un
    archivo temporal dejaria la llave privada en el disco, asi que se carga en memoria. Se
    replican las mismas validaciones del toolkit (llave presente y RSA) para no divergir.
    """
    key, x509_cert, _cadena = pkcs12.load_key_and_certificates(datos, password.encode("utf-8"))
    if key is None or x509_cert is None:
        raise ConfiguracionInvalida("El PFX no contiene llave privada y certificado.")
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ConfiguracionInvalida("El SII solo acepta llaves RSA en la firma de DTE.")
    return Certificado(private_key=key, cert=x509_cert)


def _validar(cert: Certificado, etiqueta: str) -> Certificado:
    if not cert.vigente:
        raise ConfiguracionInvalida(
            f"El certificado de {etiqueta} esta vencido (valido hasta "
            f"{cert.cert.not_valid_after_utc:%Y-%m-%d})."
        )
    return cert


def cargar_certificado(ruta: str, password_cifrada: bytes) -> Certificado:
    """Carga (y cachea) un certificado desde un archivo del servidor."""
    clave = descifrar(password_cifrada).decode("utf-8")
    key = (f"ruta:{ruta}", hashlib.sha256(clave.encode("utf-8")).hexdigest())
    with _lock:
        cached = _cache_cert.get(key)
        if cached is not None:
            return cached
    try:
        cert = Certificado.desde_pfx(ruta, clave)
    except FileNotFoundError as exc:
        raise ConfiguracionInvalida(f"No se encuentra el certificado del firmante en {ruta!r}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ConfiguracionInvalida(f"No se pudo abrir el certificado {ruta!r}: {exc}") from exc
    _validar(cert, ruta)
    with _lock:
        _cache_cert[key] = cert
    return cert


def cargar_certificado_pfx(pfx_cifrado: bytes, password_cifrada: bytes, etiqueta: str) -> Certificado:
    """Carga (y cachea) un certificado guardado cifrado en la base de datos.

    Es la via normal en multi-cliente: cada cliente sube su `.pfx` por la API y el archivo no
    toca el disco del servidor. Los bytes descifrados solo viven en memoria.
    """
    clave = descifrar(password_cifrada).decode("utf-8")
    datos = descifrar(pfx_cifrado)
    key = (f"pfx:{hashlib.sha256(pfx_cifrado).hexdigest()}", hashlib.sha256(clave.encode()).hexdigest())
    with _lock:
        cached = _cache_cert.get(key)
        if cached is not None:
            return cached
    try:
        cert = _pfx_desde_bytes(datos, clave)
    except ConfiguracionInvalida:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ConfiguracionInvalida(
            f"No se pudo abrir el certificado de {etiqueta} (clave incorrecta o archivo no es un .pfx): {exc}"
        ) from exc
    _validar(cert, etiqueta)
    with _lock:
        _cache_cert[key] = cert
    return cert


def certificado_de(empresa) -> Certificado:  # noqa: ANN001  - duck typing para no importar models
    """Certificado del firmante de una empresa, venga de la BD o de un archivo montado."""
    if empresa.certificado_pfx:
        return cargar_certificado_pfx(
            empresa.certificado_pfx, empresa.certificado_password, f"la empresa {empresa.rut}"
        )
    if empresa.certificado_path:
        return cargar_certificado(empresa.certificado_path, empresa.certificado_password)
    raise ConfiguracionInvalida(
        f"La empresa {empresa.rut} no tiene certificado cargado. Suba el .pfx con "
        f"POST /v1/empresas/{empresa.rut}/certificado"
    )


def cargar_caf(caf_id: str, xml_cifrado: bytes) -> CAF:
    """Descifra y parsea un CAF (incluye la llave privada de timbraje). Cacheado por id."""
    with _lock:
        cached = _cache_caf.get(caf_id)
        if cached is not None:
            return cached
    caf = CAF.desde_bytes(descifrar(xml_cifrado))
    if not caf.verificar_par_llaves():
        raise ConfiguracionInvalida(f"El CAF {caf_id} tiene RSASK y RSAPK inconsistentes: no sirve para timbrar.")
    with _lock:
        _cache_caf[caf_id] = caf
    return caf


def limpiar_cache() -> None:
    with _lock:
        _cache_cert.clear()
        _cache_caf.clear()
