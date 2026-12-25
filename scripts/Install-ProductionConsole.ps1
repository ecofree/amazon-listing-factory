param(
    [string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'),
    [string]$TaskName = 'AmazonListingFactory',
    [switch]$Install
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$launcher = Join-Path $PSScriptRoot 'Start-ProductionConsole.ps1'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Configured Python executable is missing: $Python"
}
# Task Scheduler supervises only the existing console/dispatcher process. It cannot
# resume a paused workspace, create a ledger, or decide exceptions.
$arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -File "{0}"' -f $launcher
$arguments += ' -Python "{0}"' -f (Resolve-Path -LiteralPath $Python).Path
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments -WorkingDirectory $root
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Existing listing dispatcher with original orders; local desktop exception notifications.'
if ($Install) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { throw 'Existing task is preserved. Inspect and explicitly update it; no silent overwrite.' }
    $env:TEMP = $env:TMP = (New-Item -ItemType Directory -Force -Path (Join-Path $root 'tmp')).FullName
    & $Python -B -m pip --disable-pip-version-check install -r (Join-Path $root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Failed to install the production dependencies into the scheduled interpreter.' }
    Push-Location -LiteralPath $root
    try {
        & $Python -B -X utf8 scripts/factory.py validate
        if ($LASTEXITCODE -ne 0) { throw 'Scheduled interpreter failed workspace validation.' }
        & $Python -B -X utf8 scripts/run_production_tests.py
        if ($LASTEXITCODE -ne 0) { throw 'Scheduled interpreter failed the isolated production regressions.' }
    } finally {
        Pop-Location
    }
    Register-ScheduledTask -TaskName $TaskName -InputObject $task | Select-Object TaskName, State
} else {
    $task | Select-Object Description, Actions, Triggers, Settings
}
