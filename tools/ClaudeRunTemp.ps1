# Helpers for the Claude Code run-temp lifecycle, dot-sourced by
# tools/Invoke-ClaudeCodeRun.ps1.
#
# These functions are kept in a separate file so the process-tree identity and
# run-temp safety rules can be exercised by tools/tests/Test-CleanupTools.ps1
# without launching Claude Code.
#
# Identity rule: a process identity is (PID, real Process.StartTime).  A PID
# alone is never treated as an identity: after PID reuse the old identity is
# provably gone, and a live PID with an unreadable/absent start time proves
# nothing and must retain the directory.

function ConvertTo-UtcTime {
    <#
    Normalize a reported start time to UTC.  PowerShell 7's ConvertFrom-Json
    turns an ISO-8601 string into a [datetime] automatically; coercing that back
    with [string] would reformat it in the local culture and drop the timezone
    marker, which silently shifts the comparison by the machine's UTC offset.
    #>
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetimeoffset]) { return $Value.UtcDateTime }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    $text = [string]$Value
    if ([string]::IsNullOrWhiteSpace($text) -or $text -eq "UNKNOWN") { return $null }
    return ([datetime]$text).ToUniversalTime()
}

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

function Get-ProcessIdentityState {
    <#
    Classify one recorded identity:
      gone    -- the PID is absent, or a different process now owns the PID
                 (start time differs beyond the 2 s format tolerance);
      alive   -- the same process is still running;
      unknown -- the PID is live but the recorded identity is missing, damaged
                 or cannot be read, so "gone" cannot be proven.
    #>
    param([int]$ProcessId, $StartedAt)
    if ($ProcessId -le 0) { return "invalid" }
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $process) { return "gone" }
    $recorded = $null
    try {
        $recorded = ConvertTo-UtcTime -Value $StartedAt
    } catch {
        return "unknown"
    }
    if ($null -eq $recorded) { return "unknown" }
    try {
        $actual = $process.StartTime.ToUniversalTime()
    } catch {
        return "unknown"
    }
    if ([math]::Abs(($actual - $recorded).TotalSeconds) -gt 2) { return "gone" }
    return "alive"
}

function Test-ProcessGone {
    <# Backwards-compatible predicate used by older call sites and fixtures. #>
    param([int]$ProcessId, $StartTimeIso)
    return ((Get-ProcessIdentityState -ProcessId $ProcessId -StartedAt $StartTimeIso) -eq "gone")
}

function Get-ProcessSnapshot {
    <#
    One snapshot of the process table (PID, parent PID, creation time).  A query
    failure throws; it must never be converted into an empty process list.
    #>
    $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop |
        Select-Object ProcessId, ParentProcessId, CreationDate)
    return , $rows
}

function New-ProcessIdentity {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $null }
    $startedAt = Get-RealStartTime -ProcessId $ProcessId
    if (-not $startedAt) { $startedAt = "UNKNOWN" }
    return @{ pid = $ProcessId; started_at = $startedAt }
}

function Get-DescendantIdentities {
    <#
    Every observable descendant of RootPid in one snapshot, as identities with
    real start times.  Descendants of exited intermediate processes can be
    reparented by Windows, so a single snapshot only proves the descendants
    reachable through the recorded parent links at that moment; the wrapper
    samples repeatedly and accumulates identities.
    #>
    param([int]$RootPid, [object[]]$Snapshot)
    $children = @{}
    foreach ($row in @($Snapshot)) {
        $parentId = 0
        $childId = 0
        [void][int]::TryParse([string]$row.ParentProcessId, [ref]$parentId)
        [void][int]::TryParse([string]$row.ProcessId, [ref]$childId)
        if ($parentId -le 0 -or $childId -le 0) { continue }
        if (-not $children.ContainsKey($parentId)) {
            $children[$parentId] = New-Object System.Collections.Generic.List[int]
        }
        $children[$parentId].Add($childId)
    }
    $identities = New-Object System.Collections.Generic.List[object]
    $seen = @{}
    $queue = New-Object System.Collections.Generic.Queue[int]
    $queue.Enqueue($RootPid)
    $seen[$RootPid] = $true
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        if (-not $children.ContainsKey($current)) { continue }
        foreach ($childId in $children[$current]) {
            if ($seen.ContainsKey($childId)) { continue }
            $seen[$childId] = $true
            $identity = New-ProcessIdentity -ProcessId $childId
            if ($null -ne $identity) { $identities.Add($identity) }
            $queue.Enqueue($childId)
        }
    }
    return $identities.ToArray()
}

