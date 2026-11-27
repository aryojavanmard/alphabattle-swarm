<#
.SYNOPSIS
    Launch the AlphaBattle HDE v3 Autonomous Research Swarm Supervisor on Windows 11.
.DESCRIPTION
    Runs strictly under your own account (never under swarm/runner/arena).
    To stop gracefully at any time, create C:\judge\state\KILL_SWITCH (e.g. New-Item C:\judge\state\KILL_SWITCH).
#>
param(
    [string]$ConfigPath = "config\swarm.default.toml",
    [string]$SeedCheckpoint = "",
    [int]$MaxRounds = 0
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
New-Item -ItemType Directory -Force -Path "logs" | Out-Null
$logFile = "logs\supervisor_$timestamp.log"

Write-Host "Starting AlphaBattle HDE v3 Research Swarm Supervisor..." -ForegroundColor Cyan
Write-Host "Log file: $logFile" -ForegroundColor Cyan
Write-Host "To halt cleanly: New-Item C:\judge\state\KILL_SWITCH" -ForegroundColor Yellow

$pyArgs = @("-m", "alphabattle_swarm.supervisor", "--config", $ConfigPath, "--max-rounds", "$MaxRounds")
if ($SeedCheckpoint) {
    $pyArgs += @("--seed-checkpoint", $SeedCheckpoint)
}

$prevEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    & python -u @pyArgs 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $logFile -Append
    $exitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEAP
}

if ($exitCode -ne 0) {
    throw "Supervisor exited with code $exitCode. See $logFile"
}
Write-Host "Supervisor stopped cleanly." -ForegroundColor Green
