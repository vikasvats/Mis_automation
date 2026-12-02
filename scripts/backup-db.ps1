# Backup of the platform database (products, orders, quotations, ...), every 3 hours from Task Scheduler
# ("AEE Platform DB backup"). Keeps every backup of the last 2 days + the newest of each day for 30 days, on D: and
# (when Google Drive for desktop is installed) in "My Drive\AEE Platform backups". Can also be run by hand:
#   powershell -ExecutionPolicy Bypass -File D:\Ims_automations\scripts\backup-db.ps1
# Restore one (replaces the database contents; ask before doing this on real data):
#   wsl -d Ubuntu-24.04 -- bash -c "docker exec -i ims_automations-db-1 pg_restore -U quote -d quotations --clean --if-exists < /mnt/d/Ims_automations_backups/db/<file>.dump"

$ErrorActionPreference = 'Stop'
$Distro    = 'Ubuntu-24.04'
$Container = 'ims_automations-db-1'
$Dir       = 'D:\Ims_automations_backups\db'
$Log       = Join-Path $Dir 'backup.log'

New-Item -ItemType Directory -Force $Dir | Out-Null
function Write-Log($msg) { Add-Content -Path $Log -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg) -Encoding utf8 }

# Keep every backup of the last 2 days, then the newest one of each day for 30 days (the user's choice, 2026-12-02:
# a backup every 3 hours). Returns how many were removed.
function Remove-OldDumps($folder) {
    $now = Get-Date
    $seenDay = @{}
    $removed = 0
    foreach ($f in (Get-ChildItem $folder -Filter '*.dump' | Sort-Object LastWriteTime -Descending)) {
        $age = ($now - $f.LastWriteTime).TotalDays
        $day = $f.LastWriteTime.ToString('yyyy-MM-dd')
        $keep = $age -le 2 -or ($age -le 30 -and -not $seenDay.ContainsKey($day))
        $seenDay[$day] = $true
        if (-not $keep) { Remove-Item $f.FullName -Force; $removed++ }
    }
    return $removed
}

try {
    # Database name and user from .env (no password needed inside the container).
    $envFile = Join-Path $PSScriptRoot '..\.env'
    $vars = @{}
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^\s*(POSTGRES_USER|POSTGRES_DB)\s*=\s*([^#\s]+)') { $vars[$Matches[1]] = $Matches[2] }
        if ($_ -match '^\s*BACKUP_COPY_DIR\s*=\s*(.+?)\s*$') { $vars['BACKUP_COPY_DIR'] = $Matches[1].Trim('"') }
    }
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

    $old = Remove-OldDumps $Dir
    $size = [math]::Round((Get-Item (Join-Path $Dir $name)).Length / 1MB, 2)
    Write-Log "OK $name ($size MB, $tables tables). Removed $old old."

    # A second copy off this PC: the Google Drive for desktop folder (BACKUP_COPY_DIR in .env, else found by itself).
    $drive = $vars['BACKUP_COPY_DIR']
    if (-not $drive) {
        $drive = @('G:\My Drive', (Join-Path $env:USERPROFILE 'My Drive'), (Join-Path $env:USERPROFILE 'Google Drive')) |
                 Where-Object { Test-Path $_ } | Select-Object -First 1
        if ($drive) { $drive = Join-Path $drive 'AEE Platform backups' }
    }
    if ($drive) {
        try {
            New-Item -ItemType Directory -Force $drive | Out-Null
            Copy-Item (Join-Path $Dir $name) (Join-Path $drive $name) -Force
            $gone = Remove-OldDumps $drive
            Write-Log "Copied to $drive (removed $gone old there)."
        } catch { Write-Log "NOT copied to Google Drive ($drive): $($_.Exception.Message)" }
    } else {
        Write-Log "No Google Drive folder on this PC: the backup is only on D:. Install Google Drive for desktop to keep a copy off this PC."
    }
}
catch {
    Get-ChildItem $Dir -Filter '*.part' -ErrorAction SilentlyContinue | Remove-Item -Force
    Write-Log "FAILED: $($_.Exception.Message)"
    exit 1
}
