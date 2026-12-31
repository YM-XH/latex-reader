param(
    [ValidateSet("Antigravity", "Standalone")]
    [string]$Mode = "Antigravity",
    [string]$InstallDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\latex-reader"),
    [string]$VenvDir = (Join-Path $env:USERPROFILE ".local\share\latex-reader\.venv"),
    [string]$PythonExe = "",
    [switch]$ForceReinstall
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$DataRoot = Split-Path -Parent $VenvDir
$PortableVenvSrc = Join-Path $RepoRoot "portable\venv"
$PortableUvExe = Join-Path $DataRoot "bin\uv.exe"
$ManagedPyDir = Join-Path $DataRoot "python"
$ReqFile = Join-Path $RepoRoot "requirements.txt"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

$ProbeCode = "import sys, mcp, pymupdf, httpx; from mcp.types import ToolAnnotations; from importlib.metadata import version; v = tuple(map(int, version('mcp').split('.')[:2])); assert sys.version_info >= (3, 10) and (1, 30) <= v < (2, 0)"

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Content, $Utf8NoBom)
}

function Copy-TreeInPlace([string]$SourceDir, [string]$DestDir) {
    if (-not (Test-Path -LiteralPath $DestDir)) {
        New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
    }
    foreach ($entry in Get-ChildItem -LiteralPath $SourceDir -Force) {
        if ($entry.Name -eq "__pycache__") { continue }
        $target = Join-Path $DestDir $entry.Name
        if ($entry.PSIsContainer) {
            Copy-TreeInPlace $entry.FullName $target
        } else {
            try {
                Copy-Item -LiteralPath $entry.FullName -Destination $target -Force
            } catch [System.IO.IOException] {
                if (Test-Path -LiteralPath $target) {
                    Write-Warning "Skipped in-use file (close running reader if upgrading runtime): $target"
                } else {
                    throw
                }
            }
        }
    }
}

function Test-PythonVersionOk([string]$PyPath) {
    if (-not $PyPath -or -not (Test-Path -LiteralPath $PyPath)) { return $false }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $PyPath -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" *> $null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Test-VenvReady([string]$PyPath) {
    if (-not $PyPath -or -not (Test-Path -LiteralPath $PyPath)) { return $false }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $PyPath -X utf8 -c $ProbeCode *> $null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Find-SystemPython {
    if ($PythonExe) {
        if (Test-PythonVersionOk $PythonExe) { return $PythonExe }
        throw "Provided -PythonExe is missing or older than Python 3.10: $PythonExe"
    }
    if ($env:LATEX_READER_SKIP_SYSTEM_PYTHON -eq "1") { return $null }
    foreach ($cmd in @("python", "python3")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and (Test-PythonVersionOk $found.Source)) { return $found.Source }
    }
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $resolved = & py -3 -c "import sys; print(sys.executable)" 2>$null
        $ok = ($LASTEXITCODE -eq 0 -and $resolved)
        $ErrorActionPreference = $prevEap
        if ($ok -and (Test-PythonVersionOk $resolved.Trim())) { return $resolved.Trim() }
    }
    return $null
}

function Ensure-PortableUv {
    $existing = Get-Command uv -ErrorAction SilentlyContinue
    if ($existing) { return $existing.Source }
    if (Test-Path -LiteralPath $PortableUvExe) { return $PortableUvExe }

    $arch = if ($env:PROCESSOR_ARCHITECTURE -match "ARM64") { "aarch64" } else { "x86_64" }
    $uvUrl = if ($env:LATEX_READER_UV_URL) {
        $env:LATEX_READER_UV_URL
    } else {
        "https://github.com/astral-sh/uv/releases/latest/download/uv-$arch-pc-windows-msvc.zip"
    }

    Write-Host "    Python 3.10+ not found; downloading portable uv runtime (no system install required)..."
    Write-Host "    Source: $uvUrl"
    $binDir = Split-Path -Parent $PortableUvExe
    New-Item -ItemType Directory -Force -Path $binDir | Out-Null

    $tmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("lr-uv-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $zipPath = Join-Path $tmpDir "uv.zip"
        Invoke-WebRequest -Uri $uvUrl -OutFile $zipPath -UseBasicParsing
        Expand-Archive -Path $zipPath -DestinationPath $tmpDir -Force
        $uvFound = Get-ChildItem -Path $tmpDir -Filter "uv.exe" -Recurse | Select-Object -First 1
        if (-not $uvFound) { throw "Downloaded archive did not contain uv.exe" }
        Copy-Item -LiteralPath $uvFound.FullName -Destination $PortableUvExe -Force
        return $PortableUvExe
    } finally {
        Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
    }
}

