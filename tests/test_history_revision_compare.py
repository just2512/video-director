"""Read-only revision-comparison preflight for Screening Revision A/B.

The tests bind the contract: only a trusted, strictly parsed historical
``film.html`` may be mapped, only visible clip identity/timing decides
comparability, and the project is byte-for-byte unchanged after every call --
including failures.  Temp projects/history fixtures only; no network.
"""
from __future__ import annotations

import hashlib
import json
import math

import pytest

from video_director import config
from video_director import film_document as fd
from video_director import history_git_store as git_store
from video_director import history_manifest as manifest_codec
from video_director import history_read_service as read_service
from video_director import history_revision_compare as compare
from video_director import project_history as history
from video_director import project_version_store as store_module

_STYLE = "left:0px;top:0px;width:160px;height:90px"


# ------------------------------------------------------------------- fixtures


def _film(tracks: str, *, width: int = 160, height: int = 90,
          fps: int | None = None) -> str:
    viewport = f'<meta name="viewport" content="width={width},height={height}">'
    fps_meta = f'<meta name="film-fps" content="{fps}">' if fps is not None else ""
    return (
        '<!doctype html>\n<html><head><meta charset="utf-8">'
        f"{viewport}{fps_meta}</head><body>{tracks}</body></html>"
    )


def _scene_track(*, src: str = "scenes/a.html#t=0,1", clip_id: str = "scene-frame",
                 at: str = "0", section_extra: str = "") -> str:
    return (
        f'<section id="scene" data-label="scene"{section_extra}>'
        f'<iframe id="{clip_id}" src="{src}" at="{at}" style="{_STYLE}"></iframe>'
        "</section>"
    )


def _clip_track(*, src: str = "media/clip.mp4#t=0,1", clip_id: str = "clip",
                at: str = "0", speed: str | None = None, style: str = _STYLE,
                extra: str = "", section_extra: str = "") -> str:
    speed_attr = f' speed="{speed}"' if speed is not None else ""
    return (
        f'<section id="clip-track" data-label="clip"{section_extra}>'
        f'<video id="{clip_id}" src="{src}" at="{at}"{speed_attr} '
        f'style="{style}"{extra}></video>'
        "</section>"
    )


def _base_film() -> str:
    return _film(_scene_track() + _clip_track())


def _storage(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    return storage


def _write(root, rel: str, data: bytes):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_project(pid: str, storage, film_text: str | None = None,
                  extra_files: dict[str, bytes] | None = None):
    root = storage / pid
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", (film_text or _base_film()).encode("utf-8"))
    _write(root, "scenes/a.html", b"<html><head></head><body>scene</body></html>")
    _write(root, "media/clip.mp4", b"clip-bytes")
    for rel, data in (extra_files or {}).items():
        _write(root, rel, data)
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    return root


def _save(pid: str = "p1", label: str | None = None) -> dict:
    return store_module.ProjectVersionStore(pid).save(label=label)


def _git(pid: str = "p1"):
    root = history._project_root(pid)
    return root / ".video-director/history/git", root


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint(root) -> dict[str, tuple]:
    """Every path (directories included), size and SHA-256."""
    state: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[rel] = ("link",)
        elif path.is_dir():
            state[rel] = ("dir",)
        elif path.is_file():
            data = path.read_bytes()
            state[rel] = ("file", len(data), _sha(data))
        else:
            state[rel] = ("other",)
    return state


def _codes(result: dict) -> list[str]:
    return [reason["code"] for reason in result["reasons"]]


def _mapping_ids(result: dict) -> list[str]:
    return [pair["clip_id"] for pair in result["mapping"]]


def _craft_version(pid: str, film, *, film_revision: str | None = None,
                   film_sha256: str | None = None) -> str:
    """A hand-built pinned commit (manifest/tree consistent with the CAS).

    ``film`` may be ``str`` or raw ``bytes`` (for the non-UTF-8 regression).
    Used to inject manifest-integrity defects that
    ``ProjectVersionStore.save`` would never write, without editing the
    read-only service.
    """
    git_dir, work_tree = _git(pid)
    data = film.encode("utf-8") if isinstance(film, str) else bytes(film)
    default_revision = fd.revision_of(film) if isinstance(film, str) else "0" * 16
    kind, cas = history._store_object(pid, data)
    digest = _sha(data)
    pointer = history._pointer_bytes(kind, digest, len(data))
    tree_entries = {"film.html": git_store.write_blob(git_dir, work_tree, pointer)}
    entries = [{"ref": "film.html", "kind": kind, "sha256": digest,
                "size_bytes": len(data), "cas": cas}]
    tree = git_store.build_tree(git_dir, work_tree, tree_entries)
    message = manifest_codec._message_from_manifest({
        "parents": [],
        "film_revision": (
            film_revision if film_revision is not None else default_revision),
        "film_sha256": film_sha256 if film_sha256 is not None else digest,
        "entries": entries,
    })
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree, message=message, parents=[])
    git_store.update_ref(
        git_dir, work_tree, f"{history.VERSION_REF_PREFIX}/{commit_id}", commit_id)
    return commit_id


# -------------------------------------------------------------- happy path


