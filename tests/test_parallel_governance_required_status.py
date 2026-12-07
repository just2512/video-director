"""The branch-protection legacy status must mirror the exact governance job outcome."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_parallel_governance_publishes_status_for_the_exact_pull_request_head():
    workflow = (
        ROOT / ".github" / "workflows" / "parallel-governance.yml"
    ).read_text(encoding="utf-8")

    assert "statuses: write" in workflow
    assert "pull_request_target:" in workflow
    assert "pull_request:" not in workflow
    assert "persist-credentials: false" in workflow
    assert "id: validate" in workflow
    assert "if: always()" in workflow
    assert "VALIDATION_OUTCOME: ${{ steps.validate.outcome }}" in workflow
    assert "HEAD_SHA: ${{ github.event.pull_request.head.sha }}" in workflow
    assert '"context": "Parallel governance"' in workflow
    assert "/statuses/" in workflow
    assert 'state = "success" if outcome == "success" else "failure"' in workflow
    assert "PARALLEL_GOVERNANCE_STATUS=" in workflow


def test_parallel_governance_status_publication_is_not_success_by_default():
    workflow = (
        ROOT / ".github" / "workflows" / "parallel-governance.yml"
    ).read_text(encoding="utf-8")

    assert 'outcome = os.environ.get("VALIDATION_OUTCOME", "")' in workflow
    assert 'state = "success" if outcome == "success" else "failure"' in workflow

def test_governance_task_card_requires_execution_evidence_not_role_metadata():
    workflow = (
        ROOT / ".github" / "workflows" / "parallel-governance.yml"
    ).read_text(encoding="utf-8")
    required = workflow.split("required = [", 1)[1].split("]", 1)[0]

    for field in ("BASE_SHA", "TASK_BRANCH", "OWNED_FILES", "NO_TOUCH",
                  "FOCUSED_TESTS", "LOCAL_ACCEPTANCE", "FINAL_CANDIDATE_SHA",
                  "UNRESOLVED_ITEMS", "NEXT_ACTION"):
        assert f'"{field}"' in required

    for field in ("ISSUE", "OWNER", "OWNER_IDENTITY", "INTEGRATION_COORDINATOR"):
        assert f'"{field}"' not in required
    assert "OWNER_IDENTITY must identify" not in workflow
