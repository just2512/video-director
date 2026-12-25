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

function ConvertTo-NormalizedPath {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return "" }
    try { return [System.IO.Path]::GetFullPath($Value).TrimEnd('\','/') } catch { return "" }
}

function Test-PathWithinRoot {
    param([string]$Path, [string]$Root)
    $p = ConvertTo-NormalizedPath $Path
    $r = ConvertTo-NormalizedPath $Root
    if (-not $p -or -not $r) { return $false }
    if ($p.Equals($r, [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
    $separator = [System.IO.Path]::DirectorySeparatorChar
    return $p.StartsWith($r + $separator, [System.StringComparison]::OrdinalIgnoreCase)
}

function Test-ManagedRootPath {
    param([string]$Root, [string]$RepositoryRoot)
    if ([string]::IsNullOrWhiteSpace($Root) -or -not [System.IO.Path]::IsPathRooted($Root)) { return $false }
    $full = ConvertTo-NormalizedPath $Root
    $repoFull = ConvertTo-NormalizedPath $RepositoryRoot
    if (-not $full -or -not $repoFull) { return $false }
    $driveRoot = ConvertTo-NormalizedPath ([System.IO.Path]::GetPathRoot($full))
    if (-not $driveRoot -or $full.Equals($driveRoot, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    if ($full.Equals($repoFull, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    $separator = [System.IO.Path]::DirectorySeparatorChar
    if ($repoFull.StartsWith($full + $separator, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
    return $true
}

function Get-WorktreeOwnership {
    param([string]$WorktreePath, [string]$CommonGitDir)
    $pathFull = ConvertTo-NormalizedPath $WorktreePath
    if (-not (Test-Path -LiteralPath $pathFull -PathType Container)) {
        return @{ Owned = $false; Reason = "path_missing"; GitDir = "" }
    }
    $dotGit = Join-Path $pathFull ".git"
    if (-not (Test-Path -LiteralPath $dotGit -PathType Leaf)) {
        return @{ Owned = $false; Reason = "gitdir_file_missing"; GitDir = "" }
    }
    $line = Get-Content -LiteralPath $dotGit -TotalCount 1 -ErrorAction SilentlyContinue
    if (-not $line -or $line -notmatch '^gitdir:\s*(.+)$') {
        return @{ Owned = $false; Reason = "gitdir_file_invalid"; GitDir = "" }
    }
    $target = $Matches[1].Trim()
    if (-not [System.IO.Path]::IsPathRooted($target)) { $target = Join-Path $pathFull $target }
    $targetFull = ConvertTo-NormalizedPath $target
    $commonFull = ConvertTo-NormalizedPath $CommonGitDir
    $worktreesDir = ConvertTo-NormalizedPath (Join-Path $commonFull "worktrees")
    if (-not $targetFull -or -not $worktreesDir -or
        $targetFull.Equals($worktreesDir, [System.StringComparison]::OrdinalIgnoreCase) -or
        -not (Test-PathWithinRoot -Path $targetFull -Root $worktreesDir)) {
        return @{ Owned = $false; Reason = "gitdir_outside_repo"; GitDir = $targetFull }
    }
    if (-not (Test-Path -LiteralPath $targetFull -PathType Container)) {
        return @{ Owned = $false; Reason = "gitdir_metadata_missing"; GitDir = $targetFull }
    }
    $pointerPath = Join-Path $targetFull "gitdir"
    if (-not (Test-Path -LiteralPath $pointerPath -PathType Leaf)) {
        return @{ Owned = $false; Reason = "gitdir_pointer_missing"; GitDir = $targetFull }
    }
    $pointer = ([string](Get-Content -LiteralPath $pointerPath -Raw -ErrorAction SilentlyContinue)).Trim()
    $pointerFull = ConvertTo-NormalizedPath $pointer
    if (-not $pointerFull -or
        -not $pointerFull.Equals((ConvertTo-NormalizedPath $dotGit), [System.StringComparison]::OrdinalIgnoreCase)) {
        return @{ Owned = $false; Reason = "gitdir_pointer_mismatch"; GitDir = $targetFull }
    }
    return @{ Owned = $true; Reason = "ok"; GitDir = $targetFull }
}

function Test-KnownIgnoredPath {
    param([string]$RelativePath)
    $path = ([string]$RelativePath -replace '\\', '/').TrimEnd('/')
    if (-not $path) { return $false }
    if ($path -match '(^|/)(__pycache__|\.pytest_cache|\.ruff_cache|\.mypy_cache|node_modules)(/|$)') { return $true }
    if ($path -match '\.pyc$') { return $true }
    return $false
}

function Get-IgnoredClassification {
    param([string]$WorktreePath)
    $raw = @(& git -C $WorktreePath ls-files --others --ignored --exclude-standard --directory 2>$null)
    if ($LASTEXITCODE -ne 0) {
        return @{ Ok = $false; Known = @(); Unknown = @(); Error = "git_ls_files_ignored_failed" }
    }
    $known = New-Object System.Collections.Generic.List[string]
    $unknown = New-Object System.Collections.Generic.List[string]
    foreach ($line in $raw) {
        $relative = ([string]$line).Trim()
        if (-not $relative) { continue }
        if (Test-KnownIgnoredPath $relative) { $known.Add($relative) } else { $unknown.Add($relative) }
    }
    return @{
        Ok = $true
        Known = @($known | Sort-Object -Unique)
        Unknown = @($unknown | Sort-Object -Unique)
        Error = ""
    }
}

function Get-ActiveClaudeSessionPaths {
    $claude = Get-Command claude -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $claude) {
        return @{
            Available = $false
            Failed = $true
            Paths = @()
            Error = "CLAUDE_CLI_UNAVAILABLE"
        }
    }
    $exitCode = 1
    try {
        $previousEncoding = [Console]::OutputEncoding
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        try {
            $raw = (& $claude.Source agents --json --all 2>$null | Out-String)
            $exitCode = $LASTEXITCODE
        } finally {
            [Console]::OutputEncoding = $previousEncoding
        }
    } catch {
        return @{
            Available = $true
            Failed = $true
            Paths = @()
            Error = ("CLAUDE_AGENTS_LAUNCH_FAILED: " + $_.Exception.Message)
        }
    }
    if ($exitCode -ne 0) {
        return @{
            Available = $true
            Failed = $true
            Paths = @()
            Error = "CLAUDE_AGENTS_NONZERO_EXIT_$exitCode"
        }
    }
    $trimmed = $raw.Trim()
    if (-not $trimmed) {
        return @{
            Available = $true
            Failed = $true
            Paths = @()
            Error = "CLAUDE_AGENTS_EMPTY_OUTPUT"
        }
    }
    if (-not ($trimmed.StartsWith("[") -and $trimmed.EndsWith("]"))) {
        return @{
            Available = $true
            Failed = $true
            Paths = @()
            Error = "CLAUDE_AGENTS_INVALID_SCHEMA_TOP_LEVEL"
        }
    }
    try {
        $parsed = ConvertFrom-Json -InputObject $trimmed -ErrorAction Stop
    } catch {
        return @{
            Available = $true
            Failed = $true
            Paths = @()
            Error = ("CLAUDE_AGENTS_INVALID_JSON: " + $_.Exception.Message)
        }
    }
    if ($null -eq $parsed) {
        if ($trimmed -match '^\[\s*\]$') {
            $items = @()
        } else {
            return @{
                Available = $true
                Failed = $true
                Paths = @()
                Error = "CLAUDE_AGENTS_INVALID_SCHEMA_NULL"
            }
        }
    } else {
        $items = @($parsed)
    }
    $paths = New-Object System.Collections.Generic.List[string]
    foreach ($item in $items) {
        if ($null -eq $item -or $item -is [string] -or $item -is [ValueType] -or
            $item -isnot [System.Management.Automation.PSCustomObject]) {
            return @{
                Available = $true
                Failed = $true
                Paths = @()
                Error = "CLAUDE_AGENTS_INVALID_SCHEMA_ITEM"
            }
        }
        $cwdProp = $item.PSObject.Properties["cwd"]
        if ($null -eq $cwdProp -or -not ($cwdProp.Value -is [string]) -or
            [string]::IsNullOrWhiteSpace([string]$cwdProp.Value)) {
            return @{
                Available = $true
                Failed = $true
                Paths = @()
                Error = "CLAUDE_AGENTS_INVALID_SCHEMA_CWD"
            }
        }
        $state = ""
        $stateProp = $item.PSObject.Properties["state"]
        if ($null -ne $stateProp -and $null -ne $stateProp.Value) {
            if (-not ($stateProp.Value -is [string])) {
                return @{
                    Available = $true
                    Failed = $true
                    Paths = @()
                    Error = "CLAUDE_AGENTS_INVALID_SCHEMA_STATE"
                }
            }
            $state = ([string]$stateProp.Value).ToLowerInvariant()
        }
        $hasPid = $false
        $pidProp = $item.PSObject.Properties["pid"]
        if ($null -ne $pidProp -and $null -ne $pidProp.Value) {
            try {
                if ([int]$pidProp.Value -gt 0) { $hasPid = $true }
            } catch {
                return @{
                    Available = $true
                    Failed = $true
                    Paths = @()
                    Error = "CLAUDE_AGENTS_INVALID_SCHEMA_PID"
                }
            }
        }
        if ($hasPid -or ($state -and $state -notin @("done", "exited", "completed", "stopped", "failed"))) {
            $normalized = ConvertTo-NormalizedPath ([string]$cwdProp.Value)
            if ($normalized -and -not $paths.Contains($normalized)) { $paths.Add($normalized) }
        }
    }
    return @{
        Available = $true
        Failed = $false
        Paths = @($paths | Sort-Object)
        Error = ""
    }
}

function Get-PathSizeBytes {
    param([string]$Path)
    $errors = New-Object System.Collections.Generic.List[string]
    $full = ConvertTo-NormalizedPath $Path
    if (-not $full -or -not (Test-Path -LiteralPath $full -PathType Container)) {
        $errors.Add("SIZE_PATH_MISSING_OR_NOT_DIRECTORY")
        return @{ Bytes = [int64]0; Complete = $false; Errors = @($errors.ToArray()) }
    }
    $total = [int64]0
    $complete = $true
    $stack = New-Object 'System.Collections.Generic.Stack[string]'
    $stack.Push($full)
    while ($stack.Count -gt 0) {
        $dir = $stack.Pop()
        $entries = @()
        try {
            $entries = @(([System.IO.DirectoryInfo]::new($dir)).EnumerateFileSystemInfos())
        } catch {
            $complete = $false
            if ($errors.Count -lt 20) {
                $errors.Add("ENUM_FAILED $dir :: $($_.Exception.GetType().Name)")
            }
            continue
        }
        foreach ($entry in $entries) {
            try {
                $attributes = $entry.Attributes
                if (($attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
                if (($attributes -band [System.IO.FileAttributes]::Directory) -ne 0) {
                    $stack.Push($entry.FullName)
                } else {
                    $total += [int64]$entry.Length
                }
            } catch {
                $complete = $false
                if ($errors.Count -lt 20) {
                    $errors.Add("ENTRY_FAILED $($entry.FullName) :: $($_.Exception.GetType().Name)")
                }
            }
        }
    }
    return @{
        Bytes = [int64]$total
        Complete = [bool]$complete
        Errors = @($errors.ToArray())
    }
}

function Get-ManagedWorktreeEvaluation {
    param(
        [string]$Path,
        [string]$Branch,
        [string]$HeadSha,
        [bool]$Locked,
        [string]$LockReason,
        [bool]$Bare,
        [string]$RepositoryRoot,
        [string]$CurrentRootFull,
        [string[]]$ManagedRoots,
        [string]$CommonGitDir,
        [hashtable]$ActiveSessionInfo
    )
    $pathFull = ConvertTo-NormalizedPath $Path
    $inManaged = $false
    $managedRoot = ""
    foreach ($root in $ManagedRoots) {
        if (-not $root) { continue }
        $rootFull = ConvertTo-NormalizedPath $root
        if (Test-PathWithinRoot -Path $pathFull -Root $rootFull) {
            if (-not $pathFull.Equals($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
                $inManaged = $true
                $managedRoot = $rootFull
                break
            }
        }
    }
    $exists = Test-Path -LiteralPath $pathFull -PathType Container
    $sizeMeasurement = if ($exists) {
        Get-PathSizeBytes -Path $pathFull
    } else {
        @{ Bytes = [int64]0; Complete = $true; Errors = @() }
    }
    $sizeBytes = [int64]$sizeMeasurement.Bytes
    $sizeKnown = [bool]$sizeMeasurement.Complete
    $sizeReason = if (-not $exists) {
        "path_missing"
    } elseif ($sizeKnown) {
        "measured"
    } else {
        "incomplete_measurement"
    }
    $sizeErrors = @($sizeMeasurement.Errors)
    $ownership = @{ Owned = $false; Reason = "path_missing"; GitDir = "" }
    if ($exists) { $ownership = Get-WorktreeOwnership -WorktreePath $pathFull -CommonGitDir $CommonGitDir }
    $dirtyLines = @()
    $statusError = ""
    $ignored = @{ Ok = $false; Known = @(); Unknown = @(); Error = "path_missing" }
    if ($exists) {
        $statusRaw = @(& git -C $pathFull status --porcelain --untracked-files=normal 2>$null)
        if ($LASTEXITCODE -ne 0) {
            $statusError = "git_status_failed"
        } else {
            $dirtyLines = @($statusRaw | ForEach-Object { ([string]$_).TrimEnd() } | Where-Object { $_ })
        }
        $ignored = Get-IgnoredClassification -WorktreePath $pathFull
    }
    $active = $false
    foreach ($sessionCwd in @($ActiveSessionInfo.Paths)) {
        if (-not $sessionCwd) { continue }
        if (Test-PathWithinRoot -Path $sessionCwd -Root $pathFull) { $active = $true; break }
    }
    $blockingReasons = New-Object System.Collections.Generic.List[string]
    if (-not $inManaged) { $blockingReasons.Add("outside_managed_worktree_roots") }
    if ($pathFull.Equals($CurrentRootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        $blockingReasons.Add("current_worktree")
    }
    if ($Branch -eq "main") { $blockingReasons.Add("main_branch_worktree") }
    if ($Bare) { $blockingReasons.Add("bare_worktree") }
    if ($Locked) {
        $reasonText = if ($LockReason) { "locked:$LockReason" } else { "locked" }
        $blockingReasons.Add($reasonText)
    }
    if ($statusError) { $blockingReasons.Add($statusError) }
    elseif ($dirtyLines.Count -gt 0) { $blockingReasons.Add("dirty_or_untracked") }
    if (-not $exists) {
        $blockingReasons.Add("path_missing")
    } else {
        if (-not $ownership.Owned) { $blockingReasons.Add("unowned_worktree:" + $ownership.Reason) }
        if (-not $ignored.Ok) { $blockingReasons.Add("ignored_check_failed") }
        elseif (@($ignored.Unknown).Count -gt 0) { $blockingReasons.Add("unknown_ignored_data") }
    }
    if (-not [bool]$ActiveSessionInfo.Available -or [bool]$ActiveSessionInfo.Failed) {
        $queryError = [string]$ActiveSessionInfo.Error
        if ($queryError) {
            $blockingReasons.Add("active_session_query_failed:" + $queryError)
        } else {
            $blockingReasons.Add("active_session_query_failed")
        }
    } elseif ($active) {
        $blockingReasons.Add("active_claude_session")
    }
    return @{
        Path = $pathFull
        Branch = $Branch
        Head = $HeadSha
        SizeBytes = [int64]$sizeBytes
        SizeKnown = $sizeKnown
        SizeReason = $sizeReason
        SizeErrors = @($sizeErrors)
        InManagedRoot = $inManaged
        ManagedRoot = $managedRoot
        Exists = $exists
        Locked = $Locked
        LockReason = $LockReason
        OwnedByRepo = [bool]$ownership.Owned
        OwnershipReason = [string]$ownership.Reason
        Dirty = ($dirtyLines.Count -gt 0)
        DirtySummary = @($dirtyLines)
        IgnoredKnown = @($ignored.Known)
        IgnoredUnknown = @($ignored.Unknown)
        IgnoredError = [string]$ignored.Error
        ActiveSession = $active
        BlockingReasons = @($blockingReasons)
        SafeToRemove = ($exists -and $inManaged -and $blockingReasons.Count -eq 0)
        Result = "UNKNOWN"
        Reason = ""
        MergeProof = ""
    }
}

function Invoke-PhysicalWorktreeRemoval {
    param([string]$Path, [string]$RepositoryRoot)
    $pathFull = ConvertTo-NormalizedPath $Path
    $output = @(& git -C $RepositoryRoot worktree remove $pathFull 2>&1)
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        $detail = (($output | ForEach-Object { [string]$_ }) -join " ").Trim()
        return @{ Success = $false; Error = "git_worktree_remove_failed:$code $detail" }
    }
    if (Test-Path -LiteralPath $pathFull) {
        return @{ Success = $false; Error = "worktree_directory_still_exists" }
    }
    $registered = $false
    $listLines = @(& git -C $RepositoryRoot worktree list --porcelain 2>$null)
    foreach ($line in $listLines) {
        if ([string]$line -match '^worktree (.+)$') {
            $entry = ConvertTo-NormalizedPath $Matches[1]
            if ($entry.Equals($pathFull, [System.StringComparison]::OrdinalIgnoreCase)) {
                $registered = $true
                break
            }
        }
    }
    if ($registered) {
        return @{ Success = $false; Error = "worktree_still_registered" }
    }
    return @{ Success = $true; Error = "" }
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

$rootFull = ConvertTo-NormalizedPath $repoRoot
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

$commonDirRaw = (Invoke-Git -GitArgs @("rev-parse", "--git-common-dir") | Select-Object -First 1).Trim()
if (-not [System.IO.Path]::IsPathRooted($commonDirRaw)) {
    $commonDirRaw = Join-Path $repoRoot $commonDirRaw
}
$commonGitDir = ConvertTo-NormalizedPath $commonDirRaw

$canonicalWorktreeRoot = ConvertTo-NormalizedPath (Join-Path (Join-Path $repoRoot ".claude") "worktrees")
$legacyWorktreeRoot = ""
$legacyRaw = $env:VIDEO_DIRECTOR_LEGACY_WORKTREE_ROOT
if (-not [string]::IsNullOrWhiteSpace($legacyRaw)) {
    if (-not (Test-ManagedRootPath -Root $legacyRaw -RepositoryRoot $repoRoot)) {
        throw "UNSAFE_LEGACY_WORKTREE_ROOT: $legacyRaw"
    }
    $legacyWorktreeRoot = ConvertTo-NormalizedPath $legacyRaw
}
$managedRoots = New-Object System.Collections.Generic.List[string]
if ($canonicalWorktreeRoot) { $managedRoots.Add($canonicalWorktreeRoot) }
if ($legacyWorktreeRoot -and -not ($managedRoots -contains $legacyWorktreeRoot)) {
    $managedRoots.Add($legacyWorktreeRoot)
}
$managedRootsArray = @($managedRoots.ToArray())

$activeSessionInfo = Get-ActiveClaudeSessionPaths

$proofs = @{}
$branchShaSet = @{}
$branchShaByName = @{}
foreach ($name in $localBranches) {
    $branchShaOutput = Invoke-Git -GitArgs @("rev-parse", "--verify", "refs/heads/$name")
    $branchSha = ($branchShaOutput | Select-Object -First 1).Trim()
    $branchShaByName[$name] = $branchSha
    $branchShaSet[$branchSha] = $true
}
$worktreeHeadByPath = @{}
foreach ($worktree in $worktrees) {
    if ($worktree.Branch) { continue }
    $wtPath = ConvertTo-NormalizedPath $worktree.Path
    if (-not (Test-Path -LiteralPath $wtPath -PathType Container)) { continue }
    $headOutput = @(& git -C $wtPath rev-parse HEAD 2>$null)
    if ($LASTEXITCODE -eq 0 -and @($headOutput).Count -gt 0) {
        $headSha = ([string]$headOutput[0]).Trim()
        if ($headSha -match "^[0-9a-f]{40,64}$") {
            $worktreeHeadByPath[$wtPath] = $headSha
            $branchShaSet[$headSha] = $true
        }
    }
}
$ancestorProofs = Get-AncestorOfMergedPrHeadProofs -BaseSha $baseSha -MergedPrIndex $mergedPrIndex -BranchShaSet $branchShaSet
foreach ($name in $localBranches) {
    $proof = Get-SquashMergeProof -BranchSha $branchShaByName[$name] -BaseSha $baseSha -MergedPrIndex $mergedPrIndex -BaseCache $baseContainsCache -AncestorProofs $ancestorProofs
    if ($proof) { $proofs[$name] = $proof }
}
$currentProof = $null
if ($currentBranch -and $proofs.ContainsKey($currentBranch)) { $currentProof = $proofs[$currentBranch] }

$currentWorktreeRecord = $worktrees | Where-Object {
    (ConvertTo-NormalizedPath $_.Path).Equals($rootFull, [System.StringComparison]::OrdinalIgnoreCase)
} | Select-Object -First 1
$currentWorktreeLocked = [bool]($currentWorktreeRecord -and $currentWorktreeRecord.Locked)
$canMoveCurrentWorktree = ($currentWorktreeClean -and -not $currentWorktreeLocked)

if ($canMoveCurrentWorktree -and $currentBranch -and $currentBranch -ne "main" -and $currentProof -and $Apply) {
    $mainWorktree = $worktrees | Where-Object { $_.Branch -eq "main" } | Select-Object -First 1
    if ($null -eq $mainWorktree -or (ConvertTo-NormalizedPath $mainWorktree.Path).Equals($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        $localMainExists = $localBranches -contains "main"
        if ($localMainExists) {
            Invoke-Git -GitArgs @("switch", "main") | Out-Null
        } else {
            Invoke-Git -GitArgs @("switch", "--detach", $baseSha) | Out-Null
        }
        $currentBranch = (Invoke-Git -GitArgs @("branch", "--show-current") | Select-Object -First 1).Trim()
    } else {
        $currentCommit = (Invoke-Git -GitArgs @("rev-parse", "HEAD") | Select-Object -First 1).Trim()
        Invoke-Git -GitArgs @("switch", "--detach", $currentCommit) | Out-Null
        $currentBranch = ""
    }
}

$worktreeEvaluations = New-Object System.Collections.Generic.List[object]
$evaluationByPath = @{}
$inventoryEntries = New-Object System.Collections.Generic.List[object]
$inventoryByPath = @{}
foreach ($worktree in $worktrees) {
    $pathFull = ConvertTo-NormalizedPath $worktree.Path
    $branchName = [string]$worktree.Branch
    $headSha = ""
    if ($branchName -and $branchShaByName.ContainsKey($branchName)) {
        $headSha = $branchShaByName[$branchName]
    } elseif ($worktreeHeadByPath.ContainsKey($pathFull)) {
        $headSha = $worktreeHeadByPath[$pathFull]
    }
    $eval = Get-ManagedWorktreeEvaluation -Path $pathFull -Branch $branchName -HeadSha $headSha `
        -Locked ([bool]$worktree.Locked) -LockReason ([string]$worktree.LockReason) -Bare ([bool]$worktree.Bare) `
        -RepositoryRoot $repoRoot -CurrentRootFull $rootFull -ManagedRoots $managedRootsArray `
        -CommonGitDir $commonGitDir -ActiveSessionInfo $activeSessionInfo
    $worktreeEvaluations.Add($eval)
    $evaluationByPath[$pathFull] = $eval
    if ($eval.InManagedRoot) {
        $entry = [ordered]@{
            Path = $eval.Path
            ManagedRoot = $eval.ManagedRoot
            Branch = $eval.Branch
            Head = $eval.Head
            SizeBytes = [int64]$eval.SizeBytes
            SizeKnown = [bool]$eval.SizeKnown
            SizeReason = [string]$eval.SizeReason
            SizeErrors = @($eval.SizeErrors)
            Exists = $eval.Exists
            Locked = $eval.Locked
            LockReason = $eval.LockReason
            OwnedByRepo = $eval.OwnedByRepo
            OwnershipReason = $eval.OwnershipReason
            Dirty = $eval.Dirty
            DirtySummary = @($eval.DirtySummary)
            IgnoredKnown = @($eval.IgnoredKnown)
            IgnoredUnknown = @($eval.IgnoredUnknown)
            ActiveSession = $eval.ActiveSession
            BlockingReasons = @($eval.BlockingReasons)
            MergeProof = ""
            Result = "UNKNOWN"
            Reason = ""
        }
        $inventoryEntries.Add($entry)
        $inventoryByPath[$eval.Path] = $entry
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
$removedWorktrees = New-Object System.Collections.Generic.List[string]
$retainedWorktrees = New-Object System.Collections.Generic.List[string]
$failures = New-Object System.Collections.Generic.List[string]
$processedWorktreePaths = @{}

foreach ($name in $localBranches) {
    if ($name -eq "main" -or $name -eq "master") { continue }

    $branchSha = $branchShaByName[$name]
    $proof = $proofs[$name]
    if (-not $proof) {
        $retained.Add("$name :: not provably merged (unmerged, closed-unmerged, or GitHub unavailable)")
        continue
    }
    if ($name -eq $currentBranch -and -not $canMoveCurrentWorktree) {
        if ($currentWorktreeLocked) {
            $reason = if ($currentWorktreeRecord -and $currentWorktreeRecord.LockReason) {
                $currentWorktreeRecord.LockReason
            } else { "locked" }
            $retained.Add("$name :: current worktree is locked ($reason); branch is provably merged [$proof]")
        } else {
            $retained.Add("$name :: current worktree has uncommitted or untracked changes; branch is provably merged [$proof]")
        }
        continue
    }

    $wouldDelete.Add($name)
    if (-not $Apply) { continue }

    $attached = $worktrees | Where-Object { $_.Branch -eq $name } | Select-Object -First 1
    if ($null -eq $attached) {
        Invoke-Git -GitArgs @("branch", "-D", "--", $name) | Out-Null
        $cleaned.Add("$name [$proof]")
        continue
    }

    $attachedPath = ConvertTo-NormalizedPath $attached.Path
    if ($processedWorktreePaths.ContainsKey($attachedPath)) { continue }
    $processedWorktreePaths[$attachedPath] = $true

    if ($attachedPath.Equals($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        try {
            Invoke-Git -GitArgs @("branch", "-D", "--", $name) | Out-Null
            $cleaned.Add("$name [$proof]")
            if ($inventoryByPath.ContainsKey($attachedPath)) {
                $inventoryByPath[$attachedPath].Result = "BRANCH_DELETED_CURRENT_WORKTREE_KEPT"
                $inventoryByPath[$attachedPath].Reason = "current_worktree_preserved"
                $inventoryByPath[$attachedPath].MergeProof = $proof
            }
        } catch {
            $failures.Add("branch_delete_failed branch=$name error=$($_.Exception.Message)")
            $retained.Add("$name :: branch delete failed after current worktree preserve [$proof]")
        }
        continue
    }

    $eval = $evaluationByPath[$attachedPath]
    if ($null -eq $eval) {
        $failures.Add("worktree_evaluation_missing path=$attachedPath branch=$name")
        $retained.Add("$name :: worktree evaluation missing; branch retained [$proof]")
        continue
    }
    if (-not $eval.Exists) {
        Invoke-Git -GitArgs @("worktree", "prune") | Out-Null
        try {
            Invoke-Git -GitArgs @("branch", "-D", "--", $name) | Out-Null
            $cleaned.Add("$name [$proof]")
            $removedWorktrees.Add("$attachedPath branch=$name head=$branchSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=registered_worktree_path_already_absent")
            if ($inventoryByPath.ContainsKey($attachedPath)) {
                $inventoryByPath[$attachedPath].Result = "REMOVED_ALREADY_ABSENT"
                $inventoryByPath[$attachedPath].Reason = "path_already_absent"
                $inventoryByPath[$attachedPath].MergeProof = $proof
            }
        } catch {
            $failures.Add("branch_delete_failed branch=$name error=$($_.Exception.Message)")
            $retained.Add("$name :: branch delete failed after stale prune [$proof]")
        }
        continue
    }
    if (-not $eval.SafeToRemove) {
        $reasonText = if (@($eval.BlockingReasons).Count -gt 0) {
            @($eval.BlockingReasons) -join ","
        } else { "not_safe_to_remove" }
        $retained.Add("$name :: worktree safe-cleanup refused ($reasonText) [$proof]")
        $retainedWorktrees.Add("$attachedPath branch=$name head=$branchSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=$reasonText")
        if ($inventoryByPath.ContainsKey($attachedPath)) {
            $inventoryByPath[$attachedPath].Result = "RETAINED"
            $inventoryByPath[$attachedPath].Reason = $reasonText
            $inventoryByPath[$attachedPath].MergeProof = $proof
        }
        continue
    }
    $removal = Invoke-PhysicalWorktreeRemoval -Path $attachedPath -RepositoryRoot $repoRoot
    if (-not $removal.Success) {
        $failures.Add("worktree_remove_failed path=$attachedPath branch=$name error=$($removal.Error)")
        $retained.Add("$name :: worktree physical removal failed; branch retained [$proof]")
        $retainedWorktrees.Add("$attachedPath branch=$name head=$branchSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=$($removal.Error)")
        if ($inventoryByPath.ContainsKey($attachedPath)) {
            $inventoryByPath[$attachedPath].Result = "MISSING"
            $inventoryByPath[$attachedPath].Reason = [string]$removal.Error
            $inventoryByPath[$attachedPath].MergeProof = $proof
        }
        continue
    }
    $removedWorktrees.Add("$attachedPath branch=$name head=$branchSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=merged_worktree_removed proof=$proof")
    try {
        Invoke-Git -GitArgs @("branch", "-D", "--", $name) | Out-Null
        $cleaned.Add("$name [$proof]")
        if ($inventoryByPath.ContainsKey($attachedPath)) {
            $inventoryByPath[$attachedPath].Result = "REMOVED"
            $inventoryByPath[$attachedPath].Reason = "merged_worktree_removed_and_branch_deleted"
            $inventoryByPath[$attachedPath].MergeProof = $proof
        }
    } catch {
        $failures.Add("branch_delete_failed branch=$name error=$($_.Exception.Message)")
        $retained.Add("$name :: worktree removed but branch delete failed [$proof]")
        if ($inventoryByPath.ContainsKey($attachedPath)) {
            $inventoryByPath[$attachedPath].Result = "REMOVED_WORKTREE_BRANCH_DELETE_FAILED"
            $inventoryByPath[$attachedPath].Reason = [string]$_.Exception.Message
            $inventoryByPath[$attachedPath].MergeProof = $proof
        }
    }
}

foreach ($eval in $worktreeEvaluations) {
    if (-not $eval.InManagedRoot) { continue }
    if ($processedWorktreePaths.ContainsKey($eval.Path)) { continue }
    $processedWorktreePaths[$eval.Path] = $true
    $entry = $inventoryByPath[$eval.Path]

    if ($eval.Path.Equals($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        $entry.Result = "RETAINED"
        $entry.Reason = "current_worktree"
        $retainedWorktrees.Add("$($eval.Path) branch=$($eval.Branch) head=$($eval.Head) size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=current_worktree")
        continue
    }
    if (-not $Apply) {
        $entry.Result = "DRY_RUN"
        $entry.Reason = (@($eval.BlockingReasons) -join ",")
        continue
    }
    if (-not $eval.Exists) {
        Invoke-Git -GitArgs @("worktree", "prune") | Out-Null
        $entry.Result = "REMOVED_ALREADY_ABSENT"
        $entry.Reason = "registered_worktree_path_missing"
        $removedWorktrees.Add("$($eval.Path) branch=$($eval.Branch) head=$($eval.Head) size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=registered_worktree_path_already_absent")
        continue
    }
    if (@($eval.BlockingReasons).Count -gt 0) {
        $reasonText = @($eval.BlockingReasons) -join ","
        $entry.Result = "RETAINED"
        $entry.Reason = $reasonText
        $retainedWorktrees.Add("$($eval.Path) branch=$($eval.Branch) head=$($eval.Head) size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=$reasonText")
        continue
    }
    if ($eval.Branch) {
        $branchProof = $proofs[$eval.Branch]
        if ($branchProof) {
            $entry.Result = "RETAINED"
            $entry.Reason = "merged_branch_worktree_not_handled"
            $retainedWorktrees.Add("$($eval.Path) branch=$($eval.Branch) head=$($eval.Head) size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=merged_branch_worktree_not_handled proof=$branchProof")
            continue
        }
        $removal = Invoke-PhysicalWorktreeRemoval -Path $eval.Path -RepositoryRoot $repoRoot
        if (-not $removal.Success) {
            $failures.Add("worktree_remove_failed path=$($eval.Path) branch=$($eval.Branch) error=$($removal.Error)")
            $entry.Result = "MISSING"
            $entry.Reason = [string]$removal.Error
            $retainedWorktrees.Add("$($eval.Path) branch=$($eval.Branch) head=$($eval.Head) size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=$($removal.Error)")
            continue
        }
        try {
            $null = Invoke-Git -GitArgs @("rev-parse", "--verify", "refs/heads/$($eval.Branch)")
        } catch {
            $failures.Add("unmerged_branch_ref_lost branch=$($eval.Branch) path=$($eval.Path)")
        }
        $removedWorktrees.Add("$($eval.Path) branch=$($eval.Branch) head=$($eval.Head) size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=unmerged_checkout_removed_branch_retained")
        $entry.Result = "REMOVED_CHECKOUT_BRANCH_RETAINED"
        $entry.Reason = "inactive_clean_unmerged_checkout"
        continue
    }

    $headSha = [string]$eval.Head
    $proof = $null
    if ($headSha) {
        $proof = Get-SquashMergeProof -BranchSha $headSha -BaseSha $baseSha -MergedPrIndex $mergedPrIndex -BaseCache $baseContainsCache -AncestorProofs $ancestorProofs
    }
    if (-not $proof) {
        $entry.Result = "RETAINED"
        $entry.Reason = "detached_head_not_provably_merged"
        $retainedWorktrees.Add("$($eval.Path) branch=(detached) head=$headSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=detached_head_not_provably_merged")
        continue
    }
    $entry.MergeProof = [string]$proof
    $removal = Invoke-PhysicalWorktreeRemoval -Path $eval.Path -RepositoryRoot $repoRoot
    if (-not $removal.Success) {
        $failures.Add("worktree_remove_failed path=$($eval.Path) branch=(detached) error=$($removal.Error)")
        $entry.Result = "MISSING"
        $entry.Reason = [string]$removal.Error
        $retainedWorktrees.Add("$($eval.Path) branch=(detached) head=$headSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=$($removal.Error)")
        continue
    }
    $removedWorktrees.Add("$($eval.Path) branch=(detached) head=$headSha size_bytes=$($eval.SizeBytes) size_known=$($eval.SizeKnown) reason=detached_merged_worktree_removed proof=$proof")
    $entry.Result = "REMOVED"
    $entry.Reason = "detached_merged_worktree_removed"
}

foreach ($entry in $inventoryEntries) {
    if ($entry.Result -eq "UNKNOWN") {
        $entry.Result = "RETAINED"
        $entry.Reason = "unclassified_worktree_retained"
        $retainedWorktrees.Add("$($entry.Path) branch=$($entry.Branch) head=$($entry.Head) size_bytes=$($entry.SizeBytes) size_known=$($entry.SizeKnown) reason=unclassified_worktree_retained")
    }
}

$reclaimedSizeBytes = [int64]0
$reclaimedUnknownSizeWorktrees = New-Object System.Collections.Generic.List[string]
foreach ($entry in $inventoryEntries) {
    if ([string]$entry.Result -notlike "REMOVED*") { continue }
    if ([bool]$entry.SizeKnown) {
        $reclaimedSizeBytes += [int64]$entry.SizeBytes
    } else {
        $reclaimedUnknownSizeWorktrees.Add("$($entry.Path) branch=$($entry.Branch) head=$($entry.Head) result=$($entry.Result) size_bytes=$($entry.SizeBytes) size_reason=$($entry.SizeReason) size_errors=$(@($entry.SizeErrors) -join ';')")
    }
}

$unregisteredManagedDirectories = New-Object System.Collections.Generic.List[string]
$unregisteredManagedDirectoryInventory = New-Object System.Collections.Generic.List[object]
foreach ($root in $managedRootsArray) {
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
    foreach ($dir in (Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)) {
        $dirFull = ConvertTo-NormalizedPath $dir.FullName
        $registered = $false
        foreach ($eval in $worktreeEvaluations) {
            if ($eval.Path.Equals($dirFull, [System.StringComparison]::OrdinalIgnoreCase)) {
                $registered = $true
                break
            }
        }
        if (-not $registered) {
            $unregisteredManagedDirectories.Add($dirFull)
            $dirSize = Get-PathSizeBytes -Path $dirFull
            $unregisteredManagedDirectoryInventory.Add([ordered]@{
                Path = $dirFull
                SizeBytes = [int64]$dirSize.Bytes
                SizeKnown = [bool]$dirSize.Complete
                SizeReason = if ([bool]$dirSize.Complete) { "measured" } else { "incomplete_measurement" }
                SizeErrors = @($dirSize.Errors)
                Reason = "unregistered_directory_retained"
            })
        }
    }
}

$pruneExit = 0
if ($Apply) {
    try {
        Invoke-Git -GitArgs @("worktree", "prune") | Out-Null
    } catch {
        $failures.Add("worktree_prune_failed error=$($_.Exception.Message)")
        $pruneExit = 1
    }
}

$cleanupStatus = if ($failures.Count -gt 0) { "MISSING" } else { "PASS" }
$exitCode = if ($failures.Count -gt 0) { 1 } else { 0 }

$result = [pscustomobject]@{
    Repository = $repoRoot
    BaseRef = $BaseRef
    BaseSha = $baseSha
    Apply = [bool]$Apply
    CurrentBranch = $currentBranch
    CurrentWorktreeClean = [bool]$currentWorktreeClean
    CurrentWorktreeLocked = [bool]$currentWorktreeLocked
    GitHubProofAvailable = [bool]$githubProofAvailable
    MergedPrCount = @($mergedPullRequests).Count
    WorktreeRoots = [ordered]@{
        Canonical = $canonicalWorktreeRoot
        Legacy = $legacyWorktreeRoot
        Managed = @($managedRootsArray)
    }
    ActiveSessionQuery = [ordered]@{
        Available = [bool]$activeSessionInfo.Available
        Failed = [bool]$activeSessionInfo.Failed
        Count = @($activeSessionInfo.Paths).Count
        Error = [string]$activeSessionInfo.Error
    }
    WorktreeLocks = @($worktreeLocks)
    WorktreeInventory = @($inventoryEntries.ToArray())
    ReclaimedSizeBytes = [int64]$reclaimedSizeBytes
    ReclaimedSizeComplete = (@($reclaimedUnknownSizeWorktrees).Count -eq 0)
    ReclaimedUnknownSizeWorktrees = @($reclaimedUnknownSizeWorktrees.ToArray())
    RemovedWorktrees = @($removedWorktrees.ToArray())
    RetainedWorktrees = @($retainedWorktrees.ToArray())
    UnregisteredManagedDirectories = @($unregisteredManagedDirectories.ToArray())
    UnregisteredManagedDirectoryInventory = @($unregisteredManagedDirectoryInventory.ToArray())
    MissingOperations = @($failures.ToArray())
    CleanupStatus = $cleanupStatus
    WorktreePruneExit = $pruneExit
    CleanedBranches = @($cleaned)
    MergedBranchesFound = @($wouldDelete)
    RetainedBranches = @($retained)
    ExitCode = $exitCode
}
$result | ConvertTo-Json -Depth 8
exit $exitCode
