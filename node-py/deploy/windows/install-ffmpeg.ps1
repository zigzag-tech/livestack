param(
    [Parameter(Mandatory=$true)][string]$Archive,
    [string]$Root='C:\harmony\inference'
)
$ErrorActionPreference='Stop'
$pin=Get-Content -Raw "$PSScriptRoot\ffmpeg.json" | ConvertFrom-Json
if ((Get-FileHash $Archive -Algorithm SHA256).Hash.ToLower() -ne $pin.sha256 -or (Get-Item $Archive).Length -ne $pin.bytes) {
    throw 'FFmpeg archive does not match its pinned bytes/digest'
}
$destination="$Root\tools\ffmpeg-$($pin.sha256.Substring(0,12))"
if (-not (Test-Path $destination)) { Expand-Archive $Archive $destination }
$ffmpeg=Get-ChildItem "$destination\*\bin\ffmpeg.exe" | Select-Object -First 1
if (-not $ffmpeg -or -not (Get-ChildItem "$($ffmpeg.DirectoryName)\avcodec-*.dll")) { throw 'A shared FFmpeg build is required' }
$version=& $ffmpeg.FullName -version
if ($LASTEXITCODE -ne 0) { throw 'Native FFmpeg did not execute' }
$files=@(Get-ChildItem $ffmpeg.DirectoryName -File | Sort-Object Name | ForEach-Object {
    @{name=$_.Name; bytes=$_.Length; sha256=(Get-FileHash $_.FullName).Hash.ToLower()}
})
@{bin=$ffmpeg.DirectoryName; archive_sha256=$pin.sha256; version=$version[0]; files=$files} |
    ConvertTo-Json -Depth 5 | Set-Content -Encoding UTF8 "$Root\state\ffmpeg-bin.json"
$version[0]
