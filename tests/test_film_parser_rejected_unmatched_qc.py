from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import config, film_document as fd
from video_director import film_mcp_server as mcp


FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body>
<section id="video-main" data-label="Picture">
<video id="footage" src="assets/footage.mp4#t=0,5" at="0"></video>
</section>
<section id="audio-main" data-label="Narration">
<audio id="narration" src="assets/narration.mp3#t=0,5" at="0"></audio>
</section>
</body></html>"""


def _payload(result: dict) -> dict:
    assert result["content"], result
    return json.loads(result["content"][0]["text"])


def _create_project(tmp_path, monkeypatch, project_id: str, malformed_html: str):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_root = config.project_dir(project_id)
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    (assets / "footage.mp4").write_bytes(b"test-placeholder")
    (assets / "narration.mp3").write_bytes(b"test-placeholder")
    film_path = project_root / fd.FILM_NAME
    raw = malformed_html.encode("utf-8")
    film_path.write_bytes(raw)
    return project_root, film_path, raw


def test_mcp_validate_reports_parser_rejected_unmatched_as_sanitized_qc_blocker(
    tmp_path, monkeypatch
):
    malformed_slot = (
        '<unmatched id="slot-malformed-01" at="not-a-time" at="9" '
        'data-unmatched-duration="not-a-duration" '
        'data-unmatched-requirement="A close-up of a brass key" '
        'data-unmatched-requirement="DO_NOT_LEAK_DUPLICATE_VALUE" '
        'data-unmatched-reason="NO_CANDIDATE" '
        'src="https://private.invalid/DO_NOT_LEAK_SOURCE.mp4" '
        'data-asset-id="DO_NOT_LEAK_ASSET_ID" '
        'private-field="DO_NOT_LEAK_UNKNOWN_VALUE"></unmatched>'
    )
    malformed_html = FILM.replace("</section>", malformed_slot + "</section>", 1)
    project_id = "parser-rejected-unmatched-qc"
    project_root, film_path, original_bytes = _create_project(
        tmp_path, monkeypatch, project_id, malformed_html
    )

    # Normal document APIs must remain strict.
    with pytest.raises(fd.FilmError) as parse_error:
        fd.parse_film(malformed_html)
    assert parse_error.value.code in {"INVALID_FILM", "INVALID_NUMBER"}
    with pytest.raises(fd.FilmError) as read_error:
        fd.read_project_film(project_id)
    assert read_error.value.code in {"INVALID_FILM", "INVALID_NUMBER"}

    result = mcp.call_tool("film.validate", {"project_id": project_id})
    report = _payload(result)
    cli_env = os.environ.copy()
    cli_env["PYTHONIOENCODING"] = "utf-8"
    cli_env["PYTHONUTF8"] = "1"
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "video_director",
            "film",
            "validate",
            "--project-id",
            project_id,
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=cli_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert cli.returncode == 1
    cli_report = json.loads(cli.stdout)
    for field in (
        "ok", "project_id", "revision", "stage", "track_count",
        "clip_count", "duration", "assets_checked",
        "source_snapshot_checked", "issues",
    ):
        assert cli_report[field] == report[field]

    assert result["isError"] is True
    assert report["ok"] is False
    assert report["project_id"] == project_id
    assert report["revision"] == fd.revision_of(malformed_html)
    assert report["assets_checked"] == 2
    assert report["source_snapshot_checked"] is None

    unmatched = [
        issue for issue in report["issues"]
        if issue.get("code") in {"UNMATCHED_SLOT_PRESENT", "UNMATCHED_SLOT_INVALID"}
    ]
    assert len(unmatched) == 1
    issue = unmatched[0]
    assert issue["code"] == "UNMATCHED_SLOT_INVALID"
    assert issue["severity"] == "ERROR"
    assert issue["blocking"] is True
    assert issue["clip_id"] == "slot-malformed-01"
    assert issue["track_id"] == "video-main"
    assert issue["at"] is None
    assert issue["duration"] is None
    assert issue["requirement"] == "A close-up of a brass key"
    assert issue["reason"] == "NO_CANDIDATE"
    assert {
        "attrs.at",
        "attrs.at:duplicate",
        "attrs.data-unmatched-duration",
        "attrs.data-unmatched-requirement:duplicate",
        "attrs.src:forbidden",
        "attrs.data-asset-id:forbidden",
        "attrs.private-field:unknown",
    }.issubset(set(issue["invalid_fields"]))

    serialized_report = json.dumps(report, ensure_ascii=False)
    for secret in (
        "private.invalid",
        "DO_NOT_LEAK_SOURCE",
        "DO_NOT_LEAK_ASSET_ID",
        "DO_NOT_LEAK_UNKNOWN_VALUE",
        "DO_NOT_LEAK_DUPLICATE_VALUE",
        str(project_root),
    ):
        assert secret not in serialized_report
    assert not any(
        item.get("code") in {"MISSING_ASSET", "INVALID_MEDIA_PATH"}
        and item.get("clip") == "slot-malformed-01"
        for item in report["issues"]
    )
    assert film_path.read_bytes() == original_bytes


def test_validation_adapter_does_not_tolerate_unrelated_parser_errors(
    tmp_path, monkeypatch
):
    malformed_video = FILM.replace(
        'id="footage" src="assets/footage.mp4#t=0,5"',
        'id="footage" src="assets/footage.mp4#t=0,5" private-field="DO_NOT_LEAK"',
        1,
    )
    project_id = "parser-unrelated-error-remains-strict"
    _project_root, film_path, original_bytes = _create_project(
        tmp_path, monkeypatch, project_id, malformed_video
    )

    with pytest.raises(fd.FilmError) as validation_error:
        fd.read_project_film_for_validation(project_id)
    assert validation_error.value.code == "INVALID_FILM"

    result = mcp.call_tool("film.validate", {"project_id": project_id})
    assert result["isError"] is True
    message = result["content"][0]["text"]
    assert "INVALID_FILM" in message or "film.html" in message
    assert "UNMATCHED_SLOT_INVALID" not in message
    assert "DO_NOT_LEAK" not in message
    assert film_path.read_bytes() == original_bytes


def test_mcp_validate_reports_missing_unmatched_id_as_sanitized_blocker(tmp_path, monkeypatch):
    malformed_slot = (
        '<unmatched at="6" data-unmatched-duration="1" '
        'data-unmatched-requirement="A deliberate source-less shot" '
        'data-unmatched-reason="NO_CANDIDATE"></unmatched>'
    )
    malformed_html = FILM.replace("</section>", malformed_slot + "</section>", 1)
    project_id = "parser-rejected-missing-unmatched-id"
    _project_root, film_path, original_bytes = _create_project(
        tmp_path, monkeypatch, project_id, malformed_html
    )

    with pytest.raises(fd.FilmError):
        fd.read_project_film(project_id)

    result = mcp.call_tool("film.validate", {"project_id": project_id})
    report = _payload(result)
    assert result["isError"] is True
    assert report["ok"] is False
    invalid_slots = [
        issue for issue in report["issues"]
        if issue.get("code") == "UNMATCHED_SLOT_INVALID"
    ]
    assert len(invalid_slots) == 1
    assert invalid_slots[0]["clip_id"].startswith("unmatched-invalid-")
    assert "clip.id" in invalid_slots[0]["invalid_fields"]
    assert film_path.read_bytes() == original_bytes
