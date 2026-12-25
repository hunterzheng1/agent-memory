<#
.SYNOPSIS
    Install the Agent Memory hooks for Kiro (CLI V3), idempotently.

.DESCRIPTION
    Kiro loads standalone hook files from ~/.kiro/hooks/*.json (CLI V3) and
    runs them in every workspace. This installer owns one file,
    agent-memory.json, plus three tiny launcher scripts in the agent-memory
    subfolder. Three wires close the loop:

      SessionStart      agent_memory_prompt_hook.py --event session-start
                        announce the vault and the session id in context
      UserPromptSubmit  agent_memory_prompt_hook.py
                        automatic recall (read)
      Stop              agent_memory_stop_hook.py
                        automatic closeout (write, claimed files only)

    Kiro injects the stdout of SessionStart/UserPromptSubmit into model
    context as plain text, so the kiro protocol prints text, not JSON. A Stop
    failure exits 1 with stderr, which Kiro reports to the agent without
    treating it as a block request.

    Why launcher scripts: Kiro documents "a shell command" but not which shell
    it uses on Windows, and the repo path contains a space. A launcher at a
    space-free path needs no quoting in cmd or PowerShell, and sets
    PYTHONUTF8 so Chinese context is not mangled by the console code page.

    Kiro already exports KIRO_SESSION_ID to the agent's shell and sends
    session_id in every hook payload, so the kiro actor needs no session
    bridge: manual claim/closeout calls resolve the session on their own.

.PARAMETER HooksDir
    Kiro global hooks directory. Defaults to ~/.kiro/hooks.

.PARAMETER ScriptsRoot
    Directory holding the agent_memory_*.py hooks. Defaults to this script's dir.

.PARAMETER Python
    Python executable the launchers call.

.PARAMETER NoAutoCloseout
    Install Stop in reminder-only mode (no --auto-closeout).

.PARAMETER DryRun
    Print the resulting wiring without writing anything.

.EXAMPLE
    powershell -File install-kiro-hooks.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$HooksDir = (Join-Path $env:USERPROFILE '.kiro\hooks'),
    [string]$ScriptsRoot = '',
    [string]$Python = '',
    [switch]$NoAutoCloseout,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# $PSScriptRoot is empty in a parameter default under Windows PowerShell 5.1.
if ([string]::IsNullOrWhiteSpace($ScriptsRoot)) { $ScriptsRoot = Split-Path -Parent $MyInvocation.MyCommand.Path }
$ScriptsRoot = [System.IO.Path]::GetFullPath($ScriptsRoot)
foreach ($name in @('agent_memory_prompt_hook.py', 'agent_memory_stop_hook.py')) {
    if (-not (Test-Path -LiteralPath (Join-Path $ScriptsRoot $name))) {
        throw "missing hook script: $(Join-Path $ScriptsRoot $name)"
    }
}
if ([string]::IsNullOrWhiteSpace($Python) -or $Python -eq 'python') {
    $Python = (Get-Command python -ErrorAction Stop).Source
}
if (-not (Test-Path -LiteralPath $Python)) {
    throw "python not found: $Python"
}
if ($ScriptsRoot -match '[%^&|<>!]' -or $Python -match '[%^&|<>!]') {
    throw 'paths containing % ^ & | < > ! cannot be written safely into a .cmd launcher'
}

$stopFlags = '--actor kiro --protocol kiro --timeout 300'
if (-not $NoAutoCloseout) { $stopFlags = '--actor kiro --protocol kiro --auto-closeout --timeout 300' }

# name -> script + flags + Kiro-side timeout (seconds).
# The prompt hook's search subprocess measured ~6s here (SQLite + Zvec warm-up),
# so its internal cap is 20s and Kiro's own limit sits just above it.
$managed = @(
    @{ Key = 'session-start'; Trigger = 'SessionStart';     Script = 'agent_memory_prompt_hook.py'
       Flags = '--actor kiro --protocol kiro --event session-start'; Timeout = 15
       Name = 'agent-memory-session-start'; Description = 'Announce the Agent Memory vault and session id.' },
    @{ Key = 'prompt';        Trigger = 'UserPromptSubmit'; Script = 'agent_memory_prompt_hook.py'
       Flags = '--actor kiro --protocol kiro --timeout 20'; Timeout = 25
       Name = 'agent-memory-recall'; Description = 'Recall relevant vault memories for each prompt (read-only).' },
    @{ Key = 'stop';          Trigger = 'Stop';             Script = 'agent_memory_stop_hook.py'
       Flags = $stopFlags; Timeout = 320
       Name = 'agent-memory-closeout'; Description = 'Close out memories claimed by this session.' }
)

$launcherDir = Join-Path $HooksDir 'agent-memory'
$files = [ordered]@{}   # path -> content

foreach ($h in $managed) {
    $launcher = Join-Path $launcherDir "$($h.Key).cmd"
    $script = Join-Path $ScriptsRoot $h.Script
    $files[$launcher] = @(
        '@echo off',
        'set "PYTHONUTF8=1"',
        'set "PYTHONIOENCODING=utf-8"',
        "`"$Python`" `"$script`" $($h.Flags)",
        'exit /b %ERRORLEVEL%'
    ) -join "`r`n"
    $h.Launcher = $launcher
}

$doc = [ordered]@{
    version = 'v1'
    hooks   = @($managed | ForEach-Object {
        [ordered]@{
            name        = $_.Name
            description = $_.Description
            trigger     = $_.Trigger
            action      = [ordered]@{ type = 'command'; command = $_.Launcher }
            timeout     = $_.Timeout
            enabled     = $true
        }
    })
}
$jsonPath = Join-Path $HooksDir 'agent-memory.json'
$files[$jsonPath] = ($doc | ConvertTo-Json -Depth 8)

Write-Output "hooks dir : $HooksDir"
Write-Output "scripts   : $ScriptsRoot"
Write-Output "python    : $Python"
Write-Output "closeout  : $(if ($NoAutoCloseout) { 'reminder-only' } else { 'automatic' })"
Write-Output ''

$changed = 0
foreach ($path in $files.Keys) {
    $content = $files[$path]
    $current = $null
    if (Test-Path -LiteralPath $path) {
        $current = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8).TrimEnd("`r", "`n")
    }
    $state = if ($null -eq $current) { 'added' } elseif ($current -eq $content.TrimEnd("`r", "`n")) { 'unchanged' } else { 'updated' }
    "{0,-10} {1}" -f $state, $path | Write-Output
    if ($state -eq 'unchanged') { continue }
    $changed++
    if ($DryRun) { continue }

    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    if ($state -eq 'updated') {
        Copy-Item -LiteralPath $path -Destination "$path.bak-agent-memory-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    }
    if ($path.EndsWith('.cmd')) {
        # Launchers hold ASCII paths only; the console reads them in the ANSI code page.
        [System.IO.File]::WriteAllText($path, $content + "`r`n", [System.Text.Encoding]::ASCII)
    } else {
        [System.IO.File]::WriteAllText($path, $content + "`n", $utf8NoBom)
    }
}

if ($DryRun) {
    Write-Output ''
    Write-Output "dry run: nothing written ($changed file(s) would change)."
    return
}

# Fail loudly rather than leave a hook file Kiro cannot parse.
$null = [System.IO.File]::ReadAllText($jsonPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
Write-Output ''
Write-Output "written    : $changed file(s); agent-memory.json parses as JSON"
Write-Output ''
Write-Output 'Start a NEW Kiro session (hooks load at session start), then confirm the hooks'
Write-Output 'actually run: check ~/.config/agent-memory/logs/prompt-hook.jsonl and'
Write-Output 'stop-hook.jsonl for actor "kiro" - a file on disk is not evidence.'
