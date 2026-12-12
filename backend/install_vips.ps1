# Install the official full x64 libvips distribution with OpenJPEG.
$ErrorActionPreference = 'Stop'
$version = '8.19.0'
$root = Join-Path $PSScriptRoot '.vips'
$target = Join-Path $root $version
if (Test-Path $target) {
    $dll = Get-ChildItem $target -Recurse -Filter 'libvips-42.dll' | Select-Object -First 1
    if ($dll) { Write-Host "Full libvips already installed: $($dll.DirectoryName)"; exit 0 }
    Remove-Item $target -Recurse -Force
}
New-Item -ItemType Directory -Path $root -Force | Out-Null
$archive = Join-Path $root "vips-dev-x64-all-$version.zip"
$url = "https://github.com/libvips/build-win64-mxe/releases/download/v$version/vips-dev-x64-all-$version.zip"
$expected = '93ec360ed025340fc50772a1cf708713c2b2f0031f79aaa56887073ec9ca49e9'
try {
    Write-Host 'Downloading official full libvips (OpenJPEG enabled)...'
    Invoke-WebRequest -Uri $url -OutFile $archive -UseBasicParsing
    if ((Get-FileHash $archive -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) {
        throw 'libvips archive SHA256 mismatch.'
    }
    Expand-Archive -Path $archive -DestinationPath $target -Force
    $dll = Get-ChildItem $target -Recurse -Filter 'libvips-42.dll' | Select-Object -First 1
    if (-not $dll) { throw 'libvips DLL not found in the official archive.' }
    Write-Host "Installed libvips: $($dll.DirectoryName)"
} finally {
    Remove-Item $archive -Force -ErrorAction SilentlyContinue
}
