"""In-place media replacement for matched FilmDocument clips."""
from __future__ import annotations

import copy
import importlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from video_director import film_document as fd
from video_director import prober

VIDEO_SRC = "../assets/old.mp4#t=0,4"
GRADE = '{"version":1,"basic":{"exposure_ev":0.25}}'
KEYFRAMES = '[{"property":"opacity","keyframes":[{"at":0,"value":0,"easing":"linear"},{"at":2,"value":1,"easing":"linear"}]}]'
ENVELOPE = '[{"t":0,"v":1},{"t":2,"v":0.5}]'

SAMPLE = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080"></head><body>
<section id="video-main" data-label="Main">
<video id="clip-v" src="{VIDEO_SRC}" at="1" speed="2" volume="0.8" volume_envelope='{ENVELOPE}' fade="0.5,0.5" style="left:0px;top:0px;width:1920px;height:1080px" title="Old title" class="hero" data-asset-id="old-asset" data-link="g1" data-film-grade='{GRADE}' data-film-keyframes='{KEYFRAMES}'></video>
<video id="clip-v2" src="../assets/other.mp4#t=0,4" at="4" data-link="g1"></video>
<img id="clip-i" src="../assets/old.jpg#t=0,3" at="10" title="Old still" data-asset-id="old-image" data-film-grade='{{"version":1,"basic":{{"contrast":1.2}}}}'>
<iframe id="clip-f" src="../assets/old.html#t=0,2" at="14" title="Old scene"></iframe>
<gap id="gap-1" at="18" data-gap-duration="1"></gap>
<unmatched id="unmatched-1" at="20" data-unmatched-duration="1" data-unmatched-requirement="Missing shot" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section>
<section id="audio-bed" data-label="Audio">
<audio id="clip-a" src="../assets/old.wav#t=0,4" at="0" speed="0.5" volume="0.5" title="Old audio" data-asset-id="old-audio"></audio>
</section>
</body></html>"""

MANIFEST = [
    {
        "id": "asset-video",
        "type": "video",
        "file": "assets/replacement.mp4",
        "duration": 20.0,
        "description": "Replacement video",
    },
    {
        "id": "asset-video-short",
        "type": "video",
        "file": "assets/short.mp4",
        "duration": 20.0,
        "description": "Short probed video",
    },
    {
        "id": "asset-audio",
        "type": "audio",
        "file": "assets/replacement.wav",
        "duration": 20.0,
        "description": "Replacement audio",
    },
    {
        "id": "asset-audio-short",
        "type": "audio",
        "file": "assets/short.wav",
        "duration": 20.0,
        "description": "Short probed audio",
    },
    {
        "id": "asset-image",
        "type": "image",
        "file": "assets/replacement.jpg",
        "duration": 5.0,
        "description": "Replacement image",
    },
]

MEDIA_FILES = (
    "old.mp4", "other.mp4", "old.wav", "old.jpg", "old.html",
    "replacement.mp4", "short.mp4", "replacement.wav", "short.wav", "replacement.jpg",
)


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True


def _probe(path):
    name = Path(str(path)).name
    if name in {"short.mp4", "short.wav"}:
        duration = 3.0
    else:
        duration = 20.0
    if name.endswith(".wav"):
        return SimpleNamespace(has_video_stream=False, has_audio_stream=True, duration=duration)
    return SimpleNamespace(has_video_stream=True, has_audio_stream=False, duration=duration)


def _prepare_project(tmp_path, monkeypatch, html=SAMPLE):
    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True)
    monkeypatch.setattr(fd.config, "composer_storage_root", lambda: storage_root)
    monkeypatch.setattr(prober, "probe_media", _probe)
    project_id = "replace-media-project"
    project_root = storage_root / project_id
    assets = project_root / "assets"
    assets.mkdir(parents=True)
    for name in MEDIA_FILES:
        (assets / name).write_bytes(b"test-media-bytes")
    (assets / "manifest.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    film_path = project_root / fd.FILM_NAME
    film_path.write_text(html, encoding="utf-8")
    state = fd.read_project_film(project_id)
    assert state["exists"]
    return project_id, film_path, state


def _clips(document):
    return {clip["id"]: clip for track in document["tracks"] for clip in track["clips"]}


def _track_layout(document):
    return [
        (track["id"], [clip["id"] for clip in track["clips"]])
        for track in document["tracks"]
    ]


def _find_clip(document, clip_id):
    return _clips(document)[clip_id]


def test_video_replace_media_preserves_identity_attrs_link_and_history(tmp_path, monkeypatch):
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch)
    original_bytes = film_path.read_bytes()
    original_doc = copy.deepcopy(state["doc"])
    old_clip = copy.deepcopy(_find_clip(original_doc, "clip-v"))
    old_attrs = old_clip["attrs"]
    layout_before = _track_layout(original_doc)

    result = fd.edit_project_film(
        project_id,
        state["rev"],
        [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", "source_in": 5}],
        require_base=True,
        source="studio",
    )

    new_clip = _find_clip(result["document"], "clip-v")
    assert new_clip["tag"] == "video"
    assert new_clip["id"] == "clip-v"
    assert new_clip["attrs"]["src"] == "assets/replacement.mp4#t=5,9"
    assert new_clip["attrs"]["data-asset-id"] == "asset-video"
    expected_attrs = dict(old_attrs)
    expected_attrs["src"] = "assets/replacement.mp4#t=5,9"
    expected_attrs["data-asset-id"] = "asset-video"
    assert new_clip["attrs"] == expected_attrs
    assert new_clip["attrs"]["at"] == "1"
    assert new_clip["attrs"]["speed"] == "2"
    assert new_clip["attrs"]["volume"] == "0.8"
    assert new_clip["attrs"]["volume_envelope"] == ENVELOPE
    assert new_clip["attrs"]["fade"] == "0.5,0.5"
    assert new_clip["attrs"]["style"] == "left:0px;top:0px;width:1920px;height:1080px"
    assert new_clip["attrs"]["title"] == "Old title"
    assert new_clip["attrs"]["class"] == "hero"
    assert new_clip["attrs"]["data-link"] == "g1"
    assert new_clip["attrs"]["data-film-grade"] == GRADE
    assert new_clip["attrs"]["data-film-keyframes"] == KEYFRAMES
    assert fd.clip_duration(new_clip) == pytest.approx(2.0)
    assert _track_layout(result["document"]) == layout_before
    assert _find_clip(result["document"], "clip-v2")["attrs"]["data-link"] == "g1"

    assert result["ops"] == [{
        "op": "replace_media", "clip": "clip-v", "asset_id": "asset-video",
        "tag": "video", "at": "1", "duration": "2", "source_in": "5",
    }]
    assert result["unchanged"] is False
    assert result["rev"] != state["rev"]
    after_bytes = film_path.read_bytes()
    assert after_bytes != original_bytes
    persisted = fd.read_project_film(project_id)
    assert persisted["rev"] == result["rev"]
    assert persisted["doc"] == result["document"]

    # Canonical round-trip of the operation result and the committed file.
    canonical = fd.serialize_film(result["document"])
    assert fd.serialize_film(fd.parse_film(canonical)) == canonical
    assert fd.serialize_film(fd.parse_film(after_bytes.decode("utf-8"))) == canonical

    undone = fd.undo_redo_project_film(project_id, result["rev"], "undo")
    assert film_path.read_bytes() == original_bytes
    assert undone["document"] == original_doc
    redone = fd.undo_redo_project_film(project_id, undone["rev"], "redo")
    assert film_path.read_bytes() == after_bytes
    assert redone["document"] == result["document"]

    unchanged = fd.edit_project_film(
        project_id,
        redone["rev"],
        [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", "source_in": 5}],
        require_base=True,
        source="studio",
    )
    assert unchanged["unchanged"] is True
    assert unchanged["rev"] == redone["rev"]
    assert film_path.read_bytes() == after_bytes


def test_audio_replace_media_scales_source_span_by_target_speed(tmp_path, monkeypatch):
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch)
    original_bytes = film_path.read_bytes()
    old_attrs = copy.deepcopy(_find_clip(state["doc"], "clip-a")["attrs"])

    result = fd.edit_project_film(
        project_id,
        state["rev"],
        [{"op": "replace_media", "clip": "clip-a", "asset_id": "asset-audio", "source_in": 2}],
        require_base=True,
        source="studio",
    )
    clip = _find_clip(result["document"], "clip-a")
    assert clip["tag"] == "audio"
    assert clip["attrs"]["src"] == "assets/replacement.wav#t=2,6"
    expected_attrs = dict(old_attrs)
    expected_attrs["src"] = "assets/replacement.wav#t=2,6"
    expected_attrs["data-asset-id"] = "asset-audio"
    assert clip["attrs"] == expected_attrs
    assert clip["attrs"]["speed"] == "0.5"
    assert fd.clip_duration(clip) == pytest.approx(8.0)

    # A real probe shorter than the required span is rejected even when the
    # catalog entry claims a long duration.
    after_bytes = film_path.read_bytes()
    with pytest.raises(fd.FilmError) as short:
        fd.edit_project_film(
            project_id,
            result["rev"],
            [{"op": "replace_media", "clip": "clip-a", "asset_id": "asset-audio-short"}],
            require_base=True,
            source="studio",
        )
    assert short.value.code == "REPLACE_MEDIA_SOURCE_RANGE_UNAVAILABLE"
    assert short.value.status == 422
    assert film_path.read_bytes() == after_bytes

    monkeypatch.setattr(
        prober,
        "probe_media",
        lambda path: SimpleNamespace(has_video_stream=True, has_audio_stream=False, duration=20.0),
    )
    with pytest.raises(fd.FilmError) as stream:
        fd.edit_project_film(
            project_id,
            result["rev"],
            [{"op": "replace_media", "clip": "clip-a", "asset_id": "asset-audio"}],
            require_base=True,
            source="studio",
        )
    assert stream.value.code == "AUDIO_STREAM_MISSING"
    assert film_path.read_bytes() == after_bytes
    assert fd.read_project_film(project_id)["rev"] == result["rev"]
    assert original_bytes != after_bytes


def test_image_and_iframe_replace_media_preserve_duration_and_require_zero_source_in(tmp_path, monkeypatch):
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch)
    original_bytes = film_path.read_bytes()
    image_old = copy.deepcopy(_find_clip(state["doc"], "clip-i")["attrs"])
    iframe_old = copy.deepcopy(_find_clip(state["doc"], "clip-f")["attrs"])

    img_result = fd.edit_project_film(
        project_id,
        state["rev"],
        [{"op": "replace_media", "clip": "clip-i", "asset_id": "asset-image"}],
        require_base=True,
        source="studio",
    )
    img_clip = _find_clip(img_result["document"], "clip-i")
    assert img_clip["tag"] == "img"
    assert img_clip["attrs"]["src"] == "assets/replacement.jpg#t=0,3"
    expected_image = dict(image_old)
    expected_image["src"] = "assets/replacement.jpg#t=0,3"
    expected_image["data-asset-id"] = "asset-image"
    assert img_clip["attrs"] == expected_image
    assert fd.clip_duration(img_clip) == pytest.approx(3.0)

    iframe_result = fd.edit_project_film(
        project_id,
        img_result["rev"],
        [{"op": "replace_media", "clip": "clip-f", "asset_id": "asset-image"}],
        require_base=True,
        source="studio",
    )
    iframe_clip = _find_clip(iframe_result["document"], "clip-f")
    assert iframe_clip["tag"] == "iframe"
    assert iframe_clip["attrs"]["src"] == "assets/replacement.jpg#t=0,2"
    expected_iframe = dict(iframe_old)
    expected_iframe["src"] = "assets/replacement.jpg#t=0,2"
    expected_iframe["data-asset-id"] = "asset-image"
    assert iframe_clip["attrs"] == expected_iframe
    assert fd.clip_duration(iframe_clip) == pytest.approx(2.0)

    before_reject = film_path.read_bytes()
    with pytest.raises(fd.FilmError) as nonzero:
        fd.edit_project_film(
            project_id,
            iframe_result["rev"],
            [{"op": "replace_media", "clip": "clip-i", "asset_id": "asset-image", "source_in": 1}],
            require_base=True,
            source="studio",
        )
    assert nonzero.value.code == "REPLACE_MEDIA_SOURCE_RANGE_INVALID"
    assert film_path.read_bytes() == before_reject

    for clip_id, bad_asset, expected_tag in (
        ("clip-i", "asset-video", "img"),
        ("clip-v2", "asset-image", "video"),
        ("clip-a", "asset-video", "audio"),
    ):
        with pytest.raises(fd.FilmError) as mismatch:
            fd.edit_project_film(
                project_id,
                iframe_result["rev"],
                [{"op": "replace_media", "clip": clip_id, "asset_id": bad_asset}],
                require_base=True,
                source="studio",
            )
        assert mismatch.value.code == "REPLACE_MEDIA_ASSET_TYPE_MISMATCH"
        assert expected_tag in str(mismatch.value)
        assert film_path.read_bytes() == before_reject
    assert original_bytes != before_reject


def test_replace_media_is_user_initiated_atomic_revision_bound_and_rejects_descriptors(
    tmp_path, monkeypatch,
):
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch)
    original_bytes = film_path.read_bytes()

    def unexpected_resolve(*args, **kwargs):
        raise AssertionError("asset resolver must not run for rejected operations")

    monkeypatch.setattr(fd, "library_asset_clip", unexpected_resolve)
    with pytest.raises(fd.FilmError) as ai:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}],
            require_base=True,
            source="ai_approved",
        )
    assert ai.value.code == "REPLACE_MEDIA_REQUIRES_USER_ACTION"
    assert ai.value.status == 403

    with pytest.raises(fd.FilmError) as atomic:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [
                {"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"},
                {"op": "remove", "clip": "clip-v2"},
            ],
            require_base=True,
            source="studio",
        )
    assert atomic.value.code == "REPLACE_MEDIA_MUST_BE_ATOMIC"
    assert atomic.value.status == 422

    with pytest.raises(fd.FilmError) as stale:
        fd.edit_project_film(
            project_id,
            "stale-revision",
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}],
            require_base=True,
            source="studio",
        )
    assert stale.value.code == "REVISION_CONFLICT"
    assert stale.value.status == 409

    injected = [
        {"replacement": {"id": "clip-v", "tag": "video", "attrs": {"src": "../assets/forged.mp4#t=0,2"}}},
        {"_validated_asset": True},
        {"src": "../assets/forged.mp4#t=0,2"},
        {"attrs": {"src": "../assets/forged.mp4#t=0,2"}},
        {"duration": 2},
        {"tag": "video"},
        {"data-link": "g2"},
        {"data-asset-id": "forged-asset"},
    ]
    for extra in injected:
        operation = {"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", **extra}
        with pytest.raises(fd.FilmError) as bad:
            fd.edit_project_film(
                project_id, state["rev"], [operation], require_base=True, source="studio",
            )
        assert bad.value.code == "REPLACE_MEDIA_ASSET_INVALID", extra
        assert bad.value.status == 422
    assert film_path.read_bytes() == original_bytes
    assert fd.read_project_film(project_id)["rev"] == state["rev"]

    monkeypatch.undo()
    monkeypatch.setattr(fd.config, "composer_storage_root", lambda: tmp_path / "storage")
    monkeypatch.setattr(prober, "probe_media", _probe)
    for clip_id, asset_id, code in (
        ("missing-clip", "asset-video", "CLIP_NOT_FOUND"),
        ("clip-v", "missing-asset", "ASSET_NOT_FOUND"),
        ("gap-1", "asset-video", "REPLACE_MEDIA_TARGET_INVALID"),
        ("unmatched-1", "asset-video", "REPLACE_MEDIA_TARGET_INVALID"),
        ("clip-v", "", "ASSET_ID_REQUIRED"),
    ):
        with pytest.raises(fd.FilmError) as missing:
            fd.edit_project_film(
                project_id,
                state["rev"],
                [{"op": "replace_media", "clip": clip_id, "asset_id": asset_id}],
                require_base=True,
                source="studio",
            )
        assert missing.value.code == code, (clip_id, asset_id)
        assert film_path.read_bytes() == original_bytes
        assert fd.read_project_film(project_id)["rev"] == state["rev"]


def test_replace_media_validates_real_duration_streams_and_source_in(tmp_path, monkeypatch):
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch)
    original_bytes = film_path.read_bytes()

    # clip-v is 2.0s at speed 2 -> requires 4.0s of source.
    with pytest.raises(fd.FilmError) as short:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video-short"}],
            require_base=True,
            source="studio",
        )
    assert short.value.code == "REPLACE_MEDIA_SOURCE_RANGE_UNAVAILABLE"

    with pytest.raises(fd.FilmError) as out_of_bounds:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", "source_in": 17}],
            require_base=True,
            source="studio",
        )
    assert out_of_bounds.value.code == "REPLACE_MEDIA_SOURCE_RANGE_UNAVAILABLE"

    with pytest.raises(fd.FilmError) as negative:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", "source_in": -1}],
            require_base=True,
            source="studio",
        )
    assert negative.value.code == "INVALID_NUMBER"

    # The +0.001 tolerance permits the exact end boundary.
    boundary = fd.edit_project_film(
        project_id,
        state["rev"],
        [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", "source_in": 16}],
        require_base=True,
        source="studio",
    )
    assert _find_clip(boundary["document"], "clip-v")["attrs"]["src"] == "assets/replacement.mp4#t=16,20"

    after_boundary = film_path.read_bytes()
    monkeypatch.setattr(
        prober,
        "probe_media",
        lambda path: SimpleNamespace(has_video_stream=False, has_audio_stream=True, duration=20.0),
    )
    with pytest.raises(fd.FilmError) as no_video:
        fd.edit_project_film(
            project_id,
            boundary["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}],
            require_base=True,
            source="studio",
        )
    assert no_video.value.code == "VIDEO_STREAM_MISSING"

    def failing_probe(_path):
        raise prober.ProbeError("probe failed")

    monkeypatch.setattr(prober, "probe_media", failing_probe)
    with pytest.raises(fd.FilmError) as probe_failed:
        fd.edit_project_film(
            project_id,
            boundary["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}],
            require_base=True,
            source="studio",
        )
    assert probe_failed.value.code == "SOURCE_PROBE_FAILED"
    assert film_path.read_bytes() == after_boundary
    assert fd.read_project_film(project_id)["rev"] == boundary["rev"]
    assert after_boundary != original_bytes


def test_replace_media_rejects_locked_track_and_clip(tmp_path, monkeypatch):
    track_locked_html = SAMPLE.replace(
        '<section id="video-main" data-label="Main">',
        '<section id="video-main" data-label="Main" locked>',
    )
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch, track_locked_html)
    original_bytes = film_path.read_bytes()
    with pytest.raises(fd.FilmError) as track_locked:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}],
            require_base=True,
            source="studio",
        )
    assert track_locked.value.code == "TRACK_LOCKED"
    assert track_locked.value.status == 409
    assert film_path.read_bytes() == original_bytes

    clip_locked_html = SAMPLE.replace(
        '<video id="clip-v" ',
        '<video id="clip-v" data-clip-locked ',
    )
    project_id, film_path, state = _prepare_project(
        tmp_path / "clip-locked", monkeypatch, clip_locked_html,
    )
    original_bytes = film_path.read_bytes()
    with pytest.raises(fd.FilmError) as clip_locked:
        fd.edit_project_film(
            project_id,
            state["rev"],
            [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}],
            require_base=True,
            source="studio",
        )
    assert clip_locked.value.code == "CLIP_LOCKED"
    assert clip_locked.value.status == 409
    assert film_path.read_bytes() == original_bytes
    assert fd.read_project_film(project_id)["rev"] == state["rev"]


def test_replace_media_apply_ops_guard_and_link_bypass_rejected():
    document = fd.parse_film(SAMPLE)
    snapshot = copy.deepcopy(document)

    with pytest.raises(fd.FilmError) as unguarded:
        fd.apply_ops(document, [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video"}])
    assert unguarded.value.code == "REPLACE_MEDIA_REQUIRES_USER_ACTION"
    assert unguarded.value.status == 403
    assert document == snapshot

    def prepared(attrs, *, tag="video", asset_id="asset-video"):
        return {
            "op": "replace_media",
            "clip": "clip-v",
            "asset_id": asset_id,
            "_validated_asset": True,
            "source_in": 0,
            "replacement": {"id": "clip-v", "tag": tag, "attrs": attrs},
        }

    with pytest.raises(fd.FilmError) as link_bypass:
        fd.apply_ops(document, [prepared({
            "src": "../assets/replacement.mp4#t=0,4",
            "data-asset-id": "asset-video",
            "data-link": "group-other",
        })])
    assert link_bypass.value.code == "LINK_ID_ASSIGNMENT_REQUIRES_LINK_OPERATION"
    assert document == snapshot

    for attrs, tag, asset_id, code in (
        ({"src": "../assets/replacement.mp4#t=0,4", "data-asset-id": "asset-video", "style": "left:0px"}, "video", "asset-video", "REPLACE_MEDIA_ASSET_INVALID"),
        ({"src": "../assets/replacement.mp4#t=0,4", "data-asset-id": "other-asset"}, "video", "asset-video", "REPLACE_MEDIA_ASSET_ID_MISMATCH"),
        ({"src": "../assets/replacement.mp4", "data-asset-id": "asset-video"}, "video", "asset-video", "REPLACE_MEDIA_SOURCE_RANGE_INVALID"),
        ({"src": "../assets/replacement.mp4#t=0,3", "data-asset-id": "asset-video"}, "video", "asset-video", "REPLACE_MEDIA_DURATION_MISMATCH"),
        ({"src": "../assets/replacement.mp4#t=0,4", "data-asset-id": "asset-video"}, "img", "asset-video", "REPLACE_MEDIA_ASSET_INVALID"),
    ):
        with pytest.raises(fd.FilmError) as rejected:
            fd.apply_ops(document, [prepared(attrs, tag=tag, asset_id=asset_id)])
        assert rejected.value.code == code, (attrs, tag)
        assert document == snapshot

    valid = fd.apply_ops(document, [prepared({
        "src": "../assets/replacement.mp4#t=0,4",
        "data-asset-id": "asset-video",
    })])
    updated_clip = _find_clip(valid[0], "clip-v")
    assert updated_clip["attrs"]["src"] == "../assets/replacement.mp4#t=0,4"
    assert updated_clip["attrs"]["data-link"] == "g1"
    assert updated_clip["attrs"]["title"] == "Old title"


def test_replace_media_is_reachable_through_the_generic_studio_edit_http_api(tmp_path, monkeypatch):
    project_id, film_path, state = _prepare_project(tmp_path, monkeypatch)
    storage_root = tmp_path / "storage"

    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root

    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post_edit(payload):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/edit",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        original_bytes = film_path.read_bytes()
        status, payload = post_edit({
            "project_id": project_id,
            "base": state["rev"],
            "require_base": True,
            "ops": [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-video", "source_in": 5}],
        })
        assert status == 200, payload
        assert payload["ok"] is True
        assert payload["source"] == "studio"
        assert payload["rebased"] is False
        assert payload["unchanged"] is False
        assert payload["rev"] != state["rev"]
        assert payload["ops"] == [{
            "op": "replace_media", "clip": "clip-v", "asset_id": "asset-video",
            "tag": "video", "at": "1", "duration": "2", "source_in": "5",
        }]
        clip = _find_clip(fd.read_project_film(project_id)["doc"], "clip-v")
        assert clip["attrs"]["src"] == "assets/replacement.mp4#t=5,9"
        assert clip["attrs"]["data-asset-id"] == "asset-video"
        assert film_path.read_bytes() != original_bytes

        after_bytes = film_path.read_bytes()
        stale_status, stale_payload = post_edit({
            "project_id": project_id,
            "base": state["rev"],
            "require_base": True,
            "ops": [{"op": "replace_media", "clip": "clip-v", "asset_id": "asset-image"}],
        })
        assert stale_status == 409, stale_payload
        assert stale_payload["code"] == "REVISION_CONFLICT"
        assert film_path.read_bytes() == after_bytes
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
