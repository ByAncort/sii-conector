"""Contrato HTTP del conector (Pydantic v2).

El ERP habla en lenguaje de negocio (receptor, detalle, precios) y el conector traduce a los
tags del SII. Asi el ERP no necesita conocer el XSD ni el orden de los elementos.
"""
from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sii_toolkit.envio import dv_rut, split_rut

Rut = Annotated[str, Field(min_length=3, max_length=12, examples=["76000000-0"])]

TIPOS_SOPORTADOS = {33, 34, 39, 41, 43, 46, 52, 56, 61, 110, 111, 112}
TIPOS_EXPORTACION = {110, 111, 112}


def normalizar_rut(valor: str) -> str:
    """'76.000.000-0' -> '76000000-0'. Valida el digito verificador (modulo 11)."""
    cuerpo, dv = split_rut(valor)
    esperado = dv_rut(cuerpo)
    if dv != esperado:
        raise ValueError(f"RUT {valor!r}: digito verificador invalido (deberia ser {esperado})")
    return f"{int(cuerpo)}-{dv}"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------- clientes
class ClienteIn(_Base):
    slug: str = Field(min_length=3, max_length=40, examples=["ferreteria-lopez"],
                      description="Identificador estable del cliente: minusculas, numeros y guiones")
    nombre: str = Field(min_length=2, max_length=120)


class ClienteOut(_Base):
    slug: str
    nombre: str
    activo: bool
    empresas: list[dict] = Field(default_factory=list)
    webhook_url: str | None = None
    webhook_eventos: list[str] = Field(default_factory=list)
    claves_activas: int = 0
    limites: LimitesOut | None = None


class ClaveApiOut(_Base):
    prefijo: str
    nombre: str
    clave: str | None = Field(
        default=None,
        description="La clave completa. Se muestra UNA sola vez: guardela en su gestor de secretos.",
    )


class LimitesIn(_Base):
    """Plan del cliente. 0 = sin limite. Omitir un campo lo deja como esta."""

    limite_api_minuto: int | None = Field(default=None, ge=0, le=100_000)
    limite_emision_minuto: int | None = Field(default=None, ge=0, le=100_000)
    cuota_documentos_mes: int | None = Field(default=None, ge=0)
    cuota_empresas: int | None = Field(default=None, ge=0)


class LimitesOut(_Base):
    limite_api_minuto: int
    limite_emision_minuto: int
    cuota_documentos_mes: int
    cuota_empresas: int
    por_defecto: dict[str, int] = Field(
        default_factory=dict, description="Valores del despliegue que se aplican cuando el plan trae 0"
    )


class ConsumoOut(_Base):
    periodo: str = Field(description="AAAA-MM en hora de Chile")
    documentos_emitidos: int
    cuota_documentos_mes: int = Field(description="0 = sin cuota")
    documentos_disponibles: int | None = Field(description="null si no hay cuota")
    documentos_rechazados_por_sii: int
    sobres_enviados: int
    empresas: int
    cuota_empresas: int
    ritmo: list[dict] = Field(default_factory=list)


class WebhookIn(_Base):
    url: str | None = Field(
        default=None, max_length=400, description="null borra el webhook del cliente"
    )
    eventos: list[str] = Field(
        default_factory=list,
        description="Vacio = todos. Disponibles: dte.enviado, dte.aceptado, dte.reparo, "
        "dte.rechazado, envio.error",
    )


class WebhookOut(_Base):
    url: str | None
    eventos: list[str]
    secreto: str | None = Field(
        default=None,
        description="Secreto HMAC para verificar la cabecera X-SII-Firma. Se muestra UNA sola vez.",
    )


