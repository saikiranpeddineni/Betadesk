# AlphaDesk launcher (Windows PowerShell)
# One process serves the API, WebSocket stream and the built UI.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 1. Virtual Environment Validation
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "Virtual env missing -- run .\install.ps1 first." -ForegroundColor Red
    exit 1
}

# 2. Frontend Build Artifact Check
$frontendBuilt = Test-Path "frontend\dist\index.html"
if (-not $frontendBuilt) {
    Write-Host "UI not built -- run .\install.ps1 or 'npm run build' in frontend/ to compile UI." -ForegroundColor Yellow
}

# 3. Robust .env Parser: load all variables into the process environment
$envFile = Join-Path $PSScriptRoot ".env"
$bind = "127.0.0.1"
$port = "8742"

if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        $trimmed = $line.Trim()
        # Skip empty lines and comment lines
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }

        # Match KEY = VALUE
        if ($trimmed -match '^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $key = $Matches[1].Trim()
            $val = $Matches[2].Trim()

            # Quoted: take up to the matching closing quote ('#' inside is
            # data, trailing comment after the quote is dropped). Unquoted:
            # strip only a whitespace-preceded inline comment.
            if ($val -match '^"([^"]*)"') {
                $val = $Matches[1]
            } elseif ($val -match "^'([^']*)'") {
                $val = $Matches[1]
            } elseif ($val -match '^(.*?)\s+#.*$') {
                $val = $Matches[1].Trim()
            }

            # Export into process environment if not already set by caller
            if (-not [System.Environment]::GetEnvironmentVariable($key, "Process")) {
                [System.Environment]::SetEnvironmentVariable($key, $val, "Process")
            }

            # bind/port resolved from effective env below (caller wins over .env)
        }
    }
}

# Effective host/port: caller environment wins over .env, default 127.0.0.1:8742.
$envHost = [System.Environment]::GetEnvironmentVariable("ALPHADESK_HOST", "Process")
if ($envHost) { $bind = $envHost }
$envPort = [System.Environment]::GetEnvironmentVariable("ALPHADESK_PORT", "Process")
if ($envPort) { $port = $envPort }

# 4. Quantitative Runtime Defaults for Feature Flags (if missing from .env)
$defaults = [ordered]@{
    # =============================================================================
    # [MODIFIED 2026-10-15]: Align Launcher Fallbacks with Two-Step Peak-R Ladder
    # ORIGINAL INTENT: BOT_ALL_OR_NOTHING_EXIT=1, BOT_BANK_1R=0.
    # REASON FOR CHANGE: Enforce P0-2 and P0-3 1R banking and green floor protection.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "BOT_RUNNER_LADDER"       = "1"
    # "BOT_ALL_OR_NOTHING_EXIT" = "1"
    # "BOT_BANK_1R"             = "0"
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    "BOT_RUNNER_LADDER"       = "1"
    "BOT_ALL_OR_NOTHING_EXIT" = "0"
    "BOT_BANK_1R"             = "1"
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-06]: Calibrate runner ladder and breakeven arm thresholds
    # ORIGINAL INTENT: BOT_LADDER_ARM_R was 2.0, BUFFER_R was 1.0, BE_ARM_R was 1.00.
    # REASON FOR CHANGE: Tightened to protect peak gains: arm at 1.20R, buffer 0.40R,
    # arm breakeven at 0.60R. Retained BOT_ALL_OR_NOTHING_EXIT = 1 as requested.
    # SAFE ROLLBACK: Original defaults preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "BOT_LADDER_ARM_R"        = "2.0"
    # "BOT_LADDER_BUFFER_R"     = "1.0"
    # "BOT_BE_ARM_R"            = "1.00"
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # [MODIFIED 2026-12-17]: Harmonize Launcher Trail Defaults With .env and Progressive Peak-R Tiers
    # ORIGINAL INTENT: BOT_LADDER_ARM_R=1.20, BOT_LADDER_BUFFER_R=0.40, BOT_BE_ARM_R=0.60.
    # REASON FOR CHANGE: Eliminate drift vs .env (1.20 / 2.00 / 1.00 / 0.20) so shell launches
    # behave identically and don't choke winners at +0.60R.
    # SAFE ROLLBACK: Uncomment the 3 preserved lines below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "BOT_LADDER_ARM_R"        = "1.20"
    # "BOT_LADDER_BUFFER_R"     = "0.40"
    # "BOT_BE_ARM_R"            = "0.60"
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    "BOT_LADDER_ARM_R"        = "2.00"
    "BOT_LADDER_BUFFER_R"     = "1.00"
    "BOT_BE_ARM_R"            = "1.20"
    # =============================================================================
    # =============================================================================
    "BOT_EXTRA_POOL"          = "1"
    # =============================================================================
    # [MODIFIED 2026-10-17]: Asymmetric Strategy Re-Entry Unlock Window
    # ORIGINAL INTENT: "BOT_RELOCK_MIN" = "20" (applied symmetrically to wins and losses)
    # REASON FOR CHANGE: Recaptures second-leg momentum breakouts after 5m consolidation on wins ("BOT_RELOCK_MIN" = "5"),
    # while strictly enforcing 20m cooldown on losses ("BOT_RELOCK_LOSS_MIN" = "20") to eliminate revenge-trading whipsaws.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "BOT_RELOCK_MIN"          = "5"
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    "BOT_RELOCK_MIN"          = "5"
    "BOT_RELOCK_LOSS_MIN"     = "20"
    # =============================================================================
    "BOT_FULL_DISCOVERY"      = "1"
    "BOT_INCUBATION_MINUTES"  = "15.0"
    "BOT_TIME_STOP_MIN"       = "30.0"
    "BOT_PROOF_R"             = "0.50"
    # [MODIFIED 2026-12-17]: Harmonize BOT_GREEN_FLOOR_R=0.20 With .env
    # ORIGINAL INTENT: "BOT_GREEN_FLOOR_R" = "0.35".
    # REASON FOR CHANGE: Match .env (0.20R covers ~0.15R round-trip fees/slippage without
    # crowding entry stop too tightly on normal intraday pullbacks).
    # SAFE ROLLBACK: Restore "0.35" below.
    # [PREVIOUS CODE - PRESERVED]:
    # "BOT_GREEN_FLOOR_R"       = "0.35"
    # [NEW CODE]:
    "BOT_GREEN_FLOOR_R"       = "0.20"
    "BOT_MIN_BANK_PROFIT_USD" = "0.0"
    "BOT_ADAPTIVE_REENTRY"    = "1"
    "BOT_TRAIL_AFTER_PROOF"   = "1"
    "AUTO_SYNC_SETTINGS_FROM_PRESET" = "true"
}

