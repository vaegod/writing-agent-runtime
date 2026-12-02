param([int]$Port = 8020, [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $PSScriptRoot).Path
if (Test-Path -LiteralPath (Join-Path $root '.agent_v2\v2-default.enabled')) {
    & (Join-Path $root 'launch-v2.ps1') -Port $Port -NoBrowser:$NoBrowser
    exit $LASTEXITCODE
}
$url = "http://127.0.0.1:$Port/"
function Test-AgentReady {
    try {
        $health = Invoke-RestMethod -Uri ($url + 'api/health') -TimeoutSec 2
        return ($health.status -eq 'ok' -and $health.provider -eq 'siliconflow' -and $null -ne $health.tools)
    } catch { return $false }
}
if (Test-AgentReady) {
    if (-not $NoBrowser) { Start-Process $url }
    Write-Output "Already running: $url"
    exit 0
}
$probe = New-Object Net.Sockets.TcpClient
try {
    $pending = $probe.BeginConnect('127.0.0.1', $Port, $null, $null)
    $occupied = $pending.AsyncWaitHandle.WaitOne(300) -and $probe.Connected
} finally { $probe.Dispose() }
if ($occupied) {
    throw "Port $Port is occupied by another service. Use -Port with a different port."
}
$candidates = @((Join-Path $root '.venv-review\Scripts\python.exe'), (Join-Path $root '.venv\Scripts\python.exe'))
$systemPython = Get-Command python -ErrorAction SilentlyContinue
if ($systemPython) { $candidates += $systemPython.Source }
$python = $null
foreach ($candidate in $candidates) {
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    & $candidate -c 'import uvicorn, fastapi' 2>$null
    if ($LASTEXITCODE -eq 0) { $python = $candidate; break }
}
if (-not $python) { throw 'Python dependencies are unavailable. Run setup-agent.ps1 first.' }
$logRoot = Join-Path $root 'tmp\launcher'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss_fff'
$stdout = Join-Path $logRoot "server_$stamp.log"
$stderr = Join-Path $logRoot "server_$stamp.err.log"
$server = Start-Process -FilePath $python -ArgumentList @('-m','uvicorn','agent_runtime.api:app','--host','127.0.0.1','--port',"$Port") -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    if ($server.HasExited) { throw "Startup failed. Check $stderr" }
    if (Test-AgentReady) {
        Set-Content -LiteralPath (Join-Path $logRoot "server_$Port.pid") -Value $server.Id -Encoding ascii
        if (-not $NoBrowser) { Start-Process $url }
        Write-Output "Started PID=$($server.Id) URL=$url"
        exit 0
    }
    Start-Sleep -Milliseconds 500
    $server.Refresh()
}
throw "Startup is still pending. Check $stderr before trying again."
