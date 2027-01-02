"""Project-local plugin manifest discovery contracts.

Local manifests live under ``<project>/.video-director/plugins/*.json`` and
use the same strict schema/capability contract as built-in manifests.  They
are read-only metadata: no plugin code is imported or executed and film.html
is never touched.
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from video_director.plugin_host import manifest as plugin_manifest
from video_director.plugin_host.manifest import (
    MAX_LOCAL_MANIFESTS,
    MAX_MANIFEST_BYTES,
)
from video_director.plugin_host.registry import PluginHost, PluginHostError
from video_director.plugin_host.state import (
    PLUGIN_STATE_REF,
    PluginStateError,
    local_plugin_manifest_dir,
)

BUILTIN_IDS = [
    "video-director.color",
    "video-director.edit",
    "video-director.history",
    "video-director.screening",
]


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


def _plugins_dir(project: Path) -> Path:
    return project / ".video-director" / "plugins"


def _write_local(project: Path, filename: str, payload) -> Path:
    plugins = _plugins_dir(project)
    plugins.mkdir(parents=True, exist_ok=True)
    path = plugins / filename
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    elif isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _make_dir_link(link: Path, target: Path) -> None:
    """Create a real Windows junction (or a POSIX directory symlink)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=False, capture_output=True, text=True,
        )
        if result.returncode != 0:
            pytest.skip(
                "无法创建 Windows junction："
                + (result.stderr or result.stdout).strip())
    else:
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"无法创建目录符号链接：{exc}")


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


def test_discover_local_manifests_handles_none_missing_and_non_directory(tmp_path):
    assert plugin_manifest.discover_local_manifests(None) == ([], [])
    assert plugin_manifest.discover_local_manifests(
        tmp_path / "missing") == ([], [])
    a_file = tmp_path / "file.txt"
    a_file.write_text("x", encoding="utf-8")
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.discover_local_manifests(a_file)
    assert excinfo.value.code == "PLUGIN_DISCOVERY_FAILED"
    assert str(a_file) not in str(excinfo.value)


def test_missing_local_dirs_are_normal_and_read_only(project):
    film_before = (project / "film.html").read_bytes()
    first = PluginHost().list_plugins("p1")
    assert [item["id"] for item in first["plugins"]] == BUILTIN_IDS
    assert first["diagnostics"] == []
    assert not (project / ".video-director").exists()
    assert local_plugin_manifest_dir("p1") is None
    assert (project / "film.html").read_bytes() == film_before

    (project / ".video-director").mkdir()
    second = PluginHost().list_plugins("p1")
    assert [item["id"] for item in second["plugins"]] == BUILTIN_IDS
    assert second["diagnostics"] == []
    assert not _plugins_dir(project).exists()
    assert local_plugin_manifest_dir("p1") is None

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
    assert (project / "film.html").read_bytes() == film_before


def test_valid_local_plugin_is_listed_sorted_and_toggled_without_touching_film(project):
    film_path = project / "film.html"
    film_before = film_path.read_bytes()
    _write_local(project, "b.json", _manifest(
        id="video-director.zeta", entrypoint="studio/workbenches/zeta"))
    _write_local(project, "a.json", _manifest(
        id="video-director.alpha", entrypoint="extensions/alpha"))
    plugins_dir = _plugins_dir(project)
    (plugins_dir / "notes.txt").write_text("ignored", encoding="utf-8")
    (plugins_dir / "nested").mkdir()
    (plugins_dir / "nested" / "hidden.json").write_text(
        "{not json", encoding="utf-8")
    alpha_before = (plugins_dir / "a.json").read_bytes()

    host = PluginHost()
    first = host.list_plugins("p1")
    second = host.list_plugins("p1")
    assert first == second
    assert first["diagnostics"] == []
    expected_ids = [
        "video-director.alpha",
        "video-director.color",
        "video-director.edit",
        "video-director.history",
        "video-director.screening",
        "video-director.zeta",
    ]
    assert [item["id"] for item in first["plugins"]] == expected_ids
    by_id = {item["id"]: item for item in first["plugins"]}
    assert all("source" not in by_id[plugin_id] for plugin_id in BUILTIN_IDS)
    alpha = by_id["video-director.alpha"]
    assert alpha["source"] == "project"
    assert alpha["entrypoint"] == "extensions/alpha"
    assert alpha["api_version"] == "1"
    assert alpha["capabilities"] == ["film.edit.timeline.read"]
    assert alpha["permissions"] == {
        "project_read": True, "project_write": False, "network": False,
    }
    assert alpha["state"] == "enabled"
    assert by_id["video-director.zeta"]["source"] == "project"

    disabled = host.disable("p1", "video-director.zeta")
    states = {item["id"]: item["state"] for item in disabled["plugins"]}
    assert states["video-director.zeta"] == "disabled"
    assert states["video-director.alpha"] == "enabled"
    stored = json.loads(
        (project / PLUGIN_STATE_REF).read_text(encoding="utf-8"))
    assert stored == {
        "schema": "video-director-plugin-state/1",
        "disabled": ["video-director.zeta"],
    }
    assert film_path.read_bytes() == film_before
    assert (plugins_dir / "a.json").read_bytes() == alpha_before

    enabled = host.enable("p1", "video-director.zeta")
    assert all(item["state"] == "enabled" for item in enabled["plugins"])
    assert json.loads(
        (project / PLUGIN_STATE_REF).read_text(encoding="utf-8")
    )["disabled"] == []
    assert film_path.read_bytes() == film_before
    assert (plugins_dir / "a.json").read_bytes() == alpha_before


