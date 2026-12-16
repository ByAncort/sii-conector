# Conector SII (Chile)

Puente propio entre un sistema de negocio (ERP, POS, SaaS) y el **Servicio de Impuestos Internos**,
sin proveedores intermediarios. Emite, timbra, firma, valida, envía y sigue documentos tributarios
electrónicos.

**Multi-cliente de entrada**: una instancia sirve a todos los clientes del ERP. Cada uno tiene sus
empresas, su certificado, sus CAF, sus folios y su propio ambiente (uno certificando mientras otro
ya factura). La clave de API identifica al cliente y todo se filtra por él.

Es la implementación ejecutable del vault `Documents/Obsidian/SII Integrations`, construida sobre
el toolkit probado que allí se documenta.

- **API síncrona** (FastAPI): `POST /v1/dte` devuelve en milisegundos el documento firmado y su
  timbre, listos para imprimir.
- **Worker asíncrono**: agrupa en sobres, sube al SII, sigue el `TRACKID`, envía el RVD diario y
  alerta por certificado o CAF por vencer.
- **Avisos al ERP**: webhook por cliente firmado con HMAC-SHA256 cuando el SII acepta, repara o
  rechaza un documento. Cola durable con reintentos, nada de polling.
- **Límites por cliente**: ritmo (requests/minuto, con `X-RateLimit-*` y `Retry-After`) y cuota de
  volumen del mes. La cuota se cobra **antes** de reservar folio: quedarse sin plan no gasta folios.
- **Modo offline**: con `SII_ENVIO_HABILITADO=false` todo se arma y se valida contra los XSD
  oficiales sin tocar internet. Así se desarrolla y así corre la suite de tests.

El *por qué* de cada decisión, las alternativas descartadas y lo que falta para producción están
en **[ARQUITECTURA.md](ARQUITECTURA.md)**.

---

## Partir en 5 minutos (sin credenciales del SII)

```powershell
cd C:\Users\user\Documents\sii-conector
uv venv --python 3.11
uv pip install -e ".[dev,impresion]"
```

Configuración mínima (`.env`; hay una plantilla en `.env.example`):

```powershell
.venv\Scripts\python.exe -m sii_conector.cli genkey    # pegue el resultado en SII_SECRET_KEY
```

Datos de prueba (crea un cliente `demo` y **le imprime su clave de API**) y servidor:

```powershell
.venv\Scripts\python.exe -m sii_conector.cli demo
```

```powershell
.venv\Scripts\python.exe -m uvicorn sii_conector.main:app --reload
```

Abra <http://127.0.0.1:8000/docs>. El comando `demo` carga un cliente, una empresa (`76000000-0`),
un certificado **autofirmado** y CAF **falsos** con la fecha de hoy: el XML se genera, se timbra,
se firma y valida contra los esquemas oficiales, pero el SII lo rechazaría. Sirve para recorrer la
API completa antes de tener certificado real y postulación aprobada.

Use la clave que imprimió el `demo` en la cabecera `X-API-Key` de todos los ejemplos.

### Folios y certificado falsos para cualquier RUT

Para probar con el RUT de una empresa real antes de tener sus folios de certificación. El SII
**rechaza** todo lo que se haga con este material: solo sirve con `SII_ENVIO_HABILITADO=false`.