foreach ($k in $defaults.Keys) {
    if (-not [System.Environment]::GetEnvironmentVariable($k, "Process")) {
        [System.Environment]::SetEnvironmentVariable($k, $defaults[$k], "Process")
    }
}

# 5. Pre-flight Port Conflict Check
try {
    $tcp = Get-NetTCPConnection -LocalPort ([int]$port) -State Listen -ErrorAction SilentlyContinue
    if ($tcp) {
        $proc = Get-Process -Id $tcp.OwningProcess -ErrorAction SilentlyContinue
        Write-Host "WARNING: Port $port is already bound by PID $($tcp.OwningProcess) ($($proc.ProcessName))." -ForegroundColor Yellow
        Write-Host "If this is a previous AlphaDesk instance, terminate it before starting a new one." -ForegroundColor Yellow
    }
} catch {
    # Ignore if NetTCPConnection cmdlet is not available
}

# 6. Target Browser URL (0.0.0.0 is not browser-navigable on Windows)
$browserHost = if ($bind -eq "0.0.0.0") { "localhost" } else { $bind }
$targetUrl = "http://${browserHost}:${port}"

$activeMode = [System.Environment]::GetEnvironmentVariable("ALPHADESK_MODE", "Process")
Write-Host ""
Write-Host "=== AlphaDesk starting on $targetUrl ===" -ForegroundColor Cyan
Write-Host "Mode: $activeMode | Port: $port" -ForegroundColor Gray
Write-Host "Press Ctrl+C to stop."
Write-Host ""

# 7. Non-blocking Browser Launcher (polls socket until uvicorn binds to eliminate ERR_CONNECTION_REFUSED)
Start-Job -ScriptBlock {
    param($url, $p, $pollHost)
    $attempts = 0
    while ($attempts -lt 40) {
        Start-Sleep -Milliseconds 250
        try {
            $client = [System.Net.Sockets.TcpClient]::new()
            $client.Connect($pollHost, [int]$p)
            $client.Close()
            Start-Process $url
            break
        } catch {
            $attempts++
        }
    }
} -ArgumentList $targetUrl, $port, $browserHost | Out-Null

# =============================================================================
# [MODIFIED 2026-10-27]: Disable auto-reloading to protect live trading engine during backtests
# ORIGINAL INTENT: Auto-reloading (--reload) was added on 2026-10-24 for mobile router updates,
# but Uvicorn's root directory watcher restarted the server on every scratch/*.py write,
# stopping the live trading engine during backtest runs.
# REASON FOR CHANGE: Remove --reload to ensure the trading engine stays permanently running
# without interruption when backtests are launched or scratch files are modified.
# SAFE ROLLBACK: The previous reload invocation is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# # [MODIFIED 2026-10-24]: Enable auto-reloading for backend router updates
# # ORIGINAL INTENT: Ran static uvicorn worker process.
# # REASON FOR CHANGE: Enabled hot-reload on backend module edits so mobile/widget updates take effect immediately.
# # SAFE ROLLBACK: The original command is preserved below as comment.
# # -----------------------------------------------------------------------------
# # [PREVIOUS CODE - PRESERVED]:
# # & $venvPy -m uvicorn app.main:app --app-dir backend --host $bind --port $port
# # -----------------------------------------------------------------------------
# # [NEW CODE]:
# & $venvPy -m uvicorn app.main:app --app-dir backend --host $bind --port $port --reload
# -----------------------------------------------------------------------------
# [NEW CODE]:
& $venvPy -m uvicorn app.main:app --app-dir backend --host $bind --port $port
# =============================================================================
