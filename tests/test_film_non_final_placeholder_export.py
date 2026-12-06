from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path

import pytest


REVISION = "c" * 64
PID = 987654321


def _transaction_paths(tmp_path: Path, monkeypatch):
    from video_director import film_render

    project_root = tmp_path / "project-placeholder-transaction"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir = render_dir / f".film-render-{REVISION}-{PID}-1.work"
    workdir.mkdir()
    monkeypatch.setattr(film_render.config, "project_dir", lambda _project_id: project_root)
    monkeypatch.setattr(film_render.fd, "project_lock", lambda _project_id: nullcontext())
    monkeypatch.setattr(film_render.fd, "read_project_film", lambda _project_id: {"rev": REVISION})
    return film_render, project_root, render_dir, qc_dir, workdir


def test_non_final_publication_uses_separate_namespace_and_preserves_final_bytes(
    tmp_path, monkeypatch
):
    film_render, _root, render_dir, qc_dir, workdir = _transaction_paths(tmp_path, monkeypatch)
    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_report = qc_dir / f"film-final-{REVISION}.json"
    final_output.write_bytes(b"formal-final-mp4")
    final_report.write_bytes(b'{"status":"PASS","delivery_status":"FINAL"}')

    output = render_dir / f"film-non-final-{REVISION}.mp4"
    output_temp = workdir / "non-final.mp4"
    output_temp.write_bytes(b"non-final-preview")
    report = {
        "source_revision": REVISION,
        "status": "NON_FINAL",
        "artifact_kind": "non-final",
        "delivery_status": "NON_FINAL",
        "finalizable": False,
        "unmatched_slot_ids": ["slot-1"],
        "unmatched_diagnostics": [{"code": "UNMATCHED_SLOT_PRESENT", "clip_id": "slot-1"}],
    }

    published_report, current = film_render._publish_render_artifacts(
        "placeholder-project",
        REVISION,
        output_temp,
        output,
        report,
        workdir,
        artifact_kind="non-final",
    )

    assert current["rev"] == REVISION
    assert output.read_bytes() == b"non-final-preview"
    assert published_report == qc_dir / f"film-non-final-{REVISION}.json"
    stored = json.loads(published_report.read_text(encoding="utf-8"))
    assert stored["status"] == "NON_FINAL"
    assert stored["artifact_kind"] == "non-final"
    assert stored["delivery_status"] == "NON_FINAL"
    assert stored["finalizable"] is False
    assert stored["unmatched_slot_ids"] == ["slot-1"]
    assert final_output.read_bytes() == b"formal-final-mp4"
    assert final_report.read_bytes() == b'{"status":"PASS","delivery_status":"FINAL"}'
    assert not (workdir / "publish-transaction.json").exists()


def test_non_final_publication_rejects_revision_conflict_without_touching_final(
    tmp_path, monkeypatch
):
    from video_director import film_render

    film_render, _root, render_dir, qc_dir, workdir = _transaction_paths(tmp_path, monkeypatch)
    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_report = qc_dir / f"film-final-{REVISION}.json"
    final_output.write_bytes(b"immutable-final-output")
    final_report.write_bytes(b"immutable-final-report")
    output = render_dir / f"film-non-final-{REVISION}.mp4"
    output_temp = workdir / "non-final.mp4"
    output_temp.write_bytes(b"stale-preview")

    class ResourceSnapshot:
        def validate_sources(self):
            return None

    monkeypatch.setattr(
        film_render.fd,
        "read_project_film",
        lambda _project_id: {"rev": "d" * 64},
    )
    from video_director.film_render import FilmRenderError
    with pytest.raises(FilmRenderError) as rejected:
        film_render._publish_render_artifacts(
            "placeholder-project",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "NON_FINAL"},
            workdir,
            ResourceSnapshot(),
            artifact_kind="non-final",
        )

    assert rejected.value.code == "REVISION_CONFLICT"
    assert not output.exists()
    assert not (qc_dir / f"film-non-final-{REVISION}.json").exists()
    assert final_output.read_bytes() == b"immutable-final-output"
    assert final_report.read_bytes() == b"immutable-final-report"
    assert not list(qc_dir.glob(".film-non-final-*.tmp"))


