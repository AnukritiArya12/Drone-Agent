# Start the API and the dashboard together.
#   .\start.ps1
# The API runs in its own window (close it to stop the API); the dashboard runs here.
# If you see "running scripts is disabled", run once:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$apiPort = 8000
$healthUrl = "http://localhost:$apiPort/health"

if (-not (Test-Path $python)) {
    Write-Error "No virtual environment at .venv. Follow the Setup steps in README.md first."
}
if (-not (Test-Path (Join-Path $root ".env"))) {
    Write-Error "No .env file. Run: copy .env.example .env  (then fill in the values)."
}

function Test-Api {
    try { (Invoke-WebRequest $healthUrl -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200 }
    catch { $false }
}

if (Test-Api) {
    Write-Host "API already running on port $apiPort."
} else {
    Write-Host "Starting the API on port $apiPort in a new window..."
    Start-Process powershell -WorkingDirectory $root -ArgumentList @(
        "-NoExit", "-Command",
        "& '$python' -m uvicorn surveillance.api.app:create_app --factory --port $apiPort"
    )
    $deadline = (Get-Date).AddSeconds(60)
    while (-not (Test-Api)) {
        if ((Get-Date) -gt $deadline) {
            Write-Error "The API did not start within 60 s. Check the API window for the error."
        }
        Start-Sleep -Milliseconds 500
    }
    Write-Host "API is up."
}

Write-Host "Starting the dashboard at http://localhost:8501 ..."
& $python -m streamlit run (Join-Path $root "src\surveillance\dashboard\app.py")