def test_duplicate_builtin_and_local_ids_become_diagnostics(project):
    film_before = (project / "film.html").read_bytes()
    _write_local(project, "a-builtin-dup.json", _manifest(
        id="video-director.color"))
    _write_local(project, "b-local.json", _manifest(
        id="video-director.dup", entrypoint="extensions/dup"))
    _write_local(project, "c-local-dup.json", _manifest(
        id="video-director.dup", entrypoint="extensions/other"))

    result = PluginHost().list_plugins("p1")
    ids = [item["id"] for item in result["plugins"]]
    assert ids == [
        "video-director.color",
        "video-director.dup",
        "video-director.edit",
        "video-director.history",
        "video-director.screening",
    ]
    by_id = {item["id"]: item for item in result["plugins"]}
    assert "source" not in by_id["video-director.color"]
    assert by_id["video-director.dup"]["source"] == "project"
    assert by_id["video-director.dup"]["entrypoint"] == "extensions/dup"

    by_source = {item["source"]: item for item in result["diagnostics"]}
    assert set(by_source) == {"a-builtin-dup.json", "c-local-dup.json"}
    for source, plugin_id in (
        ("a-builtin-dup.json", "video-director.color"),
        ("c-local-dup.json", "video-director.dup"),
    ):
        assert by_source[source]["code"] == "DUPLICATE_PLUGIN_ID"
        assert by_source[source]["plugin_id"] == plugin_id
        assert by_source[source]["origin"] == "project"
    assert "内置插件" in by_source["a-builtin-dup.json"]["reason"]
    assert "b-local.json" in by_source["c-local-dup.json"]["reason"]

    disabled = PluginHost().disable("p1", "video-director.color")
    states = {item["id"]: item["state"] for item in disabled["plugins"]}
    assert states["video-director.color"] == "disabled"
    assert states["video-director.dup"] == "enabled"
    disabled_local = PluginHost().disable("p1", "video-director.dup")
    states = {item["id"]: item["state"] for item in disabled_local["plugins"]}
    assert states["video-director.dup"] == "disabled"
    stored = json.loads(
        (project / PLUGIN_STATE_REF).read_text(encoding="utf-8"))
    assert stored["disabled"] == [
        "video-director.color", "video-director.dup",
    ]
    assert (project / "film.html").read_bytes() == film_before

    with pytest.raises(PluginHostError) as excinfo:
        PluginHost().enable("p1", "video-director.missing")
    assert excinfo.value.code == "UNKNOWN_PLUGIN"


def test_custom_builtin_dir_reserves_builtin_ids_against_local_duplicates(
    project, tmp_path,
):
    builtin = tmp_path / "custom-builtin"
    builtin.mkdir()
    (builtin / "demo.json").write_text(
        json.dumps(_manifest(id="video-director.demo")), encoding="utf-8")
    (builtin / "future.json").write_text(
        json.dumps(_manifest(id="video-director.future", api_version="9")),
        encoding="utf-8")
    _write_local(project, "dup.json", _manifest(id="video-director.demo"))
    _write_local(project, "future-local.json", _manifest(
        id="video-director.future", entrypoint="extensions/future"))
    _write_local(project, "local.json", _manifest(
        id="video-director.local", entrypoint="extensions/local"))

    result = PluginHost(builtin_dir=builtin).list_plugins("p1")
    assert [item["id"] for item in result["plugins"]] == [
        "video-director.demo", "video-director.local",
    ]
    by_id = {item["id"]: item for item in result["plugins"]}
    assert "source" not in by_id["video-director.demo"]
    assert by_id["video-director.local"]["source"] == "project"
    by_source = {item["source"]: item for item in result["diagnostics"]}
    assert set(by_source) == {
        "dup.json", "future-local.json", "future.json",
    }
    assert by_source["dup.json"]["plugin_id"] == "video-director.demo"
    assert by_source["dup.json"]["code"] == "DUPLICATE_PLUGIN_ID"
    assert by_source["dup.json"]["origin"] == "project"
    assert by_source["future.json"]["plugin_id"] == "video-director.future"
    assert by_source["future.json"]["code"] == "UNSUPPORTED_PLUGIN_API_VERSION"
    assert "origin" not in by_source["future.json"]
    assert by_source["future-local.json"]["plugin_id"] == "video-director.future"
    assert by_source["future-local.json"]["code"] == "DUPLICATE_PLUGIN_ID"
    assert by_source["future-local.json"]["origin"] == "project"