@pytest.mark.parametrize(
    ("phase", "current_output", "current_report", "expected_output", "expected_report"),
    [
        ("prepared", b"old-non-final-mp4", b"old-non-final-qc", b"old-non-final-mp4", b"old-non-final-qc"),
        ("prepared", b"new-non-final-mp4", b"old-non-final-qc", b"old-non-final-mp4", b"old-non-final-qc"),
        ("prepared", b"new-non-final-mp4", b"new-non-final-qc", b"old-non-final-mp4", b"old-non-final-qc"),
        ("committed", b"new-non-final-mp4", b"new-non-final-qc", b"new-non-final-mp4", b"new-non-final-qc"),
    ],
)

def test_non_final_recovery_rolls_back_only_non_final_namespace(
    tmp_path, phase, current_output, current_report, expected_output, expected_report
):
    from video_director import film_render

    project_root = tmp_path / "recovery-project"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-{PID}-2.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()

    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_report = qc_dir / f"film-final-{REVISION}.json"
    final_output.write_bytes(b"final-mp4-original")
    final_report.write_bytes(b"final-qc-original")

    non_final_output = render_dir / f"film-non-final-{REVISION}.mp4"
    non_final_report = qc_dir / f"film-non-final-{REVISION}.json"
    non_final_output.write_bytes(current_output)
    non_final_report.write_bytes(current_report)
    output_backup = workdir / "previous-output.mp4"
    report_backup = workdir / "previous-qc.json"
    output_backup.write_bytes(b"old-non-final-mp4")
    report_backup.write_bytes(b"old-non-final-qc")

    qc_temp_name = f".film-non-final-{REVISION}.json.{PID}.2.tmp"
    (qc_dir / qc_temp_name).write_bytes(b"staged-qc")
    journal = {
        "schema_version": 3,
        "revision": REVISION,
        "phase": phase,
        "had_output": True,
        "had_report": True,
        "output_backup": film_render._file_metadata(output_backup),
        "report_backup": film_render._file_metadata(report_backup),
        "qc_temp_name": qc_temp_name,
        "artifact_kind": "non-final",
        "output_name": non_final_output.name,
        "report_name": non_final_report.name,
    }
    film_render._write_publish_journal(workdir, journal)

    film_render._recover_render_publication(project_root, workdir, REVISION, PID)

    assert non_final_output.read_bytes() == expected_output
    assert non_final_report.read_bytes() == expected_report
    assert not (qc_dir / qc_temp_name).exists()
    assert final_output.read_bytes() == b"final-mp4-original"
    assert final_report.read_bytes() == b"final-qc-original"


def test_startup_cleanup_recovers_orphaned_non_final_transaction_only(tmp_path):
    from video_director import film_render

    storage_root = tmp_path / "composer"
    project_root = storage_root / "cleanup-non-final"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-{PID}-5.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    (workdir / "owner.json").write_text(
        json.dumps({"schema_version": 1, "pid": PID, "identity": "test-dead-owner"}),
        encoding="utf-8",
    )

    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_report = qc_dir / f"film-final-{REVISION}.json"
    final_output.write_bytes(b"final-is-immutable")
    final_report.write_bytes(b"final-qc-is-immutable")

    non_final_output = render_dir / f"film-non-final-{REVISION}.mp4"
    non_final_report = qc_dir / f"film-non-final-{REVISION}.json"
    non_final_output.write_bytes(b"interrupted-new-preview")
    non_final_report.write_bytes(b"interrupted-new-qc")
    output_backup = workdir / "previous-output.mp4"
    report_backup = workdir / "previous-qc.json"
    output_backup.write_bytes(b"restored-non-final-preview")
    report_backup.write_bytes(b"restored-non-final-qc")
    qc_temp_name = f".film-non-final-{REVISION}.json.{PID}.5.tmp"
    (qc_dir / qc_temp_name).write_bytes(b"staged-qc")
    film_render._write_publish_journal(
        workdir,
        {
            "schema_version": 3,
            "revision": REVISION,
            "phase": "prepared",
            "had_output": True,
            "had_report": True,
            "output_backup": film_render._file_metadata(output_backup),
            "report_backup": film_render._file_metadata(report_backup),
            "qc_temp_name": qc_temp_name,
            "artifact_kind": "non-final",
            "output_name": non_final_output.name,
            "report_name": non_final_report.name,
        },
    )

    summary = film_render.cleanup_orphaned_render_artifacts(storage_root)

    assert summary["transactions_recovered"] == 1
    assert summary["workdirs_removed"] == 1
    assert summary["errors"] == []
    assert non_final_output.read_bytes() == b"restored-non-final-preview"
    assert non_final_report.read_bytes() == b"restored-non-final-qc"
    assert not (qc_dir / qc_temp_name).exists()
    assert not workdir.exists()
    assert final_output.read_bytes() == b"final-is-immutable"
    assert final_report.read_bytes() == b"final-qc-is-immutable"


