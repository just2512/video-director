from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from video_director import config, film_render
from video_director import film_document as fd
from webui import server as web_server

PROJECT_ID = "look-api-project"


def _request(base_url: str, path: str, *, method: str = "GET", payload: dict | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = Request(
        base_url + path,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method=method,
    )
    try:
        with urlopen(request, timeout=10) as response:
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as response:
        raw = response.read()
        return response.code, json.loads(raw.decode("utf-8")) if raw else {}


def _film_html(sections: str) -> str:
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=160,height=90"></head><body>'
        f"{sections}</body></html>"
    )


_VIDEO = (
    '<section id="video-track" data-label="video">'
    '<video id="v1" src="media/a.mp4#t=0,4" at="0" '
    'style="left:0px;top:0px;width:160px;height:90px"></video></section>'
)
_IMAGE = (
    '<section id="image-track" data-label="image">'
    '<img id="i1" src="img/p.png#t=0,4" at="4" '
    'style="left:0px;top:0px;width:160px;height:90px"></section>'
)
_AUDIO = (
    '<section id="audio-track" data-label="audio">'
    '<audio id="a1" src="media/a.mp3#t=0,4" at="0"></audio></section>'
)


@contextmanager
def _running_server(tmp_path, monkeypatch, film_html: str | None):
    root = tmp_path / "composer"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(root))
    monkeypatch.setattr(web_server, "STORAGE", root.parent)
    project = config.project_dir(PROJECT_ID)
    project.mkdir(parents=True, exist_ok=True)
    if film_html is not None:
        (project / "film.html").write_text(film_html, encoding="utf-8")
    state = fd.read_project_film(PROJECT_ID) if film_html is not None else {"exists": False}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield project, state, f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _fake_look(monkeypatch, project: Path, *, duration: float = 8.0,
               image_override: Path | None = None, mutate: bool = False,
               determinism: str = "PASS", calls: list | None = None):
    def fake(project_id: str, expected_revision: str | None = None, times=None):
        if calls is not None:
            calls.append({"revision": expected_revision, "times": list(times or [])})
        if mutate:
            path = project / "film.html"
            path.write_text(
                path.read_text(encoding="utf-8").replace('data-label="video"', 'data-label="video changed"'),
                encoding="utf-8",
            )
        image = image_override or (
            config.project_dir(project_id) / ".film" / "cache" / "look"
            / f"contact-{expected_revision}.png"
        )
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"PNG-CONTACT")
        return {
            "ok": True,
            "project_id": project_id,
            "revision": expected_revision,
            "duration": duration,
            "sample_times": list(times or []),
            "image_path": str(image),
            "resource_snapshot": {"sources": []},
            "determinism_status": determinism,
        }

    monkeypatch.setattr(film_render, "look_project_film", fake)
    return fake


def test_look_api_returns_revision_bound_contact_sheet(tmp_path, monkeypatch):
    film = _film_html(_VIDEO + _IMAGE)
    with _running_server(tmp_path, monkeypatch, film) as (project, state, base):
        calls: list = []
        _fake_look(monkeypatch, project, calls=calls)
        before = (project / "film.html").read_bytes()

        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": state["rev"],
            "max_samples": 24,
        })

        assert status == 200 and payload["ok"] is True
        assert payload["revision"] == state["rev"]
        assert payload["duration"] == 8.0
        assert [frame["time"] for frame in payload["frames"]] == [2.0, 6.0]
        assert payload["frames"][0]["active_clips"] == [
            {"clip_id": "v1", "track_id": "video-track", "tag": "video"}
        ]
        assert payload["frames"][1]["active_clips"] == [
            {"clip_id": "i1", "track_id": "image-track", "tag": "img"}
        ]
        assert payload["sampled_clip_ids"] == ["v1", "i1"]
        assert payload["unsampled_clip_ids"] == []
        assert payload["determinism_status"] == "PASS"
        assert payload["sheet"] == {
            "columns": 2, "rows": 1, "cell_width": 640, "cell_height": 388,
            "image_width": 1280, "image_height": 388, "count": 2,
        }
        assert calls and calls[0]["times"] == [2.0, 6.0]
        assert payload["image_url"].startswith("/file?path=")
        assert str(project) not in payload["image_url"]
        assert (project / "film.html").read_bytes() == before
        assert fd.read_project_film(PROJECT_ID)["rev"] == state["rev"]

        with urlopen(base + payload["image_url"], timeout=10) as response:
            assert response.status == 200
            assert response.read() == b"PNG-CONTACT"


def test_look_api_rejects_stale_revision_before_sampling(tmp_path, monkeypatch):
    film = _film_html(_VIDEO)
    with _running_server(tmp_path, monkeypatch, film) as (project, _state, base):
        calls: list = []
        _fake_look(monkeypatch, project, calls=calls)

        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": "deadbeefdeadbeef",
        })

        assert status == 409
        assert payload["code"] == "REVISION_CONFLICT"
        assert calls == []


def test_look_api_rejects_missing_revision_and_invalid_max_samples(tmp_path, monkeypatch):
    film = _film_html(_VIDEO)
    with _running_server(tmp_path, monkeypatch, film) as (project, state, base):
        _fake_look(monkeypatch, project)

        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID,
        })
        assert status == 400 and payload["code"] == "EXPECTED_REVISION_REQUIRED"

        for value in (0, 25, True):
            status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
                "project_id": PROJECT_ID,
                "expected_revision": state["rev"],
                "max_samples": value,
            })
            assert status == 422 and payload["code"] == "INVALID_MAX_SAMPLES"


def test_look_api_rejects_missing_film(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch, None) as (project, _state, base):
        _fake_look(monkeypatch, project)
        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": "deadbeefdeadbeef",
        })
        assert status == 409 and payload["code"] == "FILM_NOT_INITIALIZED"


