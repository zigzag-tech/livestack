<# Durable continuation of preparation only. Never enables worker launch. #>
param(
    [Parameter(Mandatory=$true)][string]$SourceRoot,
    [string]$Root='C:\harmony\inference',
    [string]$Proxy=''
)
$ErrorActionPreference='Stop'
$env:PIP_DISABLE_PIP_VERSION_CHECK='1'
$env:PYTHONUTF8='1'
$env:PYTHONUNBUFFERED='1'
$state="$Root\state\continuation.json"
function Publish-State([string]$Phase) {
    @{phase=$Phase; at=(Get-Date).ToUniversalTime().ToString('o'); source=$SourceRoot;
      qualified=$false; activation=$false} | ConvertTo-Json | Set-Content -Encoding UTF8 $state
}
function Wait-Existing([string]$Name) {
    while ($true) {
        $task=Get-ScheduledTask $Name -ErrorAction SilentlyContinue
        if (-not $task -or $task.State -ne 'Running') { break }
        Start-Sleep -Seconds 30
    }
}
$source="$SourceRoot\livestack"
$deploy="$source\node-py\deploy\windows"
try {
    Publish-State 'waiting-existing-installer'
    Wait-Existing 'Harmony-Native-Inference-Prepare'
    $running=Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'python.exe' -and $_.CommandLine -like "*$Root\venvs\*" -and $_.CommandLine -like '*-m pip install*'
    }
    if ($running) { throw 'Existing native pip process remains; refusing a duplicate installation' }
    Publish-State 'installing-shared-audio-tools'
    $ffmpeg=Get-Content -Raw "$deploy\ffmpeg.json" | ConvertFrom-Json
    & "$deploy\install-ffmpeg.ps1" -Archive "$Root\downloads\$($ffmpeg.sha256).zip" -Root $Root
    Publish-State 'installing-and-verifying-software'
    & "$deploy\prepare-inference.ps1" -Source $source -AsrSource "$SourceRoot\polyasr" -TtsSource "$SourceRoot\polytts" -Root $Root -Proxy $Proxy
    if ($LASTEXITCODE -ne 0) { throw 'Native software preparation failed' }
    Publish-State 'waiting-existing-model-download'
    Wait-Existing 'Harmony-Native-Inference-Models'
    $running=Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'python.exe' -and $_.CommandLine -like '*stage-models.py*' -and $_.CommandLine -like "*--root $Root\models*"
    }
    if ($running) { throw 'Existing model process remains; refusing duplicate staging' }
    Publish-State 'verifying-and-binding-models'
    & "$deploy\stage-models.ps1" -Release $deploy -Root $Root -Proxy $Proxy
    if ($LASTEXITCODE -ne 0) { throw 'Model preparation remains incomplete' }
    Publish-State 'installing-diagnostic-services'
    & "$deploy\configure-inference.ps1" -Release "$source\node-py" -Source $source -AsrSource "$SourceRoot\polyasr" -TtsSource "$SourceRoot\polytts" -Root $Root
    foreach ($port in @(8811,8812,8813)) {
        $deadline=(Get-Date).AddMinutes(3)
        do {
            Start-Sleep -Seconds 2
            $health=(Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 "http://127.0.0.1:$port/health").Content | ConvertFrom-Json
        } while ($health.state -eq 'starting' -and (Get-Date) -lt $deadline)
        if ($health.state -notin @('waiting-gpu','staged') -or $health.qualified -ne $false -or $health.launch_enabled -ne $false) {
            throw "Diagnostic service $port is not prepared: $($health.state)"
        }
    }
    & "$deploy\inspect-inference.ps1" -Root $Root | Set-Content -Encoding UTF8 "$Root\state\preparation-receipt.json"
    Publish-State 'software-and-models-prepared-hardware-qualification-pending'
} catch {
    @{phase='preparation-error'; at=(Get-Date).ToUniversalTime().ToString('o');
      error=$_.Exception.Message; source=$SourceRoot; qualified=$false; activation=$false} |
      ConvertTo-Json | Set-Content -Encoding UTF8 $state
    throw
}