def test_non_final_recovery_rejects_symlinked_output_target_without_touching_final(tmp_path):
    from video_director import film_render

    project_root = tmp_path / "symlink-output-project"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-{PID}-6.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_output.write_bytes(b"final-symlink-guard")
    outside = tmp_path / "outside-target.mp4"
    outside.write_bytes(b"outside-target")
    output = render_dir / f"film-non-final-{REVISION}.mp4"
    try:
        output.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Windows symlink creation is not available in this environment")
    qc_temp_name = f".film-non-final-{REVISION}.json.{PID}.6.tmp"
    film_render._write_publish_journal(
        workdir,
        {
            "schema_version": 3,
            "revision": REVISION,
            "phase": "prepared",
            "had_output": False,
            "had_report": False,
            "qc_temp_name": qc_temp_name,
            "artifact_kind": "non-final",
            "output_name": output.name,
            "report_name": f"film-non-final-{REVISION}.json",
        },
    )

    with pytest.raises(RuntimeError, match="artifact target is a symlink"):
        film_render._recover_render_publication(project_root, workdir, REVISION, PID)
    assert final_output.read_bytes() == b"final-symlink-guard"
    assert outside.read_bytes() == b"outside-target"


@pytest.mark.parametrize(
    "artifact_kind,output_name,report_name",
    [
        ("unknown", f"film-final-{REVISION}.mp4", f"film-final-{REVISION}.json"),
        ("non-final", f"../film-final-{REVISION}.mp4", f"film-non-final-{REVISION}.json"),
        ("non-final", f"film-non-final-{REVISION}.mp4", f"../film-final-{REVISION}.json"),
    ],
)
def test_non_final_recovery_rejects_unknown_kind_and_tampered_names_without_touching_final(
    tmp_path, artifact_kind, output_name, report_name
):
    from video_director import film_render

    project_root = tmp_path / "tampered-journal-project"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-{PID}-3.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_report = qc_dir / f"film-final-{REVISION}.json"
    final_output.write_bytes(b"immutable-final-mp4")
    final_report.write_bytes(b"immutable-final-qc")
    payload = {
        "schema_version": 3,
        "revision": REVISION,
        "phase": "prepared",
        "had_output": False,
        "had_report": False,
        "qc_temp_name": f".film-non-final-{REVISION}.json.{PID}.3.tmp",
        "artifact_kind": artifact_kind,
        "output_name": output_name,
        "report_name": report_name,
    }
    film_render._write_publish_journal(workdir, payload)

    with pytest.raises(RuntimeError, match="artifact kind or names are invalid"):
        film_render._recover_render_publication(project_root, workdir, REVISION, PID)

    assert final_output.read_bytes() == b"immutable-final-mp4"
    assert final_report.read_bytes() == b"immutable-final-qc"


def test_non_final_qc_temporary_path_traversal_is_rejected(tmp_path):
    from video_director import film_render

    project_root = tmp_path / "tampered-qc-temp-project"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-{PID}-4.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    final_output = render_dir / f"film-final-{REVISION}.mp4"
    final_output.write_bytes(b"final-stays")
    payload = {
        "schema_version": 3,
        "revision": REVISION,
        "phase": "prepared",
        "had_output": False,
        "had_report": False,
        "qc_temp_name": "../film-final-escape.json",
        "artifact_kind": "non-final",
        "output_name": f"film-non-final-{REVISION}.mp4",
        "report_name": f"film-non-final-{REVISION}.json",
    }
    film_render._write_publish_journal(workdir, payload)

    with pytest.raises(RuntimeError, match="QC temporary path is invalid"):
        film_render._recover_render_publication(project_root, workdir, REVISION, PID)
    assert final_output.read_bytes() == b"final-stays"