def test_invalid_local_manifests_become_fixed_diagnostics_without_paths(
    project, tmp_path,
):
    plugins = _plugins_dir(project)
    plugins.mkdir(parents=True)
    bad_payloads = {
        "01-extra.json": _manifest(
            id="video-director.extra", unexpected=True),
        "02-missing.json": {
            key: value
            for key, value in _manifest(id="video-director.missing").items()
            if key != "version"
        },
        "03-id.json": _manifest(id="Bad ID"),
        "04-version.json": _manifest(
            id="video-director.version", version="1.0"),
        "05-api.json": _manifest(
            id="video-director.api", api_version="9"),
        "06-type.json": _manifest(id="video-director.type", type="gui"),
        "07-entry.json": _manifest(
            id="video-director.entry", entrypoint="../escape"),
        "08-cap.json": _manifest(
            id="video-director.cap",
            capabilities=["film.unknown.capability"]),
        "09-perm.json": _manifest(
            id="video-director.perm", permissions={"project_read": "yes"}),
        "10-perm-extra.json": _manifest(
            id="video-director.perm-extra", permissions={"admin": True}),
    }
    expected = {
        "01-extra.json": "INVALID_PLUGIN_MANIFEST",
        "02-missing.json": "INVALID_PLUGIN_MANIFEST",
        "03-id.json": "INVALID_PLUGIN_ID",
        "04-version.json": "INVALID_PLUGIN_VERSION",
        "05-api.json": "UNSUPPORTED_PLUGIN_API_VERSION",
        "06-type.json": "INVALID_PLUGIN_TYPE",
        "07-entry.json": "INVALID_PLUGIN_ENTRYPOINT",
        "08-cap.json": "UNSUPPORTED_PLUGIN_CAPABILITY",
        "09-perm.json": "INVALID_PLUGIN_PERMISSIONS",
        "10-perm-extra.json": "INVALID_PLUGIN_PERMISSIONS",
    }
    for name, payload in bad_payloads.items():
        (plugins / name).write_text(
            json.dumps(payload), encoding="utf-8")
    (plugins / "11-json.json").write_text(
        '{"id": "video-director.raw", SECRET_RAW_MARKER', encoding="utf-8")
    (plugins / "12-utf8.json").write_bytes(b"\xff\xfe")
    (plugins / "13-oversize.json").write_bytes(
        b'{"pad": "' + b"x" * MAX_MANIFEST_BYTES + b'"}')
    (plugins / "14-dir.json").mkdir()
    (plugins / "15-good.json").write_text(json.dumps(_manifest(
        id="video-director.good", entrypoint="studio/workbenches/custom",
    )), encoding="utf-8")
    expected.update({
        "11-json.json": "INVALID_PLUGIN_MANIFEST",
        "12-utf8.json": "INVALID_PLUGIN_MANIFEST",
        "13-oversize.json": "PLUGIN_MANIFEST_TOO_LARGE",
        "14-dir.json": "UNSAFE_PLUGIN_MANIFEST",
    })

    result = PluginHost().list_plugins("p1")
    assert [item["id"] for item in result["plugins"]] == [
        "video-director.color",
        "video-director.edit",
        "video-director.good",
        "video-director.history",
        "video-director.screening",
    ]
    good = next(
        item for item in result["plugins"] if item["id"] == "video-director.good")
    assert good["source"] == "project"
    assert good["entrypoint"] == "studio/workbenches/custom"

    by_source = {item["source"]: item for item in result["diagnostics"]}
    assert set(by_source) == set(expected)
    for source, code in expected.items():
        assert by_source[source]["code"] == code
        assert by_source[source]["origin"] == "project"
    assert by_source["05-api.json"]["plugin_id"] == "video-director.api"
    assert "API 版本" in by_source["05-api.json"]["reason"]
    serialized = json.dumps(result["diagnostics"], ensure_ascii=False)
    assert str(tmp_path) not in serialized
    assert str(project) not in serialized
    assert "SECRET_RAW_MARKER" not in serialized
    assert "x" * 32 not in serialized

    with pytest.raises(PluginHostError) as excinfo:
        PluginHost().enable("p1", "video-director.api")
    assert excinfo.value.code == "PLUGIN_INCOMPATIBLE"
    assert "API 版本" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)
    assert not (project / PLUGIN_STATE_REF).exists()


