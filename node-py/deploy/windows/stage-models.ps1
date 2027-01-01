param(
    [Parameter(Mandatory=$true)][string]$Release,
    [string]$Root = 'C:\harmony\inference',
    [string]$Proxy = ''
)
$ErrorActionPreference='Stop'
$env:PYTHONUTF8='1'
$env:PYTHONUNBUFFERED='1'
$env:PIP_DISABLE_PIP_VERSION_CHECK='1'
$env:HF_HOME="$Root\cache\huggingface"
if ($Proxy) { $env:HTTP_PROXY=$Proxy; $env:HTTPS_PROXY=$Proxy }
$python="$Root\venvs\control\Scripts\python.exe"
& $python -m pip install 'huggingface-hub==0.36.2'
if ($LASTEXITCODE -ne 0) { throw 'Model downloader install failed' }
& $python "$Release\stage-models.py" --root "$Root\models" --models "$Release\models.json"
if ($LASTEXITCODE -ne 0) { throw 'Some models remain unstaged; see models.json' }
