param(
    [Parameter(Mandatory = $true)][string]$OutputDirectory,
    [ValidateRange(0.001, 168)][double]$Hours = 72,
    [ValidateRange(1, 300)][int]$IntervalSeconds = 60,
    [int]$Port = 8766
)
$ErrorActionPreference = 'Stop'
$runDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)
if (Test-Path -LiteralPath $runDirectory) { throw 'Observation output must be a new directory; existing evidence is preserved.' }
New-Item -ItemType Directory -Path $runDirectory | Out-Null
$base = 'http://127.0.0.1:{0}' -f $Port
$started = [DateTimeOffset]::UtcNow
$end = $started.AddHours($Hours)
$revision = $null
$samples = 0
$unavailable = 0
$aborted = $false
$utf8 = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName System.Net.Http
$handler = New-Object System.Net.Http.HttpClientHandler
$handler.UseProxy = $false
$http = New-Object System.Net.Http.HttpClient($handler)
$http.Timeout = [TimeSpan]::FromSeconds(10)
function Read-ConsoleSnapshot([string]$Path) {
    $response = $http.GetAsync($base + $Path).GetAwaiter().GetResult()
    try { return ($response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json) }
    finally { $response.Dispose() }
}
try {
    do {
        $sample = [ordered]@{ timestamp = [DateTimeOffset]::UtcNow.ToString('o'); status = 'unavailable' }
        try {
            $healthSnapshot = Read-ConsoleSnapshot '/healthz'
            if ($healthSnapshot.reasons -contains 'source_revision_changed') { $aborted = $true; throw 'Source changed during observation.' }
            if (-not $healthSnapshot.ready) { throw 'Production health unavailable.' }
            $stateSnapshot = Read-ConsoleSnapshot '/api/status'
            if ($null -eq $revision) { $revision = $healthSnapshot.source_revision }
            if ($revision -ne $healthSnapshot.source_revision) { $aborted = $true; throw 'Source revision changed; do not combine windows.' }
            $sample.status = 'observed'
            $sample.health = $healthSnapshot
            $sample.orders = @($stateSnapshot.jobs | Select-Object id, state, attempt, elapsed, reason, archive_revision)
            $sample.cost = $stateSnapshot.cost
            $sample.alerts = @($stateSnapshot.alerts | Select-Object id, job, code, created, ack, delivery)
            $serviceProcess = Get-Process -Id $healthSnapshot.service_pid -ErrorAction Stop
            $sample.service_working_set_bytes = $serviceProcess.WorkingSet64
            $sample.service_cpu_seconds = $serviceProcess.CPU
        } catch {
            $unavailable++
            $sample.error = $_.Exception.GetType().Name
            # A failed health response is retained as unavailable, never replaced by UI success.
        }
        [System.IO.File]::AppendAllText((Join-Path $runDirectory 'samples.jsonl'), ($sample | ConvertTo-Json -Depth 20 -Compress) + "`n", $utf8)
        $samples++
        if ($aborted) { break }
        $remaining = ($end - [DateTimeOffset]::UtcNow).TotalSeconds
        if ($remaining -gt 0) { Start-Sleep -Seconds ([Math]::Min($IntervalSeconds, [Math]::Ceiling($remaining))) }
    } while ([DateTimeOffset]::UtcNow -lt $end)
} finally {
    $http.Dispose()
    $report = [ordered]@{ started = $started.ToString('o'); ended = [DateTimeOffset]::UtcNow.ToString('o');
        source_revision = $revision; requested_hours = $Hours; samples = $samples; unavailable_samples = $unavailable;
        window_complete = ([DateTimeOffset]::UtcNow -ge $end -and -not $aborted);
        aborted = $aborted; acceptance = 'observation_only_requires_frozen_load_and_order_results'; requests_submitted = 0 }
    [System.IO.File]::WriteAllText((Join-Path $runDirectory 'observation.json'), ($report | ConvertTo-Json -Depth 8), $utf8)
    $report | ConvertTo-Json -Depth 8 -Compress
}
