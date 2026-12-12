[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$repoRoot = (& git rev-parse --show-toplevel 2>$null).Trim()
if (-not $repoRoot) { throw "Run this script from inside the video-director Git repository." }
$repoRoot = [System.IO.Path]::GetFullPath($repoRoot)

$runId = (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + [guid]::NewGuid().ToString("N").Substring(0,8)
$tempBase = Join-Path ([System.IO.Path]::GetTempPath()) "video-director-claude-runs"
$runTemp = Join-Path $tempBase $runId
New-Item -ItemType Directory -Path $runTemp -Force | Out-Null
$metadata = @{
    run_id = $runId
    pid = $PID
    started_at = (Get-Date).ToString("o")
    repository = $repoRoot
}
$metadata | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runTemp "run.json") -Encoding UTF8

$cleanupScript = Join-Path $repoRoot "tools/cleanup_merged_local_branches.ps1"
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$oldTmpDir = $env:TMPDIR
$oldRunTemp = $env:VIDEO_DIRECTOR_RUN_TEMP
$claudeExit = 0

function Invoke-BranchCleanup {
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

try {
    Write-Host "RUN_ID=$runId"
    Write-Host "RUN_TEMP=$runTemp"
    Write-Host "REPO=$repoRoot"

    # Required pre-run cleanup. A dirty current branch is preserved by the cleanup script.
    Invoke-BranchCleanup

    $env:TEMP = $runTemp
    $env:TMP = $runTemp
    $env:TMPDIR = $runTemp
    $env:VIDEO_DIRECTOR_RUN_TEMP = $runTemp

    Write-Host "Starting Claude Code. All standard temporary paths point to this run directory."
    & claude
    $claudeExit = $LASTEXITCODE
} catch {
    Write-Error $_
    if ($claudeExit -eq 0) { $claudeExit = 1 }
} finally {
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $env:TMPDIR = $oldTmpDir
    $env:VIDEO_DIRECTOR_RUN_TEMP = $oldRunTemp

    # Post-run cleanup is mandatory even when Claude exits with an error.
    try {
        Invoke-BranchCleanup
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