function Merge-ProcessIdentities {
    <#
    Accumulate identities for a whole run.  Same PID with a different start time
    is a different identity (PID reuse); duplicates of the same (pid, start) are
    ignored.  Returns the number of newly added identities.
    #>
    param($Existing, [object[]]$New)
    $keySet = @{}
    # Enumerate the generic list directly: wrapping it in @() hits a PowerShell
    # overload-resolution bug ("Argument types do not match") on List[object].
    if ($null -ne $Existing) {
        foreach ($identity in $Existing) {
            $keySet[([string]$identity.pid + "|" + [string]$identity.started_at)] = $true
        }
    }
    $added = 0
    if ($null -eq $New) { return 0 }
    foreach ($identity in $New) {
        if ($null -eq $identity) { continue }
        $key = [string]$identity.pid + "|" + [string]$identity.started_at
        if ($keySet.ContainsKey($key)) { continue }
        $keySet[$key] = $true
        $Existing.Add($identity)
        $added++
    }
    return $added
}

function ConvertFrom-RunMetadata {
    <#
    Parse run.json into wrapper/claude identities plus the descendant identity
    list.  Returns Valid=False (with reasons) for anything that cannot be
    interpreted; callers must retain the directory in that case.

    Compatibility: the legacy ``extra_pids`` form is an array of integers.  A
    legacy entry can only prove "the PID is absent"; a live PID with no recorded
    start time is treated as an unknown identity.
    #>
    param([string]$MetadataPath)
    $result = @{
        Valid = $false
        Reasons = New-Object System.Collections.Generic.List[string]
        Wrapper = $null
        Claude = $null
        Descendants = New-Object System.Collections.Generic.List[object]
        DescendantsComplete = $true
    }
    if (-not (Test-Path -LiteralPath $MetadataPath)) {
        $result.Reasons.Add("metadata_missing")
        return $result
    }
    try {
        $raw = Get-Content -LiteralPath $MetadataPath -Raw
    } catch {
        $result.Reasons.Add("metadata_unreadable")
        return $result
    }
    try {
        $record = $raw | ConvertFrom-Json
    } catch {
        $result.Reasons.Add("metadata_unreadable")
        return $result
    }
    if ($null -eq $record -or $record -isnot [pscustomobject]) {
        $result.Reasons.Add("metadata_invalid")
        return $result
    }

    $wrapperId = 0
    if (-not [int]::TryParse([string]$record.wrapper_pid, [ref]$wrapperId) -or $wrapperId -le 0) {
        $result.Reasons.Add("metadata_invalid:wrapper_pid")
        return $result
    }
    $result.Wrapper = @{ pid = $wrapperId; started_at = $record.wrapper_started_at }

    $claudeId = 0
    if ($record.PSObject.Properties.Name -contains "claude_pid") {
        if (-not [int]::TryParse([string]$record.claude_pid, [ref]$claudeId) -or $claudeId -lt 0) {
            $result.Reasons.Add("metadata_invalid:claude_pid")
            return $result
        }
    }
    if ($claudeId -gt 0) {
        $result.Claude = @{ pid = $claudeId; started_at = $record.claude_started_at }
    }

    if ($record.PSObject.Properties.Name -contains "descendants_complete") {
        if ($record.descendants_complete -isnot [bool]) {
            $result.Reasons.Add("metadata_invalid:descendants_complete")
            return $result
        }
        $result.DescendantsComplete = [bool]$record.descendants_complete
    }

    if ($record.PSObject.Properties.Name -contains "extra_pids") {
        $extra = $record.extra_pids
        if ($null -ne $extra) {
            if ($extra -isnot [System.Array]) {
                $result.Reasons.Add("metadata_invalid:extra_pids")
                return $result
            }
            foreach ($entry in $extra) {
                if ($entry -is [int] -or $entry -is [long]) {
                    $legacyPid = [int]$entry
                    if ($legacyPid -le 0) {
                        $result.Reasons.Add("metadata_invalid:legacy_pid")
                        return $result
                    }
                    $result.Descendants.Add(@{ pid = $legacyPid; started_at = $null })
                    continue
                }
                if ($entry -isnot [pscustomobject]) {
                    $result.Reasons.Add("metadata_invalid:extra_pid_entry")
                    return $result
                }
                $entryPid = 0
                if (-not $entry.PSObject.Properties.Name.Contains("pid") -or
                    -not [int]::TryParse([string]$entry.pid, [ref]$entryPid) -or
                    $entryPid -le 0) {
                    $result.Reasons.Add("metadata_invalid:extra_pid")
                    return $result
                }
                $startedAt = $null
                if ($entry.PSObject.Properties.Name.Contains("started_at")) {
                    $startedAt = $entry.started_at
                    if ($null -ne $startedAt -and
                        $startedAt -isnot [string] -and
                        $startedAt -isnot [datetime] -and
                        $startedAt -isnot [datetimeoffset]) {
                        # PowerShell 7's ConvertFrom-Json turns ISO timestamps
                        # into [datetime]; both shapes are valid, everything
                        # else is a damaged identity.
                        $result.Reasons.Add("metadata_invalid:extra_started_at")
                        return $result
                    }
                }
                $result.Descendants.Add(@{ pid = $entryPid; started_at = $startedAt })
            }
        }
    }

    $result.Valid = $true
    return $result
}