**Archivos para cargar a mano** (no tocan la base). Escriben en `data\prueba\` del proyecto:

```powershell
docker compose run --rm --no-deps -v ${PWD}\data\prueba:/salida api sii-conector caf-prueba 78537934-9 --razon-social "EMPRESA 78537934 SPA" --salida /salida
```

```powershell
docker compose run --rm --no-deps -v ${PWD}\data\prueba:/salida api sii-conector pfx-prueba 11111111-1 --nombre "FIRMANTE DE PRUEBA" --salida /salida/firmante.pfx
```

`caf-prueba` deja un XML por tipo (`caf_<rut>_T<tipo>_F<desde>-<hasta>.xml`; opciones `--tipos`,
`--desde`, `--cantidad`), que se sube con `POST /v1/empresas/{rut}/caf`. El `.pfx` se sube con
`POST /v1/empresas/{rut}/certificado`.

**O cargarlos directo** en la base, sin archivos:

```powershell
docker compose exec api sii-conector folios-prueba 78537934-9 --cliente erp
```

Carga 100 folios falsos de cada tipo (33, 34, 39, 41, 52, 56, 61) en esa empresa del cliente `erp`
(el cliente se crea antes con `sii-conector cliente erp`). Si la empresa no existe, la crea en
`certificacion` con datos provisorios y un certificado falso guardado cifrado en la base. Repetido,
carga el **siguiente** rango (101-200, ...). Opciones: `--tipos 33,61`, `--cantidad 500`,
`--desde 1`, y al crear la empresa `--razon-social` y `--rut-firmante`.

El `.pfx` falso lleva el RUT del titular donde lo ponen las entidades acreditadas, y el conector
exige que sea el `rut_firmante` de la empresa. La clave por defecto es `prueba123` (`--clave` para otra) y vence en un año (`--dias`).

### Emitir una factura

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/v1/dte -H "X-API-Key: sii_su_clave" -H "Content-Type: application/json" -d '{\"empresa_rut\":\"76000000-0\",\"tipo_dte\":33,\"forma_pago\":1,\"idempotency_key\":\"SO-1001\",\"receptor\":{\"rut\":\"77777777-7\",\"razon_social\":\"CLIENTE LTDA\",\"giro\":\"Comercio\",\"direccion\":\"Los Leones 100\",\"comuna\":\"Providencia\"},\"detalle\":[{\"nombre\":\"Licencia anual\",\"cantidad\":2,\"precio\":250000}]}'
```

```json
{
  "id": "a07a282b905741958c878efb012c923b",
  "tipo_dte": 33, "folio": 1, "fecha_emision": "2026-11-24",
  "totales": { "neto": 500000, "exento": 0, "iva": 95000, "total": 595000 },
  "estado": "ENCOLADO",
  "hash_documento": "5de74665837109e2...",
  "enlaces": { "xml": "/v1/dte/a07a.../xml", "timbre_png": "/v1/dte/a07a.../timbre.png" }
}
```

Repetir el POST con la misma `idempotency_key` devuelve **el mismo folio**: reintentar no consume
folios. Después, `POST /v1/cola/procesar` arma el sobre y lo valida (o lo envía, si el envío está
habilitado).

---

## Endpoints

Dos niveles de acceso, a propósito separados:

| Cabecera | Quién | Puede |
|---|---|---|
| `X-Admin-Key` | tú, operador del conector | dar de alta clientes y emitir/revocar sus claves. **No** puede emitir documentos |
| `X-API-Key` | cada cliente del ERP | operar sus propias empresas. **No** puede crear clientes ni ver otra cuenta |

