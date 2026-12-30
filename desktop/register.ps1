param(
    [switch]$NoAutoStart
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$cli = $null
foreach ($app in (Get-Process -Name ChatGPT,Codex -ErrorAction SilentlyContinue)) {
    if (!$app.Path) { continue }
    $candidate = Join-Path (Split-Path $app.Path) 'resources\codex.exe'
    if (Test-Path -LiteralPath $candidate) { $cli = $candidate; break }
}
if (!$cli) { $cli = (Get-Command codex.exe -ErrorAction SilentlyContinue).Source }
if (!$cli) {
    $winApps = Join-Path $env:ProgramFiles 'WindowsApps'
    if (Test-Path -LiteralPath $winApps) {
        $pkg = Get-ChildItem -LiteralPath $winApps -Directory -Filter 'OpenAI.Codex_*' -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | Select-Object -First 1
        if ($pkg) {
            $candidate = Join-Path $pkg.FullName 'app\resources\codex.exe'
            if (Test-Path -LiteralPath $candidate) { $cli = $candidate }
        }
    }
}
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
function Invoke-Codex([string[]]$CliArgs) {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $cli @CliArgs 2>&1
        $rc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    $text = ($output | ForEach-Object { $_.ToString() }) -join "`n"
    return [pscustomobject]@{ ExitCode = $rc; Output = $text }
}

$mktName = 'latex-reader-local'
$addRes = Invoke-Codex @('plugin', 'marketplace', 'add', $root, '--json')
if ($addRes.ExitCode -ne 0) {
    if ($addRes.Output -match 'different source|already added|already exists|already configured') {
        Write-Host "Replacing existing '$mktName' marketplace registration with $root ..."
        $rmRes = Invoke-Codex @('plugin', 'marketplace', 'remove', $mktName, '--json')
        if ($rmRes.ExitCode -ne 0) {
            if ($rmRes.Output) { Write-Host $rmRes.Output }
            throw "Unable to remove existing marketplace '$mktName'"
        }
        $addRes = Invoke-Codex @('plugin', 'marketplace', 'add', $root, '--json')
    }
    if ($addRes.ExitCode -ne 0) {
        if ($addRes.Output) { Write-Host $addRes.Output }
        throw 'Unable to register the local marketplace'
    }
}
$installRes = Invoke-Codex @('plugin', 'add', 'latex-reader@latex-reader-local', '--json')
if ($installRes.ExitCode -ne 0) {
    if ($installRes.Output) { Write-Host $installRes.Output }
    throw 'Unable to install the plugin'
}
$homeDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$version = (Get-Content -LiteralPath "$PSScriptRoot\plugin\.codex-plugin\plugin.json" -Encoding UTF8 -Raw | ConvertFrom-Json).version
$installed = Join-Path $homeDir "plugins\cache\latex-reader-local\latex-reader\$version"
foreach ($file in @('hooks\hooks.json','hooks\review.py','review.html','.mcp.json','.codex-plugin\plugin.json','skills\latex-edit-review\SKILL.md')) {
    $src = [IO.File]::ReadAllBytes((Join-Path "$PSScriptRoot\plugin" $file))
    $dst = [IO.File]::ReadAllBytes((Join-Path $installed $file))
    if (![Linq.Enumerable]::SequenceEqual($src,$dst)) { throw "Installed plugin file differs: $file" }
}
$isIsolatedTest = [bool]$env:CODEX_HOME
if (-not $isIsolatedTest) {
    # Stop any stale desktop\reader.py --no-browser processes from previous versions/checkouts
    try {
        $stale = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -match 'desktop[\\/]reader\.py' -and $_.CommandLine -match '--no-browser' }
        foreach ($p in $stale) {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
        if ($stale) { Start-Sleep -Milliseconds 350 }
    } catch {}

    # Launch the persistent background HTTP viewer outside ChatGPT's Job Object so closing/reopening ChatGPT never breaks 127.0.0.1:18765
    $pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
    $launcherExe = if (Test-Path -LiteralPath $pythonw) { $pythonw } else { $python }
    $launcherArgs = "-X utf8 `"$reader`" --no-browser"
    Start-Process -FilePath $launcherExe -ArgumentList $launcherArgs -WorkingDirectory $root -WindowStyle Hidden | Out-Null

    # Optional Windows login auto-start shortcut (pure native .lnk -> pythonw.exe, zero console window)
    if (-not $NoAutoStart) {
        try {
            $startupDir = [Environment]::GetFolderPath('Startup')
            if ($startupDir -and (Test-Path -LiteralPath $startupDir)) {
                $lnkPath = Join-Path $startupDir 'LaTeX Reader Desktop.lnk'
                $wsh = New-Object -ComObject WScript.Shell
                $sc = $wsh.CreateShortcut($lnkPath)
                $sc.TargetPath = $launcherExe
                $sc.Arguments = $launcherArgs
                $sc.WorkingDirectory = $root
                $sc.WindowStyle = 7
                $sc.Description = 'LaTeX Reader local desktop HTTP viewer (127.0.0.1:18765)'
                $sc.Save()
            }
        } catch {}
    }

    # Verify 127.0.0.1:18765 responds cleanly
    $readyUrl = 'http://127.0.0.1:18765/health'
    $ok = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $resp = Invoke-RestMethod -Uri $readyUrl -TimeoutSec 1
            if ($resp.ok -and $resp.version -eq $version) { $ok = $true; break }
        } catch {}
        Start-Sleep -Milliseconds 150
    }
    if ($ok) {
        Write-Host "Local desktop viewer running at http://127.0.0.1:18765/ui.html (v$version)."
    } else {
        Write-Host 'Warning: local viewer did not respond on 127.0.0.1:18765 within 4.5s; check ~/.local/share/latex-reader/panel-errors.log.'
    }
}
Write-Host "LaTeX Reader $version installed and verified. Restart ChatGPT."
Write-Host 'Open Settings > Hooks and review the LaTeX Reader SessionStart, PreToolUse, and PostToolUse hooks.'
