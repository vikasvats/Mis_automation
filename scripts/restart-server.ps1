# Restart the platform server (port 8000) in the background, without a window.
#
#   powershell -ExecutionPolicy Bypass -File scripts\restart-server.ps1          # this PC only
#   powershell -ExecutionPolicy Bypass -File scripts\restart-server.ps1 -Lan     # also teammates on the office Wi-Fi
#
# No --reload: on Windows, uvicorn reloads by sending Ctrl+C to its worker, and a server started without
# a console never receives it, so the old code kept running. Restart with this script after a change.
param([switch]$Lan, [int]$Port = 8000)

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$logs = Join-Path $root "logs"
New-Item -ItemType Directory -Force $logs | Out-Null

# Stop this platform's server only: the "uvicorn app.api:app" processes, the workers they started
# (spawn_main with their process id as parent), and whatever still holds the port. Other Python programs
# on this PC are left alone.
$all = Get-CimInstance Win32_Process -Filter "Name='python.exe'"
$servers = @($all | Where-Object { $_.CommandLine -match 'uvicorn\s+app\.api:app' })
$serverIds = @($servers.ProcessId)
$workers = @($all | Where-Object { $_.CommandLine -match 'spawn_main\(parent_pid=(\d+)' -and $serverIds -contains [int]$Matches[1] })
$owner = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).OwningProcess
foreach ($id in @($serverIds) + @($workers.ProcessId) + @($owner) | Where-Object { $_ } | Select-Object -Unique) {
    try { Stop-Process -Id $id -Force -Confirm:$false -ErrorAction Stop } catch {}
}
Start-Sleep -Seconds 2

$hostIp = if ($Lan) { "0.0.0.0" } else { "127.0.0.1" }
Start-Process -FilePath $python -WorkingDirectory $root -WindowStyle Hidden `
    -ArgumentList "-m", "uvicorn", "app.api:app", "--host", $hostIp, "--port", $Port, "--timeout-graceful-shutdown", "5" `
    -RedirectStandardOutput (Join-Path $logs "server.out.log") -RedirectStandardError (Join-Path $logs "server.log")

for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try { Invoke-WebRequest "http://127.0.0.1:$Port/" -UseBasicParsing -TimeoutSec 3 | Out-Null; Write-Output "Server running on ${hostIp}:$Port"; exit 0 } catch {}
}
Write-Output "Server did not answer within 30 s. See logs\server.log"
exit 1
