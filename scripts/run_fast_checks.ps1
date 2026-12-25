$ErrorActionPreference = "Stop"

$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Python = Join-Path $root '.venv\Scripts\python.exe'
$oldTemp, $oldTmp = $env:TEMP, $env:TMP
Push-Location -LiteralPath $root
try {
    $env:TEMP = $env:TMP = (New-Item -ItemType Directory -Force -Path (Join-Path $root 'tmp')).FullName
    & $Python -m compileall -q core scripts tests
    if ($LASTEXITCODE -ne 0) { throw "compileall failed with exit code $LASTEXITCODE" }
    & $Python -B -X utf8 scripts\run_production_tests.py
    if ($LASTEXITCODE -ne 0) { throw "production test suite failed with exit code $LASTEXITCODE" }
} finally {
    Pop-Location
    $env:TEMP, $env:TMP = $oldTemp, $oldTmp
}