| Método | Ruta | Para qué |
|---|---|---|
| `POST` | `/v1/admin/clientes` | da de alta un cliente; devuelve su clave de API **una sola vez** |
| `GET` | `/v1/admin/clientes` | lista los clientes con sus empresas y claves activas |
| `POST` | `/v1/admin/clientes/{slug}/claves` | emite otra clave (para rotar sin cortar el servicio) |
| `DELETE` | `/v1/admin/clientes/{slug}/claves/{prefijo}` | revoca una clave |
| `POST` | `/v1/admin/clientes/{slug}/desactivar` | corta el acceso sin borrar nada |
| `PUT` | `/v1/admin/clientes/{slug}/limites` | define el plan: ritmo y cuotas |
| `GET` | `/v1/admin/clientes/{slug}/consumo` | consumo del periodo (para facturar) |
| `GET` | `/v1/mi-cuenta` | lo que el cliente sabe de sí mismo, con su plan |
| `GET` | `/v1/mi-cuenta/consumo` | gastado y disponible del mes, y saldo de ritmo |
| `PUT` | `/v1/mi-cuenta/webhook` | define la URL de avisos; devuelve el secreto HMAC una vez |
| `GET` | `/v1/mi-cuenta/webhook/entregas` | últimas entregas, para depurar |
| `POST` | `/v1/empresas` | registra un emisor (resolución, firmante, ambiente) |
| `POST` | `/v1/empresas/{rut}/certificado` | sube el `.pfx`; queda cifrado en la base |
| `POST` | `/v1/empresas/{rut}/caf` | carga un archivo de folios del SII; lo guarda cifrado |
| `GET` | `/v1/empresas/{rut}/folios` | stock de folios por tipo (vigile esto) |
| `POST` | `/v1/dte` | **emite** un documento: folio, TED, firma, XSD, cola |
| `GET` | `/v1/dte` · `/v1/dte/{id}` | búsqueda y detalle |
| `GET` | `/v1/dte/{id}/xml` | bytes exactos del `<DTE>` firmado (el documento legal) |
| `GET` | `/v1/dte/{id}/timbre.png` · `timbre.svg` · `ted.xml` | PDF417 del timbre para la representación impresa |
| `POST` | `/v1/dte/{id}/anular` | anula lo que **no** llegó al SII (si llegó: nota de crédito) |
| `POST` | `/v1/cola/procesar` | ejecuta el ciclo de la cola a mano |
| `POST` | `/v1/envios` | sube en **un** sobre, y en ese orden, documentos emitidos con `encolar: false` (los sets de certificación) |
| `GET` | `/v1/envios` · `/v1/envios/{id}` | sobres, `TRACKID` y respuestas del SII |
| `POST` | `/v1/envios/{id}/reintentar` | reintenta un sobre fallido (bloqueado si ya tiene `TRACKID`) |
| `POST` | `/v1/envios/{id}/consultar` | fuerza `QueryEstUp` / consulta REST de boletas |
| `POST` | `/v1/consultas/estado-dte` | `QueryEstDte` / `QueryEstDteAv` de un folio puntual |
| `POST` | `/v1/rvd` | Resumen de Ventas Diarias de una fecha (o su corrección) |
| `GET` | `/v1/salud` | certificado, CAF, folios, RVD pendiente, cola |
| `GET` | `/health` | liveness/readiness, sin autenticación |

Un recurso de otro cliente responde **404**, no 403: no se confirma que exista en otra cuenta.

### Límites

Cada respuesta autenticada trae el saldo de ritmo:

```http
X-RateLimit-Clase: emision      (api para el resto de los endpoints)
X-RateLimit-Limit: 120
X-RateLimit-Remaining: 117
```

Dos 429 distintos, y el ERP debe tratarlos distinto:

| Respuesta | Qué pasó | Qué hacer |
|---|---|---|
| `429` `error: limite_de_tasa` + `Retry-After: 19` | va más rápido que su plan | reintentar después de `Retry-After` |
| `429` `error: cuota_excedida` | agotó el volumen del mes (o su tope de empresas) | **no** reintentar; subir el plan o esperar el mes |

Hay dos clases de ritmo porque no todos los requests cuestan lo mismo: `emision` (más baja) cubre
lo que firma con RSA y valida XSD — `POST /v1/dte`, la cola, el RVD y las consultas al SII — y
`api` cubre todo lo demás. Un cliente no puede gastar su presupuesto general contra el endpoint
caro.

Un reintento con la misma `idempotency_key` devuelve el mismo documento y **no** consume cuota.
El plan se define por cliente (`0` = sin límite) y `GET /v1/mi-cuenta/consumo` muestra cuánto
queda. El saldo de *ritmo* es por proceso de API; la *cuota* es exacta — ver `ARQUITECTURA.md`
§2.2.

### Avisos al ERP (webhook)

