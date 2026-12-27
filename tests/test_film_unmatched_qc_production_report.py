from __future__ import annotations

import json
import struct

from video_director import config
from video_director import film_document as fd
from video_director import film_mcp_server as mcp


def _wav_bytes(seconds: float = 6.0, rate: int = 8000) -> bytes:
    samples = int(seconds * rate)
    data = b"\x80" * samples
    header = (
        b"RIFF" + struct.pack("<I", 36 + samples) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate, 1, 8)
        + b"data" + struct.pack("<I", samples)
    )
    return header + data


FILM = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body>
<section id="video-main" data-label="Picture">
<video id="footage" src="assets/footage.wav#t=0,5" at="0"></video>
</section>
<section id="audio-main" data-label="Narration">
<audio id="narration" src="assets/narration.wav#t=0,5" at="0"></audio>
</section>
</body></html>"""


def _payload(result: dict) -> dict:
    assert result["content"], result
    return json.loads(result["content"][0]["text"])


def _create_project(tmp_path, monkeypatch, project_id: str, *, with_unmatched: bool):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_root = config.project_dir(project_id)
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    (assets / "footage.wav").write_bytes(_wav_bytes())
    (assets / "narration.wav").write_bytes(_wav_bytes())

    document = fd.parse_film(FILM)
    if with_unmatched:
        tracks = {track["id"]: track for track in document["tracks"]}
        valid = fd.create_unmatched_slot(
            "A person opens the old wooden door",
            2.5,
            at=5.0,
            reason="NO_CANDIDATE",
            clip_id="slot-valid-01",
        )
        invalid = fd.create_unmatched_slot(
            "A close-up of a brass key",
            1.5,
            at=5.0,
            reason="NO_CANDIDATE",
            clip_id="slot-invalid-01",
        )
        # A zero explicit duration is parser-accepted but QC-invalid. More
        # malformed structures (for example src/data-asset-id on this tag)
        # are rejected by the strict FilmDocument parser before QC runs.
        invalid["attrs"]["data-unmatched-duration"] = "0"
        tracks["video-main"]["clips"].append(valid)
        tracks["audio-main"]["clips"].append(invalid)

    film_path = project_root / fd.FILM_NAME
    film_path.write_bytes(fd.serialize_film(document).encode("utf-8"))
    return project_root, film_path, film_path.read_bytes()


def test_mcp_film_validate_reports_valid_and_invalid_unmatched_as_blockers(
    tmp_path, monkeypatch
):
    project_id = "production-qc-unmatched-report"
    project_root, film_path, original_bytes = _create_project(
        tmp_path, monkeypatch, project_id, with_unmatched=True
    )

    result = mcp.call_tool("film.validate", {"project_id": project_id})
    report = _payload(result)

    assert result["isError"] is True
    assert report["ok"] is False
    assert report["project_id"] == project_id
    assert report["assets_checked"] == 2
    assert report["source_snapshot_checked"] is None

    unmatched = [
        issue for issue in report["issues"]
        if issue.get("code") in {"UNMATCHED_SLOT_PRESENT", "UNMATCHED_SLOT_INVALID"}
    ]
    assert [issue["code"] for issue in unmatched] == [
        "UNMATCHED_SLOT_PRESENT",
        "UNMATCHED_SLOT_INVALID",
    ]
    assert unmatched[0] == {
        "code": "UNMATCHED_SLOT_PRESENT",
        "severity": "BLOCKING",
        "clip_id": "slot-valid-01",
        "track_id": "video-main",
        "at": 5.0,
        "duration": 2.5,
        "requirement": "A person opens the old wooden door",
        "reason": "NO_CANDIDATE",
        "track_index": 0,
        "clip_index": 1,
        "blocking": True,
    }
    assert unmatched[1]["severity"] == "ERROR"
    assert unmatched[1]["blocking"] is True
    assert unmatched[1]["clip_id"] == "slot-invalid-01"
    assert unmatched[1]["track_id"] == "audio-main"
    assert unmatched[1]["at"] == 5.0
    assert unmatched[1]["duration"] == 0.0
    assert unmatched[1]["invalid_fields"] == ["attrs.data-unmatched-duration"]

    # UNMATCHED has no media source. It must not be mislabeled as MISSING_ASSET
    # or INVALID_MEDIA_PATH, and private source values must not enter the report.
    assert not any(
        issue.get("clip") in {"slot-valid-01", "slot-invalid-01"}
        and issue.get("code") in {"MISSING_ASSET", "INVALID_MEDIA_PATH"}
        for issue in report["issues"]
    )
    encoded_report = json.dumps(report, ensure_ascii=False)
    assert str(project_root) not in encoded_report
    assert film_path.read_bytes() == original_bytes


def test_mcp_film_validate_preserves_normal_media_checks_without_unmatched(
    tmp_path, monkeypatch
):
    project_id = "production-qc-normal-media"
    _project_root, film_path, original_bytes = _create_project(
        tmp_path, monkeypatch, project_id, with_unmatched=False
    )

    result = mcp.call_tool("film.validate", {"project_id": project_id})
    report = _payload(result)

    assert result["isError"] is False
    assert report["ok"] is True
    assert report["assets_checked"] == 2
    assert report["issues"] == []
    assert film_path.read_bytes() == original_bytes