# --------------------------------------------------------------------- empresa
class EmpresaIn(_Base):
    rut: Rut
    razon_social: str = Field(max_length=100)
    giro: str = Field(max_length=80)
    acteco: int | None = Field(default=None, description="Codigo de actividad economica del SII")
    direccion: str = Field(max_length=70)
    comuna: str = Field(max_length=20)
    ciudad: str | None = Field(default=None, max_length=20)
    correo: str | None = Field(default=None, max_length=80, description="Casilla de intercambio")
    telefono: str | None = Field(default=None, max_length=20)

    fecha_resolucion: date = Field(description="FchResol de la resolucion que autoriza a emitir")
    numero_resolucion: int = Field(default=0, description="NroResol (0 en certificacion)")

    rut_firmante: Rut = Field(description="RUT del titular del certificado digital")
    ambiente: Literal["certificacion", "produccion"] | None = Field(
        default=None,
        description="Ambiente de ESTA empresa. Por omision, el del despliegue. Un cliente puede "
        "estar certificando mientras otro ya factura en produccion.",
    )
    certificado_path: str | None = Field(
        default=None, description="Ruta del .pfx en el servidor. Alternativa: subirlo por API."
    )
    certificado_password: str | None = Field(
        default=None, min_length=1, description="Se guarda cifrada; no se devuelve nunca"
    )

    @field_validator("rut", "rut_firmante")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)

    @model_validator(mode="after")
    def _certificado(self) -> EmpresaIn:
        if self.certificado_path and not self.certificado_password:
            raise ValueError("certificado_path exige certificado_password")
        return self


class EmpresaOut(_Base):
    id: str
    rut: str
    ambiente: str
    razon_social: str
    giro: str
    fecha_resolucion: date
    numero_resolucion: int
    rut_firmante: str
    certificado_cargado: bool = False
    certificado_vigente_hasta: date | None = None
    activo: bool


# --------------------------------------------------------------------- CAF / folios
class CafOut(_Base):
    id: str
    tipo_dte: int
    folio_desde: int
    folio_hasta: int
    fecha_autorizacion: date
    ambiente: str
    activo: bool
    folios_disponibles: int
    folios_emitidos: int
    vencido: bool = Field(description="CAF con mas de 6 meses: el SII ya no acepta esos folios")


class StockFolios(_Base):
    tipo_dte: int
    disponibles: int
    reservados: int
    emitidos: int
    anulados: int
    proximo_folio: int | None
    ultimo_folio_autorizado: int | None


# --------------------------------------------------------------------- DTE
class ReceptorIn(_Base):
    rut: Rut
    razon_social: str = Field(max_length=100)
    giro: str | None = Field(default=None, max_length=40)
    direccion: str | None = Field(default=None, max_length=70)
    comuna: str | None = Field(default=None, max_length=20)
    ciudad: str | None = Field(default=None, max_length=20)
    correo: str | None = Field(default=None, max_length=80)
    contacto: str | None = Field(default=None, max_length=80)
    codigo_interno: str | None = Field(default=None, max_length=20)

    @field_validator("rut")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)


class LineaIn(_Base):
    nombre: str = Field(max_length=80, description="NmbItem")
    descripcion: str | None = Field(default=None, max_length=1000)
    codigo: str | None = Field(default=None, max_length=35)
    cantidad: float = Field(default=1, gt=0)
    precio: float = Field(default=0, ge=0, description="Precio unitario. En boletas (39) es precio CON IVA")
    unidad: str | None = Field(default=None, max_length=4)
    exento: bool = Field(default=False, description="IndExe=1: la linea no paga IVA")
    descuento_pct: float | None = Field(default=None, ge=0, le=100)
    descuento_monto: int | None = Field(default=None, ge=0)
    recargo_pct: float | None = Field(default=None, gt=0, le=999)
    recargo_monto: int | None = Field(default=None, ge=0)
    monto: Decimal | None = Field(
        default=None, description="MontoItem; si no viene se calcula. Entero, salvo en exportación")
    tipo_doc_liquidado: str | None = Field(
        default=None, min_length=1, max_length=3,
        description="Liquidación (43), TpoDocLiq: tipo del documento que se liquida (30, 33, 35, 60...) o 99 "
                    "para anticipos y otras transacciones")


