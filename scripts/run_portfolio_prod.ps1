#Requires -Version 5.1
<#
.SYNOPSIS
  Start the production portfolio supervisor (N StrategyInstance workers).

.DESCRIPTION
  Forces KALSHI_ENV=production. Requires typing YES unless -SkipConfirm.
  Refuses demo portfolio / demo worker YAML. Duration is passed through as
  --max-runtime-minutes on each worker (graceful stop; does not flatten).

  Workers are staggered to reduce Kalshi 429s. Shared session-loss and
  concurrent caps live in the portfolio gate. Restart is never.

.PARAMETER Portfolio
  Path to a production portfolio YAML.

.PARAMETER DryRun
  Print the spawn plan and exit.

.PARAMETER DurationMinutes
  If > 0, each worker shuts down gracefully after N minutes.

.PARAMETER SkipConfirm
  Skip the YES gate (automation only; still production).
#>
param(
    [string]$Portfolio = "config/portfolios/sports.prod.yaml",
    [switch]$DryRun,
    [int]$DurationMinutes = 0,
    [switch]$SkipConfirm
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

if ($Portfolio -match '\.demo\.') {
    Write-Host "Refusing demo portfolio on the production runner: $Portfolio" -ForegroundColor Red
    exit 1
}

$env:KALSHI_ENV = "production"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"

$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $Python = "python"
}

Write-Host ""
Write-Host "=== PRODUCTION portfolio supervisor ===" -ForegroundColor Yellow
Write-Host "  portfolio: $Portfolio"
Write-Host "  env:       $env:KALSHI_ENV"
Write-Host "  python:    $Python"
if ($DurationMinutes -gt 0) {
    Write-Host "  duration:  ${DurationMinutes}m (graceful --max-runtime-minutes per worker)"
} else {
    Write-Host "  duration:  until Ctrl+C / schedule window end"
}
Write-Host "  Real money. Shutdown cancels resting orders; it does not flatten positions."
Write-Host "  Workers are not auto-restarted."
Write-Host ""

$pyArgs = @("-m", "orchestration.supervisor", "--portfolio", $Portfolio)
if ($DryRun) {
    $pyArgs += "--dry-run"
}
if ($DurationMinutes -gt 0 -and -not $DryRun) {
    $pyArgs += @("--duration-minutes", "$DurationMinutes")
}
if ($SkipConfirm -and -not $DryRun) {
    $pyArgs += "--skip-confirm"
}

& $Python @pyArgs
exit $LASTEXITCODE
