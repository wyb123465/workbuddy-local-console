param([switch]$RunNow)
$ErrorActionPreference = 'Stop'
$python = (Get-Command python.exe -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) {
    throw 'pythonw.exe not found beside python.exe. Install Python with pythonw support first.'
}
$script = Join-Path $PSScriptRoot 'income.py'
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"{0}"' -f $script) -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'WorkBuddyIncome' -Action $action -Trigger $trigger -Settings $settings -Description 'Run check-in and travel every 5 minutes; shared locks prevent duplicate actions.' -Force | Select-Object TaskName, State | Format-List
if ($RunNow) { Start-ScheduledTask -TaskName 'WorkBuddyIncome' }
Write-Host 'Income task registered: every 5 minutes. No gateway required.'
