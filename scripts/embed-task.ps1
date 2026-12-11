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
$pythonExplicit = $PSBoundParameters.ContainsKey('Python') -and -not [string]::IsNullOrWhiteSpace($Python)
if (-not $Python) {
    $Python = Join-Path $RuntimeRoot '.venv\Scripts\python.exe'
}
$serverScript = Join-Path $RuntimeRoot 'scripts\agent_memory_embed_server.py'
$endpoint = Join-Path $RuntimeRoot 'run\embed.sock'
$logFile = Join-Path $RuntimeRoot 'run\embed_server.log'

function Assert-SafeTaskName([string]$Name) {
    if ([string]::IsNullOrWhiteSpace($Name)) { throw 'TaskName must not be empty.' }
    if ($Name.Length -gt 128) { throw 'TaskName must not exceed 128 characters.' }
    if ($Name -match '[\\/:*?"<>|]') { throw 'TaskName must not contain path characters.' }
}

function Get-ExactTask {
    Get-ScheduledTask -TaskPath $taskPath -TaskName $TaskName -ErrorAction SilentlyContinue
}

function Get-EmbedServerProcesses {
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*agent_memory_embed_server.py*' }
}

Assert-SafeTaskName $TaskName

switch ($Action) {
    'install' {
        $taskPython = $Python
        if (-not $pythonExplicit) {
            $pythonw = Join-Path $RuntimeRoot '.venv\Scripts\pythonw.exe'
            if (Test-Path -LiteralPath $pythonw -PathType Leaf) {
                $taskPython = $pythonw
            }
        }
        if (-not (Test-Path -LiteralPath $taskPython -PathType Leaf)) {
            throw "Runtime interpreter was not found: $taskPython"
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
            '--log-file', ('"{0}"' -f $logFile),
            '--idle-timeout', '0'
        ) -join ' '
        if ($PlanOnly) {
            [pscustomobject]@{
                action = 'install'
                task_path = $taskPath
                task_name = $TaskName
                execute = $taskPython
                arguments = $arguments
                working_directory = $RuntimeRoot
                trigger = 'AtLogOn'
                side_effects = $false
            } | ConvertTo-Json -Compress
            exit 0
        }
        $taskAction = New-ScheduledTaskAction -Execute $taskPython -Argument $arguments -WorkingDirectory $RuntimeRoot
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
        $settings.Priority = 4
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
        $runningCount = @(Get-EmbedServerProcesses).Count
        Write-Output "[OK] task_path=$taskPath task=$TaskName state=$($task.State) last_result=$($info.LastTaskResult) endpoint_file=$listening running=$runningCount"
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
        $procs = @(Get-EmbedServerProcesses)
        if (-not $procs) {
            if (Test-Path -LiteralPath $endpoint -PathType Leaf) {
                Remove-Item -LiteralPath $endpoint -Force -ErrorAction SilentlyContinue
            }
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
        if ((@(Get-EmbedServerProcesses).Count -eq 0) -and (Test-Path -LiteralPath $endpoint -PathType Leaf)) {
            Remove-Item -LiteralPath $endpoint -Force -ErrorAction SilentlyContinue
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
