"""CLI de operacion:  sii-conector <comando>

    genkey     genera una llave Fernet para SII_SECRET_KEY
    init-db    crea el esquema
    api        levanta la API (uvicorn)
    worker     levanta el worker (equivale a python -m sii_conector.worker)
    salud      imprime los chequeos operativos
    cliente    da de alta un cliente (inquilino) y emite su clave de API
    demo       carga un cliente, una empresa y CAF de PRUEBA para probar sin credenciales
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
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
    return 2


if __name__ == "__main__":
    sys.exit(main())