def test_look_api_discards_result_when_revision_changes_during_look(tmp_path, monkeypatch):
    film = _film_html(_VIDEO)
    with _running_server(tmp_path, monkeypatch, film) as (project, state, base):
        _fake_look(monkeypatch, project, mutate=True)

        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID,
            "expected_revision": state["rev"],
        })

        assert status == 409
        assert payload["code"] == "REVISION_CONFLICT"
        assert fd.read_project_film(PROJECT_ID)["rev"] != state["rev"]


def test_look_api_returns_all_active_visual_clips(tmp_path, monkeypatch):
    overlapping = (
        '<section id="video-track"><video id="v1" src="media/a.mp4#t=0,4" at="0" '
        'style="left:0px;top:0px;width:160px;height:90px"></video></section>'
        '<section id="image-track"><img id="i1" src="img/p.png#t=0,4" at="0" '
        'style="left:0px;top:0px;width:160px;height:90px"></section>'
    )
    with _running_server(tmp_path, monkeypatch, _film_html(overlapping)) as (project, state, base):
        _fake_look(monkeypatch, project)
        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID, "expected_revision": state["rev"],
        })
        assert status == 200
        assert payload["sheet"]["count"] == 1
        active_ids = {clip["clip_id"] for clip in payload["frames"][0]["active_clips"]}
        assert active_ids == {"v1", "i1"}


def test_look_api_audio_only_film_has_explicit_state(tmp_path, monkeypatch):
    with _running_server(tmp_path, monkeypatch, _film_html(_AUDIO)) as (project, state, base):
        calls: list = []
        _fake_look(monkeypatch, project, calls=calls)
        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID, "expected_revision": state["rev"],
        })
        assert status == 422
        assert payload["code"] == "NO_VISUAL_CLIPS"
        assert calls == []


def test_look_api_rejects_image_outside_project_look_cache(tmp_path, monkeypatch):
    film = _film_html(_VIDEO)
    with _running_server(tmp_path, monkeypatch, film) as (project, state, base):
        outside = project / "outside-contact.png"
        outside.write_bytes(b"PNG-CONTACT")
        _fake_look(monkeypatch, project, image_override=outside)
        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID, "expected_revision": state["rev"],
        })
        assert status == 500
        assert payload["code"] == "LOOK_IMAGE_OUTSIDE_CACHE"


def test_look_api_rejects_non_pass_determinism(tmp_path, monkeypatch):
    film = _film_html(_VIDEO)
    with _running_server(tmp_path, monkeypatch, film) as (project, state, base):
        _fake_look(monkeypatch, project, determinism="FAIL")
        status, payload = _request(base, "/api/editor/film/look", method="POST", payload={
            "project_id": PROJECT_ID, "expected_revision": state["rev"],
        })
        assert status == 500
        assert payload["code"] == "LOOK_NOT_DETERMINISTIC"


def _clip(clip_id: str, track_id: str, tag: str, start: float, end: float) -> dict:
    return {
        "id": clip_id, "tag": tag, "at": start, "duration": end - start, "end": end,
    }


def _payload(clips: list[dict]) -> dict:
    tracks: dict[str, list] = {}
    for clip in clips:
        tracks.setdefault(clip["id"].split("-")[0], []).append(clip)
    return {
        "duration": max((clip["end"] for clip in clips), default=0),
        "tracks": [{"id": track_id, "clips": rows} for track_id, rows in tracks.items()],
    }


def test_plan_uses_visual_midpoints_and_half_open_intervals():
    payload = _payload([
        _clip("v-1", "video", "video", 0.0, 2.0),
        _clip("v-2", "video", "video", 1.0, 3.0),
        _clip("a-1", "audio", "audio", 0.0, 3.0),
    ])
    plan = film_render.plan_film_look_frames(payload)
    assert plan["times"] == [1.0, 2.0]
    assert [frame["time"] for frame in plan["frames"]] == [1.0, 2.0]
    at_two = plan["frames"][1]["active_clips"]
    assert {clip["clip_id"] for clip in at_two} == {"v-2"}
    assert plan["sampled_clip_ids"] == ["v-1", "v-2"]
    assert all(clip["tag"] != "audio" for frame in plan["frames"] for clip in frame["active_clips"])


def test_plan_deterministic_sampling_above_24_reports_unsampled():
    clips = [_clip(f"v-{index}", "video", "video", float(index) * 2, float(index) * 2 + 1.5)
             for index in range(30)]
    payload = _payload(clips)
    first = film_render.plan_film_look_frames(payload, max_samples=24)
    second = film_render.plan_film_look_frames(payload, max_samples=24)
    assert first["times"] == second["times"]
    assert len(first["times"]) == 24
    assert len(first["sampled_clip_ids"]) == 24
    assert len(first["unsampled_clip_ids"]) == 6
    assert set(first["sampled_clip_ids"]).isdisjoint(first["unsampled_clip_ids"])


def test_plan_rejects_audio_only_and_missing_source_range():
    with pytest.raises(film_render.FilmRenderError) as audio_error:
        film_render.plan_film_look_frames(_payload([
            _clip("a-1", "audio", "audio", 0.0, 3.0),
        ]))
    assert audio_error.value.code == "NO_VISUAL_CLIPS"

    payload = _payload([_clip("v-1", "video", "video", 0.0, 2.0)])
    payload["tracks"][0]["clips"][0]["duration"] = None
    with pytest.raises(film_render.FilmRenderError) as range_error:
        film_render.plan_film_look_frames(payload)
    assert range_error.value.code == "SOURCE_RANGE_REQUIRED"