class ReferenciaIn(_Base):
    tipo_documento: str = Field(max_length=3, description="TpoDocRef: 33, 801, SET, ...")
    folio: str = Field(max_length=18)
    fecha: date | None = None
    codigo: int | None = Field(default=None, description="CodRef: 1 anula, 2 corrige texto, 3 corrige monto")
    razon: str | None = Field(default=None, max_length=90)
    rut_otro: str | None = Field(default=None, max_length=12)


class DescuentoGlobalIn(_Base):
    tipo: Literal["D", "R"] = Field(description="D descuento, R recargo")
    glosa: str = Field(max_length=45)
    valor_tipo: Literal["%", "$"] = "%"
    valor: float = Field(gt=0)
    exento: bool = False


class OrigenIn(_Base):
    """Origen efectivo del traslado cuando no es la direccion de la empresa (otro recinto)."""

    direccion: str = Field(max_length=70, description="DirOrigen")
    comuna: str = Field(max_length=20, description="CmnaOrigen")
    ciudad: str | None = Field(default=None, max_length=20, description="CiudadOrigen")


class TransporteIn(_Base):
    """Seccion Transporte del DTE (formato 2.5, Res. Ex. SII 144/2026).

    Si el chofer o el vehiculo no se conocen al emitir (transporte tercerizado), el ERP manda la
    patente "DIFERIDO" y omite los RUT: su tipo en el XSD no admite texto.
    """

    patente: str | None = Field(default=None, max_length=8, description="Patente")
    patente_carro: str | None = Field(default=None, max_length=8, description="PatenteCarro")
    rut_transportista: str | None = Field(default=None, max_length=12, description="RUTTrans")
    rut_chofer: str | None = Field(default=None, max_length=12, description="Chofer/RUTChofer")
    nombre_chofer: str | None = Field(default=None, max_length=30, description="Chofer/NombreChofer")
    direccion_destino: str | None = Field(default=None, max_length=70, description="DirDest")
    comuna_destino: str | None = Field(default=None, max_length=20, description="CmnaDest")
    ciudad_destino: str | None = Field(default=None, max_length=20, description="CiudadDest")
    fecha_salida: date | None = Field(default=None, description="FchSalida")
    hora_salida: time | None = Field(default=None, description="HraSalida")
    fecha_llegada: date | None = Field(default=None, description="FchLlegada")

    @field_validator("rut_transportista", "rut_chofer")
    @classmethod
    def _rut(cls, v: str | None) -> str | None:
        return normalizar_rut(v) if v else None

    @model_validator(mode="after")
    def _chofer(self) -> TransporteIn:
        # En el XSD <Chofer> exige RUTChofer y NombreChofer juntos.
        if bool(self.rut_chofer) != bool(self.nombre_chofer):
            raise ValueError("El chofer necesita RUT y nombre juntos")
        if self.fecha_salida and self.fecha_llegada and self.fecha_llegada < self.fecha_salida:
            raise ValueError("La fecha de llegada es anterior a la de salida")
        return self


class BultoIn(_Base):
    tipo: int = Field(ge=1, le=999, description="CodTpoBultos, tabla Tipos de Bultos de Aduana")
    cantidad: int = Field(ge=1)
    marcas: str | None = Field(default=None, max_length=255)
    contenedor: str | None = Field(default=None, max_length=25, description="IdContainer")
    sello: str | None = Field(default=None, max_length=20)
    emisor_sello: str | None = Field(default=None, max_length=70)