def test_real_renderer_emits_non_final_unmatched_preview_without_final_artifacts(
    tmp_path, monkeypatch
):
    from video_director import config, film_document as fd, prober, renderer
    from video_director.film_render import render_project_film

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    # Resolve the repository-bundled Windows tools when present; hosted Linux
    # uses its provisioned system FFmpeg. Keep all PATH changes scoped to pytest.
    if os.name == "nt":
        for ancestor in Path(__file__).resolve().parents:
            bundled_media_bin = ancestor / "release" / "bin"
            if (bundled_media_bin / "ffmpeg.exe").is_file():
                monkeypatch.setenv(
                    "PATH",
                    str(bundled_media_bin) + os.pathsep + os.environ.get("PATH", ""),
                )
                break
    ffmpeg_value = renderer._ffmpeg()
    ffmpeg_path = Path(ffmpeg_value)
    if not ffmpeg_path.is_file():
        import shutil
        resolved = shutil.which(str(ffmpeg_value))
        assert resolved is not None, "production FFmpeg resolver did not resolve an executable"
        ffmpeg_path = Path(resolved)
    assert ffmpeg_path.is_file()
    ffprobe = prober._resolve_ffprobe()
    assert ffprobe is not None, "production ffprobe resolver did not resolve an executable"
    ffprobe_path = Path(ffprobe)
    assert ffprobe_path.is_file()
    media_bin_dirs = list(dict.fromkeys([str(ffmpeg_path.parent), str(ffprobe_path.parent)]))
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(media_bin_dirs + [os.environ.get("PATH", "")]),
    )
    project_id = "non-final-placeholder-render"
    project_root = config.project_dir(project_id)
    project_root.mkdir(parents=True, exist_ok=True)
    document = fd.parse_film(
        """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=320,height=180"></head><body>
<section id="video-main" data-label="Picture"></section>
</body></html>"""
    )
    document["stage"]["width"] = 320
    document["stage"]["height"] = 180
    document["tracks"][0]["clips"].append(
        fd.create_unmatched_slot(
            "A close-up of the brass key",
            1.0,
            at=0,
            reason="NO_CANDIDATE",
            clip_id="slot-non-final-1",
        )
    )
    film_path = project_root / fd.FILM_NAME
    film_bytes = fd.serialize_film(document).encode("utf-8")
    film_path.write_bytes(film_bytes)
    state = fd.read_project_film(project_id)

    result = render_project_film(
        project_id,
        expected_revision=state["rev"],
        fps=2,
        unmatched_export_mode="placeholder",
    )

    output = project_root / "render" / f"film-non-final-{state['rev']}.mp4"
    report_path = project_root / "qc" / f"film-non-final-{state['rev']}.json"
    assert result["delivery_status"] == "NON_FINAL"
    assert result["finalizable"] is False
    assert result["qc_status"] == "NON_FINAL"
    assert result["unmatched_slot_ids"] == ["slot-non-final-1"]
    assert Path(result["mp4_path"]) == output
    assert Path(result["qc_report_path"]) == report_path
    assert output.is_file() and output.stat().st_size > 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "NON_FINAL"
    assert report["artifact_kind"] == "non-final"
    assert report["delivery_status"] == "NON_FINAL"
    assert report["finalizable"] is False
    assert report["unmatched_slot_ids"] == ["slot-non-final-1"]
    assert not (project_root / "render" / f"film-final-{state['rev']}.mp4").exists()
    assert not (project_root / "qc" / f"film-final-{state['rev']}.json").exists()
    assert film_path.read_bytes() == film_bytes


def test_studio_requires_a_second_explicit_action_and_labels_non_final_result():
    source = (Path(__file__).resolve().parents[1] / "webui" / "static" / "js" / "film-studio.js").read_text(encoding="utf-8")
    start = source.index("window.filmStudioRender=async function(){")
    end = source.index("function findProposalClip(", start)
    render_flow = source[start:end]
    assert "window.confirm(" in render_flow
    assert "renderRequest.unmatched_export_mode='placeholder'" in render_flow
    assert "delivery_status==='NON_FINAL'" in render_flow
    assert "NON_FINAL" in render_flow
