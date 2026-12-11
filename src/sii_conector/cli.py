"""CLI de operacion:  sii-conector <comando>

    genkey     genera una llave Fernet para SII_SECRET_KEY
    init-db    crea el esquema
    api        levanta la API (uvicorn)
    worker     levanta el worker (equivale a python -m sii_conector.worker)
    salud      imprime los chequeos operativos
    cliente    da de alta un cliente (inquilino) y emite su clave de API
    demo       carga un cliente, una empresa y CAF de PRUEBA para probar sin credenciales
    caf-prueba     escribe archivos XML de CAF FALSOS para cargarlos a mano
    folios-prueba  carga CAF FALSOS en una empresa de certificacion (la crea si no existe)
    pfx-prueba     genera un certificado .pfx FALSO con el RUT del titular
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path


def _genkey() -> int:
    from cryptography.fernet import Fernet

    print(Fernet.generate_key().decode())
    return 0


def _init_db() -> int:
    from .config import settings
    from .db import crear_tablas

    crear_tablas()
    print(f"esquema creado en {settings.database_url}")
    return 0


def _api(host: str, port: int, reload: bool) -> int:
    import uvicorn

    uvicorn.run("sii_conector.main:app", host=host, port=port, reload=reload)
    return 0


def _worker(argv: list[str]) -> int:
    from .worker import main as worker_main

    return worker_main(argv)


def _salud() -> int:
    from .db import crear_tablas, sesion
    from .services import salud as svc

    crear_tablas()
    with sesion() as db:
        chequeos = svc.chequear(db)
    print(json.dumps(chequeos, indent=2, ensure_ascii=False))
    return 1 if any(c["nivel"] == "error" for c in chequeos) else 0


def _cliente(slug: str, nombre: str, plan: dict) -> int:
    from .db import crear_tablas, sesion
    from .services import clientes as svc

    crear_tablas()
    with sesion() as db:
        cliente, clave = svc.crear_cliente(db, slug, nombre or slug)
        if any(v is not None for v in plan.values()):
            svc.fijar_limites(db, cliente, plan)
        limites = svc.limites_de(cliente)
    print(f"cliente  : {cliente.slug}")
    print(f"clave API: {clave}")
    print(f"plan     : ritmo {limites['limite_api_minuto'] or 'default'} req/min, "
          f"emision {limites['limite_emision_minuto'] or 'default'} req/min, "
          f"cuota {limites['cuota_documentos_mes'] or 'sin tope'} doc/mes, "
          f"{limites['cuota_empresas'] or 'sin tope'} empresa(s)")
    print()
    print("Guardela ahora: en la base queda solo su hash y no se puede recuperar.")
    return 0


def _demo(fixtures: Path) -> int:
    """Alta de una empresa de prueba con el certificado y los CAF falsos del toolkit.

    Sirve para recorrer la API completa sin tener certificado real ni postulacion ante el SII:
    el `.pfx` es autofirmado y los CAF estan firmados con llaves propias, asi que el XML se
    genera, se timbra, se firma y valida contra los XSD, pero el SII lo rechazaria. Con
    SII_ENVIO_HABILITADO=false nada sale a internet.
    """
    from sqlalchemy import select

    from .db import crear_tablas, sesion
    from .models import Cliente, Empresa
    from .secretos import cargar_certificado, cifrar
    from .services import clientes as svc_clientes
    from .services import folios

    pfx = fixtures / "certificado_prueba.pfx"
    generador = fixtures / "generar_caf_prueba.py"
    if not pfx.exists() or not generador.exists():
        print(f"Faltan los fixtures de prueba en {fixtures}", file=sys.stderr)
        return 2

    sys.path.insert(0, str(fixtures))
    from generar_caf_prueba import main as generar_caf  # type: ignore[import-not-found]

    rut = "76000000-0"
    razon_social = "EMPRESA DE PRUEBA SPA"
    clave = cifrar("prueba123")
    # El firmante es el titular del certificado, no la empresa: son RUT distintos.
    rut_firmante = cargar_certificado(str(pfx), clave).rut or rut

    crear_tablas()
    clave_api = None
    with sesion() as db:
        cliente = db.scalar(select(Cliente).where(Cliente.slug == "demo"))
        if cliente is None:
            cliente, clave_api = svc_clientes.crear_cliente(db, "demo", "Cliente de demostracion")
            print(f"cliente demo creado | clave API: {clave_api}")
        else:
            print("cliente demo ya existia (su clave de API no se puede recuperar;"
                  " emita otra con: sii-conector cliente ...)")

        emp = db.scalar(select(Empresa).where(Empresa.rut == rut, Empresa.cliente_id == cliente.id))
        if emp is None:
            emp = Empresa(
                cliente_id=cliente.id,
                ambiente="certificacion",
                rut=rut,
                razon_social=razon_social,
                giro="Servicios informaticos",
                acteco=620200,
                dir_origen="Av. Providencia 1234",
                cmna_origen="Providencia",
                ciudad_origen="Santiago",
                correo="intercambio@ejemplo.cl",
                fch_resol=date(2026, 1, 15),
                nro_resol=0,
                rut_envia=rut_firmante,
                certificado_path=str(pfx),
                certificado_password=clave,
            )
            db.add(emp)
            db.flush()
            print(f"empresa {rut} creada (firmante {rut_firmante})")
        else:
            print(f"empresa {rut} ya existia")

        # Los CAF se generan con la fecha de hoy: uno de mas de 6 meses se considera vencido.
        for tipo, desde, hasta in ((33, 1, 100), (39, 101, 300), (61, 301, 320)):
            try:
                caf = folios.registrar_caf(
                    db, emp, generar_caf(rut, razon_social, tipo, desde, hasta).encode("utf-8")
                )
                print(f"CAF tipo {caf.tipo_dte} folios {caf.folio_desde}-{caf.folio_hasta} cargado")
            except Exception as exc:  # noqa: BLE001
                print(f"CAF tipo {tipo}: {exc}")
    print()
    print("Listo. Levante la API y pruebe /docs:")
    print("  uvicorn sii_conector.main:app --reload")
    if clave_api:
        print(f'  curl -H "X-API-Key: {clave_api}" http://127.0.0.1:8000/v1/mi-cuenta')
    return 0


def _rut(texto: str) -> str:
    """Normaliza y valida el digito verificador: '78.537.934-9' -> '78537934-9'."""
    from sii_toolkit.envio import dv_rut, split_rut

    cuerpo, dv = split_rut(texto)
    if dv_rut(cuerpo) != dv:
        raise argparse.ArgumentTypeError(f"RUT invalido (digito verificador): {texto}")
    return f"{int(cuerpo)}-{dv}"


def _tipos(texto: str) -> list[int]:
    try:
        return [int(t) for t in texto.split(",") if t.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Tipos invalidos: {texto} (ej. 33,39,61)") from exc


def _pfx_prueba(rut: str, nombre: str, clave: str, salida: Path, dias: int) -> int:
    from .pruebas import generar_pfx

    salida.write_bytes(generar_pfx(rut, nombre, clave, dias))
    print(f"certificado FALSO de {rut} ({nombre}) escrito en {salida} | clave: {clave} | "
          f"vence en {dias} dias")
    print("El SII rechaza todo lo que se firme con el: solo para pruebas.")
    return 0


def _caf_prueba(rut: str, razon_social: str, tipos: list[int], desde: int, cantidad: int,
                salida: Path) -> int:
    """Solo escribe los XML (uno por tipo); no toca la base. Se cargan despues a mano."""
    from .pruebas import generar_caf

    if cantidad < 1 or desde < 1:
        print("--desde y --cantidad deben ser 1 o mas", file=sys.stderr)
        return 2
    salida.mkdir(parents=True, exist_ok=True)
    hasta = desde + cantidad - 1
    for tipo in tipos:
        archivo = salida / f"caf_{rut}_T{tipo}_F{desde}-{hasta}.xml"
        archivo.write_text(generar_caf(rut, razon_social, tipo, desde, hasta), encoding="utf-8")
        print(f"{archivo}")
    print("CAF FALSOS de certificacion (IDK 100): el SII rechaza lo timbrado con ellos.")
    print(f"Carguelos con POST /v1/empresas/{rut}/caf (campo de formulario 'archivo').")
    return 0


def _folios_prueba(rut: str, slug: str, tipos: list[int], cantidad: int, desde: int | None,
                   razon_social: str | None, rut_firmante: str) -> int:
    from sqlalchemy import func, select

    from .db import crear_tablas, sesion
    from .models import Caf, Cliente, Empresa
    from .pruebas import generar_caf, generar_pfx
    from .secretos import cifrar
    from .services import folios

    if cantidad < 1:
        print("--cantidad debe ser 1 o mas", file=sys.stderr)
        return 2
    crear_tablas()
    with sesion() as db:
        cliente = db.scalar(select(Cliente).where(Cliente.slug == slug))
        if cliente is None:
            print(f"No existe el cliente {slug!r}. Creelo con: sii-conector cliente {slug}",
                  file=sys.stderr)
            return 2
        emp = db.scalar(select(Empresa).where(Empresa.rut == rut, Empresa.cliente_id == cliente.id))
        if emp is None:
            # Empresa de prueba con datos provisorios y un certificado falso guardado cifrado en
            # la base (como si se hubiera subido por POST /v1/empresas/{rut}/certificado).
            clave_pfx = "prueba123"
            emp = Empresa(
                cliente_id=cliente.id,
                ambiente="certificacion",
                rut=rut,
                razon_social=razon_social or f"EMPRESA DE PRUEBA {rut}",
                giro="Servicios",
                acteco=620200,
                dir_origen="Direccion de prueba 123",
                cmna_origen="Santiago",
                ciudad_origen="Santiago",
                correo="intercambio@ejemplo.cl",
                fch_resol=date(2026, 1, 15),
                nro_resol=0,
                rut_envia=rut_firmante,
                certificado_pfx=cifrar(generar_pfx(rut_firmante, "FIRMANTE DE PRUEBA", clave_pfx)),
                certificado_password=cifrar(clave_pfx),
                certificado_vence=date.today() + timedelta(days=365),
            )
            db.add(emp)
            db.flush()
            print(f"empresa {rut} creada en certificacion para el cliente {slug} "
                  f"(datos provisorios, certificado falso del firmante {rut_firmante})")
        elif emp.ambiente != "certificacion":
            print(f"La empresa {rut} esta en {emp.ambiente}: los folios falsos son solo para "
                  "certificacion.", file=sys.stderr)
            return 2

        errores = 0
        for tipo in tipos:
            inicio = desde
            if inicio is None:
                ultimo = db.scalar(select(func.max(Caf.folio_hasta)).where(
                    Caf.empresa_id == emp.id, Caf.tipo_dte == tipo))
                inicio = (ultimo or 0) + 1
            fin = inicio + cantidad - 1
            try:
                caf = folios.registrar_caf(
                    db, emp, generar_caf(rut, emp.razon_social, tipo, inicio, fin).encode("utf-8"))
                print(f"CAF tipo {caf.tipo_dte}: folios {caf.folio_desde}-{caf.folio_hasta} cargados")
            except Exception as exc:  # noqa: BLE001
                errores += 1
                print(f"CAF tipo {tipo}: {exc}", file=sys.stderr)
    print("Folios FALSOS: el SII rechaza los documentos timbrados con ellos.")
    return 1 if errores else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sii-conector", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("genkey", help="genera una llave Fernet")
    sub.add_parser("init-db", help="crea el esquema")
    sub.add_parser("salud", help="imprime los chequeos operativos")
    p_cli = sub.add_parser("cliente", help="da de alta un cliente y emite su clave de API")
    p_cli.add_argument("slug", help="identificador: minusculas, numeros y guiones")
    p_cli.add_argument("--nombre", default="", help="razon social o nombre visible")
    p_cli.add_argument("--req-minuto", type=int, help="limite general de requests/minuto (0 = sin tope)")
    p_cli.add_argument("--emision-minuto", type=int, help="limite de emisiones/minuto (0 = sin tope)")
    p_cli.add_argument("--docs-mes", type=int, help="cuota de documentos por mes (0 = sin tope)")
    p_cli.add_argument("--empresas", type=int, help="tope de empresas (0 = sin tope)")
    p_api = sub.add_parser("api", help="levanta la API")
    p_api.add_argument("--host", default="127.0.0.1")
    p_api.add_argument("--port", type=int, default=8000)
    p_api.add_argument("--reload", action="store_true")
    p_w = sub.add_parser("worker", help="levanta el worker")
    p_w.add_argument("--once", action="store_true")
    p_w.add_argument("--job", action="append")
    p_demo = sub.add_parser("demo", help="carga datos de PRUEBA (certificado y CAF falsos)")
    p_demo.add_argument(
        "--fixtures",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "tests" / "fixtures",
    )
    p_caf = sub.add_parser("caf-prueba", help="escribe archivos XML de CAF FALSOS (no toca la base)")
    p_caf.add_argument("rut", type=_rut, help="RUT de la empresa emisora, ej. 78537934-9")
    p_caf.add_argument("--razon-social", required=True, help="razon social (va en el CAF)")
    p_caf.add_argument("--tipos", type=_tipos, default=[33, 34, 39, 41, 52, 56, 61],
                       help="tipos de DTE separados por coma (default 33,34,39,41,52,56,61)")
    p_caf.add_argument("--desde", type=int, default=1, help="primer folio (default 1)")
    p_caf.add_argument("--cantidad", type=int, default=100, help="folios por tipo (default 100)")
    p_caf.add_argument("--salida", type=Path, required=True, help="carpeta donde escribir los XML")
    p_fol = sub.add_parser(
        "folios-prueba",
        help="carga CAF FALSOS en una empresa de certificacion (la crea si no existe)",
    )
    p_fol.add_argument("rut", type=_rut, help="RUT de la empresa emisora, ej. 78537934-9")
    p_fol.add_argument("--cliente", required=True, help="slug del cliente dueno de la empresa")
    p_fol.add_argument("--tipos", type=_tipos, default=[33, 34, 39, 41, 52, 56, 61],
                       help="tipos de DTE separados por coma (default 33,34,39,41,52,56,61)")
    p_fol.add_argument("--cantidad", type=int, default=100, help="folios por tipo (default 100)")
    p_fol.add_argument("--desde", type=int,
                       help="primer folio (default: el siguiente al ultimo cargado de cada tipo)")
    p_fol.add_argument("--razon-social", help="solo al crear la empresa")
    p_fol.add_argument("--rut-firmante", type=_rut, default="11111111-1",
                       help="titular del certificado falso, solo al crear la empresa")
    p_pfx = sub.add_parser("pfx-prueba", help="genera un certificado .pfx FALSO (autofirmado)")
    p_pfx.add_argument("rut", type=_rut, help="RUT del titular (persona que firma)")
    p_pfx.add_argument("--nombre", default="FIRMANTE DE PRUEBA", help="nombre del titular")
    p_pfx.add_argument("--clave", default="prueba123", help="clave del .pfx (default prueba123)")
    p_pfx.add_argument("--salida", type=Path, required=True, help="archivo .pfx a escribir")
    p_pfx.add_argument("--dias", type=int, default=365, help="vigencia en dias (default 365)")

    args = parser.parse_args(argv)
    if args.cmd == "genkey":
        return _genkey()
    if args.cmd == "init-db":
        return _init_db()
    if args.cmd == "salud":
        return _salud()
    if args.cmd == "cliente":
        return _cliente(args.slug, args.nombre, {
            "limite_api_minuto": args.req_minuto,
            "limite_emision_minuto": args.emision_minuto,
            "cuota_documentos_mes": args.docs_mes,
            "cuota_empresas": args.empresas,
        })
    if args.cmd == "api":
        return _api(args.host, args.port, args.reload)
    if args.cmd == "worker":
        extra = (["--once"] if args.once else []) + [a for j in (args.job or []) for a in ("--job", j)]
        return _worker(extra)
    if args.cmd == "demo":
        return _demo(args.fixtures)
    if args.cmd == "caf-prueba":
        return _caf_prueba(args.rut, args.razon_social, args.tipos, args.desde, args.cantidad,
                           args.salida)
    if args.cmd == "folios-prueba":
        return _folios_prueba(args.rut, args.cliente, args.tipos, args.cantidad, args.desde,
                              args.razon_social, args.rut_firmante)
    if args.cmd == "pfx-prueba":
        return _pfx_prueba(args.rut, args.nombre, args.clave, args.salida, args.dias)
    return 2


if __name__ == "__main__":
    sys.exit(main())
