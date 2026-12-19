<#
.SYNOPSIS
  Build the portable DiskLens distribution (windowed GUI + CLI) with PyInstaller.

.DESCRIPTION
  Produces:
    dist\DiskLens\DiskLens.exe        windowed desktop GUI
    dist\DiskLens\disklens-cli.exe    console CLI (same runtime folder)
    dist\DiskLens-v<version>-win-x64.zip

  Prerequisites: the project venv with PyInstaller and PySide6-Essentials, and
  vendor\czkawka\czkawka_cli.exe (downloaded by scripts\fetch_engines.py).

.EXAMPLE
  pwsh -File scripts\build.ps1
  pwsh -File scripts\build.ps1 -SkipZip
#>
[CmdletBinding()]
param(
    [switch]$SkipZip,
    [switch]$NoClean
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) { $Python = 'python' }

# --- version -----------------------------------------------------------------
$Version = & $Python -c "import disklens; print(disklens.__version__)"
if ($LASTEXITCODE -ne 0) { throw 'cannot import disklens (is the project installed in the venv?)' }
$Version = ($Version | Select-Object -First 1).Trim()
Write-Host "== DiskLens $Version build =="

# --- vendored engine ---------------------------------------------------------
$Czk = Join-Path $Root 'vendor\czkawka\czkawka_cli.exe'
if (-not (Test-Path $Czk)) {
    Write-Host '-- vendor engine missing, fetching ...'
    & $Python (Join-Path $Root 'scripts\fetch_engines.py')
    if ($LASTEXITCODE -ne 0) { throw 'fetch_engines.py failed' }
}
if (-not (Test-Path $Czk)) { throw "missing $Czk" }

# --- pyinstaller -------------------------------------------------------------
$PyInstallerArgs = @('-m', 'PyInstaller', '--noconfirm', '--distpath', (Join-Path $Root 'dist'), '--workpath', (Join-Path $Root 'build'))
if (-not $NoClean) { $PyInstallerArgs += '--clean' }
$PyInstallerArgs += (Join-Path $Root 'packaging\disklens.spec')
& $Python @PyInstallerArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }

$Out = Join-Path $Root 'dist\DiskLens'
foreach ($f in @('DiskLens.exe', 'disklens-cli.exe')) {
    if (-not (Test-Path (Join-Path $Out $f))) { throw "build output missing $f" }
}
if (-not (Test-Path (Join-Path $Out '_internal\vendor\czkawka\czkawka_cli.exe'))) {
    throw 'build output missing bundled czkawka_cli.exe'
}
$RuleCount = @(Get-ChildItem (Join-Path $Out '_internal\disklens\kb\rules') -Filter '*.json' -ErrorAction SilentlyContinue).Count
if ($RuleCount -lt 20) { throw "expected >= 20 bundled rules, found $RuleCount" }

# --- user-facing docs next to the binaries -----------------------------------
foreach ($doc in @('README.md', 'LICENSE', 'THIRD-PARTY.md', 'CHANGELOG.md')) {
    $src = Join-Path $Root $doc
    if (Test-Path $src) { Copy-Item -Force $src (Join-Path $Out $doc) }
}
# Ship the docs folder too so README links inside the portable folder resolve.
$DocsSrc = Join-Path $Root 'docs'
if (Test-Path $DocsSrc) {
    $DocsOut = Join-Path $Out 'docs'
    if (Test-Path $DocsOut) { Remove-Item -LiteralPath $DocsOut -Recurse -Force }
    Copy-Item -Path $DocsSrc -Destination $DocsOut -Recurse
}

# --- zip ---------------------------------------------------------------------
$Zip = Join-Path $Root "dist\DiskLens-v$Version-win-x64.zip"
if (-not $SkipZip) {
    if (Test-Path $Zip) { Remove-Item -Force $Zip }
    Compress-Archive -Path $Out -DestinationPath $Zip -CompressionLevel Optimal
}

# --- report ------------------------------------------------------------------
function Get-DirMB([string]$p) {
    $b = (Get-ChildItem -LiteralPath $p -Recurse -Force -File | Measure-Object -Property Length -Sum).Sum
    return [math]::Round($b / 1MB, 1)
}
Write-Host ("== built: {0}" -f $Out)
Write-Host ("   folder : {0} MB   files: {1}" -f (Get-DirMB $Out), @(Get-ChildItem -LiteralPath $Out -Recurse -Force -File).Count)
Write-Host ("   exe    : DiskLens.exe {0:N1} MB / disklens-cli.exe {1:N1} MB" -f ((Get-Item (Join-Path $Out 'DiskLens.exe')).Length / 1MB), ((Get-Item (Join-Path $Out 'disklens-cli.exe')).Length / 1MB))
if (Test-Path $Zip) { Write-Host ("   zip    : {0} ({1:N1} MB)" -f $Zip, ((Get-Item $Zip).Length / 1MB)) }
