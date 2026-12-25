param([string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'), [int]$Port = 8766)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$env:TEMP = $env:TMP = (New-Item -ItemType Directory -Force -Path (Join-Path $root 'tmp')).FullName
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Configured project Python is missing: $Python" }
Set-Location -LiteralPath $root
if (-not (Test-Path -LiteralPath (Join-Path $root 'runtime/production.sqlite'))) { throw 'Original workspace ledger is missing. No fresh ledger is created by deployment.' }
$logs = Join-Path $root 'runtime/service_logs'
New-Item -ItemType Directory -Path $logs -Force | Out-Null
$log = Join-Path $logs ('console-{0}-{1}.log' -f (Get-Date -Format 'yyyyMMdd-HHmmss-ffff'), $PID)
& $Python -B -X utf8 scripts/factory.py batch serve --dispatch --port $Port *>> $log
exit $LASTEXITCODE
