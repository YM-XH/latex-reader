param(
    [string]$Version = "",
    [string]$PythonVersion = "3.12.9",
    [ValidateSet("amd64", "arm64")]
    [string]$Arch = "amd64",
    [string]$OutDir = "",
    [switch]$RunTests
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

if (-not $Version) {
    foreach ($rel in @("plugin.json", "desktop\plugin\.codex-plugin\plugin.json")) {
        $metaPath = Join-Path $RepoRoot $rel
        if (Test-Path -LiteralPath $metaPath) {
            $pluginMeta = Get-Content -LiteralPath $metaPath -Encoding UTF8 -Raw | ConvertFrom-Json
            if ($pluginMeta.version) {
                $Version = "v" + $pluginMeta.version
                break
            }
        }
    }
    if (-not $Version) { throw "Unable to determine version from plugin.json" }
}
if (-not $OutDir) {
    $OutDir = Join-Path $RepoRoot "dist"
}

$archLabel = if ($Arch -eq "arm64") { "win-arm64" } else { "win-x64" }
$uvPlatform = if ($Arch -eq "arm64") { "aarch64-pc-windows-msvc" } else { "x86_64-pc-windows-msvc" }
$pyParts = $PythonVersion.Split('.')
$pyMajorMinor = "$($pyParts[0]).$($pyParts[1])"
$pyTag = "$($pyParts[0])$($pyParts[1])"

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Content, $Utf8NoBom)
}

function Ensure-Uv {
    $existing = Get-Command uv -ErrorAction SilentlyContinue
    if ($existing) { return $existing.Source }
    $cached = Join-Path $env:USERPROFILE ".local\share\latex-reader\bin\uv.exe"
    if (Test-Path -LiteralPath $cached) { return $cached }

    $uvArch = if ($env:PROCESSOR_ARCHITECTURE -match "ARM64") { "aarch64" } else { "x86_64" }
    $url = if ($env:LATEX_READER_UV_URL) {
        $env:LATEX_READER_UV_URL
    } else {
        "https://github.com/astral-sh/uv/releases/latest/download/uv-$uvArch-pc-windows-msvc.zip"
    }
    Write-Host "Downloading portable uv from $url ..."
    $binDir = Split-Path -Parent $cached
    New-Item -ItemType Directory -Force -Path $binDir | Out-Null
    $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("lr-build-uv-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $z = Join-Path $tmp "uv.zip"
        Invoke-WebRequest -Uri $url -OutFile $z -UseBasicParsing
        Expand-Archive -Path $z -DestinationPath $tmp -Force
        $exe = Get-ChildItem -Path $tmp -Filter "uv.exe" -Recurse | Select-Object -First 1
        if (-not $exe) { throw "uv.exe not found inside archive" }
        Copy-Item -LiteralPath $exe.FullName -Destination $cached -Force
        return $cached
    } finally {
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    }
}

$uvExe = Ensure-Uv
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$bundleName = "latex-reader-$Version-$archLabel-portable"
$stageRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("lr-stage-" + [System.Guid]::NewGuid().ToString("N"))
$stageDir = Join-Path $stageRoot $bundleName
$portableVenv = Join-Path $stageDir "portable\venv"
$scriptsDir = Join-Path $portableVenv "Scripts"
$sitePackagesDir = Join-Path $portableVenv "Lib\site-packages"
$zipOut = Join-Path $OutDir "$bundleName.zip"

New-Item -ItemType Directory -Force -Path $scriptsDir, $sitePackagesDir | Out-Null

try {
    Write-Host "[1/5] Staging repository source files..."
    $includeItems = @(
        ".agents",
        "Approve-Reader.cmd",
        "LICENSE",
        "Open-Reader.cmd",
        "README.md",
        "Register-ChatGPT.cmd",
        "Update-Reader.cmd",
        "assets",
        "codex",
        "desktop",
        "docs",
        "hooks",
        "hooks.json",
        "install.ps1",
        "install.sh",
        "mcp_config.json",
        "plugin.json",
        "requirements.txt",
        "rules",
        "scripts",
        "server",
        "sidecars",
        "ui"
    )
    foreach ($item in $includeItems) {
        $src = Join-Path $RepoRoot $item
        $dst = Join-Path $stageDir $item
        if (Test-Path -LiteralPath $src) {
            Copy-Item -Recurse -Force -LiteralPath $src -Destination $dst
        }
    }
    # Never ship machine-local generated files or caches inside a portable release
    foreach ($strip in @(
        "desktop\plugin\.mcp.json",
        ".desktop-data",
        ".build_cache"
    )) {
        $p = Join-Path $stageDir $strip
        if (Test-Path -LiteralPath $p) { Remove-Item -Recurse -Force -LiteralPath $p }
    }
    Get-ChildItem -Path $stageDir -Filter "__pycache__" -Directory -Recurse -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host "[2/5] Downloading official Python $PythonVersion embeddable ($Arch)..."
    $embedUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-$Arch.zip"
    $embedZip = Join-Path $stageRoot "python-embed.zip"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $embedUrl -OutFile $embedZip -UseBasicParsing
    Expand-Archive -Path $embedZip -DestinationPath $scriptsDir -Force

    # Remove ._pth so embeddable Python keeps standard sys.path[0] (script dir) and runs `site`.
    # sitecustomize.py then registers ..\Lib\site-packages (including .pth files such as pywin32.pth).
    $pthFile = Join-Path $scriptsDir "python$pyTag._pth"
    if (Test-Path -LiteralPath $pthFile) {
        Remove-Item -Force -LiteralPath $pthFile
    }

    $siteCustomize = @'
import os
import site

_sp = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "Lib", "site-packages"))
if os.path.isdir(_sp):
    site.addsitedir(_sp)
