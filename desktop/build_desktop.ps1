#requires -Version 7.0
<#
.SYNOPSIS
    Build the portable Windows desktop executable for JJJieWQD-Cltrl.

.DESCRIPTION
    Uses PyInstaller to produce a single-file, windowed executable from
    desktop/desktop_app.py. The default output folder is dist/ in the
    repository root. All temporary build files stay under the repository's
    build/ folder unless -WorkDir is supplied.

.EXAMPLE
    pwsh ./desktop/build_desktop.ps1

.EXAMPLE
    pwsh ./desktop/build_desktop.ps1 -Python "C:\Python312\python.exe" -DistDir "D:\release"
#>
param(
    [string]$Python = $(if ($env:FEA_BUILD_PYTHON) { $env:FEA_BUILD_PYTHON } else { 'python' }),
    [string]$DistDir = '',
    [string]$WorkDir = '',
    [string]$AppName = 'JJJieWQD-Cltrl'
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'

$desktop = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $desktop
if (-not $DistDir) { $DistDir = Join-Path $root 'dist' }
if (-not $WorkDir) { $WorkDir = Join-Path $root 'build\desktop' }
$spec = $WorkDir
$work = Join-Path $WorkDir 'work'

New-Item -ItemType Directory -Force -Path $work, $spec, $DistDir | Out-Null

& $Python (Join-Path $desktop 'make_icon.py')
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed with exit code $LASTEXITCODE" }

& $Python -m PyInstaller `
  --noconfirm --clean --onefile --windowed `
  --name $AppName `
  --icon (Join-Path $desktop 'app.ico') `
  --paths $root `
  --hidden-import server `
  --hidden-import analysis_charts `
  --hidden-import export_engine `
  --hidden-import animation_engine `
  --hidden-import odb_cloud_engine `
  --hidden-import PIL `
  --hidden-import PIL.Image `
  --hidden-import PIL.ImageDraw `
  --hidden-import PIL.ImageFont `
  --hidden-import PIL.GifImagePlugin `
  --hidden-import PIL.PngImagePlugin `
  --collect-all webview `
  --add-data "$(Join-Path $root 'index.html');." `
  --add-data "$(Join-Path $root 'mobile.html');." `
  --add-data "$(Join-Path $root 'abaqus_cloud_export.py');." `
  --add-data "$(Join-Path $desktop 'app.ico');." `
  --distpath $DistDir `
  --workpath $work `
  --specpath $spec `
  (Join-Path $desktop 'desktop_app.py')
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }

$exe = Join-Path $DistDir "$AppName.exe"
if (-not (Test-Path -LiteralPath $exe)) { throw "$AppName.exe was not produced" }
$item = Get-Item -LiteralPath $exe
Write-Output ("BUILT={0} SIZE_MB={1:N1}" -f $item.FullName, ($item.Length / 1MB))