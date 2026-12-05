# Arquitectura y decisiones

> Este documento responde a la pregunta "¿FastAPI es la mejor forma de hacer el conector?".
> Respuesta corta: **sí para la mitad del problema**, y este proyecto implementa la otra mitad.

## 1. El problema real

Un puente contra el SII **no es una API**: es una API *más* un proceso de fondo con estado.

| Lo que parece | Lo que es |
|---|---|
| "emitir factura" = un POST | reservar folio (recurso finito y auditado) → armar XML → timbrar con la llave del CAF → firmar con el certificado → validar contra XSD → **guardar** → encolar |
| "enviar al SII" = un request | el SII responde 503, pide token, limita la frecuencia de semillas, acepta hasta 2.000 DTE por sobre, y el resultado real llega **minutos después** por `QueryEstUp` o por correo |
| "ya quedó" | hay que seguir el `TRACKID` hasta un estado final, propagarlo a cada documento, y guardar 6 años el XML exacto que se envió |
| "es un endpoint más" | hay trabajo con reloj: RVD diario antes de medianoche, lectura de la casilla de intercambio, plazo de 8 días del RCV, vencimiento de CAF y certificado |

Si todo eso vive dentro del request HTTP, pasa lo previsible: el ERP espera 40 segundos cuando el
SII está lento, un reinicio pierde envíos en vuelo, dos requests simultáneos toman el mismo folio
y un rechazo queda sin registrar.

## 2. La decisión: FastAPI + worker + base de datos

```
                    ┌──────────────────────────── el mismo paquete ────────────────────────────┐
  ERP / POS         │                                                                          │
     │  HTTP        │   api/              services/                       sii_toolkit/         │
     └─────────────▶│  FastAPI    ──▶   folios  emision  sobres  estados  ──▶  XML · TED ·     │
                    │  (síncrono)        rvd     tokens   salud                XMLDSig ·       │
                    │      │                 ▲        │                        SOAP/REST       │
                    │      ▼                 │        ▼                                        │
                    │   ┌──────────────────────────────────┐        ┌──────────────┐           │
                    │   │  PostgreSQL / SQLite             │◀──────▶│   worker     │──────────▶│──▶ SII
                    │   │  folios · dte · envio · eventos  │        │ cola·estados │           │   maullin/palena
                    │   │  tokens · job_run                │        │ rvd·salud    │           │   apicert/pangal
                    │   └──────────────────────────────────┘        └──────────────┘           │
                    └──────────────────────────────────────────────────────────────────────────┘
```

**Dos procesos, un solo código.** `services/` no sabe que existe FastAPI: la API y el worker
llaman exactamente a las mismas funciones. Por eso `POST /v1/cola/procesar` ejecuta el mismo
ciclo que el worker, y los tests corren el flujo completo sin levantar nada.

### Por qué FastAPI sí
- El contrato se documenta solo (`/docs`, `/openapi.json`): el equipo del ERP lo lee sin reunión.
- Pydantic valida **antes** de tocar un folio. Un RUT con dígito verificador malo o una nota de
  crédito sin referencia se rechazan con 422 y el folio no se consume.
- Tipado y dependencias explícitas, sin el peso de un framework completo (no hay vistas ni ORM
  propio que estorben).

### Por qué código síncrono y no `async`
Todas las llamadas al SII son HTTP bloqueante (`requests`) y la firma es CPU. Con endpoints `def`,
FastAPI los corre en su threadpool: no se bloquea el event loop y el código se depura línea a
línea. Pasar a `async` obligaría a reescribir el cliente SOAP del toolkit para ganar nada en este
perfil de carga (decenas de requests por segundo, no decenas de miles).

### Por qué un scheduler propio y no Celery/APScheduler
Son cinco jobs y el estado ya está en la base de datos (tabla `job_run`, por eso un reinicio a las
23:50 no se come el RVD). Un broker agregaría Redis, un proceso más y una forma nueva de fallar.
`services/` no depende del scheduler, así que cambiarlo por Celery o por `arq` es reemplazar
`worker.py` sin tocar reglas de negocio.

