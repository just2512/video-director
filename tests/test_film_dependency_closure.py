from __future__ import annotations

import hashlib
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
    root, film = _project(tmp_path, monkeypatch)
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
    with pytest.raises(Exception):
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
    with pytest.raises(Exception):
        compute_dependency_closure("../escape")
