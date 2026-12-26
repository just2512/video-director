from __future__ import annotations

import json

import pytest

from video_director.plugin_host import manifest as plugin_manifest


def _valid(**overrides):
    payload = {
        "id": "video-director.color",
        "version": "1.0.0",
        "api_version": "1",
        "type": "workbench",
        "entrypoint": "studio/workbenches/color",
        "capabilities": [
            "film.grade.read", "film.grade.preview", "film.grade.apply",
        ],
        "permissions": {
            "project_read": True, "project_write": False, "network": False,
        },
    }
    payload.update(overrides)
    return payload


def test_valid_manifest_normalizes_and_defaults_permissions_to_deny():
    payload = _valid(permissions={"project_read": True})
    result = plugin_manifest.validate_manifest(payload)
    assert result["id"] == "video-director.color"
    assert result["version"] == "1.0.0"
    assert result["api_version"] == "1"
    assert result["type"] == "workbench"
    assert result["entrypoint"] == "studio/workbenches/color"
    assert result["capabilities"] == [
        "film.grade.read", "film.grade.preview", "film.grade.apply",
    ]
    assert result["permissions"] == {
        "project_read": True, "project_write": False, "network": False,
    }


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda p: p.pop("version"), "INVALID_PLUGIN_MANIFEST"),
        (lambda p: p.update({"extra": True}), "INVALID_PLUGIN_MANIFEST"),
        (lambda p: p.update({"id": "UPPER.id"}), "INVALID_PLUGIN_ID"),
        (lambda p: p.update({"id": "ab"}), "INVALID_PLUGIN_ID"),
        (lambda p: p.update({"version": "1.0"}), "INVALID_PLUGIN_VERSION"),
        (lambda p: p.update({"version": 1.0}), "INVALID_PLUGIN_VERSION"),
        (lambda p: p.update({"api_version": "9"}), "UNSUPPORTED_PLUGIN_API_VERSION"),
        (lambda p: p.update({"api_version": 1}), "UNSUPPORTED_PLUGIN_API_VERSION"),
        (lambda p: p.update({"type": "gui"}), "INVALID_PLUGIN_TYPE"),
        (lambda p: p.update({"entrypoint": "/abs/path"}), "INVALID_PLUGIN_ENTRYPOINT"),
        (lambda p: p.update({"entrypoint": "../escape"}), "INVALID_PLUGIN_ENTRYPOINT"),
        (lambda p: p.update({"entrypoint": "studio\\x"}), "INVALID_PLUGIN_ENTRYPOINT"),
        (lambda p: p.update({"entrypoint": "studio/x:stream"}), "INVALID_PLUGIN_ENTRYPOINT"),
        (lambda p: p.update({"entrypoint": ""}), "INVALID_PLUGIN_ENTRYPOINT"),
        (lambda p: p.update({"entrypoint": "a/b/c/d/e"}), "INVALID_PLUGIN_ENTRYPOINT"),
        (lambda p: p.update({"capabilities": []}), "INVALID_PLUGIN_CAPABILITIES"),
        (lambda p: p.update({"capabilities": "film.grade.read"}), "INVALID_PLUGIN_CAPABILITIES"),
        (lambda p: p.update({"capabilities": ["film.grade.read", "film.grade.read"]}), "INVALID_PLUGIN_CAPABILITIES"),
        (lambda p: p.update({"capabilities": ["Bad"]}), "INVALID_PLUGIN_CAPABILITIES"),
        (lambda p: p.update({"capabilities": ["film.unknown.capability"]}), "UNSUPPORTED_PLUGIN_CAPABILITY"),
        (lambda p: p.update({"permissions": []}), "INVALID_PLUGIN_PERMISSIONS"),
        (lambda p: p.update({"permissions": {"project_read": "yes"}}), "INVALID_PLUGIN_PERMISSIONS"),
        (lambda p: p.update({"permissions": {"admin": True}}), "INVALID_PLUGIN_PERMISSIONS"),
        (lambda p: p.update({"permissions": {"network": 1}}), "INVALID_PLUGIN_PERMISSIONS"),
    ],
)
def test_invalid_manifest_rejected_with_stable_code(mutate, code):
    payload = _valid()
    mutate(payload)
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.validate_manifest(payload)
    assert excinfo.value.code == code
    assert str(excinfo.value)


def test_non_object_manifest_rejected():
    for payload in ([], "manifest", None, 3):
        with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
            plugin_manifest.validate_manifest(payload)
        assert excinfo.value.code == "INVALID_PLUGIN_MANIFEST"


