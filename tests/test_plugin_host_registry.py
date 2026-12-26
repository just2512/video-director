from __future__ import annotations

import json
from pathlib import Path

import pytest

from video_director.plugin_host.manifest import PluginManifestError  # noqa: F401
from video_director.plugin_host.registry import PluginHost, PluginHostError
from video_director.plugin_host.state import PLUGIN_STATE_REF, PluginStateError


def _manifest(**overrides):
    payload = {
        "id": "video-director.demo",
        "version": "1.0.0",
        "api_version": "1",
        "type": "workbench",
        "entrypoint": "studio/workbenches/demo",
        "capabilities": ["film.edit.timeline.read"],
        "permissions": {
            "project_read": True, "project_write": False, "network": False,
        },
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def project(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    root.mkdir()
    (root / "film.html").write_bytes(
        b"<!doctype html><html><body>film stays untouched</body></html>")
    return root


def test_builtin_registry_lists_workbenches_enabled_without_side_effects(project):
    result = PluginHost().list_plugins("p1")
    assert result["diagnostics"] == []
    assert [item["id"] for item in result["plugins"]] == [
        "video-director.color",
        "video-director.edit",
        "video-director.history",
        "video-director.screening",
    ]
    assert all(item["state"] == "enabled" for item in result["plugins"])
    assert not (project / ".video-director").exists()
    assert not (project / "plans").exists()


def test_disable_and_enable_persist_without_touching_film(project):
    film_path = project / "film.html"
    film_before = film_path.read_bytes()
    host = PluginHost()

    result = host.disable("p1", "video-director.screening")
    states = {item["id"]: item["state"] for item in result["plugins"]}
    assert states["video-director.screening"] == "disabled"
    assert states["video-director.color"] == "enabled"

    state_path = project / PLUGIN_STATE_REF
    stored = json.loads(state_path.read_text(encoding="utf-8"))
    assert stored == {
        "schema": "video-director-plugin-state/1",
        "disabled": ["video-director.screening"],
    }
    assert PluginHost().list_plugins("p1")["plugins"][3]["state"] == "disabled"
    assert film_path.read_bytes() == film_before

    result = host.enable("p1", "video-director.screening")
    assert all(item["state"] == "enabled" for item in result["plugins"])
    assert json.loads(state_path.read_text(encoding="utf-8"))["disabled"] == []
    assert film_path.read_bytes() == film_before


def test_only_plugin_state_and_project_lock_are_written(project):
    PluginHost().disable("p1", "video-director.color")
    files = sorted(
        path.relative_to(project).as_posix()
        for path in project.rglob("*") if path.is_file()
    )
    assert files == [
        ".video-director/plugin-state/state.json",
        "film.html",
        "plans/project.lock",
    ]


def test_unknown_and_malformed_plugin_ids_are_rejected(project):
    host = PluginHost()
    with pytest.raises(PluginHostError) as excinfo:
        host.enable("p1", "video-director.missing")
    assert excinfo.value.code == "UNKNOWN_PLUGIN"

    with pytest.raises(PluginHostError) as excinfo:
        host.enable("p1", "Bad ID!")
    assert excinfo.value.code == "INVALID_PLUGIN_ID"
    assert not (project / PLUGIN_STATE_REF).exists()


def test_incompatible_api_version_is_refused_with_readable_reason(project, tmp_path):
    builtin = tmp_path / "custom-builtin"
    builtin.mkdir()
    (builtin / "demo.json").write_text(
        json.dumps(_manifest()), encoding="utf-8")
    (builtin / "future.json").write_text(
        json.dumps(_manifest(id="video-director.future", api_version="9")),
        encoding="utf-8")

    host = PluginHost(builtin_dir=builtin)
    result = host.list_plugins("p1")
    assert [item["id"] for item in result["plugins"]] == ["video-director.demo"]
    diagnostics = result["diagnostics"]
    assert len(diagnostics) == 1
    assert diagnostics[0]["code"] == "UNSUPPORTED_PLUGIN_API_VERSION"
    assert diagnostics[0]["plugin_id"] == "video-director.future"
    assert "API 版本" in diagnostics[0]["reason"]
    assert "9" in diagnostics[0]["reason"]

    with pytest.raises(PluginHostError) as excinfo:
        host.enable("p1", "video-director.future")
    assert excinfo.value.code == "PLUGIN_INCOMPATIBLE"
    assert "API 版本" in str(excinfo.value)
    assert not (project / PLUGIN_STATE_REF).exists()


def test_corrupt_state_fails_closed_and_is_not_rewritten(project):
    state_path = project / PLUGIN_STATE_REF
    state_path.parent.mkdir(parents=True)
    state_path.write_text("{not json", encoding="utf-8")
    before = state_path.read_bytes()

    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "INVALID_PLUGIN_STATE"
    assert state_path.read_bytes() == before

    state_path.write_text(
        json.dumps({"schema": "wrong-schema", "disabled": []}), encoding="utf-8")
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().enable("p1", "video-director.color")
    assert excinfo.value.code == "INVALID_PLUGIN_STATE"


def test_unknown_disabled_id_is_tolerated_but_malformed_is_rejected(project):
    state_path = project / PLUGIN_STATE_REF
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({
        "schema": "video-director-plugin-state/1",
        "disabled": ["video-director.removed"],
    }), encoding="utf-8")
    result = PluginHost().list_plugins("p1")
    assert all(item["state"] == "enabled" for item in result["plugins"])

    state_path.write_text(json.dumps({
        "schema": "video-director-plugin-state/1",
        "disabled": ["Not A Plugin Id"],
    }), encoding="utf-8")
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "INVALID_PLUGIN_STATE"


def test_missing_project_and_unsafe_state_path_fail_closed(project):
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("missing-project")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"

    state_path = project / PLUGIN_STATE_REF
    state_path.mkdir(parents=True)
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_STATE_UNSAFE"


def test_relative_storage_root_is_supported_and_scoped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    relative_storage = Path("relative-composer")
    project = relative_storage / "p1"
    project.mkdir(parents=True)
    (project / "film.html").write_bytes(b"relative root film")
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(relative_storage))

    host = PluginHost()
    listed = host.list_plugins("p1")
    assert listed["diagnostics"] == []
    assert len(listed["plugins"]) == 4
    assert (project / "film.html").read_bytes() == b"relative root film"

    disabled = host.disable("p1", "video-director.screening")
    states = {item["id"]: item["state"] for item in disabled["plugins"]}
    assert states["video-director.screening"] == "disabled"

    expected_root = (tmp_path / relative_storage).resolve()
    state_path = expected_root / "p1" / PLUGIN_STATE_REF
    assert state_path.is_file()
    assert state_path.resolve().is_relative_to(expected_root)
    assert not (tmp_path / ".video-director").exists()
    assert not (tmp_path / "p1").exists()

    enabled = host.enable("p1", "video-director.screening")
    assert all(item["state"] == "enabled" for item in enabled["plugins"])
    assert json.loads(state_path.read_text(encoding="utf-8"))["disabled"] == []
    assert (project / "film.html").read_bytes() == b"relative root film"

