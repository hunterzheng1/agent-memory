[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'status', 'run', 'stop', 'uninstall')]
    [string]$Action = 'status',
    [string]$TaskName = 'AgentMemoryEmbedServer',
    [string]$Python = '',
    [string]$RuntimeRoot = '',
    [switch]$PlanOnly
)

# Registers the resident embedding service so it comes back after a reboot.
#
# Why a scheduled task and not a Windows service:
#   * the service must run as the interactive user (it needs the user's GPU
#     session and the user-scoped runtime directory),
#   * the repo already uses this exact pattern for the weekly audit task, so the
#     task path, safety checks and output shape stay consistent,
#   * registering/removing a real service needs elevation; this does not.
#
# The service is an accelerator only. If this task never runs, semantic search
# still works: the client falls back to in-process embedding (~15s instead of
# ~1.5s). Nothing here is on the correctness path.

$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8
$taskPath = '\AgentMemory\'

if (-not $RuntimeRoot) {
    $RuntimeRoot = if ($env:AGENT_MEMORY_CONFIG_ROOT) { $env:AGENT_MEMORY_CONFIG_ROOT }
                   else { Join-Path $HOME '.config\agent-memory' }
}
if (-not $Python) {
    $Python = Join-Path $RuntimeRoot '.venv\Scripts\python.exe'
}
$serverScript = Join-Path $RuntimeRoot 'scripts\agent_memory_embed_server.py'
$endpoint = Join-Path $RuntimeRoot 'run\embed.sock'

function Assert-SafeTaskName([string]$Name) {
    if ([string]::IsNullOrWhiteSpace($Name)) { throw 'TaskName must not be empty.' }
    if ($Name.Length -gt 128) { throw 'TaskName must not exceed 128 characters.' }
    if ($Name -match '[\\/:*?"<>|]') { throw 'TaskName must not contain path characters.' }
}

function Get-ExactTask {
    Get-ScheduledTask -TaskPath $taskPath -TaskName $TaskName -ErrorAction SilentlyContinue
}

Assert-SafeTaskName $TaskName

switch ($Action) {
    'install' {
        if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
            throw "Runtime interpreter was not found: $Python"
        }
        if (-not (Test-Path -LiteralPath $serverScript -PathType Leaf)) {
            throw "Embedding server script was not found: $serverScript"
        }
        # The daemon reads model/device/dimension from the same TOML the rest of
        # the runtime uses, so a model swap needs no task re-registration.
        #
        # --idle-timeout 0 = never idle-exit. This daemon starts once per logon,
        # and a cold start costs ~10-15s (importing sentence_transformers alone
        # is ~6s). Letting it expire would make the first query after every idle
        # window pay that again. Client-spawned daemons keep the default timeout
        # so a stray one cannot pin VRAM forever.
        $arguments = @(
            ('"{0}"' -f $serverScript),
            '--from-config',
            '--endpoint', ('"{0}"' -f $endpoint),
            '--idle-timeout', '0'
        ) -join ' '
        if ($PlanOnly) {
            [pscustomobject]@{
                action = 'install'
                task_path = $taskPath
                task_name = $TaskName
                execute = $Python
                arguments = $arguments
                working_directory = $RuntimeRoot
                trigger = 'AtLogOn'
                side_effects = $false
            } | ConvertTo-Json -Compress
            exit 0
        }
        $taskAction = New-ScheduledTaskAction -Execute $Python -Argument $arguments -WorkingDirectory $RuntimeRoot
        # AtLogOn: the daemon needs the interactive session for GPU access.
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $principal = New-ScheduledTaskPrincipal `
            -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
            -LogonType Interactive `
            -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet `
            -StartWhenAvailable `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 2)
        Register-ScheduledTask `
            -TaskPath $taskPath `
            -TaskName $TaskName `
            -Action $taskAction `
            -Trigger $trigger `
            -Principal $principal `
            -Settings $settings `
            -Description 'Agent Memory resident embedding service (semantic search accelerator)' `
            -Force | Out-Null
        Write-Output "[OK] installed task=$TaskName trigger=AtLogOn"
    }
    'status' {
        $task = Get-ExactTask
        if (-not $task) {
            Write-Output "[WARN] task_missing path=$taskPath name=$TaskName"
            exit 1
        }
        $info = Get-ScheduledTaskInfo -TaskPath $taskPath -TaskName $TaskName
        $listening = $false
        if (Test-Path -LiteralPath $endpoint -PathType Leaf) {
            $listening = $true
        }
        Write-Output "[OK] task_path=$taskPath task=$TaskName state=$($task.State) last_result=$($info.LastTaskResult) endpoint_file=$listening"
    }
    'run' {
        if (-not (Test-Path -LiteralPath $serverScript -PathType Leaf)) {
            throw "Embedding server script was not found: $serverScript"
        }
        & $Python $serverScript --from-config --endpoint $endpoint
        exit $LASTEXITCODE
    }
    'stop' {
        # Kill only processes whose command line targets our server script, so a
        # stray unrelated python process is never touched.
        $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
            Where-Object { $_.CommandLine -and $_.CommandLine -like '*agent_memory_embed_server.py*' }
        if (-not $procs) {
            Write-Output '[OK] no running embedding server'
            exit 0
        }
        foreach ($p in $procs) {
            try {
                Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
                Write-Output "[OK] stopped pid=$($p.ProcessId)"
            } catch {
                Write-Output "[WARN] stop_failed pid=$($p.ProcessId)"
            }
        }
    }
    'uninstall' {
        $task = Get-ExactTask
        if (-not $task) {
            Write-Output "[OK] task_absent path=$taskPath name=$TaskName"
            exit 0
        }
        Unregister-ScheduledTask -TaskPath $taskPath -TaskName $TaskName -Confirm:$false
        Write-Output "[OK] uninstalled task=$TaskName"
    }
}
