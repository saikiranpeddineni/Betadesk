# AlphaDesk dev mode: backend with reload + Vite HMR frontend (http://localhost:5173)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { Write-Host "Run .\install.ps1 first." -ForegroundColor Red; exit 1 }

Write-Host "Backend: http://127.0.0.1:8742   Frontend (HMR): http://localhost:5173" -ForegroundColor Cyan

# Feature flags must be real process env vars (.env is NOT loaded into os.environ).
# Keep in sync with start.ps1.
$env:BOT_RUNNER_LADDER = "1"   # profit-ladder ratchet on runners
$env:BOT_EXTRA_POOL    = "1"   # widen scanner candidate pool
$env:BOT_BANK_1R       = "1"   # bank half at +1R
# =============================================================================
# [MODIFIED 2026-10-17]: Asymmetric Strategy Re-Entry Unlock Window
# ORIGINAL INTENT: $env:BOT_RELOCK_MIN = "20" (applied symmetrically to wins and losses)
# REASON FOR CHANGE: Fast 5m unlock on wins, strict 20m quarantine after loss to eliminate revenge churn.
# SAFE ROLLBACK: Preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# $env:BOT_RELOCK_MIN    = "5"   # strategy re-entry unlock minutes
# -----------------------------------------------------------------------------
# [NEW CODE]:
$env:BOT_RELOCK_MIN         = "5"   # strategy re-entry unlock minutes (on wins)
$env:BOT_RELOCK_LOSS_MIN    = "20"  # strategy re-entry quarantine minutes (on losses)
# =============================================================================
$env:BOT_REGIME_SLOPE  = "1"   # low-ER + decisive slope = TREND, not RANGE
$env:BOT_FULL_DISCOVERY = "1"   # snapshot-scan ALL tradable symbols for daily movers (pennies included)

$backend = Start-Process -PassThru -NoNewWindow $venvPy -ArgumentList @(
    "-m", "uvicorn", "app.main:app", "--app-dir", "backend", "--host", "127.0.0.1", "--port", "8742", "--reload"
)
try {
    Set-Location frontend
    npm run dev
} finally {
    if ($backend -and !$backend.HasExited) { Stop-Process -Id $backend.Id -Force }
}
