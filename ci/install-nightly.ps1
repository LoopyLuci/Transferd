<#
.SYNOPSIS
  Registers, or removes, a nightly run of the full local pipeline in Windows Task Scheduler.

.DESCRIPTION
  The task runs `python ci/ci.py run --profile full` in this repository each night. It writes the run's
  report to target\ci\latest.json, and the summary can be read with `python ci/ci.py last`. If the
  computer was off at the time, the task runs at the next start (StartWhenAvailable). A run that is still
  going when the next one is due is not started twice (IgnoreNew).

  Nothing is registered until this script is run. It changes the scheduler of the current user only.

.PARAMETER At
  The daily start time, 24-hour, for example 03:00.

.PARAMETER Remove
  Unregister the task instead of creating it.

.EXAMPLE
  pwsh -File ci\install-nightly.ps1 -At 03:00

.EXAMPLE
  pwsh -File ci\install-nightly.ps1 -Remove
#>
[CmdletBinding()]
param(
    [string]$At = '03:00',
    [string]$TaskName = 'Transferd local CI (nightly)',
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the task '$TaskName' if it existed."
    return
}

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) {
    throw 'python is not on PATH. Install Python 3.11 or newer, then run this again.'
}

$action = New-ScheduledTaskAction -Execute $python -Argument 'ci\ci.py run --profile full' -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 4)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Nightly full local CI for Transferd. Summary: python ci/ci.py last' -Force | Out-Null
Write-Host "Registered '$TaskName' to run daily at $At in $root."
Write-Host 'Check it with: python ci/ci.py last'
