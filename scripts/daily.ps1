# One daily cycle for a laptop / Windows box (no always-on worker needed).
# Register it once with scripts/install-daily-task.ps1; logs go to data/logs/.
#
#   instant verify  -> re-check links not checked for a week
#   instant run     -> new site-report links (only untried pairs)
#   submit --live   -> directory forms, capped per site and per directory
#   find-listings   -> look for approved directory listings
#   discover/harvest/check -> new directories (only with GITHUB_TOKEN set)
#   backlinks-report -> exports/backlinks_report.csv
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $root 'data\logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("daily-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))

# A manual run (or yesterday's cycle) still going: two writers on the same
# pairs would clash, so skip today and let that one finish.
$busy = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*app.cli*' -and $_.CommandLine -match ' (instant|submit) ' }
if ($busy) {
    Add-Content -Path $log -Value ("{0} skipped: another blf run is active (pid {1})" -f
        (Get-Date -Format 'HH:mm:ss'), (($busy | ForEach-Object ProcessId) -join ',')) -Encoding utf8
    exit 0
}

function Invoke-Step([string]$name, [string[]]$cliArgs) {
    Add-Content -Path $log -Value ("`n=== {0} {1} ===" -f (Get-Date -Format 'HH:mm:ss'), $name) -Encoding utf8
    # PowerShell 5.1 '>>' writes UTF-16; keep the whole log in UTF-8
    & $py -m app.cli @cliArgs 2>&1 | ForEach-Object { "$_" } | Out-File -FilePath $log -Append -Encoding utf8
    Add-Content -Path $log -Value ("=== {0} exit {1} ===" -f $name, $LASTEXITCODE) -Encoding utf8
}

if ((Get-Date).DayOfWeek -eq 'Monday') { Invoke-Step 'instant sync' @('instant', 'sync') }
Invoke-Step 'instant verify' @('instant', 'verify', '--max-age-hours', '168')
Invoke-Step 'instant run' @('instant', 'run', '--workers', '150', '--batch', '50')
Invoke-Step 'submit' @('submit', 'run', '--live', '--limit', '30')
Invoke-Step 'find listings' @('link', 'find-listings')

$envFile = Join-Path $root '.env'
$hasToken = (Test-Path $envFile) -and (Select-String -Path $envFile -Pattern '^GITHUB_TOKEN=\S+' -Quiet)
if ($hasToken) {
    Invoke-Step 'discover' @('discover')
    Invoke-Step 'harvest' @('harvest')
    Invoke-Step 'check' @('check')
}
Invoke-Step 'backlinks report' @('backlinks-report')