def test_same_version_is_comparable_and_read_only(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    saved = _save()
    version = saved["version_id"]
    before = _fingerprint(root)

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["status"] == compare.STATUS_COMPARABLE
    assert result["comparable"] is True
    assert result["reasons"] == []
    assert _mapping_ids(result) == ["scene-frame", "clip"]
    assert result["base"]["active_clips"] == result["target"]["active_clips"]
    assert result["base"]["stage"] == {"width": 160, "height": 90}
    assert result["base"]["fps"] == config.DEFAULT_FPS
    assert result["base"]["duration"] == 1.0
    assert {pair["match"] for pair in result["mapping"]} == {True}

    # No absolute project paths may leak into the observable result.
    serialized = json.dumps(result, ensure_ascii=False)
    assert str(storage) not in serialized
    assert str(root) not in serialized

    assert _fingerprint(root) == before


def test_visual_only_differences_stay_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    base_version = _save()["version_id"]

    grade = " data-film-grade='{\"version\":1,\"basic\":{\"exposure_ev\":0.5}}'"
    styled = _film(
        _scene_track()
        + _clip_track(style=_STYLE + ";opacity:0.5", extra=grade))
    (root / "film.html").write_text(styled, encoding="utf-8")
    graded_version = _save()["version_id"]

    result = compare.plan_revision_comparison(
        "p1", base_version, graded_version, 0.5)

    assert result["status"] == compare.STATUS_COMPARABLE
    assert result["reasons"] == []
    assert _mapping_ids(result) == ["scene-frame", "clip"]


def test_audio_and_volume_differences_are_reported_not_blocking(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    audio_track = (
        '<section id="audio-track" data-label="audio">'
        '<audio id="audio-1" src="media/audio.mp3#t=0,1" at="0" volume="0.5">'
        "</audio></section>"
    )
    film = _film(_scene_track() + _clip_track() + audio_track)
    root = _make_project("p1", storage, film,
                         extra_files={"media/audio.mp3": b"audio-bytes"})
    base_version = _save()["version_id"]

    changed = film.replace('volume="0.5"', 'volume="1.0"').replace(
        'id="clip" src="media/clip.mp4#t=0,1" at="0" ',
        'id="clip" src="media/clip.mp4#t=0,1" at="0" volume="0.2" ')
    (root / "film.html").write_text(changed, encoding="utf-8")
    changed_version = _save()["version_id"]

    result = compare.plan_revision_comparison(
        "p1", base_version, changed_version, 0.5)

    assert result["status"] == compare.STATUS_COMPARABLE
    assert result["reasons"] == []
    assert result["base"]["audio_active_clips"][0]["volume"] == 0.5
    assert result["target"]["audio_active_clips"][0]["volume"] == 1.0


# ------------------------------------------------------------ mapping changes


def test_clip_moved_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(at="0.2")), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "TIMING_CHANGED" in _codes(result)


def test_clip_removed_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(_film(_scene_track()), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "CLIP_ONLY_IN_BASE" in _codes(result)


def test_clip_replaced_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track()
              + _clip_track(src="media/clip2.mp4#t=0,1", clip_id="clip2")),
        encoding="utf-8")
    _write(root, "media/clip2.mp4", b"clip2-bytes")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "CLIP_ONLY_IN_BASE" in _codes(result)
    assert "CLIP_ONLY_IN_TARGET" in _codes(result)


def test_source_range_changed_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(src="media/clip.mp4#t=0,2")),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "SOURCE_RANGE_CHANGED" in _codes(result)


def test_speed_changed_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(src="media/clip.mp4#t=0,2", speed="2")),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "SPEED_CHANGED" in _codes(result)


# --------------------------------------------------------- order / hierarchy


def test_document_order_change_without_explicit_z_changes_render_order(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_clip_track() + _scene_track()), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    # No explicit z: document index is the fallback stack, so it changed.
    assert result["comparable"] is False
    assert "RENDER_ORDER_CHANGED" in _codes(result)


