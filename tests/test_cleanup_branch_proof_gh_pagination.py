"""Branch cleanup GitHub-proof pagination, retry and fail-closed fixtures.

The cleanup script under test (``tools/cleanup_merged_local_branches.ps1``)
proves squash/rebase-merged local branches through GitHub's PR record.  These
tests build throwaway Git repositories and mock the ``gh`` CLI to assert:

* a GraphQL query follows every cursor page and finds a branch merged on a
  later page;
* a timed-out ``gh`` attempt is killed and retried, and retry exhaustion is
  bounded;
* any page failure, corrupt/partial response, missing cursor or malformed
  record fails closed: GitHub proof is unavailable and every branch is kept;
* a proven squash merge is deleted;
* unmerged and closed-unmerged branches are retained;
* an empty successful query reports ``GitHubProofAvailable=true``;
* the legacy REST-shaped JSONL projection is still consumed correctly.

Every repository lives in pytest's ``tmp_path``; the real repository is never
modified.  The module needs ``git`` and ``pwsh`` and runs on Windows and on any
host where both are available.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLEANUP_SCRIPT = REPO_ROOT / "tools" / "cleanup_merged_local_branches.ps1"
PWSH = shutil.which("pwsh")
GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(
    PWSH is None or GIT is None,
    reason="branch-proof fixtures require pwsh and git",
)

GH_STUB_SOURCE = r'''
import json
import os
import sys
import time
from pathlib import Path

state_dir = Path(os.environ["VD_TEST_GH_STATE"])
counter_path = state_dir / "counter"
try:
    count = int(counter_path.read_text(encoding="utf-8"))
except (FileNotFoundError, ValueError):
    count = 0
count += 1
counter_path.write_text(str(count), encoding="utf-8")

with (state_dir / "calls.jsonl").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"call": count, "args": sys.argv[1:]}) + "\n")

config = json.loads((state_dir / "config.json").read_text(encoding="utf-8"))
responses = config["responses"]
spec = responses[min(count - 1, len(responses) - 1)]
sleep_seconds = spec.get("sleep", 0)
if sleep_seconds:
    time.sleep(sleep_seconds)
stdout = spec.get("stdout", "")
if not isinstance(stdout, str):
    stdout = json.dumps(stdout)
sys.stdout.write(stdout)
stderr = spec.get("stderr", "")
if stderr:
    sys.stderr.write(stderr)
sys.exit(int(spec.get("exit", 0)))
'''


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class GhStub:
    """Install a mocked ``gh`` CLI ahead of PATH for one test."""

    def __init__(self, root: Path, responses: list[dict]) -> None:
        self.state_dir = root / "gh-state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir = root / "gh-bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        stub_script = self.state_dir / "gh_stub.py"
        stub_script.write_text(GH_STUB_SOURCE, encoding="utf-8")
        (self.state_dir / "config.json").write_text(
            json.dumps({"responses": responses}), encoding="utf-8"
        )
        if sys.platform == "win32":
            wrapper = self.bin_dir / "gh.ps1"
            wrapper.write_text(
                f"& {_ps_single_quote(sys.executable)} "
                f"{_ps_single_quote(str(stub_script))} @args\n"
                "exit $LASTEXITCODE\n",
                encoding="utf-8",
            )
        else:
            wrapper = self.bin_dir / "gh"
            wrapper.write_text(
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
                f"{shlex.quote(str(stub_script))} \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

    def calls(self) -> list[dict]:
        path = self.state_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({result.returncode}): "
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout.strip()


def init_repo(root: Path, *, github_remote: bool = True) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "main.txt").write_text("base", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    if github_remote:
        git(repo, "remote", "add", "origin",
            "https://github.com/just2512/video-director.git")
    return repo


def create_branch_commit(repo: Path, branch: str, filename: str, content: str) -> str:
    git(repo, "switch", "-q", "-c", branch, "main")
    (repo / filename).write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", f"{branch} commit")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    return sha


def squash_merge_to_main(repo: Path, name: str) -> str:
    (repo / f"{name}.txt").write_text(name, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", f"squash {name}")
    return git(repo, "rev-parse", "HEAD")


def publish_base(repo: Path) -> str:
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    return git(repo, "rev-parse", "refs/remotes/origin/main")


def local_branches(repo: Path) -> list[str]:
    raw = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return [line.strip() for line in raw.splitlines() if line.strip()]


def pr_node(number: int, head_sha: str, merge_sha: str | None,
            merged_at: str | None = "2026-12-01T00:00:00Z") -> dict:
    return {
        "number": number,
        "headRefOid": head_sha,
        "mergeCommit": {"oid": merge_sha} if merge_sha else None,
        "mergedAt": merged_at,
    }


def graphql_page(nodes: list[dict], *, has_next: bool = False,
                 end_cursor: str | None = None) -> dict:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "nodes": nodes,
                    "pageInfo": {
                        "hasNextPage": has_next,
                        "endCursor": end_cursor,
                    },
                }
            }
        }
    }


def parse_report(completed: subprocess.CompletedProcess) -> dict:
    text = completed.stdout
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        raise AssertionError(
            "cleanup script did not print a JSON report.\n"
            f"EXIT: {completed.returncode}\nSTDOUT:\n{completed.stdout}\n"
            f"STDERR:\n{completed.stderr}"
        )
    return json.loads(text[start:end + 1])


def run_cleanup(
    repo: Path,
    stub: GhStub,
    *,
    apply: bool = True,
    timeout: str = "10",
    attempts: str = "3",
    retry_delay: str = "0",
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PATH"] = str(stub.bin_dir) + os.pathsep + env.get("PATH", "")
    env["VD_TEST_GH_STATE"] = str(stub.state_dir)
    env["VIDEO_DIRECTOR_CLEANUP_GH_TIMEOUT_SECONDS"] = timeout
    env["VIDEO_DIRECTOR_CLEANUP_GH_MAX_ATTEMPTS"] = attempts
    env["VIDEO_DIRECTOR_CLEANUP_GH_RETRY_DELAY_SECONDS"] = retry_delay
    env.pop("VIDEO_DIRECTOR_CLEANUP_NO_GH", None)
    command = [PWSH, "-NoProfile"]
    if sys.platform == "win32":
        command += ["-ExecutionPolicy", "Bypass"]
    command += [
        "-File", str(CLEANUP_SCRIPT),
        "-Remote", "origin",
        "-BaseRef", "refs/remotes/origin/main",
    ]
    if apply:
        command.append("-Apply")
    return subprocess.run(
        command,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def call_contains(call: dict, needle: str) -> bool:
    return any(needle in arg for arg in call["args"])


def test_graphql_pagination_consumes_all_pages_and_deletes_late_branch(tmp_path):
    repo = init_repo(tmp_path)
    early_sha = create_branch_commit(repo, "early-branch", "early.txt", "early")
    early_merge = squash_merge_to_main(repo, "early-merge")
    late_sha = create_branch_commit(repo, "late-branch", "late.txt", "late")
    late_merge = squash_merge_to_main(repo, "late-merge")
    base_sha = publish_base(repo)

    filler_head = "a" * 40
    filler_merge = "b" * 40
    stub = GhStub(
        tmp_path,
        [
            {
                "stdout": graphql_page(
                    [pr_node(101, early_sha, early_merge)],
                    has_next=True,
                    end_cursor="cursor-1",
                )
            },
            {
                "stdout": graphql_page(
                    [pr_node(102, filler_head, filler_merge)],
                    has_next=True,
                    end_cursor="cursor-2",
                )
            },
            {
                "stdout": graphql_page(
                    [pr_node(103, late_sha, late_merge)],
                    has_next=False,
                    end_cursor=None,
                )
            },
        ],
    )

    completed = run_cleanup(repo, stub, apply=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["BaseSha"] == base_sha
    assert report["GitHubProofAvailable"] is True
    assert report["MergedPrCount"] == 3

    cleaned = report["CleanedBranches"]
    assert any(entry.startswith("early-branch [") for entry in cleaned)
    assert any(entry.startswith("late-branch [") for entry in cleaned)
    assert "early-branch" not in local_branches(repo)
    assert "late-branch" not in local_branches(repo)

    calls = stub.calls()
    assert len(calls) == 3
    assert not call_contains(calls[0], "cursor=")
    assert call_contains(calls[1], "cursor=cursor-1")
    assert call_contains(calls[2], "cursor=cursor-2")


def test_timeout_retries_then_succeeds(tmp_path):
    repo = init_repo(tmp_path)
    branch_sha = create_branch_commit(repo, "slow-gh-branch", "slow.txt", "slow")
    merge_sha = squash_merge_to_main(repo, "slow-merge")
    publish_base(repo)
    stub = GhStub(
        tmp_path,
        [
            {"sleep": 15, "stdout": "", "exit": 0},
            {
                "stdout": graphql_page(
                    [pr_node(201, branch_sha, merge_sha)],
                    has_next=False,
                    end_cursor=None,
                ),
                "exit": 0,
            },
        ],
    )

    started = time.monotonic()
    completed = run_cleanup(
        repo, stub, apply=True, timeout="2", attempts="3", retry_delay="0"
    )
    elapsed = time.monotonic() - started
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is True
    assert report["MergedPrCount"] == 1
    assert any(entry.startswith("slow-gh-branch [") for entry in report["CleanedBranches"])
    assert "slow-gh-branch" not in local_branches(repo)
    assert len(stub.calls()) == 2
    assert elapsed < 12, f"hung gh call was not bounded by the timeout ({elapsed:.1f}s)"


def test_timeout_retry_exhaustion_is_bounded_and_fails_closed(tmp_path):
    repo = init_repo(tmp_path)
    create_branch_commit(repo, "always-hangs", "hang.txt", "hang")
    publish_base(repo)
    stub = GhStub(tmp_path, [{"sleep": 15, "stdout": "", "exit": 0}])

    started = time.monotonic()
    completed = run_cleanup(
        repo, stub, apply=True, timeout="2", attempts="2", retry_delay="0"
    )
    elapsed = time.monotonic() - started
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is False
    assert report["MergedPrCount"] == 0
    assert report["CleanedBranches"] == []
    assert any(entry.startswith("always-hangs ::") for entry in report["RetainedBranches"])
    assert "always-hangs" in local_branches(repo)
    assert len(stub.calls()) == 2
    assert elapsed < 12, f"bounded retry took too long ({elapsed:.1f}s)"


def test_second_page_failure_fails_closed_and_retains_all_branches(tmp_path):
    repo = init_repo(tmp_path)
    page1_sha = create_branch_commit(repo, "page1-branch", "page1.txt", "one")
    page1_merge = squash_merge_to_main(repo, "page1-merge")
    page2_sha = create_branch_commit(repo, "page2-branch", "page2.txt", "two")
    page2_merge = squash_merge_to_main(repo, "page2-merge")
    publish_base(repo)
    stub = GhStub(
        tmp_path,
        [
            {
                "stdout": graphql_page(
                    [pr_node(301, page1_sha, page1_merge)],
                    has_next=True,
                    end_cursor="cursor-1",
                ),
                "exit": 0,
            },
            {"stdout": "", "stderr": "HTTP 502", "exit": 1},
        ],
    )

    completed = run_cleanup(
        repo, stub, apply=True, timeout="5", attempts="2", retry_delay="0"
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is False
    assert report["MergedPrCount"] == 0
    assert report["CleanedBranches"] == []
    assert report["MergedBranchesFound"] == []
    retained_names = [entry.split(" ::")[0] for entry in report["RetainedBranches"]]
    assert "page1-branch" in retained_names
    assert "page2-branch" in retained_names
    branches = local_branches(repo)
    assert "page1-branch" in branches
    assert "page2-branch" in branches
    # page 1 succeeded once; page 2 was retried and exhausted its bounded attempts.
    assert len(stub.calls()) == 1 + 2


@pytest.mark.parametrize(
    "case",
    [
        "corrupt-json-on-later-page",
        "missing-end-cursor",
        "missing-page-info",
        "invalid-merged-record",
    ],
)
def test_partial_or_corrupt_response_fails_closed(tmp_path, case):
    repo = init_repo(tmp_path)
    branch_sha = create_branch_commit(repo, "fragile-branch", "fragile.txt", "x")
    merge_sha = squash_merge_to_main(repo, "fragile-merge")
    publish_base(repo)

    valid_node = pr_node(401, branch_sha, merge_sha)
    if case == "corrupt-json-on-later-page":
        responses = [
            {
                "stdout": graphql_page(
                    [valid_node], has_next=True, end_cursor="cursor-1"
                ),
                "exit": 0,
            },
            {"stdout": '{"data": {"repository": {"pullRequests": {', "exit": 0},
        ]
    elif case == "missing-end-cursor":
        responses = [
            {
                "stdout": graphql_page(
                    [valid_node], has_next=True, end_cursor=None
                ),
                "exit": 0,
            }
        ]
    elif case == "missing-page-info":
        payload = graphql_page([valid_node], has_next=False, end_cursor=None)
        del payload["data"]["repository"]["pullRequests"]["pageInfo"]
        responses = [{"stdout": payload, "exit": 0}]
    else:
        bad_node = {
            "number": 401,
            "headRefOid": branch_sha,
            "mergeCommit": None,
            "mergedAt": "2026-12-01T00:00:00Z",
        }
        responses = [
            {"stdout": graphql_page([bad_node], has_next=False, end_cursor=None),
             "exit": 0}
        ]

    stub = GhStub(tmp_path, responses)
    completed = run_cleanup(
        repo, stub, apply=True, timeout="5", attempts="1", retry_delay="0"
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is False
    assert report["MergedPrCount"] == 0
    assert report["CleanedBranches"] == []
    assert report["MergedBranchesFound"] == []
    assert any(
        entry.startswith("fragile-branch ::") for entry in report["RetainedBranches"]
    )
    assert "fragile-branch" in local_branches(repo)


def test_squash_merge_proven_and_deleted(tmp_path):
    repo = init_repo(tmp_path)
    branch_sha = create_branch_commit(repo, "squashed-branch", "squash.txt", "s")
    merge_sha = squash_merge_to_main(repo, "squash-merge")
    base_sha = publish_base(repo)
    stub = GhStub(
        tmp_path,
        [
            {
                "stdout": graphql_page(
                    [pr_node(501, branch_sha, merge_sha)],
                    has_next=False,
                    end_cursor=None,
                ),
                "exit": 0,
            }
        ],
    )

    completed = run_cleanup(repo, stub, apply=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    expected_fields = {
        "Repository",
        "BaseRef",
        "BaseSha",
        "Apply",
        "CurrentBranch",
        "CurrentWorktreeClean",
        "CurrentWorktreeLocked",
        "GitHubProofAvailable",
        "MergedPrCount",
        "WorktreeLocks",
        "CleanedBranches",
        "MergedBranchesFound",
        "RetainedBranches",
        "ExitCode",
    }
    assert expected_fields <= set(report)
    assert report["BaseSha"] == base_sha
    assert report["Apply"] is True
    assert report["GitHubProofAvailable"] is True
    assert report["MergedPrCount"] == 1
    assert report["CleanedBranches"] == ["squashed-branch [MERGED_PR_HEAD #501]"]
    assert report["MergedBranchesFound"] == ["squashed-branch"]
    assert "squashed-branch" not in local_branches(repo)
    assert report["ExitCode"] == 0


def test_unmerged_and_closed_unmerged_branches_retained(tmp_path):
    repo = init_repo(tmp_path)
    merged_sha = create_branch_commit(repo, "merged-branch", "merged.txt", "m")
    merged_commit = squash_merge_to_main(repo, "merged-merge")
    create_branch_commit(repo, "unmerged-branch", "unmerged.txt", "u")
    closed_sha = create_branch_commit(
        repo, "closed-unmerged-branch", "closed.txt", "c"
    )
    publish_base(repo)
    stub = GhStub(
        tmp_path,
        [
            {
                "stdout": graphql_page(
                    [
                        pr_node(601, merged_sha, merged_commit),
                        pr_node(602, closed_sha, None, merged_at=None),
                    ],
                    has_next=False,
                    end_cursor=None,
                ),
                "exit": 0,
            }
        ],
    )

    completed = run_cleanup(repo, stub, apply=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is True
    assert report["MergedPrCount"] == 1
    assert report["CleanedBranches"] == ["merged-branch [MERGED_PR_HEAD #601]"]
    branches = local_branches(repo)
    assert "merged-branch" not in branches
    assert "unmerged-branch" in branches
    assert "closed-unmerged-branch" in branches
    retained_names = [entry.split(" ::")[0] for entry in report["RetainedBranches"]]
    assert "unmerged-branch" in retained_names
    assert "closed-unmerged-branch" in retained_names


def test_empty_successful_query_reports_proof_available(tmp_path):
    repo = init_repo(tmp_path)
    create_branch_commit(repo, "no-pr-branch", "nopr.txt", "n")
    publish_base(repo)
    stub = GhStub(
        tmp_path,
        [
            {
                "stdout": graphql_page([], has_next=False, end_cursor=None),
                "exit": 0,
            }
        ],
    )

    completed = run_cleanup(repo, stub, apply=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is True
    assert report["MergedPrCount"] == 0
    assert report["CleanedBranches"] == []
    assert "no-pr-branch" in local_branches(repo)


def test_legacy_rest_jsonl_response_still_consumed(tmp_path):
    repo = init_repo(tmp_path, github_remote=False)
    branch_sha = create_branch_commit(repo, "legacy-merged", "legacy.txt", "l")
    merge_sha = squash_merge_to_main(repo, "legacy-merge")
    closed_sha = create_branch_commit(repo, "legacy-closed", "closed.txt", "c")
    publish_base(repo)
    lines = [
        json.dumps(
            {
                "number": 701,
                "headRefOid": branch_sha,
                "mergeCommit": {"oid": merge_sha},
                "merged_at": "2026-12-01T00:00:00Z",
            }
        ),
        json.dumps(
            {
                "number": 702,
                "headRefOid": closed_sha,
                "mergeCommit": {"oid": closed_sha},
                "merged_at": None,
            }
        ),
    ]
    stub = GhStub(tmp_path, [{"stdout": "\n".join(lines) + "\n", "exit": 0}])

    completed = run_cleanup(repo, stub, apply=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = parse_report(completed)
    assert report["GitHubProofAvailable"] is True
    assert report["MergedPrCount"] == 1
    assert report["CleanedBranches"] == ["legacy-merged [MERGED_PR_HEAD #701]"]
    branches = local_branches(repo)
    assert "legacy-merged" not in branches
    assert "legacy-closed" in branches
