from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path

import pytest


REVISION = "b" * 64


def _publication_layout(tmp_path: Path, monkeypatch, *, had_previous: bool):
    from video_director import film_render

    project_root = tmp_path / "project-transaction"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-987654321-1.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()

    output = render_dir / f"film-final-{REVISION}.mp4"
    report_path = qc_dir / f"film-final-{REVISION}.json"
    output_temp = workdir / "final.mp4"
    output_temp.write_bytes(b"new-mp4")
    if had_previous:
        output.write_bytes(b"old-mp4")
        report_path.write_bytes(b'{"status":"OLD"}')

    monkeypatch.setattr(film_render.config, "project_dir", lambda _project_id: project_root)
    monkeypatch.setattr(film_render.fd, "project_lock", lambda _project_id: nullcontext())
    monkeypatch.setattr(
        film_render.fd,
        "read_project_film",
        lambda _project_id: {"rev": REVISION},
    )
    return film_render, project_root, workdir, output_temp, output, report_path


@pytest.mark.parametrize("had_previous", [False, True])
def test_qc_replace_failure_rolls_back_already_published_mp4(
    tmp_path, monkeypatch, had_previous,
):
    film_render, _root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=had_previous
    )
    real_replace = film_render._atomic_replace

    def fail_qc_replace(source, destination):
        if Path(destination) == report_path:
            raise OSError("injected QC publication failure")
        return real_replace(source, destination)

    monkeypatch.setattr(film_render, "_atomic_replace", fail_qc_replace)

    with pytest.raises(OSError, match="injected QC publication failure"):
        film_render._publish_render_artifacts(
            "project-transaction",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "PASS"},
            workdir,
        )

    if had_previous:
        assert output.read_bytes() == b"old-mp4"
        assert report_path.read_bytes() == b'{"status":"OLD"}'
    else:
        assert not output.exists()
        assert not report_path.exists()
    assert not (workdir / "publish-transaction.json").exists()
    assert not (workdir / "previous-output.mp4").exists()
    assert not (workdir / "previous-qc.json").exists()


@pytest.mark.parametrize("had_previous", [False, True])
def test_commit_journal_failure_rolls_back_both_published_artifacts(
    tmp_path, monkeypatch, had_previous,
):
    film_render, _root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=had_previous
    )
    real_replace = film_render._atomic_replace
    journal = workdir / "publish-transaction.json"
    journal_replacements = 0

    def fail_commit_journal(source, destination):
        nonlocal journal_replacements
        if Path(destination) == journal:
            journal_replacements += 1
            if journal_replacements == 2:
                raise OSError("injected committed-journal failure")
        return real_replace(source, destination)

    monkeypatch.setattr(film_render, "_atomic_replace", fail_commit_journal)

    with pytest.raises(OSError, match="injected committed-journal failure"):
        film_render._publish_render_artifacts(
            "project-transaction",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "PASS"},
            workdir,
        )

    assert journal_replacements == 2
    if had_previous:
        assert output.read_bytes() == b"old-mp4"
        assert report_path.read_bytes() == b'{"status":"OLD"}'
    else:
        assert not output.exists()
        assert not report_path.exists()
    assert not journal.exists()
    assert not (workdir / "previous-output.mp4").exists()
    assert not (workdir / "previous-qc.json").exists()


def test_mp4_replace_failure_leaves_previous_artifacts_untouched(tmp_path, monkeypatch):
    film_render, _root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=True
    )
    real_replace = film_render._atomic_replace

    def fail_mp4_replace(source, destination):
        if Path(destination) == output:
            raise OSError("injected MP4 publication failure")
        return real_replace(source, destination)

    monkeypatch.setattr(film_render, "_atomic_replace", fail_mp4_replace)

    with pytest.raises(OSError, match="injected MP4 publication failure"):
        film_render._publish_render_artifacts(
            "project-transaction",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "PASS"},
            workdir,
        )

    assert output.read_bytes() == b"old-mp4"
    assert report_path.read_bytes() == b'{"status":"OLD"}'
    assert not (workdir / "publish-transaction.json").exists()
    assert not (workdir / "previous-output.mp4").exists()
    assert not (workdir / "previous-qc.json").exists()


