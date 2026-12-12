[CmdletBinding()]
param(
    [string]$Remote = "origin",
    [string]$BaseRef = "refs/remotes/origin/main",
    [switch]$Apply
)

$ErrorActionPreference = "Stop"

function Invoke-Git {
    param([string[]]$GitArgs, [string]$WorkingDirectory = "")
    $output = if ($WorkingDirectory) {
        & git -C $WorkingDirectory @GitArgs 2>&1
    } else {
        & git @GitArgs 2>&1
    }
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        throw "git $($GitArgs -join ' ') failed ($code): $($output -join [Environment]::NewLine)"
    }
    # Always return a non-null array: callers call .Trim()/.Count on members.
    if ($null -eq $output) { return @("") }
    if ($output -is [string]) { return @($output) }
    return @($output)
}

$repoRoot = (Invoke-Git -GitArgs @("rev-parse", "--show-toplevel") | Select-Object -First 1).Trim()
if (-not $repoRoot) { throw "Not inside a Git repository." }

$baseOutput = Invoke-Git -GitArgs @("rev-parse", "--verify", "$BaseRef^{commit}")
$baseSha = ($baseOutput | Select-Object -First 1).Trim()
if ($baseSha -notmatch "^[0-9a-f]{40,64}$") {
    throw "Cannot resolve a full commit for BaseRef '$BaseRef'. Fetch first; no branch was changed."
}

$currentBranch = (Invoke-Git -GitArgs @("branch", "--show-current") | Select-Object -First 1).Trim()
$localBranches = Invoke-Git -GitArgs @("for-each-ref", "--format=%(refname:short)", "refs/heads") |
    ForEach-Object { $_.Trim() } | Where-Object { $_ }

$worktreeLines = Invoke-Git -GitArgs @("worktree", "list", "--porcelain")
$worktrees = @()
$record = $null
foreach ($line in $worktreeLines) {
    if ($line -match "^worktree (.+)$") {
        if ($null -ne $record) { $worktrees += [pscustomobject]$record }
        $record = @{ Path = $Matches[1]; Branch = ""; Locked = $false; LockReason = ""; Bare = $false }
    } elseif ($line -match "^branch refs/heads/(.+)$" -and $null -ne $record) {
        $record.Branch = $Matches[1]
    } elseif ($line -eq "locked" -and $null -ne $record) {
        $record.Locked = $true
    } elseif ($line -match "^locked (.+)$" -and $null -ne $record) {
        $record.Locked = $true
        $record.LockReason = $Matches[1]
    } elseif ($line -eq "detached" -and $null -ne $record) {
        $record.Branch = ""
    } elseif ($line -eq "bare" -and $null -ne $record) {
        $record.Bare = $true
    }
}
if ($null -ne $record) { $worktrees += [pscustomobject]$record }

function Test-WorktreeClean {
    param([string]$Path)
    $status = Invoke-Git -GitArgs @("status", "--porcelain", "--untracked-files=normal") -WorkingDirectory $Path
    return (($status -join "").Length -eq 0)
}

# ---------------------------------------------------------------------------
# Squash / rebase merge proof.
#
# ``git merge-base --is-ancestor`` cannot see a branch that GitHub merged with
# squash or rebase: the merged main commit is a *new* commit, so the local
# branch tip is diverged, not an ancestor.  Such a branch is still fully merged
# and must be judged by GitHub's own record:
#
#   * PR state is MERGED (not merely CLOSED);
#   * the PR head OID equals the local branch tip, or the local branch is an
#     ancestor of that head;
#   * the PR's merge commit is contained in the fetched base.
#
# A closed-but-unmerged PR, an open PR, or a PR merged from a *different* head
# never qualifies.  If GitHub cannot be queried, the branch is retained rather
# than guessed at.
# ---------------------------------------------------------------------------

