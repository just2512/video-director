# Helpers for the Claude Code run-temp lifecycle, dot-sourced by
# tools/Invoke-ClaudeCodeRun.ps1.
#
# Process lifetime authority: a named Windows Job Object created per run.
# Claude is created suspended, assigned to the job, verified, and only then
# resumed.  Windows keeps membership in the kernel, so children and
# grandchildren are counted regardless of parent exit or sampling gaps.  The
# legacy (PID, Process.StartTime) identity list remains as diagnostic and audit
# metadata and as the backward-compatible gate for run directories written
# before named jobs existed.

if (-not ("JobObjectNative" -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

public static class JobObjectNative
{
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct STARTUPINFO
    {
        public int cb;
        public string lpReserved;
        public string lpDesktop;
        public string lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public int dwProcessId, dwThreadId;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr OpenJobObject(uint access, bool inherit, string name);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool QueryInformationJobObject(IntPtr job, int infoClass, IntPtr info,
        int length, out int returnLength);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool result);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateProcess(IntPtr process, uint exitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr process, out uint exitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll")]
    static extern IntPtr GetStdHandle(int which);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool CreateProcess(string application, string commandLine,
        IntPtr processAttributes, IntPtr threadAttributes, bool inheritHandles, uint flags,
        IntPtr environment, string currentDirectory, ref STARTUPINFO startupInfo,
        out PROCESS_INFORMATION processInformation);

    const uint CREATE_SUSPENDED = 0x00000004;
    const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
    const int STARTF_USESTDHANDLES = 0x00000100;
    const uint JOB_OBJECT_QUERY = 0x0004;
    const uint JOB_OBJECT_ASSIGN_PROCESS = 0x0001;
    const int JobObjectBasicAccountingInformation = 1;
    const int JobObjectExtendedLimitInformation = 9;

    public static IntPtr Create(string name)
    {
        IntPtr handle = CreateJobObject(IntPtr.Zero, name);
        if (handle == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateJobObject failed");
        return handle;
    }

    public static IntPtr Open(string name)
    {
        IntPtr handle = OpenJobObject(JOB_OBJECT_QUERY | JOB_OBJECT_ASSIGN_PROCESS, false, name);
        if (handle == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "OpenJobObject failed");
        return handle;
    }

    public static void Close(IntPtr handle)
    {
        if (handle != IntPtr.Zero) CloseHandle(handle);
    }

    public static void Assign(IntPtr job, IntPtr process)
    {
        if (!AssignProcessToJobObject(job, process))
            throw new Win32Exception(Marshal.GetLastWin32Error(), "AssignProcessToJobObject failed");
    }

    public static bool Contains(IntPtr job, IntPtr process)
    {
        bool result;
        if (!IsProcessInJob(process, job, out result))
            throw new Win32Exception(Marshal.GetLastWin32Error(), "IsProcessInJob failed");
        return result;
    }

    public static int ActiveProcesses(IntPtr job)
    {
        IntPtr buffer = Marshal.AllocHGlobal(48);
        try
        {
            for (int i = 0; i < 48; i++) Marshal.WriteByte(buffer, i, 0);
            int returned;
            if (!QueryInformationJobObject(job, JobObjectBasicAccountingInformation,
                                           buffer, 48, out returned))
                throw new Win32Exception(Marshal.GetLastWin32Error(),
                    "QueryInformationJobObject(accounting) failed");
            // TotalUserTime, TotalKernelTime, ThisPeriodTotalUserTime,
            // ThisPeriodTotalKernelTime (4 x 8 bytes), TotalPageFaultCount,
            // TotalProcesses, ActiveProcesses, TotalTerminatedProcesses.
            return Marshal.ReadInt32(buffer, 40);
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    public static int[] ProcessIds(IntPtr job)
    {
        const int JobObjectBasicProcessIdList = 3;
        int size = 8 + 1024 * IntPtr.Size;
        IntPtr buffer = Marshal.AllocHGlobal(size);
        try
        {
            int returned;
            if (!QueryInformationJobObject(job, JobObjectBasicProcessIdList,
                                           buffer, size, out returned))
                throw new Win32Exception(Marshal.GetLastWin32Error(),
                    "QueryInformationJobObject(process list) failed");
            int count = Marshal.ReadInt32(buffer, 4);
            int[] ids = new int[count];
            for (int i = 0; i < count; i++)
            {
                ids[i] = (int)(long)Marshal.ReadIntPtr(buffer, 8 + i * IntPtr.Size);
            }
            return ids;
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    public static int LimitFlags(IntPtr job)
    {
        IntPtr buffer = Marshal.AllocHGlobal(144);
        try
        {
            for (int i = 0; i < 144; i++) Marshal.WriteByte(buffer, i, 0);
            int returned;
            if (!QueryInformationJobObject(job, JobObjectExtendedLimitInformation,
                                           buffer, 144, out returned))
                throw new Win32Exception(Marshal.GetLastWin32Error(),
                    "QueryInformationJobObject(limits) failed");
            // JOBOBJECT_BASIC_LIMIT_INFORMATION.LimitFlags is at offset 16 on x64.
            return Marshal.ReadInt32(buffer, 16);
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    /// Create the process suspended, inheriting console/std handles.  The caller
    /// must assign it to a job and then resume it.
    public static PROCESS_INFORMATION StartSuspended(string application, string commandLine,
                                                     string currentDirectory)
    {
        STARTUPINFO startup = new STARTUPINFO();
        startup.cb = Marshal.SizeOf(typeof(STARTUPINFO));
        IntPtr stdin = GetStdHandle(-10);
        IntPtr stdout = GetStdHandle(-11);
        IntPtr stderr = GetStdHandle(-12);
        if (stdin != IntPtr.Zero && stdout != IntPtr.Zero && stderr != IntPtr.Zero)
        {
            startup.dwFlags = STARTF_USESTDHANDLES;
            startup.hStdInput = stdin;
            startup.hStdOutput = stdout;
            startup.hStdError = stderr;
        }
        PROCESS_INFORMATION info;
        if (!CreateProcess(application, commandLine, IntPtr.Zero, IntPtr.Zero, true,
                           CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT, IntPtr.Zero,
                           currentDirectory, ref startup, out info))
            throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateProcess failed");
        return info;
    }

    public static void Resume(IntPtr thread)
    {
        uint previous = ResumeThread(thread);
        if (previous == 0xFFFFFFFF)
            throw new Win32Exception(Marshal.GetLastWin32Error(), "ResumeThread failed");
    }

    public static void Terminate(IntPtr process, uint exitCode)
    {
        TerminateProcess(process, exitCode);
    }

    /// True while the process is still running (WAIT_TIMEOUT); false once signalled.
    public static bool IsRunning(IntPtr processHandle)
    {
        uint result = WaitForSingleObject(processHandle, 0);
        return result == 258; // WAIT_TIMEOUT
    }

    public static uint ExitCode(IntPtr processHandle)
    {
        uint code;
        if (!GetExitCodeProcess(processHandle, out code))
            throw new Win32Exception(Marshal.GetLastWin32Error(), "GetExitCodeProcess failed");
        return code;
    }

    public static void CloseProcessHandles(PROCESS_INFORMATION info)
    {
        if (info.hProcess != IntPtr.Zero) CloseHandle(info.hProcess);
        if (info.hThread != IntPtr.Zero) CloseHandle(info.hThread);
    }
}
'@
}

function ConvertTo-UtcTime {
    <#
    Normalize a reported start time to UTC.  PowerShell 7's ConvertFrom-Json
    turns an ISO-8601 string into a [datetime] automatically; coercing that back
    with [string] would reformat it in the local culture and drop the timezone
    marker, which silently shifts the comparison by the machine's UTC offset.
    #>
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [datetimeoffset]) { return $Value.UtcDateTime }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    $text = [string]$Value
    if ([string]::IsNullOrWhiteSpace($text) -or $text -eq "UNKNOWN") { return $null }
    return ([datetime]$text).ToUniversalTime()
}

function Get-RealStartTime {
    <#
    Return the recorded real start time of a process as an ISO-8601 UTC string,
    or $null when the process no longer exists or exposes no start time.
    #>
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $null }
    try {
        $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $process) { return $null }
        return $process.StartTime.ToUniversalTime().ToString("o")
    } catch {
        return $null
    }
}

function Get-ProcessIdentityState {
    <#
    Classify one recorded identity:
      gone    -- PID absent, or a different process now owns the PID;
      alive   -- the same process is still running;
      unknown -- identity missing/damaged/unreadable, "gone" cannot be proven.
    #>
    param([int]$ProcessId, $StartedAt)
    if ($ProcessId -le 0) { return "invalid" }
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $process) { return "gone" }
    $recorded = $null
    try { $recorded = ConvertTo-UtcTime -Value $StartedAt } catch { return "unknown" }
    if ($null -eq $recorded) { return "unknown" }
    try { $actual = $process.StartTime.ToUniversalTime() } catch { return "unknown" }
    if ([math]::Abs(($actual - $recorded).TotalSeconds) -gt 2) { return "gone" }
    return "alive"
}

function Test-ProcessGone {
    param([int]$ProcessId, $StartTimeIso)
    return ((Get-ProcessIdentityState -ProcessId $ProcessId -StartedAt $StartTimeIso) -eq "gone")
}

function Get-ProcessSnapshot {
    $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop |
        Select-Object ProcessId, ParentProcessId, CreationDate)
    return , $rows
}

function New-ProcessIdentity {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $null }
    $startedAt = Get-RealStartTime -ProcessId $ProcessId
    if (-not $startedAt) { $startedAt = "UNKNOWN" }
    return @{ pid = $ProcessId; started_at = $startedAt }
}

function Get-DescendantIdentities {
    <#
    Every observable descendant of RootPid in one snapshot.  Diagnostic only:
    process lifetime is decided by the named job, not by this snapshot.
    #>
    param([int]$RootPid, [object[]]$Snapshot)
    $children = @{}
    foreach ($row in @($Snapshot)) {
        $parentId = 0
        $childId = 0
        [void][int]::TryParse([string]$row.ParentProcessId, [ref]$parentId)
        [void][int]::TryParse([string]$row.ProcessId, [ref]$childId)
        if ($parentId -le 0 -or $childId -le 0) { continue }
        if (-not $children.ContainsKey($parentId)) {
            $children[$parentId] = New-Object System.Collections.Generic.List[int]
        }
        $children[$parentId].Add($childId)
    }
    $identities = New-Object System.Collections.Generic.List[object]
    $seen = @{}
    $queue = New-Object System.Collections.Generic.Queue[int]
    $queue.Enqueue($RootPid)
    $seen[$RootPid] = $true
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        if (-not $children.ContainsKey($current)) { continue }
        foreach ($childId in $children[$current]) {
            if ($seen.ContainsKey($childId)) { continue }
            $seen[$childId] = $true
            $identity = New-ProcessIdentity -ProcessId $childId
            if ($null -ne $identity) { $identities.Add($identity) }
            $queue.Enqueue($childId)
        }
    }
    return $identities.ToArray()
}

function Merge-ProcessIdentities {
    param($Existing, [object[]]$New)
    $keySet = @{}
    if ($null -ne $Existing) {
        foreach ($identity in $Existing) {
            $keySet[([string]$identity.pid + "|" + [string]$identity.started_at)] = $true
        }
    }
    $added = 0
    if ($null -eq $New) { return 0 }
    foreach ($identity in $New) {
        if ($null -eq $identity) { continue }
        $key = [string]$identity.pid + "|" + [string]$identity.started_at
        if ($keySet.ContainsKey($key)) { continue }
        $keySet[$key] = $true
        $Existing.Add($identity)
        $added++
    }
    return $added
}

function ConvertFrom-RunMetadata {
    <#
    Parse run.json into wrapper/claude identities, descendant identities, and
    job metadata.  Valid=False means the directory must be retained.

    Compatibility: the legacy extra_pids form is an array of integers.  Legacy
    metadata has no job fields; its gate remains the identity list.
    #>
    param([string]$MetadataPath)
    $result = @{
        Valid = $false
        Reasons = New-Object System.Collections.Generic.List[string]
        RunId = $null
        Wrapper = $null
        Claude = $null
        Descendants = New-Object System.Collections.Generic.List[object]
        DescendantsComplete = $true
        JobName = $null
        JobCreated = $false
    }
    if (-not (Test-Path -LiteralPath $MetadataPath)) {
        $result.Reasons.Add("metadata_missing")
        return $result
    }
    try {
        $raw = Get-Content -LiteralPath $MetadataPath -Raw
    } catch {
        $result.Reasons.Add("metadata_unreadable")
        return $result
    }
    try {
        $record = $raw | ConvertFrom-Json
    } catch {
        $result.Reasons.Add("metadata_unreadable")
        return $result
    }
    if ($null -eq $record -or $record -isnot [pscustomobject]) {
        $result.Reasons.Add("metadata_invalid")
        return $result
    }

    $runId = $record.run_id
    if ($runId -isnot [string] -or [string]::IsNullOrWhiteSpace($runId)) {
        $result.Reasons.Add("metadata_invalid:run_id")
        return $result
    }
    $result.RunId = [string]$runId

    $wrapperId = 0
    if (-not [int]::TryParse([string]$record.wrapper_pid, [ref]$wrapperId) -or $wrapperId -le 0) {
        $result.Reasons.Add("metadata_invalid:wrapper_pid")
        return $result
    }
    $result.Wrapper = @{ pid = $wrapperId; started_at = $record.wrapper_started_at }

    $claudeId = 0
    if ($record.PSObject.Properties.Name -contains "claude_pid") {
        if (-not [int]::TryParse([string]$record.claude_pid, [ref]$claudeId) -or $claudeId -lt 0) {
            $result.Reasons.Add("metadata_invalid:claude_pid")
            return $result
        }
    }
    if ($claudeId -gt 0) {
        $result.Claude = @{ pid = $claudeId; started_at = $record.claude_started_at }
    }

    if ($record.PSObject.Properties.Name -contains "job_name") {
        $jobName = $record.job_name
        if ($jobName -isnot [string] -or
            -not $jobName.StartsWith("Local\VideoDirectorClaudeRun_", [System.StringComparison]::Ordinal)) {
            $result.Reasons.Add("metadata_invalid:job_name")
            return $result
        }
        if ($record.PSObject.Properties.Name -notcontains "job_created" -or
            $record.job_created -isnot [bool]) {
            $result.Reasons.Add("metadata_invalid:job_created")
            return $result
        }
        $result.JobName = $jobName
        $result.JobCreated = [bool]$record.job_created
    }

    if ($record.PSObject.Properties.Name -contains "descendants_complete") {
        if ($record.descendants_complete -isnot [bool]) {
            $result.Reasons.Add("metadata_invalid:descendants_complete")
            return $result
        }
        $result.DescendantsComplete = [bool]$record.descendants_complete
    }

    if ($record.PSObject.Properties.Name -contains "extra_pids") {
        $extra = $record.extra_pids
        if ($null -ne $extra) {
            if ($extra -isnot [System.Array]) {
                $result.Reasons.Add("metadata_invalid:extra_pids")
                return $result
            }
            foreach ($entry in $extra) {
                if ($entry -is [int] -or $entry -is [long]) {
                    $legacyPid = [int]$entry
                    if ($legacyPid -le 0) {
                        $result.Reasons.Add("metadata_invalid:legacy_pid")
                        return $result
                    }
                    $result.Descendants.Add(@{ pid = $legacyPid; started_at = $null })
                    continue
                }
                if ($entry -isnot [pscustomobject]) {
                    $result.Reasons.Add("metadata_invalid:extra_pid_entry")
                    return $result
                }
                $entryPid = 0
                if (-not $entry.PSObject.Properties.Name.Contains("pid") -or
                    -not [int]::TryParse([string]$entry.pid, [ref]$entryPid) -or
                    $entryPid -le 0) {
                    $result.Reasons.Add("metadata_invalid:extra_pid")
                    return $result
                }
                $startedAt = $null
                if ($entry.PSObject.Properties.Name.Contains("started_at")) {
                    $startedAt = $entry.started_at
                    if ($null -ne $startedAt -and
                        $startedAt -isnot [string] -and
                        $startedAt -isnot [datetime] -and
                        $startedAt -isnot [datetimeoffset]) {
                        $result.Reasons.Add("metadata_invalid:extra_started_at")
                        return $result
                    }
                }
                $result.Descendants.Add(@{ pid = $entryPid; started_at = $startedAt })
            }
        }
    }

    $result.Valid = $true
    return $result
}

function Get-NamedJobActiveProcesses {
    <#
    Open a named job and return its active process count.  Returns -1 when the
    job no longer exists (safe: no members and no open handles).  Any other open
    or query failure throws, so callers retain the directory.
    #>
    param([string]$JobName)
    try {
        $handle = [JobObjectNative]::Open($JobName)
    } catch [System.ComponentModel.Win32Exception] {
        $code = $_.Exception.NativeErrorCode
        if ($code -eq 2 -or $code -eq 3) { return -1 }
        throw
    }
    try {
        return [JobObjectNative]::ActiveProcesses($handle)
    } finally {
        [JobObjectNative]::Close($handle)
    }
}

function Get-NamedJobProcessIds {
    <# Diagnostic/test helper: PIDs of the live members of a named job. #>
    param([string]$JobName)
    try {
        $handle = [JobObjectNative]::Open($JobName)
    } catch [System.ComponentModel.Win32Exception] {
        $code = $_.Exception.NativeErrorCode
        if ($code -eq 2 -or $code -eq 3) { return @() }
        throw
    }
    try {
        return @([JobObjectNative]::ProcessIds($handle))
    } finally {
        [JobObjectNative]::Close($handle)
    }
}

function Write-JobEmptyMarker {
    <#
    Publish the "job confirmed empty" completion marker.  Only the keeper
    writes it, and only after a successful ActiveProcesses == 0 query.  The
    marker is written to a same-directory temporary file and atomically renamed,
    so a crash can never leave a partially written marker at the final path.
    #>
    param([string]$MarkerPath, [string]$RunId, [string]$JobName,
          [int]$KeeperPid, [string]$KeeperStartedAt)
    $temporary = $MarkerPath + "." + [guid]::NewGuid().ToString("N") + ".tmp"
    try {
        $payload = [ordered]@{
            marker_version = 1
            run_id = $RunId
            job_name = $JobName
            observed_active_processes = 0
            keeper_pid = $KeeperPid
            keeper_started_at = $KeeperStartedAt
            observed_at_utc = (Get-Date).ToUniversalTime().ToString("o")
        }
        $payload | ConvertTo-Json | Set-Content -LiteralPath $temporary -Encoding UTF8
        Move-Item -LiteralPath $temporary -Destination $MarkerPath -Force
        return $true
    } catch {
        try { if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force } } catch { }
        return $false
    }
}

function Test-JobEmptyMarker {
    <#
    Validate the completion marker against this run.  Any missing, damaged or
    mismatched marker is invalid: a missing job name alone never proves the job
    was empty.
    #>
    param([string]$MarkerPath, [string]$RunId, [string]$JobName)
    if (-not (Test-Path -LiteralPath $MarkerPath)) {
        return @{ Valid = $false; Reason = "marker_missing" }
    }
    try {
        $raw = Get-Content -LiteralPath $MarkerPath -Raw
    } catch {
        return @{ Valid = $false; Reason = "marker_unreadable" }
    }
    try {
        $marker = $raw | ConvertFrom-Json
    } catch {
        return @{ Valid = $false; Reason = "marker_unreadable" }
    }
    if ($null -eq $marker -or $marker -isnot [pscustomobject]) {
        return @{ Valid = $false; Reason = "marker_invalid" }
    }
    if ($marker.marker_version -ne 1) {
        return @{ Valid = $false; Reason = "marker_invalid:version" }
    }
    if ([string]$marker.run_id -ne $RunId) {
        return @{ Valid = $false; Reason = "marker_run_id_mismatch" }
    }
    if ([string]$marker.job_name -ne $JobName) {
        return @{ Valid = $false; Reason = "marker_job_name_mismatch" }
    }
    $observed = 0
    if (-not [int]::TryParse([string]$marker.observed_active_processes, [ref]$observed) -or $observed -ne 0) {
        return @{ Valid = $false; Reason = "marker_invalid:observed_active_processes" }
    }
    $keeperPid = 0
    if (-not [int]::TryParse([string]$marker.keeper_pid, [ref]$keeperPid) -or $keeperPid -le 0) {
        return @{ Valid = $false; Reason = "marker_invalid:keeper_pid" }
    }
    $keeperStarted = $null
    try { $keeperStarted = ConvertTo-UtcTime -Value $marker.keeper_started_at } catch { }
    if ($null -eq $keeperStarted) {
        return @{ Valid = $false; Reason = "marker_invalid:keeper_started_at" }
    }
    $observedAt = $null
    try { $observedAt = ConvertTo-UtcTime -Value $marker.observed_at_utc } catch { }
    if ($null -eq $observedAt) {
        return @{ Valid = $false; Reason = "marker_invalid:observed_at_utc" }
    }
    return @{ Valid = $true; Reason = "ok" }
}

function Wait-RunJobEmpty {
    <#
    Keeper process body: hold a handle to the run's named job so the name stays
    openable while member processes are alive (a named job loses its name when
    the last handle closes even if members remain).

    The keeper exits only after a *successful* ActiveProcesses == 0 query, at
    which point it atomically publishes the empty-job marker.  An empty count is
    accepted only after a live member was observed, or after the wrapper has
    exited (the job then never had a member).  Query failures keep the handle;
    they are never treated as "empty".
    #>
    param([string]$JobName, [string]$ReadyPath, [int]$WrapperPid,
          [string]$RunId, [string]$MarkerPath)
    try {
        $handle = [JobObjectNative]::Open($JobName)
    } catch {
        try { Set-Content -LiteralPath $ReadyPath -Value ("FAILED:" + $_.Exception.Message) } catch { }
        exit 1
    }
    $keeperStartedAt = Get-RealStartTime -ProcessId $PID
    try {
        Set-Content -LiteralPath $ReadyPath -Value "READY"
        $seenMember = $false
        while ($true) {
            $active = $null
            try { $active = [JobObjectNative]::ActiveProcesses($handle) } catch { $active = $null }
            if ($null -ne $active) {
                if ($active -gt 0) {
                    $seenMember = $true
                } else {
                    $wrapperAlive = $null -ne (Get-Process -Id $WrapperPid -ErrorAction SilentlyContinue)
                    if ($seenMember -or -not $wrapperAlive) {
                        # Confirmed empty: publish the evidence, then release the
                        # name.  A marker write failure simply leaves no marker,
                        # which the gate treats as UNKNOWN and retains.
                        [void](Write-JobEmptyMarker -MarkerPath $MarkerPath -RunId $RunId `
                            -JobName $JobName -KeeperPid $PID -KeeperStartedAt $keeperStartedAt)
                        break
                    }
                }
            }
            Start-Sleep -Milliseconds 500
        }
    } finally {
        [JobObjectNative]::Close($handle)
    }
}

function Start-RunJobKeeper {
    <#
    Launch the keeper as an independent process outside the run job.  It opens
    the named job while the wrapper's own handle is still open, then keeps the
    name alive until a successful empty query lets it publish the completion
    marker.  The caller waits for the READY file before starting Claude; a
    missing/failed keeper is fail-closed at the caller.
    #>
    param([string]$JobName, [string]$ReadyPath, [string]$LibraryPath,
          [int]$WrapperPid, [string]$RunId, [string]$MarkerPath)
    $env:VD_JOB_KEEPER_NAME = $JobName
    $env:VD_JOB_KEEPER_READY = $ReadyPath
    $env:VD_JOB_KEEPER_WRAPPER = [string]$WrapperPid
    $env:VD_JOB_KEEPER_RUN = $RunId
    $env:VD_JOB_KEEPER_MARKER = $MarkerPath
    try {
        $process = Start-Process -FilePath "pwsh" -ArgumentList @(
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
            "& { . '$LibraryPath'; Wait-RunJobEmpty -JobName `$env:VD_JOB_KEEPER_NAME -ReadyPath `$env:VD_JOB_KEEPER_READY -WrapperPid ([int]`$env:VD_JOB_KEEPER_WRAPPER) -RunId `$env:VD_JOB_KEEPER_RUN -MarkerPath `$env:VD_JOB_KEEPER_MARKER }"
        ) -WindowStyle Hidden -PassThru
    } finally {
        Remove-Item Env:\VD_JOB_KEEPER_NAME -ErrorAction SilentlyContinue
        Remove-Item Env:\VD_JOB_KEEPER_READY -ErrorAction SilentlyContinue
        Remove-Item Env:\VD_JOB_KEEPER_WRAPPER -ErrorAction SilentlyContinue
        Remove-Item Env:\VD_JOB_KEEPER_RUN -ErrorAction SilentlyContinue
        Remove-Item Env:\VD_JOB_KEEPER_MARKER -ErrorAction SilentlyContinue
    }
    return $process
}

function Test-RunTempSafeToRemove {
    <#
    Decide whether a run directory may be removed.

    When the metadata names a job (new format), the job's active process count
    is the lifetime authority; an existing job with members, an unknown job
    state or a created=false-with-Claude record all retain the directory.
    Legacy metadata (no job fields) falls back to the identity rules.

    -IncludeWrapper: check the recorded wrapper identity (orphan sweep only; the
    current run's own wrapper is alive by definition).
    -JobHandle: query this live handle instead of reopening the named job.
    #>
    param([string]$MetadataPath, [switch]$IncludeWrapper, $JobHandle = $null)

    $reasons = New-Object System.Collections.Generic.List[string]
    $parsed = ConvertFrom-RunMetadata -MetadataPath $MetadataPath
    if (-not $parsed.Valid) {
        foreach ($reason in $parsed.Reasons) { $reasons.Add($reason) }
        return @{ Safe = $false; Reasons = $reasons.ToArray() }
    }
    if ($IncludeWrapper -and $null -ne $parsed.Wrapper) {
        $state = Get-ProcessIdentityState -ProcessId $parsed.Wrapper.pid -StartedAt $parsed.Wrapper.started_at
        if ($state -eq "alive") { $reasons.Add("wrapper_alive:" + $parsed.Wrapper.pid) }
        elseif ($state -eq "unknown") { $reasons.Add("wrapper_unknown:" + $parsed.Wrapper.pid) }
        elseif ($state -eq "invalid") { $reasons.Add("wrapper_invalid:" + $parsed.Wrapper.pid) }
    }
    # A successfully created Job Object is the process-lifetime authority.
    # Its active-member query / bound empty marker supersedes the sampled PID
    # list; those legacy identities remain diagnostic only. Metadata without a
    # created job still requires the conservative PID + start-time checks.
    $jobAuthority = ($null -ne $parsed.JobName) -and $parsed.JobCreated
    if (-not $jobAuthority) {
        if ($null -ne $parsed.Claude) {
            $state = Get-ProcessIdentityState -ProcessId $parsed.Claude.pid -StartedAt $parsed.Claude.started_at
            if ($state -eq "alive") { $reasons.Add("claude_alive:" + $parsed.Claude.pid) }
            elseif ($state -eq "unknown") { $reasons.Add("claude_unknown:" + $parsed.Claude.pid) }
            elseif ($state -eq "invalid") { $reasons.Add("claude_invalid:" + $parsed.Claude.pid) }
        }
        foreach ($identity in $parsed.Descendants) {
            $state = Get-ProcessIdentityState -ProcessId $identity.pid -StartedAt $identity.started_at
            if ($state -eq "alive") { $reasons.Add("descendant_alive:" + $identity.pid) }
            elseif ($state -eq "unknown") { $reasons.Add("descendant_unknown:" + $identity.pid) }
            elseif ($state -eq "invalid") { $reasons.Add("descendant_invalid:" + $identity.pid) }
        }
    }

    if ($null -ne $parsed.JobName) {
        if (-not $parsed.JobCreated) {
            # Job creation failed before any Claude process could run.  A
            # directory with a recorded Claude PID in this state is contradictory.
            if ($null -ne $parsed.Claude) {
                $reasons.Add("job_not_created_with_claude")
            }
        } else {
            $active = $null
            try {
                if ($null -ne $JobHandle -and [IntPtr]$JobHandle -ne [IntPtr]::Zero) {
                    $active = [JobObjectNative]::ActiveProcesses([IntPtr]$JobHandle)
                } else {
                    $active = Get-NamedJobActiveProcesses -JobName $parsed.JobName
                }
            } catch {
                $reasons.Add("job_query_failed:" + $_.Exception.Message)
                $active = $null
            }
            if ($null -ne $active) {
                if ($active -lt 0) {
                    # The job name is gone.  This alone does NOT prove the job
                    # was empty: a dead keeper also loses the name while members
                    # may still run.  Only the keeper's atomically published
                    # empty-job marker, bound to this run_id and job_name, may
                    # convert "name missing" into "confirmed empty".
                    $markerPath = Join-Path (Split-Path -Parent $MetadataPath) "job-empty.marker"
                    $marker = Test-JobEmptyMarker -MarkerPath $markerPath `
                        -RunId $parsed.RunId -JobName $parsed.JobName
                    if ($marker.Valid) {
                        $active = 0
                    } else {
                        $reasons.Add("job_name_missing_without_marker:" + $marker.Reason)
                        $active = $null
                    }
                }
                if ($null -ne $active -and $active -gt 0) {
                    $reasons.Add("job_active:" + $active)
                }
            }
        }
    } elseif (-not $parsed.DescendantsComplete) {
        # Legacy metadata has no job authority; incomplete sampling must retain.
        $reasons.Add("incomplete_process_sampling")
    }
    return @{ Safe = ($reasons.Count -eq 0); Reasons = $reasons.ToArray() }
}

function Remove-OrphanRunTemps {
    <#
    Sweep previous runs' temp directories.  A directory is removed only when the
    recorded wrapper is gone and either its named job is gone/empty (new format)
    or every recorded identity is provably gone (legacy format).
    Metadata-damaged, unverifiable and file-locked directories are retained.
    #>
    param([string]$TempBase, [string]$CurrentRunTemp)
    if (-not (Test-Path -LiteralPath $TempBase)) { return }
    foreach ($directory in (Get-ChildItem -LiteralPath $TempBase -Directory -ErrorAction SilentlyContinue)) {
        if ($directory.FullName -eq $CurrentRunTemp) { continue }
        $metadataPath = Join-Path $directory.FullName "run.json"
        $gate = Test-RunTempSafeToRemove -MetadataPath $metadataPath -IncludeWrapper
        if (-not $gate.Safe) {
            Write-Warning ("ORPHAN_TEMP_RETAINED PATH=$($directory.FullName) REASON=" + ($gate.Reasons -join ","))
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