# Register a separate Scheduled Task (running as SYSTEM) that pulls self-update releases for
# the native Windows worker service (LivestackWorkloadWorker). SYSTEM can write the service's
# HKLM registry `Environment` value and the ACL'd worker config JSON, and runs outside the
# service so `sc.exe stop/start` of the worker never kills the updater.
#
# Run in an elevated Windows PowerShell 5.1 console:
#   powershell -ExecutionPolicy Bypass -File install-windows-task.ps1 `
#     -Config C:\harmony\config\xc-win-1-native.json
[CmdletBinding()]
param(
  [Parameter(Mandatory=$true)][string]$Config,
  [string]$TaskName = 'LivestackWorkerSelfUpdate',
  [string]$Python = 'C:\Program Files\Python312\python.exe',
  [string]$InstallDir = 'C:\harmony\self-update',
  [int]$IntervalMinutes = 15,
  [switch]$RunNow
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Config)) { throw "worker config not found: $Config" }
if (-not (Test-Path -LiteralPath $Python)) { throw "python not found: $Python" }
$Config = (Resolve-Path -LiteralPath $Config).Path
$Python = (Resolve-Path -LiteralPath $Python).Path

New-Item -ItemType Directory -Force $InstallDir | Out-Null
$launcherSrc = Join-Path $PSScriptRoot 'self-update-launcher.py'
$launcher = Join-Path $InstallDir 'self-update-launcher.py'
Copy-Item -LiteralPath $launcherSrc -Destination $launcher -Force

function XmlEsc([string]$s) { return [System.Security.SecurityElement]::Escape($s) }
$interval = 'PT' + [string]$IntervalMinutes + 'M'
$argsLine = '-B "' + $launcher + '" --config "' + $Config + '" --once'
$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Pull-based signed self-update for Livestack workload worker</Description>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Triggers>
    <BootTrigger>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>$interval</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </BootTrigger>
  </Triggers>
  <Actions Context="Author">
    <Exec>
      <Command>$(XmlEsc $Python)</Command>
      <Arguments>$(XmlEsc $argsLine)</Arguments>
    </Exec>
  </Actions>
</Task>
"@
Register-ScheduledTask -TaskName $TaskName -Xml $xml -Force | Out-Null
Write-Output "Registered Scheduled Task '$TaskName' (SYSTEM, every $IntervalMinutes min, runs $launcher --config $Config)"
if ($RunNow) {
  Start-ScheduledTask -TaskName $TaskName
  Write-Output "Started '$TaskName'; inspect with: Get-ScheduledTaskInfo -TaskName $TaskName"
}
