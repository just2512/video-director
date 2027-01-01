from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from video_director import film_document as fd
from video_director import project_review_state as review_state
from video_director.models import CompositionIR
from video_director.film_dependency_closure import (
    REVIEW_STATE_REF,
    compute_dependency_closure,
)


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _project(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    root.mkdir(parents=True)
    film = (
        b"<html><head></head><body><section>"
        b'<iframe src="scenes/a.html"></iframe>'
        b'<video src="media/clip.mp4"></video>'
        b'<img src="https://cdn.example.com/x.png">'
        b'<img src="../../secret.png">'
        b'<script src="render/preview.js"></script>'
        b'<link rel="x" href=".git/config">'
        b"</section></body></html>"
    )
    _write(root, "film.html", film)
    _write(
        root,
        "scenes/a.html",
        b'<html><link href="../css/a.css"><script src="../js/app.js"></script>'
        b'<img src="../img/pic.png"><img src="../img/dup.png">'
        b'<img src="../img/missing.png"></html>',
    )
    _write(root, "css/a.css", b'@import "b.css"; .x{background:url("../fonts/f.woff2")}')
    _write(root, "css/b.css", b'.y{background:url("../img/bg.png")}')
    _write(root, "js/app.js", b'import "./util.js";')
    _write(root, "js/util.js", b"export const x = 1;")
    _write(root, "media/clip.mp4", b"clip-bytes")
    _write(root, "img/pic.png", b"png-bytes")
    _write(root, "img/dup.png", b"png-bytes")
    _write(root, "img/bg.png", b"bg-bytes")
    _write(root, "fonts/f.woff2", b"font-bytes")
    _write(root, "render/preview.js", b"render")
    _write(root, ".git/config", b"[core]")
    return root, film


def _nodes(report):
    return {node["ref"]: node for node in report["nodes"]}


def test_closure_discovers_nested_html_css_js_and_media(tmp_path, monkeypatch):
    root, film = _project(tmp_path, monkeypatch)

    report = compute_dependency_closure("p1")

    assert report["film"]["status"] == "PRESENT"
    assert report["film"]["sha256"] == _sha(film)

    nodes = _nodes(report)
    expected_present = {
        "film.html",
        "scenes/a.html",
        "css/a.css",
        "css/b.css",
        "js/app.js",
        "js/util.js",
        "media/clip.mp4",
        "img/pic.png",
        "img/dup.png",
        "img/bg.png",
        "fonts/f.woff2",
    }
    assert {ref for ref, node in nodes.items() if node["status"] == "PRESENT"} == expected_present
    assert nodes["scenes/a.html"]["sha256"] == _sha((root / "scenes/a.html").read_bytes())
    assert nodes["media/clip.mp4"]["sha256"] == _sha(b"clip-bytes")
    assert nodes["fonts/f.woff2"]["size_bytes"] == len(b"font-bytes")

    assert [node["ref"] for node in report["missing"]] == ["img/missing.png"]
    assert nodes["img/missing.png"]["status"] == "MISSING"

    external_refs = {item["ref"] for item in report["external"]}
    assert "https://cdn.example.com/x.png" in external_refs

    unresolved_refs = {item["ref"] for item in report["unresolved"]}
    assert "../../secret.png" in unresolved_refs
    assert "../../secret.png" not in nodes

    assert nodes[".git/config"]["status"] == "EXCLUDED"
    assert nodes[".git/config"]["reason"] == "PROTECTED_PROJECT_INTERNAL_PATH"
    assert nodes["render/preview.js"]["status"] == "EXCLUDED"
    assert nodes["render/preview.js"]["reason"] == "REBUILDABLE_OUTPUT"

    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in report["edges"]}
    assert ("film.html", "references", "scenes/a.html") in edges
    assert ("scenes/a.html", "references", "css/a.css") in edges
    assert ("css/a.css", "imports", "css/b.css") in edges
    assert ("css/a.css", "references", "fonts/f.woff2") in edges
    assert ("js/app.js", "imports", "js/util.js") in edges
    assert ("css/b.css", "references", "img/bg.png") in edges

    assert report["duplicate_content"][_sha(b"png-bytes")] == ["img/dup.png", "img/pic.png"]


