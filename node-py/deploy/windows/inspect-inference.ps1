param([string]$Root='C:\harmony\inference')
$ErrorActionPreference='Stop'
$services=@(Get-CimInstance Win32_Service | Where-Object {$_.Name -like 'LivestackInference-*'} |
    Select-Object Name,State,StartMode,StartName,ProcessId)
$readiness=@{}
$installations=@{}
foreach ($name in @('asr','tts','image')) {
    $config=Get-Content -Raw "$Root\config\$name.json" | ConvertFrom-Json
    try {
        $readiness[$name]=(Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 "http://127.0.0.1:$($config.health_port)/health").Content | ConvertFrom-Json
    } catch { $readiness[$name]=@{state='unreachable'; error=$_.Exception.Message} }
    $receipt=Get-Content -Raw "$Root\state\$name\installation.json" | ConvertFrom-Json
    $installations[$name]=@{release=$receipt.release; release_sha256=$receipt.release_sha256;
        config_sha256=$receipt.config_sha256; launch_enabled=$config.launch_enabled;
        register=$config.environment.LIVESTACK_REGISTER; mesh=$config.environment.LIVESTACK_MESH_ENABLED}
}
$tasks=@(foreach ($name in @('Harmony-Native-Inference-Prepare','Harmony-Native-Inference-Models')) {
    $task=Get-ScheduledTask $name
    $info=Get-ScheduledTaskInfo $name
    @{name=$name; state=[string]$task.State; last_result=$info.LastTaskResult;
      last_run=$info.LastRunTime.ToUniversalTime().ToString('o')}
})
@{captured_at=(Get-Date).ToUniversalTime().ToString('o'); machine=$env:COMPUTERNAME;
  gpu=@(Get-CimInstance Win32_VideoController | Select-Object Name);
  services=$services; readiness=$readiness; installations=$installations; tasks=$tasks;
  qualified=$false; activation=$false} | ConvertTo-Json -Depth 12
