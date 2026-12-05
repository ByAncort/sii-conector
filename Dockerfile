# Imagen unica para la API y para el worker: el mismo codigo, distinto comando.
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# lxml y cryptography traen wheels manylinux: no se necesita toolchain de compilacion.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[impresion,postgres]"

# El .pfx y la BD van en volumenes, nunca en la imagen.
RUN useradd --create-home --uid 10001 sii && mkdir -p /app/data/certs && chown -R sii /app/data
USER sii

ENV SII_DATOS_DIR=/app/data \
    SII_XSD_DIR=/usr/local/lib/python3.11/site-packages/sii_toolkit/xsd

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status==200 else 1)"

CMD ["uvicorn", "sii_conector.main:app", "--host", "0.0.0.0", "--port", "8000"]
