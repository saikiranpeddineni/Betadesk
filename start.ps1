# AlphaDesk launcher (Windows PowerShell)
# One process serves the API, WebSocket stream and the built UI.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "Virtual env missing -- run .\install.ps1 first." -ForegroundColor Red
    exit 1
}
if (-not (Test-Path "frontend\dist\index.html")) {
    Write-Host "UI not built -- run .\install.ps1 first." -ForegroundColor Yellow
}

# Feature flags must be real process env vars (.env is NOT loaded into os.environ).
$env:BOT_RUNNER_LADDER = "1"   # profit-ladder ratchet on runners (validated _COMBO2, +16.2% Jun18-Aug14)
$env:BOT_EXTRA_POOL    = "1"   # widen scanner candidate pool with 12 extra liquid names
$env:BOT_BANK_1R       = "1"   # bank half at +1R (2026-08-24: +$240 of peaks round-tripped)
$env:BOT_RELOCK_MIN    = "20"  # allow strategy re-entry 20 min after exit (TSLA/MU trend re-capture)
$env:BOT_REGIME_SLOPE  = "1"   # low-ER + decisive slope = TREND, not RANGE (flush-day blindness)
$env:BOT_FULL_DISCOVERY = "1"   # snapshot-scan ALL tradable symbols for daily movers (pennies included)

$bind = "127.0.0.1"; $port = "8788"
if (Test-Path ".env") {
    foreach ($line in Get-Content ".env") {
        if ($line -match "^\s*ALPHADESK_HOST\s*=\s*(.+)$") { $bind = $Matches[1].Trim() }
        if ($line -match "^\s*ALPHADESK_PORT\s*=\s*(.+)$") { $port = $Matches[1].Trim() }
    }
}

Write-Host ""
Write-Host "=== AlphaDesk starting on http://${bind}:${port} ===" -ForegroundColor Cyan
Write-Host "Press Ctrl+C to stop."
Write-Host ""
Start-Process "http://${bind}:${port}"
& $venvPy -m uvicorn app.main:app --app-dir backend --host $bind --port $port