def test_document_order_change_with_explicit_z_is_comparable(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="1"')
              + _clip_track(section_extra=' data-render-z-index="5"')),
        encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_clip_track(section_extra=' data-render-z-index="5"')
              + _scene_track(section_extra=' data-render-z-index="1"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    # Explicit z fully determines the stack; moving document order is irrelevant.
    assert result["comparable"] is True
    assert result["reasons"] == []
    assert result["base"]["active_clips"][0]["render_rank"] == 0
    assert result["target"]["active_clips"][0]["render_rank"] == 0


def test_same_z_document_order_swap_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="1"')
              + _clip_track(section_extra=' data-render-z-index="1"')),
        encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_clip_track(section_extra=' data-render-z-index="1"')
              + _scene_track(section_extra=' data-render-z-index="1"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    # Equal z: document order is the only tie-break, so the ranks changed.
    assert result["comparable"] is False
    assert "RENDER_ORDER_CHANGED" in _codes(result)


def test_order_preserving_z_renumbering_is_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="1"')
              + _clip_track(section_extra=' data-render-z-index="5"')),
        encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="10"')
              + _clip_track(section_extra=' data-render-z-index="50"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    # Same relative stack (scene below clip) despite renumbered absolute z.
    assert result["comparable"] is True, result["reasons"]
    assert result["reasons"] == []
    base = {entry["clip_id"]: entry for entry in result["base"]["active_clips"]}
    target = {entry["clip_id"]: entry for entry in result["target"]["active_clips"]}
    assert {clip_id: entry["render_rank"] for clip_id, entry in base.items()} == {
        clip_id: entry["render_rank"] for clip_id, entry in target.items()}
    # z is informational only and may legitimately differ.
    assert base["clip"]["render_z_index"] == 5
    assert target["clip"]["render_z_index"] == 50


def test_render_order_swap_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="1"')
              + _clip_track(section_extra=' data-render-z-index="5"')),
        encoding="utf-8")
    first = _save()["version_id"]
    # Scene moves above the clip: a genuine stack-order change.
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="5"')
              + _clip_track(section_extra=' data-render-z-index="1"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "RENDER_ORDER_CHANGED" in _codes(result)


def test_out_of_range_z_that_clamps_together_is_not_a_false_change(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="2000000"')
              + _clip_track(section_extra=' data-render-z-index="3000000"')),
        encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="2000000"')
              + _clip_track(section_extra=' data-render-z-index="3500000"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is True
    assert result["reasons"] == []
    assert result["base"]["active_clips"][0]["render_z_index"] == 1_000_000


def test_clamping_changes_effective_order(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="2000000"')
              + _clip_track(section_extra=' data-render-z-index="1500000"')),
        encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="2000000"')
              + _clip_track(section_extra=' data-render-z-index="500000"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "RENDER_ORDER_CHANGED" in _codes(result)


@pytest.mark.parametrize("js_z,decimal_z", [
    ("0x10", "16"),
    ("0b10", "2"),
    ("0o10", "8"),
    ("1e1", "10"),
    ("  5  ", "5"),
])
def test_js_number_z_grammar_matches_runtime(
        tmp_path, monkeypatch, js_z, decimal_z):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=f' data-render-z-index="{js_z}"')
              + _clip_track(section_extra=' data-render-z-index="100"')),
        encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=f' data-render-z-index="{decimal_z}"')
              + _clip_track(section_extra=' data-render-z-index="100"')),
        encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is True, result["reasons"]
    assert result["reasons"] == []


def test_js_number_underscore_falls_back_to_document_index(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    (root / "film.html").write_text(
        _film(_scene_track(section_extra=' data-render-z-index="1_000"')
              + _clip_track()), encoding="utf-8")
    first = _save()["version_id"]
    # JavaScript Number("1_000") is NaN -> fallback document index 0, which is
    # exactly what the no-attribute target uses.
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track()), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is True, result["reasons"]
    assert result["base"]["active_clips"][0]["render_z_index"] == 0


def _crossfade_track(section_extra: str = "") -> str:
    # Previous fade-out is 0 and current fade-in equals the 0.2s overlap, the
    # only same-track visual overlap FilmDocument accepts.
    return (
        f'<section id="xfade-track" data-label="xfade"{section_extra}>'
        f'<video id="xf-a" src="media/clip.mp4#t=0,1" at="0" '
        f'style="{_STYLE}"></video>'
        f'<video id="xf-b" src="media/clip.mp4#t=0,1" at="0.8" fade="0.2,0" '
        f'style="{_STYLE}"></video>'
        "</section>"
    )


def test_legal_crossfade_same_track_is_comparable_and_ranks_equal(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage, _film(_crossfade_track()))
    version = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", version, version, 0.9)

    assert result["comparable"] is True, result["reasons"]
    entries = result["base"]["active_clips"]
    assert {entry["clip_id"] for entry in entries} == {"xf-a", "xf-b"}
    # Both active clips belong to one track: one rank, not duplicate activity.
    assert {entry["render_rank"] for entry in entries} == {0}


def test_extra_active_clip_on_same_track_does_not_shift_ranks(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)

    def film(*, extra_on_a: bool) -> str:
        extra = (
            f'<video id="a2" src="media/clip.mp4#t=0,1" at="0.8" fade="0.2,0" '
            f'style="{_STYLE}"></video>'
            if extra_on_a else ""
        )
        track_a = (
            '<section id="track-a" data-label="a" data-render-z-index="1">'
            f'<video id="a1" src="media/clip.mp4#t=0,1" at="0" '
            f'style="{_STYLE}"></video>{extra}</section>'
        )
        track_b = (
            '<section id="track-b" data-label="b" data-render-z-index="1">'
            f'<video id="b1" src="media/clip.mp4#t=0,1" at="0" '
            f'style="{_STYLE}"></video></section>'
        )
        return _film(track_a + track_b)

    (root / "film.html").write_text(film(extra_on_a=False), encoding="utf-8")
    first = _save()["version_id"]
    (root / "film.html").write_text(film(extra_on_a=True), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.9)

    codes = _codes(result)
    assert result["comparable"] is False
    assert "CLIP_ONLY_IN_TARGET" in codes
    # The extra clip on track A is a mapping change, not a rank shift.
    assert "RENDER_ORDER_CHANGED" not in codes


# ------------------------------------------------- same-track paint order


