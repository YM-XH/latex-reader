param(
    [ValidateSet("Antigravity", "Standalone")]
    [string]$Mode = "Antigravity",
    [string]$InstallDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\latex-reader"),
    [string]$VenvDir = (Join-Path $env:USERPROFILE ".local\share\latex-reader\.venv"),
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Content, $Utf8NoBom)
}

function Find-Python {
    if ($PythonExe -and (Test-Path $PythonExe)) { return $PythonExe }
    foreach ($cmd in @("python", "python3")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found) { return $found.Source }
    }
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        $resolved = & py -3 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $resolved) { return $resolved.Trim() }
    }
    throw "Python 3.10+ not found in PATH. Please install Python 3.10+ or pass -PythonExe."
}

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $RepoRoot "requirements.txt"

Write-Host "[1/3] Setting up virtual environment at $VenvDir ..."
$uv = Get-Command uv -ErrorAction SilentlyContinue
if ($uv) {
    & $uv.Source venv $VenvDir --allow-existing
    if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
    & $uv.Source pip install --python $VenvPython -r $ReqFile
    if ($LASTEXITCODE -ne 0) { throw "uv pip install failed" }
} else {
    $sysPy = Find-Python
    if (-not (Test-Path $VenvPython)) {
        & $sysPy -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
    }
    & $VenvPython -m pip --version
    if ($LASTEXITCODE -ne 0) {
        & $VenvPython -m ensurepip --upgrade
        if ($LASTEXITCODE -ne 0) { throw "Unable to initialize pip" }
    }
    & $VenvPython -m pip install -r $ReqFile
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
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
    foreach ($rel in @("plugin.json", "mcp_config.json", "hooks.json", "rules", "hooks", "server", "sidecars", "ui")) {
        $srcPath = Join-Path $RepoRoot $rel
        $dstPath = Join-Path $InstallDir $rel
        if (Test-Path $srcPath) {
            if (Test-Path $dstPath) { Remove-Item -Recurse -Force $dstPath }
            Copy-Item -Recurse -Force $srcPath $dstPath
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
    "PostToolUse": [
      {
        "matcher": "edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file",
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
  "restart_policy": "on-failure",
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
Write-Host "  Next step  : Restart Antigravity (or reload plugins) and open the LaTeX Reader side panel."
