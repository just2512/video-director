"""Windows-only fixtures for the W6 local-execution PowerShell tools.

The PowerShell script under ``tools/tests/Test-CleanupTools.ps1`` builds throwaway
git repositories and process fixtures and asserts:

* normal, squash and rebase-style merges are proven and deleted;
* a branch tip that is an ancestor of a merged PR head is proven and deleted;
* a merged-PR index larger than 300 entries is fully read (pagination);
* a closed-unmerged PR, new local commits after a merge, a dirty linked
  worktree and a locked linked worktree are retained with explicit reasons;
* the run-temp orphan sweep checks wrapper and Claude child independently,
  detects PID reuse, and retains malformed or file-locked directories;
* the wrapper keeps TEMP/TMP/TMPDIR on the run directory through post-run
  cleanup and removes the run directory afterwards.

These checks need real Windows process and file-lock semantics, so the module is
skipped on non-Windows hosts and when ``pwsh`` is unavailable.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL_TEST = REPO_ROOT / "tools" / "tests" / "Test-CleanupTools.ps1"

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None,
    reason="PowerShell cleanup/run-temp fixtures require Windows and pwsh",
)


def test_cleanup_and_run_temp_tool_fixtures(tmp_path):
    result = subprocess.run(
        [shutil.which("pwsh"), "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(TOOL_TEST)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1200,
    )
    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "FAIL_COUNT=0" in result.stdout, combined
    assert "pagination_beyond_300_proven" in result.stdout, combined
    assert "orphan_with_dead_wrapper_and_live_child_retained" in result.stdout, combined
    assert "structured_descendant_matching_start_retained" in result.stdout, combined
    assert "structured_descendant_reused_pid_removable" in result.stdout, combined
    assert "incomplete_process_sampling_retained" in result.stdout, combined
    assert "current_run_gate_blocks_live_descendant" in result.stdout, combined
    assert "next_run_sweep_removes_reclaimed_run" in result.stdout, combined
    assert "job_limit_flags_are_zero" in result.stdout, combined
    assert "job_assignment_contains_process" in result.stdout, combined
    assert "job_assignment_failure_detected" in result.stdout, combined
    assert "job_query_failure_retains" in result.stdout, combined
    assert "job_keeper_keeps_name_open" in result.stdout, combined
    assert "job_live_member_retained" in result.stdout, combined
    assert "job_gate_allows_after_members_exit" in result.stdout, combined
    assert "job_empty_marker_published" in result.stdout, combined
    assert "job_empty_marker_valid" in result.stdout, combined
    assert "job_name_missing_without_marker_retains" in result.stdout, combined
    assert "job_marker_corrupt_retains" in result.stdout, combined
    assert "job_marker_run_id_mismatch_retains" in result.stdout, combined
    assert "job_marker_job_name_mismatch_retains" in result.stdout, combined
    assert "job_name_missing_with_valid_marker_allows" in result.stdout, combined
    assert "job_authority_ignores_legacy_stale_pid" in result.stdout, combined
    assert "job_authority_orphan_sweep_removes_stale_pid_dir" in result.stdout, combined
    assert "job_current_handle_zero_allows_without_marker" in result.stdout, combined
    assert "killed_keeper_without_marker_retains" in result.stdout, combined
    assert "killed_keeper_after_member_exit_still_retains" in result.stdout, combined
    assert "temp_tmp_tmpdir_agree" in result.stdout, combined
