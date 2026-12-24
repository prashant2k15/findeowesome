# One daily cycle for a laptop / Windows box (no always-on worker needed).
# Register it once with scripts/install-daily-task.ps1; logs go to data/logs/.
#
#   instant verify  -> re-check links not checked for a week
#   submit --live   -> directory forms, capped per site and per directory
#                      (first, so it runs at the same time every day)
#   find-listings   -> look for approved directory listings
#   new sites       -> register your new live sites (LOCAL_SITES_DIR / LOCAL_SITE_LISTS)
#   instant run     -> new site-report links (only untried pairs)
#   instant browser -> report pages that draw their link with JavaScript, rendered
#                      in headless Chromium (<= 2h; needs playwright + BROWSER_EXECUTABLE)
#   instant slow    -> the same, but for report hosts that rate-limit us: proven
#                      templates only, one thread per host, paused + retried (<= 4h)
#   discover/harvest/check -> new directories (only with GITHUB_TOKEN set)
#   backlinks-report -> exports/backlinks_report.csv (+ summary by site)
#   publish reports -> push the CSVs to a private repo (REPORTS_REPO_DIR)
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $root 'data\logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("daily-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))

# Keep the machine awake while the cycle runs: a laptop that idles into sleep
# freezes every step mid-run (2026-12-23: a whole night lost). On a Modern
# Standby laptop the display turning off is itself what drops it into standby
# and cuts the network, so the display has to stay on too (2026-12-24: the
# browser lane lost every host when the screen timed out). This lasts only as
# long as this script runs; closing the lid still sleeps.
try {
    Add-Type -Namespace Blf -Name Power -ErrorAction Stop -MemberDefinition `
        '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);'
} catch { }
try { [void][Blf.Power]::SetThreadExecutionState([uint32]'0x80000003') } catch { }  # CONTINUOUS | SYSTEM_REQUIRED | DISPLAY_REQUIRED

# A manual run (or yesterday's cycle) of the same command still going: two
# writers on the same pairs would clash, so that step is skipped today while
# the rest of the cycle still runs.
# Only this copy's runs count: another copy of the tool on the same machine
# (its own folder and .venv) has its own database and its own cycle.
$venvDir = (Join-Path $root '.venv') + '\'
function Get-BusyPid([string]$kind) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object {
            $_.ExecutablePath -and $_.ExecutablePath.StartsWith($venvDir, [StringComparison]::OrdinalIgnoreCase) -and
            $_.CommandLine -like '*app.cli*' -and $_.CommandLine -match " $kind "
        } |
        ForEach-Object { $_.ProcessId }
}

function Invoke-Step([string]$name, [string[]]$cliArgs, [string]$guard = '') {
    Add-Content -Path $log -Value ("`n=== {0} {1} ===" -f (Get-Date -Format 'HH:mm:ss'), $name) -Encoding utf8
    if ($guard) {
        $busy = @(Get-BusyPid $guard)
        if ($busy.Count -gt 0) {
            Add-Content -Path $log -Value ("skipped: a '{0}' run is already active (pid {1})" -f
                $guard, ($busy -join ',')) -Encoding utf8
            return
        }
    }
    # PowerShell 5.1 '>>' writes UTF-16; keep the whole log in UTF-8
    & $py -m app.cli @cliArgs 2>&1 | ForEach-Object { "$_" } | Out-File -FilePath $log -Append -Encoding utf8
    Add-Content -Path $log -Value ("=== {0} exit {1} ===" -f $name, $LASTEXITCODE) -Encoding utf8
}

if ((Get-Date).DayOfWeek -eq 'Monday') { Invoke-Step 'instant sync' @('instant', 'sync') 'instant' }
Invoke-Step 'instant verify' @('instant', 'verify', '--max-age-hours', '168') 'instant'
Invoke-Step 'submit' @('submit', 'run', '--live', '--limit', '30') 'submit'
Invoke-Step 'find listings' @('link', 'find-listings')
Invoke-Step 'new sites' @('site', 'discover-local')
Invoke-Step 'instant run' @('instant', 'run', '--workers', '150', '--batch', '50') 'instant run'
Invoke-Step 'instant browser' @('instant', 'browser', '--minutes', '120', '--workers', '6') 'instant browser'
Invoke-Step 'instant slow lane' @('instant', 'run', '--slow', '--batch', '3000', '--workers', '60') 'instant run'

$envFile = Join-Path $root '.env'
$hasToken = (Test-Path $envFile) -and (Select-String -Path $envFile -Pattern '^GITHUB_TOKEN=\S+' -Quiet)
if ($hasToken) {
    Invoke-Step 'discover' @('discover')
    Invoke-Step 'harvest' @('harvest')
    Invoke-Step 'check' @('check')
}
Invoke-Step 'backlinks report' @('backlinks-report')

# Copy the CSVs into a separate PRIVATE git repo and push them, so the report
# can be opened from anywhere (this repo may be public: never put them here).
# Set REPORTS_REPO_DIR in .env to a clone of that private repo.
$reportsDir = $null
if (Test-Path $envFile) {
    $m = Select-String -Path $envFile -Pattern '^\s*REPORTS_REPO_DIR\s*=\s*"?([^"]+?)"?\s*$' | Select-Object -First 1
    if ($m) { $reportsDir = $m.Matches[0].Groups[1].Value }
}
if ($reportsDir -and (Test-Path (Join-Path $reportsDir '.git'))) {
    Add-Content -Path $log -Value ("`n=== {0} publish reports ===" -f (Get-Date -Format 'HH:mm:ss')) -Encoding utf8
    $exports = Join-Path $root 'exports'
    foreach ($f in 'backlinks_summary_by_site.csv', 'backlinks_report.csv', 'submission_attempts.csv') {
        $src = Join-Path $exports $f
        if (Test-Path $src) { Copy-Item -Path $src -Destination $reportsDir -Force }
    }
    $env:GCM_INTERACTIVE = 'never'      # a scheduled run must never wait on a sign-in window
    $env:GIT_TERMINAL_PROMPT = '0'
    & git -C $reportsDir add -A 2>&1 | ForEach-Object { "$_" } | Out-File -FilePath $log -Append -Encoding utf8
    & git -C $reportsDir commit -q -m ("Backlink report {0}" -f (Get-Date -Format 'yyyy-MM-dd')) 2>&1 |
        ForEach-Object { "$_" } | Out-File -FilePath $log -Append -Encoding utf8
    & git -C $reportsDir push -q origin HEAD 2>&1 | ForEach-Object { "$_" } | Out-File -FilePath $log -Append -Encoding utf8
    Add-Content -Path $log -Value ("=== publish reports exit {0} ===" -f $LASTEXITCODE) -Encoding utf8
}
