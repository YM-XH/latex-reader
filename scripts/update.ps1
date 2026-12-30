param(
    [ValidateSet("Auto", "All", "Antigravity", "Codex", "Standalone")]
    [string]$Target = "Auto",
    [string]$Tag = "",
    [string]$Branch = "main",
    [string]$RepoSlug = "YM-XH/latex-reader",
    [switch]$SkipPull,
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
[void]$NoPause
$RepoRoot = Split-Path -Parent $PSScriptRoot
$AgPluginDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\latex-reader"
$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }

function Get-LocalVersion {
    foreach ($rel in @("plugin.json", "desktop\plugin\.codex-plugin\plugin.json")) {
        $metaPath = Join-Path $RepoRoot $rel
        if (Test-Path -LiteralPath $metaPath) {
            try {
                $ver = (Get-Content -LiteralPath $metaPath -Encoding UTF8 -Raw | ConvertFrom-Json).version
                if ($ver) { return [string]$ver }
            } catch {}
        }
    }
    return "unknown"
}

function Copy-TreeInPlace([string]$SourceDir, [string]$DestDir) {
    if (-not (Test-Path -LiteralPath $DestDir)) {
        New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
    }
    foreach ($entry in Get-ChildItem -LiteralPath $SourceDir -Force) {
        if ($entry.Name -eq "__pycache__") { continue }
        $targetPath = Join-Path $DestDir $entry.Name
        if ($entry.PSIsContainer) {
            Copy-TreeInPlace $entry.FullName $targetPath
        } else {
            Copy-Item -LiteralPath $entry.FullName -Destination $targetPath -Force
        }
    }
}

function Resolve-LatestReleaseTag([string]$Slug) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    # Follow /releases/latest redirect first (avoids unauthenticated api.github.com 60/hr rate limit)
    try {
        $req = [System.Net.HttpWebRequest]::Create("https://github.com/$Slug/releases/latest")
        $req.UserAgent = "latex-reader-updater"
        $req.AllowAutoRedirect = $true
        $req.Timeout = 12000
        $resp = $req.GetResponse()
        try {
            $finalUrl = $resp.ResponseUri.AbsoluteUri
            if ($finalUrl -match '/releases/tag/([^/?#]+)$') {
                return $Matches[1]
            }
        } finally {
            $resp.Close()
        }
    } catch {}

    # Fallback to GitHub API
    try {
        $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$Slug/releases/latest" `
            -Headers @{ "User-Agent" = "latex-reader-updater" } -TimeoutSec 12
        if ($rel.tag_name) { return [string]$rel.tag_name }
    } catch {}
    return ""
}

function Update-SourceViaGit {
    $git = Get-Command git -ErrorAction SilentlyContinue
    if (-not $git) { throw "git not found in PATH while updating a Git checkout." }

    Push-Location $RepoRoot
    try {
        $dirty = @(& $git.Source status --porcelain | Where-Object {
            $_ -and ($_ -notmatch '^\?\?\s+desktop/plugin/\.mcp\.json$')
        })
        if ($dirty.Count -gt 0) {
            Write-Host "Uncommitted local changes detected in ${RepoRoot}:" -ForegroundColor Yellow
            $dirty | ForEach-Object { Write-Host "  $_" }
            throw "Refusing to overwrite local changes. Commit/stash them first, or re-run with -SkipPull."
        }

        Write-Host "[1/3] Pulling latest source via Git ($Branch)..."
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & $git.Source fetch origin --tags 2>&1 | Out-Host
        $rcFetch = $LASTEXITCODE
        $ErrorActionPreference = $prevEap
        if ($rcFetch -ne 0) { throw "git fetch failed (exit $rcFetch)" }

        if ($Tag) {
            $prevEap = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & $git.Source checkout "tags/$Tag" 2>&1 | Out-Host
            $rcCo = $LASTEXITCODE
            $ErrorActionPreference = $prevEap
            if ($rcCo -ne 0) { throw "git checkout tags/$Tag failed (exit $rcCo)" }
        } else {
            $prevEap = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & $git.Source pull --ff-only origin $Branch 2>&1 | Out-Host
            $rcPull = $LASTEXITCODE
            $ErrorActionPreference = $prevEap
            if ($rcPull -ne 0) { throw "git pull --ff-only origin $Branch failed (exit $rcPull)" }
        }
    } finally {
        Pop-Location
    }
}

