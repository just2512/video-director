[CmdletBinding()]
param()

<#
.SYNOPSIS
Runs Claude Code inside an isolated temp directory and guarantees cleanup.

Process lifetime is decided by a named Windows Job Object created for this run:

1.  One job ``Local\VideoDirectorClaudeRun_<run_id>`` is created per run with
    default limits: no KILL_ON_JOB_CLOSE and no breakaway.  Claude is created
    *suspended*, assigned to the job, verified with IsProcessInJob, and only
    then resumed -- there is no window in which an untracked Claude runs.
2.  Windows keeps job membership in the kernel, so direct children, grandchildren
    and children whose intermediate parent already exited are all counted.  The
    wrapper asks the job for its live process count after Claude exits; a job
    with active members retains the run directory even when every recorded PID
    is gone, and a later wrapper reopens the named job to make the same decision
    after a forced wrapper termination.
3.  TEMP/TMP/TMPDIR point at the run directory before any work that writes and
    are restored only after post-run branch cleanup and the run-temp decision.
4.  The legacy (PID, real Process.StartTime) identity list and periodic process
    sampling remain as diagnostic/audit metadata and as the backward-compatible
    gate for run directories written before named jobs existed.  They are never
    treated as proof of process-tree completeness when a job exists.

The helpers live in tools/ClaudeRunTemp.ps1 so they can be fixture-tested
without launching Claude Code.
#>
$ErrorActionPreference = "Stop"

$repoRoot = (& git rev-parse --show-toplevel 2>$null)
if (-not $repoRoot) { throw "Run this script from inside the video-director Git repository." }
$repoRoot = [System.IO.Path]::GetFullPath($repoRoot.Trim())

