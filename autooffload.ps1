<#
.SYNOPSIS
    Poll a directory and copy stable acquisitions to a destination, optionally
    converting vendor formats DIA-NN cannot read on Linux to .mzML.
.DESCRIPTION
    A file is considered stable when its size is unchanged between two consecutive
    polls and its mtime is at least $FileStableSecs seconds old (same criterion as autodiann).
    A folder acquisition (Bruker or Agilent *.d, Waters *.raw) is judged by the
    total size and newest mtime of the files inside it, and a Sciex .wiff/.wiff2
    together with its .wiff.scan file. Copies go to a temporary name and are
    renamed when complete. Other folders are not copied.

    With -Convert (or -MsConvert <path>), ProteoWizard msconvert turns Sciex
    .wiff/.wiff2, Agilent .d and Waters .raw acquisitions into centroided .mzML
    with the settings DIA-NN asks for (32-bit, indexed, vendor peak picking as the
    first filter), and copies the .mzML instead. Thermo .raw and Bruker timsTOF .d
    are always copied as they are: DIA-NN reads them directly. A conversion that
    fails is retried at the next poll; after 3 failures the acquisition is listed
    in <dest>\.autooffload_state\failed_conversions.txt and left alone.
    Sciex ZT Scan DIA and Scanning SWATH data cannot be searched from .mzML.

    State is kept in <dest>\.autooffload_state\. Restarting skips already-copied files.
.PARAMETER Arg1
    Destination directory (one-argument form), or source directory (two-argument form).
.PARAMETER Arg2
    Destination directory when source is given explicitly.
.PARAMETER Convert
    Convert vendor formats to .mzML with msconvert, found on PATH or in the usual
    ProteoWizard install folders.
.PARAMETER MsConvert
    Path to msconvert.exe; implies -Convert.
.PARAMETER DryRun
    Log what would be copied or converted (with the msconvert command), without
    doing it or recording anything as copied.
.EXAMPLE
    .\autooffload.ps1 D:\dest
    .\autooffload.ps1 C:\src D:\dest
    .\autooffload.ps1 C:\src \\server\share\raw -Convert
    .\autooffload.ps1 C:\src D:\dest -MsConvert "C:\Program Files\ProteoWizard\msconvert.exe" -DryRun
    powershell -ExecutionPolicy Bypass -File autooffload.ps1 D:\dest
