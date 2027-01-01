<# Add local diagnostic services. No worker launch or fleet registration. #>
param(
    [Parameter(Mandatory=$true)][string]$Release,
    [Parameter(Mandatory=$true)][string]$Source,
    [Parameter(Mandatory=$true)][string]$AsrSource,
    [Parameter(Mandatory=$true)][string]$TtsSource,
    [string]$Root = 'C:\harmony\inference'
)
$ErrorActionPreference='Stop'
New-Item -ItemType Directory -Force "$Root\config" | Out-Null
$python="$Root\venvs\control\Scripts\python.exe"
$specs=@(
    @{name='asr'; port=8811; cwd="$AsrSource\cuda";
      argv=@("$Root\venvs\asr\Scripts\python.exe","$AsrSource\cuda\server.py");
      modules=@('torch','torchaudio','torchvision','qwen_asr','silero_vad','resemblyzer','soundfile');
      models=@('asr','aligner','diarization','segmentation','speaker-embedding');
      environment=@{POLYASR_WARM_ON_START='0'; PYTHONPATH="$Release;$AsrSource\cuda;$AsrSource"}},
    @{name='tts'; port=8812; cwd=$TtsSource;
      argv=@("$Root\venvs\tts\Scripts\python.exe","$TtsSource\server.py");
      modules=@('torch','torchaudio','qwen_tts','voxcpm','soundfile');
      models=@('qwen-tts','voxcpm');
      environment=@{POLYTTS_RUNTIME='pytorch'; POLYTTS_DEFAULT_RESIDENCY='UNPINNED';
                    POLYTTS_VOICES_DIR="$Root\voices"; POLYTTS_MODELS_DIR="$Root\models\tts";
                    PYTHONPATH="$Release;$TtsSource"}},
    @{name='image'; port=8813; cwd=$Source;
      argv=@("$Root\venvs\image\Scripts\python.exe",'-m','livestack_node.imagegen.klein');
      modules=@('torch','diffusers','transformers','bitsandbytes','livestack_node.imagegen.klein');
      models=@('klein'); environment=@{PYTHONPATH=$Release}}
)
foreach ($spec in $specs) {
    $name=$spec.name
    $environment=$spec.environment
    $environment.HF_HOME="$Root\cache\huggingface"
    $environment.HF_HUB_CACHE="$Root\models\runtime-hub"
    $environment.LIVESTACK_REGISTER='0'
    $environment.LIVESTACK_MESH_ENABLED='0'
    $environment.HF_HUB_OFFLINE='1'
    $environment.TRANSFORMERS_OFFLINE='1'
    if (Test-Path "$Root\state\ffmpeg-bin.json") {
        $ffmpeg=Get-Content -Raw "$Root\state\ffmpeg-bin.json" | ConvertFrom-Json
        $environment.PATH="$($ffmpeg.bin);$env:PATH"
    }
    $config=@{state_dir="$Root\state\$name"; health_port=$spec.port;
              argv=$spec.argv; cwd=$spec.cwd; modules=$spec.modules;
              model_receipts=@($spec.models | ForEach-Object {"$Root\models\$_-receipt.json"});
              environment=$environment; launch_enabled=$false; cpu=2; memory_bytes=8589934592;
              interval_seconds=300}
    $path="$Root\config\$name.json"
    $config | ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 $path
    & "$PSScriptRoot\install-inference.ps1" -Config $path -Release $Release -Python $python -ServiceName "LivestackInference-$name"
}
