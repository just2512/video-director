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
        $record = @{ Path = $Matches[1]; Branch = ""; Locked = $false }
    } elseif ($line -match "^branch refs/heads/(.+)$" -and $null -ne $record) {
        $record.Branch = $Matches[1]
    } elseif ($line -eq "locked" -and $null -ne $record) {
        $record.Locked = $true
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
    $previousError = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $text = ""
    try {
        $candidates = & gh pr list --state merged --limit 300 --json number,headRefOid,mergeCommit 2>$null | Out-String
        $text = ([string]$candidates).Trim()
    } finally {
        $ErrorActionPreference = $previousError
    }
    if (-not $text.StartsWith("[")) {
        Write-Warning "gh pr list returned no JSON array; squash-merged branches cannot be proven and will be retained."
        return @()
    }
    try {
        return @(ConvertFrom-Json -InputObject $text)
    } catch {
        Write-Warning "gh pr list returned unparsable JSON; retaining all unproven branches."
        return @()
    }
}

function Test-AncestorOrEqual {
    param([string]$Candidate, [string]$Target)
    if ($Candidate -eq $Target) { return $true }
    & git merge-base --is-ancestor $Candidate $Target 2>$null
    return ($LASTEXITCODE -eq 0)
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
        [hashtable]$BaseCache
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

    return $null
}

$rootFull = [System.IO.Path]::GetFullPath($repoRoot).TrimEnd('\','/')
$currentWorktreeClean = Test-WorktreeClean -Path $repoRoot
$mergedPullRequests = Get-MergedPullRequests
$mergedPrIndex = Get-MergedPrIndex -MergedPullRequests $mergedPullRequests
$baseContainsCache = @{}

# If the current branch is already contained in the fetched main, move away only when
# the worktree is clean. A dirty current branch is preserved for the user to resolve.
$proofs = @{}
foreach ($name in $localBranches) {
    $branchShaOutput = Invoke-Git -GitArgs @("rev-parse", "--verify", "refs/heads/$name")
    $branchSha = ($branchShaOutput | Select-Object -First 1).Trim()
    $proof = Get-SquashMergeProof -BranchSha $branchSha -BaseSha $baseSha -MergedPrIndex $mergedPrIndex -BaseCache $baseContainsCache
    if ($proof) { $proofs[$name] = $proof }
}
$currentProof = $null
if ($currentBranch -and $proofs.ContainsKey($currentBranch)) { $currentProof = $proofs[$currentBranch] }

# If the current branch is already contained in the fetched main, move away only when
# the worktree is clean. A dirty current branch is preserved for the user to resolve.
if ($currentWorktreeClean -and $currentBranch -and $currentBranch -ne "main" -and $currentProof -and $Apply) {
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

    $wouldDelete.Add($name)
    if (-not $Apply) { continue }

    $attached = $worktrees | Where-Object { $_.Branch -eq $name } | Select-Object -First 1
    if ($null -ne $attached) {
        $attachedPath = [System.IO.Path]::GetFullPath($attached.Path).TrimEnd('\','/')
        if ($attached.Locked) {
            $retained.Add("$name :: linked worktree is locked")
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
    GitHubProofAvailable = [bool]$mergedPullRequests
    CleanedBranches = @($cleaned)
    MergedBranchesFound = @($wouldDelete)
    RetainedBranches = @($retained)
    ExitCode = 0
} | ConvertTo-Json -Depth 4