function Update-SourceViaArchive {
    $resolvedTag = $Tag
    if (-not $resolvedTag) {
        $resolvedTag = Resolve-LatestReleaseTag $RepoSlug
    }
    $zipUrl = if ($resolvedTag) {
        "https://github.com/$RepoSlug/archive/refs/tags/$resolvedTag.zip"
    } else {
        "https://github.com/$RepoSlug/archive/refs/heads/$Branch.zip"
    }

    Write-Host "[1/3] Downloading source archive from $zipUrl ..."
    $tmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("lr-update-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $zipPath = Join-Path $tmpDir "src.zip"
        Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -UseBasicParsing
        Expand-Archive -Path $zipPath -DestinationPath $tmpDir -Force
        $extracted = Get-ChildItem -LiteralPath $tmpDir -Directory | Select-Object -First 1
        if (-not $extracted) { throw "Downloaded archive did not extract a source directory." }

        $syncItems = @(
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
        foreach ($item in $syncItems) {
            $src = Join-Path $extracted.FullName $item
            $dst = Join-Path $RepoRoot $item
            if (Test-Path -LiteralPath $src) {
                if (Test-Path -LiteralPath $src -PathType Container) {
                    Copy-TreeInPlace $src $dst
                } else {
                    Copy-Item -LiteralPath $src -Destination $dst -Force
                }
            }
        }
    } finally {
        Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
    }
}

function Test-CodexInstalled {
    if (Test-Path -LiteralPath (Join-Path $CodexHome "plugins\cache\latex-reader-local")) { return $true }
    if (Test-Path -LiteralPath (Join-Path $RepoRoot "desktop\plugin\.mcp.json")) { return $true }
    $cfgPath = Join-Path $CodexHome "config.toml"
    if (Test-Path -LiteralPath $cfgPath) {
        $raw = Get-Content -LiteralPath $cfgPath -Encoding UTF8 -Raw -ErrorAction SilentlyContinue
        if ($raw -and $raw.Contains("latex-reader@latex-reader-local")) { return $true }
    }
    return $false
}

function Find-CodexCli {
    foreach ($app in (Get-Process -Name ChatGPT,Codex -ErrorAction SilentlyContinue)) {
        if (-not $app.Path) { continue }
        $cand = Join-Path (Split-Path $app.Path) "resources\codex.exe"
        if (Test-Path -LiteralPath $cand) { return $cand }
    }
    $cmd = Get-Command codex.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $winApps = Join-Path $env:ProgramFiles "WindowsApps"
    if (Test-Path -LiteralPath $winApps) {
        $pkg = Get-ChildItem -LiteralPath $winApps -Directory -Filter "OpenAI.Codex_*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | Select-Object -First 1
        if ($pkg) {
            $cand = Join-Path $pkg.FullName "app\resources\codex.exe"
            if (Test-Path -LiteralPath $cand) { return $cand }
        }
    }
    return $null
}

$beforeVer = Get-LocalVersion
Write-Host "LaTeX Reader Updater (current: v$beforeVer, root: $RepoRoot)"

if ($SkipPull) {
    Write-Host "[1/3] Skipping source pull (-SkipPull)."
} elseif (Test-Path -LiteralPath (Join-Path $RepoRoot ".git")) {
    Update-SourceViaGit
} else {
    Update-SourceViaArchive
}

$afterVer = Get-LocalVersion
Write-Host "[2/3] Source ready (version: v$afterVer). Detecting installed hosts..."

$hasAg = Test-Path -LiteralPath (Join-Path $AgPluginDir "plugin.json")
$hasCodex = Test-CodexInstalled

$doAg = ($Target -eq "Antigravity") -or ($Target -eq "All") -or ($Target -eq "Auto" -and $hasAg)
$doCodex = ($Target -eq "Codex") -or ($Target -eq "All") -or ($Target -eq "Auto" -and $hasCodex)

$updatedHosts = @()
$warnings = @()

if ($doAg) {
    Write-Host "    Updating Antigravity plugin & Python runtime..."
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "install.ps1") -Mode Antigravity
    if ($LASTEXITCODE -ne 0) { throw "Antigravity update (install.ps1) failed." }
    $updatedHosts += "Antigravity"
} else {
    Write-Host "    Ensuring Python runtime is up to date (Standalone)..."
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "install.ps1") -Mode Standalone
    if ($LASTEXITCODE -ne 0) { throw "Standalone runtime update (install.ps1) failed." }
}

if ($doCodex) {
    Write-Host "    Updating ChatGPT / Codex plugin registration..."
    $codexCli = Find-CodexCli
    if (-not $codexCli) {
        $warnings += "Codex / ChatGPT Desktop is not running and codex.exe was not found; start ChatGPT/Codex and run Register-ChatGPT.cmd to finish Codex registration."
    } else {
        $prevPath = $env:PATH
        $cliDir = Split-Path -Parent $codexCli
        if (-not ($env:PATH -split ';' | Where-Object { $_ -eq $cliDir })) {
            $env:PATH = "$cliDir;$env:PATH"
        }
        try {
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "desktop\register.ps1")
            if ($LASTEXITCODE -ne 0) { throw "Codex plugin registration (desktop\register.ps1) failed." }
            $updatedHosts += "ChatGPT/Codex"
        } finally {
            $env:PATH = $prevPath
        }
    }
}

Write-Host ""
Write-Host "[3/3] Update finished: v$beforeVer -> v$afterVer"
if ($updatedHosts.Count -gt 0) {
    Write-Host "      Synced hosts: $($updatedHosts -join ', ')"
    Write-Host "      Viewer sidecars hot-restart automatically in ~1-4s; refresh MCP servers or restart $($updatedHosts -join ' / ') if MCP tools changed."
} else {
    Write-Host "      Standalone runtime updated."
}
foreach ($w in $warnings) {
    Write-Warning $w
}
