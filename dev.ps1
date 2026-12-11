# AlphaDesk dev mode: backend with reload + Vite HMR frontend (http://localhost:5173)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { Write-Host "Run .\install.ps1 first." -ForegroundColor Red; exit 1 }

Write-Host "Backend: http://127.0.0.1:8742   Frontend (HMR): http://localhost:5173" -ForegroundColor Cyan

# Load .env into process env (caller wins). Quoted values keep '#';
# unquoted values strip only whitespace-preceded inline comments. This
# respects an explicit AUTO_SYNC_SETTINGS_FROM_PRESET=false opt-out.
$envFile = Join-Path $PSScriptRoot ".env"
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        if ($trimmed -match '^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $key = $Matches[1]; $val = $Matches[2].Trim()
            if ($val -match '^"([^"]*)"') { $val = $Matches[1] }
            elseif ($val -match "^'([^']*)'") { $val = $Matches[1] }
            elseif ($val -match '^(.*?)\s+#.*$') { $val = $Matches[1].Trim() }
            if (-not [System.Environment]::GetEnvironmentVariable($key, "Process")) {
                [System.Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

# Shared BOT_* defaults -- keep in sync across start.sh/dev.sh/start.ps1/dev.ps1.
$defaults = [ordered]@{
    "BOT_RUNNER_LADDER" = "1"
    "BOT_ALL_OR_NOTHING_EXIT" = "0"
    "BOT_BANK_1R" = "1"
    "BOT_LADDER_ARM_R" = "1.20"
    "BOT_LADDER_BUFFER_R" = "0.40"
    "BOT_BE_ARM_R" = "0.60"
    "BOT_EXTRA_POOL" = "1"
    "BOT_RELOCK_MIN" = "5"
    "BOT_RELOCK_LOSS_MIN" = "20"
    "BOT_FULL_DISCOVERY" = "1"
    "BOT_INCUBATION_MINUTES" = "15.0"
    "BOT_TIME_STOP_MIN" = "30.0"
    "BOT_PROOF_R" = "0.50"
    "BOT_GREEN_FLOOR_R" = "0.35"
    "BOT_ADAPTIVE_REENTRY" = "1"
    "BOT_TRAIL_AFTER_PROOF" = "1"
    "AUTO_SYNC_SETTINGS_FROM_PRESET" = "true"
}
foreach ($k in $defaults.Keys) {
    if (-not [System.Environment]::GetEnvironmentVariable($k, "Process")) {
        [System.Environment]::SetEnvironmentVariable($k, $defaults[$k], "Process")
    }
}

# Vite proxy must target the dev backend (its own fallback is not 8742).
$env:VITE_BACKEND_PORT = "8742"

$backend = Start-Process -PassThru -NoNewWindow $venvPy -ArgumentList @(
    "-m", "uvicorn", "app.main:app", "--app-dir", "backend", "--host", "127.0.0.1", "--port", "8742", "--reload", "--reload-dir", "backend"
)
try {
    Set-Location frontend
    npm run dev
} finally {
    if ($backend -and !$backend.HasExited) { Stop-Process -Id $backend.Id -Force }
}
