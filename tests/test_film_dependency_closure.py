from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from video_director.film_dependency_closure import compute_dependency_closure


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
           b'<img src="   "><a href="page.html#frag">p</a></body></html>')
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
