"""The branch-protection legacy status must mirror the exact governance job outcome."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_parallel_governance_publishes_status_for_the_exact_pull_request_head():
    workflow = (
        ROOT / ".github" / "workflows" / "parallel-governance.yml"
    ).read_text(encoding="utf-8")

    assert "statuses: write" in workflow
    assert "pull_request_target:" in workflow
    assert "\\n  pull_request:\\n" not in workflow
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