function Get-MergedPullRequests {
    if ($env:VIDEO_DIRECTOR_CLEANUP_NO_GH -eq "1") {
        Write-Warning "GitHub query disabled (VIDEO_DIRECTOR_CLEANUP_NO_GH=1); squash-merged branches cannot be proven."
        return @()
    }
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if ($null -eq $gh) {
        Write-Warning "gh CLI unavailable; squash-merged branches cannot be proven and will be retained."
        return @()
    }
    # ``gh pr list --limit N`` truncates the index at N, and this repository has
    # more closed PRs than any single page, so the REST list is followed with
    # ``--paginate`` (unbounded) instead of a fixed --limit.  Each record is
    # projected server-side to a few fields and emitted as one JSON object per
    # line: piping full PR objects (multi-MB bodies) through PowerShell string
    # handling corrupts the JSON.  Every closed PR is kept so merged-ness is
    # filtered here -- state=closed alone never proves a merge.  A failure on
    # any page makes gh exit non-zero and fails the whole proof (every unproven
    # branch retained) instead of returning a partial index.
    $projection = ".[] | {number, headRefOid: .head.sha, mergeCommit: {oid: .merge_commit_sha}, merged_at} | @json"
    $all = New-Object System.Collections.Generic.List[object]
    $previousError = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = @(& gh api --paginate "repos/{owner}/{repo}/pulls?state=closed&per_page=100" --jq $projection 2>$null)
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousError
    }
    if ($exitCode -ne 0) {
        Write-Warning "gh api --paginate failed ($exitCode); squash-merged branches cannot be proven and will be retained."
        return @()
    }
    foreach ($line in $output) {
        $text = ([string]$line).Trim()
        if (-not $text) { continue }
        $record = $null
        try {
            $record = ConvertFrom-Json -InputObject $text
        } catch {
            Write-Warning "gh api returned an unparsable record; retaining all unproven branches."
            return @()
        }
        if ($null -eq $record -or $null -eq $record.merged_at) { continue }
        $headOid = [string]$record.headRefOid
        $mergeOid = [string]$record.mergeCommit.oid
        if (-not $headOid -or -not $mergeOid) { continue }
        $all.Add($record)
    }

    # ToArray() rather than @(...): wrapping a generic List in @() makes
    # PowerShell pick a conversion overload that fails on these elements.
    return $all.ToArray()
}

function Get-MergedPrIndex {
    param([array]$MergedPullRequests)
    $index = @{}
    foreach ($pr in $MergedPullRequests) {
        if ($null -eq $pr) { continue }
        $headSha = [string]$pr.headRefOid
        $mergeSha = [string]$pr.mergeCommit.oid
        if (-not $headSha -or -not $mergeSha) { continue }
        if (-not $index.ContainsKey($headSha)) {
            $index[$headSha] = New-Object System.Collections.Generic.List[string]
        }
        $index[$headSha].Add($mergeSha + "|" + $pr.number)
    }
    return $index
}

function Test-BaseContains {
    param([string]$Candidate, [string]$BaseSha, [hashtable]$Cache)
    if ($Cache.ContainsKey($Candidate)) { return $Cache[$Candidate] }
    & git merge-base --is-ancestor $Candidate $BaseSha 2>$null
    $result = ($LASTEXITCODE -eq 0)
    $Cache[$Candidate] = $result
    return $result
}

