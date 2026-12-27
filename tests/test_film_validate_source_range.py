from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from video_director import config, prober
from video_director import film_document as fd
from video_director import film_source_range_validation as source_range_validation
from video_director.__main__ import main as cli_main


def _wav_bytes(seconds: float, rate: int = 8000) -> bytes:
    samples = int(seconds * rate)
    data = b"\x80" * samples
    header = (
        b"RIFF" + struct.pack("<I", 36 + samples) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate, 1, 8)
        + b"data" + struct.pack("<I", samples)
    )
    return header + data


def _film_html(video_clips: list[tuple[str, str, str]], audio_clips: list[tuple[str, str, str]]) -> str:
    def render(tag: str, clips: list[tuple[str, str, str]]) -> str:
        return "".join(
            f'<{tag} id="{clip_id}" src="{src}" at="{at}"></{tag}>'
            for clip_id, src, at in clips
        )

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=640,height=360"></head>
<body>
<section id="video-main" data-label="Picture">{render("video", video_clips)}</section>
<section id="audio-main" data-label="Audio">{render("audio", audio_clips)}</section>
</body></html>"""


def _write_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_id: str,
    film_html: str,
    files: dict[str, bytes],
) -> tuple[Path, Path, bytes]:
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "storage"))
    project_root = config.project_dir(project_id)
    (project_root / "assets").mkdir(parents=True, exist_ok=True)
    for relative, content in files.items():
        path = project_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    film_path = project_root / fd.FILM_NAME
    film_path.write_bytes(film_html.encode("utf-8"))
    return project_root, film_path, film_path.read_bytes()


def _run_validate(project_id: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["film", "validate", "--project-id", project_id])
    return int(exc_info.value.code), json.loads(capsys.readouterr().out)


def _fake_probe(monkeypatch: pytest.MonkeyPatch, outcomes: dict[str, object]):
    calls: list[str] = []

    def fake_probe(media: str):
        calls.append(media)
        outcome = outcomes.get(Path(media).name)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(source_range_validation.prober, "probe_media", fake_probe)
    return calls


def _probe(duration: float | None) -> prober.ProbeResult:
    return prober.ProbeResult(
        duration=duration,
        width=640,
        height=360,
        fps=30.0,
        has_video_stream=True,
        has_audio_stream=True,
        engine="test",
    )


def test_cli_validate_passes_normal_source_range_with_real_probe(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-ok"
    film_html = _film_html(
        [("clip-a", "assets/a.wav#t=0,1", "0")],
        [("clip-b", "assets/b.wav#t=0,1", "0")],
    )
    project_root, film_path, original_bytes = _write_project(
        tmp_path,
        monkeypatch,
        project_id,
        film_html,
        {"assets/a.wav": _wav_bytes(2.0), "assets/b.wav": _wav_bytes(2.0)},
    )
    history_path = project_root / fd.HISTORY_NAME
    history_bytes = b'{"past": [{"before_rev": "sentinel"}], "future": []}'
    history_path.write_bytes(history_bytes)

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 0
    assert report["ok"] is True
    assert report["issues"] == []
    assert report["assets_checked"] == 2
    assert report["media_probed_count"] == 2
    assert report["revision"] == fd.revision_of(original_bytes.decode("utf-8"))
    assert film_path.read_bytes() == original_bytes
    assert history_path.read_bytes() == history_bytes


def test_cli_validate_reports_src_out_beyond_actual_duration(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-out"
    film_html = _film_html(
        [("clip-video", "assets/a.wav#t=0,3", "0")],
        [("clip-audio", "assets/a.wav#t=0,3", "0")],
    )
    _project_root, film_path, original_bytes = _write_project(
        tmp_path, monkeypatch, project_id, film_html, {"assets/a.wav": b"placeholder"}
    )
    calls = _fake_probe(monkeypatch, {"a.wav": _probe(2.0)})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 1
    assert report["ok"] is False
    assert report["media_probed_count"] == 1
    assert len(calls) == 1
    out_of_bounds = [
        issue for issue in report["issues"]
        if issue["code"] == "SOURCE_RANGE_OUT_OF_BOUNDS"
    ]
    assert [issue["clip"] for issue in out_of_bounds] == ["clip-video", "clip-audio"]
    for issue in out_of_bounds:
        assert issue["source_range"] == [0.0, 3.0]
        assert issue["actual_duration"] == 2.0
        assert "clip-" in issue["message"]
    assert film_path.read_bytes() == original_bytes


def test_cli_validate_reports_src_in_beyond_actual_duration(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-in"
    film_html = _film_html(
        [("clip-a", "assets/a.wav#t=2.01,3", "0")],
        [("clip-b", "assets/b.wav#t=0,1", "0")],
    )
    _write_project(
        tmp_path,
        monkeypatch,
        project_id,
        film_html,
        {"assets/a.wav": b"placeholder", "assets/b.wav": b"placeholder"},
    )
    _fake_probe(monkeypatch, {"a.wav": _probe(2.0), "b.wav": _probe(2.0)})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 1
    out_of_bounds = [
        issue for issue in report["issues"]
        if issue["code"] == "SOURCE_RANGE_OUT_OF_BOUNDS"
    ]
    assert len(out_of_bounds) == 1
    assert out_of_bounds[0]["clip"] == "clip-a"
    assert out_of_bounds[0]["source_range"] == [2.01, 3.0]
    assert out_of_bounds[0]["actual_duration"] == 2.0


def test_cli_validate_probes_same_file_once_for_multiple_clips(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-dedupe"
    film_html = _film_html(
        [
            ("clip-a", "assets/shared.wav#t=0,1", "0"),
            ("clip-b", "assets/shared.wav#t=1,2", "1"),
        ],
        [("clip-c", "assets/shared.wav#t=0,1", "0")],
    )
    _write_project(
        tmp_path, monkeypatch, project_id, film_html, {"assets/shared.wav": b"placeholder"}
    )
    calls = _fake_probe(monkeypatch, {"shared.wav": _probe(3.0)})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 0
    assert report["ok"] is True
    assert report["issues"] == []
    assert report["media_probed_count"] == 1
    assert len(calls) == 1


def test_cli_validate_probes_different_files_separately(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-distinct"
    film_html = _film_html(
        [("clip-a", "assets/a.wav#t=0,1", "0")],
        [("clip-b", "assets/b.wav#t=0,1", "0")],
    )
    _write_project(
        tmp_path,
        monkeypatch,
        project_id,
        film_html,
        {"assets/a.wav": b"placeholder", "assets/b.wav": b"placeholder"},
    )
    calls = _fake_probe(monkeypatch, {"a.wav": _probe(2.0), "b.wav": _probe(2.0)})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 0
    assert report["media_probed_count"] == 2
    assert sorted(Path(call).name for call in calls) == ["a.wav", "b.wav"]


def test_cli_validate_preserves_missing_media_error_semantics(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-missing"
    film_html = _film_html(
        [("clip-missing", "assets/missing.wav#t=0,1", "0")],
        [("clip-present", "assets/present.wav#t=0,1", "0")],
    )
    _write_project(
        tmp_path, monkeypatch, project_id, film_html, {"assets/present.wav": b"placeholder"}
    )
    calls = _fake_probe(monkeypatch, {"present.wav": _probe(2.0)})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 1
    assert report["ok"] is False
    assert report["media_probed_count"] == 1
    assert [Path(call).name for call in calls] == ["present.wav"]
    missing = [
        issue for issue in report["issues"]
        if issue.get("clip") == "clip-missing"
    ]
    assert len(missing) == 1
    assert missing[0]["code"] == "MEDIA_NOT_FOUND"
    assert missing[0]["src"] == "assets/missing.wav#t=0,1"


def test_cli_validate_reports_probe_failure_without_fake_duration(
    tmp_path, monkeypatch, capsys
):
    project_id = "validate-source-range-probe-failed"
    film_html = _film_html(
        [("clip-a", "assets/a.wav#t=0,1", "0")],
        [("clip-b", "assets/a.wav#t=0,1", "0")],
    )
    _write_project(
        tmp_path, monkeypatch, project_id, film_html, {"assets/a.wav": b"placeholder"}
    )
    calls = _fake_probe(monkeypatch, {"a.wav": prober.ProbeError("ffprobe failed")})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 1
    assert report["ok"] is False
    assert report["media_probed_count"] == 1
    assert len(calls) == 1
    assert all(issue["code"] == "MEDIA_PROBE_FAILED" for issue in report["issues"])
    assert [issue["clip"] for issue in report["issues"]] == ["clip-a", "clip-b"]
    for issue in report["issues"]:
        assert issue["source_range"] == [0.0, 1.0]
        assert issue["actual_duration"] is None


@pytest.mark.parametrize("duration", [None, 0.0, -1.0, float("nan")])
def test_cli_validate_never_treats_unknown_duration_as_pass(
    tmp_path, monkeypatch, capsys, duration
):
    project_id = "validate-source-range-unknown"
    film_html = _film_html(
        [("clip-a", "assets/a.wav#t=0,1", "0")],
        [("clip-b", "assets/b.wav#t=0,1", "0")],
    )
    _write_project(
        tmp_path,
        monkeypatch,
        project_id,
        film_html,
        {"assets/a.wav": b"placeholder", "assets/b.wav": b"placeholder"},
    )
    _fake_probe(monkeypatch, {"a.wav": _probe(2.0), "b.wav": _probe(duration)})

    exit_code, report = _run_validate(project_id, capsys)

    assert exit_code == 1
    assert report["ok"] is False
    unknown = [
        issue for issue in report["issues"]
        if issue["code"] == "MEDIA_DURATION_UNKNOWN"
    ]
    assert len(unknown) == 1
    assert unknown[0]["clip"] == "clip-b"
    assert unknown[0]["source_range"] == [0.0, 1.0]
    assert unknown[0]["actual_duration"] is None