def _paint_pair_track(*, order: str = "ab", a_style: str = _STYLE,
                      b_style: str = _STYLE) -> str:
    """A legal same-track visual crossfade: both clips active at t=0.9."""
    clips = {
        "a": (f'<video id="xf-a" src="media/clip.mp4#t=0,1" at="0" '
              f'style="{a_style}"></video>'),
        "b": (f'<video id="xf-b" src="media/clip.mp4#t=0,1" at="0.8" '
              f'fade="0.2,0" style="{b_style}"></video>'),
    }
    return (
        '<section id="xfade-track" data-label="xfade">'
        + "".join(clips[key] for key in order)
        + "</section>"
    )


def _paint_orders(result: dict, side: str) -> dict[str, int]:
    return {
        entry["clip_id"]: entry["paint_order"]
        for entry in result[side]["active_clips"]
    }


def _compare_paint_pair(tmp_path, monkeypatch, base_film: str,
                        target_film: str) -> dict:
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage, base_film)
    first = _save()["version_id"]
    (root / "film.html").write_text(target_film, encoding="utf-8")
    second = _save()["version_id"]
    return compare.plan_revision_comparison("p1", first, second, 0.9)


def test_same_track_clip_dom_order_swap_is_not_comparable(
        tmp_path, monkeypatch):
    result = _compare_paint_pair(
        tmp_path, monkeypatch,
        _film(_paint_pair_track(order="ab")),
        _film(_paint_pair_track(order="ba")))

    # No explicit z: document order is the paint tie-break, so the top clip
    # changes even though both clips keep the same track and timing.
    assert result["comparable"] is False
    assert "PAINT_ORDER_CHANGED" in _codes(result)
    assert _paint_orders(result, "base") == {"xf-a": 0, "xf-b": 1}
    assert _paint_orders(result, "target") == {"xf-a": 1, "xf-b": 0}


def test_same_track_clip_z_index_swap_is_not_comparable(tmp_path, monkeypatch):
    result = _compare_paint_pair(
        tmp_path, monkeypatch,
        _film(_paint_pair_track(
            a_style=_STYLE + ";z-index:1", b_style=_STYLE + ";z-index:2")),
        _film(_paint_pair_track(
            a_style=_STYLE + ";z-index:2", b_style=_STYLE + ";z-index:1")))

    assert result["comparable"] is False
    assert "PAINT_ORDER_CHANGED" in _codes(result)
    assert _paint_orders(result, "base") == {"xf-a": 0, "xf-b": 1}
    assert _paint_orders(result, "target") == {"xf-a": 1, "xf-b": 0}


def test_same_track_dom_and_z_order_change_is_not_comparable(
        tmp_path, monkeypatch):
    result = _compare_paint_pair(
        tmp_path, monkeypatch,
        _film(_paint_pair_track(
            order="ab", a_style=_STYLE + ";z-index:1",
            b_style=_STYLE + ";z-index:2")),
        _film(_paint_pair_track(
            order="ba", a_style=_STYLE + ";z-index:2",
            b_style=_STYLE + ";z-index:1")))

    assert result["comparable"] is False
    assert "PAINT_ORDER_CHANGED" in _codes(result)


def test_dom_order_swap_with_z_fixing_the_stack_stays_comparable(
        tmp_path, monkeypatch):
    result = _compare_paint_pair(
        tmp_path, monkeypatch,
        _film(_paint_pair_track(
            order="ab", a_style=_STYLE + ";z-index:1",
            b_style=_STYLE + ";z-index:2")),
        _film(_paint_pair_track(
            order="ba", a_style=_STYLE + ";z-index:1",
            b_style=_STYLE + ";z-index:2")))

    # Explicit z decides the stack; moving document order paints the same frames.
    assert result["comparable"] is True, result["reasons"]
    assert _paint_orders(result, "base") == _paint_orders(result, "target")
    assert _paint_orders(result, "base") == {"xf-a": 0, "xf-b": 1}


def test_order_preserving_clip_z_renumbering_stays_comparable(
        tmp_path, monkeypatch):
    result = _compare_paint_pair(
        tmp_path, monkeypatch,
        _film(_paint_pair_track(
            a_style=_STYLE + ";z-index:1", b_style=_STYLE + ";z-index:2")),
        _film(_paint_pair_track(
            a_style=_STYLE + ";z-index:10", b_style=_STYLE + ";z-index:20")))

    assert result["comparable"] is True, result["reasons"]
    assert _paint_orders(result, "base") == {"xf-a": 0, "xf-b": 1}
    assert _paint_orders(result, "target") == {"xf-a": 0, "xf-b": 1}


def test_auto_and_zero_z_share_one_paint_group(tmp_path, monkeypatch):
    result = _compare_paint_pair(
        tmp_path, monkeypatch,
        _film(_paint_pair_track()),
        _film(_paint_pair_track(
            a_style=_STYLE + ";z-index:0", b_style=_STYLE + ";z-index:0")))

    # The runtime paints `auto` and `z-index:0` in the same DOM-order group.
    assert result["comparable"] is True, result["reasons"]
    assert _paint_orders(result, "base") == {"xf-a": 0, "xf-b": 1}
    assert _paint_orders(result, "target") == {"xf-a": 0, "xf-b": 1}


