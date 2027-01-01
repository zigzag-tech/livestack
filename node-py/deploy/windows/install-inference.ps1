<# Install an additive, local-only inference preparation service. #>
param(
    [Parameter(Mandatory=$true)][string]$Config,
    [Parameter(Mandatory=$true)][string]$Release,
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [Parameter(Mandatory=$true)][ValidatePattern('^LivestackInference-[A-Za-z0-9-]+$')][string]$ServiceName
)
$ErrorActionPreference = 'Stop'
$Config = (Resolve-Path $Config).Path
$Release = (Resolve-Path $Release).Path
if (-not (Test-Path "$Release\livestack_node\windows_inference.py")) { throw 'Invalid node-py release' }
if (-not (Test-Path $Python)) { throw 'Base Python is required' }
$settings = Get-Content -Raw $Config | ConvertFrom-Json
if (-not $settings.state_dir -or -not $settings.argv -or -not $settings.health_port) { throw 'Invalid inference config' }
if ($settings.launch_enabled -ne $false) { throw 'Install in staging mode first (launch_enabled=false)' }
New-Item -ItemType Directory -Force $settings.state_dir | Out-Null
# LocalService can read private configuration and write only its own state.
& icacls.exe $Config /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' '*S-1-5-19:(R)' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Config ACL failed' }
& icacls.exe $settings.state_dir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-19:(OI)(CI)M' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'State ACL failed' }
$binary = '"{0}" -m livestack_node.windows_inference --config "{1}" --service-name {2}' -f $Python,$Config,$ServiceName
$existing = Get-Service $ServiceName -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.Status -ne 'Stopped') { Stop-Service $ServiceName }
    & sc.exe config $ServiceName binPath= $binary start= auto obj= 'NT AUTHORITY\LocalService' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Service update failed' }
} else {
    New-Service -Name $ServiceName -BinaryPathName $binary -StartupType Automatic -Credential (New-Object System.Management.Automation.PSCredential('NT AUTHORITY\LocalService',(New-Object System.Security.SecureString))) | Out-Null
}
$key = "HKLM:\SYSTEM\CurrentControlSet\Services\$ServiceName"
New-ItemProperty -Path $key -Name Environment -PropertyType MultiString -Value @("PYTHONPATH=$Release",'PYTHONUTF8=1','PYTHONUNBUFFERED=1') -Force | Out-Null
& sc.exe failure $ServiceName reset= 86400 actions= restart/60000/restart/60000/restart/60000 | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Service recovery configuration failed' }
Start-Service $ServiceName
$files=@(Get-ChildItem $Release -Recurse -File | Where-Object {$_.FullName -notmatch '[\\/]__pycache__[\\/]'} | Sort-Object FullName | ForEach-Object {
    @{path=$_.FullName.Substring($Release.Length+1).Replace('\','/'); bytes=$_.Length;
      sha256=(Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower()}
})
$manifest=$files | ConvertTo-Json -Depth 4 -Compress
$digest=[System.Security.Cryptography.SHA256]::Create()
$releaseDigest=[BitConverter]::ToString($digest.ComputeHash([Text.Encoding]::UTF8.GetBytes($manifest))).Replace('-','').ToLower()
$digest.Dispose()
@{service=$ServiceName; installed_at=(Get-Date).ToUniversalTime().ToString('o');
  release=$Release; release_sha256=$releaseDigest; files=$files;
  config=$Config; config_sha256=(Get-FileHash $Config -Algorithm SHA256).Hash.ToLower();
  python=$Python; automatic_start=$true; account='NT AUTHORITY\LocalService';
  launch_enabled=$false; qualified=$false} | ConvertTo-Json -Depth 8 |
  Set-Content -Encoding UTF8 (Join-Path $settings.state_dir 'installation.json')
Get-Service $ServiceName | Select-Object Name,Status
