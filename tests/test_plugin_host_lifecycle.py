"""Project plugin lifecycle: persistence, isolation, validation and safe project I/O."""
from __future__ import annotations

import importlib
import json
import shutil
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from video_director.plugin_host.manifest import (
    MAX_MANIFEST_BYTES,
    SUPPORTED_API_VERSION,
    PluginManifestError,
    validate_manifest,
)
from video_director.plugin_host.registry import PluginHost, PluginHostError
from video_director.plugin_host.state import (
    MAX_STATE_BYTES,
    PLUGIN_STATE_REF,
    PluginStateError,
)

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,1" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:fill">
</section></body></html>'''


def _manifest(**overrides):
    payload = {
        "id": "video-director.local-demo",
        "version": "1.0.0",
        "api_version": "1",
        "type": "workbench",
        "entrypoint": "extensions/local-demo",
        "capabilities": ["film.edit.timeline.read"],
        "permissions": {
            "project_read": True, "project_write": False, "network": False,
        },
    }
    payload.update(overrides)
    return payload


def _write_project(storage: Path, project_id: str) -> Path:
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    Image.new("RGB", (320, 180), (120, 80, 40)).save(project / "img" / "p.png")
    (project / "film.html").write_text(FILM, encoding="utf-8")
    return project


def _write_local(project: Path, filename: str, payload) -> Path:
    plugins = project / ".video-director" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    path = plugins / filename
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _request(port: int, method: str, path: str, payload: dict | None = None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _start_server(storage: Path):
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "composer"
    root.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    return root


def test_enable_disable_persists_isolated_and_survives_reload(storage):
    p1 = _write_project(storage, "life-p1")
    p2 = _write_project(storage, "life-p2")
    _write_local(p1, "local.json", _manifest(
        id="video-director.local", entrypoint="extensions/local"))
    film1 = (p1 / "film.html").read_bytes()
    film2 = (p2 / "film.html").read_bytes()

    host = PluginHost()
    disabled = host.disable("life-p1", "video-director.color")
    disabled = host.disable("life-p1", "video-director.local")
    states = {item["id"]: item["state"] for item in disabled["plugins"]}
    assert states["video-director.color"] == "disabled"
    assert states["video-director.local"] == "disabled"
    assert states["video-director.edit"] == "enabled"

    other = host.list_plugins("life-p2")
    other_states = {item["id"]: item["state"] for item in other["plugins"]}
    assert other_states
    assert all(state == "enabled" for state in other_states.values())
    assert "video-director.local" not in other_states
    assert other["diagnostics"] == []
    assert not (p2 / PLUGIN_STATE_REF).exists()

    reloaded = PluginHost().list_plugins("life-p1")
    reloaded_states = {item["id"]: item["state"] for item in reloaded["plugins"]}
    assert reloaded_states["video-director.color"] == "disabled"
    assert reloaded_states["video-director.local"] == "disabled"
    assert all(
        item["state"] == "enabled"
        for item in PluginHost().list_plugins("life-p2")["plugins"]
    )

    with pytest.raises(PluginHostError) as excinfo:
        PluginHost().enable("life-p1", "video-director.unknown")
    assert excinfo.value.code == "UNKNOWN_PLUGIN"
    with pytest.raises(PluginHostError) as excinfo:
        PluginHost().disable("life-p1", "Bad ID!")
    assert excinfo.value.code == "INVALID_PLUGIN_ID"

    enabled = PluginHost().enable("life-p1", "video-director.color")
    enabled_states = {item["id"]: item["state"] for item in enabled["plugins"]}
    assert enabled_states["video-director.color"] == "enabled"
    assert enabled_states["video-director.local"] == "disabled"
    assert (p1 / "film.html").read_bytes() == film1
    assert (p2 / "film.html").read_bytes() == film2
    assert not (p2 / PLUGIN_STATE_REF).exists()


def test_state_storage_is_bounded_validated_and_path_free(storage, monkeypatch):
    project = _write_project(storage, "life-state")
    state_path = project / PLUGIN_STATE_REF
    state_path.parent.mkdir(parents=True)

    corrupt = b"{not json"
    state_path.write_bytes(corrupt)
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("life-state")
    assert excinfo.value.code == "INVALID_PLUGIN_STATE"
    assert str(storage) not in str(excinfo.value)
    assert state_path.read_bytes() == corrupt

    bad_payloads = [
        {"schema": "video-director-plugin-state/2", "disabled": []},
        {"schema": "video-director-plugin-state/1", "disabled": ["Bad ID"]},
        {"schema": "video-director-plugin-state/1", "disabled": "video-director.color"},
        {"schema": "video-director-plugin-state/1", "disabled": [], "extra": True},
    ]
    for payload in bad_payloads:
        raw = json.dumps(payload).encode("utf-8")
        state_path.write_bytes(raw)
        with pytest.raises(PluginStateError) as excinfo:
            PluginHost().disable("life-state", "video-director.color")
        assert excinfo.value.code == "INVALID_PLUGIN_STATE"
        assert str(storage) not in str(excinfo.value)
        assert state_path.read_bytes() == raw

    oversize = (
        b'{"schema": "video-director-plugin-state/1", '
        b'"disabled": ["video-director.color"]'
        + b" " * MAX_STATE_BYTES + b"}"
    )
    state_path.write_bytes(oversize)
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("life-state")
    assert excinfo.value.code == "INVALID_PLUGIN_STATE"
    assert "字节" in str(excinfo.value)
    assert state_path.read_bytes() == oversize

    stale = json.dumps({
        "schema": "video-director-plugin-state/1",
        "disabled": ["video-director.removed"],
    }).encode("utf-8")
    state_path.write_bytes(stale)
    listed = PluginHost().list_plugins("life-state")
    assert all(item["state"] == "enabled" for item in listed["plugins"])
    assert "video-director.removed" not in [
        item["id"] for item in listed["plugins"]
    ]

    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("life-missing")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"
    assert str(storage) not in str(excinfo.value)

    from video_director import project_history as history

    def failing_write(path, data):
        raise PermissionError(f"denied {path}")

    monkeypatch.setattr(history, "_write_atomic_bytes", failing_write)
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().disable("life-state", "video-director.color")
    assert excinfo.value.code == "PLUGIN_STATE_UNSAFE"
    assert str(storage) not in str(excinfo.value)
    assert "denied" not in str(excinfo.value)
    assert state_path.read_bytes() == stale


def test_invalid_manifests_fail_closed_with_codes_and_no_raw_or_path_leaks(
    storage, tmp_path,
):
    project = _write_project(storage, "life-manifest")
    secret = "C:/Users/private/secret-token"
    raw_marker = "SECRET_RAW_MARKER"
    extra_payload = _manifest(id="video-director.extra")
    extra_payload[secret] = "x"
    perm_payload = _manifest(id="video-director.perm")
    perm_payload["permissions"] = {"C:/secret-perm": True}
    cases = {
        "01-api.json": (
            _manifest(id="video-director.api", api_version=secret),
            "UNSUPPORTED_PLUGIN_API_VERSION",
        ),
        "02-cap.json": (
            _manifest(
                id="video-director.cap",
                capabilities=["film.unknown.capability"],
            ),
            "UNSUPPORTED_PLUGIN_CAPABILITY",
        ),
        "03-entry.json": (
            _manifest(id="video-director.entry", entrypoint="../escape"),
            "INVALID_PLUGIN_ENTRYPOINT",
        ),
        "04-perm.json": (perm_payload, "INVALID_PLUGIN_PERMISSIONS"),
        "05-extra.json": (extra_payload, "INVALID_PLUGIN_MANIFEST"),
        "06-perm-type.json": (
            _manifest(
                id="video-director.perm-type",
                permissions={"network": "yes"},
            ),
            "INVALID_PLUGIN_PERMISSIONS",
        ),
        "07-json.json": (
            '{"id": "' + raw_marker,
            "INVALID_PLUGIN_MANIFEST",
        ),
        "08-oversize.json": (
            '{"pad": "' + "x" * MAX_MANIFEST_BYTES + '"}',
            "PLUGIN_MANIFEST_TOO_LARGE",
        ),
    }
    for name, (payload, _code) in cases.items():
        _write_local(project, name, payload)
    _write_local(project, "09-good.json", _manifest(
        id="video-director.good", entrypoint="studio/workbenches/good"))

    result = PluginHost().list_plugins("life-manifest")
    ids = [item["id"] for item in result["plugins"]]
    assert ids == [
        "video-director.color",
        "video-director.edit",
        "video-director.good",
        "video-director.history",
        "video-director.screening",
    ]
    by_source = {item["source"]: item for item in result["diagnostics"]}
    assert set(by_source) == set(cases)
    for source, (_payload, code) in cases.items():
        assert by_source[source]["code"] == code
        assert by_source[source]["origin"] == "project"
    assert "API 版本" in by_source["01-api.json"]["reason"]
    assert SUPPORTED_API_VERSION in by_source["01-api.json"]["reason"]

    serialized = json.dumps(result, ensure_ascii=False)
    for marker in (
        str(tmp_path), str(storage), secret, raw_marker,
        "secret-perm", "C:/", "x" * 32,
    ):
        assert marker not in serialized, marker

    for plugin_id in (
        "video-director.api", "video-director.cap", "video-director.entry",
        "video-director.extra", "video-director.perm",
        "video-director.perm-type",
    ):
        with pytest.raises(PluginHostError) as excinfo:
            PluginHost().enable("life-manifest", plugin_id)
        assert excinfo.value.code == "PLUGIN_INCOMPATIBLE"
        assert secret not in str(excinfo.value)
        assert str(storage) not in str(excinfo.value)
    assert not (project / PLUGIN_STATE_REF).exists()

    with pytest.raises(PluginManifestError) as excinfo:
        validate_manifest(_manifest(api_version=secret))
    assert excinfo.value.code == "UNSUPPORTED_PLUGIN_API_VERSION"
    assert secret not in str(excinfo.value)
    assert SUPPORTED_API_VERSION in str(excinfo.value)

    mixed_keys = _manifest(id="video-director.mixed")
    mixed_keys[7] = True
    with pytest.raises(PluginManifestError) as excinfo:
        validate_manifest(mixed_keys)
    assert excinfo.value.code == "INVALID_PLUGIN_MANIFEST"


def test_project_open_save_and_plugins_api_work_when_plugin_disabled_or_invalid(
    storage,
):
    project = _write_project(storage, "life-io")
    _write_local(project, "bad.json", _manifest(
        id="video-director.bad", api_version="C:/secret-token"))
    host = PluginHost()
    host.disable("life-io", "video-director.color")
    host.disable("life-io", "video-director.screening")
    film_before = (project / "film.html").read_bytes()
    server, thread = _start_server(storage)
    try:
        port = server.server_port
        status, opened = _request(
            port, "GET", "/api/editor/film?project_id=life-io")
        assert status == 200, opened
        assert opened.get("project_id") == "life-io"
        assert opened.get("rev")
        initial_rev = opened["rev"]

        status, saved = _request(port, "POST", "/api/editor/film/edit", {
            "project_id": "life-io",
            "base": initial_rev,
            "ops": [{"op": "set", "clip": "i1", "field": "at", "value": 0.25}],
            "require_base": True,
        })
        assert status == 200, saved
        assert saved["rev"] != initial_rev
        after_save = (project / "film.html").read_bytes()
        assert after_save != film_before

        status, plugins = _request(
            port, "GET", "/api/editor/film/plugins?project_id=life-io")
        assert status == 200, plugins
        states = {item["id"]: item["state"] for item in plugins["plugins"]}
        assert states["video-director.color"] == "disabled"
        assert states["video-director.screening"] == "disabled"
        assert states["video-director.edit"] == "enabled"
        assert "video-director.bad" not in states
        diagnostics = {
            item["source"]: item for item in plugins["diagnostics"]
        }
        assert diagnostics["bad.json"]["code"] == "UNSUPPORTED_PLUGIN_API_VERSION"
        serialized = json.dumps(plugins, ensure_ascii=False)
        assert "secret-token" not in serialized
        assert str(storage) not in serialized
        assert str(project) not in serialized

        status, reopened = _request(
            port, "GET", "/api/editor/film?project_id=life-io")
        assert status == 200, reopened
        assert reopened["rev"] == saved["rev"]
        assert (project / "film.html").read_bytes() == after_save
        states_after = {
            item["id"]: item["state"]
            for item in PluginHost().list_plugins("life-io")["plugins"]
        }
        assert states_after["video-director.color"] == "disabled"
        assert states_after["video-director.screening"] == "disabled"
    finally:
        _stop_server(server, thread)


def test_project_version_save_works_with_disabled_plugin_and_invalid_manifest(
    storage,
):
    project = _write_project(storage, "life-version")
    _write_local(project, "bad.json", _manifest(
        id="video-director.bad", api_version="9"))
    PluginHost().disable("life-version", "video-director.color")
    state_before = (project / PLUGIN_STATE_REF).read_bytes()

    from video_director import project_history as history
    saved = history.ProjectVersionStore("life-version").save(
        label="plugin-disabled-invalid-manifest")
    assert saved["closure_status"] == "COMPLETE"
    entry = next(
        item for item in saved["entries"] if item["ref"] == PLUGIN_STATE_REF)
    assert entry["sha256"]
    assert (project / PLUGIN_STATE_REF).read_bytes() == state_before
    listed = PluginHost().list_plugins("life-version")
    states = {item["id"]: item["state"] for item in listed["plugins"]}
    assert states["video-director.color"] == "disabled"
    diagnostics = {item["source"]: item for item in listed["diagnostics"]}
    assert diagnostics["bad.json"]["code"] == "UNSUPPORTED_PLUGIN_API_VERSION"


def test_project_render_works_with_disabled_plugin_and_invalid_manifest(
    tmp_path, monkeypatch,
):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd
    from video_director import film_render, renderer

    ffmpeg = renderer._ffmpeg()
    if not Path(ffmpeg).is_file() and shutil.which(ffmpeg) is None:
        pytest.skip(f"FFmpeg is unavailable in this environment: {ffmpeg}")

    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    project = _write_project(storage, "life-render")
    _write_local(project, "bad.json", _manifest(
        id="video-director.bad", entrypoint="/abs/path"))
    PluginHost().disable("life-render", "video-director.color")
    film_before = (project / "film.html").read_bytes()
    state_before = (project / PLUGIN_STATE_REF).read_bytes()

    state = fd.read_project_film("life-render")
    assert state["exists"] is True
    rendered = film_render.render_project_film("life-render", state["rev"], fps=1)
    assert rendered.get("ok") is True, rendered
    assert rendered.get("rendered_revision") == state["rev"], rendered
    assert rendered.get("qc_status") == "PASS", rendered
    mp4 = Path(rendered["mp4_path"])
    assert mp4.is_file() and mp4.stat().st_size > 0
    assert (project / "film.html").read_bytes() == film_before
    assert (project / PLUGIN_STATE_REF).read_bytes() == state_before

    listed = PluginHost().list_plugins("life-render")
    states = {item["id"]: item["state"] for item in listed["plugins"]}
    assert states["video-director.color"] == "disabled"
    assert "video-director.bad" not in states
    diagnostics = {item["source"]: item for item in listed["diagnostics"]}
    assert diagnostics["bad.json"]["code"] == "INVALID_PLUGIN_ENTRYPOINT"