def test_failed_rollback_retains_journal_and_backups_for_startup_recovery(
    tmp_path, monkeypatch,
):
    import os

    film_render, project_root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=True
    )
    real_replace = film_render._atomic_replace
    output_replace_count = 0

    def fail_publication_and_rollback(source, destination):
        nonlocal output_replace_count
        destination = Path(destination)
        if destination == report_path:
            raise OSError("injected QC publication failure")
        if destination == output:
            output_replace_count += 1
            if output_replace_count == 2:
                raise OSError("injected rollback replacement failure")
        return real_replace(source, destination)

    monkeypatch.setattr(film_render, "_atomic_replace", fail_publication_and_rollback)

    with pytest.raises(RuntimeError, match="rollback was deferred"):
        film_render._publish_render_artifacts(
            "project-transaction",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "PASS"},
            workdir,
        )

    journal = workdir / "publish-transaction.json"
    assert journal.is_file()
    assert (workdir / "previous-output.mp4").read_bytes() == b"old-mp4"
    assert (workdir / "previous-qc.json").read_bytes() == b'{"status":"OLD"}'
    assert output.read_bytes() == b"new-mp4"
    assert report_path.read_bytes() == b'{"status":"OLD"}'

    monkeypatch.setattr(film_render, "_atomic_replace", real_replace)
    film_render._recover_render_publication(
        project_root, workdir, REVISION, os.getpid()
    )
    # A crash after one successful recovery pass must be safe to replay.
    film_render._recover_render_publication(
        project_root, workdir, REVISION, os.getpid()
    )

    assert output.read_bytes() == b"old-mp4"
    assert report_path.read_bytes() == b'{"status":"OLD"}'


@pytest.mark.parametrize(
    ("had_output", "had_report"),
    [(True, False), (False, True)],
)
def test_commit_failure_restores_mixed_prior_artifact_state(
    tmp_path, monkeypatch, had_output, had_report,
):
    film_render, _root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=False
    )
    if had_output:
        output.write_bytes(b"old-mp4")
    if had_report:
        report_path.write_bytes(b'{"status":"OLD"}')

    real_replace = film_render._atomic_replace
    journal = workdir / "publish-transaction.json"
    journal_replacements = 0

    def fail_commit_journal(source, destination):
        nonlocal journal_replacements
        if Path(destination) == journal:
            journal_replacements += 1
            if journal_replacements == 2:
                raise OSError("injected committed-journal failure")
        return real_replace(source, destination)

    monkeypatch.setattr(film_render, "_atomic_replace", fail_commit_journal)

    with pytest.raises(OSError, match="injected committed-journal failure"):
        film_render._publish_render_artifacts(
            "project-transaction",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "PASS"},
            workdir,
        )

    if had_output:
        assert output.read_bytes() == b"old-mp4"
    else:
        assert not output.exists()
    if had_report:
        assert report_path.read_bytes() == b'{"status":"OLD"}'
    else:
        assert not report_path.exists()
    assert not journal.exists()


def test_publication_flushes_backups_before_prepared_journal_and_syncs_renames(
    tmp_path, monkeypatch,
):
    film_render, project_root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=True
    )
    events = []
    real_replace = film_render._atomic_replace
    real_fsync_file = film_render._fsync_file
    real_fsync_directory = film_render._fsync_directory

    def track_file(path):
        events.append(("file", Path(path).name))
        return real_fsync_file(path)

    def track_directory(path):
        events.append(("directory", Path(path)))
        return real_fsync_directory(path)

    def track_replace(source, destination):
        events.append(("replace", Path(destination)))
        return real_replace(source, destination)

    monkeypatch.setattr(film_render, "_fsync_file", track_file)
    monkeypatch.setattr(film_render, "_fsync_directory", track_directory)
    monkeypatch.setattr(film_render, "_atomic_replace", track_replace)

    film_render._publish_render_artifacts(
        "project-transaction",
        REVISION,
        output_temp,
        output,
        {"source_revision": REVISION, "status": "PASS"},
        workdir,
    )

    prepared_journal = next(
        index for index, event in enumerate(events)
        if event == ("replace", workdir / "publish-transaction.json")
    )
    assert events.index(("file", "previous-output.mp4.tmp")) < prepared_journal
    assert events.index(("file", "previous-qc.json.tmp")) < prepared_journal
    assert events.index(("directory", workdir)) < prepared_journal
    for backup_name in ("previous-output.mp4", "previous-qc.json"):
        backup_replace = events.index(("replace", workdir / backup_name))
        assert events.index(("file", backup_name + ".tmp")) < backup_replace < prepared_journal

    output_replace = events.index(("replace", output))
    assert events[output_replace + 1:output_replace + 3] == [
        ("directory", workdir), ("directory", output.parent)
    ]
    report_replace = events.index(("replace", report_path))
    assert events[report_replace + 1:report_replace + 3] == [
        ("directory", report_path.parent), ("directory", report_path.parent)
    ]


