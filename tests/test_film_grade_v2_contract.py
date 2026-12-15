"""Grade v2 Basic contract: frozen schema, canonical bytes and lazy collapse."""
from __future__ import annotations

import hashlib
import json
import math

import pytest

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body>
<section id="video-track" data-label="video">
<video id="v1" src="media/a.mp4#t=0,4" at="0"{grade}></video>
</section>
</body></html>'''

V2_ONLY = ("vibrance", "highlights", "shadows", "whites", "blacks")

V1_GOLDEN = (
    '{"basic":{"contrast":1.0,"exposure_ev":0.5,"saturation":1.2,'
    '"temperature_shift":0.0,"tint_shift":0.0},"lut":null,'
    '"space":"rec709","version":1}'
)
V1_GOLDEN_SHA256 = "5c858e5c569229afca9f8eb5512157a29139bffa924130ec40764f2bf73e595b"
V1_LUT_GOLDEN = (
    '{"basic":{"contrast":1.25,"exposure_ev":0.0,"saturation":1.0,'
    '"temperature_shift":0.0,"tint_shift":0.0},'
    '"lut":{"asset_id":"lut-look","strength":0.75},"space":"rec709","version":1}'
)
V1_LUT_GOLDEN_SHA256 = "97b4ef55ecb31dc8f6b94bbfdbc78e01ff86d85d2ebedf90914bf3c790bc62eb"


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
    project = storage / "grade-v2-project"
    (project / "media").mkdir(parents=True)
    (project / "media" / "a.mp4").write_bytes(b"")
    (project / "film.html").write_text(text, encoding="utf-8")
    return project


def _clip(project_id: str = "grade-v2-project") -> dict:
    doc = fd.read_project_film(project_id)["doc"]
    return next(clip for track in doc["tracks"] for clip in track["clips"] if clip["id"] == "v1")


def _v2_basic(**overrides: float) -> dict[str, float]:
    basic = {
        "exposure_ev": 0.0, "contrast": 1.0, "temperature_shift": 0.0,
        "tint_shift": 0.0, "saturation": 1.0,
        "vibrance": 0.0, "highlights": 0.0, "shadows": 0.0,
        "whites": 0.0, "blacks": 0.0,
    }
    basic.update(overrides)
    return basic


def _v2(**overrides) -> dict:
    value = {"version": 2, "space": "rec709", "exposure_domain": "display",
             "basic": _v2_basic(), "lut": None}
    value.update(overrides)
    return value


def _v1_only_normalize(value):
    """The pre-v2 parser gate: anything that is not version 1 is rejected."""
    if not isinstance(value, dict):
        raise fd.FilmError("INVALID_FILM_GRADE", "data-film-grade 必须是 JSON 对象", 422)
    if set(value) - {"version", "space", "basic", "lut"}:
        raise fd.FilmError("INVALID_FILM_GRADE", "unknown field", 422)
    if type(value.get("version")) is not int or value["version"] != 1:
        raise fd.FilmError("INVALID_FILM_GRADE", "data-film-grade.version 必须是 1", 422)
    return "v1"


def test_v1_canonical_bytes_and_hash_are_frozen():
    canonical = fd._normalize_grade({"version": 1, "basic": {"exposure_ev": 0.5, "saturation": 1.2}})
    assert canonical == V1_GOLDEN
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == V1_GOLDEN_SHA256

    with_lut = fd._normalize_grade({
        "version": 1,
        "basic": {"contrast": 1.25},
        "lut": {"asset_id": "lut-look", "strength": 0.75},
    })
    assert with_lut == V1_LUT_GOLDEN
    assert hashlib.sha256(with_lut.encode("utf-8")).hexdigest() == V1_LUT_GOLDEN_SHA256


def test_v1_neutral_removal_is_unchanged():
    assert fd._normalize_grade({"version": 1, "basic": {}}) is None
    assert fd._normalize_grade({"version": 1, "space": "rec709", "basic": {
        "exposure_ev": 0, "contrast": 1, "temperature_shift": 0,
        "tint_shift": 0, "saturation": 1,
    }, "lut": None}) is None
    assert fd._normalize_grade({"version": 1}) is None


def test_v2_canonical_schema_is_complete_and_always_writes_domain():
    canonical = fd._normalize_grade(_v2(basic=_v2_basic(vibrance=25)))
    assert canonical is not None
    parsed = json.loads(canonical)
    assert list(parsed) == ["basic", "exposure_domain", "lut", "space", "version"]
    assert parsed["version"] == 2
    assert parsed["space"] == "rec709"
    assert parsed["exposure_domain"] == "display"
    assert parsed["lut"] is None
    assert set(parsed["basic"]) == set(_v2_basic())
    assert parsed["basic"]["vibrance"] == 25.0
    assert len(parsed["basic"]) == 10

    linear = json.loads(fd._normalize_grade(_v2(exposure_domain="linear", basic=_v2_basic(exposure_ev=1))))
    assert linear["version"] == 2 and linear["exposure_domain"] == "linear"

    # v2 input may omit exposure_domain (display default) but canonical always writes it.
    omitted = _v2(basic=_v2_basic(blacks=10))
    del omitted["exposure_domain"]
    parsed_omitted = json.loads(fd._normalize_grade(omitted))
    assert parsed_omitted["version"] == 2 and parsed_omitted["exposure_domain"] == "display"


def test_v2_values_are_rounded_to_six_places():
    parsed = json.loads(fd._normalize_grade(_v2(basic=_v2_basic(blacks=12.3456789))))
    assert parsed["basic"]["blacks"] == 12.345679


def test_v2_only_control_range_boundaries():
    for key in V2_ONLY:
        for value in (-100, 100):
            parsed = json.loads(fd._normalize_grade(_v2(basic=_v2_basic(**{key: value}))))
            assert parsed["version"] == 2
            assert parsed["basic"][key] == float(value)


@pytest.mark.parametrize("key", V2_ONLY)
@pytest.mark.parametrize("value", [-100.000001, 100.000001])
def test_v2_only_controls_reject_out_of_range(key, value):
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(basic=_v2_basic(**{key: value})))


@pytest.mark.parametrize("key", V2_ONLY)
def test_v2_only_controls_reject_booleans(key):
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(basic=_v2_basic(**{key: True})))


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("key", V2_ONLY)
def test_v2_only_controls_reject_non_finite_dict_values(key, bad):
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(basic=_v2_basic(**{key: bad})))


def test_v2_rejects_non_finite_json_literals():
    for literal in ("NaN", "Infinity", "-Infinity"):
        text = json.dumps(_v2()).replace('"blacks": 0.0', '"blacks": ' + literal)
        with pytest.raises(fd.FilmError):
            fd._normalize_grade(text)


def test_v2_rejects_unknown_top_level_basic_and_lut_fields():
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(extra=1))
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(basic=_v2_basic(midtones=10)))
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(lut={"asset_id": "lut-a", "strength": 1, "extra": 2}))


@pytest.mark.parametrize("grade", [
    {"version": 2},
    {"version": 2, "basic": {}},
    {"version": 2, "basic": {key: value for key, value in _v2_basic().items() if key != "vibrance"}},
    {"version": 2, "basic": {key: value for key, value in _v2_basic().items() if key != "blacks"}},
])
def test_v2_requires_the_complete_ten_key_basic(grade):
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(grade)


@pytest.mark.parametrize("domain", [None, "", "ACES", "srgb", 0, True])
def test_v2_rejects_invalid_exposure_domain(domain):
    with pytest.raises(fd.FilmError):
        fd._normalize_grade(_v2(exposure_domain=domain))


@pytest.mark.parametrize("version", [True, 2.0, "2", 3, 0, -1])
def test_v2_rejects_non_integer_or_unknown_version(version):
    with pytest.raises(fd.FilmError):
        fd._normalize_grade({"version": version, "basic": _v2_basic()})


def test_v2_lazy_upgrade_collapses_to_exact_v1_bytes():
    neutral = _v2()
    assert fd._normalize_grade(neutral) is None

    display_only = _v2(basic=_v2_basic(exposure_ev=0.5, contrast=1.25))
    assert fd._normalize_grade(display_only) == fd._normalize_grade(
        {"version": 1, "basic": {"exposure_ev": 0.5, "contrast": 1.25}})

    linear_zero = _v2(exposure_domain="linear")
    assert fd._normalize_grade(linear_zero) is None

    linear_exposure = _v2(exposure_domain="linear", basic=_v2_basic(exposure_ev=0.25))
    assert json.loads(fd._normalize_grade(linear_exposure))["version"] == 2


@pytest.mark.parametrize("key", V2_ONLY)
def test_any_non_neutral_v2_only_control_stays_version_two(key):
    canonical = fd._normalize_grade(_v2(basic=_v2_basic(**{key: 10})))
    parsed = json.loads(canonical)
    assert parsed["version"] == 2 and parsed["exposure_domain"] == "display"


def test_v2_lut_is_preserved_in_canonical_output():
    parsed = json.loads(fd._normalize_grade(
        _v2(basic=_v2_basic(shadows=20), lut={"asset_id": "lut-look", "strength": 0.5})))
    assert parsed["version"] == 2
    assert parsed["lut"] == {"asset_id": "lut-look", "strength": 0.5}


def test_v1_parser_rejects_v2_fields_and_v1_only_path_rejects_v2():
    with pytest.raises(fd.FilmError):
        fd._normalize_grade({"version": 1, "basic": {"vibrance": 10}})
    with pytest.raises(fd.FilmError):
        fd._normalize_grade({"version": 1, "exposure_domain": "linear"})
    with pytest.raises(fd.FilmError):
        _v1_only_normalize(_v2(basic=_v2_basic(blacks=10)))


def test_v2_string_and_dict_length_limits():
    oversized = json.dumps(_v2()) + " " * (20001 - len(json.dumps(_v2())))
    assert len(oversized) > 20000
    with pytest.raises(fd.FilmError) as raised:
        fd._normalize_grade(oversized)
    assert raised.value.code == "FIELD_TOO_LARGE"

    padded = json.dumps(_v2(basic=_v2_basic(blacks=10)), indent=2)
    padded = padded + " " * (5000 - len(padded))
    parsed = json.loads(fd._normalize_grade(padded))
    assert parsed["version"] == 2 and parsed["exposure_domain"] == "display"

    v1_oversized = json.dumps({"version": 1, "basic": {"exposure_ev": 0.5}})
    v1_oversized = v1_oversized + " " * (4001 - len(v1_oversized))
    with pytest.raises(fd.FilmError) as raised:
        fd._normalize_grade(v1_oversized)
    assert raised.value.code == "FIELD_TOO_LARGE"


def test_v2_flows_through_parse_film_and_revision_checked_set(tmp_path, monkeypatch):
    value = _v2(basic=_v2_basic(highlights=30))
    doc = fd.parse_film(_film(value))
    raw = doc["tracks"][0]["clips"][0]["attrs"]["data-film-grade"]
    assert json.loads(raw)["version"] == 2

    _project(tmp_path, monkeypatch, _film())
    revision = fd.read_project_film("grade-v2-project")["rev"]
    result = fd.edit_project_film(
        "grade-v2-project", revision,
        [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": value}],
        require_base=True, source="grade-v2-contract-test",
    )
    assert result["rev"] != revision
    stored = _clip()["attrs"]["data-film-grade"]
    assert json.loads(stored) == json.loads(raw)

    removed = fd.edit_project_film(
        "grade-v2-project", result["rev"],
        [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": None}],
        require_base=True, source="grade-v2-contract-test",
    )
    assert removed["rev"] != result["rev"]
    assert "data-film-grade" not in _clip()["attrs"]