'@
    Write-Utf8NoBom (Join-Path $scriptsDir "sitecustomize.py") ($siteCustomize.TrimStart() + "`n")

    Write-Host "[3/5] Installing Python $pyMajorMinor ($uvPlatform) dependencies into portable runtime..."
    $reqFile = Join-Path $stageDir "requirements.txt"
    & $uvExe pip install `
        --python-version $pyMajorMinor `
        --python-platform $uvPlatform `
        --target $sitePackagesDir `
        --no-compile `
        -r $reqFile
    if ($LASTEXITCODE -ne 0) { throw "uv pip install --target failed" }

    # Strip cached bytecode to keep the zip clean and compact
    Get-ChildItem -Path $portableVenv -Filter "__pycache__" -Directory -Recurse -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host "[4/5] Verifying bundled portable Python runtime..."
    $bundledPy = Join-Path $scriptsDir "python.exe"
    $probe = "import sys, sqlite3, ssl, unittest.mock, mcp, pymupdf, httpx; from mcp.types import ToolAnnotations; from importlib.metadata import version; print('PORTABLE_PY_OK', sys.version.split()[0], 'mcp=' + version('mcp'), 'pymupdf=' + version('pymupdf'))"
    & $bundledPy -X utf8 -c $probe
    if ($LASTEXITCODE -ne 0) { throw "Portable Python probe failed" }

    if ($RunTests) {
        Write-Host "    Verifying offline install & desktop regression suite in isolated zero-Python HOME..."
        $testHome = Join-Path $stageRoot "isolated-home"
        New-Item -ItemType Directory -Force -Path $testHome | Out-Null
        $homeRoot = [System.IO.Path]::GetPathRoot($testHome).TrimEnd('\')
        $homeRel = $testHome.Substring($homeRoot.Length)
        $prevUserProfile = $env:USERPROFILE
        $prevHomeDrive = $env:HOMEDRIVE
        $prevHomePath = $env:HOMEPATH
        $prevPath = $env:PATH
        $env:USERPROFILE = $testHome
        $env:HOMEDRIVE = $homeRoot
        $env:HOMEPATH = $homeRel
        # Strip host Python/uv from PATH to prove zero-Python offline install works
        $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\WindowsPowerShell\v1.0"
        try {
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $stageDir "install.ps1") -Mode Standalone
            if ($LASTEXITCODE -ne 0) { throw "Offline portable install.ps1 failed" }

            $installedPy = Join-Path $testHome ".local\share\latex-reader\.venv\Scripts\python.exe"
            if (-not (Test-Path -LiteralPath $installedPy)) { throw "Installed portable python missing: $installedPy" }

            Push-Location $stageDir
            try {
                & $installedPy -X utf8 "desktop\test_reader.py"
                if ($LASTEXITCODE -ne 0) { throw "desktop/test_reader.py failed under portable Python" }
                & $installedPy -X utf8 "desktop\test_review.py"
                if ($LASTEXITCODE -ne 0) { throw "desktop/test_review.py failed under portable Python" }
            } finally {
                Pop-Location
            }
        } finally {
            $env:USERPROFILE = $prevUserProfile
            $env:HOMEDRIVE = $prevHomeDrive
            $env:HOMEPATH = $prevHomePath
            $env:PATH = $prevPath
        }
    }

    Write-Host "[5/5] Creating archive $zipOut ..."
    if (Test-Path -LiteralPath $zipOut) { Remove-Item -Force -LiteralPath $zipOut }
    Compress-Archive -Path $stageDir -DestinationPath $zipOut -CompressionLevel Optimal

    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $zipOut).Hash.ToLowerInvariant()
    $sizeMb = [math]::Round((Get-Item -LiteralPath $zipOut).Length / 1MB, 2)
    $shaFile = Join-Path $OutDir "$bundleName.zip.sha256"
    Write-Utf8NoBom $shaFile ("$hash  $bundleName.zip`n")

    Write-Host ""
    Write-Host "PORTABLE_BUILD_OK"
    Write-Host "  Archive: $zipOut ($sizeMb MB)"
    Write-Host "  SHA256 : $hash"
} finally {
    Remove-Item -Recurse -Force $stageRoot -ErrorAction SilentlyContinue
}
