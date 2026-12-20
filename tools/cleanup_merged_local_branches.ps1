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

function Get-EnvDoubleSetting {
    param([string]$Name, [double]$Default, [double]$Minimum)
    $raw = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrWhiteSpace($raw)) { return $Default }
    $parsed = 0.0
    $ok = [double]::TryParse(
        $raw.Trim(),
        [System.Globalization.NumberStyles]::Float,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [ref]$parsed)
    if ($ok -and $parsed -ge $Minimum) { return $parsed }
    return $Default
}

function Get-EnvIntSetting {
    param([string]$Name, [int]$Default, [int]$Minimum)
    $raw = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrWhiteSpace($raw)) { return $Default }
    $parsed = 0
    if ([int]::TryParse($raw.Trim(), [ref]$parsed) -and $parsed -ge $Minimum) { return $parsed }
    return $Default
}

function ConvertTo-CommandLineArg {
    param([string]$Value)
    if ($null -eq $Value -or $Value.Length -eq 0) { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = $Value -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

function Invoke-GhCommand {
    param([string[]]$Arguments, [double]$TimeoutSeconds)
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if ($null -eq $gh) {
        return [pscustomobject]@{ Started = $false; ExitCode = -1; Stdout = ""; Stderr = "gh CLI unavailable"; TimedOut = $false }
    }
    $source = if ($gh.Source) { [string]$gh.Source } else { [string]$gh.Path }
    if (-not $source) {
        return [pscustomobject]@{ Started = $false; ExitCode = -1; Stdout = ""; Stderr = "gh CLI path unresolved"; TimedOut = $false }
    }
    $fileName = $source
    $commandArgs = New-Object System.Collections.Generic.List[string]
    if ($source -like "*.ps1") {
        # PowerShell test stubs are .ps1 scripts (a .cmd shim would split URLs on '&').
        $hostPath = $null
        try { $hostPath = [System.Environment]::ProcessPath } catch { }
        if (-not $hostPath) { try { $hostPath = (Get-Process -Id $PID).Path } catch { } }
        if (-not $hostPath) { $hostPath = "pwsh" }
        $fileName = $hostPath
        $commandArgs.Add("-NoProfile")
        $commandArgs.Add("-ExecutionPolicy")
        $commandArgs.Add("Bypass")
        $commandArgs.Add("-File")
        $commandArgs.Add($source)
        foreach ($arg in @($Arguments)) { $commandArgs.Add([string]$arg) }
    } elseif ($source -like "*.cmd" -or $source -like "*.bat") {
        $fileName = if ($env:ComSpec) { $env:ComSpec } else { "cmd.exe" }
        $commandArgs.Add("/d")
        $commandArgs.Add("/s")
        $commandArgs.Add("/c")
        $commandArgs.Add($source)
        foreach ($arg in @($Arguments)) { $commandArgs.Add([string]$arg) }
    } else {
        foreach ($arg in @($Arguments)) { $commandArgs.Add([string]$arg) }
    }

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $fileName
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    if ($psi.PSObject.Properties.Name -contains "ArgumentList") {
        foreach ($arg in $commandArgs) { $psi.ArgumentList.Add($arg) }
    } else {
        $psi.Arguments = (@($commandArgs | ForEach-Object { ConvertTo-CommandLineArg -Value $_ }) -join " ")
    }

    $process = $null
    try {
        $process = [System.Diagnostics.Process]::Start($psi)
    } catch {
        return [pscustomobject]@{ Started = $false; ExitCode = -1; Stdout = ""; Stderr = $_.Exception.Message; TimedOut = $false }
    }
    if ($null -eq $process) {
        return [pscustomobject]@{ Started = $false; ExitCode = -1; Stdout = ""; Stderr = "process did not start"; TimedOut = $false }
    }

    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $timeoutMs = [int][Math]::Max(1, [Math]::Round($TimeoutSeconds * 1000))
    $exited = $false
    try { $exited = $process.WaitForExit($timeoutMs) } catch { $exited = $false }
    if (-not $exited) {
        # A hung gh call must never hang the cleanup session: kill the tree and fail closed.
        try { $process.Kill($true) } catch { try { $process.Kill() } catch { } }
        try { [void]$process.WaitForExit(2000) } catch { }
        $stdout = ""
        $stderr = ""
        try { if ($stdoutTask.Wait(1000)) { $stdout = $stdoutTask.Result } } catch { }
        try { if ($stderrTask.Wait(1000)) { $stderr = $stderrTask.Result } } catch { }
        try { $process.Dispose() } catch { }
        return [pscustomobject]@{ Started = $true; ExitCode = -1; Stdout = $stdout; Stderr = $stderr; TimedOut = $true }
    }
    try { [void]$stdoutTask.Wait(5000) } catch { }
    try { [void]$stderrTask.Wait(5000) } catch { }
    $stdout = if ($stdoutTask.IsCompleted) { $stdoutTask.Result } else { "" }
    $stderr = if ($stderrTask.IsCompleted) { $stderrTask.Result } else { "" }
    $exitCode = -1
    try { $exitCode = $process.ExitCode } catch { }
    try { $process.Dispose() } catch { }
    return [pscustomobject]@{ Started = $true; ExitCode = $exitCode; Stdout = $stdout; Stderr = $stderr; TimedOut = $false }
}

function New-PageParseFailure {
    param([string]$Message)
    return [pscustomobject]@{ Ok = $false; Error = $Message; Records = @(); HasNextPage = $false; EndCursor = "" }
}

function ConvertTo-NormalizedPrRecord {
    param($Record)
    if ($null -eq $Record -or -not ($Record -is [System.Management.Automation.PSCustomObject])) {
        return [pscustomobject]@{ Status = "Invalid"; Error = "record is not a JSON object"; Record = $null }
    }
    # Two accepted shapes: GraphQL (mergedAt) and REST JSONL (merged_at).
    $mergedProp = $Record.PSObject.Properties["mergedAt"]
    if ($null -eq $mergedProp) { $mergedProp = $Record.PSObject.Properties["merged_at"] }
    if ($null -eq $mergedProp) {
        return [pscustomobject]@{ Status = "Invalid"; Error = "record has no mergedAt/merged_at field"; Record = $null }
    }
    if ($null -eq $mergedProp.Value -or [string]::IsNullOrWhiteSpace([string]$mergedProp.Value)) {
        # A closed-but-unmerged (or open) PR never proves a merge.
        return [pscustomobject]@{ Status = "Skip"; Error = ""; Record = $null }
    }

    $numberProp = $Record.PSObject.Properties["number"]
    if ($null -eq $numberProp -or $null -eq $numberProp.Value) {
        return [pscustomobject]@{ Status = "Invalid"; Error = "merged record has no number"; Record = $null }
    }

    $headOid = ""
    $headProp = $Record.PSObject.Properties["headRefOid"]
    if ($null -ne $headProp -and $null -ne $headProp.Value) {
        $headOid = [string]$headProp.Value
    } else {
        $headObjProp = $Record.PSObject.Properties["head"]
        if ($null -ne $headObjProp -and $null -ne $headObjProp.Value) {
            $headShaProp = $headObjProp.Value.PSObject.Properties["sha"]
            if ($null -ne $headShaProp -and $null -ne $headShaProp.Value) { $headOid = [string]$headShaProp.Value }
        }
    }

    $mergeOid = ""
    $mergeCommitProp = $Record.PSObject.Properties["mergeCommit"]
    if ($null -ne $mergeCommitProp -and $null -ne $mergeCommitProp.Value) {
        $mergeOidProp = $mergeCommitProp.Value.PSObject.Properties["oid"]
        if ($null -ne $mergeOidProp -and $null -ne $mergeOidProp.Value) { $mergeOid = [string]$mergeOidProp.Value }
    }
    if (-not $mergeOid) {
        $mergeShaProp = $Record.PSObject.Properties["merge_commit_sha"]
        if ($null -ne $mergeShaProp -and $null -ne $mergeShaProp.Value) { $mergeOid = [string]$mergeShaProp.Value }
    }

    if ($headOid -notmatch "^[0-9a-fA-F]{40,64}$" -or $mergeOid -notmatch "^[0-9a-fA-F]{40,64}$") {
        return [pscustomobject]@{ Status = "Invalid"; Error = "merged record has invalid head/merge commit SHA"; Record = $null }
    }

    return [pscustomobject]@{
        Status = "Merged"
        Error = ""
        Record = [pscustomobject]@{
            number = $numberProp.Value
            headRefOid = $headOid
            mergeCommit = [pscustomobject]@{ oid = $mergeOid }
            merged_at = [string]$mergedProp.Value
            mergedAt = [string]$mergedProp.Value
        }
    }
}

function ConvertFrom-GraphQlPageResponse {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return New-PageParseFailure "empty response" }
    $doc = $null
    try { $doc = ConvertFrom-Json -InputObject $Text -ErrorAction Stop } catch {
        return New-PageParseFailure "unparsable JSON response"
    }
    if ($null -eq $doc -or -not ($doc -is [System.Management.Automation.PSCustomObject])) {
        return New-PageParseFailure "response is not a JSON object"
    }
    $errorsProp = $doc.PSObject.Properties["errors"]
    if ($null -ne $errorsProp -and $null -ne $errorsProp.Value -and @($errorsProp.Value).Count -gt 0) {
        return New-PageParseFailure "GraphQL response contains errors"
    }
    $dataProp = $doc.PSObject.Properties["data"]
    if ($null -eq $dataProp -or $null -eq $dataProp.Value) { return New-PageParseFailure "missing data field" }
    $repoProp = $dataProp.Value.PSObject.Properties["repository"]
    if ($null -eq $repoProp -or $null -eq $repoProp.Value) { return New-PageParseFailure "missing repository field" }
    $prsProp = $repoProp.Value.PSObject.Properties["pullRequests"]
    if ($null -eq $prsProp -or $null -eq $prsProp.Value) { return New-PageParseFailure "missing pullRequests field" }
    $prs = $prsProp.Value
    $nodesProp = $prs.PSObject.Properties["nodes"]
    if ($null -eq $nodesProp -or $null -eq $nodesProp.Value) {
        return New-PageParseFailure "missing pullRequests.nodes field"
    }
    $pageInfoProp = $prs.PSObject.Properties["pageInfo"]
    if ($null -eq $pageInfoProp -or $null -eq $pageInfoProp.Value) {
        return New-PageParseFailure "missing pageInfo field"
    }
    $pageInfo = $pageInfoProp.Value
    $hasNextProp = $pageInfo.PSObject.Properties["hasNextPage"]
    if ($null -eq $hasNextProp -or -not ($hasNextProp.Value -is [bool])) {
        return New-PageParseFailure "missing or invalid pageInfo.hasNextPage"
    }
    $hasNext = [bool]$hasNextProp.Value
    $endCursor = ""
    $cursorProp = $pageInfo.PSObject.Properties["endCursor"]
    if ($null -ne $cursorProp -and $null -ne $cursorProp.Value) { $endCursor = [string]$cursorProp.Value }
    if ($hasNext -and [string]::IsNullOrWhiteSpace($endCursor)) {
        return New-PageParseFailure "pageInfo.hasNextPage is true without endCursor"
    }

    $records = New-Object System.Collections.Generic.List[object]
    foreach ($node in @($nodesProp.Value)) {
        $normalized = ConvertTo-NormalizedPrRecord -Record $node
        if ($normalized.Status -eq "Invalid") { return New-PageParseFailure $normalized.Error }
        if ($normalized.Status -eq "Merged") { $records.Add($normalized.Record) }
    }
    return [pscustomobject]@{
        Ok = $true
        Error = ""
        Records = $records.ToArray()
        HasNextPage = $hasNext
        EndCursor = $endCursor
    }
}

function ConvertFrom-RestJsonLinesResponse {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return [pscustomobject]@{ Ok = $true; Error = ""; Records = @() }
    }
    $records = New-Object System.Collections.Generic.List[object]
    foreach ($line in ($Text -split "\r?\n")) {
        $trimmed = $line.Trim()
        if (-not $trimmed) { continue }
        $record = $null
        try { $record = ConvertFrom-Json -InputObject $trimmed -ErrorAction Stop } catch {
            return [pscustomobject]@{ Ok = $false; Error = "unparsable JSONL record"; Records = @() }
        }
        $normalized = ConvertTo-NormalizedPrRecord -Record $record
        if ($normalized.Status -eq "Invalid") {
            return [pscustomobject]@{ Ok = $false; Error = $normalized.Error; Records = @() }
        }
        if ($normalized.Status -eq "Merged") { $records.Add($normalized.Record) }
    }
    return [pscustomobject]@{ Ok = $true; Error = ""; Records = $records.ToArray() }
}

