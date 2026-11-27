# Saves your Gemini API key into .env (never shown on screen, never sent anywhere)
# and restarts the quotation platform so it uses the key.
# Run: right-click this file > "Run with PowerShell"   (or in PowerShell:  .\set-gemini-key.ps1)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$envFile = Join-Path $root ".env"

Write-Host ""
Write-Host "Get a free key: https://aistudio.google.com  ->  Get API key  ->  Create API key  ->  Copy" -ForegroundColor Cyan
Write-Host ""
$secure = Read-Host "Paste your Gemini API key here (it will not be shown) and press Enter" -AsSecureString
$key = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)).Trim()

if (-not $key) { Write-Host "No key entered. Nothing changed." -ForegroundColor Yellow; Read-Host "Press Enter to close"; exit 1 }
if ($key -notmatch '^AIza[0-9A-Za-z_\-]{20,}$') {
    Write-Host "That does not look like a Gemini key (it should start with 'AIza'). Nothing changed." -ForegroundColor Yellow
    Read-Host "Press Enter to close"; exit 1
}

$lines = Get-Content $envFile
if ($lines -match '^\s*GEMINI_API_KEY\s*=') {
    $lines = $lines -replace '^\s*GEMINI_API_KEY\s*=.*$', "GEMINI_API_KEY=$key"
} else {
    $lines += "GEMINI_API_KEY=$key"
}
[IO.File]::WriteAllLines($envFile, $lines, (New-Object Text.UTF8Encoding $false))
Write-Host "Saved the key in .env" -ForegroundColor Green

# The platform runs with --reload: touching a Python file makes it restart and read .env again.
(Get-Item (Join-Path $root "app\config.py")).LastWriteTime = Get-Date
Write-Host "The platform is restarting with the key (a few seconds)." -ForegroundColor Green
Write-Host "Now tell Claude: key added" -ForegroundColor Cyan
Read-Host "Press Enter to close"
