[CmdletBinding()]
param()

<#
.SYNOPSIS
Runs Claude Code inside an isolated temp directory and guarantees cleanup.

Guarantees enforced by this wrapper:

1.  TEMP/TMP/TMPDIR point at the run directory *before* any cleanup work runs, so
    nothing this wrapper, git or the branch cleanup script creates escapes the
    run temp, and they stay isolated for the whole wrapper lifetime -- including
    the post-run cleanup itself.  They are restored only after the post-run
    cleanup and the run-temp removal decision have both finished.
2.  run.json records the wrapper identity, the Claude child identity and every
    observed descendant identity as (PID, real Process.StartTime).  A PID alone
    is never an identity.  Descendants are sampled repeatedly while Claude runs
    so processes started later in the session still have a chance to be recorded.
3.  The current run directory is deleted only when every recorded descendant is
    provably gone (absent, or the PID now belongs to a different process); a live
    descendant, an unreadable identity or an incomplete process sample retains
    the directory and records TEMP_CLEANUP=RETAINED/UNKNOWN instead of PASS.
4.  Orphaned run directories from previous runs follow the same identity rules;
    a legacy integer ``extra_pids`` entry is trusted only for "PID is absent".
    Metadata-damaged, unverifiable and file-locked directories are retained and
    reported, never force-deleted.
5.  Branch cleanup and temp removal run in finally, so a crash or a killed
    wrapper still cleans up.

The orphan-safety helpers live in tools/ClaudeRunTemp.ps1 so they can be tested
without launching Claude Code.
#>
$ErrorActionPreference = "Stop"

$repoRoot = (& git rev-parse --show-toplevel 2>$null)
if (-not $repoRoot) { throw "Run this script from inside the video-director Git repository." }
$repoRoot = [System.IO.Path]::GetFullPath($repoRoot.Trim())

. (Join-Path $PSScriptRoot "ClaudeRunTemp.ps1")

$runId = (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
$tempBase = Join-Path ([System.IO.Path]::GetTempPath()) "video-director-claude-runs"
$runTemp = Join-Path $tempBase $runId

# --- Point temp at the run directory first, then do any work that writes. ----
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$oldTmpDir = $env:TMPDIR
$oldRunTemp = $env:VIDEO_DIRECTOR_RUN_TEMP
$oldPipeline = $env:VIDEO_DIRECTOR_RUN_PIPELINE

New-Item -ItemType Directory -Path $runTemp -Force | Out-Null

function Write-RunMetadata {
    param(
        [int]$ClaudePid,
        [object[]]$Identities = @(),
        [bool]$DescendantsComplete = $true,
        [int]$SampleFailures = 0
    )
    $extra = @()
    foreach ($identity in @($Identities)) {
        if ($null -eq $identity) { continue }
        $extra += [ordered]@{
            pid = [int]$identity.pid
            started_at = [string]$identity.started_at
        }
    }
    $payload = [ordered]@{
        run_id = $runId
        wrapper_pid = $PID
        wrapper_started_at = (Get-RealStartTime -ProcessId $PID)
        claude_pid = $ClaudePid
        claude_started_at = $(if ($ClaudePid -gt 0) { Get-RealStartTime -ProcessId $ClaudePid } else { $null })
        extra_pids = $extra
        descendants_complete = $DescendantsComplete
        descendant_sample_failures = $SampleFailures
        repository = $repoRoot
    }
    $payload | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runTemp "run.json") -Encoding UTF8
}

$cleanupScript = Join-Path $repoRoot "tools/cleanup_merged_local_branches.ps1"
$claudeExit = 0

# Isolate temp before anything writes, including the orphan sweep below.  The
# previous values are kept in variables only; the environment is restored in
# the finally block after post-run cleanup has completed.
$env:TEMP = $runTemp
$env:TMP = $runTemp
$env:TMPDIR = $runTemp
$env:VIDEO_DIRECTOR_RUN_TEMP = $runTemp