```http
POST https://su-erp/sii-webhook
X-SII-Evento: dte.aceptado
X-SII-Entrega: 9f3c...            (id estable: úselo para deduplicar)
X-SII-Firma: sha256=<hmac del cuerpo con su secreto>

{"id":"9f3c...","dte_id":"5ec3...","tipo_dte":33,"folio":1,"empresa_rut":"76500000-9",
 "estado":"ACEPTADO","estado_sii":"EPR","track_id":"9876543210",
 "idempotency_key":"OV-77","enlace_xml":"/v1/dte/5ec3.../xml"}
```

Eventos: `dte.enviado`, `dte.aceptado`, `dte.reparo`, `dte.rechazado`, `envio.error`.

`envio.error` llega **por documento** (con `dte_id`, `estado` `ENCOLADO` y el motivo en
`glosa_sii`) cada vez que un documento no puede salir: envío deshabilitado
(`SII_ENVIO_HABILITADO=false`), subida fallida (reintentando o con los reintentos agotados) o sobre
que no se pudo armar. Se avisa una vez por situación, no en cada ciclo de la cola. Cuando el
documento por fin sale, `dte.enviado` llega con `glosa_sii` en `null`. Al agotar los reintentos
llega además el aviso del sobre (con `envio_id`, sin `dte_id`). Corregida la configuración,
`POST /v1/envios/{envio_id}/reintentar` vuelve a subir el sobre con una ronda nueva de reintentos
(el `envio_id` viene en `GET /v1/dte/{id}`).

Verifique **siempre** la firma antes de confiar en el cuerpo:

```python
import hashlib, hmac
esperada = "sha256=" + hmac.new(SECRETO.encode(), cuerpo_crudo, hashlib.sha256).hexdigest()
assert hmac.compare_digest(request.headers["X-SII-Firma"], esperada)
```

Garantías: **al menos una vez** (puede repetirse; deduplique por `id`) y sin orden garantizado
(cada aviso trae el estado completo, quédese con el último). El cuerpo nunca lleva el XML: ese se
descarga autenticado desde `enlace_xml`.

Tipos cubiertos: **33** factura, **34** exenta, **39** boleta, **41** boleta exenta, **52** guía,
**56** nota de débito, **61** nota de crédito.

---

## Puesta en producción

1. **Certificado digital** de persona natural (el firmante autorizado), en `data/certs/` o en un
   volumen montado. Nunca en el repositorio.
2. **Postulación aprobada** y set de pruebas superado ante el SII
   (vault: `05 Certificación/Proceso de certificación paso a paso`).
3. `.env` de producción:

```ini
SII_AMBIENTE=produccion
SII_DATABASE_URL=postgresql+psycopg://sii:...@db:5432/sii
SII_SECRET_KEY=<llave Fernet propia, en el gestor de secretos>
SII_ADMIN_KEY=<clave de administración, en el gestor de secretos>
SII_ENVIO_HABILITADO=true
```

Las claves de los clientes no van en la configuración: se emiten por API o CLI y en la base queda
solo su hash.

4. Dos procesos:

```powershell
uvicorn sii_conector.main:app --host 0.0.0.0 --port 8000 --workers 4
```

```powershell
python -m sii_conector.worker
```

El arranque **falla** si falta `SII_SECRET_KEY` o `SII_ADMIN_KEY` en producción, y avisa si ve
SQLite. Los CAF se rechazan si su `IDK` no corresponde al ambiente **de la empresa**.

### Incorporar un cliente

```powershell
.venv\Scripts\python.exe -m sii_conector.cli cliente ferreteria-lopez --nombre "Ferretería López SpA" --docs-mes 5000 --empresas 1
```

Devuelve su clave de API (una sola vez). Con ella, el ERP del cliente: registra su empresa en
`certificacion` → sube su `.pfx` → carga CAF de certificación → hace el set de pruebas. Cuando el
SII lo autoriza, se cambia esa empresa a `produccion` y carga sus CAF reales. **Los demás clientes
no se enteran de nada**: cada empresa tiene su propio ambiente.