function Assert-SafeRepoTempRoot {
    param([string]$RepositoryRoot, [string]$CandidatePath, [string]$Label = "TEMP")
    $prefix = if ($Label -eq "TEMP") { "UNSAFE_TEMP" } else { "UNSAFE_" + $Label }
    $repoFull = [System.IO.Path]::GetFullPath($RepositoryRoot).TrimEnd('\','/')
    $candidateFull = [System.IO.Path]::GetFullPath($CandidatePath).TrimEnd('\','/')
    $repoDrive = [System.IO.Path]::GetPathRoot($repoFull)
    $candidateDrive = [System.IO.Path]::GetPathRoot($candidateFull)
    if (-not $repoDrive -or -not $candidateDrive -or
        -not $repoDrive.Equals($candidateDrive, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "${prefix}_ROOT_DRIVE_MISMATCH: $candidateFull"
    }
    $separator = [System.IO.Path]::DirectorySeparatorChar
    if (-not ($candidateFull.Equals($repoFull, [System.StringComparison]::OrdinalIgnoreCase) -or
            $candidateFull.StartsWith($repoFull + $separator, [System.StringComparison]::OrdinalIgnoreCase))) {
        throw "${prefix}_ROOT_OUTSIDE_REPO: $candidateFull"
    }
    $relative = $candidateFull.Substring($repoFull.Length).TrimStart('\','/')
    $current = $repoFull
    foreach ($part in ($relative -split '[\\/]+')) {
        if (-not $part) { continue }
        $current = Join-Path $current $part
        if (Test-Path -LiteralPath $current) {
            $attributes = [System.IO.File]::GetAttributes($current)
            if (($attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "${prefix}_REPARSE_POINT: $current"
            }
            if (($attributes -band [System.IO.FileAttributes]::Directory) -eq 0) {
                throw "${prefix}_NOT_DIRECTORY: $current"
            }
        }
    }
}

$runId = (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
$jobName = "Local\VideoDirectorClaudeRun_" + $runId
# The project temp root is derived only from the repository root, never from the
# process machine temp directory, so a C-drive parent TEMP can never be used.
$tempRoot = Join-Path (Join-Path $repoRoot ".claude") "tmp"
$tempBase = Join-Path $tempRoot "video-director-claude-runs"
$runTemp = Join-Path $tempBase $runId
$claudeConfigRoot = Join-Path (Join-Path $repoRoot ".claude") "config"
$claudeLocalAppDataRoot = Join-Path (Join-Path $repoRoot ".claude") "localappdata"

Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $tempRoot
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $tempBase
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $runTemp
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $claudeConfigRoot -Label "CLAUDE_CONFIG"
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $claudeLocalAppDataRoot -Label "LOCALAPPDATA"

# --- Point temp at the D-drive project root before loading helpers or writing. ---
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$oldTmpDir = $env:TMPDIR
$oldRunTemp = $env:VIDEO_DIRECTOR_RUN_TEMP
$oldRunId = $env:VIDEO_DIRECTOR_RUN_ID
$oldPipeline = $env:VIDEO_DIRECTOR_RUN_PIPELINE
$oldWorktreeRoot = $env:VIDEO_DIRECTOR_WORKTREE_ROOT
$oldClaudeConfigDir = $env:CLAUDE_CONFIG_DIR
$oldLocalAppData = $env:LOCALAPPDATA

$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$env:TMPDIR = $tempRoot

[void][System.IO.Directory]::CreateDirectory($tempRoot)
[void][System.IO.Directory]::CreateDirectory($tempBase)
[void][System.IO.Directory]::CreateDirectory($runTemp)
[void][System.IO.Directory]::CreateDirectory($claudeConfigRoot)
[void][System.IO.Directory]::CreateDirectory($claudeLocalAppDataRoot)
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $runTemp
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $claudeConfigRoot -Label "CLAUDE_CONFIG"
Assert-SafeRepoTempRoot -RepositoryRoot $repoRoot -CandidatePath $claudeLocalAppDataRoot -Label "LOCALAPPDATA"

. (Join-Path $PSScriptRoot "ClaudeRunTemp.ps1")

$env:TEMP = $runTemp
$env:TMP = $runTemp
$env:TMPDIR = $runTemp
$env:VIDEO_DIRECTOR_RUN_TEMP = $runTemp
$env:VIDEO_DIRECTOR_RUN_ID = $runId
if ([string]::IsNullOrWhiteSpace($env:VIDEO_DIRECTOR_WORKTREE_ROOT)) {
    $env:VIDEO_DIRECTOR_WORKTREE_ROOT = Join-Path (Join-Path $repoRoot ".claude") "worktrees"
}

$jobHandle = [IntPtr]::Zero
$jobCreated = $false
$jobActiveAtCleanup = $null
$processInfo = $null
$claudePid = 0
$claudeExit = 0
$keeperProcess = $null
$descendantIdentities = New-Object System.Collections.Generic.List[object]
$descendantsComplete = $true
$sampleFailures = 0
$lastMetadataWrite = Get-Date

function Write-RunMetadata {
    $extra = @()
    foreach ($identity in $descendantIdentities) {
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
        claude_pid = $claudePid
        claude_started_at = $(if ($claudePid -gt 0) { Get-RealStartTime -ProcessId $claudePid } else { $null })
        job_name = $jobName
        job_created = [bool]$jobCreated
        job_active_at_cleanup = $jobActiveAtCleanup
        job_keeper_pid = $(if ($null -ne $keeperProcess) { $keeperProcess.Id } else { 0 })
        job_keeper_started_at = $(if ($null -ne $keeperProcess) {
            Get-RealStartTime -ProcessId $keeperProcess.Id } else { $null })
        extra_pids = $extra
        descendants_complete = $descendantsComplete
        descendant_sample_failures = $sampleFailures
        repository = $repoRoot
    }
    $payload | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runTemp "run.json") -Encoding UTF8
}

$cleanupScript = Join-Path $repoRoot "tools/cleanup_merged_local_branches.ps1"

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

function Take-ProcessSample {
    <# Diagnostic sampling only; the job is the lifetime authority. #>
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

try {
    Write-Host "RUN_ID=$runId"
    Write-Host "RUN_TEMP=$runTemp"
    Write-Host "JOB_NAME=$jobName"
    Write-Host "REPO=$repoRoot"

    Remove-OrphanRunTemps -TempBase $tempBase -CurrentRunTemp $runTemp

    # Required pre-run cleanup. A dirty current branch is preserved by the cleanup script.
    Invoke-BranchCleanup -Phase "pre"

    # The job must exist before Claude: creation, launch, assignment and
    # verification all happen before the first instruction of Claude runs.
    try {
        $jobHandle = [JobObjectNative]::Create($jobName)
        $jobCreated = $true
    } catch {
        $jobCreated = $false
        $jobHandle = [IntPtr]::Zero
        Write-RunMetadata
        Write-Error ("JOB_CREATE_FAILED: " + $_.Exception.Message)
        $claudeExit = 4
        throw
    }
    if ([JobObjectNative]::LimitFlags($jobHandle) -ne 0) {
        Write-Error "JOB_LIMIT_FLAGS_UNEXPECTED: the job must not kill-on-close or allow breakaway"
        $claudeExit = 4
        throw
    }
    Write-RunMetadata

    # A named job loses its name when the last handle closes, even if members
    # are still alive (a killed wrapper would otherwise make the run
    # unrecoverable).  The keeper is an independent process outside the job that
    # holds the name until every member has exited.
    $keeperReadyPath = Join-Path $runTemp "keeper.ready"
    $keeperMarkerPath = Join-Path $runTemp "job-empty.marker"
    $keeperProcess = Start-RunJobKeeper -JobName $jobName -ReadyPath $keeperReadyPath `
        -LibraryPath (Join-Path $PSScriptRoot "ClaudeRunTemp.ps1") -WrapperPid $PID `
        -RunId $runId -MarkerPath $keeperMarkerPath
    $keeperDeadline = (Get-Date).AddSeconds(15)
    $keeperState = ""
    while ((Get-Date) -lt $keeperDeadline) {
        if (Test-Path -LiteralPath $keeperReadyPath) {
            $keeperState = [string](Get-Content -LiteralPath $keeperReadyPath -Raw -ErrorAction SilentlyContinue)
            if ($keeperState) { break }
        }
        Start-Sleep -Milliseconds 100
    }
    if ($keeperState.Trim() -ne "READY") {
        Write-Error ("JOB_KEEPER_FAILED: " + $keeperState.Trim())
        $claudeExit = 4
        throw
    }
    Write-RunMetadata

    $claudeCommand = Get-Command claude -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $claudeCommand) { throw "claude executable was not found on PATH" }
    $application = $claudeCommand.Source
    $commandLine = "`"$application`""
    if ($application -match '\.(cmd|bat)$') {
        $commandLine = "$env:ComSpec /d /s /c `"`"$application`"`""
        $application = $env:ComSpec
    }

    # CLAUDE_CONFIG_DIR and LOCALAPPDATA are scoped to the Claude child creation
    # only. The wrapper restores the caller's values immediately so post-run
    # cleanup keeps using the user's original config and environment. The child
    # LOCALAPPDATA redirects Claude CLI's claude-cli-nodejs MCP logs/cache away
    # from the default C-drive AppData for Claude and its inherited children.
    $env:CLAUDE_CONFIG_DIR = $claudeConfigRoot
    $env:LOCALAPPDATA = $claudeLocalAppDataRoot
    try {
        $processInfo = [JobObjectNative]::StartSuspended($application, $commandLine, $repoRoot)
    } finally {
        if ($null -eq $oldClaudeConfigDir) { Remove-Item Env:\CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue }
        else { $env:CLAUDE_CONFIG_DIR = $oldClaudeConfigDir }
        if ($null -eq $oldLocalAppData) { Remove-Item Env:\LOCALAPPDATA -ErrorAction SilentlyContinue }
        else { $env:LOCALAPPDATA = $oldLocalAppData }
    }
    try {
        [JobObjectNative]::Assign($jobHandle, $processInfo.hProcess)
        if (-not [JobObjectNative]::Contains($jobHandle, $processInfo.hProcess)) {
            throw "process is not a member of the run job after assignment"
        }
        [JobObjectNative]::Resume($processInfo.hThread)
    } catch {
        # Never let an untracked Claude run: terminate the suspended process
        # before it executes a single instruction.
        try { [JobObjectNative]::Terminate($processInfo.hProcess, 1) } catch { }
        [JobObjectNative]::CloseProcessHandles($processInfo)
        $processInfo = $null
        Write-RunMetadata
        Write-Error ("JOB_ASSIGN_FAILED: " + $_.Exception.Message)
        $claudeExit = 4
        throw
    }
    $claudePid = $processInfo.dwProcessId
    Write-RunMetadata
    Write-Host "Starting Claude Code inside $jobName. TEMP/TMP/TMPDIR are isolated to the run directory."

    if (-not (Take-ProcessSample -RootPid $claudePid)) {
        $sampleFailures++
        $descendantsComplete = $false
    }
    Write-RunMetadata

    # Bounded, low-frequency diagnostic sampling while Claude runs.  Lifecycle
    # decisions do not depend on it: job membership is maintained by Windows.
    $sampleStarted = Get-Date
    $nextSampleAt = (Get-Date).AddSeconds(1)
    while ([JobObjectNative]::IsRunning($processInfo.hProcess)) {
        Start-Sleep -Milliseconds 250
        if ((Get-Date) -lt $nextSampleAt) { continue }
        $before = $descendantIdentities.Count
        $beforeFailures = $sampleFailures
        if (-not (Take-ProcessSample -RootPid $claudePid)) {
            $sampleFailures++
            $descendantsComplete = $false
        }
        $elapsed = ((Get-Date) - $sampleStarted).TotalSeconds
        $intervalSeconds = if ($elapsed -lt 30) { 1 } elseif ($elapsed -lt 300) { 5 } else { 15 }
        $nextSampleAt = (Get-Date).AddSeconds($intervalSeconds)
        if ($descendantIdentities.Count -ne $before -or $sampleFailures -ne $beforeFailures -or
            ((Get-Date) - $lastMetadataWrite).TotalSeconds -ge 30) {
            Write-RunMetadata
            $lastMetadataWrite = Get-Date
        }
    }
    $claudeExit = [int][JobObjectNative]::ExitCode($processInfo.hProcess)
    Write-RunMetadata
} catch {
    Write-Error $_
    if ($claudeExit -eq 0) { $claudeExit = 1 }
} finally {
    if ($null -ne $processInfo -and [JobObjectNative]::IsRunning($processInfo.hProcess)) {
        # Kill the process this wrapper created; job membership (not per-PID
        # taskkill) covers anything it spawned.
        try {
            & taskkill.exe /T /F /PID $claudePid 2>$null | Out-Null
        } catch { }
        $deadline = (Get-Date).AddSeconds(5)
        while ([JobObjectNative]::IsRunning($processInfo.hProcess) -and (Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 100
        }
    }

    # Post-run cleanup is mandatory even when Claude exits with an error.  It
    # runs while temp still points at the run directory.
    try {
        Invoke-BranchCleanup -Phase "post"
    } catch {
        Write-Warning "POST_RUN_BRANCH_CLEANUP=MISSING :: $($_.Exception.Message)"
        if ($claudeExit -eq 0) { $claudeExit = 2 }
    }

    if (Test-Path -LiteralPath $runTemp) {
        # Record the authoritative job state before the decision so the run.json
        # that survives a retention explains it.
        if ($jobCreated -and $jobHandle -ne [IntPtr]::Zero) {
            try {
                $jobActiveAtCleanup = [JobObjectNative]::ActiveProcesses($jobHandle)
            } catch {
                $jobActiveAtCleanup = $null
            }
        }
        Write-RunMetadata

        $gateArguments = @{ MetadataPath = (Join-Path $runTemp "run.json") }
        if ($jobCreated -and $jobHandle -ne [IntPtr]::Zero) {
            $gateArguments.JobHandle = $jobHandle
        }
        $gate = Test-RunTempSafeToRemove @gateArguments
        if ($gate.Safe) {
            try {
                Remove-Item -LiteralPath $runTemp -Recurse -Force -ErrorAction Stop
                Write-Host "TEMP_CLEANUP=PASS RUN_ID=$runId"
            } catch {
                Write-Warning "TEMP_CLEANUP=MISSING PATH=$runTemp REASON=$($_.Exception.Message)"
                if ($claudeExit -eq 0) { $claudeExit = 3 }
            }
        } else {
            $state = if (@($gate.Reasons) -match "^(descendant|claude)_alive:|^job_active:") { "RETAINED" } else { "UNKNOWN" }
            Write-Warning ("TEMP_CLEANUP=" + $state + " PATH=$runTemp REASONS=" + (@($gate.Reasons) -join ","))
            if ($claudeExit -eq 0) { $claudeExit = 3 }
        }
    }

    if ($null -ne $processInfo) {
        try { [JobObjectNative]::CloseProcessHandles($processInfo) } catch { }
    }
    if ($jobCreated -and $jobHandle -ne [IntPtr]::Zero) {
        try { [JobObjectNative]::Close($jobHandle) } catch { }
    }

    # Restored only after every cleanup step above has finished.  A retained
    # directory keeps run.json for the next orphan sweep / job reopen.
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:TMPDIR = $oldTmpDir
    $env:VIDEO_DIRECTOR_RUN_TEMP = $oldRunTemp
    if ($null -eq $oldRunId) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_ID -ErrorAction SilentlyContinue }
    else { $env:VIDEO_DIRECTOR_RUN_ID = $oldRunId }
    if ($null -eq $oldPipeline) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_PIPELINE -ErrorAction SilentlyContinue }
    else { $env:VIDEO_DIRECTOR_RUN_PIPELINE = $oldPipeline }
    if ($null -eq $oldWorktreeRoot) { Remove-Item Env:\VIDEO_DIRECTOR_WORKTREE_ROOT -ErrorAction SilentlyContinue }
    else { $env:VIDEO_DIRECTOR_WORKTREE_ROOT = $oldWorktreeRoot }
    if ($null -eq $oldClaudeConfigDir) { Remove-Item Env:\CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue }
    else { $env:CLAUDE_CONFIG_DIR = $oldClaudeConfigDir }
    if ($null -eq $oldLocalAppData) { Remove-Item Env:\LOCALAPPDATA -ErrorAction SilentlyContinue }
    else { $env:LOCALAPPDATA = $oldLocalAppData }
}

exit $claudeExit