function Invoke-BranchCleanup {
    param([string]$Phase)
    Push-Location $repoRoot
    try {
        & git fetch origin --prune
        if ($LASTEXITCODE -ne 0) { throw "git fetch origin --prune failed ($LASTEXITCODE)" }
        & pwsh -NoProfile -ExecutionPolicy Bypass -File $cleanupScript -Remote origin -BaseRef refs/remotes/origin/main -Apply
        if ($LASTEXITCODE -ne 0) { throw "Merged local branch cleanup failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}

$claudeProcess = $null
$descendantIdentities = New-Object System.Collections.Generic.List[object]
$descendantsComplete = $true
$sampleFailures = 0
$lastMetadataWrite = Get-Date

function Take-ProcessSample {
    <# Returns $true when the snapshot query succeeded. #>
    param([int]$RootPid)
    $snapshot = $null
    try {
        $snapshot = Get-ProcessSnapshot
    } catch {
        return $false
    }
    $found = Get-DescendantIdentities -RootPid $RootPid -Snapshot $snapshot
    [void](Merge-ProcessIdentities -Existing $descendantIdentities -New $found)
    return $true
}

function Write-CurrentMetadata {
    Write-RunMetadata -ClaudePid $claudeProcess.Id `
        -Identities $descendantIdentities.ToArray() `
        -DescendantsComplete $descendantsComplete `
        -SampleFailures $sampleFailures
    $script:lastMetadataWrite = Get-Date
}

try {
    Write-Host "RUN_ID=$runId"
    Write-Host "RUN_TEMP=$runTemp"
    Write-Host "REPO=$repoRoot"

    Remove-OrphanRunTemps -TempBase $tempBase -CurrentRunTemp $runTemp

    # Required pre-run cleanup. A dirty current branch is preserved by the cleanup script.
    Invoke-BranchCleanup -Phase "pre"

    Write-RunMetadata -ClaudePid 0
    Write-Host "Starting Claude Code. TEMP/TMP/TMPDIR are isolated to the run directory."

    # Start Claude as a child process so its identity can be journalled and a
    # later run can prove this run's temp directory is safe to remove.
    $claudeProcess = Start-Process -FilePath "claude" -PassThru -NoNewWindow -WorkingDirectory $repoRoot
    # The recorded time is the process's own start time, never the wall clock of
    # this wrapper: PID reuse is only detectable against the real start time.
    if (-not (Take-ProcessSample -RootPid $claudeProcess.Id)) {
        $sampleFailures++
        $descendantsComplete = $false
    }
    Write-CurrentMetadata

    # Bounded, low-frequency sampling while Claude runs: frequent at startup,
    # then progressively gentler for long sessions.  Each sample observes the
    # process table once; identities accumulate for the whole run, including
    # processes that have already exited.  Exit detection stays at 250 ms so the
    # wrapper does not linger after Claude finishes.
    $sampleStarted = Get-Date
    $nextSampleAt = (Get-Date).AddSeconds(1)
    while (-not $claudeProcess.HasExited) {
        Start-Sleep -Milliseconds 250
        if ((Get-Date) -lt $nextSampleAt) { continue }
        $before = $descendantIdentities.Count
        $beforeFailures = $sampleFailures
        if (-not (Take-ProcessSample -RootPid $claudeProcess.Id)) {
            $sampleFailures++
            $descendantsComplete = $false
        }
        $elapsed = ((Get-Date) - $sampleStarted).TotalSeconds
        $intervalSeconds = if ($elapsed -lt 30) { 1 } elseif ($elapsed -lt 300) { 5 } else { 15 }
        $nextSampleAt = (Get-Date).AddSeconds($intervalSeconds)
        if ($descendantIdentities.Count -ne $before -or $sampleFailures -ne $beforeFailures -or
            ((Get-Date) - $lastMetadataWrite).TotalSeconds -ge 30) {
            Write-CurrentMetadata
        }
    }
    $claudeExit = $claudeProcess.ExitCode
    Write-CurrentMetadata
} catch {
    Write-Error $_
    if ($claudeExit -eq 0) { $claudeExit = 1 }
} finally {
    if ($null -ne $claudeProcess -and -not $claudeProcess.HasExited) {
        # Kill the tree of the process this wrapper started.  Individually
        # tracked descendant PIDs are *not* killed here: a PID may already have
        # been reused by an unrelated process, and the directory gate below
        # decides retention from recorded identities instead.
        try {
            & taskkill.exe /T /F /PID $claudeProcess.Id 2>$null | Out-Null
        } catch { }
        try {
            if (-not $claudeProcess.WaitForExit(5000)) { $claudeProcess.Kill() }
        } catch { }
    }

    # Post-run cleanup is mandatory even when Claude exits with an error, and it
    # runs while temp still points at the run directory so that everything any
    # cleanup step writes (git locks, worktree metadata, reports) stays inside
    # this run temp.
    try {
        Invoke-BranchCleanup -Phase "post"
    } catch {
        Write-Warning "POST_RUN_BRANCH_CLEANUP=MISSING :: $($_.Exception.Message)"
        if ($claudeExit -eq 0) { $claudeExit = 2 }
    }

    if (Test-Path -LiteralPath $runTemp) {
        $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $runTemp "run.json")
        if ($gate.Safe) {
            try {
                Remove-Item -LiteralPath $runTemp -Recurse -Force -ErrorAction Stop
                Write-Host "TEMP_CLEANUP=PASS RUN_ID=$runId"
            } catch {
                Write-Warning "TEMP_CLEANUP=MISSING PATH=$runTemp REASON=$($_.Exception.Message)"
                if ($claudeExit -eq 0) { $claudeExit = 3 }
            }
        } else {
            $state = if (@($gate.Reasons) -match "^(descendant|claude)_alive:") { "RETAINED" } else { "UNKNOWN" }
            Write-Warning ("TEMP_CLEANUP=" + $state + " PATH=$runTemp REASONS=" + (@($gate.Reasons) -join ","))
            if ($claudeExit -eq 0) { $claudeExit = 3 }
        }
    }

    # Restored only after every cleanup step above has finished, so the wrapper
    # itself never leaves temp artifacts in the machine-wide temp directory.  A
    # retained directory keeps its run.json for the next orphan sweep.
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:TMPDIR = $oldTmpDir
    $env:VIDEO_DIRECTOR_RUN_TEMP = $oldRunTemp
    if ($null -eq $oldPipeline) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_PIPELINE -ErrorAction SilentlyContinue }
    else { $env:VIDEO_DIRECTOR_RUN_PIPELINE = $oldPipeline }
}

exit $claudeExit