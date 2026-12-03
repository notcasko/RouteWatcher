$ErrorActionPreference = "Stop"

$SrcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $SrcDir
$ReleaseRoot = Join-Path $RootDir "release"
$BuildTmp = Join-Path $SrcDir "build"
$DistOut = Join-Path $ReleaseRoot "EveRouteWatcher"
$ZipOut = Join-Path $ReleaseRoot "EveRouteWatcher-win64.zip"

if (Test-Path $DistOut) { Remove-Item $DistOut -Recurse -Force }
if (Test-Path $ZipOut) { Remove-Item $ZipOut -Force }
if (-not (Test-Path $ReleaseRoot)) { New-Item -ItemType Directory -Path $ReleaseRoot | Out-Null }

Push-Location $SrcDir
try {
    python -m PyInstaller --noconfirm --clean --distpath $ReleaseRoot --workpath $BuildTmp eve_route_watcher.spec
    Copy-Item (Join-Path $SrcDir "README_RELEASE.md") (Join-Path $DistOut "README.md") -Force
    $SdeSrc = Join-Path $SrcDir "data\sde_cache.db"
    if (Test-Path $SdeSrc) {
        $DistData = Join-Path $DistOut "data"
        New-Item -ItemType Directory -Path $DistData -Force | Out-Null
        Copy-Item $SdeSrc (Join-Path $DistData "sde_cache.db") -Force
    }
    Compress-Archive -Path $DistOut -DestinationPath $ZipOut -CompressionLevel Optimal
} finally {
    Pop-Location
}

if (Test-Path $BuildTmp) { Remove-Item $BuildTmp -Recurse -Force }
Write-Host "Release built at: $DistOut"
Write-Host "Zip archive at:   $ZipOut"
