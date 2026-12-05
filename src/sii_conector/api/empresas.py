"""Empresas emisoras del cliente autenticado, su certificado y sus CAF.

Todo lo de aqui vive dentro del cliente que presenta la clave de API: no hay forma de nombrar
otra cuenta. Una empresa de otro cliente responde 404.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, UploadFile, status
from sqlalchemy import select

from ..config import settings
from ..errors import ConfiguracionInvalida, NoEncontrado, SolicitudInvalida
from ..models import Cliente, Empresa
from ..schemas import CafOut, EmpresaIn, EmpresaOut, StockFolios
from ..secretos import certificado_de, cifrar
from ..services import folios as svc_folios
from ..services import limites
from .deps import ClienteActual, DbSession

router = APIRouter(prefix="/v1/empresas", tags=["empresas"])

MAX_CAF_BYTES = 1_000_000
MAX_PFX_BYTES = 500_000


def _salida(emp: Empresa) -> EmpresaOut:
    vence = emp.certificado_vence
    if vence is None and (emp.certificado_pfx or emp.certificado_path):
        try:
            vence = certificado_de(emp).cert.not_valid_after_utc.date()
        except Exception:  # noqa: BLE001  - la salud del certificado se reporta en /v1/salud
            vence = None
    return EmpresaOut(
        id=emp.id,
        rut=emp.rut,
        ambiente=emp.ambiente,
        razon_social=emp.razon_social,
        giro=emp.giro,
        fecha_resolucion=emp.fch_resol,
        numero_resolucion=emp.nro_resol,
        rut_firmante=emp.rut_envia,
        certificado_cargado=bool(emp.certificado_pfx or emp.certificado_path),
        certificado_vigente_hasta=vence,
        activo=emp.activo,
    )


def _empresa(db, rut: str, cliente: Cliente) -> Empresa:
    emp = db.scalar(select(Empresa).where(Empresa.rut == rut, Empresa.cliente_id == cliente.id))
    if emp is None:
        raise NoEncontrado(f"La empresa {rut} no esta configurada en esta cuenta.")
    return emp


@router.post("", response_model=EmpresaOut, status_code=status.HTTP_201_CREATED)
def crear_empresa(datos: EmpresaIn, db: DbSession, cliente: ClienteActual) -> EmpresaOut:
    """Registra un emisor del cliente. La clave del certificado se guarda cifrada.

    `ambiente` es por empresa: lo normal en multi-cliente es incorporar un cliente nuevo en
    certificacion mientras los demas ya facturan en produccion.
    """
    if db.scalar(select(Empresa).where(Empresa.rut == datos.rut, Empresa.cliente_id == cliente.id)):
        raise ConfiguracionInvalida(f"La empresa {datos.rut} ya esta registrada en esta cuenta.")
    limites.verificar_cuota_empresas(db, cliente)

    ambiente = datos.ambiente or settings.ambiente
    if ambiente not in settings.ambientes_permitidos:
        raise ConfiguracionInvalida(
            f"Este despliegue no admite empresas en {ambiente} (SII_AMBIENTE={settings.ambiente}). "
            "Para facturar de verdad use un despliegue de produccion."
        )

    emp = Empresa(
        cliente_id=cliente.id,
        rut=datos.rut,
        ambiente=ambiente,
        razon_social=datos.razon_social,
        giro=datos.giro,
        acteco=datos.acteco,
        dir_origen=datos.direccion,
        cmna_origen=datos.comuna,
        ciudad_origen=datos.ciudad,
        correo=datos.correo,
        telefono=datos.telefono,
        fch_resol=datos.fecha_resolucion,
        nro_resol=datos.numero_resolucion,
        rut_envia=datos.rut_firmante,
        certificado_path=datos.certificado_path,
        certificado_password=cifrar(datos.certificado_password or ""),
    )
    db.add(emp)
    db.flush()

    if datos.certificado_path:
        # Falla temprano si el .pfx no abre o esta vencido: mejor aqui que al emitir.
        cert = certificado_de(emp)
        if cert.rut and cert.rut != emp.rut_envia:
            raise ConfiguracionInvalida(
                f"El certificado pertenece a {cert.rut} y se declaro rut_firmante={emp.rut_envia}."
            )
        emp.certificado_vence = cert.cert.not_valid_after_utc.date()
    db.commit()
    return _salida(emp)


@router.get("", response_model=list[EmpresaOut])
def listar_empresas(db: DbSession, cliente: ClienteActual) -> list[EmpresaOut]:
    q = select(Empresa).where(Empresa.cliente_id == cliente.id).order_by(Empresa.rut)
    return [_salida(e) for e in db.scalars(q)]


@router.post("/{rut}/certificado", response_model=EmpresaOut)
def subir_certificado(
    rut: str,
    db: DbSession,
    cliente: ClienteActual,
    archivo: Annotated[UploadFile, File(description="Certificado digital .pfx / .p12")],
    password: Annotated[str, Form(description="Clave del .pfx; se guarda cifrada")],
) -> EmpresaOut:
    """Sube el certificado del firmante. Queda **cifrado en la base**, no en el disco.

    Es la via normal en multi-cliente: cada cliente carga el suyo sin que nadie copie archivos al
    servidor. Se valida que abra, que este vigente y que el RUT del titular sea el declarado.
    """
    emp = _empresa(db, rut, cliente)
    contenido = archivo.file.read(MAX_PFX_BYTES + 1)
    if len(contenido) > MAX_PFX_BYTES:
        raise SolicitudInvalida("El archivo supera 500 KB: no parece un certificado.")
    if not contenido:
        raise SolicitudInvalida("El archivo viene vacio.")

    anterior = (emp.certificado_pfx, emp.certificado_password, emp.certificado_path)
    emp.certificado_pfx = cifrar(contenido)
    emp.certificado_password = cifrar(password)
    emp.certificado_path = None
    try:
        cert = certificado_de(emp)
        if cert.rut and cert.rut != emp.rut_envia:
            raise ConfiguracionInvalida(
                f"El certificado pertenece a {cert.rut} y la empresa declara rut_firmante="
                f"{emp.rut_envia}. Corrija el firmante o suba el certificado correcto."
            )
    except Exception:
        emp.certificado_pfx, emp.certificado_password, emp.certificado_path = anterior
        db.flush()
        raise
    emp.certificado_vence = cert.cert.not_valid_after_utc.date()
    db.commit()
    return _salida(emp)


@router.post("/{rut}/caf", response_model=CafOut, status_code=status.HTTP_201_CREATED)
def cargar_caf(
    rut: str, db: DbSession, cliente: ClienteActual, archivo: UploadFile = File(...)
) -> CafOut:
    """Carga un archivo de folios del SII (`AUTORIZACION`).

    Se valida que pertenezca a la empresa y al **ambiente de esa empresa**, se guarda cifrado y se
    materializan sus folios para poder reservarlos de forma atomica.
    """
    emp = _empresa(db, rut, cliente)
    contenido = archivo.file.read(MAX_CAF_BYTES + 1)
    if len(contenido) > MAX_CAF_BYTES:
        raise ConfiguracionInvalida("El archivo de CAF supera 1 MB: no parece un CAF del SII.")
    if not contenido:
        raise ConfiguracionInvalida("El archivo viene vacio.")

    fila = svc_folios.registrar_caf(db, emp, contenido)
    db.commit()
    resumen = next(c for c in svc_folios.resumen_cafs(db, emp.id) if c["id"] == fila.id)
    return CafOut(**resumen)


@router.get("/{rut}/cafs", response_model=list[CafOut])
def listar_cafs(rut: str, db: DbSession, cliente: ClienteActual) -> list[CafOut]:
    emp = _empresa(db, rut, cliente)
    return [CafOut(**c) for c in svc_folios.resumen_cafs(db, emp.id)]


@router.get("/{rut}/folios", response_model=list[StockFolios])
def stock_folios(rut: str, db: DbSession, cliente: ClienteActual) -> list[StockFolios]:
    """Stock de folios por tipo de documento: lo que hay que vigilar para no quedar sin emitir."""
    emp = _empresa(db, rut, cliente)
    return [StockFolios(**s) for s in svc_folios.stock_por_tipo(db, emp.id)]
