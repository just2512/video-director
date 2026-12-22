from __future__ import annotations

import json
import os

import pytest

from tools import run_film_migration_batch as cli


def test_default_invocation_is_read_only_and_preserves_configured_storage_root(monkeypatch, capsys, tmp_path):
    captured = {}

    def runner(storage_root, **kwargs):
        captured["storage_root"] = storage_root
        captured["kwargs"] = kwargs
        return {
            "read_only": True,
            "inventory_complete": True,
            "terminal_classification_complete": True,
            "unknown_count": 0,
            "project_count": 0,
            "projects": [],
        }

    root = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", "configured-storage-root")
    result = cli.main(["--storage-root", str(root)], runner=runner)

    assert result == 0
    assert captured["storage_root"] == root
    assert captured["kwargs"] == {
        "apply": False,
        "accept_warnings": False,
        "variant_choices": {},
        "project_ids": None,
        "include_ids": False,
    }
    assert os.environ["VIDEO_DIRECTOR_STORAGE_ROOT"] == "configured-storage-root"
    assert json.loads(capsys.readouterr().out)["read_only"] is True


def test_apply_requires_explicit_flag_and_passes_variant_choices(capsys, tmp_path):
    captured = {}

    def runner(storage_root, **kwargs):
        captured.update(kwargs)
        return {
            "read_only": False,
            "inventory_complete": True,
            "terminal_classification_complete": False,
            "unknown_count": 0,
            "scope": "PARTIAL",
            "project_count": 1,
            "projects": [],
        }

    result = cli.main([
        "--storage-root", str(tmp_path / "composer"),
        "--apply", "--accept-warnings",
        "--project-id", "project-a",
        "--variant", "project-a=variant-b",
        "--include-ids",
    ], runner=runner)

    assert result == 0
    assert captured == {
        "apply": True,
        "accept_warnings": True,
        "variant_choices": {"project-a": "variant-b"},
        "project_ids": ["project-a"],
        "include_ids": True,
    }
    assert json.loads(capsys.readouterr().out)["terminal_classification_complete"] is False


def test_warning_acceptance_cannot_be_used_during_dry_run(tmp_path):
    with pytest.raises(SystemExit) as error:
        cli.main([
            "--storage-root", str(tmp_path / "composer"),
            "--accept-warnings",
        ], runner=lambda *_args, **_kwargs: {})
    assert error.value.code == 2


def test_warning_acceptance_requires_exactly_one_project(tmp_path):
    with pytest.raises(SystemExit) as error:
        cli.main([
            "--storage-root", str(tmp_path / "composer"),
            "--apply", "--accept-warnings",
            "--project-id", "project-a",
            "--project-id", "project-b",
        ], runner=lambda *_args, **_kwargs: {})
    assert error.value.code == 2


def test_cli_does_not_override_configured_storage_root(capsys, monkeypatch, tmp_path):
    from video_director import config
    from video_director.film_migration_batch import run_film_migration_batch

    configured_root = tmp_path / "configured-storage"
    requested_root = tmp_path / "different-storage"
    configured_root.mkdir()
    requested_root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(configured_root))

    before_configured = sorted(path.relative_to(configured_root).as_posix()
                               for path in configured_root.rglob("*"))
    before_requested = sorted(path.relative_to(requested_root).as_posix()
                              for path in requested_root.rglob("*"))
    result = cli.main([
        "--storage-root", str(requested_root),
    ], runner=run_film_migration_batch)

    assert result == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "CENSUS_INCOMPLETE"
    assert "STORAGE_ROOT_CONFIG_MISMATCH" in payload["error_codes"]
    assert sorted(path.relative_to(configured_root).as_posix()
                  for path in configured_root.rglob("*")) == before_configured
    assert sorted(path.relative_to(requested_root).as_posix()
                  for path in requested_root.rglob("*")) == before_requested
    assert config.composer_storage_root(create=False) == configured_root


def test_duplicate_variant_selection_is_rejected(tmp_path):
    with pytest.raises(SystemExit) as error:
        cli.main([
            "--storage-root", str(tmp_path / "composer"),
            "--variant", "project-a=variant-a",
            "--variant", "project-a=variant-b",
        ], runner=lambda *_args, **_kwargs: {})
    assert error.value.code == 2


def test_unknown_result_returns_nonzero_even_when_census_exists(capsys, tmp_path):
    result = cli.main(
        ["--storage-root", str(tmp_path / "composer")],
        runner=lambda *_args, **_kwargs: {
            "read_only": True,
            "inventory_complete": True,
            "terminal_classification_complete": False,
            "unknown_count": 1,
            "project_count": 1,
            "projects": [{"terminal_status": "UNKNOWN"}],
        },
    )

    assert result == 2
    assert json.loads(capsys.readouterr().out)["unknown_count"] == 1


def test_output_uses_the_existing_run_temp_restricted_writer(monkeypatch, tmp_path, capsys):
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    output = run_temp / "migration.json"
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    captured = {}

    def runner(*_args, **_kwargs):
        return {
            "read_only": True,
            "inventory_complete": True,
            "terminal_classification_complete": True,
            "unknown_count": 0,
            "projects": [],
        }

    def write_report(path, report):
        captured["path"] = path
        captured["report"] = report
        assert path == output

    monkeypatch.setattr("tools.audit_film_project_migrations._write_report", write_report)
    assert cli.main([
        "--storage-root", str(tmp_path / "composer"),
        "--output", str(output),
    ], runner=runner) == 0
    assert captured["path"] == output
    assert captured["report"]["unknown_count"] == 0
    assert json.loads(capsys.readouterr().out)["inventory_complete"] is True
