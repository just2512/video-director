"""Legacy synthetic narration compatibility in dependency closure.

Historical FilmDocument migration wrote ``data-asset-id="narration"`` for
project-generated ``audio/narration.mp3``/``.wav``.  These regressions pin the
narrow, fail-closed compatibility rule in ``film_dependency_closure``: only the
exact legacy clip shape with a verified, redirect-free local project file is
resolved as a local dependency without inventing Catalog identity.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from video_director import film_dependency_closure as closure


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _film_html(*clips: str) -> str:
    body = "".join(clips)
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=64,height=64"></head>'
        f'<body><section id="t1" data-label="scene">{body}</section></body></html>'
    )


def _film_tracks(*clips: str) -> str:
    sections = "".join(
        f'<section id="t{index}" data-label="scene">{clip}</section>'
        for index, clip in enumerate(clips, 1)
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=64,height=64"></head>'
        f"<body>{sections}</body></html>"
    )


def _audio_clip(
    clip_id: str = "audio-1",
    *,
    src: str = "audio/narration.mp3#t=0,1",
    role: str | None = "narration",
    asset_id: str | None = "narration",
    tag: str = "audio",
) -> str:
    attrs = f'id="{clip_id}" src="{src}" at="0"'
    if role is not None:
        attrs += f' data-role="{role}"'
    if asset_id is not None:
        attrs += f' data-asset-id="{asset_id}"'
    return f"<{tag} {attrs}></{tag}>"


def _project(
    tmp_path: Path,
    monkeypatch,
    pid: str,
    clips: list[str],
    files: dict[str, bytes],
    *,
    separate_tracks: bool = False,
) -> tuple[Path, Path]:
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    root.mkdir(parents=True)
    film_text = _film_tracks(*clips) if separate_tracks else _film_html(*clips)
    _write(root, "film.html", film_text.encode("utf-8"))
    for rel, data in files.items():
        _write(root, rel, data)
    return storage, root


def _nodes(report: dict) -> dict[str, dict]:
    return {node["ref"]: node for node in report["nodes"]}


def _graph_nodes(report: dict) -> dict[str, dict]:
    return {node["id"]: node for node in report["asset_graph"]["nodes"]}


def _graph_edges(report: dict) -> set[tuple[str, str, str]]:
    return {
        (edge["from"], edge["relation"], edge["to"])
        for edge in report["asset_graph"]["edges"]
    }


def _closure_status(report: dict) -> str:
    from video_director import project_history
    return project_history._closure_status(report)


def _tree(storage: Path) -> dict[str, bytes]:
    return {
        path.relative_to(storage).as_posix(): path.read_bytes()
        for path in sorted(storage.rglob("*"))
        if path.is_file()
    }


def _make_directory_link(link: Path, target: Path) -> bool:
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, check=False,
        )
        return result.returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        return False


@pytest.mark.parametrize(("rel", "data"), [
    ("audio/narration.mp3", b"legacy-narration-mp3"),
    ("audio/narration.wav", b"legacy-narration-wav"),
])
def test_legacy_narration_present_local_file_resolves_complete(
        tmp_path, monkeypatch, rel, data):
    pid = f"p-legacy-narration-{Path(rel).suffix[1:]}"
    storage, _root = _project(
        tmp_path, monkeypatch, pid,
        [_audio_clip(src=f"{rel}#t=0,1.5")],
        {rel: data},
    )
    before = _tree(storage)

    first = closure.compute_dependency_closure(pid)
    second = closure.compute_dependency_closure(pid)

    assert json.dumps(first, sort_keys=True, ensure_ascii=False) == (
        json.dumps(second, sort_keys=True, ensure_ascii=False))
    assert _tree(storage) == before
    assert not (storage / "assets").exists()

    nodes = _nodes(first)
    assert nodes[rel]["status"] == "PRESENT"
    assert nodes[rel]["sha256"] == _sha(data)
    assert nodes[rel]["size_bytes"] == len(data)

    graph_nodes = _graph_nodes(first)
    file_node = graph_nodes[f"file:{rel}"]
    assert file_node["status"] == "PRESENT"
    assert file_node["sha256"] == _sha(data)
    assert file_node["storage_scope"] == "project"
    assert "asset:narration" not in graph_nodes
    assert "asset:narration" not in {item["ref"] for item in first["missing"]}
    assert "asset:narration" not in {item["ref"] for item in first["unresolved"]}
    assert "asset:narration" not in {
        item.get("node_id") for item in first["issues"]}
    assert ("clip:audio-1", "references", f"file:{rel}") in _graph_edges(first)
    assert not any(
        edge[1] == "references" and edge[2] == "asset:narration"
        for edge in _graph_edges(first)
    )
    assert first["missing"] == []
    assert first["unresolved"] == []
    assert first["issues"] == []
    assert _closure_status(first) == "COMPLETE"


def test_legacy_narration_missing_local_file_fails_closed(tmp_path, monkeypatch):
    pid = "p-legacy-narration-missing"
    _project(tmp_path, monkeypatch, pid, [_audio_clip()], {})

    report = closure.compute_dependency_closure(pid)
    nodes = _nodes(report)

    assert nodes["audio/narration.mp3"]["status"] == "MISSING"
    assert _graph_nodes(report)["file:audio/narration.mp3"]["status"] == "MISSING"
    assert any(item["ref"] == "audio/narration.mp3" for item in report["missing"])
    assert "asset:narration" in {item["ref"] for item in report["missing"]}
    assert _closure_status(report) == "MISSING_ASSETS"
    assert _closure_status(report) != "COMPLETE"


@pytest.mark.parametrize(("src", "files", "present_ref"), [
    ("../outside/audio/narration.mp3#t=0,1",
     {"audio/narration.mp3": b"local"}, None),
    ("assets/narration.mp3#t=0,1",
     {"audio/narration.mp3": b"real", "assets/narration.mp3": b"copy"},
     "assets/narration.mp3"),
    ("./audio/narration.mp3#t=0,1",
     {"audio/narration.mp3": b"local"}, None),
])
def test_legacy_narration_wrong_or_unsafe_src_fails_closed(
        tmp_path, monkeypatch, src, files, present_ref):
    pid = "p-legacy-bad-src"
    _project(tmp_path, monkeypatch, pid, [_audio_clip(src=src)], files)

    report = closure.compute_dependency_closure(pid)
    graph_nodes = _graph_nodes(report)

    assert graph_nodes["asset:narration"]["status"] == "CATALOG_ENTRY_MISSING"
    assert graph_nodes["asset:narration"]["reason"] == "CATALOG_ENTRY_MISSING"
    assert any(
        item.get("ref") == "asset:narration"
        and item.get("reason") == "CATALOG_ENTRY_MISSING"
        for item in report["missing"]
    )
    assert _closure_status(report) not in {"COMPLETE", "COMPLETE_WITH_EXTERNALS"}
    if present_ref is not None:
        assert _nodes(report)[present_ref]["status"] == "PRESENT"
    if src.startswith("assets/"):
        # A same-basename file elsewhere in the project is not guessed.
        assert "audio/narration.mp3" not in _nodes(report)


@pytest.mark.parametrize("src", [
    "C:/audio/narration.mp3#t=0,1",
    "audio\\narration.mp3#t=0,1",
])
def test_legacy_narration_absolute_or_backslash_src_fails_closed(
        tmp_path, monkeypatch, src):
    pid = "p-legacy-invalid-film-src"
    _project(
        tmp_path, monkeypatch, pid,
        [_audio_clip(src=src)],
        {"audio/narration.mp3": b"local"},
    )

    report = closure.compute_dependency_closure(pid)

    assert report["film"]["status"] == "PRESENT"
    assert _closure_status(report) not in {"COMPLETE", "COMPLETE_WITH_EXTERNALS"}
    assert "audio/narration.mp3" not in _nodes(report)
    assert report["unresolved"]
    assert "asset:narration" not in _graph_nodes(report)


@pytest.mark.parametrize(("clips", "files", "asset_id"), [
    ([_audio_clip(role="bgm")], {"audio/narration.mp3": b"local"}, "narration"),
    ([_audio_clip(asset_id="narration-other")],
     {"audio/narration.mp3": b"local"}, "narration-other"),
    ([_audio_clip(tag="video")], {"audio/narration.mp3": b"local"}, "narration"),
    ([_audio_clip(),
      _audio_clip(clip_id="audio-2", src="audio/narration.wav#t=0,1")],
     {"audio/narration.mp3": b"mp3", "audio/narration.wav": b"wav"},
     "narration"),
    ([_audio_clip(), _audio_clip(clip_id="audio-2", role="original")],
     {"audio/narration.mp3": b"mp3"}, "narration"),
])
def test_legacy_narration_role_id_or_clip_conflicts_fail_closed(
        tmp_path, monkeypatch, clips, files, asset_id):
    pid = "p-legacy-conflict"
    _project(
        tmp_path, monkeypatch, pid, clips, files,
        separate_tracks=len(clips) > 1,
    )

    report = closure.compute_dependency_closure(pid)
    graph_nodes = _graph_nodes(report)

    assert graph_nodes[f"asset:{asset_id}"]["status"] == "CATALOG_ENTRY_MISSING"
    assert any(
        item.get("asset_id") == asset_id
        and item.get("status") == "CATALOG_ENTRY_MISSING"
        for item in report["missing"]
    )
    assert _closure_status(report) not in {"COMPLETE", "COMPLETE_WITH_EXTERNALS"}


def test_legacy_narration_non_regular_file_fails_closed(tmp_path, monkeypatch):
    pid = "p-legacy-narration-dir"
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    (root / "audio" / "narration.mp3").mkdir(parents=True)
    _write(root, "film.html", _film_html(_audio_clip()).encode("utf-8"))

    report = closure.compute_dependency_closure(pid)
    node = _nodes(report)["audio/narration.mp3"]

    assert node["status"] == "INVALID"
    assert node["reason"] == "UNSAFE_PATH_NOT_REGULAR"
    assert node["sha256"] is None
    assert any(
        item.get("ref") == "audio/narration.mp3"
        and item.get("reason") == "UNSAFE_PATH_NOT_REGULAR"
        for item in report["unresolved"]
    )
    assert _graph_nodes(report)["file:audio/narration.mp3"]["status"] == "UNSAFE_PATH"
    assert _closure_status(report) not in {"COMPLETE", "COMPLETE_WITH_EXTERNALS"}


@pytest.mark.parametrize("target_scope", ["external", "internal"])
def test_legacy_narration_directory_link_reparse_fails_closed(
        tmp_path, monkeypatch, target_scope):
    pid = f"p-legacy-narration-link-{target_scope}"
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    root.mkdir(parents=True)
    _write(root, "film.html", _film_html(_audio_clip()).encode("utf-8"))
    target = (
        tmp_path / "external-audio"
        if target_scope == "external"
        else root / "real-audio"
    )
    _write(target, "narration.mp3", b"linked-narration")
    assert _make_directory_link(root / "audio", target)

    report = closure.compute_dependency_closure(pid)
    node = _nodes(report)["audio/narration.mp3"]

    assert node["status"] == "INVALID"
    assert node["reason"] == "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    assert node["sha256"] is None
    assert any(
        item.get("ref") == "audio/narration.mp3"
        and item.get("reason") == "UNSAFE_PATH_SYMLINK_OR_REPARSE"
        for item in report["unresolved"]
    )
    file_node = _graph_nodes(report)["file:audio/narration.mp3"]
    assert file_node["status"] == "UNSAFE_PATH"
    assert file_node["sha256"] is None
    assert _graph_nodes(report)["asset:narration"]["status"] == "CATALOG_ENTRY_MISSING"
    assert _closure_status(report) not in {"COMPLETE", "COMPLETE_WITH_EXTERNALS"}


def test_modern_narration_without_asset_id_is_unchanged(tmp_path, monkeypatch):
    pid = "p-modern-narration"
    _storage, root = _project(
        tmp_path, monkeypatch, pid,
        [_audio_clip(asset_id=None)],
        {"audio/narration.mp3": b"modern-narration"},
    )

    report = closure.compute_dependency_closure(pid)
    assert _nodes(report)["audio/narration.mp3"]["status"] == "PRESENT"
    assert "asset:narration" not in _graph_nodes(report)
    assert ("clip:audio-1", "references", "file:audio/narration.mp3") in (
        _graph_edges(report))
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert _closure_status(report) == "COMPLETE"

    (root / "audio/narration.mp3").unlink()
    gone = closure.compute_dependency_closure(pid)
    assert _nodes(gone)["audio/narration.mp3"]["status"] == "MISSING"
    assert _closure_status(gone) == "MISSING_ASSETS"


def test_unknown_asset_id_keeps_catalog_entry_missing_semantics(
        tmp_path, monkeypatch):
    pid = "p-unknown-audio-asset"
    _project(
        tmp_path, monkeypatch, pid,
        [_audio_clip(
            clip_id="audio-9",
            role="narration",
            asset_id="library-audio-unregistered",
        )],
        {"audio/narration.mp3": b"local"},
    )

    report = closure.compute_dependency_closure(pid)
    graph_nodes = _graph_nodes(report)
    asset = graph_nodes["asset:library-audio-unregistered"]

    assert asset["status"] == "CATALOG_ENTRY_MISSING"
    assert asset["reason"] == "CATALOG_ENTRY_MISSING"
    assert asset["storage_scope"] == "unknown"
    assert "asset:narration" not in graph_nodes
    assert any(
        item.get("ref") == "asset:library-audio-unregistered"
        and item.get("reason") == "CATALOG_ENTRY_MISSING"
        for item in report["missing"]
    )
    assert any(
        item.get("ref") == "<missing-dependencies>"
        and item.get("reason") == "ASSET_DEPENDENCY_MISSING"
        for item in report["unresolved"]
    )
    assert _closure_status(report) == "MISSING_ASSETS"


def test_registered_narration_identity_is_not_shadowed(tmp_path, monkeypatch):
    pid = "p-registered-narration"
    _storage, root = _project(
        tmp_path, monkeypatch, pid,
        [_audio_clip()],
        {"audio/narration.mp3": b"local-narration"},
    )
    _write(root, "assets/manifest.json", json.dumps([{
        "id": "narration",
        "type": "audio",
        "file": "assets/registered.wav",
        "sha256": _sha(b"registered"),
    }]).encode("utf-8"))

    report = closure.compute_dependency_closure(pid)
    graph_nodes = _graph_nodes(report)

    asset = graph_nodes["asset:narration"]
    assert asset["status"] == "MISSING"
    assert asset["reason"] == "PROJECT_FILE_MISSING"
    assert _nodes(report)["audio/narration.mp3"]["status"] == "PRESENT"
    assert _closure_status(report) != "COMPLETE"
