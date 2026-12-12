[CmdletBinding()]
param()

<#
.SYNOPSIS
Runs Claude Code inside an isolated temp directory and guarantees cleanup.

Guarantees enforced by this wrapper:

1.  TEMP/TMP/TMPDIR point at the run directory *before* any cleanup work runs, so
    nothing this wrapper or git creates escapes the run temp, and they stay
    isolated for the whole Claude session (restored only after post-run cleanup).
2.  run.json records the wrapper PID, the Claude child PID and its start time,
    so a later start can tell whether an orphaned run directory is safe to
    remove.
3.  On every start, orphaned run directories from previous (killed) runs are
    removed only when the recorded process is provably gone; PID reuse is
    guarded by comparing the recorded process start time.  Unverifiable,
    metadata-damaged or still-locked directories are retained and reported.
4.  Branch cleanup and temp removal run in finally, so a crash or a killed
    wrapper still cleans up.
#>
$ErrorActionPreference = "Stop"

$repoRoot = (& git rev-parse --show-toplevel 2>$null)
if (-not $repoRoot) { throw "Run this script from inside the video-director Git repository." }
$repoRoot = [System.IO.Path]::GetFullPath($repoRoot.Trim())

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

function Test-ProcessGone {
    param([int]$ProcessId, [string]$StartTimeIso)
    if ($ProcessId -le 0) { return $false }
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $true }
    if ($StartTimeIso) {
        # PID reuse guard: same PID but a different start time is a different
        # process.  Both sides are compared in UTC.
        try {
            $recorded = ([datetime]$StartTimeIso).ToUniversalTime()
            $actual = $process.StartTime.ToUniversalTime()
            # A 2s tolerance absorbs clock/format overhead between writes.
            if ([math]::Abs(($actual - $recorded).TotalSeconds) -gt 2) { return $true }
        } catch {
            return $false
        }
    }
    return $false
}

function Remove-OrphanRunTemps {
    if (-not (Test-Path -LiteralPath $tempBase)) { return }
    foreach ($directory in (Get-ChildItem -LiteralPath $tempBase -Directory -ErrorAction SilentlyContinue)) {
        if ($directory.FullName -eq $runTemp) { continue }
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
        $wrapperId = 0
        $claudeId = 0
        [void][int]::TryParse([string]$record.pid, [ref]$wrapperId)
        if ($record.PSObject.Properties.Name -contains "claude_pid") {
            [void][int]::TryParse([string]$record.claude_pid, [ref]$claudeId)
        }
        $wrapperGone = Test-ProcessGone -ProcessId $wrapperId -StartTimeIso ([string]$record.started_at)
        $claudeGone = $true
        if ($claudeId -gt 0 -and -not $wrapperGone) {
            $claudeGone = Test-ProcessGone -ProcessId $claudeId -StartTimeIso ([string]$record.claude_started_at)
        }
        if (-not $wrapperGone -or -not $claudeGone) {
            Write-Warning "ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=process_still_running"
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

function Write-RunMetadata {
    param([int]$ClaudePid, [string]$ClaudeStartedAt)
    $payload = [ordered]@{
        run_id = $runId
        pid = $PID
        wrapper_started_at = $wrapperStartedAt
        claude_pid = $ClaudePid
        claude_started_at = $ClaudeStartedAt
        repository = $repoRoot
    }
    $payload | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runTemp "run.json") -Encoding UTF8
}

$wrapperStartedAt = (Get-Date).ToString("o")
$cleanupScript = Join-Path $repoRoot "tools/cleanup_merged_local_branches.ps1"
$claudeExit = 0

# Isolate temp before anything writes, including the orphan sweep below.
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
try {
    Write-Host "RUN_ID=$runId"
    Write-Host "RUN_TEMP=$runTemp"
    Write-Host "REPO=$repoRoot"

    Remove-OrphanRunTemps

    # Required pre-run cleanup. A dirty current branch is preserved by the cleanup script.
    Invoke-BranchCleanup -Phase "pre"

    Write-RunMetadata -ClaudePid 0 -ClaudeStartedAt $null
    Write-Host "Starting Claude Code. TEMP/TMP/TMPDIR are isolated to the run directory."

    # Start Claude as a child process so its identity can be journalled and a
    # later run can prove this run's temp directory is safe to remove.
    $claudeProcess = Start-Process -FilePath "claude" -PassThru -NoNewWindow -WorkingDirectory $repoRoot
    Write-RunMetadata -ClaudePid $claudeProcess.Id -ClaudeStartedAt (Get-Date).ToString("o")
    $claudeProcess.WaitForExit()
    $claudeExit = $claudeProcess.ExitCode
} catch {
    Write-Error $_
    if ($claudeExit -eq 0) { $claudeExit = 1 }
} finally {
    if ($null -ne $claudeProcess -and -not $claudeProcess.HasExited) {
        try { $claudeProcess.Kill() } catch { }
    }

    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:TMPDIR = $oldTmpDir
    $env:VIDEO_DIRECTOR_RUN_TEMP = $oldRunTemp
    if ($null -eq $oldPipeline) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_PIPELINE -ErrorAction SilentlyContinue }
    else { $env:VIDEO_DIRECTOR_RUN_PIPELINE = $oldPipeline }

    # Post-run cleanup is mandatory even when Claude exits with an error.
    try {
        Invoke-BranchCleanup -Phase "post"
    } catch {
        Write-Warning "POST_RUN_BRANCH_CLEANUP=MISSING :: $($_.Exception.Message)"
        if ($claudeExit -eq 0) { $claudeExit = 2 }
    }

    if (Test-Path -LiteralPath $runTemp) {
        try {
            Remove-Item -LiteralPath $runTemp -Recurse -Force -ErrorAction Stop
            Write-Host "TEMP_CLEANUP=PASS RUN_ID=$runId"
        } catch {
            Write-Warning "TEMP_CLEANUP=MISSING PATH=$runTemp REASON=$($_.Exception.Message)"
            if ($claudeExit -eq 0) { $claudeExit = 3 }
        }
    }
}

exit $claudeExit