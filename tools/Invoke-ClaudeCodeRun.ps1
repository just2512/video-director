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
    cleanup and the run-temp removal have both finished.
2.  run.json records the wrapper PID, the Claude child PID and the real
    ``Process.StartTime`` of each, plus any grandchild PIDs observed at start, so
    a later run can prove whether an orphaned directory is safe to remove.
3.  On every start, orphaned run directories are removed only when *every*
    recorded process identity is provably gone.  The wrapper is never inferred
    from the child or vice versa: each PID is checked independently against its
    own recorded start time, so PID reuse, a live wrapper, a live Claude child or
    a live grandchild blocks deletion.  Unverifiable, metadata-damaged or
    still-locked directories are retained and reported, never force-deleted.
4.  Branch cleanup and temp removal run in finally, so a crash or a killed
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
    param([int]$ClaudePid, [int[]]$ExtraPids)
    $payload = [ordered]@{
        run_id = $runId
        wrapper_pid = $PID
        wrapper_started_at = (Get-RealStartTime -ProcessId $PID)
        claude_pid = $ClaudePid
        claude_started_at = $(if ($ClaudePid -gt 0) { Get-RealStartTime -ProcessId $ClaudePid } else { $null })
        extra_pids = @($ExtraPids)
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
$claudeExtraPids = @()
try {
    Write-Host "RUN_ID=$runId"
    Write-Host "RUN_TEMP=$runTemp"
    Write-Host "REPO=$repoRoot"

    Remove-OrphanRunTemps -TempBase $tempBase -CurrentRunTemp $runTemp

    # Required pre-run cleanup. A dirty current branch is preserved by the cleanup script.
    Invoke-BranchCleanup -Phase "pre"

    Write-RunMetadata -ClaudePid 0 -ExtraPids @()
    Write-Host "Starting Claude Code. TEMP/TMP/TMPDIR are isolated to the run directory."

    # Start Claude as a child process so its identity can be journalled and a
    # later run can prove this run's temp directory is safe to remove.
    $claudeProcess = Start-Process -FilePath "claude" -PassThru -NoNewWindow -WorkingDirectory $repoRoot
    # The recorded time is the process's own start time, never the wall clock of
    # this wrapper: PID reuse is only detectable against the real start time.
    $claudeExtraPids = @(Get-DescendantProcessIds -ParentId $claudeProcess.Id)
    Write-RunMetadata -ClaudePid $claudeProcess.Id -ExtraPids $claudeExtraPids
    $claudeProcess.WaitForExit()
    $claudeExit = $claudeProcess.ExitCode
} catch {
    Write-Error $_
    if ($claudeExit -eq 0) { $claudeExit = 1 }
} finally {
    if ($null -ne $claudeProcess -and -not $claudeProcess.HasExited) {
        # Kill the whole tree: a launcher shim can leave a live grandchild that
        # still owns files inside this run temp.
        try {
            & taskkill.exe /T /F /PID $claudeProcess.Id 2>$null | Out-Null
        } catch { }
        foreach ($extraPid in $claudeExtraPids) {
            try { & taskkill.exe /T /F /PID $extraPid 2>$null | Out-Null } catch { }
        }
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
        try {
            Remove-Item -LiteralPath $runTemp -Recurse -Force -ErrorAction Stop
            Write-Host "TEMP_CLEANUP=PASS RUN_ID=$runId"
        } catch {
            Write-Warning "TEMP_CLEANUP=MISSING PATH=$runTemp REASON=$($_.Exception.Message)"
            if ($claudeExit -eq 0) { $claudeExit = 3 }
        }
    }

    # Restored only after every cleanup step above has finished, so the wrapper
    # itself never leaves temp artifacts in the machine-wide temp directory.
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:TMPDIR = $oldTmpDir
    $env:VIDEO_DIRECTOR_RUN_TEMP = $oldRunTemp
    if ($null -eq $oldPipeline) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_PIPELINE -ErrorAction SilentlyContinue }
    else { $env:VIDEO_DIRECTOR_RUN_PIPELINE = $oldPipeline }
}

exit $claudeExit