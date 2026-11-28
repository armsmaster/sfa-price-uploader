# Запуск без Docker (Windows). Нужен Python 3.11+.
# Подходит, если к SFA нужно ходить под доменной учёткой (Trusted_Connection=yes)
# без Kerberos в контейнере: на Windows вход идёт через SSPI.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# Зеркало PyPI и прокси для pip берутся из .env (PIP_INDEX_URL, PIP_TRUSTED_HOST, HTTP(S)_PROXY, NO_PROXY):
# pip читает эти переменные окружения сам. Остальные настройки .env читает приложение.
if (Test-Path ".env") {
    foreach ($line in Get-Content ".env" -Encoding UTF8) {
        if ($line -match '^\s*(PIP_INDEX_URL|PIP_TRUSTED_HOST|HTTP_PROXY|HTTPS_PROXY|NO_PROXY)\s*=\s*(.*?)\s*$') {
            $name = $Matches[1]; $value = $Matches[2].Trim('"', "'")
            if ($value -and -not [Environment]::GetEnvironmentVariable($name)) {
                [Environment]::SetEnvironmentVariable($name, $value)
            }
        }
    }
}

if (-not (Test-Path ".venv")) {
    python -m venv .venv
}
& .\.venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -r backend\requirements.txt

# Для локального запуска API цен обычно доступны по localhost:
if (-not $env:CURVES_API_URL) { $env:CURVES_API_URL = "http://localhost:8090/api/curves/public" }
if (-not $env:CREDIT_API_URL) { $env:CREDIT_API_URL = "http://localhost:8090/api/credit/public" }
$port = if ($env:APP_PORT) { $env:APP_PORT } else { "8097" }

Write-Host "Price -> SFA: http://localhost:$port"
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port $port --no-access-log
