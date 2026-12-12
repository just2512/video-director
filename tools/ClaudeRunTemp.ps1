# Helpers for the Claude Code run-temp lifecycle, dot-sourced by
# tools/Invoke-ClaudeCodeRun.ps1.
#
# These functions are kept in a separate file so the orphan-temp safety rules can
# be exercised by tools/tests/Test-CleanupTools.ps1 without launching Claude Code.

function Get-RealStartTime {
    <#
    Return the recorded real start time of a process as an ISO-8601 UTC string,
    or $null when the process no longer exists or exposes no start time.  A
    never-started and an exited process both produce $null; a run directory that
    carries $null cannot be proven dead by start time and is therefore retained.
    #>
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $null }
    try {
        $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $process) { return $null }
        return $process.StartTime.ToUniversalTime().ToString("o")
    } catch {
        return $null
    }
}

function ConvertTo-UtcTime {
    <#
    Normalize a reported start time to UTC.  PowerShell 7's ConvertFrom-Json
    turns an ISO-8601 string into a [datetime] automatically; coercing that back
    with [string] would reformat it in the local culture and drop the timezone
    marker, which silently shifts the comparison by the machine's UTC offset.
    Accept every shape the reader can legitimately see.
    #>
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetimeoffset]) { return $Value.UtcDateTime }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    $text = [string]$Value
    if ([string]::IsNullOrWhiteSpace($text)) { return $null }
    return ([datetime]$text).ToUniversalTime()
}

function Test-ProcessGone {
    <#
    True only when this exact process identity is provably gone.  An absent PID
    counts as gone; a live PID counts as gone only when the recorded start time
    differs by more than the 2 s format tolerance (PID reuse by a different
    process, or a restarted one).  A live PID with no usable recorded start time
    is never assumed gone.
    #>
    param([int]$ProcessId, $StartTimeIso)
    if ($ProcessId -le 0) { return $true }
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $true }
    $recorded = $null
    try {
        $recorded = ConvertTo-UtcTime -Value $StartTimeIso
    } catch {
        return $false
    }
    if ($null -eq $recorded) { return $false }
    try {
        $actual = $process.StartTime.ToUniversalTime()
        # A 2s tolerance absorbs clock/format overhead between writes.
        if ([math]::Abs(($actual - $recorded).TotalSeconds) -gt 2) { return $true }
    } catch {
        return $false
    }
    return $false
}

function Get-DescendantProcessIds {
    <#
    Best-effort descendant snapshot: the Claude launcher may be a shim, so a
    nested process can outlive the recorded direct child.  A snapshot failure is
    not fatal; it only means the orphan check has fewer identities to test.
    #>
    param([int]$ParentId)
    if ($ParentId -le 0) { return @() }
    try {
        $rows = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$ParentId" -ErrorAction SilentlyContinue)
        $ids = New-Object System.Collections.Generic.List[int]
        foreach ($row in $rows) {
            if ($null -ne $row -and $row.ProcessId -ne $PID -and $row.ProcessId -ne $ParentId) {
                $ids.Add([int]$row.ProcessId)
            }
        }
        return $ids
    } catch {
        return @()
    }
}

function Remove-OrphanRunTemps {
    <#
    Sweep previous runs' temp directories.  A directory is removed only when
    every recorded process identity (wrapper, Claude child and observed
    descendants) is provably gone.  The wrapper and the child are checked
    independently: a dead wrapper never excuses a live child, and a live wrapper
    never blocks checking a dead child.  Metadata-damaged, unverifiable and
    file-locked directories are retained and reported, never force-deleted.
    #>
    param([string]$TempBase, [string]$CurrentRunTemp)
    if (-not (Test-Path -LiteralPath $TempBase)) { return }
    foreach ($directory in (Get-ChildItem -LiteralPath $TempBase -Directory -ErrorAction SilentlyContinue)) {
        if ($directory.FullName -eq $CurrentRunTemp) { continue }
        $metadataPath = Join-Path $directory.FullName "run.json"
        if (-not (Test-Path -LiteralPath $metadataPath)) {
            Write-Warning "ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=metadata_missing"
            continue
        }
        try {
            $record = Get-Content -LiteralPath $metadataPath -Raw | ConvertFrom-Json
        } catch {
            Write-Warning "ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=metadata_unreadable"
            continue
        }

        $identities = @(
            @{ Name = "wrapper"; Pid = [int]$record.wrapper_pid; Start = $record.wrapper_started_at }
        )
        $claudePid = [int]$record.claude_pid
        if ($claudePid -gt 0) {
            $identities += @{ Name = "claude"; Pid = $claudePid; Start = $record.claude_started_at }
        }
        foreach ($extra in @($record.extra_pids)) {
            $extraPid = 0
            if ([int]::TryParse([string]$extra, [ref]$extraPid) -and $extraPid -gt 0) {
                $identities += @{ Name = "descendant"; Pid = $extraPid; Start = $null }
            }
        }

        $live = @()
        foreach ($identity in $identities) {
            if (-not (Test-ProcessGone -ProcessId $identity.Pid -StartTimeIso $identity.Start)) {
                $live += "$($identity.Name):$($identity.Pid)"
            }
        }
        if ($live.Count -gt 0) {
            Write-Warning ("ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=process_still_running LIVING=" + ($live -join ","))
            continue
        }

        try {
            Remove-Item -LiteralPath $directory.FullName -Recurse -Force -ErrorAction Stop
            Write-Host "ORPHAN_TEMP_REMOVED=$($directory.Name)"
        } catch {
            Write-Warning "ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=$($_.Exception.Message)"
        }
    }
}