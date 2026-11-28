# Запуск без Docker (Windows). Нужен Python 3.11+.
# Подходит, если к SFA нужно ходить под доменной учёткой (Trusted_Connection=yes),
# что из Linux-контейнера без настройки Kerberos не работает.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv")) {
    python -m venv .venv
}
& .\.venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -r backend\requirements.txt

# Настройки берутся из .env в корне проекта (см. .env.example).
# Для локального запуска API цен обычно доступны по localhost:
if (-not $env:CURVES_API_URL) { $env:CURVES_API_URL = "http://localhost:8090/api/curves/public" }
if (-not $env:CREDIT_API_URL) { $env:CREDIT_API_URL = "http://localhost:8090/api/credit/public" }
$port = if ($env:APP_PORT) { $env:APP_PORT } else { "8097" }

Write-Host "Price -> SFA: http://localhost:$port"
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port $port --no-access-log
