<#
.SYNOPSIS
    Merge the Agent Memory hooks into Antigravity hooks.json, idempotently.

.DESCRIPTION
    Antigravity reads lifecycle hooks from ~/.gemini/config/hooks.json where
    each top-level key is a named hook group. SessionStart, PreInvocation, and
    Stop use flat handler arrays (no matcher wrapper).

    Three wires close the loop:
      SessionStart   agent_memory_prompt_hook.py --event session-start
      PreInvocation  agent_memory_prompt_hook.py (automatic recall)
      Stop           agent_memory_stop_hook.py   (automatic closeout)

.PARAMETER HooksPath
    Antigravity hooks.json file. Defaults to ~/.gemini/config/hooks.json.

.PARAMETER ScriptsRoot
    Directory holding the agent_memory_*.py hooks. Defaults to this script's dir.

.PARAMETER Python
    Python executable used in the generated hook commands.

.PARAMETER NoAutoCloseout
    Install Stop in reminder-only mode (no --auto-closeout).

.PARAMETER DryRun
    Print the resulting hook wiring without writing anything.
#>
[CmdletBinding()]
param(
    [string]$HooksPath = (Join-Path $env:USERPROFILE '.gemini\config\hooks.json'),
    [string]$ScriptsRoot = $PSScriptRoot,
    [string]$Python = 'python',
    [switch]$NoAutoCloseout,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$ScriptsRoot = [System.IO.Path]::GetFullPath($ScriptsRoot)
$required = @(
    'agent_memory_prompt_hook.py',
    'agent_memory_stop_hook.py'
)
foreach ($name in $required) {
    $candidate = Join-Path $ScriptsRoot $name
    if (-not (Test-Path -LiteralPath $candidate)) {
        throw "missing hook script: $candidate"
    }
}

function Get-HookCommand([string]$FileName, [string]$Arguments) {
    $full = (Join-Path $ScriptsRoot $FileName).Replace('\', '/')
    $py = $Python.Replace('\', '/')
    return "`"$py`" `"$full`" $Arguments"
}

$stopArgs = '--actor antigravity --protocol antigravity --event stop-hook --timeout 300'
if (-not $NoAutoCloseout) {
    $stopArgs = '--actor antigravity --protocol antigravity --event stop-hook --auto-closeout --timeout 300'
}

$managedEntry = [ordered]@{
    'SessionStart' = @(
        [pscustomobject]@{
            type    = 'command'
            command = (Get-HookCommand 'agent_memory_prompt_hook.py' '--actor antigravity --protocol antigravity --event session-start')
            timeout = 10
        }
    )
    'PreInvocation' = @(
        [pscustomobject]@{
            type    = 'command'
            command = (Get-HookCommand 'agent_memory_prompt_hook.py' '--actor antigravity --protocol antigravity')
            timeout = 20
        }
    )
    'Stop' = @(
        [pscustomobject]@{
            type    = 'command'
            command = (Get-HookCommand 'agent_memory_stop_hook.py' $stopArgs)
            timeout = 320
        }
    )
}

if (Test-Path -LiteralPath $HooksPath) {
    $raw = [System.IO.File]::ReadAllText($HooksPath, [System.Text.Encoding]::UTF8)
    if ([string]::IsNullOrWhiteSpace($raw)) { $raw = '{}' }
    $hooksDoc = $raw | ConvertFrom-Json
} else {
    $hooksDoc = [pscustomobject]@{}
}

$hookObj = [pscustomobject]$managedEntry
if ($null -eq $hooksDoc.PSObject.Properties['agent-memory']) {
    $hooksDoc | Add-Member -NotePropertyName 'agent-memory' -NotePropertyValue $hookObj
} else {
    $hooksDoc.'agent-memory' = $hookObj
}

Write-Output "hooks    : $HooksPath"
Write-Output "scripts  : $ScriptsRoot"
Write-Output "closeout : $(if ($NoAutoCloseout) { 'reminder-only' } else { 'automatic' })"

if ($DryRun) {
    Write-Output ''
    Write-Output ($hooksDoc | ConvertTo-Json -Depth 16)
    Write-Output 'dry run: nothing written.'
    return
}

$parentDir = Split-Path -Parent $HooksPath
if ($parentDir -and -not (Test-Path -LiteralPath $parentDir)) {
    New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
}

if (Test-Path -LiteralPath $HooksPath) {
    $backup = "$HooksPath.bak-agent-memory-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    Copy-Item -LiteralPath $HooksPath -Destination $backup
    Write-Output "backup   : $backup"
}

$json = $hooksDoc | ConvertTo-Json -Depth 16
[System.IO.File]::WriteAllText($HooksPath, $json + "`n", $utf8NoBom)
$null = [System.IO.File]::ReadAllText($HooksPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
Write-Output 'written  : ok (JSON validated)'
