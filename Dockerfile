# Корпоративный контур: зеркала и прокси задаются в .env и приходят сюда как build-args
# (см. раздел «Корпоративный контур» в README). По умолчанию — публичный интернет.
ARG DOCKERHUB_MIRROR=docker.io
FROM ${DOCKERHUB_MIRROR}/library/python:3.12.8-slim

# HTTP(S)_PROXY и NO_PROXY — стандартные build-args Docker: их видят apt и pip,
# в слоях образа они не сохраняются.
ARG DEBIAN_MIRROR=
ARG DEBIAN_SECURITY_MIRROR=
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_TRUSTED_HOST=

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Europe/Moscow

# Системные библиотеки драйвера mssql-python на Linux + клиент Kerberos (kinit, klist, ktutil)
# для доменной авторизации в SFA (Trusted_Connection=yes).
# Зеркала Debian (например, apt-proxy в Nexus) подставляются вместо deb.debian.org, если заданы.
RUN set -eu; \
    src=/etc/apt/sources.list.d/debian.sources; \
    if [ -n "$DEBIAN_SECURITY_MIRROR" ]; then \
      sed -i "s|http://deb.debian.org/debian-security|${DEBIAN_SECURITY_MIRROR%/}|g" "$src"; \
    fi; \
    if [ -n "$DEBIAN_MIRROR" ]; then \
      sed -i "s|http://deb.debian.org/debian\$|${DEBIAN_MIRROR%/}|g" "$src"; \
    fi; \
    grep '^URIs:' "$src"; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libltdl7 libkrb5-3 libgssapi-krb5-2 krb5-user; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/requirements.txt .
# Кэш скачанных пакетов переживает пересборки и прерванные сборки (в образ не попадает)
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --index-url "$PIP_INDEX_URL" ${PIP_TRUSTED_HOST:+--trusted-host "$PIP_TRUSTED_HOST"} \
      -r requirements.txt

COPY backend/app ./app
COPY frontend ./frontend
COPY docker/openssl-legacy-tls.cnf /app/openssl-legacy-tls.cnf

ENV DATA_DIR=/data \
    FRONTEND_DIR=/app/frontend \
    KRB5CCNAME=FILE:/tmp/krb5cc_price_to_sfa
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

# SFA_LEGACY_TLS=1 — разрешить TLS 1.0/1.1 для старого SQL Server. OpenSSL читает настройки один раз
# при старте процесса, поэтому OPENSSL_CONF выставляется здесь, до запуска Python.
CMD ["sh", "-c", "case \"$SFA_LEGACY_TLS\" in 1|true|yes) export OPENSSL_CONF=/app/openssl-legacy-tls.cnf ;; esac; exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log"]