### Por qué la cola vive en SQL y no en Redis
La cola **es** el libro de documentos: hay que guardar los bytes del sobre, su hash, el `TRACKID`,
los intentos y cada respuesta del SII durante 6 años. Eso ya es una tabla. Una cola en Redis sería
una segunda fuente de verdad que hay que reconciliar. En PostgreSQL el patrón
`SELECT ... FOR UPDATE SKIP LOCKED` da reserva atómica y varios workers en paralelo sin broker.

## 2.1 Multi-cliente

El conector sirve a varios clientes del ERP en una sola instancia. Decisiones y por qué:

| Tema | Decisión | Por qué |
|---|---|---|
| **Aislamiento** | una base, columna `cliente_id` en todas las tablas de negocio | es el estándar SaaS: un respaldo, una migración, un monitoreo. Un esquema o una instancia por cliente multiplican la operación sin dar nada que no dé un filtro bien probado |
| **Identidad** | la clave de API **es** el cliente | no hay parámetro para nombrar una cuenta, así que un cliente no puede pedir datos de otro ni equivocándose. `api/deps.py` resuelve la clave y entrega un `Cliente`; los endpoints filtran por `cliente.id` |
| **Respuesta a un recurso ajeno** | `404`, no `403` | un 403 confirma que el id existe en otra cuenta. El 404 no dice nada |
| **Claves** | `sii_<32 bytes>`; en la BD solo `sha256` + prefijo visible | con 256 bits de entropía no hay diccionario que atacar, así que no hace falta bcrypt. El prefijo permite listar y rotar sin conocer la clave. Conviven varias claves por cliente: se rota sin cortar el servicio |
| **Administración** | `X-Admin-Key` separada, solo para dar de alta clientes y emitir claves | la clave del operador no debe poder emitir documentos de nadie |
| **RUT** | único **por cliente**, no global | dos contadores pueden tener cargada la misma empresa; cada uno ve la suya |
| **Ambiente** | **por empresa**, no global | sin esto no se puede incorporar un cliente nuevo: su certificación en `maullin` convive con los demás facturando en `palena`. `SII_AMBIENTE` pasa a ser el máximo del despliegue (uno de certificación rechaza empresas en producción) |
| **Certificado** | subido por API y guardado **cifrado en la BD** | en multi-cliente nadie va a copiar `.pfx` al servidor por cada cliente. Sigue admitiendo `certificado_path` para montarlo como secret cuando el cliente lo exige |
| **Equidad en la cola** | tope de `SII_SOBRES_POR_CICLO` sobres por ciclo y por (empresa, canal), atendiendo primero el documento más antiguo | sin el tope, un cliente con 10.000 boletas deja las facturas del resto esperando. Lo que no alcanza entra en el ciclo siguiente, segundos después |
| **Avisos al ERP** | webhook por cliente, firmado con HMAC-SHA256, cola durable con reintentos | con varios clientes, el polling multiplica requests inútiles y el estado del SII tarda minutos. El cuerpo lleva identificadores y estado, nunca el XML: ese se descarga autenticado |
| **Entrega del webhook** | al menos una vez, orden no garantizado | el `id` de entrega es estable (para deduplicar) y cada aviso trae el estado completo, así que el ERP puede quedarse con el último sin reconstruir una secuencia |
| **SSRF** | la URL del webhook se valida: https obligatorio en producción y se rechazan direcciones internas | el worker llama esa URL desde dentro de la infraestructura; sin el control, un cliente podría usarlo para mirar servicios internos |

Lo que **no** cambia por ser multi-cliente: los tokens del SII siguen siendo por *firmante* (no por
empresa ni por cliente), y el folio sigue siendo el recurso crítico: su reserva es atómica dentro
de cada empresa.

