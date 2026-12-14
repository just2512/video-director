from __future__ import annotations

import json

import pytest

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body>
<section id="video-track" data-label="video">
<video id="v1" src="media/a.mp4#t=0,4" at="0"{grade}></video>
</section>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"></section>
</body></html>'''


def _film(grade: dict | str | None = None) -> str:
    attr = ""
    if grade is not None:
        text = grade if isinstance(grade, str) else json.dumps(grade, ensure_ascii=False)
        attr = f" data-film-grade='{text}'"
    return FILM.format(grade=attr)


def _project(tmp_path, monkeypatch, text: str):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / "grade-project"
    (project / "media").mkdir(parents=True)
    (project / "media" / "a.mp4").write_bytes(b"")
    (project / "img").mkdir()
    (project / "img" / "p.png").write_bytes(b"")
    (project / "film.html").write_text(text, encoding="utf-8")
    return project


def _clip(project_id: str = "grade-project") -> dict:
    doc = fd.read_project_film(project_id)["doc"]
    return next(clip for track in doc["tracks"] for clip in track["clips"] if clip["id"] == "v1")


def test_grade_parse_roundtrip_and_canonical_defaults():
    doc = fd.parse_film(_film({
        "version": 1,
        "basic": {"exposure_ev": 0.5, "saturation": 1.2},
    }))
    clip = doc["tracks"][0]["clips"][0]
    raw = clip["attrs"]["data-film-grade"]
    normalized = json.loads(fd._normalize_grade(raw))
    assert normalized["version"] == 1
    assert normalized["space"] == "rec709"
    assert normalized["basic"] == {
        "exposure_ev": 0.5, "contrast": 1.0, "temperature_shift": 0.0,
        "tint_shift": 0.0, "saturation": 1.2,
    }
    assert normalized["lut"] is None


def test_neutral_grade_normalizes_to_none():
    assert fd._normalize_grade({"version": 1, "basic": {}}) is None
    assert fd._normalize_grade({
        "version": 1,
        "basic": {"exposure_ev": 0, "contrast": 1, "temperature_shift": 0,
                  "tint_shift": 0, "saturation": 1},
        "lut": None,
    }) is None


@pytest.mark.parametrize("grade", [
    {"version": 2, "basic": {}},
    {"version": 1, "space": "p3", "basic": {}},
    {"version": 1, "basic": {"unknown": 1}},
    {"version": 1, "basic": {"exposure_ev": 99}},
    {"version": 1, "basic": {"contrast": -1}},
    {"version": 1, "lut": {"asset_id": "bad id!"}},
    {"version": 1, "lut": {"asset_id": "lut-a", "strength": 2}},
    {"version": 1, "extra": True},
    "not-json",
])
def test_grade_rejects_invalid_values(grade):
    with pytest.raises(fd.FilmError):
        fd.parse_film(_film(grade))


def test_grade_is_rejected_on_audio_clips():
    text = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body><section id="audio-track" data-label="audio">
<audio id="a1" src="media/a.mp4#t=0,4" at="0" data-film-grade='{"version":1,"basic":{"exposure_ev":0.5}}'></audio>
</section></body></html>'''
    with pytest.raises(fd.FilmError):
        fd.parse_film(text)


def test_grade_set_operation_is_revision_checked_and_roundtrips(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, _film())
    revision = fd.read_project_film("grade-project")["rev"]

    result = fd.edit_project_film(
        "grade-project", revision,
        [{"op": "set", "clip": "v1", "field": "data-film-grade",
          "value": {"version": 1, "basic": {"exposure_ev": 0.5, "saturation": 1.2}}}],
        require_base=True, source="grade-contract-test",
    )
    assert result["rev"] != revision
    grade = json.loads(_clip()["attrs"]["data-film-grade"])
    assert grade["basic"]["exposure_ev"] == 0.5
    assert grade["basic"]["contrast"] == 1.0

    second = fd.edit_project_film(
        "grade-project", result["rev"],
        [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": None}],
        require_base=True, source="grade-contract-test",
    )
    assert second["rev"] != result["rev"]
    assert "data-film-grade" not in _clip()["attrs"]


def test_film_payload_resolves_lut_asset_and_sha(tmp_path, monkeypatch):
    project = _project(tmp_path, monkeypatch, _film())
    (project / "assets" / "luts").mkdir(parents=True)
    lut_bytes = b"LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"
    (project / "assets" / "luts" / "look.cube").write_bytes(lut_bytes)
    import hashlib
    digest = hashlib.sha256(lut_bytes).hexdigest()
    (project / "assets" / "manifest.json").write_text(json.dumps([{
        "id": "lut-look", "file": "assets/luts/look.cube", "type": "lut",
        "name": "look", "sha256": digest,
    }]), encoding="utf-8")
    revision = fd.read_project_film("grade-project")["rev"]
    changed = fd.edit_project_film(
        "grade-project", revision,
        [{"op": "set", "clip": "v1", "field": "data-film-grade",
          "value": {"version": 1, "basic": {"exposure_ev": 0.25},
                    "lut": {"asset_id": "lut-look", "strength": 0.75}}}],
        require_base=True, source="grade-contract-test",
    )
    assert changed.get("ok") is True
    payload = fd.film_payload("grade-project", fd.read_project_film("grade-project"))
    clip = next(c for track in payload["tracks"] for c in track["clips"] if c["id"] == "v1")
    assert "assets%2Fluts%2Flook.cube" in clip["grade_lut_url"]
    assert clip["grade_lut_sha256"] == digest
