$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$cli = $null
foreach ($app in (Get-Process -Name ChatGPT,Codex -ErrorAction SilentlyContinue)) {
    if (!$app.Path) { continue }
    $candidate = Join-Path (Split-Path $app.Path) 'resources\codex.exe'
    if (Test-Path -LiteralPath $candidate) { $cli = $candidate; break }
}
if (!$cli) { $cli = (Get-Command codex.exe -ErrorAction SilentlyContinue).Source }
if (!$cli) { throw 'Start ChatGPT / Codex Desktop first, or install the Codex CLI.' }
$python = Join-Path $HOME '.local\share\latex-reader\.venv\Scripts\python.exe'
$reader = Join-Path $PSScriptRoot 'reader.py'
if (!(Test-Path -LiteralPath $reader)) { throw 'Keep the entire extracted repository together.' }
$probe = "import sys, mcp, pymupdf; from mcp.types import ToolAnnotations; from importlib.metadata import version; assert sys.version_info >= (3,10) and (1, 30) <= tuple(map(int,version('mcp').split('.')[:2])) < (2, 0)"
$ready = Test-Path -LiteralPath $python
if ($ready) { & $python -X utf8 -c $probe; $ready = ($LASTEXITCODE -eq 0) }
if (!$ready) {
    & powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File (Join-Path $root 'install.ps1') -Mode Standalone
    if ($LASTEXITCODE) { throw 'Reader environment setup failed.' }
    & $python -X utf8 -c $probe
    if ($LASTEXITCODE) { throw 'Check Python 3.10+ and the Reader dependencies.' }
}
# The marketplace copies the plugin. Bind the actual checkout before copying.
$cfg = @{mcpServers=@{latex_reader=@{
    command=$python
    args=@('-X','utf8',$reader,'--mcp')
    startup_timeout_sec=30
}}} | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'plugin\.mcp.json'),$cfg,[Text.UTF8Encoding]::new($false))
& $cli plugin marketplace add $root --json
if ($LASTEXITCODE) { throw 'Unable to register the local marketplace' }
& $cli plugin add 'latex-reader@latex-reader-local' --json
if ($LASTEXITCODE) { throw 'Unable to install the plugin' }
$homeDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$version = (Get-Content -LiteralPath "$PSScriptRoot\plugin\.codex-plugin\plugin.json" -Encoding UTF8 -Raw | ConvertFrom-Json).version
$installed = Join-Path $homeDir "plugins\cache\latex-reader-local\latex-reader\$version"
foreach ($file in @('hooks\hooks.json','hooks\review.py','review.html','.mcp.json','.codex-plugin\plugin.json','skills\latex-edit-review\SKILL.md')) {
    $src = [IO.File]::ReadAllBytes((Join-Path "$PSScriptRoot\plugin" $file))
    $dst = [IO.File]::ReadAllBytes((Join-Path $installed $file))
    if (![Linq.Enumerable]::SequenceEqual($src,$dst)) { throw "Installed plugin file differs: $file" }
}
Write-Host "LaTeX Reader $version installed and verified. Restart ChatGPT."
Write-Host 'Open Settings > Hooks and review the LaTeX Reader PreToolUse and PostToolUse hooks.'