## 2.2 Límites por cliente

Ritmo y cuota son dos problemas distintos y se resuelven distinto, a propósito:

| | **Ritmo** (requests/minuto) | **Cuota** (volumen del mes) |
|---|---|---|
| Para qué | que ningún cliente sature la instancia | que nadie emita más de lo que contrató |
| Dónde vive | cubeta de tokens **en memoria del proceso** | contador **en la base**, por periodo `AAAA-MM` |
| Costo | cero I/O; se evalúa en cada request | un UPDATE, dentro de la transacción que ya existe |
| Exactitud | aproximada (ver limitación) | exacta: si la emisión falla, el contador se deshace con ella |
| Dónde se aplica | `api/deps.py`, en la puerta | `services/emision.py`, imposible de saltar |
| Respuesta | `429` + `Retry-After` + `X-RateLimit-*` | `429` con `error: cuota_excedida` |

**Dos clases de ritmo**, porque no todos los requests cuestan lo mismo: `api` para todo lo
autenticado (incluidas las lecturas) y `emision`, más baja, para lo que firma con RSA y valida
XSD (`POST /v1/dte`, la cola, el RVD, las consultas al SII). Un cliente no puede gastar todo su
presupuesto general contra el endpoint caro.

**Limitación honesta del ritmo**: el estado vive en el proceso. Con N réplicas de la API el tope
efectivo es N veces el configurado, y un reinicio rellena las cubetas. Es suficiente para el
objetivo (que una instancia no se caiga por un cliente), pero **no** sirve para cobrar por
request. Para un tope global exacto el lugar correcto es el ingress/API gateway o Redis delante
del conector; `GET /v1/mi-cuenta/consumo` dice explícitamente que el saldo de ritmo es de ese
proceso. La cuota, en cambio, es exacta sin importar cuántas réplicas haya: por eso lo que se
factura es la cuota, no el ritmo.

**La cuota se cobra antes de reservar el folio.** Un folio consumido no lo devuelve el SII, así
que un cliente sin cuota no debe gastar uno. Un reintento idempotente devuelve el mismo documento
y **no** vuelve a cobrar. Los rechazos por ritmo se cuentan en memoria y no en la base: un INSERT
por request rechazado sería un amplificador de carga justo cuando el cliente está inundando.

El plan vive en `cliente` (`limite_api_minuto`, `limite_emision_minuto`, `cuota_documentos_mes`,
`cuota_empresas`); `0` significa sin límite y el valor del despliegue se usa como default. Subir
un plan en caliente acredita la diferencia en la cubeta, así que el alivio es inmediato.

## 3. Alternativas evaluadas

| Opción | Cuándo conviene | Por qué no se eligió |
|---|---|---|
| **Librería embebida en el ERP** (importar `sii_toolkit` y listo) | un solo sistema, mismo lenguaje, bajo volumen | el ERP queda con la custodia del `.pfx` y de los CAF, la cola y los reintentos hay que escribirlos igual, y cada sistema nuevo duplica todo |
| **FastAPI monolítico con `BackgroundTasks`** | prototipo | las tareas viven en memoria: un reinicio pierde envíos y no hay reintento ni seguimiento de `TRACKID` |
| **FastAPI + worker + SQL** ← *esta* | de 1 a ~100k documentos/mes, 1–N empresas | — |
| **Event-driven (Kafka/RabbitMQ + workers)** | multi-tenant grande, POS distribuidos, picos de boletas | complejidad operativa que hoy no se paga; la ruta de migración está abierta (reemplazar `worker.py`) |
| **Proveedor/OTE comercial** (`LibreDTE` SaaS, Nubox, etc.) | si no se quiere operar certificados, CAF ni certificación | se pierde control del dato, hay costo por documento y dependencia de un tercero. Es, de todas formas, la comparación honesta: este conector cuesta una certificación ante el SII y mantenimiento propio |
| **Integración vía Oracle OIC / middleware** | si el ERP ya es Oracle Fusion y el estándar de la casa es OIC | OIC es excelente orquestando, pero XMLDSig con RSA-SHA1, canonicalización inclusiva y el timbre con la llave del CAF se vuelven dolorosos en una integración gráfica. Lo razonable: **este conector como servicio de firma y envío**, y OIC llamando `POST /v1/dte` desde el evento de factura de Fusion |