class AduanaIn(_Base):
    """Datos de la exportación. Los códigos son los de las tablas de Aduana."""

    modalidad_venta: int | None = Field(default=None, ge=1, le=99, description="CodModVenta")
    clausula_venta: int | None = Field(default=None, ge=1, le=99, description="CodClauVenta (1 CIF, 2 CFR, 5 FOB...)")
    total_clausula: Decimal | None = Field(default=None, gt=0, decimal_places=2, description="TotClauVenta")
    via_transporte: int | None = Field(default=None, ge=1, le=99, description="CodViaTransp (1 marítima, 4 aérea...)")
    nombre_transporte: str | None = Field(default=None, max_length=40)
    rut_transportadora: str | None = Field(default=None, max_length=12)
    nombre_transportadora: str | None = Field(default=None, max_length=40)
    booking: str | None = Field(default=None, max_length=20)
    puerto_embarque: int | None = Field(default=None, ge=1, le=9999, description="CodPtoEmbarque")
    puerto_desembarque: int | None = Field(default=None, ge=1, le=9999, description="CodPtoDesemb")
    tara: int | None = Field(default=None, gt=0)
    unidad_tara: int | None = Field(default=None, ge=1, le=99)
    peso_bruto: Decimal | None = Field(default=None, gt=0, decimal_places=2)
    unidad_peso_bruto: int | None = Field(default=None, ge=1, le=99)
    peso_neto: Decimal | None = Field(default=None, gt=0, decimal_places=2)
    unidad_peso_neto: int | None = Field(default=None, ge=1, le=99)
    total_items: int | None = Field(default=None, gt=0)
    total_bultos: int | None = Field(default=None, gt=0)
    bultos: list[BultoIn] = Field(default_factory=list, max_length=10)
    flete: Decimal | None = Field(default=None, gt=0, decimal_places=4, description="MntFlete, informativo")
    seguro: Decimal | None = Field(default=None, gt=0, decimal_places=4, description="MntSeguro, informativo")
    pais_receptor: int | None = Field(default=None, ge=1, le=999)
    pais_destino: int | None = Field(default=None, ge=1, le=999)

    @field_validator("rut_transportadora")
    @classmethod
    def _rut(cls, v: str | None) -> str | None:
        return normalizar_rut(v) if v else None


class ExportacionIn(_Base):
    """Lo propio de los documentos de exportación (110, 111, 112)."""

    moneda: str = Field(max_length=15, description="TpoMoneda: 'DOLAR USA', 'EURO', 'LIBRA EST'...")
    tipo_cambio: Decimal | None = Field(
        default=None, gt=0, lt=1_000_000, decimal_places=4,
        description="Pesos por unidad de la moneda, el del Banco Central a la fecha de emisión")
    forma_pago: int | None = Field(default=None, ge=1, le=99, description="FmaPagExp (1, 2 cobranza, 21 sin pago...)")
    indicador_servicio: Literal[3, 4, 5, 6] | None = Field(
        default=None, description="IndServicio: 3 servicios calificados por Aduana, 4 hotelería, "
                                  "5 transporte terrestre internacional, 6 prestados en el extranjero")
    nacionalidad: int | None = Field(default=None, ge=1, le=999, description="País del receptor, tabla de Aduana")
    id_receptor: str | None = Field(default=None, max_length=20, description="NumId: id tributaria extranjera")
    aduana: AduanaIn | None = None

    @model_validator(mode="after")
    def _cambio(self) -> ExportacionIn:
        if self.moneda != "PESO CL" and self.tipo_cambio is None:
            raise ValueError("Falta el tipo de cambio: el SII exige informar también el total en pesos")
        return self


class ComisionIn(_Base):
    """Comisión u otro cargo de una liquidación factura: se descuenta del total."""

    tipo: Literal["C", "O"] = Field(default="C", description="C comisión, O otro cargo")
    glosa: str = Field(min_length=1, max_length=60)
    tasa: float | None = Field(default=None, gt=0, lt=100)
    neto: int = 0
    exento: int = 0
    iva: int | None = Field(default=None, description="Si no viene, el 19% del neto")