def test_multi_track_identical_paint_order_control(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    film = _film(_paint_pair_track() + _scene_track())
    _make_project("p1", storage, film)
    first = _save()["version_id"]
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.9)

    assert result["comparable"] is True, result["reasons"]
    assert _paint_orders(result, "base") == {
        "xf-a": 0, "xf-b": 1, "scene-frame": 0}
    assert _paint_orders(result, "base") == _paint_orders(result, "target")
    # Lanes keep their own stack rank; paint order stays per track.
    ranks = {entry["clip_id"]: entry["render_rank"]
             for entry in result["base"]["active_clips"]}
    assert ranks == {"xf-a": 0, "xf-b": 0, "scene-frame": 1}


def test_malformed_clip_paint_style_fails_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()  # initialize the history store
    # The strict FilmDocument contract rejects this z-index, so it can never be
    # silently downgraded to `auto` during comparison.
    malformed = _craft_version(
        "p1", _film(_paint_pair_track(a_style=_STYLE + ";z-index:1.5")))
    root = history._project_root("p1")
    before = _fingerprint(root)

    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", malformed, malformed, 0.9)

    assert _fingerprint(root) == before


# ----------------------------------------------------------- stage and time


def test_fps_mismatch_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(), fps=24), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "FPS_MISMATCH" in _codes(result)


def test_stage_mismatch_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(), width=320), encoding="utf-8")
    second = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is False
    assert "STAGE_MISMATCH" in _codes(result)


@pytest.mark.parametrize("bad_time", [
    True, False, "0.5", None, math.nan, math.inf, -math.inf, -0.1, 10 ** 400,
])
def test_invalid_time_fails_closed(tmp_path, monkeypatch, bad_time):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    version = _save()["version_id"]
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", version, version, bad_time)


def test_invalid_audio_volume_does_not_crash_comparison(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    audio_track = (
        '<section id="audio-track" data-label="audio">'
        '<audio id="audio-1" src="media/audio.mp3#t=0,1" at="0" volume="loud">'
        "</audio></section>"
    )
    _make_project("p1", storage,
                  _film(_scene_track() + _clip_track() + audio_track),
                  extra_files={"media/audio.mp3": b"audio-bytes"})
    version = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    # Audio is informational: an unparseable volume is None, never a crash.
    assert result["comparable"] is True, result["reasons"]
    assert result["base"]["audio_active_clips"][0]["volume"] is None


def test_invalid_project_and_version_ids_fail_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    version = _save()["version_id"]
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("..", version, version, 0.5)
    for bad in ("abc", "", None, "0" * 39, "0" * 41, "../../etc/passwd"):
        with pytest.raises(compare.RevisionCompareError):
            compare.plan_revision_comparison("p1", bad, version, 0.5)


def test_time_out_of_either_version_range_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    short = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(src="media/clip.mp4#t=0,2")),
        encoding="utf-8")
    longer = _save()["version_id"]

    # Exactly the end is outside the half-open timeline.
    end_result = compare.plan_revision_comparison("p1", short, short, 1.0)
    assert end_result["comparable"] is False
    assert "TIME_OUT_OF_RANGE" in _codes(end_result)

    # 1.5s is inside the longer version but outside the short one.
    mixed = compare.plan_revision_comparison("p1", short, longer, 1.5)
    assert mixed["comparable"] is False
    sides = {reason.get("side") for reason in mixed["reasons"]
             if reason["code"] == "TIME_OUT_OF_RANGE"}
    assert sides == {"base"}


def test_half_open_active_boundaries(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    track = (
        '<section id="clip-track" data-label="clip">'
        f'<video id="a" src="media/clip.mp4#t=0,1" at="0" style="{_STYLE}"></video>'
        f'<video id="b" src="media/clip.mp4#t=0,1" at="1" style="{_STYLE}"></video>'
        "</section>"
    )
    _make_project("p1", storage, _film(_scene_track() + track))
    version = _save()["version_id"]

    def active_at(moment: float) -> set[str]:
        result = compare.plan_revision_comparison("p1", version, version, moment)
        return {entry["clip_id"] for entry in result["base"]["active_clips"]}

    assert "a" in active_at(0.0)          # at == t
    assert "b" not in active_at(0.0)
    assert "a" in active_at(0.999)        # end - epsilon
    assert "a" not in active_at(1.0)      # t == end is inactive
    assert "b" in active_at(1.0)          # t == next.at is active
    assert "a" not in active_at(1.5)


# ------------------------------------------------- warning-free empty mapping


def test_empty_visible_mapping_is_never_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage,
                  _film(_scene_track(at="2", src="scenes/a.html#t=0,1")))
    version = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    assert result["mapping"] == []
    assert "NO_ACTIVE_VISUAL_MAPPING" in _codes(result)


def test_gap_only_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    gap_track = (
        '<section id="gap-track" data-label="gap">'
        '<gap id="gap-1" at="0" data-gap-duration="1"></gap></section>'
    )
    _make_project("p1", storage, _film(gap_track))
    version = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    assert result["mapping"] == []
    assert "GAP_ACTIVE" in _codes(result)
    assert result["base"]["gap_active_clips"][0]["clip_id"] == "gap-1"