## 4. Invariantes que el diseño protege

1. **El XML firmado es la fuente de verdad.** Se guardan los bytes exactos del `<DTE>` y del
   sobre, con su `sha256`. Un documento ya enviado nunca se regenera.
2. **Un folio, un documento.** `folio` tiene una fila por folio autorizado y estado propio; la
   reserva es atómica (`FOR UPDATE SKIP LOCKED` en PostgreSQL, `BEGIN IMMEDIATE` en SQLite).
   El test `test_reserva_concurrente_no_duplica_folios` lanza 8 hilos y exige 8 folios distintos.
3. **Un folio reservado que falla no se reutiliza:** queda `anulado` y se informa en el RVD. El
   SII rechaza folios repetidos, y esa es una de las causas típicas de rechazo.
4. **Idempotencia desde el ERP.** `idempotency_key` (el id de la venta) es único por empresa:
   reintentar el POST devuelve el mismo folio, no uno nuevo.
5. **Emisión síncrona, envío asíncrono.** Excepción documentada: las **guías de despacho (52)**
   deben estar en el SII antes del traslado; para ese tipo conviene bajar `SII_INTERVALO_COLA`
   o llamar `POST /v1/cola/procesar` justo después de emitir.
6. **Nada sale sin pasar el gate.** Antes de enviar: chequeos de formato, verificación de la
   **propia firma** con la llave pública embebida, verificación del TED y validación XSD. La firma
   se verifica otra vez *dentro del sobre*, que es donde se rompe (ver `test_sobres.py`).
7. **Estados explícitos.** `GENERADO → ENCOLADO → ENVIADO(trackid) → ACEPTADO | REPARO | RECHAZADO`.
   Un `EPR` con rechazados no marca nada como aceptado: deja el sobre en `REPARO` y pide revisar el
   detalle. No se inventa lo que el SII no confirmó.
8. **Secretos segregados.** El `.pfx` vive fuera del repositorio; su clave y el XML del CAF
   (que contiene `RSASK`) se guardan cifrados con Fernet. `secretos.py` es el único módulo que ve
   material sensible: para pasar a HSM/KMS se reemplaza ese archivo.
9. **Aislamiento entre clientes.** Toda consulta de la API filtra por el cliente de la clave de
   API; un recurso ajeno responde 404. `test_multicliente.py` lo cubre con 28 tests: acceso
   cruzado por HTTP y por servicio, idempotencia que no cruza cuentas, folios independientes,
   salud que no menciona empresas de otros, claves revocadas y avisos que no se filtran al
   cliente equivocado.
10. **Ambiente como parámetro único, por empresa.** Al cargar un CAF se compara su `IDK`
   (100 certificación / 300 producción) con el ambiente **de esa empresa**. Cargar un CAF de
   certificación en producción es rechazo garantizado, y aquí falla antes de emitir.

## 5. Operación