### Docker

```powershell
docker compose up --build
```

Levanta PostgreSQL, la API y el worker desde la misma imagen. La API queda solo en
`127.0.0.1:8000` del servidor.

**Junto al ERP en el mismo servidor.** El backend del ERP corre en su propio compose, así que para
él `localhost` es su contenedor. `docker-compose.erp.yml` une la API y el worker a la red del ERP;
se activa en el `.env` del conector (en Linux el separador es `:`):

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.erp.yml
# Red del ERP: ver `docker network ls`
ERP_DOCKER_NETWORK=erp_modular_default
```

y en el `.env` del ERP: `SII_CONECTOR_URL=http://sii-conector:8000` y
`SII_CONECTOR_WEBHOOK_BASE_URL=http://backend:9000`. El ERP tiene que estar arriba primero.

---

## Configuración

| Variable | Default | Qué hace |
|---|---|---|
| `SII_AMBIENTE` | `certificacion` | ambiente **máximo** del despliegue y default de las empresas nuevas. Uno de `certificacion` rechaza empresas en producción |
| `SII_DATABASE_URL` | SQLite en `data/` | PostgreSQL en producción |
| `SII_SECRET_KEY` | — | llave Fernet que cifra CAF, certificados y secretos de webhook |
| `SII_ADMIN_KEY` | — | clave de administración (altas de clientes). No permite emitir |
| `SII_ENVIO_HABILITADO` | `false` | interruptor maestro: en `false` nada sale hacia el SII |
| `SII_MAX_DTE_POR_SOBRE` | `50` | agrupación (el SII admite 2.000; boletas 500) |
| `SII_INTERVALO_COLA` | `10` s | cada cuánto arma y sube sobres |
| `SII_INTERVALO_ESTADOS` | `120` s | cada cuánto reconsulta `TRACKID` sin estado final |
| `SII_SOBRES_POR_CICLO` | `2` | tope por ciclo y por (empresa, canal): equidad entre clientes |
| `SII_LIMITES_HABILITADOS` | `true` | interruptor general de ritmo y cuotas |
| `SII_LIMITE_API_MINUTO` | `600` | ritmo general por cliente (0 = sin límite) |
| `SII_LIMITE_EMISION_MINUTO` | `120` | ritmo de los endpoints caros |
| `SII_CUOTA_DOCUMENTOS_MES` | `0` | cuota mensual por defecto (0 = sin cuota) |
| `SII_CUOTA_EMPRESAS` | `0` | tope de empresas por cliente |
| `SII_AVISO_CUOTA_PCT` | `80` | a partir de qué % `/v1/salud` avisa |
| `SII_RVD_HORA` | `23:55` | hora (de Chile) del Resumen de Ventas Diarias |
| `SII_INTERVALO_WEBHOOKS` | `15` s | cada cuánto se entregan los avisos pendientes |
| `SII_WEBHOOK_REINTENTOS_MAX` | `6` | reintentos de un aviso antes de darlo por fallido |
| `SII_WORKER_EN_PROCESO` | `false` | `true`: la API levanta el worker en un hilo (un contenedor) |
| `SII_ALERTA_FOLIOS_MINIMOS` | `50` | umbral de aviso en `/v1/salud` |

Lista completa en `.env.example`.

---

## Desarrollo

```powershell
.venv\Scripts\python.exe -m pytest -q
```

```powershell
.venv\Scripts\python.exe -m ruff check src tests
```

124 tests, todos offline. Cubren:

- **Aislamiento multi-cliente** (28 tests): acceso cruzado por HTTP y por servicio, emitir para la
  empresa de otro, idempotencia que no cruza cuentas, folios independientes, el mismo RUT en dos
  clientes, salud que no menciona empresas ajenas, claves revocadas y rotación, avisos que no se
  filtran al cliente equivocado, firma HMAC del webhook y validación anti-SSRF de su URL.