def test_directory_fsync_failure_after_mp4_replace_still_rolls_back(
    tmp_path, monkeypatch,
):
    film_render, _root, workdir, output_temp, output, report_path = _publication_layout(
        tmp_path, monkeypatch, had_previous=True
    )
    real_fsync_directory = film_render._fsync_directory
    failed = False

    def fail_once_after_mp4_replace(path):
        nonlocal failed
        if Path(path) == output.parent and not failed:
            failed = True
            raise OSError("injected render directory fsync failure")
        return real_fsync_directory(path)

    monkeypatch.setattr(film_render, "_fsync_directory", fail_once_after_mp4_replace)

    with pytest.raises(OSError, match="injected render directory fsync failure"):
        film_render._publish_render_artifacts(
            "project-transaction",
            REVISION,
            output_temp,
            output,
            {"source_revision": REVISION, "status": "PASS"},
            workdir,
        )

    assert failed
    assert output.read_bytes() == b"old-mp4"
    assert report_path.read_bytes() == b'{"status":"OLD"}'
    assert not (workdir / "publish-transaction.json").exists()
    assert not (workdir / "previous-output.mp4").exists()
    assert not (workdir / "previous-qc.json").exists()


def test_atomic_replace_uses_posix_os_replace(tmp_path, monkeypatch):
    from video_director import film_render

    source = tmp_path / "source.tmp"
    destination = tmp_path / "destination.bin"
    source.write_bytes(b"payload")
    calls = []
    real_replace = film_render.os.replace

    def record_replace(src, dst):
        calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(film_render, "_is_windows_platform", lambda: False)
    monkeypatch.setattr(film_render.os, "replace", record_replace)
    film_render._atomic_replace(source, destination)

    assert calls == [(source, destination)]
    assert destination.read_bytes() == b"payload"
    assert not source.exists()


def test_atomic_replace_uses_windows_write_through_flags(tmp_path, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from video_director import film_render

    source = tmp_path / "source.tmp"
    destination = tmp_path / "destination.bin"
    calls = []

    def move_file_ex(src, dst, flags):
        calls.append((src, dst, flags))
        return 1

    monkeypatch.setattr(film_render, "_is_windows_platform", lambda: True)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: SimpleNamespace(MoveFileExW=move_file_ex), raising=False)
    film_render._atomic_replace(source, destination)

    assert calls == [(str(source), str(destination), 0x00000001 | 0x00000008)]
    assert move_file_ex.argtypes == [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
    assert move_file_ex.restype == ctypes.c_int


def test_atomic_replace_propagates_windows_api_error(tmp_path, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from video_director import film_render

    def move_file_ex(_src, _dst, _flags):
        return 0

    monkeypatch.setattr(film_render, "_is_windows_platform", lambda: True)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: SimpleNamespace(MoveFileExW=move_file_ex), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "access denied"), raising=False)

    with pytest.raises(OSError, match="access denied"):
        film_render._atomic_replace(tmp_path / "source.tmp", tmp_path / "destination.bin")