function Test-RunTempSafeToRemove {
    <#
    Decide whether a run directory may be removed.  Safe only when every
    recorded identity is provably gone, descendant sampling was complete, and
    (for the orphan sweep) the wrapper itself is gone too.

    -IncludeWrapper: check the recorded wrapper identity as well.  The current
    run's own finally block must not pass this switch: its wrapper is alive by
    definition.
    #>
    param([string]$MetadataPath, [switch]$IncludeWrapper)

    $reasons = New-Object System.Collections.Generic.List[string]
    $parsed = ConvertFrom-RunMetadata -MetadataPath $MetadataPath
    if (-not $parsed.Valid) {
        foreach ($reason in $parsed.Reasons) { $reasons.Add($reason) }
        return @{ Safe = $false; Reasons = $reasons.ToArray() }
    }
    if (-not $parsed.DescendantsComplete) {
        $reasons.Add("incomplete_process_sampling")
    }
    if ($IncludeWrapper -and $null -ne $parsed.Wrapper) {
        $state = Get-ProcessIdentityState -ProcessId $parsed.Wrapper.pid -StartedAt $parsed.Wrapper.started_at
        if ($state -eq "alive") { $reasons.Add("wrapper_alive:" + $parsed.Wrapper.pid) }
        elseif ($state -eq "unknown") { $reasons.Add("wrapper_unknown:" + $parsed.Wrapper.pid) }
        elseif ($state -eq "invalid") { $reasons.Add("wrapper_invalid:" + $parsed.Wrapper.pid) }
    }
    if ($null -ne $parsed.Claude) {
        $state = Get-ProcessIdentityState -ProcessId $parsed.Claude.pid -StartedAt $parsed.Claude.started_at
        if ($state -eq "alive") { $reasons.Add("claude_alive:" + $parsed.Claude.pid) }
        elseif ($state -eq "unknown") { $reasons.Add("claude_unknown:" + $parsed.Claude.pid) }
        elseif ($state -eq "invalid") { $reasons.Add("claude_invalid:" + $parsed.Claude.pid) }
    }
    foreach ($identity in $parsed.Descendants) {
        $state = Get-ProcessIdentityState -ProcessId $identity.pid -StartedAt $identity.started_at
        if ($state -eq "alive") { $reasons.Add("descendant_alive:" + $identity.pid) }
        elseif ($state -eq "unknown") { $reasons.Add("descendant_unknown:" + $identity.pid) }
        elseif ($state -eq "invalid") { $reasons.Add("descendant_invalid:" + $identity.pid) }
    }
    return @{ Safe = ($reasons.Count -eq 0); Reasons = $reasons.ToArray() }
}

function Remove-OrphanRunTemps {
    <#
    Sweep previous runs' temp directories.  A directory is removed only when
    every recorded process identity (wrapper, Claude child and observed
    descendants) is provably gone and descendant sampling was complete.
    Metadata-damaged, unverifiable and file-locked directories are retained and
    reported, never force-deleted.
    #>
    param([string]$TempBase, [string]$CurrentRunTemp)
    if (-not (Test-Path -LiteralPath $TempBase)) { return }
    foreach ($directory in (Get-ChildItem -LiteralPath $TempBase -Directory -ErrorAction SilentlyContinue)) {
        if ($directory.FullName -eq $CurrentRunTemp) { continue }
        $metadataPath = Join-Path $directory.FullName "run.json"
        $gate = Test-RunTempSafeToRemove -MetadataPath $metadataPath -IncludeWrapper
        if (-not $gate.Safe) {
            Write-Warning ("ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=" + ($gate.Reasons -join ","))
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