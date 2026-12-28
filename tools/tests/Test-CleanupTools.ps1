# Fixture tests for the W6 local-execution tools.
#
#   pwsh -NoProfile -ExecutionPolicy Bypass -File tools/tests/Test-CleanupTools.ps1
#
# Covered:
#   * normal / squash / rebase-style merges, a branch tip that is an ancestor of
#     a merged PR head, a PR index larger than 300 entries (pagination), a
#     closed-unmerged PR, new local commits after a merge, a dirty linked
#     worktree, a locked linked worktree and a detached worktree;
#   * the wrapper's orphan-temp rules: dead vs live wrapper, dead wrapper with a
#     live Claude child, PID reuse, malformed metadata and a file-locked run dir;
#   * the wrapper's TEMP/TMP/TMPDIR lifecycle end-to-end with a stub launcher.
#
# Every fixture lives in its own temp directory and is removed in finally.  A
# failing assertion prints FAIL lines and exits 1; every check prints PASS.

[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$toolsDir = Split-Path -Parent $PSScriptRoot
$cleanupScript = Join-Path $toolsDir "cleanup_merged_local_branches.ps1"
$wrapperScript = Join-Path $toolsDir "Invoke-ClaudeCodeRun.ps1"
$tempLibrary = Join-Path $toolsDir "ClaudeRunTemp.ps1"

. $tempLibrary

$script:failures = New-Object System.Collections.Generic.List[string]
$script:passes = New-Object System.Collections.Generic.List[string]

function Check {
    param([string]$Name, [bool]$Condition, [string]$Detail = "")
    if ($Condition) {
        $script:passes.Add($Name)
        Write-Host "PASS $Name"
    } else {
        $script:failures.Add("$Name $Detail")
        Write-Host "FAIL $Name $Detail"
    }
}

function Invoke-GitIn {
    param([string]$Path, [string[]]$Arguments)
    Push-Location $Path
    try {
        $output = & git @Arguments 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "git $($Arguments -join ' ') failed in ${Path}: $($output -join ' ')"
        }
        return @($output)
    } finally {
        Pop-Location
    }
}

