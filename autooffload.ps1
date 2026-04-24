<#
.SYNOPSIS
    Poll a directory and copy stable files to a destination.
.DESCRIPTION
    A file is considered stable when its size is unchanged between two consecutive
    polls and its mtime is at least $FileStableSecs seconds old (same criterion as autodiann).
    State is kept in <dest>\.autooffload_state\. Restarting skips already-copied files.
.PARAMETER Arg1
    Destination directory (one-argument form), or source directory (two-argument form).
.PARAMETER Arg2
    Destination directory when source is given explicitly.
.EXAMPLE
    .\autooffload.ps1 D:\dest
    .\autooffload.ps1 C:\src D:\dest
    powershell -ExecutionPolicy Bypass -File autooffload.ps1 D:\dest
#>
param(
    [Parameter(Mandatory=$true,  Position=0)] [string]$Arg1,
    [Parameter(Mandatory=$false, Position=1)] [string]$Arg2
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

$PollInterval   = 60   # seconds between directory scans
$FileStableSecs = 60   # minimum mtime age in seconds before a file is copied;
                       # set to at least $PollInterval to guarantee one stable-size check

# ---------------------------------------------------------------------------
# Resolve src / dest
# ---------------------------------------------------------------------------

if ($Arg2) {
    $Src  = $Arg1
    $Dest = $Arg2
} else {
    $Src  = (Get-Location).Path
    $Dest = $Arg1
}

$Src  = [System.IO.Path]::GetFullPath($Src)
$Dest = [System.IO.Path]::GetFullPath($Dest)

if (-not (Test-Path -LiteralPath $Src -PathType Container)) {
    Write-Error "Source directory not found: $Src"
    exit 1
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

$StateDir     = Join-Path $Dest ".autooffload_state"
$CopiedList   = Join-Path $StateDir "copied_files.txt"
$SizeSnapshot = Join-Path $StateDir "file_sizes.txt"

New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
foreach ($f in $CopiedList, $SizeSnapshot) {
    if (-not (Test-Path $f)) { New-Item -ItemType File -Path $f | Out-Null }
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

function Write-Log($Message) {
    Write-Host "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message"
}

function Read-Snapshot($Path) {
    $map = @{}
    if (Test-Path $Path) {
        foreach ($line in Get-Content $Path) {
            $parts = $line -split "`t", 2
            if ($parts.Count -eq 2) { $map[$parts[0]] = [long]$parts[1] }
        }
    }
    $map
}

function Write-Snapshot($Path, [hashtable]$Map) {
    $Map.GetEnumerator() |
        ForEach-Object { "$($_.Key)`t$($_.Value)" } |
        Set-Content $Path
}

function Read-CopiedSet($Path) {
    $set = @{}
    if (Test-Path $Path) {
        foreach ($line in Get-Content $Path) {
            $line = $line.Trim()
            if ($line) { $set[$line] = $true }
        }
    }
    $set
}

function Get-StableFiles($Src, [hashtable]$Snapshot) {
    $now         = Get-Date
    $newSnapshot = @{}
    $stable      = @()

    foreach ($file in Get-ChildItem -LiteralPath $Src -File) {
        $path = $file.FullName
        $size = $file.Length
        if ($size -eq 0) { continue }
        $age  = ($now - $file.LastWriteTime).TotalSeconds
        $newSnapshot[$path] = $size
        if ($Snapshot.ContainsKey($path) -and
            $Snapshot[$path] -eq $size -and
            $age -ge $FileStableSecs) {
            $stable += $path
        }
    }

    [PSCustomObject]@{ Stable = $stable; Snapshot = $newSnapshot }
}

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

Write-Log "Starting.  SRC=$Src  DEST=$Dest"
Write-Log "PollInterval=${PollInterval}s  FileStableSecs=${FileStableSecs}s"

$snapshot = Read-Snapshot $SizeSnapshot

try {
    while ($true) {
        $result   = Get-StableFiles $Src $snapshot
        $snapshot = $result.Snapshot
        Write-Snapshot $SizeSnapshot $snapshot

        $copied = Read-CopiedSet $CopiedList

        foreach ($f in $result.Stable) {
            if ($copied.ContainsKey($f)) { continue }
            $name     = Split-Path $f -Leaf
            $destFile = Join-Path $Dest $name
            $tmp      = "$destFile.tmp"
            Write-Log "Copying $name ..."
            try {
                Copy-Item -LiteralPath $f -Destination $tmp -Force
                (Get-Item $tmp).LastWriteTime = (Get-Item -LiteralPath $f).LastWriteTime
                if (Test-Path -LiteralPath $destFile) { Remove-Item -LiteralPath $destFile -Force }
                Move-Item -LiteralPath $tmp -Destination $destFile
                Add-Content -LiteralPath $CopiedList -Value $f
                Write-Log "Done: $name"
            } catch {
                Write-Log "WARNING: copy failed for ${name}: $_ — will retry next poll."
                if (Test-Path $tmp) { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }
            }
        }

        Start-Sleep -Seconds $PollInterval
    }
} finally {
    Write-Log "Interrupted. Exiting."
}
