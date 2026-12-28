"""Windows-only fixtures for the W6 local-execution PowerShell tools.

The PowerShell script under ``tools/tests/Test-CleanupTools.ps1`` builds throwaway
git repositories and process fixtures and asserts:

* normal, squash and rebase-style merges are proven and deleted;
* a branch tip that is an ancestor of a merged PR head is proven and deleted;
* a merged-PR index larger than 300 entries is fully read (pagination);
* merged worktrees in managed roots are physically removed before branch
  deletion, detached merged worktrees are reclaimed, and safe inactive
  unmerged checkouts are removed while keeping branch refs;
* dirty, locked, active-session, unknown-ignored-data, and removal-failure
  worktrees are retained with explicit reasons and MISSING status;
* a closed-unmerged PR, new local commits after a merge, a dirty linked
  worktree and a locked linked worktree are retained with explicit reasons;
* the run-temp orphan sweep checks wrapper and Claude child independently,
  detects PID reuse, and retains malformed or file-locked directories;
* the wrapper derives its temp root from repoRoot/.claude/tmp, redirects
  TEMP/TMP/TMPDIR before loading helpers, ignores a C-drive parent TEMP, and
  removes the run directory afterwards;
* the wrapper gives the Claude child a repo-local CLAUDE_CONFIG_DIR on the
  project drive, restores the caller's config directory before branch cleanup,
  creates the config directory, and leaves the original config data untouched;
* the wrapper also scopes LOCALAPPDATA to repoRoot/.claude/localappdata for the
  Claude child and inherited MCP-like grandchildren, keeps claude-cli-nodejs
  MCP logs on the project drive, restores the caller's LOCALAPPDATA before
  cleanup and when it was originally absent, and leaves sentinel data intact.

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
        check=False,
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
    assert "claude_child_saw_repo_claude_config_dir" in result.stdout, combined
    assert "claude_config_dir_created_in_repo" in result.stdout, combined
    assert "original_claude_config_dir_preserved" in result.stdout, combined
    assert "wrapper_cleanup_keeps_original_claude_config_dir" in result.stdout, combined
    assert "native_claude_saw_repo_claude_config_dir" in result.stdout, combined
    assert "native_claude_config_dir_not_sentinel" in result.stdout, combined
    assert "claude_child_saw_repo_localappdata" in result.stdout, combined
    assert "claude_localappdata_dir_created_in_repo" in result.stdout, combined
    assert "claude_localappdata_mcp_log_landed_in_repo" in result.stdout, combined
    assert "original_localappdata_preserved" in result.stdout, combined
    assert "wrapper_cleanup_keeps_original_localappdata" in result.stdout, combined
    assert "native_claude_saw_repo_localappdata" in result.stdout, combined
    assert "native_claude_localappdata_not_sentinel" in result.stdout, combined
    assert "native_mcp_like_child_inherited_repo_localappdata" in result.stdout, combined
    assert "native_mcp_like_child_inherited_repo_config_dir" in result.stdout, combined
    assert "native_mcp_like_child_inherited_run_temp" in result.stdout, combined
    assert "native_localappdata_absent_child_still_isolated" in result.stdout, combined
    assert "wrapper_cleanup_restores_absent_localappdata" in result.stdout, combined
    assert "wrapper_launch_failure_exit_nonzero" in result.stdout, combined
    assert "claude_missing_fails_before_launch" in result.stdout, combined
    assert "wrapper_launch_failure_cleanup_restored_env" in result.stdout, combined
    assert "wrapper_launch_failure_run_temp_removed" in result.stdout, combined
    assert "wrapper_launch_failure_no_probe" in result.stdout, combined
    assert "merged_worktree_physically_removed" in result.stdout, combined
    assert "legacy_worktree_physically_removed" in result.stdout, combined
    assert "detached_merged_worktree_physically_removed" in result.stdout, combined
    assert "unmerged_checkout_physically_removed" in result.stdout, combined
    assert "unmerged_checkout_branch_ref_present" in result.stdout, combined
    assert "dirty_worktree_directory_preserved" in result.stdout, combined
    assert "locked_worktree_directory_preserved" in result.stdout, combined
    assert "unknown_ignored_file_preserved" in result.stdout, combined
    assert "active_worktree_directory_preserved" in result.stdout, combined
    assert "failed_removal_report_missing" in result.stdout, combined
    assert "invalid_legacy_root_fails_closed" in result.stdout, combined
    assert "machine_temp_not_used" in result.stdout, combined
    assert "temp_redirected_before_helper" in result.stdout, combined
    assert "child_temp_matches_run_temp_and_repo_temp_root" in result.stdout, combined
    assert "unsafe_reparse_temp_root_fails_closed" in result.stdout, combined
    assert "canonical_worktree_root_reported" in result.stdout, combined
    assert "legacy_worktree_root_reported" in result.stdout, combined
    assert "worktree_inventory_size_measured" in result.stdout, combined
    assert "worktree_inventory_fields_reported" in result.stdout, combined
    assert "size_incomplete_worktree_physically_removed" in result.stdout, combined
    assert "size_incomplete_inventory_reported" in result.stdout, combined
    assert "size_incomplete_excluded_from_reclaimed" in result.stdout, combined
    assert "active_query_valid_active_agent_retained" in result.stdout, combined
    assert "active_query_cli_missing_fail_closed" in result.stdout, combined
    assert "active_query_nonzero_exit_empty_stdout_fail_closed" in result.stdout, combined
    assert "active_query_malformed_json_fail_closed" in result.stdout, combined
    assert "active_query_invalid_schema_fail_closed" in result.stdout, combined
    assert "active_query_valid_empty_result_removes_worktree" in result.stdout, combined
