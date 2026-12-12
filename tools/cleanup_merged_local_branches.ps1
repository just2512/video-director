[CmdletBinding()]
param(
    [string]$Remote = "origin",
    [string]$BaseRef = "refs/remotes/origin/main",
    [switch]$Apply
)

$ErrorActionPreference = "Stop"

function Invoke-Git {
    param([string[]]$GitArgs, [string]$WorkingDirectory = "")
    if ($WorkingDirectory) {
        $output = & git -C $WorkingDirectory @GitArgs 2>&1
    } else {
        $output = & git @GitArgs 2>&1
    }
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        throw "git $($GitArgs -join ' ') failed ($code): $($output -join [Environment]::NewLine)"
    }
    return @($output)
}

function Test-WorktreeClean {
    param([string]$Path)
    $status = Invoke-Git -GitArgs @("status", "--porcelain", "--untracked-files=normal") -WorkingDirectory $Path
    return (($status -join "").Length -eq 0)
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

$rootFull = [System.IO.Path]::GetFullPath($repoRoot).TrimEnd('\','/')
$currentWorktreeClean = Test-WorktreeClean -Path $repoRoot

# If the current branch is already contained in the fetched main, move away only when
# the worktree is clean. A dirty current branch is preserved for the user to resolve.
$currentIsMerged = $false
if ($currentBranch -and $currentBranch -ne "main") {
    & git merge-base --is-ancestor $currentBranch $baseSha
    $ancestorCode = $LASTEXITCODE
    if ($ancestorCode -eq 0) { $currentIsMerged = $true }
    elseif ($ancestorCode -gt 1) { throw "Could not verify current branch ancestry; no deletion attempted." }

    if ($currentIsMerged -and $Apply -and $currentWorktreeClean) {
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
}

$cleaned = New-Object System.Collections.Generic.List[string]
$retained = New-Object System.Collections.Generic.List[string]
$wouldDelete = New-Object System.Collections.Generic.List[string]

foreach ($name in $localBranches) {
    if ($name -eq "main" -or $name -eq "master") { continue }

    $branchShaOutput = Invoke-Git -GitArgs @("rev-parse", "--verify", "refs/heads/$name")
    $branchSha = ($branchShaOutput | Select-Object -First 1).Trim()

    & git merge-base --is-ancestor $branchSha $baseSha
    $ancestorCode = $LASTEXITCODE
    if ($ancestorCode -eq 1) {
        continue
    }
    if ($ancestorCode -ne 0) {
        $retained.Add("$name :: ancestry could not be verified")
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
    $cleaned.Add($name)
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
    CleanedBranches = @($cleaned)
    MergedBranchesFound = @($wouldDelete)
    RetainedBranches = @($retained)
    ExitCode = 0
} | ConvertTo-Json -Depth 4
