param([switch]$TestOnly)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = $PSScriptRoot
$runtimePython = Join-Path $root '.venv-review\Scripts\python.exe'
Push-Location -LiteralPath $root
try {
    if (-not $TestOnly) {
        if (-not (Test-Path -LiteralPath $runtimePython)) {
            & python -m venv .venv-review
            if ($LASTEXITCODE -ne 0) { throw 'Failed to create virtual environment.' }
        }
        & $runtimePython -m pip install --index-url https://pypi.org/simple -r requirements-agent-verified.txt
        if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    }
    & $runtimePython -m pytest tests -q -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { throw 'Runtime verification failed.' }
} finally {
    Pop-Location
}