def test_closure_is_read_only_and_leaves_project_files_untouched(tmp_path, monkeypatch):
    root, _film = _project(tmp_path, monkeypatch)
    before = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }

    compute_dependency_closure("p1")

    after = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_missing_film_reports_missing_and_honours_explicit_seed(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p2"
    root.mkdir(parents=True)
    _write(root, "plugins/p/state.json", b'{"k": 1}')

    report = compute_dependency_closure("p2", seed_sources=["plugins/p/state.json"])

    assert report["film"]["status"] == "MISSING"
    nodes = _nodes(report)
    assert nodes["plugins/p/state.json"]["status"] == "PRESENT"
    assert nodes["plugins/p/state.json"]["sha256"] == _sha(b'{"k": 1}')
    assert report["present_count"] == 1


def test_fragment_only_and_empty_references_are_not_dependencies(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p5"
    root.mkdir(parents=True)
    _write(root, "film.html", b'<html><section><img src="scenes/a.html"></section></html>')
    _write(root, "scenes/a.html",
           b'<html><head><style>.a{background:url("#gradient")}</style></head>'
           b'<body><a href="#section">s</a><img src=""><img href="">'
           b'<img src="   "><img src="page.html#frag"></body></html>')
    _write(root, "scenes/page.html", b'<html></html>')
    _write(root, "css/a.css", b'.b{background:url(#gradient)}.c{background:url("")}'
                             b'.d{background:url("https://cdn.example.com/x.png")}'
                             b'.e{background:url("../outside.png")}')

    report = compute_dependency_closure("p5", seed_sources=["scenes/a.html", "css/a.css"])
    nodes = _nodes(report)

    assert nodes["scenes/page.html"]["status"] == "PRESENT"
    assert "#gradient" not in nodes
    assert "#section" not in nodes
    assert "  " not in nodes

    external_refs = {item["ref"] for item in report["external"]}
    assert "https://cdn.example.com/x.png" in external_refs
    unresolved_refs = {item["ref"] for item in report["unresolved"]}
    # A root-level "../outside.png" climbs outside the project and stays
    # UNRESOLVED; the CSS one resolves to the project root and is MISSING.
    assert "../outside.png" not in {item["ref"] for item in report["unresolved"]}
    assert "#gradient" not in external_refs and "#gradient" not in unresolved_refs
    assert "#section" not in external_refs and "#section" not in unresolved_refs
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    (storage / "p1").mkdir(parents=True)
    with pytest.raises(ValueError):
        compute_dependency_closure("../escape")


def test_css_and_js_references_are_never_silently_dropped(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p3"
    root.mkdir(parents=True)
    _write(root, "film.html", b'<html><section><img src="//cdn/x.png"></section></html>')
    _write(root, "scenes/a.html", b'<html><img src="//proto/ok.png"></html>')
    _write(root, "css/a.css",
           b'@import "https://cdn.example.com/a.css";\n'
           b'@import "//cdn.example.com/proto.css";\n'
           b'@import "../../outside.css";\n'
           b'@import "missing.css";\n'
           b'.a{background:url("https://cdn.example.com/bg.png")}\n'
           b'.b{background:url("../img/present.png")}')
    _write(root, "js/app.js",
           b'import "../lib/present.js";'
           b'import "../lib/missing.js";'
           b'import "../lib/traversal.js";'
           b'import "https://cdn.example.com/mod.js";')
    _write(root, "scenes/page.html",
           b'<html><script src="../js/app.js"></script>'
           b'<link href="../css/a.css">'
           b'<iframe src="a.html"></iframe></html>')
    _write(root, "scenes/index.html",
           b'<html><iframe src="page.html"></iframe>'
           b'<img src="a.html-cover.png">'
           b'<iframe src="../../escape.html"></iframe></html>')
    _write(root, "lib/present.js", b"export {}")
    _write(root, "img/present.png", b"present")

    report = compute_dependency_closure("p3", seed_sources=["scenes/index.html"])
    nodes = _nodes(report)

    assert nodes["img/present.png"]["status"] == "PRESENT"
    assert nodes["lib/present.js"]["status"] == "PRESENT"
    assert nodes["css/a.css"]["status"] == "PRESENT"
    assert nodes["js/app.js"]["status"] == "PRESENT"

    externals = {(item["ref"], item["discovered_from"]) for item in report["external"]}
    assert ("https://cdn.example.com/a.css", "css/a.css") in externals
    assert ("//cdn.example.com/proto.css", "css/a.css") in externals
    assert ("https://cdn.example.com/bg.png", "css/a.css") in externals
    assert ("https://cdn.example.com/mod.js", "js/app.js") in externals
    assert ("//cdn/x.png", "film.html") in externals
    assert ("//proto/ok.png", "scenes/a.html") in externals

    unresolved = {(item["ref"], item["discovered_from"]) for item in report["unresolved"]}
    assert ("../../outside.css", "css/a.css") in unresolved
    assert ("../../escape.html", "scenes/index.html") in unresolved

    # Resolvable local paths that merely do not exist are MISSING, not UNRESOLVED.
    assert nodes["css/missing.css"]["status"] == "MISSING"
    assert nodes["lib/missing.js"]["status"] == "MISSING"
    assert "css/missing.css" not in {item["ref"] for item in report["unresolved"]}
    assert "lib/missing.js" not in {item["ref"] for item in report["unresolved"]}
    assert "lib/traversal.js" not in {item["ref"] for item in report["unresolved"]}


def test_film_document_shared_library_src_and_poster_are_external_not_unresolved(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "shared-film"
    root.mkdir(parents=True)
    shared_video = storage / "assets" / "videos" / "shared.mp4"
    shared_poster = storage / "assets" / "posters" / "shared.png"
    shared_audio = storage / "audio_library" / "music" / "shared.mp3"
    _write(storage, "assets/videos/shared.mp4", b"shared-video")
    _write(storage, "assets/posters/shared.png", b"shared-poster")
    _write(storage, "audio_library/music/shared.mp3", b"shared-audio")
    _write(root, "film.html", (
        b'<html><body><section id="track">'
        b'<video id="v1" src="../assets/videos/shared.mp4" '
        b'poster="../assets/posters/shared.png"></video>'
        b'<audio id="a1" src="../audio_library/music/shared.mp3"></audio>'
        b'<img id="outside" src="../../outside.png">'
        b'</section></body></html>'
    ))

    report = compute_dependency_closure("shared-film")

    external = {(item["ref"], item["discovered_from"]) for item in report["external"]}
    unresolved = {(item["ref"], item["discovered_from"]) for item in report["unresolved"]}
    assert ("../assets/videos/shared.mp4", "film.html") in external
    assert ("../assets/posters/shared.png", "film.html") in external
    assert ("../audio_library/music/shared.mp3", "film.html") in external
    assert ("../../outside.png", "film.html") in unresolved
    assert report["missing"] == []
    assert all(path.is_file() for path in (shared_video, shared_poster, shared_audio))
    assert not (root / ".video-director").exists()


def test_shared_library_fallback_does_not_apply_to_nested_html_or_missing_files(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "shared-scope"
    root.mkdir(parents=True)
    _write(storage, "assets/videos/shared.mp4", b"shared-video")
    _write(root, "film.html", (
        b'<html><body><section id="track">'
        b'<iframe id="scene" src="scene.html"></iframe>'
        b'<video id="missing" src="../assets/videos/missing.mp4"></video>'
        b'</section></body></html>'
    ))
    _write(root, "scene.html",
           b'<html><body><video src="../assets/videos/shared.mp4"></video></body></html>')

    report = compute_dependency_closure("shared-scope")

    unresolved = {(item["ref"], item["discovered_from"]) for item in report["unresolved"]}
    assert ("../assets/videos/missing.mp4", "film.html") in unresolved
    assert ("../assets/videos/shared.mp4", "scene.html") in unresolved
    assert not any(item["ref"] == "../assets/videos/shared.mp4"
                   and item["discovered_from"] == "film.html"
                   for item in report["unresolved"])


def test_closure_reports_unknown_when_file_changes_during_read(tmp_path, monkeypatch):
    """A file mutated inside the read window must not yield a trusted snapshot."""
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p4"
    root.mkdir(parents=True)
    _write(root, "film.html", b'<html><section><img src="img/a.png"></section></html>')
    target = root / "img/a.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"stable-bytes")

    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def drifting_snapshot(path):
        snapshot = real_snapshot(path)
        if path == target:
            snapshot["stable"] = False
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", drifting_snapshot)

    report = closure.compute_dependency_closure("p4")
    node = _nodes(report)["img/a.png"]

    assert node["status"] == "UNKNOWN"
    assert node["sha256"] is None
    assert "CHANGED_DURING_READ" in str(node["reason"])
    assert report["present_count"] == 1  # only film.html stayed stable


def test_closure_rejects_invalid_project_id(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    (storage / "p1").mkdir(parents=True)
    with pytest.raises(ValueError):
        compute_dependency_closure("../escape")


def _manifest(root: Path, entries: list[dict]) -> None:
    _write(root, "assets/manifest.json",
           json.dumps(entries, ensure_ascii=False).encode("utf-8"))


def _manifest_project(tmp_path, monkeypatch, pid: str = "p6") -> Path:
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    root.mkdir(parents=True)
    _write(root, "film.html", b"<html><body><section>scene</section></body></html>")
    return root


def test_manifest_is_explicit_root_and_declares_only_its_file_field(tmp_path, monkeypatch):
    root = _manifest_project(tmp_path, monkeypatch)
    _write(root, "input/videos/a.mp4", b"a-bytes")
    _write(root, "assets/local.mp4", b"local-bytes")
    absolute_inside = root / "input/videos/b.mp4"
    _write(root, "input/videos/b.mp4", b"b-bytes")
    _manifest(root, [
        {"id": "a", "file": "input/videos/a.mp4"},
        {"id": "b", "file": str(absolute_inside)},
        {"id": "empty", "file": ""},
        {"id": "missing", "file": "input/videos/missing.mp4"},
    ])
    # Another JSON in assets/ must not be scanned for guessed fields.
    _write(root, "assets/unrelated.json",
           b'{"file": "input/videos/should-not-be-scanned.mp4"}')

    report = compute_dependency_closure("p6")
    nodes = _nodes(report)

    manifest_bytes = (root / "assets/manifest.json").read_bytes()
    assert nodes["assets/manifest.json"]["status"] == "PRESENT"
    assert nodes["assets/manifest.json"]["sha256"] == _sha(manifest_bytes)
    for ref in ("input/videos/a.mp4", "input/videos/b.mp4"):
        assert nodes[ref]["status"] == "PRESENT"
    # A project file that the manifest does not declare is not discovered by
    # directory scanning.
    assert "assets/local.mp4" not in nodes
    assert nodes["input/videos/missing.mp4"]["status"] == "MISSING"
    assert "input/videos/should-not-be-scanned.mp4" not in nodes

    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in report["edges"]}
    assert ("assets/manifest.json", "manifest", "input/videos/a.mp4") in edges
    assert ("assets/manifest.json", "manifest", "input/videos/b.mp4") in edges


def test_manifest_absolute_external_reference_is_external_not_read_or_copied(tmp_path, monkeypatch):
    root = _manifest_project(tmp_path, monkeypatch, "p7")
    library = tmp_path / "library"
    library.mkdir()
    external = library / "lib.mp4"
    external.write_bytes(b"external-library-bytes")
    _manifest(root, [{"id": "lib", "file": str(external)}])

    report = compute_dependency_closure("p7")

    assert {item["ref"] for item in report["external"]} == {str(external)}
    assert all(node["ref"] != str(external) for node in report["nodes"])
    assert report["present_count"] == 2  # film.html + assets/manifest.json


def test_absent_manifest_adds_no_node_no_missing_and_no_directory(tmp_path, monkeypatch):
    root = _manifest_project(tmp_path, monkeypatch, "p8")

    report = compute_dependency_closure("p8")

    assert "assets/manifest.json" not in _nodes(report)
    assert report["missing"] == []
    assert not (root / "assets").exists()


@pytest.mark.parametrize(("setup", "reason"), [
    ("assets_file", "MANIFEST_ASSETS_DIRECTORY_UNSAFE"),
    ("manifest_dir", "MANIFEST_NOT_REGULAR"),
])
def test_unsafe_manifest_paths_fail_closed(tmp_path, monkeypatch, setup, reason):
    root = _manifest_project(tmp_path, monkeypatch, "p9")
    if setup == "assets_file":
        (root / "assets").write_bytes(b"not-a-directory")
    else:
        (root / "assets" / "manifest.json").mkdir(parents=True)

    report = compute_dependency_closure("p9")
    node = _nodes(report)["assets/manifest.json"]

    assert node["status"] == "INVALID"
    assert node["reason"] == reason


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


def test_reparse_manifest_directory_is_not_followed(tmp_path, monkeypatch):
    root = _manifest_project(tmp_path, monkeypatch, "p12")
    external = tmp_path / "external-assets"
    external.mkdir()
    (external / "manifest.json").write_text(
        json.dumps([{"file": "input/videos/should-not-be-read.mp4"}]),
        encoding="utf-8",
    )
    assets = root / "assets"
    if not _make_directory_link(assets, external):
        pytest.skip("directory links are unavailable on this runner")

    report = compute_dependency_closure("p12")
    node = _nodes(report)["assets/manifest.json"]

    assert node["status"] == "INVALID"
    assert node["reason"] == "MANIFEST_ASSETS_DIRECTORY_UNSAFE"
    assert "input/videos/should-not-be-read.mp4" not in _nodes(report)


@pytest.mark.parametrize(("payload", "reason"), [
    (b"{not-json", "MANIFEST_JSON_INVALID"),
    (b'{"not": "a list"}', "MANIFEST_STRUCTURE_INVALID"),
])
def test_invalid_manifest_content_is_not_a_complete_source(
    tmp_path, monkeypatch, payload, reason
):
    root = _manifest_project(tmp_path, monkeypatch, "p10")
    _write(root, "assets/manifest.json", payload)

    report = compute_dependency_closure("p10")
    node = _nodes(report)["assets/manifest.json"]

    assert node["status"] == "INVALID"
    assert node["reason"] == reason


def test_manifest_changed_during_read_is_unknown(tmp_path, monkeypatch):
    root = _manifest_project(tmp_path, monkeypatch, "p11")
    _manifest(root, [])

    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def drifting_snapshot(path):
        snapshot = real_snapshot(path)
        if path.name == "manifest.json":
            snapshot["stable"] = False
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", drifting_snapshot)

    report = compute_dependency_closure("p11")
    node = _nodes(report)["assets/manifest.json"]

    assert node["status"] == "UNKNOWN"
    assert node["sha256"] is None
    assert node["reason"] == "CHANGED_DURING_READ"


GRAPH_FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body>
<section id="scene-track" data-label="scene">
<iframe id="s1" src="scenes/a.html#t=0,4" at="0"></iframe>
<video id="v1" src="media/clip.mp4#t=0,4" at="4" data-asset-id="lib-asset" data-film-grade='{"version": 1, "basic": {"exposure_ev": 0.25}, "lut": {"asset_id": "lut-1", "strength": 0.8}}'></video>
<img id="i1" src="img/pic.png#t=0,2" at="8" data-asset-id="local-asset">
</section>
</body></html>'''


def _catalog(storage: Path, entries: dict) -> None:
    _write(storage, "assets/catalog.json",
           json.dumps(entries, ensure_ascii=False).encode("utf-8"))


def _library_asset(storage: Path, asset_id: str, data: bytes,
                   asset_type: str = "video", zone: str = "local") -> dict:
    suffix = ".mp4" if asset_type == "video" else ".png"
    rel = f"assets/{zone}/{asset_id}{suffix}"
    _write(storage, rel, data)
    file_path = storage / rel
    digest = _sha(data)
    return {
        "asset_id": asset_id,
        "type": asset_type,
        "source": "user",
        "file": str(file_path),
        "content_hash": digest[:24],
        "tags": [],
        "description": "",
        "created_at": 1,
    }


def _rich_graph_project(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "graph-p1"
    root.mkdir(parents=True)
    _write(root, "film.html", GRAPH_FILM.encode("utf-8"))
    _write(
        root,
        "scenes/a.html",
        b'<html><head><link rel="stylesheet" href="../css/a.css">'
        b'<script src="../js/app.js"></script></head>'
        b'<body><img src="../img/bg.png">'
        b'<video><track src="../subs/captions.vtt"></video></body></html>',
    )
    _write(root, "css/a.css", b'@import "b.css"; .x{background:url("../fonts/f.woff2")}')
    _write(root, "css/b.css", b'.y{background:url("../img/bg.png")}')
    _write(root, "js/app.js", b'import "./util.js";')
    _write(root, "js/util.js", b"export const x = 1;")
    _write(root, "media/clip.mp4", b"clip-bytes")
    _write(root, "img/pic.png", b"pic-bytes")
    _write(root, "img/bg.png", b"bg-bytes")
    _write(root, "fonts/f.woff2", b"font-bytes")
    _write(root, "subs/captions.vtt", b"WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n")
    _write(root, "assets/luts/look.cube", b"LUT_1D_SIZE 2\n0 0 0\n1 1 1\n")
    _write(root, "plugins/p/state.json", b'{"k": 1}')

    library_data = b"library-video-bytes"
    library_entry = _library_asset(storage, "lib-asset", library_data)
    library_file = Path(library_entry["file"])
    _catalog(storage, {"lib-asset": library_entry})

    pic_sha = _sha(b"pic-bytes")
    lut_sha = _sha(b"LUT_1D_SIZE 2\n0 0 0\n1 1 1\n")
    _manifest(root, [
        {"id": "lib-asset", "type": "video", "file": str(library_file),
         "content_hash": _sha(library_data)[:24], "sha256": _sha(library_data)},
        {"id": "local-asset", "type": "image", "file": "img/pic.png",
         "sha256": pic_sha},
        {"id": "lut-1", "type": "lut", "file": "assets/luts/look.cube",
         "sha256": lut_sha},
    ])

    shot = root / ".video-director" / "reviews" / "screenshots" / "shot.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"screenshot-v1")
    review_state.save_review_state("graph-p1", {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [{
            "id": "review-1",
            "type": "annotation",
            "film_revision": fd.revision_of(GRAPH_FILM),
            "clip_id": "i1",
            "time": 2.0,
            "geometry": {"kind": "rect", "x": 0.125, "y": 0.25,
                         "width": 0.25, "height": 0.125},
            "screenshot": {
                "path": "screenshots/shot.png",
                "sha256": _sha(b"screenshot-v1"),
            },
        }],
    })
    return storage, root, {
        "library_entry": library_entry,
        "library_file": library_file,
        "library_data": library_data,
    }


def test_asset_graph_nodes_edges_identity_and_safety(tmp_path, monkeypatch):
    storage, _root, info = _rich_graph_project(tmp_path, monkeypatch)

    report = compute_dependency_closure(
        "graph-p1", seed_sources=["plugins/p/state.json"]
    )

    assert report["film"]["status"] == "PRESENT"
    assert report["film"]["revision"] == fd.revision_of(GRAPH_FILM)
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in graph["edges"]}

    assert {"project", "film_document", "track", "clip", "asset", "file", "grade"} <= {
        node["node_type"] for node in graph["nodes"]
    }
    assert all(
        node["node_type"] in {"project", "film_document", "track", "clip", "asset", "file", "grade"}
        for node in graph["nodes"]
    )
    assert all(edge["relation"] in {
        "contains", "references", "imports", "renders-with", "sidecar-of", "version-pins",
    } for edge in graph["edges"])

    file_types = {
        node["resource_type"] for node in graph["nodes"] if node["node_type"] == "file"
    }
    assert {"scene", "css", "js", "font", "lut", "subtitle",
            "review_screenshot", "plugin_persistent"} <= file_types

    assert ("project:graph-p1", "contains", "film:graph-p1") in edges
    assert ("film:graph-p1", "references", "file:film.html") in edges
    assert ("film:graph-p1", "contains", "track:scene-track") in edges
    assert ("track:scene-track", "contains", "clip:s1") in edges
    assert ("track:scene-track", "contains", "clip:v1") in edges
    assert ("track:scene-track", "contains", "clip:i1") in edges
    assert ("clip:s1", "references", "file:scenes/a.html") in edges
    assert ("clip:v1", "references", "file:media/clip.mp4") in edges
    assert ("clip:v1", "references", "asset:lib-asset") in edges
    assert ("clip:v1", "renders-with", "grade:v1") in edges
    assert ("grade:v1", "renders-with", "asset:lut-1") in edges
    assert ("clip:i1", "references", "asset:local-asset") in edges
    assert ("file:film.html", "references", "file:scenes/a.html") in edges
    assert ("file:scenes/a.html", "references", "file:css/a.css") in edges
    assert ("file:scenes/a.html", "references", "file:js/app.js") in edges
    assert ("file:css/a.css", "imports", "file:css/b.css") in edges
    assert ("file:css/a.css", "references", "file:fonts/f.woff2") in edges
    assert ("file:js/app.js", "imports", "file:js/util.js") in edges
    assert ("file:subs/captions.vtt", "sidecar-of", "file:scenes/a.html") in edges
    assert (
        "file:.video-director/reviews/screenshots/shot.png",
        "sidecar-of",
        "file:.video-director/reviews/review-state.json",
    ) in edges
    assert ("project:graph-p1", "references", "file:plugins/p/state.json") in edges
    assert ("file:assets/manifest.json", "version-pins", "asset:lib-asset") in edges
    assert ("file:assets/manifest.json", "version-pins", "asset:lut-1") in edges
    assert ("asset:lut-1", "references", "file:assets/luts/look.cube") in edges
    assert ("asset:local-asset", "references", "file:img/pic.png") in edges

    library = nodes["asset:lib-asset"]
    assert library["status"] == "PRESENT"
    assert library["asset_id"] == "lib-asset"
    assert library["sha256"] == _sha(info["library_data"])
    assert len(library["sha256"]) == 64
    assert library["size_bytes"] == len(info["library_data"])
    assert library["asset_type"] == "video"
    assert library["storage_scope"] == "asset_library"

    lut_node = nodes["asset:lut-1"]
    # A project-local manifest record whose declared SHA matches the stable
    # file snapshot is verified locally, independent of Catalog membership.
    assert lut_node["status"] == "PRESENT"
    assert lut_node["reason"] is None
    assert lut_node["sha256"] == _sha((_root / "assets/luts/look.cube").read_bytes())
    assert lut_node["asset_type"] == "lut"
    assert lut_node["storage_scope"] == "project"

    local_node = nodes["asset:local-asset"]
    assert local_node["status"] == "PRESENT"
    assert local_node["reason"] is None
    assert local_node["sha256"] == _sha(b"pic-bytes")
    assert local_node["storage_scope"] == "project"
    assert not [
        issue for issue in graph["issues"]
        if issue.get("asset_id") in {"lut-1", "local-asset"}
    ]
    assert graph["duplicate_content"][_sha(b"pic-bytes")] == [
        "asset:local-asset", "file:img/pic.png",
    ]

    # Legacy closure structure stays intact and separate from asset nodes.
    legacy_nodes = _nodes(report)
    assert legacy_nodes["media/clip.mp4"]["status"] == "PRESENT"
    assert "asset:lib-asset" not in legacy_nodes
    assert all(node["ref"] != str(info["library_file"]) for node in report["nodes"])
    assert all(item["ref"] != str(info["library_file"]) for item in report["external"])
    assert report["node_count"] == len(report["nodes"])
    assert report["edge_count"] == len(report["edges"])

    serialized = json.dumps(report, ensure_ascii=False)
    assert str(tmp_path).lower() not in serialized.lower()
    assert str(storage).lower() not in serialized.lower()
    assert str(info["library_file"]).lower() not in serialized.lower()
    assert "library-video-bytes" not in serialized


def _simple_film(asset_id: str | None = None) -> str:
    asset_attr = f' data-asset-id="{asset_id}"' if asset_id else ""
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=64,height=64"></head>'
        '<body><section id="t1" data-label="scene">'
        f'<video id="c1" src="media/a.mp4#t=0,1" at="0"{asset_attr}></video>'
        "</section></body></html>"
    )


def test_asset_graph_missing_catalog_entry_from_clip_and_manifest(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-missing"
    root.mkdir(parents=True)
    film = _simple_film("ghost-asset")
    _write(root, "film.html", film.encode("utf-8"))
    _write(root, "media/a.mp4", b"a-bytes")
    _manifest(root, [{
        "id": "local-asset", "type": "video", "file": "media/a.mp4",
        "sha256": _sha(b"a-bytes"),
    }])

    report = compute_dependency_closure("p-missing")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in graph["edges"]}

    # A clip-only Asset ID with no manifest record and no Catalog row remains
    # an explicit missing Catalog entry.
    node = nodes["asset:ghost-asset"]
    assert node["status"] == "CATALOG_ENTRY_MISSING"
    assert node["reason"] == "CATALOG_ENTRY_MISSING"
    assert node["sha256"] is None
    assert node["storage_scope"] == "unknown"
    assert ("clip:c1", "references", "asset:ghost-asset") in edges

    # The local manifest record with a matching SHA is locally verified and is
    # not a false Catalog miss.
    local_node = nodes["asset:local-asset"]
    assert local_node["status"] == "PRESENT"
    assert local_node["reason"] is None
    assert local_node["sha256"] == _sha(b"a-bytes")
    assert local_node["size_bytes"] == len(b"a-bytes")
    assert local_node["asset_type"] == "video"
    assert local_node["storage_scope"] == "project"
    assert ("file:assets/manifest.json", "version-pins", "asset:local-asset") in edges
    assert ("asset:local-asset", "references", "file:media/a.mp4") in edges
    assert any(
        issue["asset_id"] == "ghost-asset"
        and issue["status"] == "CATALOG_ENTRY_MISSING"
        for issue in graph["issues"]
    )
    assert not any(
        issue.get("asset_id") == "local-asset" for issue in graph["issues"]
    )
    # The non-PRESENT Asset Graph issue also degrades the top-level closure:
    # a missing Catalog entry is a missing top-level dependency.
    assert any(
        item["ref"] == "asset:ghost-asset"
        and item["status"] == "CATALOG_ENTRY_MISSING"
        for item in report["missing"]
    )
    assert graph["catalog"]["status"] == "ABSENT"


@pytest.mark.parametrize(("mode", "reason"), [
    ("hash", "MANIFEST_CATALOG_HASH_MISMATCH"),
    ("file", "MANIFEST_CATALOG_FILE_MISMATCH"),
    ("type", "MANIFEST_CATALOG_TYPE_MISMATCH"),
])
def test_asset_graph_manifest_catalog_mismatch_is_explicit(
    tmp_path, monkeypatch, mode, reason
):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-mismatch"
    root.mkdir(parents=True)
    film = _simple_film("lib-asset")
    _write(root, "film.html", film.encode("utf-8"))
    _write(root, "media/a.mp4", b"a-bytes")
    library_data = b"library-bytes"
    library_entry = _library_asset(storage, "lib-asset", library_data)
    _catalog(storage, {"lib-asset": library_entry})
    manifest_entry = {
        "id": "lib-asset", "type": "video", "file": library_entry["file"],
        "content_hash": _sha(library_data)[:24],
    }
    if mode == "hash":
        manifest_entry["sha256"] = "b" * 64
    elif mode == "file":
        manifest_entry["file"] = str(root / "media" / "a.mp4")
    else:
        manifest_entry["type"] = "image"
    _manifest(root, [manifest_entry])

    report = compute_dependency_closure("p-mismatch")
    nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    node = nodes["asset:lib-asset"]

    assert node["status"] == "MANIFEST_CATALOG_MISMATCH"
    assert node["reason"] == reason
    assert node["sha256"] == _sha(library_data)
    assert node["storage_scope"] == "asset_library"
    assert any(
        issue["asset_id"] == "lib-asset"
        and issue["status"] == "MANIFEST_CATALOG_MISMATCH"
        and issue["reason"] == reason
        for issue in report["asset_graph"]["issues"]
    )
    serialized = json.dumps(report, ensure_ascii=False)
    assert str(tmp_path).lower() not in serialized.lower()


def test_asset_graph_unsafe_paths_are_explicit(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-unsafe"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film().encode("utf-8"))
    _manifest(root, [
        {"id": "traversal-asset", "file": "../../escape.mp4"},
    ])

    report = compute_dependency_closure("p-unsafe")
    nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    traversal = nodes["asset:traversal-asset"]
    assert traversal["status"] == "UNSAFE_PATH"
    assert traversal["reason"] == "UNSAFE_PATH_TRAVERSAL"
    assert "../../escape.mp4" in {item["ref"] for item in report["unresolved"]}
    serialized = json.dumps(report, ensure_ascii=False)
    assert str(tmp_path).lower() not in serialized.lower()

    # A catalog payload outside the Asset Library zones is unsafe as well.
    outside = tmp_path / "outside-lib.mp4"
    outside.write_bytes(b"outside-bytes")
    outside_entry = {
        "asset_id": "outside-asset", "type": "video", "source": "user",
        "file": str(outside), "content_hash": _sha(b"outside-bytes")[:24],
        "created_at": 1,
    }
    _catalog(storage, {"outside-asset": outside_entry})
    _manifest(root, [{"id": "outside-asset", "file": str(outside)}])

    report = compute_dependency_closure("p-unsafe")
    nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    node = nodes["asset:outside-asset"]
    assert node["status"] == "UNSAFE_PATH"
    assert node["reason"] == "UNSAFE_PATH_OUTSIDE_LIBRARY"
    assert str(outside).lower() not in json.dumps(report, ensure_ascii=False).lower()


def test_asset_graph_reparse_library_payload_is_unsafe(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-reparse"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film().encode("utf-8"))
    external_dir = tmp_path / "external-zone"
    external_dir.mkdir()
    (external_dir / "linked-asset.mp4").write_bytes(b"linked-bytes")
    local_zone = storage / "assets" / "local"
    local_zone.parent.mkdir(parents=True)
    if not _make_directory_link(local_zone, external_dir):
        pytest.skip("directory links are unavailable on this runner")
    linked = local_zone / "linked-asset.mp4"
    entry = {
        "asset_id": "linked-asset", "type": "video", "source": "user",
        "file": str(linked), "content_hash": _sha(b"linked-bytes")[:24],
        "created_at": 1,
    }
    _catalog(storage, {"linked-asset": entry})
    _manifest(root, [{"id": "linked-asset", "file": str(linked)}])

    report = compute_dependency_closure("p-reparse")
    nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    node = nodes["asset:linked-asset"]
    assert node["status"] == "UNSAFE_PATH"
    assert node["reason"] == "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    assert str(tmp_path).lower() not in json.dumps(report, ensure_ascii=False).lower()


def test_asset_graph_changed_during_read_is_explicit(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-drift"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film("lib-asset").encode("utf-8"))
    library_data = b"library-bytes"
    library_entry = _library_asset(storage, "lib-asset", library_data)
    library_file = Path(library_entry["file"])
    _catalog(storage, {"lib-asset": library_entry})
    _manifest(root, [{"id": "lib-asset", "file": library_entry["file"],
                      "content_hash": _sha(library_data)[:24]}])

    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def drifting_snapshot(path):
        snapshot = real_snapshot(path)
        if path == library_file.resolve():
            snapshot["stable"] = False
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", drifting_snapshot)

    report = compute_dependency_closure("p-drift")
    nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    node = nodes["asset:lib-asset"]
    assert node["status"] == "CHANGED_DURING_READ"
    assert node["reason"] == "CHANGED_DURING_READ"
    assert node["sha256"] is None
    assert any(
        issue["asset_id"] == "lib-asset"
        and issue["status"] == "CHANGED_DURING_READ"
        for issue in report["asset_graph"]["issues"]
    )


def test_asset_graph_unreadable_catalog_and_payload_are_explicit(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-unreadable"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film("local-asset").encode("utf-8"))
    _write(root, "media/a.mp4", b"a-bytes")
    _manifest(root, [{"id": "local-asset", "type": "video",
                      "file": "media/a.mp4", "sha256": _sha(b"a-bytes")}])
    _write(storage, "assets/catalog.json", b"{broken")

    report = compute_dependency_closure("p-unreadable")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert graph["catalog"]["status"] == "UNREADABLE"
    assert graph["catalog"]["reason"] == "CATALOG_CORRUPT"
    # Project-local manifest verification is independent of Catalog health.
    node = nodes["asset:local-asset"]
    assert node["status"] == "PRESENT"
    assert node["reason"] is None
    assert node["sha256"] == _sha(b"a-bytes")
    assert any(
        issue["node_id"] == "catalog" and issue["status"] == "UNREADABLE"
        for issue in graph["issues"]
    )
    assert not any(
        issue.get("asset_id") == "local-asset" for issue in graph["issues"]
    )
    # A catalog payload that fails to open is UNREADABLE, not MISSING.
    library_data = b"library-bytes"
    library_entry = _library_asset(storage, "lib-asset", library_data)
    library_file = Path(library_entry["file"])
    _catalog(storage, {"lib-asset": library_entry})
    _manifest(root, [{"id": "lib-asset", "file": library_entry["file"]}])
    _write(root, "film.html", _simple_film("lib-asset").encode("utf-8"))

    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def unreadable_snapshot(path):
        if Path(path) == library_file.resolve():
            raise OSError("simulated read failure " + str(path))
        return real_snapshot(path)

    monkeypatch.setattr(closure, "_snapshot", unreadable_snapshot)
    report = compute_dependency_closure("p-unreadable")
    nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    node = nodes["asset:lib-asset"]
    assert node["status"] == "UNREADABLE"
    assert node["reason"] == "READ_FAILED"
    assert str(tmp_path).lower() not in json.dumps(report, ensure_ascii=False).lower()


def _tree_state(root: Path) -> list[tuple[str, str, int]]:
    state: list[tuple[str, str, int]] = []
    if not root.exists():
        return state
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except OSError:
            continue
        kind = "dir" if path.is_dir() else "file"
        state.append((rel, kind, info.st_size if kind == "file" else 0))
    return state


def test_closure_without_storage_root_creates_no_directory(tmp_path):
    storage = tmp_path / "missing-storage"
    assert not storage.exists()
    repo_root = Path(__file__).resolve().parents[1]
    # The full W3 suite imports webui.server, whose process-wide
    # FilmRevisionWatcher daemon polls registered projects every 50ms through
    # fd._film_path -> config.composer_storage_root() (create=True). While this
    # test changes the process-wide VIDEO_DIRECTOR_STORAGE_ROOT that background
    # thread can create the missing directory. Run the read-only closure in a
    # fresh process so no unrelated background task shares its environment.
    child = (
        "import json, os\n"
        "from pathlib import Path\n"
        "storage = Path(os.environ['VIDEO_DIRECTOR_STORAGE_ROOT'])\n"
        "before_exists = storage.exists()\n"
        "from video_director.film_dependency_closure import compute_dependency_closure\n"
        "report = compute_dependency_closure('absent-project')\n"
        "after_exists = storage.exists()\n"
        "print(json.dumps({\n"
        "    'before_exists': before_exists,\n"
        "    'after_exists': after_exists,\n"
        "    'film_status': report['film']['status'],\n"
        "    'catalog_status': report['asset_graph']['catalog']['status'],\n"
        "}))\n"
    )
    env = os.environ.copy()
    env["VIDEO_DIRECTOR_STORAGE_ROOT"] = str(storage)
    result = subprocess.run(
        [sys.executable, "-c", child],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload == {
        "before_exists": False,
        "after_exists": False,
        "film_status": "MISSING",
        "catalog_status": "ABSENT",
    }
    assert not storage.exists()


def test_closure_existing_project_without_catalog_creates_no_assets_or_lock(tmp_path, monkeypatch):
    root, _film = _project(tmp_path, monkeypatch)
    storage = root.parent
    before_storage = _tree_state(storage)

    report = compute_dependency_closure("p1")

    assert report["asset_graph"]["catalog"]["status"] == "ABSENT"
    assert _tree_state(storage) == before_storage
    assert not (root / "assets").exists()
    assert not (root / "plans").exists()
    assert not (storage / "assets").exists()


def test_closure_existing_catalog_read_is_side_effect_free(tmp_path, monkeypatch):
    storage, _root, _info = _rich_graph_project(tmp_path, monkeypatch)
    before_storage = _tree_state(storage)

    report = compute_dependency_closure("graph-p1")

    assert report["asset_graph"]["catalog"]["status"] == "PRESENT"
    assert _tree_state(storage) == before_storage
    assert not (storage / "assets" / ".catalog.lock").exists()


def test_closure_includes_review_resource_snapshot_resources_without_writes(tmp_path, monkeypatch):
    root, _film = _project(tmp_path, monkeypatch)
    _write(root, "img/pic.png", b"review-resource")
    film_revision = fd.revision_of((root / "film.html").read_text(encoding="utf-8"))
    review_state.save_review_state("p1", {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [{
            "id": "review-resource-1",
            "type": "annotation",
            "film_revision": film_revision,
            "clip_id": "i1",
            "time": 2.0,
            "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
            "resource_snapshot": {
                "resource_count": 3,
                "resources": [
                    {"src": "img/pic.png", "sha256": _sha(b"review-resource")},
                    {"src": "https://cdn.example.com/external.png", "sha256": "0" * 64},
                    {"src": "../outside.png", "sha256": "1" * 64},
                ],
            },
        }],
    })
    storage = root.parent
    before_storage = _tree_state(storage)

    report = compute_dependency_closure("p1")

    nodes = _nodes(report)
    assert nodes["img/pic.png"]["status"] == "PRESENT"
    assert nodes["img/pic.png"]["sha256"] == _sha(b"review-resource")
    edge_set = {(edge["from"], edge["to"], edge["relation"]) for edge in report["edges"]}
    assert (REVIEW_STATE_REF, "img/pic.png", "review") in edge_set
    assert any(
        item.get("ref") == "https://cdn.example.com/external.png"
        for item in report["external"]
    )
    assert any(item.get("ref") == "../outside.png" for item in report["unresolved"])
    assert not any(node.get("ref") == "../outside.png" for node in report["nodes"])
    assert _tree_state(storage) == before_storage


def test_closure_fails_closed_on_base_href_page(tmp_path, monkeypatch):
    root, _film = _project(tmp_path, monkeypatch)
    _write(root, "scenes/a.html",
           b'<html><head><base href="../elsewhere/"></head>'
           b'<body><img src="pic.png"></body></html>')
    _write(root, "scenes/pic.png", b"pic")
    _write(root, "elsewhere/pic.png", b"pic")

    report = compute_dependency_closure("p1")
    nodes = _nodes(report)

    assert nodes["scenes/a.html"]["status"] == "PRESENT"
    assert {
        "ref": "../elsewhere/",
        "discovered_from": "scenes/a.html",
        "reason": "UNSUPPORTED_BASE",
    } in report["unresolved"]
    assert "scenes/pic.png" not in nodes
    assert "elsewhere/pic.png" not in nodes
    assert not [
        edge for edge in report["edges"] if edge["from"] == "scenes/a.html"
    ]


def test_live_and_history_snapshots_fail_closed_for_base_href(tmp_path, monkeypatch):
    from video_director import project_version_store as store_module
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )
    from video_director.history_render_snapshot import (
        HistoryRenderSnapshotError,
        build_history_render_snapshot,
    )

    root, _film = _project(tmp_path, monkeypatch)
    _write(
        root,
        "film.html",
        b'<!doctype html><html><head><meta charset="utf-8">'
        b'<meta name="viewport" content="width=160,height=90"></head><body>'
        b'<section id="scene" data-label="scene"><iframe id="scene-frame" '
        b'src="scenes/a.html#t=0,1" at="0" '
        b'style="left:0px;top:0px;width:160px;height:90px"></iframe>'
        b'</section></body></html>',
    )
    _write(root, "scenes/a.html",
           b'<html><head><base href="../elsewhere/"></head>'
           b'<body><img src="pic.png"></body></html>')
    _write(root, "scenes/pic.png", b"pic")
    saved = store_module.ProjectVersionStore("p1").save()
    with pytest.raises(ResourceSnapshotError, match="UNSUPPORTED_BASE"):
        SceneResourceSnapshot("p1", tmp_path / "snapshot").build(["film.html"])
    history_temp = tmp_path / "history-temp"
    history_temp.mkdir()
    with pytest.raises(HistoryRenderSnapshotError) as info:
        build_history_render_snapshot(
            "p1", saved["version_id"], ["film.html"], history_temp)
    assert info.value.code == "UNSUPPORTED_BASE"


def test_three_consumers_share_one_local_reference_set(tmp_path, monkeypatch):
    from video_director import project_version_store as store_module
    from video_director.film_resource_snapshot import SceneResourceSnapshot
    from video_director.history_render_snapshot import build_history_render_snapshot

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    root.mkdir(parents=True)

    def write(rel: str, data: bytes) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    film = (
        '<!doctype html><html><head><meta name="viewport" '
        'content="width=160,height=90"></head><body>'
        '<section id="scene" data-label="scene"><iframe id="scene-frame" '
        'src="scenes/a.html#t=0,1" at="0"></iframe></section>'
        '<section id="clip-track" data-label="clip"><video id="clip" '
        'src="media/clip.mp4#t=0,1" at="0"></video></section></body></html>')
    scene = (
        '<html><head><link rel="stylesheet" href="../css/main.css">'
        "<style>.bg{background-image:image-set('../img/bg1.png' 1x)}"
        ".bg2{background-image:-webkit-image-set(url('../img/bg2.png') 2x)}"
        '</style></head><body>'
        '<img src="../img/base.png" '
        'srcset="../img/small.png 1x, ../img/large.png 2x">'
        '<object data="../obj/figure.svg"></object>'
        '<a href="../nav/page.html">navigation</a>'
        '<script src="../js/app.js"></script>'
        '<script>var src = "../img/script.png";</script>'
        '<img src="https://cdn.example.com/remote.png">'
        '<img src="data:image/png;base64,AAAA"></body></html>')
    files = {
        "scenes/a.html": scene.encode(),
        "css/main.css": (
            b'/* url("../img/comment.png") */\n'
            b'.x{content:"url(../img/string.png)";'
            b'background:url("../img/css-bg.png")}'),
        "js/app.js": (
            b'// import "./fake.js";\n'
            b'const fake = "import \'./fake.js\'";\n'
            b'import "./helper.js";\n'),
        "js/helper.js": b"export const ok = true;",
        "js/fake.js": b"should not be a dependency",
        "img/base.png": b"base",
        "img/small.png": b"small",
        "img/large.png": b"large",
        "img/bg1.png": b"bg1",
        "img/bg2.png": b"bg2",
        "img/css-bg.png": b"cssbg",
        "img/comment.png": b"comment fake",
        "img/string.png": b"string fake",
        "img/script.png": b"script fake",
        "nav/page.html": b"navigation fake",
        "obj/figure.svg": b"<svg/>",
        "media/clip.mp4": b"clip",
    }
    write("film.html", film.encode())
    for rel, data in files.items():
        write(rel, data)
    fd.parse_film(film)
    version_id = store_module.ProjectVersionStore("p1").save()["version_id"]

    closure = compute_dependency_closure("p1")
    closure_local = {
        node["ref"] for node in closure["nodes"] if node["status"] == "PRESENT"}

    live = SceneResourceSnapshot("p1", tmp_path / "live-snapshot").build(
        ["film.html"])
    live_local = set(live.entries)

    history_temp = tmp_path / "history-temp"
    history_temp.mkdir()
    history = build_history_render_snapshot(
        "p1", version_id, ["film.html"], history_temp)
    try:
        history_local = {
            item["src"] for item in history.report()["resources"]}
        assert history.path_for("img/css-bg.png").read_bytes() == b"cssbg"
        assert history.path_for("img/bg1.png").read_bytes() == b"bg1"
    finally:
        history.cleanup()

    expected = {
        "css/main.css", "film.html", "img/base.png", "img/bg1.png",
        "img/bg2.png", "img/css-bg.png", "img/large.png", "img/small.png",
        "js/app.js", "js/helper.js", "media/clip.mp4", "obj/figure.svg",
        "scenes/a.html",
    }
    assert closure_local == live_local == history_local == expected
    false_positives = {
        "img/comment.png", "img/string.png", "img/script.png", "js/fake.js",
        "nav/page.html",
    }
    assert false_positives.isdisjoint(closure_local)
    assert all("cdn.example.com" not in item for item in closure_local)


# ------------------------------- B1 closure truthfulness: local SHA, issues


def _consumer_modules():
    from tools import audit_film_project_migrations as auditor
    from video_director import film_migration_batch as migration_batch
    from video_director import project_history
    return auditor, migration_batch, project_history


def _local_manifest_project(
    tmp_path, monkeypatch, pid: str, *, asset_type: str, rel: str,
    data: bytes, declared: str | None = "sha256",
):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    root.mkdir(parents=True)
    film = (
        _simple_film("local-asset") if asset_type == "video"
        else "<html><body><section>scene</section></body></html>").encode("utf-8")
    _write(root, "film.html", film)
    _write(root, rel, data)
    entry = {"id": "local-asset", "type": asset_type, "file": rel}
    if declared == "sha256":
        entry["sha256"] = _sha(data)
    elif declared == "content_hash":
        entry["content_hash"] = _sha(data)[:24]
    _manifest(root, [entry])
    # An empty Catalog is still a real Catalog file: the same ID is absent.
    _catalog(storage, {})
    return storage, root, film, entry


@pytest.mark.parametrize(("asset_type", "rel", "data"), [
    ("video", "media/a.mp4", b"local-media-bytes"),
    ("lut", "assets/luts/look.cube", b"LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"),
])
@pytest.mark.parametrize("declared", ["sha256", "content_hash", None])
def test_local_manifest_sha_match_is_present_without_catalog_entry(
        tmp_path, monkeypatch, asset_type, rel, data, declared):
    storage, _root, film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, "p-local-match", asset_type=asset_type,
        rel=rel, data=data, declared=declared)
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-local-match")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    asset = nodes["asset:local-asset"]

    assert asset["status"] == "PRESENT"
    assert asset["reason"] is None
    assert asset["sha256"] == _sha(data)
    assert asset["size_bytes"] == len(data)
    assert asset["storage_scope"] == "project"
    assert graph["catalog"]["status"] == "PRESENT"
    assert graph["issues"] == []
    assert report["issues"] == []
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert report["node_count"] == len(report["nodes"])
    assert all(not str(node["ref"]).startswith("asset:") for node in report["nodes"])

    assert project_history._closure_status(report) == "COMPLETE"
    assert migration_batch._closure_outcome("p-local-match", [])["status"] == "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-local-match", _sha(film))
    assert census["state"] == "VALID"
    assert census["missing_count"] == 0
    assert census["unresolved_count"] == 0


@pytest.mark.parametrize(("asset_type", "rel", "initial"), [
    ("video", "media/a.mp4", b"local-media-original"),
    ("lut", "assets/luts/look.cube", b"LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"),
])
@pytest.mark.parametrize("declared", ["sha256", "content_hash"])
def test_tampered_local_manifest_asset_surfaces_content_mismatch(
        tmp_path, monkeypatch, asset_type, rel, initial, declared):
    storage, root, film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, "p-local-tamper", asset_type=asset_type,
        rel=rel, data=initial, declared=declared)
    auditor, migration_batch, project_history = _consumer_modules()
    tampered = initial + b"-tampered"
    _write(root, rel, tampered)
    catalog_path = storage / "assets" / "catalog.json"
    manifest_path = root / "assets" / "manifest.json"
    before_tree = _tree_state(storage)
    before_catalog = catalog_path.read_bytes()
    before_manifest = manifest_path.read_bytes()

    first = compute_dependency_closure("p-local-tamper")
    second = compute_dependency_closure("p-local-tamper")

    assert _tree_state(storage) == before_tree
    assert catalog_path.read_bytes() == before_catalog
    assert manifest_path.read_bytes() == before_manifest
    assert json.dumps(first, sort_keys=True, ensure_ascii=False) == (
        json.dumps(second, sort_keys=True, ensure_ascii=False))

    graph = first["asset_graph"]
    asset = next(node for node in graph["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "local-asset")
    assert asset["status"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["reason"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["sha256"] == _sha(tampered)
    assert asset["storage_scope"] == "project"
    assert first["issues"] == graph["issues"]
    assert any(
        issue["node_id"] == "asset:local-asset"
        and issue["status"] == "MANIFEST_CONTENT_MISMATCH"
        and issue["reason"] == "MANIFEST_CONTENT_MISMATCH"
        for issue in graph["issues"]
    )
    # Existing history consumers ignore project-scope Asset nodes, so the
    # project-relative unresolved entry is what makes the closure incomplete.
    assert any(
        item["ref"] == rel
        and item["reason"] == "MANIFEST_CONTENT_MISMATCH"
        and item["status"] == "MANIFEST_CONTENT_MISMATCH"
        and item["asset_id"] == "local-asset"
        and item["node_id"] == "asset:local-asset"
        and item["discovered_from"] == "assets/manifest.json"
        for item in first["unresolved"]
    )
    assert first["node_count"] == len(first["nodes"])
    assert all(not str(node["ref"]).startswith("asset:") for node in first["nodes"])
    assert project_history._closure_status(first) == "UNRESOLVED_ASSETS"
    assert project_history._closure_status(first) != "COMPLETE"

    outcome = migration_batch._closure_outcome("p-local-tamper", [])
    assert outcome["status"] == "BLOCKED"
    assert outcome["status"] != "MIGRATED"
    assert outcome["reason_code"] == "ASSET_DEPENDENCY_UNRESOLVED"
    assert outcome["closure_status"] == "UNRESOLVED_ASSETS"

    census = auditor._inspect_asset_dependency_closure(
        storage, "p-local-tamper", _sha(film))
    assert census["state"] == "UNRESOLVED"
    assert census["state"] != "VALID"
    assert census["unresolved_count"] >= 1
    assert census["missing_count"] == 0
    # Consumer reads stayed read-only as well.
    assert _tree_state(storage) == before_tree
    assert catalog_path.read_bytes() == before_catalog
    assert manifest_path.read_bytes() == before_manifest


def test_missing_local_manifest_file_is_missing_not_present(tmp_path, monkeypatch):
    storage, root, film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, "p-local-gone", asset_type="video",
        rel="media/a.mp4", data=b"gone-media")
    auditor, migration_batch, project_history = _consumer_modules()
    (root / "media" / "a.mp4").unlink()

    report = compute_dependency_closure("p-local-gone")
    legacy = _nodes(report)["media/a.mp4"]
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "local-asset")

    assert legacy["status"] == "MISSING"
    assert asset["status"] == "MISSING"
    assert asset["reason"] == "PROJECT_FILE_MISSING"
    assert asset["sha256"] is None
    assert any(item["ref"] == "media/a.mp4" for item in report["missing"])
    blockers = [item for item in report["unresolved"]
                if item.get("ref") == "<missing-dependencies>"]
    assert blockers == [{
        "ref": "<missing-dependencies>",
        "discovered_from": "closure",
        "reason": "ASSET_DEPENDENCY_MISSING",
    }]
    assert report["node_count"] == len(report["nodes"])
    assert all(not str(node["ref"]).startswith("asset:") for node in report["nodes"])
    assert project_history._closure_status(report) == "MISSING_ASSETS"
    outcome = migration_batch._closure_outcome("p-local-gone", [])
    assert outcome["status"] == "MISSING_ASSET"
    assert outcome["closure_status"] == "MISSING_ASSETS"
    assert outcome["missing_count"] == 1
    assert outcome["unresolved_count"] >= 1
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-local-gone", _sha(film))
    assert census["missing_count"] == 1
    assert census["unresolved_count"] >= 1
    assert census["state"] == "UNRESOLVED"
    assert census["state"] != "VALID"


@pytest.mark.parametrize("failure", ["changed", "unreadable"])
def test_local_manifest_asset_changed_or_unreadable_is_unknown(
        tmp_path, monkeypatch, failure):
    _storage, root, _film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, f"p-local-{failure}", asset_type="video",
        rel="media/a.mp4", data=b"local-media")
    _auditor, migration_batch, project_history = _consumer_modules()
    target = (root / "media" / "a.mp4").resolve()
    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot

    def failing_snapshot(path):
        if Path(path) == target:
            if failure == "unreadable":
                raise OSError("simulated local read failure")
            snapshot = real_snapshot(path)
            snapshot["stable"] = False
            return snapshot
        return real_snapshot(path)

    monkeypatch.setattr(closure, "_snapshot", failing_snapshot)
    report = compute_dependency_closure(f"p-local-{failure}")
    legacy = _nodes(report)["media/a.mp4"]
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "local-asset")

    assert legacy["status"] == "UNKNOWN"
    assert asset["status"] in {"CHANGED_DURING_READ", "UNREADABLE"}
    assert asset["sha256"] is None
    assert project_history._closure_status(report) == "UNKNOWN_ASSETS"
    assert project_history._closure_status(report) != "COMPLETE"
    assert any(item["ref"] == "media/a.mp4"
               for item in report["unresolved"])
    outcome = migration_batch._closure_outcome(f"p-local-{failure}", [])
    assert outcome["status"] != "MIGRATED"
    assert outcome["closure_status"] == "UNKNOWN_ASSETS"
    assert str(target) not in json.dumps(report, ensure_ascii=False)


def test_shared_missing_catalog_entry_propagates_to_missing_summary(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-shared-missing"
    root.mkdir(parents=True)
    film = _simple_film("lib-missing").encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "media/a.mp4", b"clip-bytes")
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-shared-missing")
    graph = report["asset_graph"]
    asset = next(node for node in graph["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "lib-missing")
    assert asset["status"] == "CATALOG_ENTRY_MISSING"
    assert asset["storage_scope"] == "unknown"
    assert any(
        issue["asset_id"] == "lib-missing"
        and issue["status"] == "CATALOG_ENTRY_MISSING"
        for issue in graph["issues"]
    )
    entry = next(item for item in report["missing"]
                 if item["ref"] == "asset:lib-missing")
    assert entry["status"] == "CATALOG_ENTRY_MISSING"
    assert entry["reason"] == "CATALOG_ENTRY_MISSING"
    assert entry["node_id"] == "asset:lib-missing"
    assert entry["asset_id"] == "lib-missing"
    assert project_history._closure_status(report) == "MISSING_ASSETS"
    outcome = migration_batch._closure_outcome("p-shared-missing", [])
    assert outcome["status"] == "MISSING_ASSET"
    assert outcome["closure_status"] == "MISSING_ASSETS"
    assert outcome["missing_count"] == 1
    assert [item for item in report["unresolved"]
            if item.get("ref") == "<missing-dependencies>"] == [{
        "ref": "<missing-dependencies>",
        "discovered_from": "closure",
        "reason": "ASSET_DEPENDENCY_MISSING",
    }]
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-shared-missing", _sha(film))
    assert census["missing_count"] == 1
    assert census["unresolved_count"] >= 1
    assert census["state"] == "UNRESOLVED"
    assert census["state"] != "VALID"


def test_shared_content_mismatch_propagates_to_unresolved_summary(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-shared-mismatch"
    root.mkdir(parents=True)
    film = _simple_film("lib-asset").encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "media/a.mp4", b"clip-bytes")
    library_data = b"library-v1"
    entry = _library_asset(storage, "lib-asset", library_data)
    library_file = Path(entry["file"])
    _catalog(storage, {"lib-asset": entry})
    library_file.write_bytes(b"library-v2-tampered")
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-shared-mismatch")
    graph = report["asset_graph"]
    asset = next(node for node in graph["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "lib-asset")
    assert asset["status"] == "CONTENT_MISMATCH"
    assert asset["reason"] == "CATALOG_CONTENT_HASH_MISMATCH"
    assert asset["storage_scope"] == "asset_library"
    issue_entry = next(item for item in report["unresolved"]
                       if item["ref"] == "asset:lib-asset")
    assert issue_entry["status"] == "CONTENT_MISMATCH"
    assert issue_entry["reason"] == "CATALOG_CONTENT_HASH_MISMATCH"
    assert issue_entry["asset_id"] == "lib-asset"
    assert project_history._closure_status(report) == "UNRESOLVED_ASSETS"
    outcome = migration_batch._closure_outcome("p-shared-mismatch", [])
    assert outcome["status"] == "BLOCKED"
    assert outcome["reason_code"] == "ASSET_DEPENDENCY_UNRESOLVED"
    assert outcome["status"] != "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-shared-mismatch", _sha(film))
    assert census["state"] == "UNRESOLVED"
    assert census["unresolved_count"] >= 1
    assert str(library_file) not in json.dumps(report, ensure_ascii=False)


def test_closure_inline_module_importmap_and_diagnostics_are_truthful(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-inline-closure"
    root.mkdir(parents=True)
    film = _simple_film().replace(
        "</body>", '<iframe src="scenes/a.html"></iframe></body>').encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "media/a.mp4", b"clip-bytes")
    _write(root, "scenes/a.html", (
        b'<html><head><script type="importmap">'
        b'{"imports": {"lib": "./mods/lib.js", "@app/": "./mods/"}, '
        b'"scopes": {"./app/": {"@app/": "./scoped/"}}}</script></head>'
        b'<body><script type="module">'
        b'import "lib"; import "@app/main.js"; import "./mods/extra.js";'
        b'import("unmapped-pkg");'
        b'const d = await import(modulePath);'
        b'</script></body></html>'))
    _write(root, "scenes/mods/lib.js", b"export const lib = 1;")
    _write(root, "scenes/mods/main.js", b"export const main = 1;")
    _write(root, "scenes/mods/extra.js", b"export const extra = 1;")
    auditor, migration_batch, project_history = _consumer_modules()

    first = compute_dependency_closure("p-inline-closure")
    second = compute_dependency_closure("p-inline-closure")
    assert json.dumps(first, sort_keys=True, ensure_ascii=False) == (
        json.dumps(second, sort_keys=True, ensure_ascii=False))

    nodes = _nodes(first)
    for expected in (
        "film.html", "media/a.mp4", "scenes/a.html",
        "scenes/mods/lib.js", "scenes/mods/main.js", "scenes/mods/extra.js",
    ):
        assert nodes[expected]["status"] == "PRESENT", expected
    # Prefix map targets and bare specifiers are never fake local file nodes.
    assert "scenes/mods/" not in nodes
    assert "scenes/mods" not in nodes
    assert "scenes/unmapped-pkg" not in nodes
    assert all(not ref.endswith("/") for ref in nodes)

    bare = next(item for item in first["unresolved"]
                if item.get("kind") == "js_bare_import")
    assert bare["ref"] == "<bare-import>"
    assert bare["reason"] == "BARE_IMPORT_SPECIFIER"
    assert bare["specifier"] == "unmapped-pkg"
    assert bare["discovered_from"] == "scenes/a.html"
    assert bare["location"].startswith("scenes/a.html:script.module:")
    computed = next(item for item in first["unresolved"]
                    if item.get("kind") == "js_computed_import")
    assert computed["ref"] == "<computed-import>"
    assert computed["reason"] == "DYNAMIC_IMPORT_COMPUTED"
    assert computed["location"].startswith("scenes/a.html:script.module:")
    assert "modulePath" not in computed["location"]

    assert project_history._closure_status(first) == "UNRESOLVED_ASSETS"
    outcome = migration_batch._closure_outcome("p-inline-closure", [])
    assert outcome["status"] == "BLOCKED"
    assert outcome["status"] != "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-inline-closure", _sha(film))
    assert census["state"] == "UNRESOLVED"
    assert census["unresolved_count"] >= 2


def test_closure_malformed_importmap_is_unresolved_not_silent(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-bad-map"
    root.mkdir(parents=True)
    film = _simple_film().replace(
        "</body>", '<iframe src="scenes/a.html"></iframe></body>').encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "media/a.mp4", b"clip-bytes")
    _write(root, "scenes/a.html", (
        b'<html><head><script type="importmap">{not-json}</script></head>'
        b'<body>scene</body></html>'))
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-bad-map")
    entry = next(item for item in report["unresolved"]
                 if item.get("kind") == "importmap")
    assert entry["ref"] == "<importmap>"
    assert entry["reason"] == "IMPORTMAP_JSON_INVALID"
    assert entry["discovered_from"] == "scenes/a.html"
    assert entry["location"].startswith("scenes/a.html:script.importmap:")
    assert all(not str(node["ref"]).startswith("asset:")
               for node in report["nodes"])
    assert project_history._closure_status(report) != "COMPLETE"
    assert migration_batch._closure_outcome("p-bad-map", [])["status"] != "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-bad-map", _sha(film))
    assert census["state"] == "UNRESOLVED"


# ------------------- FIX2: local verification vs global catalog health


def _break_catalog(storage: Path, mode: str) -> None:
    catalog = storage / "assets" / "catalog.json"
    if mode == "corrupt":
        _write(storage, "assets/catalog.json", b"{broken")
        return
    if mode == "unsafe":
        catalog.parent.mkdir(parents=True, exist_ok=True)
        if catalog.exists() or catalog.is_symlink():
            catalog.unlink()
        catalog.mkdir()
        return
    raise AssertionError(mode)


@pytest.mark.parametrize(("mode", "catalog_state"), [
    ("corrupt", "UNREADABLE"),
    ("unsafe", "UNSAFE_PATH"),
])
def test_local_manifest_match_survives_corrupt_or_unsafe_catalog(
        tmp_path, monkeypatch, mode, catalog_state):
    storage, root, film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, f"p-local-catalog-{mode}", asset_type="video",
        rel="media/a.mp4", data=b"local-media")
    _break_catalog(storage, mode)
    auditor, _migration_batch, _project_history = _consumer_modules()

    report = compute_dependency_closure(f"p-local-catalog-{mode}")
    graph = report["asset_graph"]
    asset = next(node for node in graph["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "local-asset")

    assert graph["catalog"]["status"] == catalog_state
    assert asset["status"] == "PRESENT"
    assert asset["reason"] is None
    assert asset["sha256"] == _sha(b"local-media")
    assert asset["size_bytes"] == len(b"local-media")
    assert asset["storage_scope"] == "project"
    assert not any(issue.get("asset_id") == "local-asset"
                   for issue in graph["issues"])
    # The global Catalog failure is still truthful at Catalog scope, but it
    # must not mislabel the verified project-local file.
    assert any(issue.get("node_id") == "catalog"
               and issue.get("status") == catalog_state
               for issue in graph["issues"])
    assert str(root).lower() not in json.dumps(report, ensure_ascii=False).lower()
    census = auditor._inspect_asset_dependency_closure(
        storage, f"p-local-catalog-{mode}", _sha(film))
    assert census["unresolved_count"] >= 1


@pytest.mark.parametrize("mode", ["corrupt", "unsafe"])
def test_local_manifest_mismatch_survives_corrupt_or_unsafe_catalog(
        tmp_path, monkeypatch, mode):
    storage, root, film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, f"p-local-mismatch-{mode}", asset_type="video",
        rel="media/a.mp4", data=b"local-original")
    _write(root, "media/a.mp4", b"local-tampered")
    _break_catalog(storage, mode)
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure(f"p-local-mismatch-{mode}")
    graph = report["asset_graph"]
    asset = next(node for node in graph["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "local-asset")

    assert asset["status"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["reason"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["sha256"] == _sha(b"local-tampered")
    assert asset["storage_scope"] == "project"
    assert any(
        item["ref"] == "media/a.mp4"
        and item["reason"] == "MANIFEST_CONTENT_MISMATCH"
        for item in report["unresolved"]
    )
    assert project_history._closure_status(report) != "COMPLETE"
    outcome = migration_batch._closure_outcome(f"p-local-mismatch-{mode}", [])
    assert outcome["status"] != "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, f"p-local-mismatch-{mode}", _sha(film))
    assert census["state"] != "VALID"


@pytest.mark.parametrize("failure", ["missing", "changed", "unreadable"])
def test_local_manifest_file_states_survive_corrupt_catalog(
        tmp_path, monkeypatch, failure):
    storage, root, _film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, f"p-local-state-{failure}",
        asset_type="video", rel="media/a.mp4", data=b"local-media")
    _break_catalog(storage, "corrupt")
    _auditor, migration_batch, project_history = _consumer_modules()
    if failure == "missing":
        (root / "media" / "a.mp4").unlink()
    elif failure == "changed":
        from video_director import film_dependency_closure as closure

        real_snapshot = closure._snapshot
        target = (root / "media" / "a.mp4").resolve()

        def drifting_snapshot(path):
            snapshot = real_snapshot(path)
            if Path(path) == target:
                snapshot["stable"] = False
            return snapshot

        monkeypatch.setattr(closure, "_snapshot", drifting_snapshot)
    else:
        from video_director import film_dependency_closure as closure

        real_snapshot = closure._snapshot
        target = (root / "media" / "a.mp4").resolve()

        def unreadable_snapshot(path):
            if Path(path) == target:
                raise OSError("simulated local read failure")
            return real_snapshot(path)

        monkeypatch.setattr(closure, "_snapshot", unreadable_snapshot)

    report = compute_dependency_closure(f"p-local-state-{failure}")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "local-asset")

    expected = {
        "missing": ("MISSING", "PROJECT_FILE_MISSING", "MISSING_ASSETS", "MISSING_ASSET"),
        "changed": ("CHANGED_DURING_READ", "CHANGED_DURING_READ", "UNKNOWN_ASSETS", "BLOCKED"),
        "unreadable": ("UNREADABLE", "READ_FAILED", "UNKNOWN_ASSETS", "BLOCKED"),
    }[failure]
    assert asset["status"] == expected[0]
    assert asset["reason"] == expected[1]
    assert asset["storage_scope"] == "project"
    assert asset["sha256"] is None
    assert project_history._closure_status(report) == expected[2]
    assert project_history._closure_status(report) != "COMPLETE"
    outcome = migration_batch._closure_outcome(f"p-local-state-{failure}", [])
    assert outcome["status"] == expected[3]
    assert outcome["status"] != "MIGRATED"
    assert str(root).lower() not in json.dumps(report, ensure_ascii=False).lower()


def test_local_manifest_unsafe_path_still_fails_closed_with_corrupt_catalog(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-local-unsafe-corrupt"
    root.mkdir(parents=True)
    film = _simple_film()
    _write(root, "film.html", film.encode("utf-8"))
    _write(root, "media/a.mp4", b"clip-bytes")
    _manifest(root, [{"id": "escape-asset", "file": "../../escape.mp4"}])
    _break_catalog(storage, "corrupt")
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-local-unsafe-corrupt")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "escape-asset")

    assert asset["status"] == "UNSAFE_PATH"
    assert asset["reason"] == "UNSAFE_PATH_TRAVERSAL"
    assert any(
        item["ref"] == "../../escape.mp4"
        and item["reason"] == "MANIFEST_PATH_ESCAPES_PROJECT"
        for item in report["unresolved"]
    )
    assert project_history._closure_status(report) != "COMPLETE"
    assert migration_batch._closure_outcome(
        "p-local-unsafe-corrupt", [])["status"] != "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-local-unsafe-corrupt", _sha(film.encode("utf-8")))
    assert census["state"] == "UNRESOLVED"
    assert census["state"] != "VALID"


@pytest.mark.parametrize("mode", ["corrupt", "unsafe"])
def test_shared_library_asset_still_fails_closed_on_catalog_issue(
        tmp_path, monkeypatch, mode):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / f"p-shared-catalog-{mode}"
    root.mkdir(parents=True)
    film = _simple_film("lib-asset").encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "media/a.mp4", b"clip-bytes")
    _break_catalog(storage, mode)
    auditor, migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure(f"p-shared-catalog-{mode}")
    graph = report["asset_graph"]
    asset = next(node for node in graph["nodes"]
                 if node.get("node_type") == "asset"
                 and node.get("asset_id") == "lib-asset")
    catalog_state = "UNREADABLE" if mode == "corrupt" else "UNSAFE_PATH"

    assert asset["status"] == catalog_state
    assert asset["reason"] in {"CATALOG_CORRUPT", "CATALOG_PATH_UNSAFE"}
    assert asset["storage_scope"] != "project"
    assert any(
        issue.get("asset_id") == "lib-asset"
        and issue.get("status") == catalog_state
        for issue in graph["issues"]
    )
    assert project_history._closure_status(report) == "UNRESOLVED_ASSETS"
    outcome = migration_batch._closure_outcome(f"p-shared-catalog-{mode}", [])
    assert outcome["status"] == "BLOCKED"
    assert outcome["status"] != "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, f"p-shared-catalog-{mode}", _sha(film))
    assert census["state"] == "UNRESOLVED"
    assert census["state"] != "VALID"


def test_missing_only_asset_graph_blocker_is_single_deterministic_and_preserves_details(
        tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-multi-missing"
    root.mkdir(parents=True)
    film = _simple_film("shared-missing").encode("utf-8")
    _write(root, "film.html", film)
    _write(root, "media/a.mp4", b"clip-bytes")
    _manifest(root, [{
        "id": "local-missing", "type": "video", "file": "media/missing.mp4",
        "sha256": _sha(b"missing-bytes"),
    }])
    auditor, migration_batch, project_history = _consumer_modules()

    first = compute_dependency_closure("p-multi-missing")
    second = compute_dependency_closure("p-multi-missing")

    assert json.dumps(first, sort_keys=True, ensure_ascii=False) == (
        json.dumps(second, sort_keys=True, ensure_ascii=False))
    blockers = [item for item in first["unresolved"]
                if item.get("ref") == "<missing-dependencies>"]
    assert blockers == [{
        "ref": "<missing-dependencies>",
        "discovered_from": "closure",
        "reason": "ASSET_DEPENDENCY_MISSING",
    }]
    assert [item["ref"] for item in first["unresolved"]] == [
        "<missing-dependencies>"]
    missing_refs = [item["ref"] for item in first["missing"]]
    assert "media/missing.mp4" in missing_refs
    assert "asset:shared-missing" in missing_refs
    assert len(missing_refs) == len(set(missing_refs)) == 2
    issues = first["asset_graph"]["issues"]
    assert first["issues"] == issues
    assert {
        (issue.get("asset_id"), issue.get("status"), issue.get("reason"))
        for issue in issues
    } >= {
        ("shared-missing", "CATALOG_ENTRY_MISSING", "CATALOG_ENTRY_MISSING"),
        ("local-missing", "MISSING", "PROJECT_FILE_MISSING"),
    }
    assert project_history._closure_status(first) == "MISSING_ASSETS"
    outcome = migration_batch._closure_outcome("p-multi-missing", [])
    assert outcome["status"] == "MISSING_ASSET"
    assert outcome["closure_status"] == "MISSING_ASSETS"
    assert outcome["missing_count"] == 2
    assert outcome["unresolved_count"] == 1
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-multi-missing", _sha(film))
    assert census["missing_count"] == 2
    assert census["unresolved_count"] == 1
    assert census["state"] == "UNRESOLVED"
    assert census["state"] != "VALID"


def _narration_migration_ir(*, asset_id: str | None = None) -> CompositionIR:
    return CompositionIR.model_validate({
        "project": {"width": 320, "height": 180, "fps": 24, "duration": 1},
        "scenes": [{
            "id": "scene-narration", "start": 0, "duration": 1, "text": "旁白",
            "layers": [{
                "id": "still-layer", "type": "image", "asset_id": "still-asset",
                "start": 0, "duration": 1,
            }],
        }],
        "audio": [{
            "id": "narration-track", "type": "narration", "asset_id": asset_id,
            "start": 0, "duration": 1, "source_in": 0, "source_out": 1,
            "volume": 0.75,
        }],
    })


def _migration_project_with_narration(tmp_path, monkeypatch, pid: str):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    _write(root, "assets/still.png", b"still-bytes")
    _write(root, "audio/narration.mp3", b"synthesized-narration")
    _manifest(root, [
        {"id": "still-asset", "type": "image", "file": "assets/still.png"},
    ])
    return storage, root


def test_generated_narration_is_local_file_dependency_without_asset_identity(
        tmp_path, monkeypatch):
    storage, root = _migration_project_with_narration(
        tmp_path, monkeypatch, "p-narration-local")
    auditor, migration_batch, project_history = _consumer_modules()
    result = fd.build_film_from_composition("p-narration-local", _narration_migration_ir())
    for rel, page in result["pages"].items():
        _write(root, rel, page.encode("utf-8"))
    _write(root, "film.html", fd.serialize_film(result["document"]).encode("utf-8"))

    report = compute_dependency_closure("p-narration-local")
    nodes = _nodes(report)
    graph = report["asset_graph"]
    graph_nodes = {node["id"]: node for node in graph["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in graph["edges"]}

    assert nodes["audio/narration.mp3"]["status"] == "PRESENT"
    assert nodes["audio/narration.mp3"]["sha256"] == _sha(b"synthesized-narration")
    assert "asset:narration" not in graph_nodes
    assert "asset:narration" not in {item["ref"] for item in report["missing"]}
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert report["external"] == []
    assert graph["issues"] == []
    assert ("clip:audio-narration-track", "references", "file:audio/narration.mp3") in edges
    assert project_history._closure_status(report) == "COMPLETE"
    assert migration_batch._closure_outcome("p-narration-local", [])["status"] == "MIGRATED"
    census = auditor._inspect_asset_dependency_closure(
        storage, "p-narration-local",
        _sha((root / "film.html").read_bytes()))
    assert census["state"] == "VALID"


def test_supplied_narration_asset_id_still_validates_asset_graph_identity(
        tmp_path, monkeypatch):
    storage, root = _migration_project_with_narration(
        tmp_path, monkeypatch, "p-narration-real")
    _write(root, "assets/narration.wav", b"real-narration")
    _manifest(root, [
        {"id": "still-asset", "type": "image", "file": "assets/still.png"},
        {"id": "narration-real", "type": "audio", "file": "assets/narration.wav",
         "sha256": _sha(b"real-narration")},
    ])
    result = fd.build_film_from_composition(
        "p-narration-real", _narration_migration_ir(asset_id="narration-real"))
    for rel, page in result["pages"].items():
        _write(root, rel, page.encode("utf-8"))
    _write(root, "film.html", fd.serialize_film(result["document"]).encode("utf-8"))
    _consumer_modules()

    report = compute_dependency_closure("p-narration-real")
    graph_nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"])
             for edge in report["asset_graph"]["edges"]}
    asset = graph_nodes["asset:narration-real"]
    assert asset["status"] == "PRESENT"
    assert asset["reason"] is None
    assert asset["storage_scope"] == "project"
    assert asset["sha256"] == _sha(b"real-narration")
    assert asset["size_bytes"] == len(b"real-narration")
    assert asset["integrity_status"] == "VERIFIED"
    assert ("clip:audio-narration-track", "references", "asset:narration-real") in edges
    assert report["missing"] == []

    (root / "assets/narration.wav").unlink()
    report_missing = compute_dependency_closure("p-narration-real")
    missing_asset = next(
        node for node in report_missing["asset_graph"]["nodes"]
        if node.get("id") == "asset:narration-real"
    )
    assert missing_asset["status"] == "MISSING"
    assert missing_asset["reason"] == "PROJECT_FILE_MISSING"
    assert any(item["ref"] == "assets/narration.wav" for item in report_missing["missing"])


def test_missing_local_narration_file_remains_missing_dependency(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-narration-gone"
    root.mkdir(parents=True)
    _write(root, "film.html", (
        b'<!doctype html><html><head><meta charset="utf-8">'
        b'<meta name="viewport" content="width=64,height=64"></head>'
        b'<body><section id="t1" data-label="scene">'
        b'<audio id="audio-1" src="audio/narration.mp3#t=0,1" at="0" '
        b'data-role="narration"></audio>'
        b"</section></body></html>"
    ))
    _auditor, _migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-narration-gone")
    nodes = _nodes(report)
    assert nodes["audio/narration.mp3"]["status"] == "MISSING"
    assert any(item["ref"] == "audio/narration.mp3" for item in report["missing"])
    assert project_history._closure_status(report) == "MISSING_ASSETS"


BGM_ASSET_ID = "bgm-calm-piano-pad"
BGM_REL_FILE = "bgm/calm-piano-pad.mp3"
BGM_SRC = "../audio_library/bgm/calm-piano-pad.mp3#t=0,37.694"
BGM_KEY = "../audio_library/bgm/calm-piano-pad.mp3"


def _audio_library_project(
        tmp_path, monkeypatch, pid: str, *,
        audio_manifest: list[dict] | bytes | None = None,
        bgm_rel: str = BGM_REL_FILE,
        bgm_data: bytes | None = b"bgm-library-bytes",
        clip_src: str | None = BGM_SRC,
        clip_asset_id: str | None = BGM_ASSET_ID,
        manifest_id: str = BGM_ASSET_ID,
        manifest_rel: str | None = None,
        film_extra: str = "",
):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / pid
    root.mkdir(parents=True)
    audio_root = storage / "audio_library"
    bgm_path = audio_root / bgm_rel
    bgm_path.parent.mkdir(parents=True, exist_ok=True)
    if bgm_data is not None:
        bgm_path.write_bytes(bgm_data)
    if audio_manifest is not None:
        manifest_path = audio_root / "audio_manifest.json"
        if isinstance(audio_manifest, bytes):
            manifest_path.write_bytes(audio_manifest)
        else:
            manifest_path.write_text(json.dumps(audio_manifest), encoding="utf-8")
    if manifest_rel is not None:
        manifest_file = audio_root / manifest_rel
    else:
        manifest_file = bgm_path
    _manifest(root, [{
        "id": manifest_id, "type": "bgm", "file": str(manifest_file),
    }])
    audio_attr = (
        f'<audio id="audio-5" src="{clip_src}" at="0" data-role="bgm" '
        f'data-asset-id="{clip_asset_id}"></audio>'
        if clip_src is not None and clip_asset_id is not None
        else '<audio id="audio-5" src="../audio_library/bgm/calm-piano-pad.mp3#t=0,1" '
             'at="0" data-role="bgm"></audio>'
    )
    _write(root, "film.html", (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=64,height=64"></head>'
        f'<body><section id="t1" data-label="scene">{audio_attr}{film_extra}'
        "</section></body></html>"
    ).encode("utf-8"))
    return storage, root, audio_root, bgm_path


def _audio_entry(asset_id: str = BGM_ASSET_ID, file: str = BGM_REL_FILE) -> dict:
    return {
        "asset_id": asset_id,
        "file": file,
        "type": "bgm",
        "license": {
            "source": "self-generated", "commercial_use": True,
            "attribution_required": False,
        },
    }


def test_registered_audio_library_bgm_resolves_as_shared_dependency(
        tmp_path, monkeypatch):
    storage, root, _audio_root, bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-ok",
        audio_manifest=[_audio_entry()],
    )
    _consumer_modules()

    report = compute_dependency_closure("p-audio-ok")
    nodes = _nodes(report)
    graph = report["asset_graph"]
    graph_nodes = {node["id"]: node for node in graph["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"])
             for edge in graph["edges"]}
    asset = graph_nodes[f"asset:{BGM_ASSET_ID}"]

    assert asset["status"] == "PRESENT"
    assert asset["reason"] is None
    assert asset["storage_scope"] == "audio_library"
    assert asset["asset_type"] == "bgm"
    assert asset["sha256"] == _sha(b"bgm-library-bytes")
    assert asset["size_bytes"] == len(b"bgm-library-bytes")
    assert asset["integrity_status"] == "UNKNOWN"
    assert asset["integrity_reason"] == "NO_HASH_DECLARED"
    assert f"file:{BGM_KEY}" in graph_nodes
    assert graph_nodes[f"file:{BGM_KEY}"]["storage_scope"] == "audio_library"
    assert graph_nodes[f"file:{BGM_KEY}"]["status"] == "PRESENT"
    assert nodes[BGM_KEY]["status"] == "PRESENT"
    assert ("clip:audio-5", "references", f"asset:{BGM_ASSET_ID}") in edges
    assert (f"asset:{BGM_ASSET_ID}", "references", f"file:{BGM_KEY}") in edges
    assert ("clip:audio-5", "references", f"file:{BGM_KEY}") in edges
    assert ("file:film.html", "references", f"file:{BGM_KEY}") in edges
    assert not any(issue.get("asset_id") == BGM_ASSET_ID for issue in graph["issues"])
    assert not any(
        BGM_ASSET_ID in str(issue.get("status")) for issue in graph["issues"]
    )
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert report["external"] == []
    assert str(tmp_path).lower() not in json.dumps(report, ensure_ascii=False).lower()
    assert str(bgm_path).lower() not in json.dumps(report, ensure_ascii=False).lower()
    assert project_history_closure_status(report) == "COMPLETE"


def project_history_closure_status(report):
    _auditor, _migration_batch, project_history = _consumer_modules()
    return project_history._closure_status(report)


def test_audio_library_clip_only_bgm_resolves_without_project_manifest_record(
        tmp_path, monkeypatch):
    _storage, root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-clip-only",
        audio_manifest=[_audio_entry()],
    )
    _manifest(root, [])
    report = compute_dependency_closure("p-audio-clip-only")
    graph_nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    asset = graph_nodes[f"asset:{BGM_ASSET_ID}"]
    assert asset["status"] == "PRESENT"
    assert asset["storage_scope"] == "audio_library"
    assert asset["sha256"] == _sha(b"bgm-library-bytes")
    assert asset["integrity_status"] == "UNKNOWN"
    assert asset["integrity_reason"] == "NO_HASH_DECLARED"
    assert _nodes(report)[BGM_KEY]["status"] == "PRESENT"
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert report["external"] == []
    assert project_history_closure_status(report) == "COMPLETE"


def test_audio_library_preserves_existing_external_url_behavior(tmp_path, monkeypatch):
    storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-external",
        audio_manifest=[_audio_entry()],
        film_extra='<img id="remote" src="https://cdn.example.com/x.png">',
    )
    report = compute_dependency_closure("p-audio-external")
    external = {(item["ref"], item["discovered_from"]) for item in report["external"]}
    assert ("https://cdn.example.com/x.png", "film.html") in external
    assert not any("audio_library" in str(ref) for ref, _ in external)


@pytest.mark.parametrize("manifest_kind", ["absent", "empty"])
def test_audio_library_missing_registration_fails_closed(
        tmp_path, monkeypatch, manifest_kind):
    audio_manifest = None if manifest_kind == "absent" else []
    _storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, f"p-audio-missing-reg-{manifest_kind}",
        audio_manifest=audio_manifest,
    )
    report = compute_dependency_closure(f"p-audio-missing-reg-{manifest_kind}")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "AUDIO_LIBRARY_ENTRY_MISSING"
    assert asset["reason"] in {
        "AUDIO_LIBRARY_ENTRY_MISSING", "AUDIO_LIBRARY_MANIFEST_MISSING",
    }
    assert asset["storage_scope"] == "audio_library"
    assert any(issue.get("asset_id") == BGM_ASSET_ID for issue in report["issues"])
    assert report["missing"] or report["unresolved"]
    assert project_history_closure_status(report) != "COMPLETE"


@pytest.mark.parametrize(("payload", "reason"), [
    (b"{not-json", "AUDIO_MANIFEST_JSON_INVALID"),
    (b'{"not": "a list"}', "AUDIO_MANIFEST_STRUCTURE_INVALID"),
    (b'[{"asset_id": "bgm-calm-piano-pad"}]', "AUDIO_MANIFEST_ENTRY_INVALID"),
])
def test_audio_library_malformed_manifest_fails_closed(
        tmp_path, monkeypatch, payload, reason):
    _storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-malformed", audio_manifest=payload)
    report = compute_dependency_closure("p-audio-malformed")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "AUDIO_LIBRARY_INVALID"
    assert asset["reason"] == reason
    assert asset["storage_scope"] == "audio_library"
    assert any(issue.get("asset_id") == BGM_ASSET_ID for issue in report["issues"])
    assert project_history_closure_status(report) != "COMPLETE"


def test_audio_library_duplicate_id_fails_closed(tmp_path, monkeypatch):
    _storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-duplicate",
        audio_manifest=[_audio_entry(), _audio_entry()])
    report = compute_dependency_closure("p-audio-duplicate")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "AUDIO_LIBRARY_DUPLICATE_ID"
    assert asset["reason"] == "AUDIO_MANIFEST_DUPLICATE_ID"
    assert asset["storage_scope"] == "audio_library"
    assert any(issue.get("asset_id") == BGM_ASSET_ID for issue in report["issues"])
    assert project_history_closure_status(report) != "COMPLETE"


def test_audio_library_path_traversal_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "escape.mp3").write_bytes(b"outside-audio-library")
    _storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-traversal",
        audio_manifest=[_audio_entry(file="../escape.mp3")])
    report = compute_dependency_closure("p-audio-traversal")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "UNSAFE_PATH"
    assert asset["reason"] == "AUDIO_MANIFEST_PATH_TRAVERSAL"
    assert str(tmp_path).lower() not in json.dumps(report, ensure_ascii=False).lower()
    assert project_history_closure_status(report) != "COMPLETE"


def test_audio_library_symlink_or_junction_escape_fails_closed(tmp_path, monkeypatch):
    external_dir = tmp_path / "external-audio"
    external_dir.mkdir()
    (external_dir / "calm-piano-pad.mp3").write_bytes(b"escaped-audio")
    storage, _root, audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-link",
        audio_manifest=[_audio_entry(file="linked/calm-piano-pad.mp3")],
        bgm_rel="linked/calm-piano-pad.mp3",
    )
    # Replace the real linked directory with a junction/symlink to an external dir.
    import shutil
    shutil.rmtree(audio_root / "linked")
    if not _make_directory_link(audio_root / "linked", external_dir):
        pytest.skip("directory links are unavailable on this runner")
    report = compute_dependency_closure("p-audio-link")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "UNSAFE_PATH"
    assert asset["reason"] == "UNSAFE_PATH_SYMLINK_OR_REPARSE"
    assert str(tmp_path).lower() not in json.dumps(report, ensure_ascii=False).lower()
    assert project_history_closure_status(report) != "COMPLETE"


def test_audio_library_missing_target_file_fails_closed(tmp_path, monkeypatch):
    _storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-gone",
        audio_manifest=[_audio_entry()],
        bgm_data=None,
        manifest_rel=BGM_REL_FILE,
    )
    report = compute_dependency_closure("p-audio-gone")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "MISSING"
    assert asset["reason"] == "AUDIO_LIBRARY_FILE_MISSING"
    assert asset["storage_scope"] == "audio_library"
    assert any(issue.get("asset_id") == BGM_ASSET_ID for issue in report["issues"])
    assert project_history_closure_status(report) == "MISSING_ASSETS"


@pytest.mark.parametrize("mismatch_kind", ["clip_src", "manifest_file"])
def test_audio_library_identity_file_mismatch_fails_closed(
        tmp_path, monkeypatch, mismatch_kind):
    _storage, _root, audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, f"p-audio-mismatch-{mismatch_kind}",
        audio_manifest=[_audio_entry()],
        clip_src=("../audio_library/bgm/other.mp3#t=0,37.694"
                  if mismatch_kind == "clip_src" else BGM_SRC),
        manifest_rel=("bgm/other.mp3" if mismatch_kind == "manifest_file" else None),
    )
    if mismatch_kind == "clip_src":
        (audio_root / "bgm" / "other.mp3").write_bytes(b"other-bgm")
    else:
        (audio_root / "bgm" / "other.mp3").write_bytes(b"other-bgm")
    report = compute_dependency_closure(f"p-audio-mismatch-{mismatch_kind}")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == f"asset:{BGM_ASSET_ID}")
    assert asset["status"] == "AUDIO_LIBRARY_IDENTITY_MISMATCH"
    assert asset["reason"] == "AUDIO_LIBRARY_IDENTITY_FILE_MISMATCH"
    assert asset["storage_scope"] == "audio_library"
    assert any(issue.get("asset_id") == BGM_ASSET_ID for issue in report["issues"])
    assert project_history_closure_status(report) != "COMPLETE"


def test_audio_library_does_not_auto_claim_asset_id_from_basename_or_content(
        tmp_path, monkeypatch):
    _storage, _root, _audio_root, _bgm_path = _audio_library_project(
        tmp_path, monkeypatch, "p-audio-no-auto-claim",
        audio_manifest=[_audio_entry()],
        clip_asset_id="bgm-unregistered-alias",
    )
    report = compute_dependency_closure("p-audio-no-auto-claim")
    graph_nodes = {node["id"]: node for node in report["asset_graph"]["nodes"]}
    asset = graph_nodes["asset:bgm-unregistered-alias"]
    assert asset["status"] != "PRESENT"
    assert asset["status"] in {
        "AUDIO_LIBRARY_IDENTITY_MISMATCH", "AUDIO_LIBRARY_ENTRY_MISSING",
    }
    assert asset["status"] != "PRESENT"
    assert project_history_closure_status(report) != "COMPLETE"


def test_manifest_without_hash_is_present_with_unknown_integrity(
        tmp_path, monkeypatch):
    storage, _root, _film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, "p-integrity-none", asset_type="video",
        rel="media/a.mp4", data=b"local-media", declared=None)
    _auditor, _migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-integrity-none")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == "asset:local-asset")

    assert asset["status"] == "PRESENT"
    assert asset["reason"] is None
    assert asset["sha256"] == _sha(b"local-media")
    assert asset["integrity_status"] == "UNKNOWN"
    assert asset["integrity_reason"] == "NO_HASH_DECLARED"
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert report["asset_graph"]["issues"] == []
    assert project_history._closure_status(report) == "COMPLETE"


@pytest.mark.parametrize("declared", ["sha256", "content_hash"])
def test_manifest_correct_hash_is_verified(
        tmp_path, monkeypatch, declared):
    storage, _root, _film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, f"p-integrity-{declared}", asset_type="video",
        rel="media/a.mp4", data=b"local-media", declared=declared)
    _auditor, _migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure(f"p-integrity-{declared}")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == "asset:local-asset")

    assert asset["status"] == "PRESENT"
    assert asset["integrity_status"] == "VERIFIED"
    assert asset["integrity_reason"] is None
    assert report["missing"] == []
    assert report["unresolved"] == []
    assert project_history._closure_status(report) == "COMPLETE"


def test_manifest_wrong_hash_is_mismatch_and_never_verified(
        tmp_path, monkeypatch):
    storage, root, _film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, "p-integrity-wrong", asset_type="video",
        rel="media/a.mp4", data=b"local-media-original", declared="sha256")
    _write(root, "media/a.mp4", b"local-media-tampered")
    _auditor, _migration_batch, project_history = _consumer_modules()

    report = compute_dependency_closure("p-integrity-wrong")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == "asset:local-asset")

    assert asset["status"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["reason"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["sha256"] == _sha(b"local-media-tampered")
    assert asset["integrity_status"] == "MISMATCH"
    assert asset["integrity_reason"] == "MANIFEST_CONTENT_MISMATCH"
    assert asset["integrity_status"] != "VERIFIED"
    assert project_history._closure_status(report) != "COMPLETE"
    assert project_history._closure_status(report) == "UNRESOLVED_ASSETS"


def test_manifest_integrity_uses_same_immutable_snapshot_bytes(
        tmp_path, monkeypatch):
    storage, root, _film, _entry = _local_manifest_project(
        tmp_path, monkeypatch, "p-integrity-snapshot", asset_type="video",
        rel="media/a.mp4", data=b"snapshot-bytes", declared="sha256")
    from video_director import film_dependency_closure as closure

    real_snapshot = closure._snapshot
    target = (root / "media/a.mp4").resolve()
    calls = {"count": 0}

    def snapshot_then_mutate(path):
        snapshot = real_snapshot(path)
        if Path(path) == target:
            calls["count"] += 1
            # A second read/hash for manifest verification would see this.
            (root / "media/a.mp4").write_bytes(b"mutated-after-snapshot")
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", snapshot_then_mutate)

    report = compute_dependency_closure("p-integrity-snapshot")
    asset = next(node for node in report["asset_graph"]["nodes"]
                 if node.get("id") == "asset:local-asset")
    node = _nodes(report)["media/a.mp4"]

    assert calls["count"] == 1
    assert node["status"] == "PRESENT"
    assert node["sha256"] == _sha(b"snapshot-bytes")
    assert asset["status"] == "PRESENT"
    assert asset["sha256"] == _sha(b"snapshot-bytes")
    assert asset["integrity_status"] == "VERIFIED"
    assert asset["integrity_reason"] is None
def test_snapshot_retains_data_only_for_discoverable_text_suffixes(tmp_path):
    """Large binary payloads are hashed streaming; only text is kept for parsing."""
    from video_director import film_dependency_closure as closure

    html = tmp_path / "scene.html"
    html.write_bytes(b"<html><body>scene</body></html>")
    html_snapshot = closure._snapshot(html)
    assert html_snapshot["data"] == b"<html><body>scene</body></html>"
    assert html_snapshot["sha256"] == _sha(b"<html><body>scene</body></html>")
    assert html_snapshot["stable"] is True

    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(b"[]")
    manifest_snapshot = closure._snapshot(manifest)
    assert manifest_snapshot["data"] == b"[]"
    assert manifest_snapshot["sha256"] == _sha(b"[]")

    media = tmp_path / "clip.mp4"
    media.write_bytes(b"binary-media-bytes")
    media_snapshot = closure._snapshot(media)
    assert media_snapshot["data"] is None
    assert media_snapshot["sha256"] == _sha(b"binary-media-bytes")
    assert media_snapshot["size"] == len(b"binary-media-bytes")
    assert media_snapshot["stable"] is True


def test_closure_streams_large_binary_without_whole_file_copy(tmp_path, monkeypatch):
    """Hash streaming must not retain chunks + joined copy of a large media file."""
    import tracemalloc

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-bounded-memory"
    root.mkdir(parents=True)
    _write(
        root,
        "film.html",
        b'<html><body><section><video src="media/clip.mp4"></video></section></body></html>',
    )
    _write(storage, "assets/catalog.json", b"{}")

    media_mib = 16
    block = b"\x01" * (1024 * 1024)
    media = root / "media" / "clip.mp4"
    media.parent.mkdir(parents=True)
    expected = hashlib.sha256()
    with media.open("wb") as stream:
        for _ in range(media_mib):
            stream.write(block)
            expected.update(block)
    media_size = media_mib * 1024 * 1024

    from video_director import film_dependency_closure as closure

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        report = closure.compute_dependency_closure("p-bounded-memory")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    node = _nodes(report)["media/clip.mp4"]
    assert node["status"] == "PRESENT"
    assert node["size_bytes"] == media_size
    assert node["sha256"] == expected.hexdigest()
    # The old chunks + b"".join(chunks) snapshot retained >= 2x the file.
    assert peak < media_size, (
        f"closure retained a whole-file copy: peak={peak} bytes for a "
        f"{media_size}-byte media file"
    )


# ---------------------------------------------------------------------------
# Issue #551: Asset Graph / Dependency Closure Stage 2 alignment
# ---------------------------------------------------------------------------

def _junction_project(storage: Path, pid: str) -> Path:
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", _simple_film().encode("utf-8"))
    _write(root, "media/a.mp4", b"a-bytes")
    return root


def _forbid_reads(monkeypatch, closure):
    def _must_not_read(*_args, **_kwargs):
        raise AssertionError("closure must not read data through a redirected path")
    monkeypatch.setattr(closure, "_snapshot", _must_not_read)
    monkeypatch.setattr(closure, "_load_catalog_readonly", _must_not_read)
    monkeypatch.setattr(closure, "_load_audio_library_readonly", _must_not_read)


@pytest.mark.parametrize("malformed_row", ["not-an-object", None, ["list-row"]])
def test_catalog_with_non_object_row_is_catalog_corrupt_not_partial(
        tmp_path, monkeypatch, malformed_row):
    """A non-object Catalog row must be CATALOG_CORRUPT, never skipped.

    ``asset_catalog._load_catalog`` rejects non-object rows as CATALOG_CORRUPT;
    the read-only closure loader must not accept the remaining partial Catalog
    as PRESENT or disagree with the authoritative Catalog contract.
    """
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-catalog-rows"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film("lib-asset").encode("utf-8"))
    _write(root, "media/a.mp4", b"a-bytes")
    library_data = b"library-bytes"
    library_entry = _library_asset(storage, "lib-asset", library_data)
    _manifest(root, [{
        "id": "lib-asset", "type": "video", "file": library_entry["file"],
        "content_hash": _sha(library_data)[:24],
    }])
    catalog_path = storage / "assets" / "catalog.json"
    catalog_path.write_text(
        json.dumps({"lib-asset": library_entry, "malformed": malformed_row}),
        encoding="utf-8")
    before_catalog = catalog_path.read_bytes()

    report = compute_dependency_closure("p-catalog-rows")
    graph = report["asset_graph"]

    assert graph["catalog"]["status"] == "UNREADABLE"
    assert graph["catalog"]["reason"] == "CATALOG_CORRUPT"
    assert any(
        issue.get("node_id") == "catalog"
        and issue.get("status") == "UNREADABLE"
        and issue.get("reason") == "CATALOG_CORRUPT"
        for issue in graph["issues"]
    )
    nodes = {node["id"]: node for node in graph["nodes"]}
    asset = nodes["asset:lib-asset"]
    assert asset["status"] == "UNREADABLE"
    assert asset["reason"] == "CATALOG_CORRUPT"
    assert catalog_path.read_bytes() == before_catalog
    assert str(tmp_path).lower() not in json.dumps(report, ensure_ascii=False).lower()


def test_valid_catalog_still_resolves_shared_library_asset(tmp_path, monkeypatch):
    """A valid Catalog remains PRESENT after non-object rows fail closed."""
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-catalog-valid"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film("lib-asset").encode("utf-8"))
    _write(root, "media/a.mp4", b"a-bytes")
    library_data = b"library-bytes"
    library_entry = _library_asset(storage, "lib-asset", library_data)
    _catalog(storage, {"lib-asset": library_entry})
    _manifest(root, [{
        "id": "lib-asset", "type": "video", "file": library_entry["file"],
        "content_hash": _sha(library_data)[:24],
    }])

    report = compute_dependency_closure("p-catalog-valid")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}

    assert graph["catalog"]["status"] == "PRESENT"
    assert graph["catalog"]["reason"] is None
    asset = nodes["asset:lib-asset"]
    assert asset["status"] == "PRESENT"
    assert asset["sha256"] == _sha(library_data)


def test_storage_root_junction_fails_closed_before_reads(tmp_path, monkeypatch):
    real_storage = tmp_path / "real-storage"
    _junction_project(real_storage, "p-junction")
    _catalog(real_storage, {})
    link_storage = tmp_path / "storage-link"
    assert _make_directory_link(link_storage, real_storage)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(link_storage))
    before = _tree_state(real_storage)

    from video_director import film_dependency_closure as closure

    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p-junction")
    assert excinfo.value.code == "STORAGE_PATH_UNSAFE"
    assert _tree_state(real_storage) == before


def test_storage_ancestor_junction_fails_closed_before_reads(tmp_path, monkeypatch):
    real_parent = tmp_path / "real-parent"
    real_storage = real_parent / "storage"
    _junction_project(real_storage, "p-ancestor")
    _catalog(real_storage, {})
    linked_parent = tmp_path / "linked-parent"
    assert _make_directory_link(linked_parent, real_parent)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(linked_parent / "storage"))
    before = _tree_state(real_parent)

    from video_director import film_dependency_closure as closure

    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p-ancestor")
    assert excinfo.value.code == "STORAGE_PATH_UNSAFE"
    assert _tree_state(real_parent) == before


@pytest.mark.parametrize("target_kind", ["inside-storage", "outside-storage"])
def test_project_root_junction_fails_closed_before_reads(
        tmp_path, monkeypatch, target_kind):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    if target_kind == "inside-storage":
        target = _junction_project(storage, "other-project")
    else:
        target = _junction_project(tmp_path / "outside-storage", "other-project")
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_link = storage / "p-junction"
    assert _make_directory_link(project_link, target)
    before = _tree_state(target)

    from video_director import film_dependency_closure as closure

    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p-junction")
    assert excinfo.value.code == "PROJECT_PATH_UNSAFE"
    assert _tree_state(target) == before


def test_storage_root_junction_blocks_audio_library_manifest_and_entry_access(
        tmp_path, monkeypatch):
    real_storage = tmp_path / "real-storage"
    root = real_storage / "p-audio-junction"
    root.mkdir(parents=True)
    audio_root = real_storage / "audio_library"
    (audio_root / "bgm").mkdir(parents=True)
    (audio_root / BGM_REL_FILE).write_bytes(b"bgm-library-bytes")
    (audio_root / "audio_manifest.json").write_text(
        json.dumps([_audio_entry()]), encoding="utf-8")
    _manifest(root, [{
        "id": BGM_ASSET_ID, "type": "bgm",
        "file": str(audio_root / BGM_REL_FILE),
    }])
    _write(root, "film.html", (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=64,height=64"></head>'
        '<body><section id="t1" data-label="scene">'
        f'<audio id="audio-5" src="{BGM_SRC}" at="0" data-role="bgm" '
        f'data-asset-id="{BGM_ASSET_ID}"></audio>'
        "</section></body></html>"
    ).encode("utf-8"))
    link_storage = tmp_path / "storage-link"
    assert _make_directory_link(link_storage, real_storage)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(link_storage))
    before = _tree_state(real_storage)

    from video_director import film_dependency_closure as closure

    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p-audio-junction")
    assert excinfo.value.code == "STORAGE_PATH_UNSAFE"
    assert _tree_state(real_storage) == before


def test_is_reparse_point_detects_symlink_and_reparse_attribute():
    from video_director import film_dependency_closure as closure

    class _Info:
        def __init__(self, st_mode, st_file_attributes=0):
            self.st_mode = st_mode
            self.st_file_attributes = st_file_attributes

    assert closure._is_reparse_point(_Info(stat.S_IFLNK | 0o777)) is True
    assert closure._is_reparse_point(_Info(stat.S_IFREG | 0o444, 0x400)) is True
    assert closure._is_reparse_point(_Info(stat.S_IFREG | 0o444, 0)) is False


def test_lexical_ancestry_state_reports_unknown_on_inspection_error(
        tmp_path, monkeypatch):
    from video_director import film_dependency_closure as closure

    target = tmp_path / "storage" / "p1"
    target.mkdir(parents=True)
    real_lstat = Path.lstat
    blocked = os.path.normcase(str(tmp_path / "storage"))

    def failing_lstat(self):
        if os.path.normcase(str(self)) == blocked:
            raise PermissionError("simulated inspection failure")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", failing_lstat)
    assert closure._lexical_ancestry_state(target) == "UNKNOWN"


def test_unknown_storage_ancestry_state_fails_closed(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    root = storage / "p1"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film().encode("utf-8"))
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))

    from video_director import film_dependency_closure as closure

    monkeypatch.setattr(closure, "_lexical_ancestry_state", lambda _path: "UNKNOWN")
    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p1")
    assert excinfo.value.code == "STORAGE_PATH_UNSAFE"


def test_unknown_project_ancestry_state_fails_closed(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    root = storage / "p1"
    root.mkdir(parents=True)
    _write(root, "film.html", _simple_film().encode("utf-8"))
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))

    from video_director import film_dependency_closure as closure

    real_state = closure._lexical_ancestry_state
    storage_text = os.path.normcase(os.path.abspath(str(storage)))

    def state_override(path):
        if os.path.normcase(os.path.abspath(str(path))) == storage_text:
            return "SAFE"
        assert real_state(path) is not None
        return "UNKNOWN"

    monkeypatch.setattr(closure, "_lexical_ancestry_state", state_override)
    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p1")
    assert excinfo.value.code == "PROJECT_PATH_UNSAFE"


def test_lexical_ancestry_state_detects_reparse_component_before_dotdot(
        tmp_path, monkeypatch):
    """`junction/../storage` must not be collapsed before inspection.

    ``os.path.abspath`` normalizes ``..`` away, which erased the redirect
    component from the inspected path. The original component sequence must be
    walked in order so the junction is rejected before any ``..`` can cancel it.
    """
    root = tmp_path / "root"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    assert _make_directory_link(root / "junction", external)

    from video_director import film_dependency_closure as closure

    storage_via_dotdot = root / "junction" / ".." / "storage"
    assert closure._lexical_ancestry_state(storage_via_dotdot) == "UNSAFE"


def test_storage_path_junction_segment_before_dotdot_fails_closed_before_reads(
        tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    assert _make_directory_link(root / "junction", external)
    # The normalized path looks benign: root/storage is a normal project.
    storage = root / "storage"
    _junction_project(storage, "p-dotdot")
    _catalog(storage, {})
    monkeypatch.setenv(
        "VIDEO_DIRECTOR_STORAGE_ROOT", str(root / "junction" / ".." / "storage"))
    before_external = _tree_state(external)
    before_storage = _tree_state(storage)

    from video_director import film_dependency_closure as closure

    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p-dotdot")
    assert excinfo.value.code == "STORAGE_PATH_UNSAFE"
    assert _tree_state(external) == before_external
    assert _tree_state(storage) == before_storage


def test_storage_path_junction_segment_before_dotdot_blocks_audio_library_access(
        tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    assert _make_directory_link(root / "junction", external)
    storage = root / "storage"
    project = storage / "p-dotdot-audio"
    project.mkdir(parents=True)
    audio_root = storage / "audio_library"
    (audio_root / "bgm").mkdir(parents=True)
    (audio_root / BGM_REL_FILE).write_bytes(b"bgm-library-bytes")
    (audio_root / "audio_manifest.json").write_text(
        json.dumps([_audio_entry()]), encoding="utf-8")
    _manifest(project, [{
        "id": BGM_ASSET_ID, "type": "bgm",
        "file": str(audio_root / BGM_REL_FILE),
    }])
    _write(project, "film.html", (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=64,height=64"></head>'
        '<body><section id="t1" data-label="scene">'
        f'<audio id="audio-5" src="{BGM_SRC}" at="0" data-role="bgm" '
        f'data-asset-id="{BGM_ASSET_ID}"></audio>'
        "</section></body></html>"
    ).encode("utf-8"))
    monkeypatch.setenv(
        "VIDEO_DIRECTOR_STORAGE_ROOT", str(root / "junction" / ".." / "storage"))
    before_storage = _tree_state(storage)

    from video_director import film_dependency_closure as closure

    _forbid_reads(monkeypatch, closure)
    with pytest.raises(fd.FilmError) as excinfo:
        compute_dependency_closure("p-dotdot-audio")
    assert excinfo.value.code == "STORAGE_PATH_UNSAFE"
    assert _tree_state(storage) == before_storage