def test_unsupported_api_version_message_is_readable():
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.validate_manifest(_valid(api_version="9"))
    assert excinfo.value.code == "UNSUPPORTED_PLUGIN_API_VERSION"
    assert "9" in str(excinfo.value)
    assert plugin_manifest.SUPPORTED_API_VERSION in str(excinfo.value)


def test_load_manifest_file_roundtrip(tmp_path):
    path = tmp_path / "plugin.json"
    path.write_text(json.dumps(_valid()), encoding="utf-8")
    result = plugin_manifest.load_manifest_file(path)
    assert result == plugin_manifest.validate_manifest(_valid())


def test_load_manifest_file_rejects_bad_bytes_and_oversize(tmp_path):
    bad_utf8 = tmp_path / "bad-utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.load_manifest_file(bad_utf8)
    assert excinfo.value.code == "INVALID_PLUGIN_MANIFEST"

    bad_json = tmp_path / "bad-json.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.load_manifest_file(bad_json)
    assert excinfo.value.code == "INVALID_PLUGIN_MANIFEST"

    oversize = tmp_path / "oversize.json"
    oversize.write_bytes(b"{" + b" " * plugin_manifest.MAX_MANIFEST_BYTES + b"}")
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.load_manifest_file(oversize)
    assert excinfo.value.code == "PLUGIN_MANIFEST_TOO_LARGE"

    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.load_manifest_file(tmp_path / "missing.json")
    assert excinfo.value.code == "PLUGIN_MANIFEST_UNREADABLE"

    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.load_manifest_file(tmp_path)
    assert excinfo.value.code == "UNSAFE_PLUGIN_MANIFEST"


def test_discover_reports_invalid_incompatible_and_duplicate_manifests(tmp_path):
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    (builtin / "a-good.json").write_text(
        json.dumps(_valid(id="video-director.good")), encoding="utf-8")
    (builtin / "b-unsupported.json").write_text(
        json.dumps(_valid(id="video-director.future", api_version="9")),
        encoding="utf-8")
    (builtin / "c-dup-1.json").write_text(
        json.dumps(_valid(id="video-director.dup")), encoding="utf-8")
    (builtin / "c-dup-2.json").write_text(
        json.dumps(_valid(id="video-director.dup")), encoding="utf-8")
    (builtin / "d-broken.json").write_text("{oops", encoding="utf-8")
    (builtin / "notes.txt").write_text("ignored", encoding="utf-8")

    manifests, diagnostics = plugin_manifest.discover_manifests(builtin)

    assert [item["id"] for item in manifests] == [
        "video-director.good", "video-director.dup",
    ]
    by_code = {item["code"]: item for item in diagnostics}
    assert set(by_code) == {
        "UNSUPPORTED_PLUGIN_API_VERSION", "DUPLICATE_PLUGIN_ID",
        "INVALID_PLUGIN_MANIFEST",
    }
    assert by_code["UNSUPPORTED_PLUGIN_API_VERSION"]["plugin_id"] == "video-director.future"
    assert "9" in by_code["UNSUPPORTED_PLUGIN_API_VERSION"]["reason"]
    assert by_code["DUPLICATE_PLUGIN_ID"]["plugin_id"] == "video-director.dup"
    assert by_code["INVALID_PLUGIN_MANIFEST"]["source"] == "d-broken.json"
    serialized = json.dumps(diagnostics, ensure_ascii=False)
    assert str(tmp_path) not in serialized
    assert "notes.txt" not in serialized


def test_discover_rejects_missing_or_non_directory_root(tmp_path):
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.discover_manifests(tmp_path / "missing")
    assert excinfo.value.code == "PLUGIN_DISCOVERY_FAILED"

    a_file = tmp_path / "file.txt"
    a_file.write_text("x", encoding="utf-8")
    with pytest.raises(plugin_manifest.PluginManifestError) as excinfo:
        plugin_manifest.discover_manifests(a_file)
    assert excinfo.value.code == "PLUGIN_DISCOVERY_FAILED"


def test_bundled_builtin_manifests_are_valid_and_compatible():
    manifests, diagnostics = plugin_manifest.discover_manifests()
    assert diagnostics == []
    assert [item["id"] for item in manifests] == [
        "video-director.color",
        "video-director.edit",
        "video-director.history",
        "video-director.screening",
    ]
    for item in manifests:
        assert item["type"] == "workbench"
        assert item["api_version"] == plugin_manifest.SUPPORTED_API_VERSION
        assert item["permissions"]["network"] is False
        assert item["permissions"]["project_read"] is True
        assert set(item["capabilities"]) <= plugin_manifest.HOST_CAPABILITIES
