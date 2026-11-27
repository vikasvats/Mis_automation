# Daily backup of the platform database (products, orders, ...). Keeps the newest 14.
# Runs from Task Scheduler ("Quotation Platform DB backup"); can also be run by hand:
#   powershell -ExecutionPolicy Bypass -File D:\Ims_automations\scripts\backup-db.ps1
# Restore one (replaces the database contents; ask before doing this on real data):
#   wsl -d Ubuntu-24.04 -- bash -c "docker exec -i ims_automations-db-1 pg_restore -U quote -d quotations --clean --if-exists < /mnt/d/Ims_automations_backups/db/<file>.dump"

$ErrorActionPreference = 'Stop'
$Distro    = 'Ubuntu-24.04'
$Container = 'ims_automations-db-1'
$Dir       = 'D:\Ims_automations_backups\db'
$Keep      = 14
$Log       = Join-Path $Dir 'backup.log'

New-Item -ItemType Directory -Force $Dir | Out-Null
function Write-Log($msg) { Add-Content -Path $Log -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg) -Encoding utf8 }

try {
    # Database name and user from .env (no password needed inside the container).
    $envFile = Join-Path $PSScriptRoot '..\.env'
    $vars = @{}
    Get-Content $envFile | ForEach-Object { if ($_ -match '^\s*(POSTGRES_USER|POSTGRES_DB)\s*=\s*([^#\s]+)') { $vars[$Matches[1]] = $Matches[2] } }
    $user = if ($vars['POSTGRES_USER']) { $vars['POSTGRES_USER'] } else { 'quote' }
    $db   = if ($vars['POSTGRES_DB'])   { $vars['POSTGRES_DB'] }   else { 'quotations' }
    if ($user -notmatch '^\w+$' -or $db -notmatch '^\w+$') { throw "Unexpected POSTGRES_USER/POSTGRES_DB in .env" }

    $name = "$db-$(Get-Date -Format 'yyyyMMdd-HHmmss').dump"
    $tmp  = "$name.part"
    # The file is written by bash (not PowerShell) so the binary dump is not altered.
    wsl -d $Distro -- bash -c "docker exec $Container pg_dump -U $user -Fc $db > '/mnt/d/Ims_automations_backups/db/$tmp'"
    if ($LASTEXITCODE -ne 0) { throw "pg_dump failed (exit $LASTEXITCODE). Is Docker running in WSL?" }

    # Check the dump can be read back before keeping it.
    $tables = wsl -d $Distro -- bash -c "docker exec -i $Container pg_restore -l < '/mnt/d/Ims_automations_backups/db/$tmp' | grep -c 'TABLE DATA'"
    if ($LASTEXITCODE -ne 0 -or [int]$tables -lt 1) { throw "The new backup could not be read back; kept the old ones." }
    Rename-Item (Join-Path $Dir $tmp) $name

    $old = Get-ChildItem $Dir -Filter '*.dump' | Sort-Object LastWriteTime -Descending | Select-Object -Skip $Keep
    $old | Remove-Item -Force
    $size = [math]::Round((Get-Item (Join-Path $Dir $name)).Length / 1MB, 2)
    Write-Log "OK $name ($size MB, $tables tables). Removed $(@($old).Count) old."
}
catch {
    Get-ChildItem $Dir -Filter '*.part' -ErrorAction SilentlyContinue | Remove-Item -Force
    Write-Log "FAILED: $($_.Exception.Message)"
    exit 1
}