class EmitirDteIn(_Base):
    empresa_rut: Rut
    tipo_dte: int = Field(description="33 factura, 34 exenta, 39 boleta, 43 liquidacion factura, 46 factura de compra, "
                                      "52 guia, 56 ND, 61 NC, 110 factura, 111 ND y 112 NC de exportacion")
    receptor: ReceptorIn
    detalle: list[LineaIn] = Field(min_length=1, max_length=60)

    fecha_emision: date | None = Field(default=None, description="Por omision, hoy")
    forma_pago: int | None = Field(default=None, description="FmaPago: 1 contado, 2 credito, 3 sin costo")
    fecha_vencimiento: date | None = None
    referencias: list[ReferenciaIn] = Field(default_factory=list, max_length=40)
    descuentos_globales: list[DescuentoGlobalIn] = Field(default_factory=list, max_length=20)
    tipo_despacho: int | None = Field(default=None, description="Guias (52): TipoDespacho")
    indicador_traslado: int | None = Field(default=None, description="Guias (52): IndTraslado")
    origen: OrigenIn | None = Field(default=None, description="Origen efectivo si no es la direccion de la empresa")
    retencion_iva: Literal["total", "ninguna"] | None = Field(
        default=None,
        description="Factura de compra (46) y sus notas (56, 61): 'total' retiene todo el IVA (CodImpAdic 15). "
                    "En la 46, por omision, total.",
    )
    transporte: TransporteIn | None = Field(default=None, description="Datos del traslado (Res. 144/2026)")
    exportacion: ExportacionIn | None = Field(default=None, description="Obligatorio en 110, 111 y 112")
    comisiones: list[ComisionIn] = Field(default_factory=list, max_length=20,
                                         description="Liquidacion factura (43): comisiones y otros cargos")

    idempotency_key: str | None = Field(
        default=None,
        max_length=120,
        description="Id de la venta en el ERP. Dos POST con la misma clave devuelven el MISMO folio.",
    )
    referencia_externa: str | None = Field(default=None, max_length=120)
    encolar: bool = Field(default=True, description="false: deja el DTE en GENERADO sin enviarlo al SII")

    @field_validator("empresa_rut")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)

    @field_validator("tipo_dte")
    @classmethod
    def _tipo(cls, v: int) -> int:
        if v not in TIPOS_SOPORTADOS:
            raise ValueError(f"Tipo de DTE {v} no soportado. Soportados: {sorted(TIPOS_SOPORTADOS)}")
        return v

    @model_validator(mode="after")
    def _coherencia(self) -> EmitirDteIn:
        if self.tipo_dte in {56, 61, 111, 112} and not self.referencias:
            raise ValueError(
                "Las notas de credito/debito exigen al menos una Referencia "
                "al documento corregido"
            )
        if self.retencion_iva is not None and self.tipo_dte not in (46, 56, 61):
            # Las notas que ajustan una factura de compra (46) las emite el mismo comprador y llevan
            # la misma retencion del IVA.
            raise ValueError("La retencion de IVA solo aplica a la factura de compra (46) y a sus notas (56, 61)")
        if self.tipo_dte == 46 and self.retencion_iva is None:
            self.retencion_iva = "total"
        if self.tipo_dte == 34 and any(not ln.exento for ln in self.detalle):
            # El documento completo es exento: se fuerza, no se rechaza.
            for ln in self.detalle:
                ln.exento = True
        self._coherencia_exportacion()
        self._coherencia_liquidacion()
        return self

    def _coherencia_exportacion(self) -> None:
        if self.tipo_dte not in TIPOS_EXPORTACION:
            if self.exportacion is not None:
                raise ValueError("Los datos de exportacion solo van en los tipos 110, 111 y 112")
            if any(ln.monto is not None and ln.monto != ln.monto.to_integral_value() for ln in self.detalle):
                raise ValueError("El monto de la linea va en pesos, sin decimales")
            return
        if self.exportacion is None:
            raise ValueError("Los documentos de exportacion exigen la seccion `exportacion` (moneda y tipo de cambio)")
        for ln in self.detalle:
            ln.exento = True

    def _coherencia_liquidacion(self) -> None:
        if self.tipo_dte != 43:
            if self.comisiones:
                raise ValueError("Las comisiones solo van en la liquidacion factura (43)")
            return
        if self.descuentos_globales:
            raise ValueError("La liquidacion factura (43) no admite descuentos ni recargos globales")
        for i, ln in enumerate(self.detalle, start=1):
            if not ln.tipo_doc_liquidado:
                raise ValueError(f"Linea {i}: falta el tipo de documento que se liquida (tipo_doc_liquidado)")
            if ln.monto is None:
                raise ValueError(f"Linea {i}: falta el monto que se liquida")
        r = self.receptor
        if not (r.giro and r.direccion and r.comuna):
            raise ValueError("La liquidacion factura exige giro, direccion y comuna del receptor")