@pytest.mark.parametrize("artifact", ["output", "report"])
@pytest.mark.parametrize("damage", ["missing", "corrupt", "truncated", "wrong_hash"])
def test_recovery_fails_closed_for_invalid_backup_integrity(tmp_path, artifact, damage):
    import hashlib
    import json
    from video_director import film_render

    revision = REVISION
    project_root = tmp_path / "project-transaction"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{revision}-987654321-1.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    output = render_dir / f"film-final-{revision}.mp4"
    report = qc_dir / f"film-final-{revision}.json"
    output.write_bytes(b"published-new-mp4")
    report.write_bytes(b'{"status":"NEW"}')

    backup_name = "previous-output.mp4" if artifact == "output" else "previous-qc.json"
    backup = workdir / backup_name
    backup.write_bytes(b"previous-known-good-content")
    metadata = film_render._file_metadata(backup)
    if damage == "missing":
        backup.unlink()
    elif damage == "corrupt":
        backup.write_bytes(b"tampered-known-good-content")
    elif damage == "truncated":
        backup.write_bytes(b"previous")
    elif damage == "wrong_hash":
        metadata["sha256"] = hashlib.sha256(b"different content").hexdigest()

    payload = {
        "schema_version": 2,
        "revision": revision,
        "phase": "prepared",
        "had_output": artifact == "output",
        "had_report": artifact == "report",
        "output_backup": metadata if artifact == "output" else None,
        "report_backup": metadata if artifact == "report" else None,
        "qc_temp_name": f".film-final-{revision}.json.987654321.1.tmp",
    }
    (workdir / "publish-transaction.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match="backup"):
        film_render._recover_render_publication(project_root, workdir, revision, 987654321)

    assert output.read_bytes() == b"published-new-mp4"
    assert report.read_bytes() == b'{"status":"NEW"}'
    assert (workdir / "publish-transaction.json").is_file()


def test_orphan_recovery_detects_reused_render_pid(tmp_path, monkeypatch):
    import json
    from video_director import film_render

    workdir = tmp_path / "render-workdir"
    workdir.mkdir()
    (workdir / "owner.json").write_text(
        json.dumps({"schema_version": 1, "pid": 987654321, "identity": "linux:old-start"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(film_render, "_process_identity", lambda _pid: "linux:new-start")

    assert not film_render._render_owner_is_alive(workdir, 987654321)


def test_orphan_recovery_keeps_workdir_when_owner_identity_is_unknown(tmp_path, monkeypatch):
    import json
    from video_director import film_render

    workdir = tmp_path / "render-workdir"
    workdir.mkdir()
    (workdir / "owner.json").write_text(
        json.dumps({"schema_version": 1, "pid": 987654321, "identity": "linux:old-start"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(film_render, "_process_identity", lambda _pid: "UNKNOWN")

    assert film_render._render_owner_is_alive(workdir, 987654321)


def test_durable_unlink_uses_windows_write_through_rename(tmp_path, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from video_director import film_render

    target = tmp_path / "published.mp4"
    target.write_bytes(b"old-artifact")
    calls = []
    real_replace = film_render.os.replace

    def move_file_ex(src, dst, flags):
        calls.append((Path(src), Path(dst), flags))
        real_replace(src, dst)
        return 1

    monkeypatch.setattr(film_render, "_is_windows_platform", lambda: True)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: SimpleNamespace(MoveFileExW=move_file_ex), raising=False)
    film_render._durable_unlink(target)

    assert not target.exists()
    assert len(calls) == 1
    assert calls[0][0] == target
    assert calls[0][1].parent == target.parent
    assert calls[0][1].name.startswith(".film-delete-")
    assert calls[0][2] == 0x00000008
    assert not calls[0][1].exists()


def test_recovery_validates_both_backups_before_changing_either_artifact(tmp_path):
    import json
    from video_director import film_render

    revision = REVISION
    project_root = tmp_path / "project-transaction"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{revision}-987654321-1.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    output = render_dir / f"film-final-{revision}.mp4"
    report = qc_dir / f"film-final-{revision}.json"
    output.write_bytes(b"published-new-mp4")
    report.write_bytes(b'{"status":"NEW"}')
    output_backup = workdir / "previous-output.mp4"
    report_backup = workdir / "previous-qc.json"
    output_backup.write_bytes(b"old-mp4")
    report_backup.write_bytes(b'{"status":"OLD"}')
    output_meta = film_render._file_metadata(output_backup)
    report_meta = film_render._file_metadata(report_backup)
    report_backup.write_bytes(b"damaged")
    payload = {
        "schema_version": 2,
        "revision": revision,
        "phase": "prepared",
        "had_output": True,
        "had_report": True,
        "output_backup": output_meta,
        "report_backup": report_meta,
        "qc_temp_name": f".film-final-{revision}.json.987654321.1.tmp",
    }
    (workdir / "publish-transaction.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuntimeError, match="backup integrity"):
        film_render._recover_render_publication(project_root, workdir, revision, 987654321)

    assert output.read_bytes() == b"published-new-mp4"
    assert report.read_bytes() == b'{"status":"NEW"}'
    assert (workdir / "publish-transaction.json").is_file()


def test_startup_cleanup_removes_orphaned_delete_tombstones(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from video_director import film_render

    project_root = tmp_path / "project-transaction"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    render_tombstone = render_dir / ".film-delete-987654321-1.tmp"
    qc_tombstone = qc_dir / ".film-delete-987654321-2.tmp"
    render_tombstone.write_bytes(b"orphan")
    qc_tombstone.write_bytes(b"orphan")
    monkeypatch.setattr(film_render.fd, "project_lock", lambda _project_id: nullcontext())
    monkeypatch.setattr(film_render, "_render_process_is_alive", lambda _pid: False)

    summary = film_render.cleanup_orphaned_render_artifacts(tmp_path)

    assert not render_tombstone.exists()
    assert not qc_tombstone.exists()
    assert summary["delete_tombstones_removed"] == 2


def test_windows_process_identity_uses_process_creation_time(tmp_path, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from video_director import film_render

    def get_process_times(_handle, creation, _exit, _kernel, _user):
        creation._obj.dwLowDateTime = 123
        creation._obj.dwHighDateTime = 456
        return 1

    kernel32 = SimpleNamespace(
        OpenProcess=lambda *_args: 123,
        GetProcessTimes=get_process_times,
        CloseHandle=lambda _handle: 1,
    )
    monkeypatch.setattr(film_render, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel32, raising=False)

    assert film_render._process_identity(987654321) == f"windows:{(456 << 32) | 123}"


def test_prepared_recovery_replays_after_partial_restore_crash(tmp_path, monkeypatch):
    import json
    from video_director import film_render

    _, project_root, workdir, _output_temp, output, report = _publication_layout(
        tmp_path, monkeypatch, had_previous=False
    )
    output.write_bytes(b"published-new-mp4")
    report.write_bytes(b'{"status":"NEW"}')
    output_backup = workdir / "previous-output.mp4"
    report_backup = workdir / "previous-qc.json"
    output_backup.write_bytes(b"old-mp4")
    report_backup.write_bytes(b'{"status":"OLD"}')
    payload = {
        "schema_version": 2,
        "revision": REVISION,
        "phase": "prepared",
        "had_output": True,
        "had_report": True,
        "output_backup": film_render._file_metadata(output_backup),
        "report_backup": film_render._file_metadata(report_backup),
        "qc_temp_name": f".film-final-{REVISION}.json.987654321.1.tmp",
    }
    (workdir / "publish-transaction.json").write_text(json.dumps(payload), encoding="utf-8")
    original_restore = film_render._restore_render_backup

    def fail_report_restore(source, destination, temporary):
        if Path(source).name == "previous-qc.json":
            raise OSError("simulated crash during report restore")
        return original_restore(source, destination, temporary)

    monkeypatch.setattr(film_render, "_restore_render_backup", fail_report_restore)
    with pytest.raises(OSError, match="simulated crash"):
        film_render._recover_render_publication(project_root, workdir, REVISION, 987654321)

    assert output.read_bytes() == b"old-mp4"
    assert report.read_bytes() == b'{"status":"NEW"}'
    assert (workdir / "publish-transaction.json").is_file()

    monkeypatch.setattr(film_render, "_restore_render_backup", original_restore)
    film_render._recover_render_publication(project_root, workdir, REVISION, 987654321)
    film_render._recover_render_publication(project_root, workdir, REVISION, 987654321)

    assert output.read_bytes() == b"old-mp4"
    assert report.read_bytes() == b'{"status":"OLD"}'
    assert (workdir / "publish-transaction.json").is_file()


@pytest.mark.skipif(os.name != "nt", reason="requires the Windows MoveFileExW implementation")
def test_windows_write_through_replace_and_delete_round_trip(tmp_path):
    from video_director import film_render

    source = tmp_path / "source.tmp"
    destination = tmp_path / "published.mp4"
    source.write_bytes(b"new-content")
    destination.write_bytes(b"old-content")

    film_render._atomic_replace(source, destination)
    assert destination.read_bytes() == b"new-content"
    assert not source.exists()

    film_render._durable_unlink(destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".film-delete-*.tmp"))


def test_render_owner_marker_round_trips_current_process_identity(tmp_path):
    import json
    from video_director import film_render

    workdir = tmp_path / "render-workdir"
    workdir.mkdir()
    pid = os.getpid()

    film_render._write_render_owner(workdir, pid)

    owner = json.loads((workdir / "owner.json").read_text(encoding="utf-8"))
    assert owner["pid"] == pid
    assert owner["identity"] not in ("", "UNKNOWN")
    assert film_render._render_owner_is_alive(workdir, pid)


def _range_publication_layout(tmp_path: Path, monkeypatch):
    from video_director import film_render

    project_root = tmp_path / "range-publication"
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-987654321-1.work"
    render_dir.mkdir(parents=True)
    qc_dir.mkdir()
    workdir.mkdir()
    full_output = render_dir / f"film-final-{REVISION}.mp4"
    full_report = qc_dir / f"film-final-{REVISION}.json"
    full_output.write_bytes(b"immutable-full-mp4")
    full_report.write_bytes(b'{"status":"FULL"}')
    other_output = render_dir / f"film-final-range-1-2-{REVISION}.mp4"
    other_report = qc_dir / f"film-final-range-1-2-{REVISION}.json"
    other_output.write_bytes(b"immutable-other-range-mp4")
    other_report.write_bytes(b'{"status":"OTHER-RANGE"}')
    monkeypatch.setattr(film_render.config, "project_dir", lambda _project_id: project_root)
    monkeypatch.setattr(film_render.fd, "project_lock", lambda _project_id: nullcontext())
    monkeypatch.setattr(
        film_render.fd, "read_project_film", lambda _project_id: {"rev": REVISION}
    )
    return (
        film_render, project_root, workdir,
        full_output, full_report, other_output, other_report,
    )


def test_range_publication_uses_bounded_namespace_without_touching_full_or_other_range(
    tmp_path, monkeypatch,
):
    (
        film_render, _root, workdir,
        full_output, full_report, other_output, other_report,
    ) = _range_publication_layout(tmp_path, monkeypatch)
    output = workdir.parent / f"film-final-range-2-5-{REVISION}.mp4"
    report_path = workdir.parent.parent / "qc" / f"film-final-range-2-5-{REVISION}.json"
    output_temp = workdir / "final.mp4"
    output_temp.write_bytes(b"new-range-mp4")
    report = {
        "source_revision": REVISION,
        "status": "PASS",
        "artifact_kind": "final-range",
        "range_start_frame": 2,
        "range_end_frame": 5,
    }

    published_report, current = film_render._publish_render_artifacts(
        "range-pub", REVISION, output_temp, output, report, workdir,
        artifact_kind="final", range_start_frame=2, range_end_frame=5,
    )

    assert current["rev"] == REVISION
    assert output.read_bytes() == b"new-range-mp4"
    assert published_report == report_path
    stored = __import__("json").loads(report_path.read_text(encoding="utf-8"))
    assert stored["range_start_frame"] == 2 and stored["range_end_frame"] == 5
    assert full_output.read_bytes() == b"immutable-full-mp4"
    assert full_report.read_bytes() == b'{"status":"FULL"}'
    assert other_output.read_bytes() == b"immutable-other-range-mp4"
    assert other_report.read_bytes() == b'{"status":"OTHER-RANGE"}'
    assert not (workdir / "publish-transaction.json").exists()


def test_range_recovery_rolls_back_only_matching_range_namespace(tmp_path, monkeypatch):
    (
        film_render, project_root, _workdir,
        full_output, full_report, other_output, other_report,
    ) = _range_publication_layout(tmp_path, monkeypatch)
    render_dir = project_root / "render"
    qc_dir = project_root / "qc"
    workdir = render_dir / f".film-render-{REVISION}-987654321-7.work"
    workdir.mkdir()
    output = render_dir / f"film-final-range-2-5-{REVISION}.mp4"
    report = qc_dir / f"film-final-range-2-5-{REVISION}.json"
    output.write_bytes(b"partially-published-range")
    report.write_bytes(b'{"status":"NEW"}')
    output_backup = workdir / "previous-output.mp4"
    report_backup = workdir / "previous-qc.json"
    output_backup.write_bytes(b"old-range-mp4")
    report_backup.write_bytes(b'{"status":"OLD-RANGE"}')
    qc_temp_name = f".film-final-range-2-5-{REVISION}.json.987654321.7.tmp"
    (qc_dir / qc_temp_name).write_bytes(b"staged-range-qc")
    film_render._write_publish_journal(workdir, {
        "schema_version": 4,
        "revision": REVISION,
        "phase": "prepared",
        "had_output": True,
        "had_report": True,
        "output_backup": film_render._file_metadata(output_backup),
        "report_backup": film_render._file_metadata(report_backup),
        "qc_temp_name": qc_temp_name,
        "artifact_kind": "final",
        "range_start_frame": 2,
        "range_end_frame": 5,
        "output_name": output.name,
        "report_name": report.name,
    })

    film_render._recover_render_publication(project_root, workdir, REVISION, 987654321)
    film_render._recover_render_publication(project_root, workdir, REVISION, 987654321)

    assert output.read_bytes() == b"old-range-mp4"
    assert report.read_bytes() == b'{"status":"OLD-RANGE"}'
    assert not (qc_dir / qc_temp_name).exists()
    assert full_output.read_bytes() == b"immutable-full-mp4"
    assert full_report.read_bytes() == b'{"status":"FULL"}'
    assert other_output.read_bytes() == b"immutable-other-range-mp4"
    assert other_report.read_bytes() == b'{"status":"OTHER-RANGE"}'


@pytest.mark.parametrize(
    ("artifact_kind", "start", "end", "output_name", "report_name"),
    [
        ("final", 2, 2, f"film-final-range-2-2-{REVISION}.mp4", f"film-final-range-2-2-{REVISION}.json"),
        ("final", -1, 2, f"film-final-range--1-2-{REVISION}.mp4", f"film-final-range--1-2-{REVISION}.json"),
        ("final", 2, 5, f"../film-final-{REVISION}.mp4", f"film-final-range-2-5-{REVISION}.json"),
        ("non-final", 2, 5, f"film-final-range-2-5-{REVISION}.mp4", f"film-final-range-2-5-{REVISION}.json"),
        ("unknown", 2, 5, f"film-final-range-2-5-{REVISION}.mp4", f"film-final-range-2-5-{REVISION}.json"),
    ],
)
def test_range_recovery_rejects_invalid_bounds_kind_or_names_without_touching_full(
    tmp_path, monkeypatch, artifact_kind, start, end, output_name, report_name,
):
    (
        film_render, project_root, _workdir,
        full_output, full_report, other_output, other_report,
    ) = _range_publication_layout(tmp_path, monkeypatch)
    workdir = project_root / "render" / f".film-render-{REVISION}-987654321-8.work"
    workdir.mkdir()
    film_render._write_publish_journal(workdir, {
        "schema_version": 4,
        "revision": REVISION,
        "phase": "prepared",
        "had_output": False,
        "had_report": False,
        "qc_temp_name": f".film-final-range-2-5-{REVISION}.json.987654321.8.tmp",
        "artifact_kind": artifact_kind,
        "range_start_frame": start,
        "range_end_frame": end,
        "output_name": output_name,
        "report_name": report_name,
    })

    with pytest.raises(RuntimeError, match="artifact kind or names are invalid"):
        film_render._recover_render_publication(
            project_root, workdir, REVISION, 987654321
        )
    assert full_output.read_bytes() == b"immutable-full-mp4"
    assert full_report.read_bytes() == b'{"status":"FULL"}'
    assert other_output.read_bytes() == b"immutable-other-range-mp4"
    assert other_report.read_bytes() == b'{"status":"OTHER-RANGE"}'