function Start-DummyProcess {
    param([int]$Seconds = 60)
    return Start-Process -FilePath "powershell.exe" `
        -ArgumentList "-NoProfile", "-Command", "Start-Sleep -Seconds $Seconds" -PassThru
}

function Stop-Quietly {
    param($Process)
    if ($null -eq $Process) { return }
    try { if (-not $Process.HasExited) { Stop-Process -Id $Process.Id -Force } } catch { }
}

$root = Join-Path ([System.IO.Path]::GetTempPath()) ("vd-w6-tools-" + [guid]::NewGuid().ToString("N"))
$dummyProcesses = New-Object System.Collections.Generic.List[object]
$aclLockedDirs = New-Object System.Collections.Generic.List[string]
$currentUserSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$lockStream = $null
try {
    New-Item -ItemType Directory -Path $root -Force | Out-Null

    # =====================================================================
    # Part A: merged-branch cleanup fixtures
    # =====================================================================
    $repo = Join-Path $root "repo"
    New-Item -ItemType Directory -Path $repo -Force | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("init", "-q", "-b", "main") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("config", "user.email", "test@example.invalid") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("config", "user.name", "test") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("config", "commit.gpgsign", "false") | Out-Null
    Set-Content -LiteralPath (Join-Path $repo "main.txt") -Value "base"
    Set-Content -LiteralPath (Join-Path $repo ".gitignore") -Value @(".claude/", ".env", "_*.md")
    Invoke-GitIn -Path $repo -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-m", "base") | Out-Null

    $managedRoot = Join-Path (Join-Path $repo ".claude") "worktrees"
    $legacyRoot = Join-Path $root "legacy-worktrees"
    New-Item -ItemType Directory -Path $managedRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $legacyRoot -Force | Out-Null

    function New-BranchWithCommit {
        param([string]$Branch, [string]$File, [string]$Content)
        Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "-c", $Branch, "main") | Out-Null
        Set-Content -LiteralPath (Join-Path $repo $File) -Value $Content
        Invoke-GitIn -Path $repo -Arguments @("add", ".") | Out-Null
        Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-m", "$Branch commit") | Out-Null
        $sha = (Invoke-GitIn -Path $repo -Arguments @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
        Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "main") | Out-Null
        return $sha
    }

    function New-SquashCommit {
        param([string]$Name)
        Set-Content -LiteralPath (Join-Path $repo "$Name.txt") -Value $Name
        Invoke-GitIn -Path $repo -Arguments @("add", ".") | Out-Null
        Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-m", "squash $Name") | Out-Null
        return (Invoke-GitIn -Path $repo -Arguments @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
    }

    # 1. Normal merge (merge commit): branch tip becomes an ancestor of base.
    $normalSha = New-BranchWithCommit -Branch "normal-merged" -File "normal.txt" -Content "normal"
    Invoke-GitIn -Path $repo -Arguments @("merge", "-q", "--no-ff", "-m", "merge normal", "normal-merged") | Out-Null

    # 2. Squash merge: local tip equals the merged PR head.
    $squashSha = New-BranchWithCommit -Branch "squash-merged" -File "squash.txt" -Content "squash"
    $squashMerge = New-SquashCommit -Name "squash-merge"

    # 3. Ancestor of a merged PR head: PR head has one more commit than the
    #    local branch tip, which must still count as merged.
    Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "-c", "ancestor-proof", "main") | Out-Null
    Set-Content -LiteralPath (Join-Path $repo "anc.txt") -Value "anc1"
    Invoke-GitIn -Path $repo -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-m", "anc1") | Out-Null
    $ancestorTip = (Invoke-GitIn -Path $repo -Arguments @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
    Set-Content -LiteralPath (Join-Path $repo "anc.txt") -Value "anc2"
    Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-am", "anc2") | Out-Null
    $ancestorPrHead = (Invoke-GitIn -Path $repo -Arguments @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
    Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "main") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("branch", "-f", "ancestor-proof", $ancestorTip) | Out-Null
    $ancestorMerge = New-SquashCommit -Name "ancestor-merge"

    # 4. Unmerged branch: no PR at all.
    $unmergedSha = New-BranchWithCommit -Branch "unmerged" -File "unmerged.txt" -Content "unmerged"

    # 5. Closed but not merged PR: state=closed alone never proves a merge.
    $closedSha = New-BranchWithCommit -Branch "closed-unmerged" -File "closed.txt" -Content "closed"

    # 6. New local commits after the merged PR head: must be retained.
    Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "-c", "post-merge", "main") | Out-Null
    Set-Content -LiteralPath (Join-Path $repo "post.txt") -Value "post1"
    Invoke-GitIn -Path $repo -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-m", "post1") | Out-Null
    $postMergeHead = (Invoke-GitIn -Path $repo -Arguments @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
    Set-Content -LiteralPath (Join-Path $repo "post.txt") -Value "post2"
    Invoke-GitIn -Path $repo -Arguments @("commit", "-q", "-am", "post2") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "main") | Out-Null
    $postMergeMerge = New-SquashCommit -Name "post-merge-merge"

    # 7. Dirty linked worktree: must be retained with the dirty reason.
    $dirtySha = New-BranchWithCommit -Branch "dirty-worktree" -File "dirty.txt" -Content "dirty"
    $dirtyMerge = New-SquashCommit -Name "dirty-merge"
    $dirtyWorktree = Join-Path $managedRoot "dirty-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $dirtyWorktree, "dirty-worktree") | Out-Null
    Set-Content -LiteralPath (Join-Path $dirtyWorktree "untracked.txt") -Value "dirty state"

    # 8. Locked linked worktree: the lock reason is reported and never overridden.
    $lockedSha = New-BranchWithCommit -Branch "locked-worktree" -File "locked.txt" -Content "locked"
    $lockedMerge = New-SquashCommit -Name "locked-merge"
    $lockedWorktree = Join-Path $managedRoot "locked-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $lockedWorktree, "locked-worktree") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("worktree", "lock", "--reason", "owner-pinned", $lockedWorktree) | Out-Null

    # 9. Branch attached to a detached-instead worktree: deletable.
    $detachedSha = New-BranchWithCommit -Branch "detached-proof" -File "detached.txt" -Content "detached"
    $detachedMerge = New-SquashCommit -Name "detached-merge"
    $detachedWorktree = Join-Path $managedRoot "detached-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "--detach", "-q", $detachedWorktree, $detachedSha) | Out-Null

    # 10. Pagination proof: this branch's PR record is the 305th line of the
    #     fixture, past the old fixed 300-entry truncation.
    $paginationSha = New-BranchWithCommit -Branch "pagination-proof" -File "page.txt" -Content "page"
    $paginationMerge = New-SquashCommit -Name "pagination-merge"

    # 11. Current branch of the checkout: squash-merged and clean, so the
    #     script may move to main and delete it.
    $currentSha = New-BranchWithCommit -Branch "current-branch" -File "current.txt" -Content "current"
    $currentMerge = New-SquashCommit -Name "current-merge"

    # 12. Merged attached clean worktree in the canonical root: physical removal.
    $mergedWtSha = New-BranchWithCommit -Branch "merged-wt-branch" -File "merged-wt.txt" -Content "merged-wt"
    $mergedWtMerge = New-SquashCommit -Name "merged-wt-merge"
    $mergedWorktree = Join-Path $managedRoot "merged-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $mergedWorktree, "merged-wt-branch") | Out-Null

    # 13. Merged attached clean worktree in the explicit legacy managed root.
    $legacyWtSha = New-BranchWithCommit -Branch "legacy-wt-branch" -File "legacy-wt.txt" -Content "legacy-wt"
    $legacyWtMerge = New-SquashCommit -Name "legacy-wt-merge"
    $legacyWorktree = Join-Path $legacyRoot "legacy-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $legacyWorktree, "legacy-wt-branch") | Out-Null

    # 14. Unmerged clean inactive worktree: checkout may be removed, branch kept.
    $unmergedWtSha = New-BranchWithCommit -Branch "unmerged-wt-branch" -File "unmerged-wt.txt" -Content "unmerged-wt"
    $unmergedWorktree = Join-Path $managedRoot "unmerged-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $unmergedWorktree, "unmerged-wt-branch") | Out-Null

    # 15. Merged worktree with unknown ignored user data: must be retained.
    $ignoredDataSha = New-BranchWithCommit -Branch "ignored-data-branch" -File "ignored-data.txt" -Content "ignored-data"
    $ignoredDataMerge = New-SquashCommit -Name "ignored-data-merge"
    $ignoredDataWorktree = Join-Path $managedRoot "ignored-data-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $ignoredDataWorktree, "ignored-data-branch") | Out-Null
    Set-Content -LiteralPath (Join-Path $ignoredDataWorktree ".env") -Value "USER_SECRET_DATA=keep"

    # 16. Merged worktree used by an active Claude session: must be retained.
    $activeSha = New-BranchWithCommit -Branch "active-branch" -File "active.txt" -Content "active"
    $activeMerge = New-SquashCommit -Name "active-merge"
    $activeWorktree = Join-Path $managedRoot "active-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $activeWorktree, "active-branch") | Out-Null

    # 17. Merged clean worktree with only known ignored caches, but one empty
    #     cache directory denies list/read-attributes so size traversal fails.
    #     It remains safe to remove; its partial size must not enter reclaimed.
    $sizeIncompleteSha = New-BranchWithCommit -Branch "size-incomplete-branch" -File "size-incomplete.txt" -Content "size-incomplete"
    $sizeIncompleteMerge = New-SquashCommit -Name "size-incomplete-merge"
    $sizeIncompleteWorktree = Join-Path $managedRoot "size-incomplete-wt"
    Invoke-GitIn -Path $repo -Arguments @("worktree", "add", "-q", $sizeIncompleteWorktree, "size-incomplete-branch") | Out-Null
    $sizeIncompleteLockedDir = Join-Path (Join-Path $sizeIncompleteWorktree "node_modules") "locked"
    New-Item -ItemType Directory -Path $sizeIncompleteLockedDir -Force | Out-Null
    & icacls $sizeIncompleteLockedDir /deny "*${currentUserSid}:(RD)" /Q *> $null
    if ($LASTEXITCODE -ne 0) { throw "failed to create incomplete-size ACL fixture" }
    $aclLockedDirs.Add($sizeIncompleteLockedDir)

    Invoke-GitIn -Path $repo -Arguments @("update-ref", "refs/remotes/origin/main", "main") | Out-Null
    Invoke-GitIn -Path $repo -Arguments @("switch", "-q", "current-branch") | Out-Null

    # PR fixture: one JSON object per line, consumed by the gh stub.
    $fixturePath = Join-Path $root "prs.jsonl"
    $lines = New-Object System.Collections.Generic.List[string]
    for ($i = 1; $i -le 304; $i++) {
        $lines.Add(([ordered]@{
            number = 1000 + $i
            headRefOid = $normalSha
            mergeCommit = [ordered]@{ oid = $normalSha }
            merged_at = "2026-01-01T00:00:00Z"
        } | ConvertTo-Json -Compress))
    }
    function Add-Fixture {
        param([int]$Number, [string]$Head, [string]$Merge, [bool]$Merged = $true)
        $record = [ordered]@{
            number = $Number
            headRefOid = $Head
            mergeCommit = [ordered]@{ oid = $Merge }
            merged_at = $(if ($Merged) { "2026-12-01T00:00:00Z" } else { $null })
        }
        $script:pendingFixtureLines.Add(($record | ConvertTo-Json -Compress))
    }
    $script:pendingFixtureLines = $lines
    Add-Fixture -Number 101 -Head $normalSha -Merge $normalSha
    Add-Fixture -Number 102 -Head $squashSha -Merge $squashMerge
    Add-Fixture -Number 103 -Head $ancestorPrHead -Merge $ancestorMerge
    Add-Fixture -Number 104 -Head $closedSha -Merge $closedSha -Merged $false
    Add-Fixture -Number 105 -Head $postMergeHead -Merge $postMergeMerge
    Add-Fixture -Number 106 -Head $dirtySha -Merge $dirtyMerge
    Add-Fixture -Number 107 -Head $lockedSha -Merge $lockedMerge
    Add-Fixture -Number 108 -Head $detachedSha -Merge $detachedMerge
    Add-Fixture -Number 109 -Head $currentSha -Merge $currentMerge
    Add-Fixture -Number 111 -Head $mergedWtSha -Merge $mergedWtMerge
    Add-Fixture -Number 112 -Head $legacyWtSha -Merge $legacyWtMerge
    Add-Fixture -Number 113 -Head $ignoredDataSha -Merge $ignoredDataMerge
    Add-Fixture -Number 114 -Head $activeSha -Merge $activeMerge
    Add-Fixture -Number 115 -Head $sizeIncompleteSha -Merge $sizeIncompleteMerge
    # Keep the >300 fixture contract: this record is line 314.
    Add-Fixture -Number 110 -Head $paginationSha -Merge $paginationMerge
    Set-Content -LiteralPath $fixturePath -Value $lines -Encoding UTF8

    # gh stub: whatever arguments arrive, print the fixture as JSONL.  It must be
    # a .ps1 rather than a .cmd: the cleanup script passes a URL containing '&',
    # which cmd.exe would parse as a command separator before the stub runs.
    $stubDir = Join-Path $root "bin"
    New-Item -ItemType Directory -Path $stubDir -Force | Out-Null
    $stubScript = Join-Path $stubDir "gh.ps1"
    Set-Content -LiteralPath $stubScript -Encoding UTF8 -Value @(
        'Get-Content -LiteralPath $env:VD_CLEANUP_PR_FIXTURE | Write-Output',
        'exit 0'
    )
    $agentsFixture = Join-Path $stubDir "agents.json"
    ConvertTo-Json -InputObject @(
        [ordered]@{
            id = "fixture-active"
            cwd = $activeWorktree
            state = "working"
            pid = $PID
        }
    ) | Set-Content -LiteralPath $agentsFixture -Encoding UTF8
    $claudeStub = Join-Path $stubDir "claude.cmd"
    Set-Content -LiteralPath $claudeStub -Encoding ASCII -Value @(
        "@echo off",
        "type `"$agentsFixture`""
    )
    $env:VD_CLEANUP_PR_FIXTURE = $fixturePath
    $oldPath = $env:PATH
    $oldLegacyWorktreeRoot = $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT
    $env:PATH = $stubDir + [System.IO.Path]::PathSeparator + $oldPath
    $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT = $legacyRoot

    $cleanupOutput = $null
    $cleanupExit = 1
    Push-Location $repo
    try {
        $cleanupOutput = & pwsh -NoProfile -ExecutionPolicy Bypass -File $cleanupScript `
            -Remote origin -BaseRef refs/remotes/origin/main -Apply 2>&1
        $cleanupExit = $LASTEXITCODE
    } finally {
        Pop-Location
        $env:PATH = $oldPath
        if ($null -eq $oldLegacyWorktreeRoot) {
            Remove-Item Env:\VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT -ErrorAction SilentlyContinue
        } else {
            $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT = $oldLegacyWorktreeRoot
        }
    }
    $cleanupText = ($cleanupOutput | Out-String)
    $report = $null
    try { $report = $cleanupText.Substring($cleanupText.IndexOf("{")).Trim() | ConvertFrom-Json } catch { }

    Check "cleanup_exit_code_zero" ($cleanupExit -eq 0) "exit=$cleanupExit"
    Check "cleanup_report_parsed" ($null -ne $report)
    if ($null -eq $report) { Write-Host $cleanupText }
    if ($null -ne $report) {
        $cleaned = @($report.CleanedBranches)
        $retained = @($report.RetainedBranches)
        $cleanedNames = $cleaned | ForEach-Object { ($_ -split " \[")[0] }
        $retainedNames = $retained | ForEach-Object { ($_ -split " ::")[0] }
        $removedWorktreeText = (@($report.RemovedWorktrees) -join "`n")
        $retainedWorktreeText = (@($report.RetainedWorktrees) -join "`n")

        Check "cleanup_status_pass" ([string]$report.CleanupStatus -eq "PASS") "status=$($report.CleanupStatus)"
        Check "normal_merge_deleted" ($cleanedNames -contains "normal-merged")
        Check "squash_merge_deleted" ($cleanedNames -contains "squash-merged")
        Check "ancestor_of_pr_head_deleted" ($cleanedNames -contains "ancestor-proof")
        Check "detached_worktree_branch_deleted" ($cleanedNames -contains "detached-proof")
        Check "current_clean_branch_deleted" ($cleanedNames -contains "current-branch")
        Check "merged_worktree_branch_deleted" ($cleanedNames -contains "merged-wt-branch")
        Check "legacy_worktree_branch_deleted" ($cleanedNames -contains "legacy-wt-branch")
        Check "pagination_beyond_300_proven" ($cleanedNames -contains "pagination-proof") "merged_pr_count=$($report.MergedPrCount)"
        Check "merged_pr_count_beyond_300" ([int]$report.MergedPrCount -gt 300) "count=$($report.MergedPrCount)"

        Check "unmerged_retained" ($retainedNames -contains "unmerged")
        Check "closed_unmerged_retained" ($retainedNames -contains "closed-unmerged")
        Check "new_commits_after_merge_retained" ($retainedNames -contains "post-merge")
        Check "dirty_worktree_retained" ($retainedNames -contains "dirty-worktree")
        Check "locked_worktree_retained" ($retainedNames -contains "locked-worktree")
        Check "unmerged_worktree_branch_retained" ($retainedNames -contains "unmerged-wt-branch")
        Check "unknown_ignored_worktree_branch_retained" ($retainedNames -contains "ignored-data-branch")
        Check "active_session_worktree_branch_retained" ($retainedNames -contains "active-branch")
        $lockedReason = ($retained | Where-Object { $_ -like "locked-worktree ::*" } | Select-Object -First 1)
        Check "locked_reason_reported" ([string]$lockedReason -like "*owner-pinned*") "line=$lockedReason"

        $branchesAfter = Invoke-GitIn -Path $repo -Arguments @("for-each-ref", "--format=%(refname:short)", "refs/heads")
        $branchesAfter = @($branchesAfter | ForEach-Object { $_.Trim() })
        Check "deleted_branch_absent" (-not ($branchesAfter -contains "squash-merged"))
        Check "merged_worktree_branch_absent" (-not ($branchesAfter -contains "merged-wt-branch"))
        Check "legacy_worktree_branch_absent" (-not ($branchesAfter -contains "legacy-wt-branch"))
        Check "retained_branch_present" ($branchesAfter -contains "unmerged")
        Check "locked_branch_present" ($branchesAfter -contains "locked-worktree")
        Check "dirty_branch_present" ($branchesAfter -contains "dirty-worktree")
        Check "unmerged_checkout_branch_ref_present" ($branchesAfter -contains "unmerged-wt-branch")
        Check "unknown_ignored_branch_present" ($branchesAfter -contains "ignored-data-branch")
        Check "active_session_branch_present" ($branchesAfter -contains "active-branch")

        Check "merged_worktree_physically_removed" (-not (Test-Path -LiteralPath $mergedWorktree))
        Check "legacy_worktree_physically_removed" (-not (Test-Path -LiteralPath $legacyWorktree))
        Check "detached_merged_worktree_physically_removed" (-not (Test-Path -LiteralPath $detachedWorktree))
        Check "unmerged_checkout_physically_removed" (-not (Test-Path -LiteralPath $unmergedWorktree))
        Check "dirty_worktree_directory_preserved" (Test-Path -LiteralPath $dirtyWorktree)
        Check "locked_worktree_directory_preserved" (Test-Path -LiteralPath $lockedWorktree)
        Check "unknown_ignored_directory_preserved" (Test-Path -LiteralPath $ignoredDataWorktree)
        Check "unknown_ignored_file_preserved" (Test-Path -LiteralPath (Join-Path $ignoredDataWorktree ".env"))
        Check "active_worktree_directory_preserved" (Test-Path -LiteralPath $activeWorktree)
        Check "size_incomplete_worktree_physically_removed" (-not (Test-Path -LiteralPath $sizeIncompleteWorktree))
        Check "removed_worktrees_reported" ($removedWorktreeText -like "*merged-wt*" -and $removedWorktreeText -like "*legacy-wt*" -and $removedWorktreeText -like "*detached-wt*" -and $removedWorktreeText -like "*unmerged-wt*")
        Check "retained_worktree_reasons_reported" ($retainedWorktreeText -like "*dirty_or_untracked*" -and $retainedWorktreeText -like "*locked*" -and $retainedWorktreeText -like "*unknown_ignored_data*" -and $retainedWorktreeText -like "*active_claude_session*")

        $worktreeList = (Invoke-GitIn -Path $repo -Arguments @("worktree", "list", "--porcelain")) -join "`n"
        Check "locked_worktree_still_registered" ($worktreeList -like "*locked-wt*")
        Check "dirty_worktree_still_registered" ($worktreeList -like "*dirty-wt*")
        Check "unknown_ignored_worktree_still_registered" ($worktreeList -like "*ignored-data-wt*")
        Check "active_worktree_still_registered" ($worktreeList -like "*active-wt*")
        Check "removed_worktrees_not_registered" (-not ($worktreeList -like "*merged-wt*") -and -not ($worktreeList -like "*legacy-wt*") -and -not ($worktreeList -like "*detached-wt*") -and -not ($worktreeList -like "*unmerged-wt*"))
        Check "canonical_worktree_root_reported" ([string]$report.WorktreeRoots.Canonical -like "*.claude*worktrees*")
        Check "legacy_worktree_root_reported" ([string]$report.WorktreeRoots.Legacy -like "*legacy-worktrees*")
        Check "active_session_query_available" ([bool]$report.ActiveSessionQuery.Available)
        Check "active_session_query_not_failed" (-not [bool]$report.ActiveSessionQuery.Failed)
        Check "active_session_query_found_agent" ([int]$report.ActiveSessionQuery.Count -ge 1)
        $inventory = @($report.WorktreeInventory)
        $mergedInventory = $inventory | Where-Object { [string]$_.Branch -eq "merged-wt-branch" } | Select-Object -First 1
        $activeInventory = $inventory | Where-Object { [string]$_.Branch -eq "active-branch" } | Select-Object -First 1
        $sizeIncompleteInventory = $inventory | Where-Object { [string]$_.Branch -eq "size-incomplete-branch" } | Select-Object -First 1
        Check "active_query_valid_active_agent_retained" (
            $null -ne $activeInventory -and
            [bool]$activeInventory.ActiveSession -and
            (@($activeInventory.BlockingReasons) -join ",") -like "*active_claude_session*" -and
            (Test-Path -LiteralPath $activeWorktree)
        )
        Check "worktree_inventory_size_measured" ($null -ne $mergedInventory -and [bool]$mergedInventory.SizeKnown -and [string]$mergedInventory.SizeReason -eq "measured" -and [int64]$mergedInventory.SizeBytes -gt 0 -and [int64]$report.ReclaimedSizeBytes -gt 0) "size=$($mergedInventory.SizeBytes) reclaimed=$($report.ReclaimedSizeBytes)"
        Check "worktree_inventory_fields_reported" (
            $null -ne $mergedInventory -and
            [string]$mergedInventory.ManagedRoot -like "*.claude*worktrees*" -and
            [string]$mergedInventory.Head -match "^[0-9a-f]{40}$" -and
            $null -ne $mergedInventory.OwnedByRepo -and
            $null -ne $mergedInventory.Dirty -and
            $null -ne $mergedInventory.IgnoredUnknown -and
            $null -ne $mergedInventory.Locked -and
            $null -ne $mergedInventory.ActiveSession -and
            $null -ne $mergedInventory.SizeReason -and
            $null -ne $mergedInventory.SizeErrors -and
            [string]$mergedInventory.Result -eq "REMOVED" -and
            [string]$mergedInventory.Reason -ne ""
        ) "inventory=$($mergedInventory | ConvertTo-Json -Compress)"
        Check "size_incomplete_inventory_reported" (
            $null -ne $sizeIncompleteInventory -and
            -not [bool]$sizeIncompleteInventory.SizeKnown -and
            [string]$sizeIncompleteInventory.SizeReason -eq "incomplete_measurement" -and
            @($sizeIncompleteInventory.SizeErrors).Count -gt 0 -and
            (@($sizeIncompleteInventory.SizeErrors) -join ";") -like "*ENUM_FAILED*" -and
            [string]$sizeIncompleteInventory.Result -eq "REMOVED"
        ) "inventory=$($sizeIncompleteInventory | ConvertTo-Json -Compress)"
        $knownRemovedSum = [int64]0
        foreach ($entry in $inventory) {
            if ([string]$entry.Result -like "REMOVED*" -and [bool]$entry.SizeKnown) {
                $knownRemovedSum += [int64]$entry.SizeBytes
            }
        }
        Check "size_incomplete_excluded_from_reclaimed" (
            [int64]$report.ReclaimedSizeBytes -eq $knownRemovedSum -and
            -not [bool]$report.ReclaimedSizeComplete -and
            (@($report.ReclaimedUnknownSizeWorktrees) -join "`n") -like "*size-incomplete-wt*" -and
            (@($report.ReclaimedUnknownSizeWorktrees) -join "`n") -like "*incomplete_measurement*"
        ) "reclaimed=$($report.ReclaimedSizeBytes) knownSum=$knownRemovedSum unknown=$(@($report.ReclaimedUnknownSizeWorktrees) -join '|')"
    }

    # =====================================================================
    # Part A2: failed physical removal reports MISSING and retains branch
    # =====================================================================
    $failRepo = Join-Path $root "fail-repo"
    New-Item -ItemType Directory -Path $failRepo -Force | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("init", "-q", "-b", "main") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("config", "user.email", "test@example.invalid") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("config", "user.name", "test") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("config", "commit.gpgsign", "false") | Out-Null
    Set-Content -LiteralPath (Join-Path $failRepo ".gitignore") -Value ".claude/"
    Set-Content -LiteralPath (Join-Path $failRepo "base.txt") -Value "base"
    Invoke-GitIn -Path $failRepo -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("commit", "-q", "-m", "base") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("switch", "-q", "-c", "fail-remove", "main") | Out-Null
    Set-Content -LiteralPath (Join-Path $failRepo "held.txt") -Value "held"
    Invoke-GitIn -Path $failRepo -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("commit", "-q", "-m", "fail-remove commit") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("switch", "-q", "main") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("merge", "-q", "--no-ff", "-m", "merge fail-remove", "fail-remove") | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("update-ref", "refs/remotes/origin/main", "main") | Out-Null
    $failManagedRoot = Join-Path (Join-Path $failRepo ".claude") "worktrees"
    $failWorktree = Join-Path $failManagedRoot "fail-remove-wt"
    New-Item -ItemType Directory -Path $failManagedRoot -Force | Out-Null
    Invoke-GitIn -Path $failRepo -Arguments @("worktree", "add", "-q", $failWorktree, "fail-remove") | Out-Null
    $heldPath = Join-Path $failWorktree "held.txt"
    $heldStream = [System.IO.File]::Open($heldPath, "Open", "ReadWrite", "ReadWrite")
    $oldNoGh = $env:VIDEO_DIRECTOR_CLEANUP_NO_GH
    $failOldPath = $env:PATH
    $env:VIDEO_DIRECTOR_CLEANUP_NO_GH = "1"
    # Keep the active-session gate deterministic on clean CI runners where no
    # ambient claude CLI exists; the existing stub reports only the Part A
    # fixture path, which is outside failRepo.
    $env:PATH = $stubDir + [System.IO.Path]::PathSeparator + $failOldPath
    Push-Location $failRepo
    try {
        $failOutput = & pwsh -NoProfile -ExecutionPolicy Bypass -File $cleanupScript `
            -Remote origin -BaseRef refs/remotes/origin/main -Apply 2>&1
        $failExit = $LASTEXITCODE
    } finally {
        Pop-Location
        $env:PATH = $failOldPath
        if ($null -eq $oldNoGh) { Remove-Item Env:\VIDEO_DIRECTOR_CLEANUP_NO_GH -ErrorAction SilentlyContinue }
        else { $env:VIDEO_DIRECTOR_CLEANUP_NO_GH = $oldNoGh }
    }
    try { $heldStream.Dispose() } catch { }
    $failText = ($failOutput | Out-String)
    $failReport = $null
    try { $failReport = $failText.Substring($failText.IndexOf("{")).Trim() | ConvertFrom-Json } catch { }
    Check "failed_removal_exit_nonzero" ($failExit -ne 0) "exit=$failExit"
    Check "failed_removal_report_missing" ($null -ne $failReport -and [string]$failReport.CleanupStatus -eq "MISSING") "status=$($failReport.CleanupStatus)"
    Check "failed_removal_operation_reported" ($null -ne $failReport -and (@($failReport.MissingOperations) -join "`n") -like "*worktree_remove_failed*")
    Check "failed_removal_branch_retained" ($null -ne $failReport -and (@($failReport.RetainedBranches) -join "`n") -like "*fail-remove*")
    $failBranchesAfter = @(Invoke-GitIn -Path $failRepo -Arguments @("for-each-ref", "--format=%(refname:short)", "refs/heads") | ForEach-Object { $_.Trim() })
    Check "failed_removal_branch_ref_present" ($failBranchesAfter -contains "fail-remove")
    Check "failed_removal_directory_still_exists" (Test-Path -LiteralPath $failWorktree)

    # Invalid legacy root must fail closed and never scan an arbitrary path.
    $oldLegacyForInvalid = $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT
    $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT = [System.IO.Path]::GetPathRoot($failRepo)
    Push-Location $failRepo
    try {
        $invalidLegacyOutput = & pwsh -NoProfile -ExecutionPolicy Bypass -File $cleanupScript `
            -Remote origin -BaseRef refs/remotes/origin/main -Apply 2>&1
        $invalidLegacyExit = $LASTEXITCODE
    } finally {
        Pop-Location
        if ($null -eq $oldLegacyForInvalid) { Remove-Item Env:\VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT -ErrorAction SilentlyContinue }
        else { $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT = $oldLegacyForInvalid }
    }
    Check "invalid_legacy_root_fails_closed" ($invalidLegacyExit -ne 0 -and (($invalidLegacyOutput | Out-String) -like "*UNSAFE_LEGACY_WORKTREE_ROOT*")) "exit=$invalidLegacyExit"

    # =====================================================================
    # Part A3: active Claude session query fail-closed scenarios
    # =====================================================================
    $queryRepo = Join-Path $root "query-repo"
    New-Item -ItemType Directory -Path $queryRepo -Force | Out-Null
    Invoke-GitIn -Path $queryRepo -Arguments @("init", "-q", "-b", "main") | Out-Null
    Invoke-GitIn -Path $queryRepo -Arguments @("config", "user.email", "test@example.invalid") | Out-Null
    Invoke-GitIn -Path $queryRepo -Arguments @("config", "user.name", "test") | Out-Null
    Invoke-GitIn -Path $queryRepo -Arguments @("config", "commit.gpgsign", "false") | Out-Null
    Set-Content -LiteralPath (Join-Path $queryRepo ".gitignore") -Value ".claude/"
    Set-Content -LiteralPath (Join-Path $queryRepo "base.txt") -Value "base"
    Invoke-GitIn -Path $queryRepo -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $queryRepo -Arguments @("commit", "-q", "-m", "base") | Out-Null
    $queryManagedRoot = Join-Path (Join-Path $queryRepo ".claude") "worktrees"
    New-Item -ItemType Directory -Path $queryManagedRoot -Force | Out-Null
    $queryScenarios = @("missing", "nonzero", "malformed", "invalid-schema", "empty")
    foreach ($scenario in $queryScenarios) {
        $branch = "query-$scenario"
        Invoke-GitIn -Path $queryRepo -Arguments @("switch", "-q", "-c", $branch, "main") | Out-Null
        Set-Content -LiteralPath (Join-Path $queryRepo "$scenario.txt") -Value $scenario
        Invoke-GitIn -Path $queryRepo -Arguments @("add", ".") | Out-Null
        Invoke-GitIn -Path $queryRepo -Arguments @("commit", "-q", "-m", "$branch commit") | Out-Null
        Invoke-GitIn -Path $queryRepo -Arguments @("switch", "-q", "main") | Out-Null
        Invoke-GitIn -Path $queryRepo -Arguments @("merge", "-q", "--no-ff", "-m", "merge $branch", $branch) | Out-Null
    }
    foreach ($scenario in $queryScenarios) {
        $branch = "query-$scenario"
        $wt = Join-Path $queryManagedRoot "query-$scenario"
        Invoke-GitIn -Path $queryRepo -Arguments @("worktree", "add", "-q", $wt, $branch) | Out-Null
    }
    Invoke-GitIn -Path $queryRepo -Arguments @("update-ref", "refs/remotes/origin/main", "main") | Out-Null

    $pwshExe = (Get-Command pwsh -CommandType Application | Select-Object -First 1).Source
    $gitDir = Split-Path -Parent (Get-Command git -CommandType Application | Select-Object -First 1).Source
    $pwshDir = Split-Path -Parent $pwshExe
    $baseNoClaudePath = @(
        $gitDir,
        $pwshDir,
        (Join-Path $env:SystemRoot "System32"),
        $env:SystemRoot
    ) -join [System.IO.Path]::PathSeparator
    $queryStubRoot = Join-Path $root "query-stubs"
    New-Item -ItemType Directory -Path $queryStubRoot -Force | Out-Null

    $queryExpectations = @(
        @{ name = "missing"; label = "active_query_cli_missing_fail_closed"; available = $false; error = "CLAUDE_CLI_UNAVAILABLE"; script = $null },
        @{ name = "nonzero"; label = "active_query_nonzero_exit_empty_stdout_fail_closed"; available = $true; error = "CLAUDE_AGENTS_NONZERO_EXIT_7"; script = @("@echo off", "exit /b 7") },
        @{ name = "malformed"; label = "active_query_malformed_json_fail_closed"; available = $true; error = "CLAUDE_AGENTS_INVALID_JSON"; script = @("@echo off", 'echo [{"cwd": ]', "exit /b 0") },
        @{ name = "invalid-schema"; label = "active_query_invalid_schema_fail_closed"; available = $true; error = "CLAUDE_AGENTS_INVALID_SCHEMA"; script = @("@echo off", 'echo [{"cwd":123}]', "exit /b 0") },
        @{ name = "empty"; label = "active_query_valid_empty_result_removes_worktree"; available = $true; error = ""; script = @("@echo off", "echo []", "exit /b 0") }
    )
    $oldPathForQuery = $env:PATH
    $oldNoGhForQuery = $env:VIDEO_DIRECTOR_CLEANUP_NO_GH
    $oldLegacyForQuery = $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT
    $env:VIDEO_DIRECTOR_CLEANUP_NO_GH = "1"
    Remove-Item Env:\VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT -ErrorAction SilentlyContinue
    try {
        foreach ($case in $queryExpectations) {
            $scenario = [string]$case.name
            $scenarioStubDir = Join-Path $queryStubRoot $scenario
            New-Item -ItemType Directory -Path $scenarioStubDir -Force | Out-Null
            if ($null -ne $case.script) {
                Set-Content -LiteralPath (Join-Path $scenarioStubDir "claude.cmd") -Encoding ASCII -Value $case.script
                $env:PATH = $scenarioStubDir + [System.IO.Path]::PathSeparator + $baseNoClaudePath
            } else {
                $env:PATH = $baseNoClaudePath
            }
            $queryOutput = $null
            $queryExit = 1
            Push-Location $queryRepo
            try {
                $queryOutput = & $pwshExe -NoProfile -ExecutionPolicy Bypass -File $cleanupScript `
                    -Remote origin -BaseRef refs/remotes/origin/main -Apply 2>&1
                $queryExit = $LASTEXITCODE
            } finally {
                Pop-Location
            }
            $queryText = ($queryOutput | Out-String)
            $queryReport = $null
            try { $queryReport = $queryText.Substring($queryText.IndexOf("{")).Trim() | ConvertFrom-Json } catch { }
            $queryWt = Join-Path $queryManagedRoot "query-$scenario"
            $queryBranch = "query-$scenario"
            $queryBranches = @(Invoke-GitIn -Path $queryRepo -Arguments @("for-each-ref", "--format=%(refname:short)", "refs/heads") | ForEach-Object { $_.Trim() })
            $queryInv = if ($null -ne $queryReport) {
                @($queryReport.WorktreeInventory) | Where-Object { [string]$_.Branch -eq $queryBranch } | Select-Object -First 1
            } else { $null }
            if ($case.label -eq "active_query_valid_empty_result_removes_worktree") {
                Check $case.label (
                    $queryExit -eq 0 -and
                    $null -ne $queryReport -and
                    [bool]$queryReport.ActiveSessionQuery.Available -and
                    -not [bool]$queryReport.ActiveSessionQuery.Failed -and
                    [int]$queryReport.ActiveSessionQuery.Count -eq 0 -and
                    -not (Test-Path -LiteralPath $queryWt) -and
                    -not ($queryBranches -contains $queryBranch)
                ) "exit=$queryExit query=$($queryReport.ActiveSessionQuery | ConvertTo-Json -Compress) exists=$(Test-Path -LiteralPath $queryWt)"
            } else {
                Check $case.label (
                    $queryExit -eq 0 -and
                    $null -ne $queryReport -and
                    [bool]$queryReport.ActiveSessionQuery.Available -eq [bool]$case.available -and
                    [bool]$queryReport.ActiveSessionQuery.Failed -and
                    ([string]$queryReport.ActiveSessionQuery.Error) -like ("*" + [string]$case.error + "*") -and
                    (Test-Path -LiteralPath $queryWt) -and
                    ($queryBranches -contains $queryBranch) -and
                    $null -ne $queryInv -and
                    (@($queryInv.BlockingReasons) -join ",") -like "*active_session_query_failed*" -and
                    [string]$queryInv.Result -eq "RETAINED"
                ) "exit=$queryExit query=$($queryReport.ActiveSessionQuery | ConvertTo-Json -Compress) exists=$(Test-Path -LiteralPath $queryWt) inv=$($queryInv | ConvertTo-Json -Compress)"
            }
        }
    } finally {
        $env:PATH = $oldPathForQuery
        if ($null -eq $oldNoGhForQuery) { Remove-Item Env:\VIDEO_DIRECTOR_CLEANUP_NO_GH -ErrorAction SilentlyContinue }
        else { $env:VIDEO_DIRECTOR_CLEANUP_NO_GH = $oldNoGhForQuery }
        if ($null -eq $oldLegacyForQuery) { Remove-Item Env:\VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT -ErrorAction SilentlyContinue }
        else { $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT = $oldLegacyForQuery }
    }

    # =====================================================================
    # Part B: orphan-run-temp process identity rules
    # =====================================================================
    $badRef = Join-Path $root "bad-ref"
    New-Item -ItemType Directory -Path $badRef -Force | Out-Null
    Invoke-GitIn -Path $badRef -Arguments @("init", "-q", "-b", "main") | Out-Null
    Invoke-GitIn -Path $badRef -Arguments @("config", "user.email", "test@example.invalid") | Out-Null
    Invoke-GitIn -Path $badRef -Arguments @("config", "user.name", "test") | Out-Null

    $dead = Start-DummyProcess -Seconds 1
    $dead.WaitForExit()
    $deadPid = $dead.Id
    $deadStart = Get-RealStartTime -ProcessId $deadPid
    Check "dead_pid_is_gone" (Test-ProcessGone -ProcessId $deadPid -StartTimeIso $deadStart)

    $live = Start-DummyProcess -Seconds 120
    $dummyProcesses.Add($live)
    $liveStart = Get-RealStartTime -ProcessId $live.Id
    Check "live_pid_with_exact_start_is_not_gone" (-not (Test-ProcessGone -ProcessId $live.Id -StartTimeIso $liveStart))
    Check "pid_reuse_detected_by_start_time" (Test-ProcessGone -ProcessId $live.Id -StartTimeIso ([datetime]$liveStart).AddHours(-1).ToString("o"))
    Check "live_pid_without_start_time_is_not_gone" (-not (Test-ProcessGone -ProcessId $live.Id -StartTimeIso ""))
    $reusedPid = Start-DummyProcess -Seconds 120
    $dummyProcesses.Add($reusedPid)

    $tempBase = Join-Path $root "runs"
    $currentRun = Join-Path $tempBase "current-run"
    New-Item -ItemType Directory -Path $currentRun -Force | Out-Null

    function New-OrphanRun {
        param(
            [string]$Name,
            $WrapperPid,
            [string]$WrapperStart,
            $ClaudePid = 0,
            [string]$ClaudeStart = "",
            [int[]]$ExtraPids = @()
        )
        $dir = Join-Path $tempBase $Name
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $record = [ordered]@{
            run_id = $Name
            wrapper_pid = $WrapperPid
            wrapper_started_at = $WrapperStart
            claude_pid = $ClaudePid
            claude_started_at = $ClaudeStart
            extra_pids = @($ExtraPids)
            repository = $repo
        }
        $record | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dir "run.json")
        return $dir
    }

    $missingMeta = Join-Path $tempBase "missing-metadata"
    New-Item -ItemType Directory -Path $missingMeta -Force | Out-Null
    $badMeta = Join-Path $tempBase "bad-metadata"
    New-Item -ItemType Directory -Path $badMeta -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $badMeta "run.json") -Value "{ not json"

    $deadDir = New-OrphanRun -Name "dead-run" -WrapperPid $deadPid -WrapperStart $deadStart
    $liveWrapperDir = New-OrphanRun -Name "live-wrapper" -WrapperPid $live.Id -WrapperStart $liveStart
    $liveChildDir = New-OrphanRun -Name "live-child" -WrapperPid $deadPid -WrapperStart $deadStart `
        -ClaudePid $live.Id -ClaudeStart $liveStart
    $reusedDir = New-OrphanRun -Name "reused-pid" -WrapperPid $deadPid -WrapperStart $deadStart `
        -ClaudePid $reusedPid.Id -ClaudeStart ([datetime](Get-RealStartTime -ProcessId $reusedPid.Id)).AddHours(-2).ToString("o")
    $lockedDir = New-OrphanRun -Name "locked-run" -WrapperPid $deadPid -WrapperStart $deadStart
    $lockFile = Join-Path $lockedDir "held.lock"
    Set-Content -LiteralPath $lockFile -Value "held"
    $lockStream = [System.IO.File]::Open($lockFile, "Open", "ReadWrite", "None")

    $warnings = @(& { Remove-OrphanRunTemps -TempBase $tempBase -CurrentRunTemp $currentRun } 3>&1 6>&1)
    $warningText = ($warnings | Out-String)

    Check "current_run_kept" (Test-Path -LiteralPath $currentRun)
    Check "orphan_without_metadata_retained" (Test-Path -LiteralPath $missingMeta)
    Check "orphan_with_malformed_metadata_retained" (Test-Path -LiteralPath $badMeta)
    Check "orphan_with_dead_processes_removed" (-not (Test-Path -LiteralPath $deadDir))
    Check "orphan_with_live_wrapper_retained" (Test-Path -LiteralPath $liveWrapperDir)
    Check "orphan_with_dead_wrapper_and_live_child_retained" (Test-Path -LiteralPath $liveChildDir) "a live Claude child must block deletion"
    Check "orphan_with_reused_pid_removed" (-not (Test-Path -LiteralPath $reusedDir))
    Check "orphan_with_locked_file_retained" (Test-Path -LiteralPath $lockedDir)
    Check "retained_reason_reported" ($warningText -like "*ORPHAN_TEMP_RETAINED*")

    $lockStream.Dispose()
    $lockStream = $null

    # =====================================================================
    # Part B2: structured process identities and the run-temp deletion gate
    # =====================================================================
    $gateRoot = Join-Path $root "gate-runs"
    New-Item -ItemType Directory -Path $gateRoot -Force | Out-Null
    $gateCurrent = Join-Path $gateRoot "current-run"
    New-Item -ItemType Directory -Path $gateCurrent -Force | Out-Null

    $descLive = Start-DummyProcess -Seconds 120
    $dummyProcesses.Add($descLive)
    Start-Sleep -Milliseconds 300
    $descStart = Get-RealStartTime -ProcessId $descLive.Id
    Check "descendant_start_time_observed" ($null -ne $descStart) "pid=$($descLive.Id)"

    function New-IdentityRun {
        param(
            [string]$Name,
            [object[]]$Identities = @(),
            $DescendantsComplete = $true,
            $ClaudePid = 0,
            $ClaudeStart = $null,
            [string]$JobName = "",
            $JobCreated = $null
        )
        $dir = Join-Path $gateRoot $Name
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $record = [ordered]@{
            run_id = $Name
            wrapper_pid = $deadPid
            wrapper_started_at = $deadStart
            claude_pid = $ClaudePid
            claude_started_at = $ClaudeStart
            extra_pids = @($Identities)
            descendants_complete = $DescendantsComplete
            repository = $repo
        }
        if ($JobName) {
            $record["job_name"] = $JobName
            $record["job_created"] = [bool]$JobCreated
        }
        $record | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $dir "run.json")
        return $dir
    }

    $matchingDir = New-IdentityRun -Name "descendant-matching" `
        -Identities @(@{ pid = $descLive.Id; started_at = $descStart })
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $matchingDir "run.json") -IncludeWrapper
    Check "structured_descendant_matching_start_retained" (-not $gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $reusedDir = New-IdentityRun -Name "descendant-reused" `
        -Identities @(@{ pid = $descLive.Id; started_at = ([datetime]$descStart).AddHours(-2).ToString("o") })
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $reusedDir "run.json") -IncludeWrapper
    Check "structured_descendant_reused_pid_removable" ($gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $missingStartDir = New-IdentityRun -Name "descendant-missing-start" `
        -Identities @(@{ pid = $descLive.Id })
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $missingStartDir "run.json") -IncludeWrapper
    Check "structured_descendant_missing_start_retained" (-not $gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $damagedStartDir = New-IdentityRun -Name "descendant-damaged-start" `
        -Identities @(@{ pid = $descLive.Id; started_at = "not-a-timestamp" })
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $damagedStartDir "run.json") -IncludeWrapper
    Check "structured_descendant_damaged_start_retained" (-not $gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $invalidEntryDir = New-IdentityRun -Name "invalid-entry" -Identities @("garbage")
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $invalidEntryDir "run.json") -IncludeWrapper
    Check "invalid_extra_pid_entry_retained" (-not $gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $incompleteDir = New-IdentityRun -Name "incomplete-sampling" -DescendantsComplete $false
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $incompleteDir "run.json") -IncludeWrapper
    Check "incomplete_process_sampling_retained" (-not $gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $legacyLiveDir = New-IdentityRun -Name "legacy-live" -Identities @($descLive.Id)
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $legacyLiveDir "run.json") -IncludeWrapper
    Check "legacy_integer_live_retained" (-not $gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $legacyDeadDir = New-IdentityRun -Name "legacy-dead" -Identities @($deadPid)
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $legacyDeadDir "run.json") -IncludeWrapper
    Check "legacy_integer_dead_removable" ($gate.Safe) "reasons=$($gate.Reasons -join ',')"

    $mergeList = New-Object System.Collections.Generic.List[object]
    [void](Merge-ProcessIdentities -Existing $mergeList -New @(@{ pid = 4242; started_at = "2026-01-01T00:00:00Z" }))
    [void](Merge-ProcessIdentities -Existing $mergeList -New @(@{ pid = 4242; started_at = "2026-01-02T00:00:00Z" }))
    [void](Merge-ProcessIdentities -Existing $mergeList -New @(@{ pid = 4242; started_at = "2026-01-01T00:00:00Z" }))
    Check "pid_reuse_creates_distinct_identities" ($mergeList.Count -eq 2) "count=$($mergeList.Count)"

    # Current-run gate: a live descendant must block deletion even though the
    # wrapper that owns the directory is this test process (alive).  Once the
    # descendant exits, the next sweep must reclaim the directory.
    $currentGateDir = New-IdentityRun -Name "current-gate" `
        -Identities @(@{ pid = $descLive.Id; started_at = $descStart }) `
        -ClaudePid $deadPid -ClaudeStart $deadStart
    $currentGate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $currentGateDir "run.json")
    Check "current_run_gate_blocks_live_descendant" (-not $currentGate.Safe) "reasons=$($currentGate.Reasons -join ',')"

    Stop-Quietly -Process $descLive
    Start-Sleep -Milliseconds 500
    $currentGateAfter = Test-RunTempSafeToRemove -MetadataPath (Join-Path $currentGateDir "run.json")
    Check "current_run_gate_allows_after_descendant_exit" ($currentGateAfter.Safe)

    Remove-OrphanRunTemps -TempBase $gateRoot -CurrentRunTemp $gateCurrent
    Check "next_run_sweep_removes_reclaimed_run" (-not (Test-Path -LiteralPath $currentGateDir))
    Check "next_run_sweep_keeps_incomplete_sampling" (Test-Path -LiteralPath $incompleteDir)
    Check "next_run_sweep_keeps_invalid_entry" (Test-Path -LiteralPath $invalidEntryDir)

    # =====================================================================
    # Part B3: named Job Object lifetime authority
    # =====================================================================
    $jobRoot = Join-Path $root "job-runs"
    New-Item -ItemType Directory -Path $jobRoot -Force | Out-Null
    $jobCurrent = Join-Path $jobRoot "current-run"
    New-Item -ItemType Directory -Path $jobCurrent -Force | Out-Null
    $powershellExe = Join-Path $env:SystemRoot "System32/WindowsPowerShell/v1.0/powershell.exe"

    $jobName = "Local\VideoDirectorClaudeRun_fixture-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
    $jobHandle = [JobObjectNative]::Create($jobName)
    Check "job_limit_flags_are_zero" ([JobObjectNative]::LimitFlags($jobHandle) -eq 0)
    Check "job_active_starts_empty" ([JobObjectNative]::ActiveProcesses($jobHandle) -eq 0)

    $memberInfo = [JobObjectNative]::StartSuspended(
        $powershellExe, "powershell.exe -NoProfile -Command Start-Sleep -Seconds 120", $root)
    [JobObjectNative]::Assign($jobHandle, $memberInfo.hProcess)
    Check "job_assignment_contains_process" ([JobObjectNative]::Contains($jobHandle, $memberInfo.hProcess))
    [JobObjectNative]::Resume($memberInfo.hThread)
    Start-Sleep -Milliseconds 500
    Check "job_active_counts_member" ([JobObjectNative]::ActiveProcesses($jobHandle) -eq 1) `
        "active=$([JobObjectNative]::ActiveProcesses($jobHandle))"

    # Assignment of an invalid process handle must fail, never be ignored.
    $assignmentFailed = $false
    try { [JobObjectNative]::Assign($jobHandle, [IntPtr]::Zero) } catch { $assignmentFailed = $true }
    Check "job_assignment_failure_detected" $assignmentFailed

    # Query through a closed handle must throw so the caller retains.
    $staleJob = [JobObjectNative]::Create(
        "Local\VideoDirectorClaudeRun_stale-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    [JobObjectNative]::Close($staleJob)
    $queryFailureDir = New-IdentityRun -Name "job-query-failure" -JobName $jobName -JobCreated $true
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $queryFailureDir "run.json") -JobHandle $staleJob
    Check "job_query_failure_retains" (-not $gate.Safe -and (@($gate.Reasons) -match "job_query_failed")) `
        "reasons=$($gate.Reasons -join ',')"

    # job_created=false together with a Claude PID is contradictory.
    $contradictoryDir = New-IdentityRun -Name "job-contradictory" -JobName $jobName `
        -JobCreated $false -ClaudePid $deadPid -ClaudeStart $deadStart
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $contradictoryDir "run.json")
    Check "job_not_created_with_claude_retained" (-not $gate.Safe)

    # A job name outside the allowed per-run namespace is fail-closed.
    $invalidJobDir = New-IdentityRun -Name "job-invalid-name"
    $invalidMetaPath = Join-Path $invalidJobDir "run.json"
    $invalidRecord = Get-Content -LiteralPath $invalidMetaPath -Raw | ConvertFrom-Json
    $invalidRecord | Add-Member -NotePropertyName job_name -NotePropertyValue "Global\NotAllowed" -Force
    $invalidRecord | Add-Member -NotePropertyName job_created -NotePropertyValue $true -Force
    $invalidRecord | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $invalidMetaPath
    $gate = Test-RunTempSafeToRemove -MetadataPath $invalidMetaPath
    Check "job_invalid_name_retained" (-not $gate.Safe)

    # A live job member blocks the gate even when every recorded identity is gone.
    $jobGateDir = New-IdentityRun -Name "job-live-member" -JobName $jobName -JobCreated $true
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $jobGateDir "run.json")
    Check "job_live_member_retained" (-not $gate.Safe -and (@($gate.Reasons) -match "job_active:")) `
        "reasons=$($gate.Reasons -join ',')"

    # The keeper keeps the name openable after the creator handle closes, and
    # publishes the empty-job marker once it observes zero members.
    $keeperReady = Join-Path $jobRoot "keeper.ready"
    $keeperMarkerPath = Join-Path $jobGateDir "job-empty.marker"
    $keeper = Start-RunJobKeeper -JobName $jobName -ReadyPath $keeperReady `
        -LibraryPath (Join-Path $toolsDir "ClaudeRunTemp.ps1") -WrapperPid $PID `
        -RunId "job-live-member" -MarkerPath $keeperMarkerPath
    $deadline = (Get-Date).AddSeconds(15)
    while (-not (Test-Path -LiteralPath $keeperReady) -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 100
    }
    Check "job_keeper_ready" ((Get-Content -LiteralPath $keeperReady -Raw -ErrorAction SilentlyContinue).Trim() -eq "READY")
    [JobObjectNative]::Close($jobHandle)
    $jobHandle = [IntPtr]::Zero
    $reopenedActive = Get-NamedJobActiveProcesses -JobName $jobName
    Check "job_keeper_keeps_name_open" ($reopenedActive -eq 1) "active=$reopenedActive"

    # Stop the member: the keeper observes the empty job, publishes the marker
    # and exits; the name is gone.
    & taskkill.exe /T /F /PID $memberInfo.dwProcessId 2>&1 | Out-Null
    $deadline = (Get-Date).AddSeconds(15)
    while (-not $keeper.HasExited -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 100
        $keeper.Refresh()
    }
    Check "job_keeper_exits_when_empty" ($keeper.HasExited)
    Check "job_name_gone_after_empty" ((Get-NamedJobActiveProcesses -JobName $jobName) -eq -1)
    Check "job_empty_marker_published" (Test-Path -LiteralPath $keeperMarkerPath)
    $markerCheck = Test-JobEmptyMarker -MarkerPath $keeperMarkerPath `
        -RunId "job-live-member" -JobName $jobName
    Check "job_empty_marker_valid" $markerCheck.Valid "reason=$($markerCheck.Reason)"
    [JobObjectNative]::CloseProcessHandles($memberInfo)

    # With the job gone and a valid empty marker, the gate allows removal.
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $jobGateDir "run.json")
    Check "job_gate_allows_after_members_exit" ($gate.Safe) "reasons=$($gate.Reasons -join ',')"

    # ---- keeper fail-closed: a missing job name alone is never "empty". ----
    $missingJobName = "Local\VideoDirectorClaudeRun_missing-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
    $noMarkerDir = New-IdentityRun -Name "job-no-marker" -JobName $missingJobName -JobCreated $true
    $noMarkerPath = Join-Path $noMarkerDir "run.json"
    $gate = Test-RunTempSafeToRemove -MetadataPath $noMarkerPath
    Check "job_name_missing_without_marker_retains" (-not $gate.Safe -and (@($gate.Reasons) -match "job_name_missing_without_marker")) `
        "reasons=$($gate.Reasons -join ',')"

    # Corrupt marker.
    Set-Content -LiteralPath (Join-Path $noMarkerDir "job-empty.marker") -Value "{ not json"
    $gate = Test-RunTempSafeToRemove -MetadataPath $noMarkerPath
    Check "job_marker_corrupt_retains" (-not $gate.Safe -and (@($gate.Reasons) -match "marker_unreadable")) `
        "reasons=$($gate.Reasons -join ',')"

    # Wrong run_id in the marker.
    [void](Write-JobEmptyMarker -MarkerPath (Join-Path $noMarkerDir "job-empty.marker") `
        -RunId "another-run" -JobName $missingJobName -KeeperPid $PID `
        -KeeperStartedAt (Get-RealStartTime -ProcessId $PID))
    $gate = Test-RunTempSafeToRemove -MetadataPath $noMarkerPath
    Check "job_marker_run_id_mismatch_retains" (-not $gate.Safe -and (@($gate.Reasons) -match "marker_run_id_mismatch")) `
        "reasons=$($gate.Reasons -join ',')"

    # Wrong job_name in the marker.
    [void](Write-JobEmptyMarker -MarkerPath (Join-Path $noMarkerDir "job-empty.marker") `
        -RunId "job-no-marker" -JobName "Local\VideoDirectorClaudeRun_other" -KeeperPid $PID `
        -KeeperStartedAt (Get-RealStartTime -ProcessId $PID))
    $gate = Test-RunTempSafeToRemove -MetadataPath $noMarkerPath
    Check "job_marker_job_name_mismatch_retains" (-not $gate.Safe -and (@($gate.Reasons) -match "marker_job_name_mismatch")) `
        "reasons=$($gate.Reasons -join ',')"

    # A valid marker plus a vanished job name allows removal.
    [void](Write-JobEmptyMarker -MarkerPath (Join-Path $noMarkerDir "job-empty.marker") `
        -RunId "job-no-marker" -JobName $missingJobName -KeeperPid $PID `
        -KeeperStartedAt (Get-RealStartTime -ProcessId $PID))
    $markerCheck = Test-JobEmptyMarker -MarkerPath (Join-Path $noMarkerDir "job-empty.marker") `
        -RunId "job-no-marker" -JobName $missingJobName
    Check "job_marker_valid_for_matching_run" $markerCheck.Valid "reason=$($markerCheck.Reason)"
    $gate = Test-RunTempSafeToRemove -MetadataPath $noMarkerPath
    Check "job_name_missing_with_valid_marker_allows" ($gate.Safe) "reasons=$($gate.Reasons -join ',')"

    # A live sampled PID must not override proof from the created Job Object.
    $stalePidSweepRoot = Join-Path $gateRoot "job-stale-pid-sweep"
    $stalePidRunDir = Join-Path $stalePidSweepRoot "job-stale-pid"
    New-Item -ItemType Directory -Path $stalePidRunDir -Force | Out-Null
    $stalePidRecord = [ordered]@{
        run_id = "job-stale-pid"
        wrapper_pid = $deadPid
        wrapper_started_at = $deadStart
        claude_pid = 0
        claude_started_at = $null
        extra_pids = @(@{ pid = $descLive.Id; started_at = $descStart })
        descendants_complete = $true
        repository = $repo
        job_name = $missingJobName
        job_created = $true
    }
    $stalePidRecord | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $stalePidRunDir "run.json")
    [void](Write-JobEmptyMarker -MarkerPath (Join-Path $stalePidRunDir "job-empty.marker") `
        -RunId "job-stale-pid" -JobName $missingJobName -KeeperPid $PID `
        -KeeperStartedAt (Get-RealStartTime -ProcessId $PID))
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $stalePidRunDir "run.json") -IncludeWrapper
    Check "job_authority_ignores_legacy_stale_pid" ($gate.Safe) "reasons=$($gate.Reasons -join ',')"
    Remove-OrphanRunTemps -TempBase $stalePidSweepRoot -CurrentRunTemp ""
    Check "job_authority_orphan_sweep_removes_stale_pid_dir" (-not (Test-Path -LiteralPath $stalePidRunDir))
    Check "job_marker_write_leaves_no_temp_files" (
        @(Get-ChildItem -LiteralPath $noMarkerDir -Filter "*.tmp" -ErrorAction SilentlyContinue).Count -eq 0)

    # A live job handle reporting zero is authoritative without a marker.
    $emptyJobName = "Local\VideoDirectorClaudeRun_empty-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
    $emptyJob = [JobObjectNative]::Create($emptyJobName)
    $currentHandleDir = New-IdentityRun -Name "job-current-handle" -JobName $emptyJobName -JobCreated $true
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $currentHandleDir "run.json") `
        -JobHandle $emptyJob
    Check "job_current_handle_zero_allows_without_marker" ($gate.Safe) "reasons=$($gate.Reasons -join ',')"
    [JobObjectNative]::Close($emptyJob)

    # Keeper killed while a member is alive: name disappears with no marker, so
    # the gate must retain even after the member later exits.
    $killedKeeperName = "Local\VideoDirectorClaudeRun_killedkeeper-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
    $killedKeeperDir = New-IdentityRun -Name "job-keeper-killed" -JobName $killedKeeperName -JobCreated $true
    $killedJob = [JobObjectNative]::Create($killedKeeperName)
    $killedMember = [JobObjectNative]::StartSuspended(
        $powershellExe, "powershell.exe -NoProfile -Command Start-Sleep -Seconds 120", $root)
    [JobObjectNative]::Assign($killedJob, $killedMember.hProcess)
    [JobObjectNative]::Resume($killedMember.hThread)
    $killedKeeperReady = Join-Path $jobRoot "killed-keeper.ready"
    $killedKeeper = Start-RunJobKeeper -JobName $killedKeeperName -ReadyPath $killedKeeperReady `
        -LibraryPath (Join-Path $toolsDir "ClaudeRunTemp.ps1") -WrapperPid $PID `
        -RunId "job-keeper-killed" -MarkerPath (Join-Path $killedKeeperDir "job-empty.marker")
    $deadline = (Get-Date).AddSeconds(15)
    while (-not (Test-Path -LiteralPath $killedKeeperReady) -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 100
    }
    Check "killed_keeper_ready" ((Get-Content -LiteralPath $killedKeeperReady -Raw -ErrorAction SilentlyContinue).Trim() -eq "READY")
    & taskkill.exe /T /F /PID $killedKeeper.Id 2>&1 | Out-Null
    Start-Sleep -Milliseconds 500
    [JobObjectNative]::Close($killedJob)
    Start-Sleep -Milliseconds 300
    Check "killed_keeper_name_gone_with_live_member" ((Get-NamedJobActiveProcesses -JobName $killedKeeperName) -eq -1)
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $killedKeeperDir "run.json")
    Check "killed_keeper_without_marker_retains" (-not $gate.Safe -and (@($gate.Reasons) -match "job_name_missing_without_marker")) `
        "reasons=$($gate.Reasons -join ',')"
    & taskkill.exe /T /F /PID $killedMember.dwProcessId 2>&1 | Out-Null
    [JobObjectNative]::CloseProcessHandles($killedMember)
    Start-Sleep -Milliseconds 500
    $gate = Test-RunTempSafeToRemove -MetadataPath (Join-Path $killedKeeperDir "run.json")
    Check "killed_keeper_after_member_exit_still_retains" (-not $gate.Safe) `
        "reasons=$($gate.Reasons -join ',')"

    # =====================================================================
    # Part C: wrapper TEMP/TMP/TMPDIR lifecycle end-to-end
    # =====================================================================
    $wrapperRoot = Join-Path $root "wrapper"
    New-Item -ItemType Directory -Path (Join-Path $wrapperRoot "tools") -Force | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("init", "-q", "-b", "main") | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("config", "user.email", "test@example.invalid") | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("config", "user.name", "test") | Out-Null
    Set-Content -LiteralPath (Join-Path $wrapperRoot "seed.txt") -Value "seed"
    Invoke-GitIn -Path $wrapperRoot -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("commit", "-q", "-m", "seed") | Out-Null
    $bareOrigin = Join-Path $root "origin.git"
    Invoke-GitIn -Path $wrapperRoot -Arguments @("init", "-q", "--bare", $bareOrigin) | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("remote", "add", "origin", $bareOrigin) | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("push", "-q", "-u", "origin", "main") | Out-Null
    Invoke-GitIn -Path $wrapperRoot -Arguments @("update-ref", "refs/remotes/origin/main", "main") | Out-Null

    $cleanupLog = Join-Path $root "cleanup-calls.log"
    $cleanupStub = Join-Path $wrapperRoot "tools/cleanup_merged_local_branches.ps1"
    Set-Content -LiteralPath $cleanupStub -Value @(
        '$line = "CLEANUP " + ($args -join " ") + " |CLAUDE_CONFIG_DIR=" + $env:CLAUDE_CONFIG_DIR + " |LOCALAPPDATA=" + $env:LOCALAPPDATA',
        'Add-Content -LiteralPath $env:VD_CLEANUP_LOG -Value $line',
        'exit 0'
    )
    $env:VD_CLEANUP_LOG = $cleanupLog

    # Run the real wrapper source from the fixture repo with a spy helper that
    # records TEMP/TMP/TMPDIR before dot-sourcing the real ClaudeRunTemp.ps1.
    $fixtureWrapperScript = Join-Path $wrapperRoot "tools/Invoke-ClaudeCodeRun.ps1"
    Copy-Item -LiteralPath $wrapperScript -Destination $fixtureWrapperScript -Force
    $helperProbeFile = Join-Path $root "helper-env.txt"
    $env:VD_HELPER_ENV_PROBE = $helperProbeFile
    $realLibraryPath = (Resolve-Path -LiteralPath $tempLibrary).Path
    $quotedRealLibrary = "'" + $realLibraryPath.Replace("'", "''") + "'"
    $fixtureHelper = Join-Path $wrapperRoot "tools/ClaudeRunTemp.ps1"
    Set-Content -LiteralPath $fixtureHelper -Encoding UTF8 -Value @(
        'if ($env:VD_HELPER_ENV_PROBE -and -not (Test-Path -LiteralPath $env:VD_HELPER_ENV_PROBE)) {',
        '    @("TEMP=$env:TEMP", "TMP=$env:TMP", "TMPDIR=$env:TMPDIR") | Set-Content -LiteralPath $env:VD_HELPER_ENV_PROBE',
        '}',
        ". $quotedRealLibrary"
    )

    $probeFile = Join-Path $root "claude-env.txt"
    $env:CLAUDE_PROBE = $probeFile
    $claudeStub = Join-Path $stubDir "claude.cmd"
    Set-Content -LiteralPath $claudeStub -Encoding ASCII -Value @(
        "@echo off",
        "echo TEMP=%TEMP%> `"%CLAUDE_PROBE%`"",
        "echo TMP=%TMP%>> `"%CLAUDE_PROBE%`"",
        "echo TMPDIR=%TMPDIR%>> `"%CLAUDE_PROBE%`"",
        "echo RUN_TEMP=%VIDEO_DIRECTOR_RUN_TEMP%>> `"%CLAUDE_PROBE%`"",
        "echo CLAUDE_CONFIG_DIR=%CLAUDE_CONFIG_DIR%>> `"%CLAUDE_PROBE%`"",
        "echo LOCALAPPDATA=%LOCALAPPDATA%>> `"%CLAUDE_PROBE%`"",
        "if not exist `"%LOCALAPPDATA%\claude-cli-nodejs\Cache`" mkdir `"%LOCALAPPDATA%\claude-cli-nodejs\Cache`" >nul 2>&1",
        "echo probe> `"%LOCALAPPDATA%\claude-cli-nodejs\Cache\mcp-probe.log`"",
        "exit /b 0"
    )

    # The machine temp (potentially C:) must never receive this project's runs.
    $wrapperTemp = Join-Path $root "machine-temp"
    New-Item -ItemType Directory -Path $wrapperTemp -Force | Out-Null
    $wrapperTempBase = Join-Path $wrapperTemp "video-director-claude-runs"
    $repoTempBase = Join-Path (Join-Path (Join-Path $wrapperRoot ".claude") "tmp") "video-director-claude-runs"
    New-Item -ItemType Directory -Path $repoTempBase -Force | Out-Null
    # A pre-existing orphan in the D-drive repo temp base must be swept.
    $preOrphan = Join-Path $repoTempBase "pre-existing-orphan"
    New-Item -ItemType Directory -Path $preOrphan -Force | Out-Null
    ([ordered]@{
        run_id = "pre-existing-orphan"
        wrapper_pid = $deadPid
        wrapper_started_at = $deadStart
        claude_pid = 0
        claude_started_at = $null
        extra_pids = @()
        repository = $wrapperRoot
    } | ConvertTo-Json) | Set-Content -LiteralPath (Join-Path $preOrphan "run.json")

    $env:PATH = $stubDir + [System.IO.Path]::PathSeparator + $oldPath
    $oldMachineTemp = $env:TEMP
    $oldMachineTmp = $env:TMP
    $oldMachineTmpDir = $env:TMPDIR
    $oldClaudeConfigDir = $env:CLAUDE_CONFIG_DIR
    $oldLocalAppDataEnv = $env:LOCALAPPDATA
    $sentinelConfigRoot = Join-Path $root "sentinel-claude-config"
    New-Item -ItemType Directory -Path $sentinelConfigRoot -Force | Out-Null
    $sentinelConfigFile = Join-Path $sentinelConfigRoot "settings.json"
    Set-Content -LiteralPath $sentinelConfigFile -Value '{"sentinel":true}' -Encoding UTF8
    $sentinelHashBefore = (Get-FileHash -LiteralPath $sentinelConfigFile -Algorithm SHA256).Hash
    $sentinelLocalAppData = Join-Path $root "sentinel-localappdata"
    New-Item -ItemType Directory -Path $sentinelLocalAppData -Force | Out-Null
    $sentinelLocalAppDataFile = Join-Path $sentinelLocalAppData "marker.txt"
    Set-Content -LiteralPath $sentinelLocalAppDataFile -Value "sentinel-localappdata" -Encoding UTF8
    $sentinelLocalAppDataHashBefore = (Get-FileHash -LiteralPath $sentinelLocalAppDataFile -Algorithm SHA256).Hash
    $env:CLAUDE_CONFIG_DIR = $sentinelConfigRoot
    $env:LOCALAPPDATA = $sentinelLocalAppData
    $env:TEMP = $wrapperTemp
    $env:TMP = $wrapperTemp
    $env:TMPDIR = $wrapperTemp
    Push-Location $wrapperRoot
    try {
        $wrapperOutput = & pwsh -NoProfile -ExecutionPolicy Bypass -File $fixtureWrapperScript 2>&1
        $wrapperExit = $LASTEXITCODE
    } finally {
        Pop-Location
        $env:TEMP = $oldMachineTemp
        $env:TMP = $oldMachineTmp
        $env:TMPDIR = $oldMachineTmpDir
        if ($null -eq $oldClaudeConfigDir) { Remove-Item Env:\CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue }
        else { $env:CLAUDE_CONFIG_DIR = $oldClaudeConfigDir }
        if ($null -eq $oldLocalAppDataEnv) { Remove-Item Env:\LOCALAPPDATA -ErrorAction SilentlyContinue }
        else { $env:LOCALAPPDATA = $oldLocalAppDataEnv }
        $env:PATH = $oldPath
        Remove-Item Env:\VD_HELPER_ENV_PROBE -ErrorAction SilentlyContinue
    }
    $wrapperText = ($wrapperOutput | Out-String)

    Check "wrapper_exit_zero" ($wrapperExit -eq 0) "exit=$wrapperExit output=$wrapperText"
    Check "pre_existing_orphan_swept" (-not (Test-Path -LiteralPath $preOrphan))
    Check "machine_temp_not_used" (-not (Test-Path -LiteralPath $wrapperTempBase))

    $runDirs = @(Get-ChildItem -LiteralPath $repoTempBase -Directory -ErrorAction SilentlyContinue)
    Check "wrapper_run_temp_removed" ($runDirs.Count -eq 0) "remaining=$($runDirs.Name -join ',')"
    Check "wrapper_reported_temp_cleanup_pass" ($wrapperText -like "*TEMP_CLEANUP=PASS*")

    $helperProbe = if (Test-Path -LiteralPath $helperProbeFile) { Get-Content -LiteralPath $helperProbeFile } else { @() }
    $helperTemp = (($helperProbe | Where-Object { $_ -like "TEMP=*" }) -replace "^TEMP=", "").Trim()
    $helperTmp = (($helperProbe | Where-Object { $_ -like "TMP=*" }) -replace "^TMP=", "").Trim()
    $helperTmpDir = (($helperProbe | Where-Object { $_ -like "TMPDIR=*" }) -replace "^TMPDIR=", "").Trim()
    $expectedTempRoot = [System.IO.Path]::GetFullPath((Join-Path $wrapperRoot ".claude/tmp")).TrimEnd('\','/')
    $helperTempFull = [System.IO.Path]::GetFullPath($helperTemp).TrimEnd('\','/')
    $helperTmpFull = [System.IO.Path]::GetFullPath($helperTmp).TrimEnd('\','/')
    $helperTmpDirFull = [System.IO.Path]::GetFullPath($helperTmpDir).TrimEnd('\','/')
    Check "temp_redirected_before_helper" ($helperTempFull.Equals($expectedTempRoot, [System.StringComparison]::OrdinalIgnoreCase) -and $helperTmpFull.Equals($expectedTempRoot, [System.StringComparison]::OrdinalIgnoreCase) -and $helperTmpDirFull.Equals($expectedTempRoot, [System.StringComparison]::OrdinalIgnoreCase)) "TEMP=$helperTemp TMP=$helperTmp TMPDIR=$helperTmpDir expected=$expectedTempRoot"

    $probe = if (Test-Path -LiteralPath $probeFile) { Get-Content -LiteralPath $probeFile } else { @() }
    $probeText = ($probe | Out-String)
    $probeTemp = (($probe | Where-Object { $_ -like "TEMP=*" }) -replace "^TEMP=", "").Trim()
    $probeTmp = (($probe | Where-Object { $_ -like "TMP=*" }) -replace "^TMP=", "").Trim()
    $probeTmpDir = (($probe | Where-Object { $_ -like "TMPDIR=*" }) -replace "^TMPDIR=", "").Trim()
    $probeRunTemp = (($probe | Where-Object { $_ -like "RUN_TEMP=*" }) -replace "^RUN_TEMP=", "").Trim()
    Check "claude_child_saw_isolated_temp" ($probeTemp -like "*video-director-claude-runs*") "TEMP=$probeTemp"
    Check "temp_tmp_tmpdir_agree" ($probeTemp -eq $probeTmp -and $probeTmp -eq $probeTmpDir) "TEMP=$probeTemp TMP=$probeTmp TMPDIR=$probeTmpDir"
    Check "run_temp_env_exposed" ($probeText -like "*RUN_TEMP=*video-director-claude-runs*")
    $probeTempFull = [System.IO.Path]::GetFullPath($probeTemp).TrimEnd('\','/')
    $probeRunTempFull = [System.IO.Path]::GetFullPath($probeRunTemp).TrimEnd('\','/')
    $repoTempBaseFull = [System.IO.Path]::GetFullPath($repoTempBase).TrimEnd('\','/')
    Check "child_temp_matches_run_temp_and_repo_temp_root" ($probeTempFull.Equals($probeRunTempFull, [System.StringComparison]::OrdinalIgnoreCase) -and $probeTempFull.StartsWith($repoTempBaseFull + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) "TEMP=$probeTemp RUN_TEMP=$probeRunTemp base=$repoTempBase"

    $expectedClaudeConfigRoot = [System.IO.Path]::GetFullPath((Join-Path $wrapperRoot ".claude/config")).TrimEnd('\','/')
    $probeConfigDir = (($probe | Where-Object { $_ -like "CLAUDE_CONFIG_DIR=*" }) -replace "^CLAUDE_CONFIG_DIR=", "").Trim()
    $probeConfigFull = if ($probeConfigDir) { [System.IO.Path]::GetFullPath($probeConfigDir).TrimEnd('\','/') } else { "" }
    Check "claude_child_saw_repo_claude_config_dir" ($probeConfigDir -and $probeConfigFull.Equals($expectedClaudeConfigRoot, [System.StringComparison]::OrdinalIgnoreCase)) "CLAUDE_CONFIG_DIR=$probeConfigDir expected=$expectedClaudeConfigRoot"
    Check "claude_config_dir_created_in_repo" (Test-Path -LiteralPath $expectedClaudeConfigRoot -PathType Container)
    Check "original_claude_config_dir_preserved" ((Test-Path -LiteralPath $sentinelConfigFile -PathType Leaf) -and ((Get-FileHash -LiteralPath $sentinelConfigFile -Algorithm SHA256).Hash -eq $sentinelHashBefore))

    $expectedLocalAppDataRoot = [System.IO.Path]::GetFullPath((Join-Path $wrapperRoot ".claude/localappdata")).TrimEnd('\','/')
    $probeLocalAppData = (($probe | Where-Object { $_ -like "LOCALAPPDATA=*" }) -replace "^LOCALAPPDATA=", "").Trim()
    $probeLocalAppDataFull = if ($probeLocalAppData) { [System.IO.Path]::GetFullPath($probeLocalAppData).TrimEnd('\','/') } else { "" }
    Check "claude_child_saw_repo_localappdata" ($probeLocalAppData -and $probeLocalAppDataFull.Equals($expectedLocalAppDataRoot, [System.StringComparison]::OrdinalIgnoreCase)) "LOCALAPPDATA=$probeLocalAppData expected=$expectedLocalAppDataRoot"
    Check "claude_localappdata_dir_created_in_repo" (Test-Path -LiteralPath $expectedLocalAppDataRoot -PathType Container)
    Check "claude_localappdata_mcp_log_landed_in_repo" (Test-Path -LiteralPath (Join-Path $expectedLocalAppDataRoot "claude-cli-nodejs/Cache/mcp-probe.log") -PathType Leaf)
    Check "original_localappdata_preserved" ((Test-Path -LiteralPath $sentinelLocalAppDataFile -PathType Leaf) -and ((Get-FileHash -LiteralPath $sentinelLocalAppDataFile -Algorithm SHA256).Hash -eq $sentinelLocalAppDataHashBefore))

    $cleanupCalls = if (Test-Path -LiteralPath $cleanupLog) { @(Get-Content -LiteralPath $cleanupLog) } else { @() }
    Check "branch_cleanup_ran_twice" ($cleanupCalls.Count -eq 2) "count=$($cleanupCalls.Count)"
    $sentinelFull = [System.IO.Path]::GetFullPath($sentinelConfigRoot).TrimEnd('\','/')
    $sentinelLocalAppDataFull = [System.IO.Path]::GetFullPath($sentinelLocalAppData).TrimEnd('\','/')
    $cleanupConfigDirs = @()
    $cleanupLocalAppDataDirs = @()
    foreach ($callLine in $cleanupCalls) {
        if ($callLine -match "\|CLAUDE_CONFIG_DIR=(.*?) \|LOCALAPPDATA=(.*)$") {
            $cleanupConfigDirs += $Matches[1].Trim()
            $cleanupLocalAppDataDirs += $Matches[2].Trim()
        } else {
            $cleanupConfigDirs += ""
            $cleanupLocalAppDataDirs += ""
        }
    }
    $cleanupConfigsMatch = $cleanupConfigDirs.Count -eq 2
    foreach ($dir in $cleanupConfigDirs) {
        if (-not $dir -or -not ([System.IO.Path]::GetFullPath($dir).TrimEnd('\','/')).Equals($sentinelFull, [System.StringComparison]::OrdinalIgnoreCase)) {
            $cleanupConfigsMatch = $false
        }
    }
    Check "wrapper_cleanup_keeps_original_claude_config_dir" $cleanupConfigsMatch "dirs=$($cleanupConfigDirs -join ',') sentinel=$sentinelFull"
    $cleanupLocalAppDataMatch = $cleanupLocalAppDataDirs.Count -eq 2
    foreach ($dir in $cleanupLocalAppDataDirs) {
        if (-not $dir -or -not ([System.IO.Path]::GetFullPath($dir).TrimEnd('\','/')).Equals($sentinelLocalAppDataFull, [System.StringComparison]::OrdinalIgnoreCase)) {
            $cleanupLocalAppDataMatch = $false
        }
    }
    Check "wrapper_cleanup_keeps_original_localappdata" $cleanupLocalAppDataMatch "dirs=$($cleanupLocalAppDataDirs -join ',') sentinel=$sentinelLocalAppDataFull"

    # A reparse-point temp root must fail closed before writing any run temp.
    $unsafeRoot = Join-Path $root "unsafe-wrapper"
    New-Item -ItemType Directory -Path (Join-Path $unsafeRoot "tools") -Force | Out-Null
    Invoke-GitIn -Path $unsafeRoot -Arguments @("init", "-q", "-b", "main") | Out-Null
    Invoke-GitIn -Path $unsafeRoot -Arguments @("config", "user.email", "test@example.invalid") | Out-Null
    Invoke-GitIn -Path $unsafeRoot -Arguments @("config", "user.name", "test") | Out-Null
    Set-Content -LiteralPath (Join-Path $unsafeRoot "seed.txt") -Value "seed"
    Invoke-GitIn -Path $unsafeRoot -Arguments @("add", ".") | Out-Null
    Invoke-GitIn -Path $unsafeRoot -Arguments @("commit", "-q", "-m", "seed") | Out-Null
    $unsafeClaudeDir = Join-Path $unsafeRoot ".claude"
    New-Item -ItemType Directory -Path $unsafeClaudeDir -Force | Out-Null
    $junctionTarget = Join-Path $root "junction-target"
    New-Item -ItemType Directory -Path $junctionTarget -Force | Out-Null
    $unsafeTmpLink = Join-Path $unsafeClaudeDir "tmp"
    & cmd.exe /c mklink /J $unsafeTmpLink $junctionTarget *> $null
    $junctionCreated = ($LASTEXITCODE -eq 0)
    Check "unsafe_reparse_fixture_created" $junctionCreated
    if ($junctionCreated) {
        $unsafeWrapperScript = Join-Path $unsafeRoot "tools/Invoke-ClaudeCodeRun.ps1"
        Copy-Item -LiteralPath $wrapperScript -Destination $unsafeWrapperScript -Force
        Push-Location $unsafeRoot
        try {
            $unsafeOutput = & pwsh -NoProfile -ExecutionPolicy Bypass -File $unsafeWrapperScript 2>&1
            $unsafeExit = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        $unsafeText = ($unsafeOutput | Out-String)
        Check "unsafe_reparse_temp_root_fails_closed" ($unsafeExit -ne 0 -and $unsafeText -like "*UNSAFE_TEMP_REPARSE_POINT*") "exit=$unsafeExit"
        Check "unsafe_reparse_temp_root_not_written" (-not (Test-Path -LiteralPath (Join-Path $junctionTarget "video-director-claude-runs")))
        & cmd.exe /c rmdir $unsafeTmpLink *> $null
    }

    # Native claude.exe launcher path: the wrapper must propagate the run-temp
    # environment to a real PE executable (not only the .cmd/ComSpec branch) and
    # keep the fail-closed cleanup rules for normal, abnormal and child-retaining
    # exits.  Claude Code itself resolves to claude.exe on Windows.
    $nativeStubDir = Join-Path $root "native-stub"
    New-Item -ItemType Directory -Path $nativeStubDir -Force | Out-Null
    $nativeStubSource = Join-Path $root "NativeClaudeStub.cs"
    $nativeStubExe = Join-Path $nativeStubDir "claude.exe"
    Set-Content -LiteralPath $nativeStubSource -Encoding UTF8 -Value @'
using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
public static class Program {
    public static int Main(string[] args) {
        string probe = Environment.GetEnvironmentVariable("CLAUDE_PROBE");
        string[] lines = new string[] {
            "TEMP=" + Environment.GetEnvironmentVariable("TEMP"),
            "TMP=" + Environment.GetEnvironmentVariable("TMP"),
            "TMPDIR=" + Environment.GetEnvironmentVariable("TMPDIR"),
            "RUN_TEMP=" + Environment.GetEnvironmentVariable("VIDEO_DIRECTOR_RUN_TEMP"),
            "RUN_ID=" + Environment.GetEnvironmentVariable("VIDEO_DIRECTOR_RUN_ID"),
            "WORKTREE_ROOT=" + Environment.GetEnvironmentVariable("VIDEO_DIRECTOR_WORKTREE_ROOT"),
            "CLAUDE_CONFIG_DIR=" + Environment.GetEnvironmentVariable("CLAUDE_CONFIG_DIR"),
            "LOCALAPPDATA=" + Environment.GetEnvironmentVariable("LOCALAPPDATA"),
            "ARGS=" + string.Join("|", args)
        };
        if (!string.IsNullOrEmpty(probe)) File.WriteAllLines(probe, lines);
        string mode = Environment.GetEnvironmentVariable("CLAUDE_STUB_MODE") ?? "ok";
        if (mode == "exit7") return 7;
        if (mode == "spawn-child") {
            string childScript = "@(('LOCALAPPDATA=' + $env:LOCALAPPDATA), ('CLAUDE_CONFIG_DIR=' + $env:CLAUDE_CONFIG_DIR), ('TEMP=' + $env:TEMP)) | Set-Content -LiteralPath $env:CLAUDE_CHILD_PROBE -Encoding UTF8; Start-Sleep -Seconds 3";
            string encoded = Convert.ToBase64String(System.Text.Encoding.Unicode.GetBytes(childScript));
            var psi = new ProcessStartInfo("powershell.exe", "-NoProfile -EncodedCommand " + encoded);
            psi.UseShellExecute = false;
            var child = Process.Start(psi);
            if (child != null && !string.IsNullOrEmpty(probe)) {
                File.AppendAllText(probe, "CHILD_PID=" + child.Id.ToString() + Environment.NewLine);
            }
            Thread.Sleep(150);
            return 0;
        }
        return 0;
    }
}
'@
    $nativeCompile = & powershell.exe -NoProfile -Command "Add-Type -Path '$nativeStubSource' -OutputAssembly '$nativeStubExe' -OutputType ConsoleApplication" 2>&1
    $nativeCompiled = (Test-Path -LiteralPath $nativeStubExe)
    Check "native_claude_stub_compiled" ($nativeCompiled -and -not ($nativeCompile -match "error")) "output=$($nativeCompile -join ' ')"

    $nativeOldPath = $env:PATH
    $nativeOldTemp = $env:TEMP
    $nativeOldTmp = $env:TMP
    $nativeOldTmpDir = $env:TMPDIR
    $nativeOldCleanupLog = $env:VD_CLEANUP_LOG
    $nativeOldProbe = $env:CLAUDE_PROBE
    $nativeOldMode = $env:CLAUDE_STUB_MODE
    $nativeOldRunTemp = $env:VIDEO_DIRECTOR_RUN_TEMP
    $nativeOldRunId = $env:VIDEO_DIRECTOR_RUN_ID
    $nativeOldWorktreeRoot = $env:VIDEO_DIRECTOR_WORKTREE_ROOT
    $nativeOldClaudeConfigDir = $env:CLAUDE_CONFIG_DIR
    $nativeOldLocalAppData = $env:LOCALAPPDATA
    $nativeOldChildProbe = $env:CLAUDE_CHILD_PROBE
    $env:VD_CLEANUP_LOG = $cleanupLog
    $env:PATH = $nativeStubDir + [System.IO.Path]::PathSeparator + $nativeOldPath
    $env:TEMP = $wrapperTemp
    $env:TMP = $wrapperTemp
    $env:TMPDIR = $wrapperTemp
    $env:CLAUDE_CONFIG_DIR = $sentinelConfigRoot
    $env:LOCALAPPDATA = $sentinelLocalAppData
    Remove-Item Env:\VIDEO_DIRECTOR_RUN_TEMP -ErrorAction SilentlyContinue
    Remove-Item Env:\VIDEO_DIRECTOR_RUN_ID -ErrorAction SilentlyContinue
    Remove-Item Env:\VIDEO_DIRECTOR_WORKTREE_ROOT -ErrorAction SilentlyContinue

    $invokeNativeWrapper = {
        param([string]$Mode, [string]$Tag)
        $nativeProbe = Join-Path $root ("native-probe-" + $Tag + ".txt")
        $nativeChildProbe = Join-Path $root ("native-child-env-" + $Tag + ".txt")
        $env:CLAUDE_PROBE = $nativeProbe
        $env:CLAUDE_CHILD_PROBE = $nativeChildProbe
        $env:CLAUDE_STUB_MODE = $Mode
        $cleanupBefore = if (Test-Path -LiteralPath $cleanupLog) { @(Get-Content -LiteralPath $cleanupLog).Count } else { 0 }
        Push-Location $wrapperRoot
        try {
            $nativeOutput = & pwsh -NoProfile -ExecutionPolicy Bypass -File (Join-Path $wrapperRoot "tools/Invoke-ClaudeCodeRun.ps1") 2>&1
            $nativeExit = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        $cleanupAfter = if (Test-Path -LiteralPath $cleanupLog) { @(Get-Content -LiteralPath $cleanupLog).Count } else { 0 }
        $nativeLines = if (Test-Path -LiteralPath $nativeProbe) { Get-Content -LiteralPath $nativeProbe } else { @() }
        $nativeMap = @{}
        foreach ($line in $nativeLines) {
            $split = $line.IndexOf("=")
            if ($split -gt 0) { $nativeMap[$line.Substring(0, $split)] = $line.Substring($split + 1) }
        }
        [pscustomobject]@{
            Exit = $nativeExit
            Text = ($nativeOutput | Out-String)
            Map = $nativeMap
            RunTemp = [string]$nativeMap["RUN_TEMP"]
            CleanupDelta = $cleanupAfter - $cleanupBefore
            ChildProbe = $nativeChildProbe
        }
    }
    try {
        $nativeRepoBaseFull = [System.IO.Path]::GetFullPath($repoTempBase).TrimEnd('\', '/')
        $nativeOk = & $invokeNativeWrapper "ok" "ok"
        $nativeOkTemp = ([string]$nativeOk.Map["TEMP"]).Trim()
        $nativeOkTmp = ([string]$nativeOk.Map["TMP"]).Trim()
        $nativeOkTmpDir = ([string]$nativeOk.Map["TMPDIR"]).Trim()
        $nativeOkRunTemp = $nativeOk.RunTemp.Trim()
        $nativeOkRunTempFull = if ($nativeOkRunTemp) { [System.IO.Path]::GetFullPath($nativeOkRunTemp).TrimEnd('\', '/') } else { "" }
        $nativeExpectedWorktreeRoot = [System.IO.Path]::GetFullPath((Join-Path $wrapperRoot ".claude/worktrees")).TrimEnd('\', '/')
        $nativeActualWorktreeRoot = if ($nativeOk.Map["WORKTREE_ROOT"]) { [System.IO.Path]::GetFullPath([string]$nativeOk.Map["WORKTREE_ROOT"]).TrimEnd('\', '/') } else { "" }
        Check "native_wrapper_exit_zero" ($nativeOk.Exit -eq 0 -and $nativeOk.Text -like "*TEMP_CLEANUP=PASS*") "exit=$($nativeOk.Exit)"
        Check "native_claude_env_isolated" ($nativeOkTemp -and $nativeOkTemp -eq $nativeOkTmp -and $nativeOkTmp -eq $nativeOkTmpDir -and $nativeOkTemp -eq $nativeOkRunTemp -and $nativeOkRunTempFull.StartsWith($nativeRepoBaseFull + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) "TEMP=$nativeOkTemp RUN_TEMP=$nativeOkRunTemp base=$nativeRepoBaseFull"
        Check "native_claude_run_id_and_worktree_root" ($nativeOk.Map["RUN_ID"] -and $nativeOk.Map["RUN_ID"] -eq ($nativeOk.Text -replace "(?s).*RUN_ID=([^\r\n]+).*", '$1').Trim() -and $nativeActualWorktreeRoot -eq $nativeExpectedWorktreeRoot) "RUN_ID=$($nativeOk.Map['RUN_ID']) WORKTREE_ROOT=$nativeActualWorktreeRoot"
        $nativeExpectedConfigRoot = [System.IO.Path]::GetFullPath((Join-Path $wrapperRoot ".claude/config")).TrimEnd('\', '/')
        $nativeConfigDir = ([string]$nativeOk.Map["CLAUDE_CONFIG_DIR"]).Trim()
        $nativeConfigFull = if ($nativeConfigDir) { [System.IO.Path]::GetFullPath($nativeConfigDir).TrimEnd('\', '/') } else { "" }
        Check "native_claude_saw_repo_claude_config_dir" ($nativeConfigDir -and $nativeConfigFull.Equals($nativeExpectedConfigRoot, [System.StringComparison]::OrdinalIgnoreCase)) "CLAUDE_CONFIG_DIR=$nativeConfigDir expected=$nativeExpectedConfigRoot"
        Check "native_claude_config_dir_not_sentinel" ($nativeConfigDir -and -not $nativeConfigFull.Equals($sentinelFull, [System.StringComparison]::OrdinalIgnoreCase)) "CLAUDE_CONFIG_DIR=$nativeConfigDir sentinel=$sentinelFull"
        $nativeExpectedLocalAppDataRoot = [System.IO.Path]::GetFullPath((Join-Path $wrapperRoot ".claude/localappdata")).TrimEnd('\', '/')
        $nativeLocalAppData = ([string]$nativeOk.Map["LOCALAPPDATA"]).Trim()
        $nativeLocalAppDataFull = if ($nativeLocalAppData) { [System.IO.Path]::GetFullPath($nativeLocalAppData).TrimEnd('\', '/') } else { "" }
        Check "native_claude_saw_repo_localappdata" ($nativeLocalAppData -and $nativeLocalAppDataFull.Equals($nativeExpectedLocalAppDataRoot, [System.StringComparison]::OrdinalIgnoreCase)) "LOCALAPPDATA=$nativeLocalAppData expected=$nativeExpectedLocalAppDataRoot"
        Check "native_claude_localappdata_not_sentinel" ($nativeLocalAppData -and -not $nativeLocalAppDataFull.Equals($sentinelLocalAppDataFull, [System.StringComparison]::OrdinalIgnoreCase)) "LOCALAPPDATA=$nativeLocalAppData sentinel=$sentinelLocalAppDataFull"
        Check "native_wrapper_run_temp_removed" ($nativeOkRunTemp -and -not (Test-Path -LiteralPath $nativeOkRunTemp) -and -not (Test-Path -LiteralPath (Join-Path $wrapperTemp "video-director-claude-runs")))
        Check "native_wrapper_cleanup_twice" ($nativeOk.CleanupDelta -eq 2) "delta=$($nativeOk.CleanupDelta)"

        $nativeAbnormal = & $invokeNativeWrapper "exit7" "exit7"
        Check "native_wrapper_abnormal_exit_preserved" ($nativeAbnormal.Exit -eq 7) "exit=$($nativeAbnormal.Exit)"
        Check "native_wrapper_abnormal_cleanup_pass" ($nativeAbnormal.Text -like "*TEMP_CLEANUP=PASS*" -and $nativeAbnormal.RunTemp -and -not (Test-Path -LiteralPath $nativeAbnormal.RunTemp) -and $nativeAbnormal.CleanupDelta -eq 2) "delta=$($nativeAbnormal.CleanupDelta)"

        $nativeChild = & $invokeNativeWrapper "spawn-child" "child"
        $nativeChildDir = $nativeChild.RunTemp.Trim()
        $nativeChildMarker = if ($nativeChildDir) { Join-Path $nativeChildDir "job-empty.marker" } else { "" }
        Check "native_wrapper_child_exit_retained" ($nativeChild.Exit -eq 3 -and $nativeChild.Text -like "*TEMP_CLEANUP=RETAINED*" -and $nativeChild.Text -like "*job_active:*" -and $nativeChildDir -and (Test-Path -LiteralPath $nativeChildDir) -and $nativeChild.CleanupDelta -eq 2) "exit=$($nativeChild.Exit) dir=$nativeChildDir"
        $nativeChildTemp = ([string]$nativeChild.Map["TEMP"]).Trim()
        Check "native_child_temp_still_isolated" ($nativeChildTemp -and $nativeChildTemp -eq $nativeChild.RunTemp.Trim()) "TEMP=$nativeChildTemp"
        $nativeChildEnvMap = @{}
        $nativeChildEnvDeadline = (Get-Date).AddSeconds(10)
        while ((Get-Date) -lt $nativeChildEnvDeadline -and -not (Test-Path -LiteralPath $nativeChild.ChildProbe)) {
            Start-Sleep -Milliseconds 100
        }
        if (Test-Path -LiteralPath $nativeChild.ChildProbe) {
            foreach ($line in (Get-Content -LiteralPath $nativeChild.ChildProbe)) {
                $split = $line.IndexOf("=")
                if ($split -gt 0) { $nativeChildEnvMap[$line.Substring(0, $split)] = $line.Substring($split + 1) }
            }
        }
        $nativeChildLocalAppData = ([string]$nativeChildEnvMap["LOCALAPPDATA"]).Trim()
        $nativeChildLocalAppDataFull = if ($nativeChildLocalAppData) { [System.IO.Path]::GetFullPath($nativeChildLocalAppData).TrimEnd('\', '/') } else { "" }
        $nativeChildConfigDir = ([string]$nativeChildEnvMap["CLAUDE_CONFIG_DIR"]).Trim()
        $nativeChildConfigFull = if ($nativeChildConfigDir) { [System.IO.Path]::GetFullPath($nativeChildConfigDir).TrimEnd('\', '/') } else { "" }
        $nativeChildTempEnv = ([string]$nativeChildEnvMap["TEMP"]).Trim()
        Check "native_mcp_like_child_inherited_repo_localappdata" ($nativeChildLocalAppData -and $nativeChildLocalAppDataFull.Equals($nativeExpectedLocalAppDataRoot, [System.StringComparison]::OrdinalIgnoreCase)) "child_LOCALAPPDATA=$nativeChildLocalAppData expected=$nativeExpectedLocalAppDataRoot"
        Check "native_mcp_like_child_inherited_repo_config_dir" ($nativeChildConfigDir -and $nativeChildConfigFull.Equals($nativeExpectedConfigRoot, [System.StringComparison]::OrdinalIgnoreCase)) "child_CLAUDE_CONFIG_DIR=$nativeChildConfigDir expected=$nativeExpectedConfigRoot"
        Check "native_mcp_like_child_inherited_run_temp" ($nativeChildTempEnv -and $nativeChildTempEnv -eq $nativeChild.RunTemp.Trim()) "child_TEMP=$nativeChildTempEnv"
        $nativeMarkerSeen = $false
        $nativeDeadline = (Get-Date).AddSeconds(20)
        while ((Get-Date) -lt $nativeDeadline) {
            if ($nativeChildMarker -and (Test-Path -LiteralPath $nativeChildMarker)) { $nativeMarkerSeen = $true; break }
            Start-Sleep -Milliseconds 300
        }
        Check "native_child_empty_marker_published" $nativeMarkerSeen
        $nativeAfter = & $invokeNativeWrapper "ok" "after"
        Check "native_orphan_swept_after_child_exit" ($nativeAfter.Exit -eq 0 -and $nativeAfter.Text -like "*ORPHAN_TEMP_REMOVED=*" -and $nativeChildDir -and -not (Test-Path -LiteralPath $nativeChildDir) -and $nativeAfter.RunTemp -and -not (Test-Path -LiteralPath $nativeAfter.RunTemp)) "exit=$($nativeAfter.Exit)"
        Remove-Item Env:\LOCALAPPDATA -ErrorAction SilentlyContinue
        $nativeNoLocalAppData = & $invokeNativeWrapper "ok" "nola"
        $nativeNoLocalAppDataValue = ([string]$nativeNoLocalAppData.Map["LOCALAPPDATA"]).Trim()
        $nativeNoLocalAppDataFull = if ($nativeNoLocalAppDataValue) { [System.IO.Path]::GetFullPath($nativeNoLocalAppDataValue).TrimEnd('\', '/') } else { "" }
        Check "native_localappdata_absent_child_still_isolated" ($nativeNoLocalAppData.Exit -eq 0 -and $nativeNoLocalAppDataValue -and $nativeNoLocalAppDataFull.Equals($nativeExpectedLocalAppDataRoot, [System.StringComparison]::OrdinalIgnoreCase)) "exit=$($nativeNoLocalAppData.Exit) LOCALAPPDATA=$nativeNoLocalAppDataValue"
        $nativeNoLocalAppDataCleanup = @(Get-Content -LiteralPath $cleanupLog)[-1]
        Check "wrapper_cleanup_restores_absent_localappdata" ($nativeNoLocalAppDataCleanup -match "\|LOCALAPPDATA=$") "last_cleanup=$nativeNoLocalAppDataCleanup"
    } finally {
        $env:PATH = $nativeOldPath
        $env:TEMP = $nativeOldTemp
        $env:TMP = $nativeOldTmp
        $env:TMPDIR = $nativeOldTmpDir
        if ($null -eq $nativeOldCleanupLog) { Remove-Item Env:\VD_CLEANUP_LOG -ErrorAction SilentlyContinue } else { $env:VD_CLEANUP_LOG = $nativeOldCleanupLog }
        if ($null -eq $nativeOldProbe) { Remove-Item Env:\CLAUDE_PROBE -ErrorAction SilentlyContinue } else { $env:CLAUDE_PROBE = $nativeOldProbe }
        if ($null -eq $nativeOldMode) { Remove-Item Env:\CLAUDE_STUB_MODE -ErrorAction SilentlyContinue } else { $env:CLAUDE_STUB_MODE = $nativeOldMode }
        if ($null -eq $nativeOldRunTemp) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_TEMP -ErrorAction SilentlyContinue } else { $env:VIDEO_DIRECTOR_RUN_TEMP = $nativeOldRunTemp }
        if ($null -eq $nativeOldRunId) { Remove-Item Env:\VIDEO_DIRECTOR_RUN_ID -ErrorAction SilentlyContinue } else { $env:VIDEO_DIRECTOR_RUN_ID = $nativeOldRunId }
        if ($null -eq $nativeOldWorktreeRoot) { Remove-Item Env:\VIDEO_DIRECTOR_WORKTREE_ROOT -ErrorAction SilentlyContinue } else { $env:VIDEO_DIRECTOR_WORKTREE_ROOT = $nativeOldWorktreeRoot }
        if ($null -eq $nativeOldClaudeConfigDir) { Remove-Item Env:\CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue } else { $env:CLAUDE_CONFIG_DIR = $nativeOldClaudeConfigDir }
        if ($null -eq $nativeOldLocalAppData) { Remove-Item Env:\LOCALAPPDATA -ErrorAction SilentlyContinue } else { $env:LOCALAPPDATA = $nativeOldLocalAppData }
        if ($null -eq $nativeOldChildProbe) { Remove-Item Env:\CLAUDE_CHILD_PROBE -ErrorAction SilentlyContinue } else { $env:CLAUDE_CHILD_PROBE = $nativeOldChildProbe }
    }

    # Wrapper launch failure: with no claude executable on PATH, the wrapper must
    # fail after pre-cleanup, restore caller env for post-cleanup, remove its run
    # temp, and never create a child probe file.
    $launchFailOldPath = $env:PATH
    $launchFailOldClaude = $env:CLAUDE_CONFIG_DIR
    $launchFailOldLocalAppData = $env:LOCALAPPDATA
    $launchFailOldProbe = $env:CLAUDE_PROBE
    $launchFailOldMode = $env:CLAUDE_STUB_MODE
    $launchFailOldCleanupLog = $env:VD_CLEANUP_LOG
    $launchFailOldTemp = $env:TEMP
    $launchFailOldTmp = $env:TMP
    $launchFailOldTmpDir = $env:TMPDIR
    try {
        $filteredPathParts = @($launchFailOldPath -split [System.IO.Path]::PathSeparator | Where-Object {
            $_ -and -not (Test-Path -LiteralPath (Join-Path $_ "claude.exe")) -and -not (Test-Path -LiteralPath (Join-Path $_ "claude.cmd"))
        })
        $env:PATH = $filteredPathParts -join [System.IO.Path]::PathSeparator
        $env:CLAUDE_CONFIG_DIR = $sentinelConfigRoot
        $env:LOCALAPPDATA = $sentinelLocalAppData
        $env:VD_CLEANUP_LOG = $cleanupLog
        $launchFailProbe = Join-Path $root "launch-fail-probe.txt"
        $env:CLAUDE_PROBE = $launchFailProbe
        $env:CLAUDE_STUB_MODE = "ok"
        $env:TEMP = $wrapperTemp
        $env:TMP = $wrapperTemp
        $env:TMPDIR = $wrapperTemp
        $launchFailCleanupBefore = if (Test-Path -LiteralPath $cleanupLog) { @(Get-Content -LiteralPath $cleanupLog).Count } else { 0 }
        $pwshExe = (Get-Process -Id $PID).Path
        Push-Location $wrapperRoot
        try {
            $launchFailOutput = & $pwshExe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $wrapperRoot "tools/Invoke-ClaudeCodeRun.ps1") 2>&1
            $launchFailExit = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        $launchFailText = ($launchFailOutput | Out-String)
        $launchFailCleanupCalls = if (Test-Path -LiteralPath $cleanupLog) { @(Get-Content -LiteralPath $cleanupLog) } else { @() }
        $launchFailNewCleanup = @($launchFailCleanupCalls | Select-Object -Skip $launchFailCleanupBefore)
        $launchFailEnvRestored = $launchFailNewCleanup.Count -eq 2
        foreach ($callLine in $launchFailNewCleanup) {
            if ($callLine -notmatch "\|CLAUDE_CONFIG_DIR=(.*?) \|LOCALAPPDATA=(.*)$") { $launchFailEnvRestored = $false; continue }
            $callConfig = $Matches[1].Trim(); $callLocal = $Matches[2].Trim()
            if (-not $callConfig -or -not ([System.IO.Path]::GetFullPath($callConfig).TrimEnd('\','/')).Equals($sentinelFull, [System.StringComparison]::OrdinalIgnoreCase)) { $launchFailEnvRestored = $false }
            if (-not $callLocal -or -not ([System.IO.Path]::GetFullPath($callLocal).TrimEnd('\','/')).Equals($sentinelLocalAppDataFull, [System.StringComparison]::OrdinalIgnoreCase)) { $launchFailEnvRestored = $false }
        }
        $launchFailRunDirs = @(Get-ChildItem -LiteralPath $repoTempBase -Directory -ErrorAction SilentlyContinue)
        Check "wrapper_launch_failure_exit_nonzero" ($launchFailExit -ne 0) "exit=$launchFailExit"
        Check "claude_missing_fails_before_launch" ($launchFailText -like "*claude executable was not found on PATH*") "output=$launchFailText"
        Check "wrapper_launch_failure_cleanup_restored_env" $launchFailEnvRestored "calls=$($launchFailNewCleanup -join ' || ')"
        Check "wrapper_launch_failure_run_temp_removed" ($launchFailText -like "*TEMP_CLEANUP=PASS*" -and $launchFailRunDirs.Count -eq 0) "remaining=$($launchFailRunDirs.Name -join ',')"
        Check "wrapper_launch_failure_no_probe" (-not (Test-Path -LiteralPath $launchFailProbe))
    } finally {
        $env:PATH = $launchFailOldPath
        $env:TEMP = $launchFailOldTemp
        $env:TMP = $launchFailOldTmp
        $env:TMPDIR = $launchFailOldTmpDir
        if ($null -eq $launchFailOldClaude) { Remove-Item Env:\CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue } else { $env:CLAUDE_CONFIG_DIR = $launchFailOldClaude }
        if ($null -eq $launchFailOldLocalAppData) { Remove-Item Env:\LOCALAPPDATA -ErrorAction SilentlyContinue } else { $env:LOCALAPPDATA = $launchFailOldLocalAppData }
        if ($null -eq $launchFailOldProbe) { Remove-Item Env:\CLAUDE_PROBE -ErrorAction SilentlyContinue } else { $env:CLAUDE_PROBE = $launchFailOldProbe }
        if ($null -eq $launchFailOldMode) { Remove-Item Env:\CLAUDE_STUB_MODE -ErrorAction SilentlyContinue } else { $env:CLAUDE_STUB_MODE = $launchFailOldMode }
        if ($null -eq $launchFailOldCleanupLog) { Remove-Item Env:\VD_CLEANUP_LOG -ErrorAction SilentlyContinue } else { $env:VD_CLEANUP_LOG = $launchFailOldCleanupLog }
    }

    # =====================================================================
    # Summary
    # =====================================================================
    Write-Host ""
    Write-Host "PASS_COUNT=$($script:passes.Count) FAIL_COUNT=$($script:failures.Count)"
    if ($script:failures.Count -gt 0) {
        foreach ($failure in $script:failures) { Write-Host "FAILED: $failure" }
        exit 1
    }
    exit 0
} finally {
    if ($null -ne $lockStream) { try { $lockStream.Dispose() } catch { } }
    foreach ($process in $dummyProcesses) { Stop-Quietly -Process $process }
    $env:PATH = if ($null -ne $oldPath) { $oldPath } else { $env:PATH }
    if (Test-Path -LiteralPath $root) {
        $unsafeTmpCandidate = Join-Path (Join-Path $root "unsafe-wrapper") ".claude/tmp"
        if (Test-Path -LiteralPath $unsafeTmpCandidate) {
            & cmd.exe /c rmdir $unsafeTmpCandidate *> $null
        }
        # Worktrees registered under the fixture repo are inside $root and are
        # removed with it; unlock first so git does not keep their metadata dirs
        # read-only on some Windows configurations.
        foreach ($lockedDir in $aclLockedDirs) {
            if ($lockedDir -and (Test-Path -LiteralPath $lockedDir)) {
                try { & icacls $lockedDir /remove:d "*${currentUserSid}" /Q *> $null } catch { }
            }
        }
        try {
            Push-Location (Join-Path $root "repo")
            Invoke-GitIn -Path (Join-Path $root "repo") -Arguments @("worktree", "unlock", (Join-Path $root "repo/.claude/worktrees/locked-wt")) 2>$null | Out-Null
        } catch { } finally { Pop-Location -ErrorAction SilentlyContinue }
        Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
    }
}