# Off-server copy of the VPS database backups: downloads every nightly dump the VPS has that this PC does not,
# checks each one (SHA-256 must match the VPS), keeps the newest 14. Daily from Task Scheduler ("AEE VPS backup copy").
# Can also be run by hand:
#   powershell -ExecutionPolicy Bypass -File D:\Ims_automations\scripts\pull-vps-backup.ps1
# Needs the "aee-vps-backup" entry in %USERPROFILE%\.ssh\config. That key can only list / sum / get the dumps
# (forced command /usr/local/bin/aee-backup-serve on the VPS), nothing else.
# Restore one on the VPS (replaces the database contents; ask before doing this on real data):
#   docker exec -i aee-db-1 pg_restore -U quote -d quotations --clean --if-exists < aee-YYYYMMDD-HHMM.dump

$ErrorActionPreference = 'Stop'
$Ssh  = 'C:\Windows\System32\OpenSSH\ssh.exe'
$Host_ = 'aee-vps-backup'
$Dir  = 'D:\Ims_automations_backups\vps-db'
$Log  = Join-Path $Dir 'copy.log'
$Keep = 14
$NamePattern = '^aee-\d{8}-\d{4}\.dump$'

New-Item -ItemType Directory -Force $Dir | Out-Null
function Write-Log($msg) { Add-Content -Path $Log -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg) -Encoding utf8 }

try {
    # -n: no keyboard input (without it the Windows ssh client can hang waiting for it).
    $list = & $Ssh -n $Host_ list
    if ($LASTEXITCODE -ne 0) { throw "Could not list the VPS backups (ssh exit $LASTEXITCODE). Is the PC online / the VPS up?" }
    $remote = @($list | ForEach-Object { "$_".Trim() } | Where-Object { $_ -match $NamePattern } | Sort-Object)
    if ($remote.Count -eq 0) { throw "The VPS has no backups at all." }

    # Only the newest $Keep are wanted here; older ones the VPS still has are skipped.
    $wanted = $remote | Select-Object -Last $Keep
    $got = 0
    foreach ($name in $wanted) {
        $dest = Join-Path $Dir $name
        if (Test-Path $dest) { continue }
        $tmp = "$dest.part"
        # cmd's ">" keeps the bytes as they are (a PowerShell pipe would change a binary file).
        cmd.exe /d /s /c "`"$Ssh`" -n $Host_ get $name > `"$tmp`""
        if ($LASTEXITCODE -ne 0) { throw "Download of $name failed (exit $LASTEXITCODE)." }
        $want = ("" + (& $Ssh -n $Host_ sum $name)).Trim().ToLower()
        $have = (Get-FileHash -Algorithm SHA256 $tmp).Hash.ToLower()
        if ($want -notmatch '^[0-9a-f]{64}$' -or $want -ne $have) { throw "$name arrived damaged (checksum differs); not kept." }
        Rename-Item $tmp $name
        $got++
        Write-Log ("Copied {0} ({1} MB, checksum OK)" -f $name, [math]::Round((Get-Item $dest).Length / 1MB, 2))
    }

    $removed = 0
    Get-ChildItem $Dir -Filter 'aee-*.dump' | Where-Object { $_.Name -match $NamePattern } | Sort-Object Name -Descending |
        Select-Object -Skip $Keep | ForEach-Object { Remove-Item $_.FullName -Force; $removed++ }

    # The VPS makes one every night at 02:30: warn when the newest is more than 2 days old.
    $newest = $remote[-1]
    $stamp = [datetime]::ParseExact($newest.Substring(4, 13), 'yyyyMMdd-HHmm', $null)
    $late = if (((Get-Date) - $stamp).TotalHours -gt 48) { " WARNING: the newest VPS backup is from $($stamp.ToString('yyyy-MM-dd HH:mm')); the nightly backup on the VPS may have stopped." } else { "" }
    Write-Log "OK: $got new, $removed old removed, newest $newest.$late"
}
catch {
    Get-ChildItem $Dir -Filter '*.part' -ErrorAction SilentlyContinue | Remove-Item -Force
    Write-Log "FAILED: $($_.Exception.Message)"
    exit 1
}
