<# Resolve/install native runtimes. Run as a durable scheduled task for SSH.
   Explicit process proxy only; never modifies machine environment or WSL. #>
param(
    [Parameter(Mandatory=$true)][string]$Source,
    [Parameter(Mandatory=$true)][string]$AsrSource,
    [Parameter(Mandatory=$true)][string]$TtsSource,
    [string]$Root = 'C:\harmony\inference',
    [string]$Toolchains = 'C:\harmony\toolchains',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [string]$Proxy = ''
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PYTHONUTF8 = '1'
$env:PYTHONUNBUFFERED = '1'
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
$env:HF_HOME = "$Root\cache\huggingface"
if ($Proxy) { $env:HTTP_PROXY=$Proxy; $env:HTTPS_PROXY=$Proxy }
$env:NO_PROXY='localhost,127.0.0.1,100.64.0.0/10'
New-Item -ItemType Directory -Force "$Root\state","$Root\wheels","$Root\venvs" | Out-Null
Start-Transcript -Path "$Root\state\prepare.log" -Append | Out-Null
function Run-Python([string]$Exe,[string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Python command failed (exit $LASTEXITCODE)" }
}
try {
    foreach ($path in @("$Source\shared-py\Cargo.toml", "$AsrSource\cuda\server.py", "$TtsSource\server.py")) {
        if (-not (Test-Path $path)) { throw "Incomplete source snapshot: $path" }
    }
    $buildPython="$Root\venvs\control\Scripts\python.exe"
    if (-not (Test-Path $buildPython)) { Run-Python $Python @('-m','venv',"$Root\venvs\control") }
    Run-Python $buildPython @('-m','pip','install','maturin==1.12.6','pytest==9.2.0','httpx==0.28.1',"$Source\node-py[broker]")
    $env:RUSTUP_HOME="$Toolchains\rustup"
    $env:CARGO_HOME="$Toolchains\cargo"
    $env:PATH = "$Toolchains\cargo\bin;$env:PATH"
    & "$Toolchains\cargo\bin\rustc.exe" --version
    if ($LASTEXITCODE -ne 0) { throw 'Shared Rust toolchain is not installed for the preparation account' }
    Run-Python $buildPython @('-m','maturin','build','--release','--locked','--manifest-path',"$Source\shared-py\Cargo.toml",'--interpreter',$buildPython,'--out',"$Root\wheels")
    $wheel=(Get-ChildItem "$Root\wheels\shared_py-*-win_amd64.whl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
    if (-not $wheel) { throw 'Native planner wheel is missing' }
    Run-Python $buildPython @('-m','pip','install',$wheel)
    foreach ($kind in @('asr','tts','image')) {
        $venv = "$Root\venvs\$kind"
        if (-not (Test-Path "$venv\Scripts\python.exe")) { Run-Python $Python @('-m','venv',$venv) }
        Run-Python "$venv\Scripts\python.exe" @('-m','pip','install','--upgrade','pip')
        Run-Python "$venv\Scripts\python.exe" @('-m','pip','install','torch==2.11.0','torchaudio==2.11.0','torchvision==0.26.0','--index-url','https://download.pytorch.org/whl/cu130')
    }
    foreach ($kind in @('asr','tts','image')) {
        Run-Python "$Root\venvs\$kind\Scripts\python.exe" @('-m','pip','install',$wheel,"$Source\node-py[broker]")
    }
    $asrPython="$Root\venvs\asr\Scripts\python.exe"
    foreach ($kind in @('asr','tts','image')) {
        Run-Python "$Root\venvs\$kind\Scripts\python.exe" @('-m','pip','install','-r',"$Source\node-py\deploy\windows\requirements-$kind.lock.txt")
    }
    foreach ($kind in @('control','asr','tts','image')) {
        Run-Python "$Root\venvs\$kind\Scripts\python.exe" @('-m','pip','check')
        Run-Python "$Root\venvs\$kind\Scripts\python.exe" @('-m','pip','freeze','--all') |
            Set-Content -Encoding UTF8 "$Root\state\$kind-packages.txt"
    }
    foreach ($kind in @('asr','tts','image')) {
        Run-Python "$Root\venvs\$kind\Scripts\python.exe" @(
            "$Source\node-py\deploy\windows\verify-runtime.py",'--kind',$kind,
            '--source-root',(Split-Path $Source),'--asr-source',$AsrSource,'--tts-source',$TtsSource,'--root',$Root)
    }
    'installed' | Set-Content "$Root\state\prepare-complete.txt"
} catch {
    $_ | Out-String | Write-Output
    $_ | Out-String | Set-Content "$Root\state\prepare-failed.txt"
    exit 1
} finally { Stop-Transcript | Out-Null }
