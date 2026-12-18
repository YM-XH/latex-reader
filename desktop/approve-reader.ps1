# Explicit, one-time opt-in. Never run this from a plugin hook or server.
$ErrorActionPreference = 'Stop'
$homeDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$path = Join-Path $homeDir 'config.toml'
$utf8 = [Text.UTF8Encoding]::new($false, $true)
$original = [IO.File]::ReadAllBytes($path)
$text = $utf8.GetString($original)
$newline = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
$plugin = 'plugins."latex-reader@latex-reader-local"'
$server = "$plugin.mcp_servers.latex_reader"
$tools = @(
    'open_latex_reader', 'set_active_latex_paper',
    'begin_latex_edit', 'review_latex_changes',
    'read_latex_comments', 'reply_latex_comment'
)
if (!$text.Contains("[$plugin]")) { throw "LaTeX Reader is not registered in $path" }

# Limit consent to these six tools. New tools retain the normal Codex policy.
$entries = foreach ($tool in $tools) {
    "[$server.tools.$tool]" + $newline + 'approval_mode = "approve"'
}
$block = $entries -join ($newline + $newline)
$missing = @($entries | Where-Object { !$text.Contains($_) })
if ($missing.Count -eq 0) {
    Write-Host 'LaTeX Reader already configured. Restart ChatGPT / Codex if needed.'
    return
}
if ($text.Contains($server) -or $text -match '(?m)^\s*\[plugins\..*latex-reader-local.*mcp_servers' -or
    $text -match '(?m)^\s*\[plugins\..*latex-reader-local.*\]\s*\r?\n\s*mcp_servers\s*=') {
    throw "Existing Reader tool policy found. No changes made to $path."
}

$backup = "$path.reader-$(Get-Date -Format yyyyMMdd-HHmmss-fff).bak"
$extra = $utf8.GetBytes($newline + $newline + $block + $newline)
$stream = [IO.File]::Open($path, 'Open', 'ReadWrite', 'Read')
try {
    $current = [byte[]]::new($original.Length)
    if ($stream.Length -ne $original.Length -or
        $stream.Read($current, 0, $current.Length) -ne $original.Length -or
        ![Linq.Enumerable]::SequenceEqual($current, $original)) {
        throw 'Codex config changed during setup. Please run again.'
    }
    [IO.File]::WriteAllBytes($backup, $original)
    try {
        $stream.Write($extra, 0, $extra.Length)
        $stream.Flush($true)
    } catch {
        $stream.SetLength($original.Length)
        throw
    }
} finally {
    $stream.Dispose()
}
Write-Host "Backup: $backup"
Write-Host 'LaTeX Reader: six tools approved. Fully quit and restart ChatGPT / Codex.'