function Get-SquashMergeProof {
    param(
        [string]$BranchSha,
        [string]$BaseSha,
        [hashtable]$MergedPrIndex,
        [hashtable]$BaseCache,
        [hashtable]$AncestorProofs
    )
    # Fast path: the branch tip is already an ancestor of the base, so no
    # GitHub proof is needed.
    if (Test-BaseContains -Candidate $BranchSha -BaseSha $BaseSha -Cache $BaseCache) {
        return "ANCESTOR_OF_BASE"
    }

    # Squash/rebase merge: the local tip must equal (or be an ancestor of) a
    # merged PR head.  Extra local commits after that head disqualify it.
    if ($MergedPrIndex.ContainsKey($BranchSha)) {
        foreach ($entry in $MergedPrIndex[$BranchSha]) {
            $parts = $entry.Split("|")
            $mergeSha = $parts[0]
            $prNumber = $parts[1]
            if (Test-BaseContains -Candidate $mergeSha -BaseSha $BaseSha -Cache $BaseCache) {
                return "MERGED_PR_HEAD #$prNumber"
            }
        }
    }

    # A branch that was still behind a merged PR head when it was left is fully
    # merged too: every one of its commits is an ancestor of the head GitHub
    # merged.  The proof still requires the PR's merge commit inside the base.
    # This set is precomputed once per head (one rev-list), not per branch.
    if ($AncestorProofs.ContainsKey($BranchSha)) {
        return [string]$AncestorProofs[$BranchSha]
    }

    return $null
}

function Get-AncestorOfMergedPrHeadProofs {
    param(
        [string]$BaseSha,
        [hashtable]$MergedPrIndex,
        [hashtable]$BranchShaSet
    )
    <#
    A local branch tip that is an ancestor of a merged PR head is fully merged:
    every one of its commits is inside the head GitHub merged, even though local
    HEAD advanced past it or the PR was squash-merged.  The proof still requires
    that PR's merge commit to be inside the base.

    All eligibility and ancestry checks are batched into a fixed number of git
    invocations (one cat-file, one rev-list for "merge commit outside base", one
    rev-list for the eligible heads).  Per-PR git calls here used to take
    minutes on this repository.  Missing objects are skipped, so an unfetched
    PR head can never prove anything.
    #>
    $proofs = @{}
    $mergeShas = New-Object System.Collections.Generic.List[string]
    $seenMerge = @{}
    $headByMerge = @{}
    foreach ($headSha in $MergedPrIndex.Keys) {
        foreach ($entry in $MergedPrIndex[$headSha]) {
            $parts = $entry.Split("|")
            if ($seenMerge.ContainsKey($parts[0])) { continue }
            $seenMerge[$parts[0]] = $true
            $mergeShas.Add($parts[0])
            $headByMerge[$parts[0]] = [string]$headSha
        }
    }
    if ($mergeShas.Count -eq 0) { return $proofs }

    # Which merge commits actually exist locally?  An absent one proves nothing.
    $checkInput = ($mergeShas.ToArray() -join "`n") + "`n"
    $checked = $checkInput | & git cat-file --batch-check 2>$null
    if ($LASTEXITCODE -ne 0) { return $proofs }
    $existing = New-Object System.Collections.Generic.List[string]
    foreach ($line in @($checked)) {
        $fields = ([string]$line).Trim() -split "\s+"
        if ($fields.Count -ge 2 -and $fields[1] -ne "missing") { $existing.Add($fields[0]) }
    }
    if ($existing.Count -eq 0) { return $proofs }

    # A merge commit reachable from the base does not appear in
    # "rev-list <commit> --not <base>"; anything that does appear is outside it.
    $outsideInput = ($existing.ToArray() -join "`n") + "`n"
    $outside = $outsideInput | & git rev-list --stdin --ignore-missing --not $BaseSha 2>$null
    if ($LASTEXITCODE -ne 0) { return $proofs }
    $outsideSet = @{}
    foreach ($line in @($outside)) {
        $sha = ([string]$line).Trim()
        if ($sha) { $outsideSet[$sha] = $true }
    }
    $eligibleHeads = New-Object System.Collections.Generic.List[string]
    foreach ($mergeSha in $existing.ToArray()) {
        if ($outsideSet.ContainsKey($mergeSha)) { continue }
        $head = $headByMerge[$mergeSha]
        if ($head -and -not $eligibleHeads.Contains($head)) { $eligibleHeads.Add($head) }
    }
    if ($eligibleHeads.Count -eq 0) { return $proofs }

    $headInput = ($eligibleHeads.ToArray() -join "`n") + "`n"
    $revisions = $headInput | & git rev-list --stdin --ignore-missing --not $BaseSha 2>$null
    if ($LASTEXITCODE -ne 0) { return $proofs }
    foreach ($revision in @($revisions)) {
        $sha = ([string]$revision).Trim()
        if ($sha -and $BranchShaSet.ContainsKey($sha) -and -not $proofs.ContainsKey($sha)) {
            $proofs[$sha] = "ANCESTOR_OF_MERGED_PR_HEAD"
        }
    }
    return $proofs
}

