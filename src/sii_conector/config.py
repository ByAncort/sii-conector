"""Configuracion del conector (variables de entorno con prefijo SII_)."""
from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

RAIZ = Path(__file__).resolve().parents[2]


def xsd_por_defecto() -> Path:
    """Carpeta de los XSD oficiales, tanto instalado como en el repo.

    Los esquemas viajan dentro del paquete `sii_toolkit` (ver pyproject: force-include), asi que
    se ubican relativo a ese paquete y no a la raiz del repositorio: funciona igual con
    `pip install -e .`, con una rueda instalada y dentro del contenedor.
    """
    import sii_toolkit

    candidato = Path(sii_toolkit.__file__).resolve().parent / "xsd"
    return candidato if candidato.is_dir() else RAIZ / "src" / "sii_toolkit" / "xsd"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SII_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --------------------------------------------------------------- ambiente
    # Ambiente MAXIMO del despliegue y default de las empresas nuevas.
    #   certificacion -> solo se admiten empresas en certificacion (dev/staging)
    #   produccion    -> se admiten ambas: un cliente certifica mientras otro ya factura
    # El ambiente efectivo es el de cada empresa (Empresa.ambiente).
    ambiente: Literal["certificacion", "produccion"] = "certificacion"

    # --------------------------------------------------------------- almacenamiento
    # Rutas relativas al directorio de trabajo: predecibles dentro y fuera del contenedor.
    database_url: str = "sqlite:///./data/sii.db"
    datos_dir: Path = Path("data")
    xsd_dir: Path = Field(default_factory=xsd_por_defecto)

    # --------------------------------------------------------------- seguridad
    secret_key: str = ""
    # Clave de administracion: crea clientes y emite sus claves de API. NO sirve para emitir.
    admin_key: str = ""
    # Solo para desarrollo: acepta cualquier clave de API y usa el primer cliente activo.
    auth_deshabilitada: bool = False

    # --------------------------------------------------------------- envio
    envio_habilitado: bool = False
    max_dte_por_sobre: int = Field(default=50, ge=1, le=2000)
    max_boletas_por_sobre: int = Field(default=50, ge=1, le=500)
    reintentos_max: int = Field(default=8, ge=0, le=50)
    timeout_sii: int = Field(default=120, ge=5, le=600)
    # Equidad entre clientes: cuantos sobres como maximo se arman por ciclo y por
    # (empresa, canal). Evita que un cliente con 10.000 boletas deje al resto esperando.
    sobres_por_ciclo: int = Field(default=2, ge=1, le=100)

    # --------------------------------------------------------------- limites por cliente
    # Se aplican a los clientes que no tengan un plan propio. 0 = sin limite.
    limites_habilitados: bool = True
    limite_api_minuto: int = Field(default=600, ge=0)
    limite_emision_minuto: int = Field(default=120, ge=0)
    cuota_documentos_mes: int = Field(default=0, ge=0)
    cuota_empresas: int = Field(default=0, ge=0)
    aviso_cuota_pct: int = Field(default=80, ge=1, le=100)

    # --------------------------------------------------------------- webhooks
    webhook_timeout: int = Field(default=10, ge=1, le=60)
    webhook_reintentos_max: int = Field(default=6, ge=0, le=20)
    intervalo_webhooks: int = Field(default=15, ge=1)

    # --------------------------------------------------------------- worker
    worker_en_proceso: bool = Field(
        default=False,
        description="true: la API levanta el worker en un hilo (despliegue de un solo contenedor). "
        "Con mas de una replica de la API deje false y corra el worker aparte.",
    )
    intervalo_cola: int = Field(default=10, ge=1)
    intervalo_estados: int = Field(default=120, ge=10)
    rvd_hora: str = "23:55"
    alerta_folios_minimos: int = 50
    alerta_dias_vencimiento: int = 30

    log_level: str = "INFO"

    @field_validator("rvd_hora")
    @classmethod
    def _hora_valida(cls, v: str) -> str:
        hh, _, mm = v.partition(":")
        if not (hh.isdigit() and mm.isdigit() and 0 <= int(hh) < 24 and 0 <= int(mm) < 60):
            raise ValueError("SII_RVD_HORA debe tener formato HH:MM")
        return v

    # --------------------------------------------------------------- derivados
    @property
    def es_produccion(self) -> bool:
        return self.ambiente == "produccion"

    @property
    def ambientes_permitidos(self) -> set[str]:
        """Un despliegue de produccion tambien acepta empresas en certificacion (onboarding).

        Uno de certificacion NO acepta empresas en produccion: evita que un ambiente de pruebas
        emita documentos reales por una variable mal puesta.
        """
        return {"certificacion", "produccion"} if self.es_produccion else {"certificacion"}

    def fernet_key(self) -> bytes:
        """Llave para cifrar CAF y claves de certificado.

        Si SII_SECRET_KEY no esta definida se deriva una llave de desarrollo (y se avisa en el
        arranque). En produccion la ausencia de la llave es un error fatal: ver validar_arranque().
        """
        if self.secret_key:
            return self.secret_key.encode("ascii")
        return base64.urlsafe_b64encode(b"sii-conector-desarrollo-no-usar!!"[:32])

    def validar_arranque(self) -> list[str]:
        """Problemas de configuracion que deben impedir (o advertir en) el arranque."""
        problemas: list[str] = []
        if self.es_produccion:
            if not self.secret_key:
                problemas.append("SII_SECRET_KEY es obligatoria en produccion (cifrado de CAF y claves)")
            if not self.admin_key:
                problemas.append("SII_ADMIN_KEY es obligatoria en produccion (altas de clientes)")
            if self.auth_deshabilitada:
                problemas.append("SII_AUTH_DESHABILITADA=true es inadmisible en produccion")
            if self.database_url.startswith("sqlite"):
                problemas.append("SQLite no es apto para produccion: use PostgreSQL (SII_DATABASE_URL)")
        if not self.xsd_dir.exists():
            problemas.append(f"No existe la carpeta de XSD: {self.xsd_dir}")
        return problemas


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.datos_dir.mkdir(parents=True, exist_ok=True)
    (s.datos_dir / "certs").mkdir(exist_ok=True)
    return s


settings = get_settings()
