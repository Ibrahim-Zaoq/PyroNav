# PyroNav - start everything on this machine, without Docker.
#
#   powershell -ExecutionPolicy Bypass -File .\start-local.ps1
#
# Needs (already installed on the dev machine):
#   - PostgreSQL 16 running as a Windows service, database/user from backend\.env
#   - Mosquitto running as a Windows service with listeners 1883 (MQTT) and 9001 (WebSockets)
#   - backend\venv (or backend\.venv) with requirements.txt installed
#     (npm install for frontend\ and hospital-3d\ runs automatically on first start)
#
# Opens three windows:  API :8000  |  Dashboard :3000  |  3D hospital :5173
# Close a window (or press Ctrl+C in it) to stop that part.

$ErrorActionPreference = "Stop"
$root     = $PSScriptRoot
$backend  = Join-Path $root "backend"
# Virtual environment: backend\venv (README) or backend\.venv
$python   = @("venv", ".venv") | ForEach-Object { Join-Path $backend "$_\Scripts\python.exe" } |
            Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $python) { $python = Join-Path $backend "venv\Scripts\python.exe" }

function Test-Port([int]$port) {
    $c = New-Object System.Net.Sockets.TcpClient
    try { $c.Connect("127.0.0.1", $port); return $true } catch { return $false } finally { $c.Close() }
}

function Start-ServiceIfStopped([string]$pattern, [string]$label) {
    $svc = Get-Service -Name $pattern -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $svc) { Write-Host "  ! $label service not found" -ForegroundColor Yellow; return }
    if ($svc.Status -ne "Running") {
        Write-Host "  Starting $label service ($($svc.Name))..." -ForegroundColor Yellow
        Start-Service $svc.Name
    }
}

Write-Host "PyroNav - local start" -ForegroundColor Cyan

# 1. Infrastructure ---------------------------------------------------------
Start-ServiceIfStopped "postgresql*" "PostgreSQL"
Start-ServiceIfStopped "mosquitto"   "Mosquitto"
foreach ($p in @(@{n="PostgreSQL"; p=5432}, @{n="MQTT"; p=1883}, @{n="MQTT WebSockets"; p=9001})) {
    if (Test-Port $p.p) { Write-Host ("  OK  {0,-16} :{1}" -f $p.n, $p.p) -ForegroundColor Green }
    else { Write-Host ("  X   {0,-16} :{1} not reachable" -f $p.n, $p.p) -ForegroundColor Red; exit 1 }
}
if (-not (Test-Path $python)) {
    Write-Host "  X   backend\venv missing: python -m venv backend\venv; backend\venv\Scripts\pip install -r backend\requirements.txt" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path (Join-Path $backend ".env"))) {
    Copy-Item (Join-Path $backend ".env.example") (Join-Path $backend ".env")
    Write-Host "  Created backend\.env from .env.example (edit DB_PASSWORD if yours differs)" -ForegroundColor Yellow
}
foreach ($app in @("frontend", "hospital-3d")) {
    if (-not (Test-Path (Join-Path $root "$app\node_modules"))) {
        Write-Host "  Installing $app dependencies (first run)..." -ForegroundColor Yellow
        Push-Location (Join-Path $root $app); try { npm install } finally { Pop-Location }
    }
}

# 2. Database: migrations + demo hospital (rooms, evacuation graph, 57 sensors) ---
Push-Location $backend
try {
    & $python -m database.migrations.migrate
    if ($LASTEXITCODE -ne 0) { throw "migrations failed" }
    & $python -m database.seed
    if ($LASTEXITCODE -ne 0) { throw "seeding failed" }
} finally { Pop-Location }

# 3. Applications -------------------------------------------------------------
function Start-App([string]$title, [string]$dir, [string]$command) {
    Start-Process powershell -WorkingDirectory $dir -ArgumentList @(
        "-NoExit", "-Command", "`$Host.UI.RawUI.WindowTitle = '$title'; $command")
}

if (Test-Port 8000) { Write-Host "  API already running on :8000" -ForegroundColor Yellow }
else { Start-App "PyroNav API :8000" $backend "& '$python' -m uvicorn api.main:app --host 127.0.0.1 --port 8000" }

if (Test-Port 3000) { Write-Host "  Dashboard already running on :3000" -ForegroundColor Yellow }
else { Start-App "PyroNav Dashboard :3000" (Join-Path $root "frontend") "npm run dev" }

if (Test-Port 5173) { Write-Host "  3D hospital already running on :5173" -ForegroundColor Yellow }
else { Start-App "PyroNav 3D :5173" (Join-Path $root "hospital-3d") "npm run dev" }

# 4. Wait for the API, then open the dashboard ------------------------------
Write-Host "Waiting for the API..." -NoNewline
for ($i = 0; $i -lt 60; $i++) {
    try {
        $h = Invoke-RestMethod "http://127.0.0.1:8000/api/v1/health" -TimeoutSec 2
        Write-Host " $($h.status)" -ForegroundColor Green
        break
    } catch { Start-Sleep -Seconds 1; Write-Host "." -NoNewline }
}

Write-Host ""
Write-Host "  Dashboard    http://localhost:3000" -ForegroundColor White
Write-Host "  3D hospital  http://localhost:5173   (move sliders to send sensor readings)" -ForegroundColor White
Write-Host "  API docs     http://localhost:8000/docs" -ForegroundColor White
Start-Process "http://localhost:3000"