Write-Host "[1/3] Setting up Python runtime at $VenvDir ..."
if (-not $ForceReinstall -and (Test-VenvReady $VenvPython)) {
    Write-Host "    Existing environment already satisfies all dependencies."
} elseif (Test-Path -LiteralPath (Join-Path $PortableVenvSrc "Scripts\python.exe")) {
    Write-Host "    Bundled offline portable Python runtime detected; installing without network..."
    Copy-TreeInPlace $PortableVenvSrc $VenvDir
    if (-not (Test-VenvReady $VenvPython)) {
        throw "Bundled portable Python runtime failed verification at $VenvPython"
    }
} else {
    $sysPy = Find-SystemPython
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    $uvExe = if ($uvCmd) { $uvCmd.Source } elseif (Test-Path -LiteralPath $PortableUvExe) { $PortableUvExe } else { $null }

    if (-not $uvExe -and -not $sysPy) {
        $uvExe = Ensure-PortableUv
    }

    if ($uvExe) {
        $prevInstallDir = $env:UV_PYTHON_INSTALL_DIR
        $env:UV_PYTHON_INSTALL_DIR = $ManagedPyDir
        try {
            if (-not (Test-PythonVersionOk $VenvPython)) {
                if ($sysPy) {
                    & $uvExe venv $VenvDir --python $sysPy --allow-existing
                } else {
                    Write-Host "    Downloading standalone Python 3.12 via portable uv..."
                    & $uvExe venv $VenvDir --python 3.12 --managed-python --allow-existing
                }
                if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
            }
            & $uvExe pip install --python $VenvPython -r $ReqFile
            if ($LASTEXITCODE -ne 0) { throw "uv pip install failed" }
        } finally {
            if ($null -eq $prevInstallDir) {
                Remove-Item Env:UV_PYTHON_INSTALL_DIR -ErrorAction SilentlyContinue
            } else {
                $env:UV_PYTHON_INSTALL_DIR = $prevInstallDir
            }
        }
    } else {
        if (-not (Test-PythonVersionOk $VenvPython)) {
            & $sysPy -m venv $VenvDir
            if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
        }
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & $VenvPython -m pip --version *> $null
        $hasPip = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = $prevEap
        if (-not $hasPip) {
            & $VenvPython -m ensurepip --upgrade
            if ($LASTEXITCODE -ne 0) { throw "Unable to initialize pip" }
        }
        & $VenvPython -m pip install -r $ReqFile
        if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    }

    if (-not (Test-VenvReady $VenvPython)) {
        throw "Python runtime verification failed after installation: $VenvPython"
    }
}

if ($Mode -eq "Standalone") {
    Write-Host "[2/3] Standalone mode selected (skipping Antigravity plugin installation)."
    Write-Host "[3/3] Done! Launch the reader alongside Codex or any editor with:"
    Write-Host "      & `"$VenvPython`" -X utf8 `"$RepoRoot\codex\start_reader.py`" --tex `"path\to\main.tex`""
    exit 0
}

Write-Host "[2/3] Installing Antigravity plugin files to $InstallDir ..."
$normSrc = [System.IO.Path]::GetFullPath($RepoRoot).TrimEnd('\').ToLowerInvariant()
$normDst = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\').ToLowerInvariant()

if ($normSrc -ne $normDst) {
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    foreach ($rel in @("plugin.json", "mcp_config.json", "hooks.json", "assets", "rules", "hooks", "server", "sidecars", "ui")) {
        $srcPath = Join-Path $RepoRoot $rel
        $dstPath = Join-Path $InstallDir $rel
        if (Test-Path $srcPath) {
            if (Test-Path $srcPath -PathType Container) {
                Copy-TreeInPlace $srcPath $dstPath
            } else {
                Copy-Item -LiteralPath $srcPath -Destination $dstPath -Force
            }
        }
    }
}

Write-Host "[3/3] Binding virtual environment Python path in plugin manifests ..."
$escapedPy = $VenvPython.Replace('\', '\\')

$mcpJson = @"
{
  "mcpServers": {
    "reader": {
      "command": "$escapedPy",
      "args": [
        "-X",
        "utf8",
        "`${PLUGIN_ROOT}/server/mcp_server.py"
      ]
    }
  }
}
"@
Write-Utf8NoBom (Join-Path $InstallDir "mcp_config.json") ($mcpJson + "`n")

$hooksJson = @"
{
  "latex-reader": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "$escapedPy -X utf8 hooks/track_tex.py",
        "timeout": 5
      }
    ],
    "PreToolUse": [
      {
        "matcher": "run_command",
        "hooks": [
          {
            "type": "command",
            "command": "$escapedPy -X utf8 hooks/track_tex.py",
            "timeout": 5
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file|run_command",
        "hooks": [
          {
            "type": "command",
            "command": "$escapedPy -X utf8 hooks/track_tex.py",
            "timeout": 5
          }
        ]
      }
    ],
    "PostInvocation": [
      {
        "type": "command",
        "command": "$escapedPy -X utf8 hooks/track_tex.py",
        "timeout": 5
      }
    ]
  }
}
"@
Write-Utf8NoBom (Join-Path $InstallDir "hooks.json") ($hooksJson + "`n")

$sidecarJson = @"
{
  "command": "$escapedPy",
  "args": [
    "-X",
    "utf8",
    "sidecar_server.py"
  ],
  "restart_policy": "always",
  "display_name": "LaTeX Reader",
  "description": "Vector KaTeX LaTeX reader and line-anchored review comment panel.",
  "has_web_ui": true,
  "ui_config": {
    "display_name": "LaTeX Reader",
    "views": [
      {
        "path": "/ui.html",
        "entrypoint": "SIDECAR_UI_ENTRYPOINT_AUX_PANE",
        "title": "LaTeX Reader"
      }
    ]
  }
}
"@
Write-Utf8NoBom (Join-Path $InstallDir "sidecars\viewer\sidecar.json") ($sidecarJson + "`n")

Write-Host ""
Write-Host "Installation complete!"
Write-Host "  Plugin dir : $InstallDir"
Write-Host "  Venv Python: $VenvPython"
Write-Host "  Next step  : Upgrades hot-restart automatically in ~1-4s; restart Antigravity only on first install."
