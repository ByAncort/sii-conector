"""Documentos de exportación (110, 111, 112) y liquidación factura (43).

Los casos son los de un set de pruebas real del SII (5236811, 5236813 y 5236815): cada documento se
emite, se valida contra el XSD oficial (lo hace `emitir`) y se comparan los totales.
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import crear_inquilino, emitir_dte
from lxml import etree
from pydantic import ValidationError

from sii_conector.errors import SolicitudInvalida
from sii_conector.schemas import EmitirDteIn
from sii_conector.services import emision, libro_cv, sobres
from sii_toolkit.config import SIIDTE_NS
from sii_toolkit.firma import verificar
from sii_toolkit.ted import verificar_ted
from sii_toolkit.validar import validar

NS = f"{{{SIIDTE_NS}}}"
FIRMA = "{http://www.w3.org/2000/09/xmldsig#}Signature"


@pytest.fixture()
def empresa(db):
    return crear_inquilino(db, "exporta", tipos=((43, 1, 10), (110, 1, 10), (111, 1, 10), (112, 1, 10))).empresa


def exportacion(tipo: int = 110, **cambios) -> dict:
    return {
        "empresa_rut": "76000000-0",
        "tipo_dte": tipo,
        "encolar": False,
        "receptor": {"rut": "55555555-5", "razon_social": "IMPORTADORA SL", "direccion": "Gran Via 1",
                     "ciudad": "Barcelona"},
        "detalle": [{"nombre": "CHATARRA DE ALUMINIO", "cantidad": 945, "unidad": "LT", "precio": 185}],
        "exportacion": {"moneda": "LIBRA EST", "tipo_cambio": 1250.5},
        **cambios,
    }


def liquidacion(lineas: list[tuple], **cambios) -> dict:
    return {
        "empresa_rut": "76000000-0",
        "tipo_dte": 43,
        "encolar": False,
        "receptor": {"rut": "77777777-7", "razon_social": "MANDANTE LTDA", "giro": "Comercio",
                     "direccion": "Los Leones 100", "comuna": "Providencia"},
        "detalle": [{"nombre": n, "cantidad": c, "monto": m, "tipo_doc_liquidado": t, "exento": n.startswith("EXENTO")}
                    for n, c, m, t in lineas],
        **cambios,
    }


def nodo(dte, raiz: str) -> etree._Element:
    return etree.fromstring(dte.xml).find(NS + raiz)


def valores(el: etree._Element, ruta: str) -> dict[str, str]:
    padre = el.find("/".join(NS + p for p in ruta.split("/")))
    return {h.tag.split("}")[1]: h.text for h in padre if len(h) == 0}


def test_factura_de_exportacion_con_flete_seguro_y_aduana(db, empresa):
    """Caso 5236811-1: sin pago, así que en pesos va en cero."""
    dte = emitir_dte(db, exportacion(
        exportacion={
            "moneda": "LIBRA EST", "tipo_cambio": 1250.5, "forma_pago": 21, "nacionalidad": 517,
            "aduana": {"modalidad_venta": 4, "clausula_venta": 2, "total_clausula": 5071.81, "via_transporte": 1,
                       "puerto_embarque": 906, "puerto_desembarque": 563, "unidad_tara": 9, "unidad_peso_bruto": 16,
                       "unidad_peso_neto": 16, "total_bultos": 95, "bultos": [{"tipo": 13, "cantidad": 95}],
                       "flete": 4287.21, "seguro": 3623.99, "pais_receptor": 517, "pais_destino": 517}},
        referencias=[{"tipo_documento": "810", "folio": "1"}],
        descuentos_globales=[
            {"tipo": "R", "glosa": "FLETE", "valor_tipo": "$", "valor": 4287.21, "exento": True},
            {"tipo": "R", "glosa": "SEGURO", "valor_tipo": "$", "valor": 3623.99, "exento": True}]))
    doc = nodo(dte, "Exportaciones")
    assert valores(doc, "Encabezado/Totales") == {
        "TpoMoneda": "LIBRA EST", "MntExe": "182736.2", "MntTotal": "182736.2"}
    assert valores(doc, "Encabezado/OtraMoneda") == {
        "TpoMoneda": "PESO CL", "TpoCambio": "1250.5", "MntExeOtrMnda": "0", "MntTotOtrMnda": "0"}
    aduana = valores(doc, "Encabezado/Transporte/Aduana")
    assert (aduana["CodClauVenta"], aduana["TotClauVenta"], aduana["MntFlete"]) == ("2", "5071.81", "4287.21")
    assert doc.findtext(f".//{NS}TipoBultos/{NS}CantBultos") == "95"
    assert doc.findtext(f"{NS}TED/{NS}DD/{NS}MNT") == "182736.2"
    assert (dte.mnt_neto, dte.iva, dte.mnt_exe, dte.mnt_total) == (0, 0, 0, 0)


def test_firma_y_timbre_de_exportacion(db, empresa):
    dte = emitir_dte(db, exportacion())
    raiz = etree.fromstring(dte.xml)
    doc = raiz.find(NS + "Exportaciones")
    assert verificar(raiz.find(FIRMA), doc)[0]
    assert verificar_ted(doc.find(NS + "TED"))[0]
    assert dte.mnt_total == dte.mnt_exe == 218618663  # 174.825 x 1.250,5 = 218.618.662,5


@pytest.mark.parametrize("precio, monto, total", [(27, "3", "30"), (4, None, "4.4")])
def test_recargo_de_linea_va_en_monto_entero(db, empresa, precio, monto, total):
    """Caso 5236813-1: 10% de 27 son 2,7 y el XSD solo admite RecargoMonto entero y mayor que cero."""
    dte = emitir_dte(db, exportacion(
        detalle=[{"nombre": "ASESORIAS Y PROYECTOS PROFESIONALES", "precio": precio, "recargo_pct": 10}],
        exportacion={"moneda": "EURO", "tipo_cambio": 1000, "forma_pago": 2, "indicador_servicio": 3}))
    doc = nodo(dte, "Exportaciones")
    linea = valores(doc, "Detalle")
    assert (linea["RecargoPct"], linea["MontoItem"], linea["IndExe"]) == ("10", total, "1")
    assert linea.get("RecargoMonto") == monto
    assert doc.findtext(f".//{NS}IdDoc/{NS}IndServicio") == "3"
    assert dte.mnt_total == Decimal(total) * 1000


def test_descuento_de_linea_y_tres_recargos_globales(db, empresa):
    """Caso 5236813-2."""
    dte = emitir_dte(db, exportacion(
        detalle=[{"nombre": "CIRUELAS", "cantidad": 372, "unidad": "KN", "precio": 127, "descuento_pct": 5},
                 {"nombre": "PASAS", "cantidad": 177, "unidad": "KN", "precio": 74}],
        exportacion={"moneda": "EURO", "tipo_cambio": 1000, "forma_pago": 2},
        descuentos_globales=[{"tipo": "R", "glosa": g, "valor_tipo": "$", "valor": v, "exento": True}
                             for g, v in (("FLETE", 444.39), ("SEGURO", 120.94), ("COMISIONES", 179.62))]))
    assert valores(nodo(dte, "Exportaciones"), "Encabezado/Totales")["MntTotal"] == "58724.95"
    linea = valores(nodo(dte, "Exportaciones"), "Detalle")
    assert (linea["DescuentoMonto"], linea["MontoItem"]) == ("2362", "44882")  # 5% de 47.244 son 2.362,2
    assert dte.mnt_total == 58_724_950


def test_notas_de_exportacion(db, empresa):
    nc = emitir_dte(db, exportacion(
        112, detalle=[{"nombre": "CHATARRA DE ALUMINIO", "cantidad": 315, "unidad": "LT", "precio": 185}],
        referencias=[{"tipo_documento": "110", "folio": "1", "codigo": 3, "razon": "DEVOLUCION DE MERCADERIA"}]))
    nd = emitir_dte(db, exportacion(
        111, detalle=[{"nombre": "CHATARRA DE ALUMINIO", "cantidad": 315, "unidad": "LT", "precio": 185}],
        referencias=[{"tipo_documento": "112", "folio": "1", "codigo": 1, "razon": "ANULA NOTA DE CREDITO"}]))
    for nota in (nc, nd):
        assert valores(nodo(nota, "Exportaciones"), "Encabezado/Totales")["MntTotal"] == "58275"
    with pytest.raises(ValidationError, match="Referencia"):
        EmitirDteIn.model_validate(exportacion(112))


@pytest.mark.parametrize("lineas, comisiones, esperado", [
    ([("NETO FACTURAS", 14, 854510, "30"), ("EXENTO FACTURAS", 9, 212682, "30"),
      ("NETO FACTURAS ELECTRONICAS", 64, 136677, "33"), ("EXENTO FACTURAS ELECTRONICAS", 47, 128231, "33")],
     [], (991187, 340913, 188326, 1520426)),
    ([("NETO FACTURA ELECTRÓNICA 4254", 1, 59461, "33"), ("EXENTO FACTURA ELECTRÓNICA 4254", 1, 27692, "33"),
      ("NETO FACTURA ELECTRÓNICA 4768", 1, 795217, "33"), ("EXENTO FACTURA ELECTRÓNICA 4768", 1, 464245, "33"),
      ("NETO NOTA DE CRÉDITO 328", 1, -62258, "60"), ("EXENTO NOTA DE CRÉDITO 328", 1, -20231, "60"),
      ("BOLETAS", 10557, 7959596, "35")],
     [], (8752016, 471706, 1662883, 10886605)),
    ([("NETO FACTURA ELECTRÓNICA 1515", 1, 474481, "33"), ("NETO FACTURAS ELECTRÓNICAS", 382, 186460, "33"),
      ("EXENTO FACTURAS ELECTRÓNICAS", 64, 144381, "33")],
     [("NETO COMISIÓN FIJA", 3900), ("NETO COMISIÓN VARIABLE", 9323)], (660941, 144381, 125579, 915166)),
    ([("NETO ANTICIPO FACTURACIÓN", 382, 550000, "99"), ("NETO FACTURAS", 64, 449568, "30"),
      ("EXENTO FACTURAS", 73, 208950, "30"), ("NETO FACTURAS ELECTRÓNICAS", 56, 133141, "33"),
      ("EXENTO FACTURAS ELECTRÓNICAS", 10, 1954403, "33"), ("NETO NOTA DE CRÉDITO 1981", 1, -115575, "60"),
      ("NETO LIQUIDACIÓN FACTURA ELECTRÓNICA 4554", 1, -178312, "43"),
      ("EXENTO LIQUIDACIÓN FACTURA ELECTRÓNICA 4554", 1, -179755, "43")],
     [("NETO COMISIÓN CONSIGNACION", 2727), ("NETO COMISIONES LIQUIDACIÓN FACTURA ELECTRÓNICA 4554", -8916)],
     (838822, 1983598, 159376, 2989161)),
], ids=["5236815-1", "5236815-2", "5236815-3", "5236815-4"])
def test_liquidaciones_del_set(db, empresa, lineas, comisiones, esperado):
    dte = emitir_dte(db, liquidacion(lineas, comisiones=[{"glosa": g, "neto": n} for g, n in comisiones]))
    assert (dte.mnt_neto, dte.mnt_exe, dte.iva, dte.mnt_total) == esperado
    doc = nodo(dte, "Liquidacion")
    assert [d.findtext(NS + "TpoDocLiq") for d in doc.findall(NS + "Detalle")] == [t for *_, t in lineas]
    assert len(doc.findall(NS + "Comisiones")) == len(comisiones)
    assert (doc.find(f"{NS}Encabezado/{NS}Totales/{NS}Comisiones") is not None) == bool(comisiones)


def test_comision_exenta_y_total_negativo(db, empresa):
    dte = emitir_dte(db, liquidacion([("NETO NOTA DE CREDITO 5", 1, -1000, "61")],
                                     comisiones=[{"tipo": "O", "glosa": "BODEGAJE", "exento": 500}]))
    assert (dte.mnt_neto, dte.iva, dte.mnt_total) == (-1000, -190, -1690)


def test_sobre_reenvio_y_libro_de_ventas(db, empresa):
    """El resto del camino del documento también reconoce la raíz <Exportaciones> y <Liquidacion>."""
    exp = emitir_dte(db, exportacion())
    liq = emitir_dte(db, liquidacion([("NETO FACTURAS", 1, 1000, "30")]))
    envio = sobres.enviar_juntos(db, [exp.id, liq.id], empresa.cliente_id)
    ok, errores = validar(envio.xml, "src/sii_toolkit/xsd", xsd="EnvioDTE_v10.xsd")
    assert ok, errores

    exp.estado = "RECHAZADO"
    db.flush()
    assert emision.reenviar_rechazado(db, exp.id, empresa.cliente_id).estado == "ENCOLADO"

    detalle = libro_cv.detalle_venta(exp)
    assert (detalle["TpoDoc"], detalle["MntExe"], detalle["MntTotal"]) == (110, 218618663, 218618663)


@pytest.mark.parametrize("cuerpo, motivo", [
    ({**exportacion(), "exportacion": None}, "exportacion"),
    ({**exportacion(), "exportacion": {"moneda": "EURO"}}, "tipo de cambio"),
    ({**exportacion(33)}, "110, 111 y 112"),
    (liquidacion([("NETO FACTURAS", 1, 1000, None)]), "documento que se liquida"),
    (liquidacion([("NETO FACTURAS", 1, None, "30")]), "monto que se liquida"),
    ({**liquidacion([("NETO FACTURAS", 1, 10.5, "30")])}, "sin decimales"),
    ({**exportacion(), "comisiones": [{"glosa": "X", "neto": 1}]}, "Las comisiones"),
])
def test_solicitudes_incompletas(cuerpo, motivo):
    with pytest.raises(ValidationError, match=motivo):
        EmitirDteIn.model_validate(cuerpo)


def test_total_negativo_de_exportacion_se_rechaza(db, empresa):
    with pytest.raises(SolicitudInvalida, match="negativo"):
        emitir_dte(db, exportacion(descuentos_globales=[
            {"tipo": "D", "glosa": "X", "valor_tipo": "$", "valor": 999999, "exento": True}]))


def test_descuento_entero_se_informa_tambien_en_monto(db, empresa):
    """El ERP manda el MontoItem ya calculado; con descuento entero, el SII espera además DescuentoMonto."""
    dte = emitir_dte(db, exportacion(
        detalle=[{"nombre": "PASAS", "cantidad": 10, "unidad": "KN", "precio": 100, "descuento_pct": 5, "monto": 950}]))
    linea = valores(nodo(dte, "Exportaciones"), "Detalle")
    assert (linea["DescuentoMonto"], linea["MontoItem"]) == ("50", "950")