class Totales(_Base):
    neto: int = 0
    exento: int = 0
    iva: int = 0
    total: int = 0


class DteOut(_Base):
    id: str
    empresa_rut: str
    canal: str
    tipo_dte: int
    folio: int
    fecha_emision: date
    receptor_rut: str
    totales: Totales
    estado: str
    estado_sii: str | None = None
    glosa_sii: str | None = None
    track_id: str | None = None
    envio_id: str | None = None
    hash_documento: str
    idempotency_key: str | None = None
    enlaces: dict[str, str] = Field(default_factory=dict)


# --------------------------------------------------------------------- envios
class EnvioOut(_Base):
    id: str
    empresa_rut: str
    canal: str
    tipo_sobre: str
    nro_documentos: int
    track_id: str | None
    estado: str
    estado_sii: str | None
    glosa_sii: str | None
    intentos: int
    hash: str
    respuestas: dict[str, Any] | None = None


class EnviarJuntosIn(_Base):
    dte_ids: list[str] = Field(min_length=1, max_length=2000,
                               description="Documentos en GENERADO (encolar=false), en el orden en que van en el sobre")


class ResultadoCola(_Base):
    sobres_creados: int
    documentos_encolados: int
    enviados: int
    errores: list[str] = Field(default_factory=list)
    envios: list[EnvioOut] = Field(default_factory=list)


# --------------------------------------------------------------------- consultas
class ConsultaEstadoDteIn(_Base):
    empresa_rut: Rut
    tipo_dte: int
    folio: int
    rut_receptor: Rut
    monto_total: int
    fecha_emision: date
    avanzada: bool = Field(default=False, description="QueryEstDteAv (incluye la firma del DTE)")

    @field_validator("empresa_rut", "rut_receptor")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)


# --------------------------------------------------------------------- RVD
class RvdIn(_Base):
    empresa_rut: Rut
    fecha: date
    secuencia: int = Field(default=1, ge=1, description="SecEnvio: 2+ corrige un RVD ya enviado")

    @field_validator("empresa_rut")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)


class LibroGuiasIn(_Base):
    empresa_rut: Rut
    periodo: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="Periodo tributario AAAA-MM")
    folio_notificacion: int = Field(ge=1, lt=10**18,
                                    description="Folio de la notificacion del SII que pide el libro")
    folios: list[int] | None = Field(
        default=None, max_length=5000,
        description="Solo libro de guias: estas guias y no todas las del periodo (el set de pruebas)")

    @field_validator("empresa_rut")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)


class DocumentoLibroIn(_Base):
    tipo_dte: int = Field(ge=1, le=999)
    folio: int = Field(ge=1, lt=10**10)


class LibroVentasIn(LibroGuiasIn):
    documentos: list[DocumentoLibroIn] | None = Field(
        default=None, max_length=5000,
        description="Solo estos documentos, en este orden (el set de pruebas). Vacío: todos los del período")


class IvaNoRecIn(_Base):
    codigo: int = Field(description="CodIVANoRec: 1 compras destinadas a operaciones exentas, 2 facturas de "
                                    "proveedores registradas fuera de plazo, 3 gastos rechazados, "
                                    "4 entregas gratuitas recibidas, 9 otros")
    monto: int = Field(ge=0)

    @field_validator("codigo")
    @classmethod
    def _codigo(cls, v: int) -> int:
        if v not in (1, 2, 3, 4, 9):
            raise ValueError("CodIVANoRec admite 1, 2, 3, 4 o 9")
        return v


class OtroImpuestoIn(_Base):
    codigo: int = Field(ge=1, le=999, description="CodImp; 15 es IVA retenido total")
    tasa: float | None = Field(default=None, ge=0, le=100)
    monto: int = Field(ge=0)


