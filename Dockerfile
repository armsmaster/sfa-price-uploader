FROM python:3.12.8-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Moscow

# Системные библиотеки драйвера mssql-python на Linux + клиент Kerberos (kinit, klist, ktutil)
# для доменной авторизации в SFA (Trusted_Connection=yes)
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libltdl7 libkrb5-3 libgssapi-krb5-2 krb5-user \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/requirements.txt .
RUN pip install -r requirements.txt

COPY backend/app ./app
COPY frontend ./frontend

ENV DATA_DIR=/data \
    FRONTEND_DIR=/app/frontend \
    KRB5CCNAME=FILE:/tmp/krb5cc_price_to_sfa
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
