# Register scripts/daily.ps1 as a Windows scheduled task (current user).
# Runs daily at -At (default 10:00); if the laptop was off or asleep at that
# time it runs as soon as it is back. A cycle still running is never doubled.
# -EveryHours N repeats the cycle every N hours from -At (e.g. 6 = 4 cycles a
# day). Directory submissions keep their own 20h caps, so extra cycles only add
# instant links, listings and new sites/directories.
# Remove with:  Unregister-ScheduledTask -TaskName 'BLF daily' -Confirm:$false
param([string]$At = '10:00', [string]$TaskName = 'BLF daily', [int]$EveryHours = 0)
$script = Join-Path $PSScriptRoot 'daily.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $script)
$trigger = New-ScheduledTaskTrigger -Daily -At $At
if ($EveryHours -gt 0) {
    $rep = New-ScheduledTaskTrigger -Once -At $At -RepetitionInterval (New-TimeSpan -Hours $EveryHours) `
        -RepetitionDuration (New-TimeSpan -Days 1)
    $trigger.Repetition = $rep.Repetition
}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 12) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description 'BingLinkFinder daily cycle (instant links, submissions, listings, report)' -Force |
    Select-Object TaskName, State