class DetalleCompraIn(_Base):
    """Un documento recibido, tal como va en el libro de compras."""
    tipo_doc: int = Field(ge=1, le=999, description="30 factura, 33 factura electrónica, 46 factura de compra, "
                                                    "60 nota de crédito, 61 nota de crédito electrónica...")
    folio: int = Field(ge=1, lt=10**10)
    fecha: date
    rut: Rut = Field(description="RUT del emisor del documento (del receptor en una factura de compra)")
    razon_social: str | None = Field(default=None, max_length=50)
    tasa_iva: float | None = Field(default=None, ge=0, le=100)
    monto_exento: int | None = Field(default=None, ge=0)
    monto_neto: int | None = Field(default=None, ge=0)
    iva: int | None = Field(default=None, ge=0, description="IVA recuperable")
    iva_no_recuperable: list[IvaNoRecIn] = Field(default_factory=list, max_length=5)
    iva_uso_comun: int | None = Field(default=None, ge=0)
    otros_impuestos: list[OtroImpuestoIn] = Field(default_factory=list, max_length=20)
    iva_retenido_total: int | None = Field(default=None, ge=0)
    monto_total: int | None = Field(default=None, description="Si no viene se calcula")
    tipo_doc_ref: int | None = Field(default=None, ge=1, le=999)
    folio_ref: int | None = Field(default=None, ge=1, lt=10**10)

    @field_validator("rut")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)

    def a_libro(self) -> dict:
        return {
            "TpoDoc": self.tipo_doc, "NroDoc": self.folio,
            "TasaImp": self.tasa_iva if self.tasa_iva is not None else (19 if self.monto_neto else None),
            "FchDoc": self.fecha.isoformat(), "RUTDoc": self.rut, "RznSoc": self.razon_social,
            "TpoDocRef": self.tipo_doc_ref, "FolioDocRef": self.folio_ref,
            "MntExe": self.monto_exento or None, "MntNeto": self.monto_neto or None, "MntIVA": self.iva or None,
            "IVANoRec": [{"CodIVANoRec": x.codigo, "MntIVANoRec": x.monto} for x in self.iva_no_recuperable],
            "IVAUsoComun": self.iva_uso_comun or None,
            "OtrosImp": [{"CodImp": x.codigo, "TasaImp": x.tasa, "MntImp": x.monto} for x in self.otros_impuestos],
            "IVARetTotal": self.iva_retenido_total or None,
            "MntTotal": self.monto_total,
        }


class LibroComprasIn(LibroGuiasIn):
    fct_prop: float | None = Field(default=None, gt=0, lt=100,
                                   description="Factor de proporcionalidad del IVA de uso común (0.60)")
    detalles: list[DetalleCompraIn] = Field(min_length=1, max_length=5000)


# --------------------------------------------------------------------- compras
class RcvComprasIn(_Base):
    empresa_rut: Rut
    periodo: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="Periodo tributario AAAA-MM")

    @field_validator("empresa_rut")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)


class DocumentoRecibidoIn(_Base):
    empresa_rut: Rut
    rut_emisor: Rut = Field(description="RUT del proveedor que emitio el documento")
    tipo_dte: int
    folio: int = Field(ge=1)
    ambiente: Literal["certificacion", "produccion"] | None = Field(
        default=None, description="Por omision produccion: las compras reales solo existen alli")

    @field_validator("empresa_rut", "rut_emisor")
    @classmethod
    def _rut(cls, v: str) -> str:
        return normalizar_rut(v)


class AccionCompraIn(DocumentoRecibidoIn):
    accion: Literal["ACD", "RCD", "ERM", "RFP", "RFT"] = Field(
        description="ACD acepta, RCD reclama contenido, ERM recibo de mercaderias, RFP/RFT falta parcial/total")


# --------------------------------------------------------------------- salud
class ChequeoSalud(_Base):
    nivel: Literal["ok", "aviso", "error"]
    asunto: str
    detalle: str


class SaludOut(_Base):
    ambiente: str
    envio_habilitado: bool
    base_datos: str
    version: str
    chequeos: list[ChequeoSalud] = Field(default_factory=list)