| Tema | Decisión |
|---|---|
| **Despliegue** | dos contenedores del mismo imagen: `uvicorn` y `python -m sii_conector.worker`. Para una instalación chica, `SII_WORKER_EN_PROCESO=true` levanta el worker en un hilo de la API (un solo contenedor) |
| **Escalar** | la API escala horizontal sin estado. El worker, de a uno por set de empresas (o varios sobre PostgreSQL gracias a `SKIP LOCKED`). Con `SII_WORKER_EN_PROCESO=true` **no** replique la API: tendría N workers compitiendo |
| **Incorporar un cliente** | `POST /v1/admin/clientes` (devuelve su clave una vez) → el cliente registra su empresa en `certificacion` → sube su `.pfx` → carga CAF de certificación → set de pruebas → cuando el SII lo autoriza, se cambia su empresa a `produccion` y carga CAF reales. Los demás clientes no se enteran |
| **Dar de baja** | `POST /v1/admin/clientes/{slug}/desactivar`: corta el acceso sin borrar nada (los documentos deben conservarse 6 años) |
| **Cambiar un plan** | `PUT /v1/admin/clientes/{slug}/limites`; toma efecto en el siguiente request y no reinicia el consumo del mes en curso |
| **Facturar el mes** | `GET /v1/admin/clientes/{slug}/consumo`, o la tabla `consumo` por periodo |
| **Base de datos** | SQLite para desarrollo y pruebas; PostgreSQL en producción (el arranque avisa si ve SQLite en `produccion`) |
| **Migraciones** | `crear_tablas()` basta para empezar. Para evolucionar el esquema en producción: `alembic init`, `alembic revision --autogenerate` tomando `models.Base.metadata` |
| **Retención** | el XML vive en la BD (`dte.xml`, `envio.xml`). A gran volumen, mueva esos blobs a almacenamiento de objetos y deje el hash + la URI en la fila |
| **Observabilidad** | logs estructurados por job; `GET /v1/salud` entrega los chequeos que importan (certificado por vencer, CAF vencido, stock de folios, RVD pendiente, sobres con reintentos agotados). Conéctelo al monitoreo: un `error` ahí significa que mañana no se factura |
| **Backups** | la BD **es** el libro de documentos. Respaldo diario y prueba de restauración; sin eso, los otros nueve puntos no valen nada |

## 6. Lo que falta para producción

Honestidad sobre el alcance de esta primera versión:

- **Intercambio B2B (IMAP/SMTP)**: enviar el DTE al receptor, leer su `RespuestaDTE`, responder
  acuse y `EnvioRecibos`. El toolkit ya construye esos XML (`otros_envios.py`); falta el
  servicio de correo y el plazo de 8 días del RCV.
- **RCV (aceptar/reclamar)** vía `ws1/ws2.sii.cl` y **libros** (`LibroGuia`, IECV) para quienes
  los deban.
- **Lector del correo de diagnóstico del SII**: hoy el detalle por documento de un `EPR` con
  rechazos hay que consultarlo con `QueryEstDte` folio por folio.
- **Tipos de documento**: cubiertos 33, 34, 39, 41, 52, 56 y 61 con los campos habituales.
  Exportación (110–112), liquidación (43), impuestos adicionales y transporte requieren agregar
  tags respetando el orden del XSD.
- **PDF de la representación impresa**: el conector entrega el PDF417 y el TED; el diseño del
  papel es del ERP (que conoce su formato y su logo).
- **Tope de ritmo global exacto** (hoy es por proceso): corresponde al ingress o a Redis.
- **Facturación**: el consumo por periodo ya está en la tabla `consumo`; falta emitir la factura.
- **Panel de operación** del operador (hoy: `GET /v1/admin/clientes`, `/consumo` y los logs).
- **Alembic** y métricas Prometheus con etiqueta por cliente.

## 7. Cómo encaja con el vault

El vault `SII Integrations` es la fuente normativa y técnica: formato del DTE, firma, timbre,
servicios web, certificación y trampas conocidas. Este proyecto es su implementación ejecutable.
`src/sii_toolkit/` es una **copia verbatim** de `_assets/toolkit/sii_toolkit` (por eso está
excluido del linter: así un diff contra el original sigue siendo legible). Si corrige algo en el
toolkit, cópielo en ambos lados.

Lectura recomendada antes de tocar la firma: `03 Construcción del DTE/Firma electrónica XMLDSig`
y `06 Desarrollo y pruebas/Gotchas - Trampas conocidas`.