function Invoke-GhWithRetry {
    param(
        [string[]]$Arguments,
        [double]$TimeoutSeconds,
        [int]$MaxAttempts,
        [double]$RetryDelaySeconds,
        [scriptblock]$Interpret
    )
    $lastError = "no attempt made"
    for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
        $invocation = Invoke-GhCommand -Arguments $Arguments -TimeoutSeconds $TimeoutSeconds
        if (-not $invocation.Started) {
            $lastError = "gh could not start: $($invocation.Stderr)"
        } elseif ($invocation.TimedOut) {
            $lastError = "gh timed out after $TimeoutSeconds seconds"
        } elseif ($invocation.ExitCode -ne 0) {
            $lastError = "gh exited with code $($invocation.ExitCode)"
        } else {
            $interpreted = & $Interpret $invocation.Stdout
            if ($interpreted.Ok) { return $interpreted }
            $lastError = $interpreted.Error
        }
        if ($attempt -lt $MaxAttempts -and $RetryDelaySeconds -gt 0) {
            Start-Sleep -Milliseconds ([int][Math]::Max(1, [Math]::Round($RetryDelaySeconds * 1000)))
        }
    }
    return [pscustomobject]@{ Ok = $false; Error = $lastError; Records = @(); HasNextPage = $false; EndCursor = "" }
}