def test_video_director_reparse_dir_fails_closed(project, tmp_path):
    outside = tmp_path / "outside-video-director"
    (outside / "plugins").mkdir(parents=True)
    (outside / "plugins" / "escape.json").write_text(
        json.dumps(_manifest(id="video-director.escape")), encoding="utf-8")
    film_before = (project / "film.html").read_bytes()
    _make_dir_link(project / ".video-director", outside)

    with pytest.raises(PluginStateError) as excinfo:
        local_plugin_manifest_dir("p1")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"
    assert str(tmp_path) not in str(excinfo.value)

    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_STATE_UNSAFE"
    assert str(tmp_path) not in str(excinfo.value)
    assert (project / "film.html").read_bytes() == film_before
    assert not (project / PLUGIN_STATE_REF).exists()


def test_plugins_reparse_dir_fails_closed(project, tmp_path):
    outside = tmp_path / "outside-plugins"
    outside.mkdir()
    (outside / "escape.json").write_text(
        json.dumps(_manifest(id="video-director.escape")), encoding="utf-8")
    (project / ".video-director").mkdir()
    _make_dir_link(_plugins_dir(project), outside)

    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"
    assert str(tmp_path) not in str(excinfo.value)

    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().enable("p1", "video-director.color")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"
    assert not (project / PLUGIN_STATE_REF).exists()


def test_non_directory_video_director_fails_closed(project):
    (project / ".video-director").write_text("not a directory", encoding="utf-8")
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_STATE_UNSAFE"
    assert str(project) not in str(excinfo.value)


def test_plugins_path_as_file_fails_closed(project):
    video_dir = project / ".video-director"
    video_dir.mkdir()
    (video_dir / "plugins").write_text("not a directory", encoding="utf-8")
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"
    assert "not a directory" not in str(excinfo.value)
    assert str(project) not in str(excinfo.value)


