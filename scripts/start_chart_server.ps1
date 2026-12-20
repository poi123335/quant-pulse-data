param(
  [int]$Port = 8080
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Py = "C:\Users\Hoff\AppData\Local\Programs\Python\Python310\python.exe"
if (-not (Test-Path $Py)) {
  $Py = "python"
}
Write-Host "Starting QuantPulse Live Stock Chart Terminal on http://localhost:$Port ..." -ForegroundColor Cyan
Push-Location $Root
try {
  $env:PORT = "$Port"
  & $Py -m uvicorn src.charts.server:app --host 127.0.0.1 --port $Port
} finally {
  Pop-Location
}