function Get-RepoOwnerAndName {
    param([string]$RepoRoot, [string]$RemoteName)
    $previousError = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = @(& git -C $RepoRoot remote get-url $RemoteName 2>$null)
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousError
    }
    if ($exitCode -ne 0 -or $null -eq $output) { return $null }
    $url = ([string]($output | Select-Object -First 1)).Trim()
    if (-not $url) { return $null }
    if ($url -match '^(?:https?|ssh)://(?:[^@/]+@)?github\.com(?::\d+)?/([^/]+)/([^/]+?)(?:\.git)?/?$' -or
        $url -match '^[^@/\s]+@github\.com:([^/]+)/([^/]+?)(?:\.git)?/?$') {
        return [pscustomobject]@{ Owner = $Matches[1]; Name = $Matches[2] }
    }
    return $null
}

function New-GitHubProofUnavailable {
    param([string]$Reason)
    Write-Warning "$Reason; squash-merged branches cannot be proven and will be retained."
    return [pscustomobject]@{ Available = $false; PullRequests = @(); Reason = $Reason; Source = "unavailable" }
}

function Get-MergedPullRequests {
    if ($env:VIDEO_DIRECTOR_CLEANUP_NO_GH -eq "1") {
        return New-GitHubProofUnavailable "GitHub query disabled (VIDEO_DIRECTOR_CLEANUP_NO_GH=1)"
    }
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if ($null -eq $gh) {
        return New-GitHubProofUnavailable "gh CLI unavailable"
    }
    $timeoutSeconds = Get-EnvDoubleSetting -Name "VIDEO_DIRECTOR_CLEANUP_GH_TIMEOUT_SECONDS" -Default 60 -Minimum 0.001
    $maxAttempts = Get-EnvIntSetting -Name "VIDEO_DIRECTOR_CLEANUP_GH_MAX_ATTEMPTS" -Default 3 -Minimum 1
    $retryDelaySeconds = Get-EnvDoubleSetting -Name "VIDEO_DIRECTOR_CLEANUP_GH_RETRY_DELAY_SECONDS" -Default 2 -Minimum 0

    $ownerName = Get-RepoOwnerAndName -RepoRoot $repoRoot -RemoteName $Remote
    if ($null -eq $ownerName) {
        # Non-GitHub or unresolved remote: fall back to the REST projection.
        # gh resolves {owner}/{repo} itself; REST list responses are slower, so
        # GitHub remotes normally use the lightweight GraphQL path below.
        $projection = ".[] | {number, headRefOid: .head.sha, mergeCommit: {oid: .merge_commit_sha}, merged_at} | @json"
        $arguments = @("api", "--paginate", "repos/{owner}/{repo}/pulls?state=closed&per_page=100", "--jq", $projection)
        $response = Invoke-GhWithRetry -Arguments $arguments -TimeoutSeconds $timeoutSeconds -MaxAttempts $maxAttempts -RetryDelaySeconds $retryDelaySeconds -Interpret {
            param($text) ConvertFrom-RestJsonLinesResponse -Text $text
        }
        if (-not $response.Ok) {
            return New-GitHubProofUnavailable "GitHub REST query failed ($($response.Error))"
        }
        return [pscustomobject]@{
            Available = $true
            PullRequests = @($response.Records)
            Reason = ""
            Source = "rest-jsonl"
        }
    }

    $query = @'
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: [MERGED], first: 100, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        headRefOid
        mergeCommit { oid }
        mergedAt
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
'@
    $all = New-Object System.Collections.Generic.List[object]
    $cursor = ""
    $seenCursors = @{}
    $pageCount = 0
    while ($true) {
        $pageCount++
        if ($pageCount -gt 10000) {
            return New-GitHubProofUnavailable "GitHub GraphQL pagination exceeded the page safety limit"
        }
        $arguments = @("api", "graphql", "-f", "query=$query", "-f", "owner=$($ownerName.Owner)", "-f", "name=$($ownerName.Name)")
        if ($cursor) { $arguments += @("-f", "cursor=$cursor") }
        $page = Invoke-GhWithRetry -Arguments $arguments -TimeoutSeconds $timeoutSeconds -MaxAttempts $maxAttempts -RetryDelaySeconds $retryDelaySeconds -Interpret {
            param($text) ConvertFrom-GraphQlPageResponse -Text $text
        }
        if (-not $page.Ok) {
            return New-GitHubProofUnavailable "GitHub GraphQL query failed on page $pageCount ($($page.Error))"
        }
        foreach ($record in @($page.Records)) { $all.Add($record) }
        if (-not $page.HasNextPage) { break }
        $nextCursor = [string]$page.EndCursor
        if (-not $nextCursor -or $seenCursors.ContainsKey($nextCursor)) {
            return New-GitHubProofUnavailable "GitHub GraphQL pagination cursor did not advance"
        }
        $seenCursors[$nextCursor] = $true
        $cursor = $nextCursor
    }
    # Every page succeeded: only now is the GitHub proof complete.
    return [pscustomobject]@{
        Available = $true
        PullRequests = $all.ToArray()
        Reason = ""
        Source = "graphql"
    }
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
$githubProof = Get-MergedPullRequests
$mergedPullRequests = @()
$githubProofAvailable = $false
if ($null -ne $githubProof) {
    $githubProofAvailable = [bool]$githubProof.Available
    if ($githubProofAvailable) { $mergedPullRequests = @($githubProof.PullRequests) }
}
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
    GitHubProofAvailable = [bool]$githubProofAvailable
    MergedPrCount = @($mergedPullRequests).Count
    WorktreeLocks = @($worktreeLocks)
    CleanedBranches = @($cleaned)
    MergedBranchesFound = @($wouldDelete)
    RetainedBranches = @($retained)
    ExitCode = 0
} | ConvertTo-Json -Depth 4
