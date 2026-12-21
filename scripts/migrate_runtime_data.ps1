#Requires -Version 5.1
<#
.SYNOPSIS
  Move leftover root *.db / *.jsonl runtime files into data/.

.DESCRIPTION
  New code writes under data/. This script relocates repo-root blotters,
  JSONL logs, SQLite WAL/SHM, and kill-switch sentinels that still sit
  next to main.py.

  Refuses to run while a supervisor or main.py --instance worker is alive.
  Moving an open SQLite file on Windows can succeed and still leave the
  process writing into an empty replacement DB.

.PARAMETER Force
  Overwrite a destination file that already exists. Does not override the
  live-process guard.
#>
param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$live = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.CommandLine -and
        $_.CommandLine -match 'orchestration\.supervisor|main\.py --instance'
    }
if ($live) {
    Write-Host "Refusing to migrate: trading processes are running." -ForegroundColor Red
    $live | ForEach-Object { Write-Host "  PID $($_.ProcessId)  $($_.CommandLine)" }
    Write-Host "Stop the supervisor (SIGINT / CTRL_BREAK), then re-run." -ForegroundColor Yellow
    exit 2
}

$DestDir = Join-Path $ProjectRoot "data"
New-Item -ItemType Directory -Force -Path $DestDir | Out-Null

$patterns = @(
    "kalshi_bot*.db",
    "kalshi_bot*.db-wal",
    "kalshi_bot*.db-shm",
    "kalshi_bot*.jsonl",
    "kalshi_bot*.kill_switch_alert.json",
    "_test_legacy.db"
)

$moved = 0
$skipped = 0
$locked = 0

foreach ($pattern in $patterns) {
    Get-ChildItem -File -Path $ProjectRoot -Filter $pattern -ErrorAction SilentlyContinue | ForEach-Object {
        $dest = Join-Path $DestDir $_.Name
        if ((Test-Path $dest) -and -not $Force) {
            Write-Host "skip exists: $($_.Name)" -ForegroundColor DarkYellow
            $script:skipped++
            return
        }
        try {
            Move-Item -LiteralPath $_.FullName -Destination $dest -Force:$Force
            Write-Host "moved  $($_.Name)"
            $script:moved++
        } catch {
            Write-Host "locked $($_.Name)  ($($_.Exception.Message))" -ForegroundColor Red
            $script:locked++
        }
    }
}

Write-Host ""
Write-Host "moved=$moved  skipped=$skipped  locked=$locked  dest=$DestDir"
if ($locked -gt 0) {
    Write-Host "Some files are still open. Close the handle, then re-run." -ForegroundColor Yellow
    exit 1
}
exit 0
