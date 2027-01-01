"""Contract regressions found by the 2026-12-29 asset-closure review.

These tests exercise the documented invariant from ``_snapshot``: the hash
recorded for a file and the references discovered from it must always describe
the same byte version.  A file that changed while being hashed stays UNKNOWN;
a file whose snapshot was stable must not be re-read for dependency discovery.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from video_director import film_dependency_closure as closure
from video_director import project_review_state as review_state


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _review_state_bytes(resource_src: str) -> bytes:
    payload = {
        "schema": review_state.REVIEW_STATE_SCHEMA,
        "items": [{
            "id": "review-1",
            "type": "annotation",
            "time": 1.0,
            "geometry": {"kind": "point", "x": 0.5, "y": 0.5},
            "resource_snapshot": {
                "resource_count": 1,
                "resources": [{"src": resource_src, "sha256": "0" * 64}],
            },
        }],
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_review_state_dependencies_come_from_the_snapshotted_bytes(tmp_path, monkeypatch):
    """Snapshot bytes and discovered review references must be the same version.

    The review state is snapshotted and hashed once.  If the file on disk is
    replaced after that snapshot (as a concurrent review save would), closure
    discovery must still use the hash-matching snapshot bytes, never a second
    independent read of the path.  Otherwise the report attributes one
    review-state hash to another version's dependencies.
    """
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    root.mkdir(parents=True)
    _write(root, "film.html", b"<html><body><section id='t1' data-label='scene'></section></body></html>")
    _write(root, "img/old.png", b"old-bytes")
    _write(root, "img/new.png", b"new-bytes")
    _write(storage, "assets/catalog.json", b"{}")

    state_path = root / ".video-director" / "reviews" / "review-state.json"
    state_path.parent.mkdir(parents=True)
    old_bytes = _review_state_bytes("img/old.png")
    new_bytes = _review_state_bytes("img/new.png")
    state_path.write_bytes(old_bytes)

    real_snapshot = closure._snapshot

    def snapshot_then_replace(path: Path):
        snapshot = real_snapshot(path)
        if path.name == "review-state.json":
            # The snapshot has already been taken and hashed; a concurrent
            # writer now replaces the file with a different version.
            state_path.write_bytes(new_bytes)
        return snapshot

    monkeypatch.setattr(closure, "_snapshot", snapshot_then_replace)

    report = closure.compute_dependency_closure("p1")
    nodes = {node["ref"]: node for node in report["nodes"]}
    review_node = nodes[".video-director/reviews/review-state.json"]
    assert review_node["status"] == "PRESENT"
    assert review_node["sha256"] == _sha(old_bytes)

    # Dependencies must match the hashed (old) review-state version.
    assert "img/old.png" in nodes
    assert "img/new.png" not in nodes
    edges = {
        (edge["from"], edge["relation"], edge["to"])
        for edge in report["edges"]
    }
    assert (
        ".video-director/reviews/review-state.json",
        "review",
        "img/old.png",
    ) in edges
    assert not any(edge["to"] == "img/new.png" for edge in report["edges"])