def test_unmatched_only_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    unmatched_track = (
        '<section id="slot-track" data-label="slot">'
        '<unmatched id="unmatched-1" at="0" data-unmatched-duration="1" '
        'data-unmatched-requirement="预留镜头"></unmatched></section>'
    )
    _make_project("p1", storage, _film(unmatched_track))
    version = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    assert result["mapping"] == []
    assert "UNMATCHED_ACTIVE" in _codes(result)
    assert result["base"]["unmatched_active_clips"][0]["clip_id"] == "unmatched-1"


def test_hidden_only_activity_is_no_visible_mapping(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    hidden_track = (
        '<section id="hidden-track" hidden data-label="hidden">'
        f'<video id="hidden-clip" src="media/clip.mp4#t=0,1" at="0" '
        f'style="{_STYLE}"></video></section>'
    )
    _make_project("p1", storage, _film(hidden_track))
    version = _save()["version_id"]

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    assert result["base"]["hidden_active_clips"][0]["clip_id"] == "hidden-clip"
    assert "NO_ACTIVE_VISUAL_MAPPING" in _codes(result)


def test_hidden_in_both_is_comparable_but_visible_vs_hidden_is_not(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    hidden_track = (
        '<section id="hidden-track" hidden data-label="hidden">'
        f'<video id="hidden-clip" src="media/clip.mp4#t=0,1" at="0" '
        f'style="{_STYLE}"></video></section>'
    )
    root = _make_project("p1", storage, _film(
        _scene_track() + _clip_track() + hidden_track))
    hidden_version = _save()["version_id"]

    same = compare.plan_revision_comparison(
        "p1", hidden_version, hidden_version, 0.5)
    assert same["comparable"] is True
    assert "hidden-clip" not in _mapping_ids(same)
    assert "hidden-clip" in [
        entry["clip_id"] for entry in same["base"]["hidden_active_clips"]]

    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track()
              + hidden_track.replace(" hidden ", " ", 1)), encoding="utf-8")
    visible_version = _save()["version_id"]

    changed = compare.plan_revision_comparison(
        "p1", hidden_version, visible_version, 0.5)
    assert changed["comparable"] is False
    assert "CLIP_ONLY_IN_TARGET" in _codes(changed)


# ------------------------------------------------------- integrity / fail closed