- **Folios**: reserva atómica con 8 hilos en paralelo exigiendo 8 folios distintos, CAF de otro
  ambiente, CAF vencido, reservas huérfanas.
- **Emisión**: totales (afecto, exento, descuento global, boleta con precio bruto), verificación de
  la firma y del timbre, validación contra `DTE_v10`, `EnvioBOLETA_v11` y `ConsumoFolio_v10`.
- **Sobres**: **firmas que siguen válidas dentro del sobre** (la trampa clásica), agrupación,
  límite por sobre y tope por ciclo.
- **Límites** (27 tests): matemática de la cubeta, 429 con `Retry-After`, presupuesto de emisión
  separado del general, `0` = sin límite, el interruptor general, cambio de plan en caliente,
  cuota que no gasta folio, reintento idempotente que no cobra, renovación por periodo, cuota de
  empresas y los avisos de `/v1/salud`.
- **Worker** (scheduler, RVD, webhooks) y el **contrato HTTP** completo, incluido el onboarding de
  un cliente de punta a punta.

```
src/sii_conector/
  api/          FastAPI: solo traduce HTTP ↔ servicios
    deps.py       la clave de API → Cliente; aquí vive la frontera del aislamiento
    clientes.py   altas de clientes (X-Admin-Key) y la cuenta propia (X-API-Key)
  services/     reglas del puente (no saben que existe FastAPI)
    clientes.py   inquilinos, claves hasheadas, webhook y anti-SSRF
    limites.py    ritmo (cubeta de tokens) y cuotas del periodo
    webhooks.py   cola de avisos al ERP, firma HMAC, reintentos
    folios.py     CAF, reserva atómica, stock, cuadratura
    emision.py    ERP → XML → TED → firma → validación → persistencia
    sobres.py     cola: agrupar, validar, subir, reintentar con backoff
    estados.py    QueryEstUp / QueryEstDte / API de boletas
    rvd.py        Resumen de Ventas Diarias
    tokens.py     cache de tokens en BD (por canal y firmante)
    salud.py      alertas operativas
    impresion.py  PDF417 del timbre
  models.py     cliente · clave_api · consumo · webhook · folio · dte · envio · evento_sii
  schemas.py    contrato HTTP (Pydantic)
  secretos.py   único módulo que ve llaves (Fernet; cambiar aquí para HSM/KMS)
  worker.py     scheduler propio: cola, estados, RVD, salud
src/sii_toolkit/  copia verbatim del toolkit del vault (XML, TED, XMLDSig, SOAP/REST, XSD)
```

### CLI

```powershell
.venv\Scripts\python.exe -m sii_conector.cli --help
```

`genkey` · `init-db` · `cliente <slug> [--docs-mes N] [--empresas N]` · `demo` · `salud` · `api` · `worker [--once] [--job cola]`

`worker --once` ejecuta los jobs vencidos y termina: sirve para un cron externo o para CI.

---

## Avisos

- Los fixtures de prueba (`tests/fixtures/`) incluyen un certificado autofirmado y un generador de
  CAF falsos. **El SII rechaza cualquier documento timbrado con ellos**: la firma `FRMA` del CAF no
  es del SII. Son para probar formato, firma propia y esquemas.
- Un documento **rechazado** por el SII exige una emisión nueva con folio nuevo. El folio rechazado
  no se reutiliza jamás.
- Un documento ya aceptado no se borra: se anula con una **nota de crédito** (tipo 61, referencia
  `CodRef=1`).
- Las **guías de despacho** deben estar en el SII antes del traslado: para el tipo 52 no confíe en
  el intervalo de la cola, dispare `POST /v1/cola/procesar` al emitir.
- La clave de API y el secreto del webhook se muestran **una sola vez**. En la base queda el hash
  (clave) o el valor cifrado (secreto); si se pierden, se emiten de nuevo.
- Desactivar un cliente corta su acceso pero **no borra nada**: sus documentos deben conservarse
  6 años.