$rootFull = [System.IO.Path]::GetFullPath($repoRoot).TrimEnd('\','/')
$currentWorktreeClean = Test-WorktreeClean -Path $repoRoot
$mergedPullRequests = Get-MergedPullRequests
$mergedPrIndex = Get-MergedPrIndex -MergedPullRequests $mergedPullRequests
$baseContainsCache = @{}

# If the current branch is already contained in the fetched main, move away only when
# the worktree is clean. A dirty current branch is preserved for the user to resolve.
$proofs = @{}
$branchShaSet = @{}
$branchShaByName = @{}
foreach ($name in $localBranches) {
    $branchShaOutput = Invoke-Git -GitArgs @("rev-parse", "--verify", "refs/heads/$name")
    $branchSha = ($branchShaOutput | Select-Object -First 1).Trim()
    $branchShaByName[$name] = $branchSha
    $branchShaSet[$branchSha] = $true
}
$ancestorProofs = Get-AncestorOfMergedPrHeadProofs -BaseSha $baseSha -MergedPrIndex $mergedPrIndex -BranchShaSet $branchShaSet
foreach ($name in $localBranches) {
    $proof = Get-SquashMergeProof -BranchSha $branchShaByName[$name] -BaseSha $baseSha -MergedPrIndex $mergedPrIndex -BaseCache $baseContainsCache -AncestorProofs $ancestorProofs
    if ($proof) { $proofs[$name] = $proof }
}
$currentProof = $null
if ($currentBranch -and $proofs.ContainsKey($currentBranch)) { $currentProof = $proofs[$currentBranch] }

# If the current branch is already contained in the fetched main, move away only when
# the worktree is clean and not locked. A dirty or locked current branch is preserved
# for the owner to resolve; the branch itself is then retained below.
$currentWorktreeRecord = $worktrees | Where-Object {
    [System.IO.Path]::GetFullPath($_.Path).TrimEnd('\','/') -eq $rootFull
} | Select-Object -First 1
$currentWorktreeLocked = [bool]($currentWorktreeRecord -and $currentWorktreeRecord.Locked)
$canMoveCurrentWorktree = ($currentWorktreeClean -and -not $currentWorktreeLocked)

if ($canMoveCurrentWorktree -and $currentBranch -and $currentBranch -ne "main" -and $currentProof -and $Apply) {
    $mainWorktree = $worktrees | Where-Object { $_.Branch -eq "main" } | Select-Object -First 1
    if ($null -eq $mainWorktree -or [System.IO.Path]::GetFullPath($mainWorktree.Path).TrimEnd('\','/') -eq $rootFull) {
        $localMainExists = $localBranches -contains "main"
        if ($localMainExists) {
            Invoke-Git -GitArgs @("switch", "main") | Out-Null
        } else {
            Invoke-Git -GitArgs @("switch", "--detach", $baseSha) | Out-Null
        }
        $currentBranch = (Invoke-Git -GitArgs @("branch", "--show-current") | Select-Object -First 1).Trim()
    } else {
        # main is already checked out in another worktree; detach this clean worktree
        # at its current commit so its file contents are unchanged.
        $currentCommit = (Invoke-Git -GitArgs @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
        Invoke-Git -GitArgs @("switch", "--detach", $currentCommit) | Out-Null
        $currentBranch = ""
    }
}

$worktreeLocks = New-Object System.Collections.Generic.List[string]
foreach ($worktree in $worktrees) {
    if (-not $worktree.Locked) { continue }
    $reason = if ($worktree.LockReason) { $worktree.LockReason } else { "locked" }
    $label = if ($worktree.Branch) { $worktree.Branch } else { [System.IO.Path]::GetFileName($worktree.Path) }
    $worktreeLocks.Add("$label :: $reason :: $($worktree.Path)")
}

$cleaned = New-Object System.Collections.Generic.List[string]
$retained = New-Object System.Collections.Generic.List[string]
$wouldDelete = New-Object System.Collections.Generic.List[string]

foreach ($name in $localBranches) {
    if ($name -eq "main" -or $name -eq "master") { continue }

    $branchSha = (Invoke-Git -GitArgs @("rev-parse", "--verify", "refs/heads/$name") | Select-Object -First 1).Trim()
    $proof = $proofs[$name]
    if (-not $proof) {
        $retained.Add("$name :: not provably merged (unmerged, closed-unmerged, or GitHub unavailable)")
        continue
    }
    if ($name -eq $currentBranch -and -not $canMoveCurrentWorktree) {
        if ($currentWorktreeLocked) {
            $reason = if ($currentWorktreeRecord -and $currentWorktreeRecord.LockReason) { $currentWorktreeRecord.LockReason } else { "locked" }
            $retained.Add("$name :: current worktree is locked ($reason); branch is provably merged [$proof]")
        } else {
            $retained.Add("$name :: current worktree has uncommitted or untracked changes; branch is provably merged [$proof]")
        }
        continue
    }

    $wouldDelete.Add($name)
    if (-not $Apply) { continue }

    $attached = $worktrees | Where-Object { $_.Branch -eq $name } | Select-Object -First 1
    if ($null -ne $attached) {
        $attachedPath = [System.IO.Path]::GetFullPath($attached.Path).TrimEnd('\','/')
        # A locked worktree keeps its branch by design: the lock is the owner's
        # statement that the checkout must not move, so it is never overridden.
        if ($attached.Locked) {
            $reason = if ($attached.LockReason) { $attached.LockReason } else { "locked" }
            $retained.Add("$name :: linked worktree is locked ($reason)")
            continue
        }
        if ($attached.Bare) {
            $retained.Add("$name :: branch lives in the bare worktree and cannot be detached here")
            continue
        }
        if (-not (Test-WorktreeClean -Path $attached.Path)) {
            $retained.Add("$name :: linked worktree has uncommitted or untracked changes")
            continue
        }
        # Detach at the same commit. This removes the branch checkout without changing
        # working files or deleting caches/ignored files in that worktree.
        Invoke-Git -GitArgs @("switch", "--detach", $branchSha) -WorkingDirectory $attached.Path | Out-Null
    }

    # -D is used only after the explicit full-SHA ancestry proof above. This is safe
    # for a branch already reachable from the fetched origin/main and avoids a stale
    # local-main merge-base check. No unmerged branch can pass the proof.
    Invoke-Git -GitArgs @("branch", "-D", "--", $name) | Out-Null
    $cleaned.Add("$name [$proof]")
}

if ($Apply) {
    # Prune only stale worktree administrative metadata; never delete worktree files.
    Invoke-Git -GitArgs @("worktree", "prune") | Out-Null
}

[pscustomobject]@{
    Repository = $repoRoot
    BaseRef = $BaseRef
    BaseSha = $baseSha
    Apply = [bool]$Apply
    CurrentBranch = $currentBranch
    CurrentWorktreeClean = [bool]$currentWorktreeClean
    CurrentWorktreeLocked = $currentWorktreeLocked
    GitHubProofAvailable = [bool]$mergedPullRequests
    MergedPrCount = @($mergedPullRequests).Count
    WorktreeLocks = @($worktreeLocks)
    CleanedBranches = @($cleaned)
    MergedBranchesFound = @($wouldDelete)
    RetainedBranches = @($retained)
    ExitCode = 0
} | ConvertTo-Json -Depth 4