def test_non_utf8_and_malformed_historical_film_fail_closed(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()  # initialize the history store

    invalid_utf8 = _craft_version(
        "p1", b"<html><head></head><body>\xff\xfe</body></html>")
    malformed = _craft_version(
        "p1", "<html><head></head><body>not a film</body></html>")
    root = history._project_root("p1")
    before = _fingerprint(root)

    for version in (invalid_utf8, malformed):
        with pytest.raises(compare.RevisionCompareError) as excinfo:
            compare.plan_revision_comparison("p1", version, version, 0.5)
        assert str(root) not in str(excinfo.value)

    assert _fingerprint(root) == before


def test_manifest_revision_and_sha_mismatch_fail_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()  # initialize the history store
    film_text = _base_film()

    wrong_revision = _craft_version(
        "p1", film_text, film_revision="0123456789abcdef")
    wrong_sha = _craft_version(
        "p1", film_text, film_sha256="0" * 64)
    root = history._project_root("p1")
    before = _fingerprint(root)

    for version in (wrong_revision, wrong_sha):
        with pytest.raises(compare.RevisionCompareError) as excinfo:
            compare.plan_revision_comparison("p1", version, version, 0.5)
        assert str(root) not in str(excinfo.value)

    assert _fingerprint(root) == before


def test_unknown_unpinned_and_corrupt_versions_fail_closed(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    saved = _save()
    version = saved["version_id"]
    git_dir, work_tree = _git("p1")

    # Unknown but syntactically valid commit id.
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", "f" * 40, version, 0.5)

    # Unpinned version.
    unpinned = _save()["version_id"]
    git_store.run_git(git_dir, work_tree, "update-ref", "-d",
                      f"{history.VERSION_REF_PREFIX}/{unpinned}")
    before = _fingerprint(root)
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", unpinned, version, 0.5)
    assert _fingerprint(root) == before

    # Unreadable manifest message.
    blob = git_store.write_blob(git_dir, work_tree, b"placeholder")
    tree = git_store.build_tree(git_dir, work_tree, {"film.html": blob})
    corrupt = git_store.commit_tree(
        git_dir, work_tree, tree, message="VERSION not-json", parents=[])
    git_store.update_ref(
        git_dir, work_tree, f"{history.VERSION_REF_PREFIX}/{corrupt}", corrupt)
    before = _fingerprint(root)
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", corrupt, version, 0.5)
    assert _fingerprint(root) == before


def test_active_source_missing_from_manifest_is_not_comparable(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()  # initialize the history store
    version = _craft_version("p1", _base_film())
    before = _fingerprint(history._project_root("p1"))

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    codes = _codes(result)
    assert "SOURCE_NOT_IN_VERSION" in codes
    sources = {reason["source"] for reason in result["reasons"]
               if reason["code"] == "SOURCE_NOT_IN_VERSION"}
    assert sources == {"scenes/a.html", "media/clip.mp4"}
    assert _fingerprint(history._project_root("p1")) == before


def test_active_source_missing_from_cas_is_not_comparable(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    version = _save()["version_id"]
    manifest = read_service.read_manifest("p1", version)
    entry = next(item for item in manifest["entries"]
                 if item["ref"] == "media/clip.mp4")
    history._object_path("p1", entry["kind"], entry["cas"]).unlink()

    root = history._project_root("p1")
    before = _fingerprint(root)
    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    assert "SOURCE_UNREADABLE" in _codes(result)
    assert _fingerprint(root) == before


def test_live_working_files_do_not_affect_historical_read(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    version = _save()["version_id"]

    # Move the live project past the saved snapshot (and even remove sources).
    (root / "film.html").write_text("<html>live edit</html>", encoding="utf-8")
    (root / "media/clip.mp4").unlink()
    (root / "scenes/a.html").unlink()
    before = _fingerprint(root)

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is True
    assert _mapping_ids(result) == ["scene-frame", "clip"]
    assert _fingerprint(root) == before


def test_fingerprint_unchanged_across_failures(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    first = _save()["version_id"]
    (root / "film.html").write_text(
        _film(_scene_track() + _clip_track(at="0.2")), encoding="utf-8")
    second = _save()["version_id"]
    before = _fingerprint(root)

    compare.plan_revision_comparison("p1", first, first, 0.5)
    compare.plan_revision_comparison("p1", first, second, 0.5)
    compare.plan_revision_comparison("p1", first, first, 5.0)
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", "f" * 40, first, 0.5)
    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", first, first, math.nan)

    assert _fingerprint(root) == before


def test_uninitialized_project_fails_closed_and_writes_nothing(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    before = _fingerprint(root)

    with pytest.raises(compare.RevisionCompareError):
        compare.plan_revision_comparison("p1", "0" * 40, "0" * 40, 0.5)

    assert not (root / ".video-director").exists()
    assert _fingerprint(root) == before


# ------------------------------------------ Batch III source identity/redaction


def _craft_film_version(pid: str, film: str, files: dict[str, bytes]) -> str:
    """Pin one hand-built version whose manifest records ``files`` + film.html."""
    git_dir, work_tree = _git(pid)
    film_bytes = film.encode("utf-8")
    data_entries = {"film.html": film_bytes, **files}
    tree_entries: dict[str, str] = {}
    entries: list[dict] = []
    for ref, data in sorted(data_entries.items()):
        kind, cas = history._store_object(pid, data)
        digest = _sha(data)
        tree_entries[ref] = git_store.write_blob(
            git_dir, work_tree,
            history._pointer_bytes(kind, digest, len(data)))
        entries.append({
            "ref": ref,
            "kind": kind,
            "sha256": digest,
            "size_bytes": len(data),
            "cas": cas,
        })
    tree = git_store.build_tree(git_dir, work_tree, tree_entries)
    message = manifest_codec._message_from_manifest({
        "parents": [],
        "film_revision": fd.revision_of(film),
        "film_sha256": _sha(film_bytes),
        "entries": entries,
    })
    commit_id = git_store.commit_tree(
        git_dir, work_tree, tree, message=message, parents=[])
    git_store.update_ref(
        git_dir, work_tree, f"{history.VERSION_REF_PREFIX}/{commit_id}", commit_id)
    return commit_id


@pytest.mark.parametrize("variant_src", [
    "media/clip.mp4?v=1#t=0,1",
    "media/clip.mp4#t=0,1",
    "./media/clip.mp4#t=0,1",
    "media/sub/../clip.mp4#t=0,1",
])
def test_source_spelling_variants_share_identity(tmp_path, monkeypatch, variant_src):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    _save()
    files = {
        "scenes/a.html": (root / "scenes/a.html").read_bytes(),
        "media/clip.mp4": b"clip-bytes",
    }
    base_film = _film(_scene_track() + _clip_track(src="media/clip.mp4#t=0,1"))
    variant_film = _film(_scene_track() + _clip_track(src=variant_src))
    first = _craft_film_version("p1", base_film, files)
    second = _craft_film_version("p1", variant_film, files)
    before = _fingerprint(history._project_root("p1"))

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is True, result["reasons"]
    clip_pair = next(pair for pair in result["mapping"] if pair["clip_id"] == "clip")
    assert clip_pair["base"]["source"] == "media/clip.mp4"
    assert clip_pair["target"]["source"] == "media/clip.mp4"
    assert _fingerprint(history._project_root("p1")) == before


def test_source_percent_space_identity(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project("p1", storage)
    _save()
    files = {
        "scenes/a.html": b"<html><head></head><body>scene</body></html>",
        "media/my photo.png": b"space-bytes",
    }
    base_film = _film(_scene_track() + _clip_track(src="media/my photo.png#t=0,1"))
    encoded_film = _film(_scene_track() + _clip_track(src="media/my%20photo.png?v=2#t=0,1"))
    first = _craft_film_version("p1", base_film, files)
    second = _craft_film_version("p1", encoded_film, files)

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result["comparable"] is True, result["reasons"]
    assert compare._source_ref("media/my%20photo.png?v=2#t=0,1") == "media/my photo.png"


def test_source_ref_keeps_encoded_delimiters_and_rejects_escapes():
    assert compare._source_ref("media/a%3Fb.png?v=2#t=0,1") == "media/a?b.png"
    assert compare._source_ref("media/a%23b.png#t=0,1") == "media/a#b.png"
    assert compare._source_ref("./media/clip.mp4?x=1#t=0,1") == "media/clip.mp4"
    assert compare._source_ref("media/sub/../clip.mp4") == "media/clip.mp4"
    for bad in (
        "../../escape.mp4#t=0,1",
        "%2e%2e/%2e%2e/encoded.png",
        r"C:\secret\drive.mp4",
        "C%3A%5Csecret%5Cdrive.mp4",
        "//server/share/unc.mp4",
        "file:///etc/passwd",
        "/absolute/root.mp4",
    ):
        assert compare._source_ref(bad) == compare._UNSAFE_SOURCE, bad


@pytest.mark.parametrize("bad_src", [
    "../../escape.mp4#t=0,1",
    "%2e%2e/%2e%2e/encoded.mp4#t=0,1",
])
def test_unsafe_source_fails_closed_without_raw_ref_leak(
        tmp_path, monkeypatch, bad_src):
    storage = _storage(tmp_path, monkeypatch)
    root = _make_project("p1", storage)
    _save()
    files = {
        "scenes/a.html": (root / "scenes/a.html").read_bytes(),
        "media/clip.mp4": b"clip-bytes",
    }
    film = _film(_scene_track() + _clip_track(src=bad_src))
    version = _craft_film_version("p1", film, files)

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is False
    assert "SOURCE_UNSAFE" in _codes(result)
    serialized = json.dumps(result, ensure_ascii=False)
    assert "escape.mp4" not in serialized
    assert "encoded.mp4" not in serialized
    for reason in result["reasons"]:
        if reason["code"] == "SOURCE_UNSAFE":
            assert reason["source"] == compare._UNSAFE_SOURCE


# ------------------------------------------ manifest reuse / source dedupe


def _multi_source_film(*, extra_style: str = "") -> str:
    """One duplicated source ref across two tracks plus a third unique source."""
    style = f"{_STYLE};{extra_style}" if extra_style else _STYLE
    tracks = (
        _scene_track()
        + _clip_track()
        + '<section id="clip-track-2" data-label="clip2">'
          f'<video id="clip-2" src="media/clip.mp4#t=0,1" at="0" '
          f'style="{style}"></video></section>'
        + '<section id="clip-track-3" data-label="clip3">'
          f'<video id="clip-3" src="media/extra.mp4#t=0,1" at="0" '
          f'style="{style}"></video></section>'
    )
    return _film(tracks)


def test_compare_validates_each_version_manifest_once_and_dedupes_sources(
        tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project(
        "p1", storage, film_text=_multi_source_film(),
        extra_files={"media/extra.mp4": b"extra-v1"})
    first = _save()["version_id"]
    (storage / "p1" / "film.html").write_text(
        _multi_source_film(extra_style="opacity:0.9;"), encoding="utf-8")
    second = _save()["version_id"]

    # Control result without instrumentation; the reused-manifest path must
    # return exactly the same comparison.
    control = compare.plan_revision_comparison("p1", first, second, 0.5)

    manifest_loads: list[str] = []
    real_load = store_module.ProjectVersionStore.load_existing

    def counting_load(self, version_id):
        manifest_loads.append(version_id)
        return real_load(self, version_id)

    cas_reads: list[str] = []
    real_read = read_service._read_version_file

    def counting_read(project_id, manifest, ref):
        cas_reads.append(ref)
        return real_read(project_id, manifest, ref)

    monkeypatch.setattr(
        store_module.ProjectVersionStore, "load_existing", counting_load)
    monkeypatch.setattr(read_service, "_read_version_file", counting_read)

    result = compare.plan_revision_comparison("p1", first, second, 0.5)

    assert result == control
    assert result["status"] == compare.STATUS_COMPARABLE
    assert sorted(_mapping_ids(result)) == [
        "clip", "clip-2", "clip-3", "scene-frame"]

    # One full manifest/tree/CAS-pointer validation per version side,
    # independent of how many active sources the compare reads.
    assert sorted(manifest_loads) == sorted([first, second])
    # film.html once per side plus each distinct active source once per side:
    # the shared media/clip.mp4 ref is read once per side, never per clip.
    expected_refs = ["film.html", "scenes/a.html", "media/clip.mp4",
                     "media/extra.mp4"]
    assert sorted(cas_reads) == sorted(expected_refs * 2)


def test_compare_same_version_side_loads_manifest_once(tmp_path, monkeypatch):
    storage = _storage(tmp_path, monkeypatch)
    _make_project(
        "p1", storage, film_text=_multi_source_film(),
        extra_files={"media/extra.mp4": b"extra-v1"})
    version = _save()["version_id"]

    manifest_loads: list[str] = []
    real_load = store_module.ProjectVersionStore.load_existing

    def counting_load(self, version_id):
        manifest_loads.append(version_id)
        return real_load(self, version_id)

    monkeypatch.setattr(
        store_module.ProjectVersionStore, "load_existing", counting_load)

    result = compare.plan_revision_comparison("p1", version, version, 0.5)

    assert result["comparable"] is True
    assert manifest_loads == [version, version]