#>
param(
    [Parameter(Mandatory=$true,  Position=0)] [string]$Arg1,
    [Parameter(Mandatory=$false, Position=1)] [string]$Arg2,
    [switch]$Convert,
    [string]$MsConvert,
    [switch]$DryRun
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

$PollInterval   = 60   # seconds between directory scans
$FileStableSecs = 60   # minimum mtime age in seconds before a file is copied;
                       # set to at least $PollInterval to guarantee one stable-size check
$MaxConvertTries = 3   # conversion attempts before an acquisition is given up on

# msconvert options DIA-NN asks for: 32-bit binary encoding, index written
# (msconvert's default), no compression, vendor peak picking as the first filter.
$MsConvertArgs = @('--mzML', '--32', '--filter', 'peakPicking vendor msLevel=1-')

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

# ---------------------------------------------------------------------------
# msconvert
# ---------------------------------------------------------------------------

function Find-MsConvert {
    $cmd = Get-Command msconvert.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $roots = @($env:ProgramFiles, ${env:ProgramFiles(x86)},
               (Join-Path $env:LOCALAPPDATA 'Apps')) | Where-Object { $_ }
    foreach ($root in $roots) {
        $hit = Get-ChildItem -Path (Join-Path $root 'ProteoWizard*') -Filter msconvert.exe `
                   -Recurse -ErrorAction SilentlyContinue |
               Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($hit) { return $hit.FullName }
    }
    return $null
}

$MsConvertExe = $null
if ($MsConvert) {
    if (-not (Test-Path -LiteralPath $MsConvert -PathType Leaf)) {
        Write-Error "msconvert not found: $MsConvert"
        exit 1
    }
    $MsConvertExe = [System.IO.Path]::GetFullPath($MsConvert)
} elseif ($Convert) {
    $MsConvertExe = Find-MsConvert
    if (-not $MsConvertExe) {
        Write-Error ("msconvert.exe not found on PATH or under ProteoWizard in Program Files " +
                     "or %LOCALAPPDATA%\Apps. Install ProteoWizard, or give its path with -MsConvert.")
        exit 1
    }
}

if (-not $DryRun) { New-Item -ItemType Directory -Force -Path $Dest | Out-Null }

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

$StateDir     = Join-Path $Dest ".autooffload_state"
$CopiedList   = Join-Path $StateDir "copied_files.txt"
$SizeSnapshot = Join-Path $StateDir "file_sizes.txt"
$FailedList   = Join-Path $StateDir "failed_conversions.txt"

if (-not $DryRun) {
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    foreach ($f in $CopiedList, $SizeSnapshot, $FailedList) {
        if (-not (Test-Path $f)) { New-Item -ItemType File -Path $f | Out-Null }
    }
}

$ConvertTries = @{}   # source path -> failed conversion attempts this session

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
            if ($parts.Count -eq 2) { $map[$parts[0]] = $parts[1] }
        }
    }
    $map
}

function Write-Snapshot($Path, [hashtable]$Map) {
    if ($DryRun) { return }
    $Map.GetEnumerator() |
        ForEach-Object { "$($_.Key)`t$($_.Value)" } |
        Set-Content $Path
}

function Read-Set($Path) {
    $set = @{}
    if (Test-Path $Path) {
        foreach ($line in Get-Content $Path) {
            $line = $line.Trim()
            if ($line) { $set[$line] = $true }
        }
    }
    $set
}

# What an item in the source directory is, and what to do with it:
#   copy     copied as it is (Thermo .raw, Bruker timsTOF .d, .mzML, other files)
#   convert  a vendor format DIA-NN on Linux cannot read: converted when
#            msconvert is available, otherwise copied as it is
#   skip     not copied on its own (.wiff.scan goes with its .wiff; other folders)
function Get-Action($Item) {
    $name = $Item.Name.ToLowerInvariant()
    if ($Item.PSIsContainer) {
        if ($name.EndsWith('.d')) {
            if (Test-Path -LiteralPath (Join-Path $Item.FullName 'analysis.tdf')) { return 'copy' }
            return 'convert'                       # Agilent
        }
        if ($name.EndsWith('.raw')) { return 'convert' }   # Waters
        return 'skip'
    }
    if ($name.EndsWith('.wiff.scan')) { return 'skip' }
    if ($name.EndsWith('.wiff') -or $name.EndsWith('.wiff2')) { return 'convert' }
    return 'copy'
}

# The .wiff.scan file holding a Sciex .wiff/.wiff2's spectra, if present.
function Get-WiffScan($Item) {
    $base = [System.IO.Path]::GetFileNameWithoutExtension($Item.FullName)
    foreach ($n in @("$base.wiff.scan", "$($Item.Name).scan")) {
        $p = Join-Path $Item.DirectoryName $n
        if (Test-Path -LiteralPath $p -PathType Leaf) { return Get-Item -LiteralPath $p }
    }
    return $null
}

# "<size> <newest mtime ticks>" of an acquisition: a file (with a .wiff's scan
# file), or every file inside a folder.
function Get-ItemState($Item) {
    if ($Item.PSIsContainer) {
        $files = @(Get-ChildItem -LiteralPath $Item.FullName -File -Recurse -ErrorAction SilentlyContinue)
    } else {
        $files = @($Item)
        $n = $Item.Name.ToLowerInvariant()
        if ($n.EndsWith('.wiff') -or $n.EndsWith('.wiff2')) {
            $scan = Get-WiffScan $Item
            if ($scan) { $files += $scan }
        }
    }
    $size = [long]0
    $newest = [datetime]::MinValue
    foreach ($f in $files) {
        $size += $f.Length
        if ($f.LastWriteTime -gt $newest) { $newest = $f.LastWriteTime }
    }
    [PSCustomObject]@{ Size = $size; Newest = $newest; Key = "$size $($newest.Ticks)" }
}

function Get-StableItems($Src, [hashtable]$Snapshot) {
    $now         = Get-Date
    $newSnapshot = @{}
    $stable      = @()

    foreach ($item in Get-ChildItem -LiteralPath $Src) {
        if ((Get-Action $item) -eq 'skip') { continue }
        $state = Get-ItemState $item
        if ($state.Size -eq 0) { continue }
        $path = $item.FullName
        $newSnapshot[$path] = $state.Key
        $age = ($now - $state.Newest).TotalSeconds
        if ($Snapshot.ContainsKey($path) -and
            $Snapshot[$path] -eq $state.Key -and
            $age -ge $FileStableSecs) {
            $stable += $item
        }
    }

    [PSCustomObject]@{ Stable = $stable; Snapshot = $newSnapshot }
}

# Copy a file or folder to $Dest under a temporary name, then rename it.
function Copy-Acquisition($Item) {
    $destPath = Join-Path $Dest $Item.Name
    $tmp      = "$destPath.tmp"
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
    if ($Item.PSIsContainer) {
        Copy-Item -LiteralPath $Item.FullName -Destination $tmp -Recurse -Force
    } else {
        Copy-Item -LiteralPath $Item.FullName -Destination $tmp -Force
        (Get-Item -LiteralPath $tmp).LastWriteTime = $Item.LastWriteTime
    }
    if (Test-Path -LiteralPath $destPath) { Remove-Item -LiteralPath $destPath -Recurse -Force }
    Move-Item -LiteralPath $tmp -Destination $destPath
}

# Convert an acquisition with msconvert into a local temporary folder, then copy
# each .mzML it wrote (a multi-sample .wiff gives one per sample) to $Dest.
function Convert-Acquisition($Item) {
    $work = Join-Path ([System.IO.Path]::GetTempPath()) ("autooffload_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $work | Out-Null
    try {
        $cmdArgs = @($Item.FullName) + $MsConvertArgs + @('-o', $work)
        Write-Log "msconvert: `"$MsConvertExe`" $(($cmdArgs | ForEach-Object { "`"$_`"" }) -join ' ')"
        $out = & $MsConvertExe @cmdArgs 2>&1
        $rc = $LASTEXITCODE
        foreach ($line in $out) { Write-Host "    $line" }
        if ($rc -ne 0) { throw "msconvert exited with code $rc" }
        $made = @(Get-ChildItem -LiteralPath $work -Filter *.mzML -File)
        if ($made.Count -eq 0) { throw "msconvert wrote no .mzML" }
        foreach ($m in $made) {
            $destPath = Join-Path $Dest $m.Name
            $tmp = "$destPath.tmp"
            Copy-Item -LiteralPath $m.FullName -Destination $tmp -Force
            if (Test-Path -LiteralPath $destPath) { Remove-Item -LiteralPath $destPath -Force }
            Move-Item -LiteralPath $tmp -Destination $destPath
            Write-Log "  wrote $($m.Name)"
        }
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

Write-Log "Starting.  SRC=$Src  DEST=$Dest"
Write-Log "PollInterval=${PollInterval}s  FileStableSecs=${FileStableSecs}s"
if ($MsConvertExe) {
    Write-Log "Converting Sciex .wiff/.wiff2, Agilent .d and Waters .raw to .mzML with $MsConvertExe"
} else {
    Write-Log "No conversion (use -Convert or -MsConvert): Sciex, Agilent and Waters data are copied as they are; autodiann cannot search them without .mzML."
}
if ($DryRun) { Write-Log "Dry run: nothing is copied, converted or recorded." }

$snapshot = Read-Snapshot $SizeSnapshot
$warned = @{}
$dryDone = @{}   # dry run: items already reported

try {
    while ($true) {
        $result   = Get-StableItems $Src $snapshot
        $snapshot = $result.Snapshot
        Write-Snapshot $SizeSnapshot $snapshot

        $copied = Read-Set $CopiedList
        $failed = Read-Set $FailedList

        foreach ($item in $result.Stable) {
            $f = $item.FullName
            if ($copied.ContainsKey($f) -or $failed.ContainsKey($f) -or $dryDone.ContainsKey($f)) { continue }
            $name    = $item.Name
            $convert = ((Get-Action $item) -eq 'convert') -and $MsConvertExe
            if ($DryRun) {
                if ($convert) {
                    Write-Log "Would convert $name : `"$MsConvertExe`" `"$f`" $($MsConvertArgs -join ' ') -o <temp>"
                } else {
                    Write-Log "Would copy $name"
                }
                $dryDone[$f] = $true
                continue
            }
            try {
                if ($convert) {
                    Write-Log "Converting $name ..."
                    Convert-Acquisition $item
                } else {
                    if ((Get-Action $item) -eq 'convert' -and -not $warned.ContainsKey($f)) {
                        Write-Log "NOTE: $name is a vendor format autodiann cannot search; copying it as it is."
                        $warned[$f] = $true
                    }
                    Write-Log "Copying $name ..."
                    Copy-Acquisition $item
                    $scan = $null
                    if (-not $item.PSIsContainer) { $scan = Get-WiffScan $item }
                    if ($scan -and ($name.ToLowerInvariant() -match '\.wiff2?$')) { Copy-Acquisition $scan }
                }
                Add-Content -LiteralPath $CopiedList -Value $f
                Write-Log "Done: $name"
            } catch {
                if ($convert) {
                    $n = 1 + [int]$ConvertTries[$f]
                    $ConvertTries[$f] = $n
                    if ($n -ge $MaxConvertTries) {
                        Write-Log "WARNING: conversion of ${name} failed $n times: $_ — giving up (listed in $FailedList)."
                        Add-Content -LiteralPath $FailedList -Value $f
                    } else {
                        Write-Log "WARNING: conversion of ${name} failed: $_ — will retry next poll ($n of $MaxConvertTries)."
                    }
                } else {
                    Write-Log "WARNING: copy failed for ${name}: $_ — will retry next poll."
                }
                $tmp = (Join-Path $Dest $name) + ".tmp"
                if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }
            }
        }

        Start-Sleep -Seconds $PollInterval
    }
} finally {
    Write-Log "Interrupted. Exiting."
}