def test_manifest_entry_junction_is_rejected_without_following(project, tmp_path):
    outside = tmp_path / "outside-manifest-target"
    outside.mkdir()
    (outside / "hidden.json").write_text(
        json.dumps(_manifest(id="video-director.hidden")), encoding="utf-8")
    plugins = _plugins_dir(project)
    plugins.mkdir(parents=True)
    _make_dir_link(plugins / "evil.json", outside)
    (plugins / "good.json").write_text(json.dumps(_manifest(
        id="video-director.good", entrypoint="extensions/good",
    )), encoding="utf-8")

    result = PluginHost().list_plugins("p1")
    assert [item["id"] for item in result["plugins"]] == [
        "video-director.color",
        "video-director.edit",
        "video-director.good",
        "video-director.history",
        "video-director.screening",
    ]
    diagnostics = [
        item for item in result["diagnostics"] if item["source"] == "evil.json"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["code"] == "UNSAFE_PLUGIN_MANIFEST"
    assert diagnostics[0]["plugin_id"] is None
    assert diagnostics[0]["origin"] == "project"
    serialized = json.dumps(result["diagnostics"], ensure_ascii=False)
    assert str(tmp_path) not in serialized
    assert "hidden.json" not in serialized


def test_manifest_file_symlink_is_rejected_when_supported(project, tmp_path):
    outside = tmp_path / "outside-link-target.json"
    outside.write_text(
        json.dumps(_manifest(id="video-director.linked")), encoding="utf-8")
    plugins = _plugins_dir(project)
    plugins.mkdir(parents=True)
    link = plugins / "linked.json"
    try:
        os.symlink(outside, link)
    except OSError as exc:
        pytest.skip(
            f"当前环境不允许创建文件符号链接（Windows 需要开发者模式或权限）：{exc}")

    result = PluginHost().list_plugins("p1")
    assert "video-director.linked" not in [
        item["id"] for item in result["plugins"]]
    diagnostics = [
        item for item in result["diagnostics"] if item["source"] == "linked.json"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["code"] == "UNSAFE_PLUGIN_MANIFEST"
    assert diagnostics[0]["origin"] == "project"
    serialized = json.dumps(result["diagnostics"], ensure_ascii=False)
    assert str(tmp_path) not in serialized


def test_unreadable_local_directory_fails_closed(project, monkeypatch):
    _plugins_dir(project).mkdir(parents=True)
    original_iterdir = Path.iterdir

    def denied_iterdir(self):
        if self.name == "plugins" and self.parent.name == ".video-director":
            raise PermissionError("denied " + str(self))
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", denied_iterdir)
    with pytest.raises(PluginHostError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_DISCOVERY_FAILED"
    assert str(project) not in str(excinfo.value)


def test_unverifiable_local_directory_fails_closed(project, monkeypatch):
    _plugins_dir(project).mkdir(parents=True)
    original_lstat = Path.lstat

    def denied_lstat(self):
        if self.name == "plugins" and self.parent.name == ".video-director":
            raise PermissionError("denied " + str(self))
        return original_lstat(self)

    monkeypatch.setattr(Path, "lstat", denied_lstat)
    with pytest.raises(PluginStateError) as excinfo:
        PluginHost().list_plugins("p1")
    assert excinfo.value.code == "PLUGIN_PATH_UNSAFE"
    assert str(project) not in str(excinfo.value)


def test_local_manifest_count_limit_is_enforced_deterministically(project):
    plugins = _plugins_dir(project)
    plugins.mkdir(parents=True)
    for index in range(MAX_LOCAL_MANIFESTS):
        (plugins / f"m-{index:03d}.json").write_text(json.dumps(_manifest(
            id=f"video-director.local-{index:03d}",
            entrypoint=f"extensions/local-{index:03d}",
        )), encoding="utf-8")
    (plugins / f"m-{MAX_LOCAL_MANIFESTS:03d}.json").write_text(
        "{not json", encoding="utf-8")
    (plugins / f"m-{MAX_LOCAL_MANIFESTS + 1:03d}.json").write_text(
        json.dumps(_manifest(
            id="video-director.local-extra", entrypoint="extensions/extra",
        )), encoding="utf-8")
    (plugins / "notes.txt").write_text("ignored", encoding="utf-8")

    first = PluginHost().list_plugins("p1")
    second = PluginHost().list_plugins("p1")
    assert first == second
    local_ids = [
        item["id"] for item in first["plugins"]
        if item.get("source") == "project"
    ]
    assert local_ids == sorted(
        f"video-director.local-{index:03d}"
        for index in range(MAX_LOCAL_MANIFESTS)
    )
    assert len(first["diagnostics"]) == 1
    diagnostic = first["diagnostics"][0]
    assert diagnostic["code"] == "PLUGIN_MANIFEST_LIMIT_EXCEEDED"
    assert diagnostic["origin"] == "project"
    assert diagnostic["source"] == f"m-{MAX_LOCAL_MANIFESTS:03d}.json"
    assert diagnostic["plugin_id"] is None
    assert str(MAX_LOCAL_MANIFESTS) in diagnostic["reason"]
    assert str(project) not in json.dumps(diagnostic, ensure_ascii=False)


def _http_request(port: int, method: str, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_plugins_api_exposes_local_plugins_and_diagnostics(project):
    _write_local(project, "local.json", _manifest(
        id="video-director.local", entrypoint="extensions/local"))
    _write_local(project, "bad.json", _manifest(
        id="video-director.bad", api_version="9"))
    film_before = (project / "film.html").read_bytes()

    import webui.server as web_server
    web_server = importlib.reload(web_server)
    storage = project.parent
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        path = "/api/editor/film/plugins?project_id=p1"
        status, result = _http_request(port, "GET", path)
        assert status == 200, result
        by_id = {item["id"]: item for item in result["plugins"]}
        assert by_id["video-director.local"]["source"] == "project"
        assert by_id["video-director.local"]["state"] == "enabled"
        diagnostics = {item["source"]: item for item in result["diagnostics"]}
        assert diagnostics["bad.json"]["code"] == "UNSUPPORTED_PLUGIN_API_VERSION"
        assert diagnostics["bad.json"]["origin"] == "project"

        status, result = _http_request(
            port, "POST", "/api/editor/film/plugins",
            {
                "project_id": "p1",
                "plugin_id": "video-director.local",
                "action": "disable",
            },
        )
        assert status == 200, result
        by_id = {item["id"]: item for item in result["plugins"]}
        assert by_id["video-director.local"]["state"] == "disabled"
        assert (project / "film.html").read_bytes() == film_before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
