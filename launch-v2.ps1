param([int]$Port = 8020, [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$python = Join-Path $root '.venv-review\Scripts\python.exe'
$url = "http://127.0.0.1:$Port/"
if (-not (Test-Path -LiteralPath $python)) { throw 'Run setup-agent.ps1 first.' }
& $python -c 'import uvicorn, fastapi, langgraph.graph, langgraph.checkpoint.sqlite'
if ($LASTEXITCODE -ne 0) { throw 'V2 dependencies missing. Run setup-agent.ps1.' }

function Test-TaskWorker($Health) {
    if (-not $Health -or -not $Health.worker_alive -or -not $Health.worker.pid) { return $false }
    $taskWorkerProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$Health.worker.pid)" -ErrorAction SilentlyContinue
    return [bool]($taskWorkerProcess -and $taskWorkerProcess.CommandLine -and
        $taskWorkerProcess.CommandLine.Contains($root) -and
        $taskWorkerProcess.CommandLine -like '*agent_runtime.v2.worker*')
}

$mutex = New-Object Threading.Mutex($false, 'Local\FanqieStoryV2Launcher')
if (-not $mutex.WaitOne(0)) { Write-Output 'Startup is already in progress.'; exit 0 }
try {
    $health = $null
    try { $health = Invoke-RestMethod -Uri ($url + 'api/v2/health') -TimeoutSec 2 } catch {}
    if ($health -and $health.runtime -eq 'v2' -and (Test-TaskWorker $health)) {
        if (-not $NoBrowser) { Start-Process $url }
        Write-Output "Already running: $url"
        exit 0
    }
    $logs = Join-Path $root 'tmp\launcher'
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss_fff'
    if (-not $health) {
        $probe = New-Object Net.Sockets.TcpClient
        try {
            $pending = $probe.BeginConnect('127.0.0.1', $Port, $null, $null)
            $occupied = $pending.AsyncWaitHandle.WaitOne(300) -and $probe.Connected
        } finally { $probe.Dispose() }
        if ($occupied) { throw "Port $Port is occupied. Stop the old runtime before starting V2." }
        $server = Start-Process -FilePath $python -ArgumentList @('-m','uvicorn','agent_runtime.v2.api:app','--host','127.0.0.1','--port',"$Port") -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "v2_api_$stamp.log") -RedirectStandardError (Join-Path $logs "v2_api_$stamp.err.log") -PassThru
        Set-Content -LiteralPath (Join-Path $logs "v2_api_$Port.pid") -Value $server.Id -Encoding ascii
    }
    $worker = Start-Process -FilePath $python -ArgumentList @('-m','agent_runtime.v2.worker') -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "v2_worker_$stamp.log") -RedirectStandardError (Join-Path $logs "v2_worker_$stamp.err.log") -PassThru
    Set-Content -LiteralPath (Join-Path $logs 'v2_worker.pid') -Value $worker.Id -Encoding ascii
    for ($attempt = 0; $attempt -lt 50; $attempt++) {
        try { $health = Invoke-RestMethod -Uri ($url + 'api/v2/health') -TimeoutSec 2 } catch { $health = $null }
        if ($health -and $health.runtime -eq 'v2' -and (Test-TaskWorker $health)) {
            if (-not $NoBrowser) { Start-Process $url }
            Write-Output "V2 ready: $url"
            exit 0
        }
        Start-Sleep -Milliseconds 400
    }
    throw "V2 startup did not finish. Check $logs"
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
