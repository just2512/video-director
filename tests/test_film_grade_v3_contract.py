"""Grade v3 contract: strict schema, canonical bytes and neutral collapse."""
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
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"></section>
</body></html>'''

FILM_AUDIO = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body>
<section id="video-track" data-label="video">
<video id="v1" src="media/a.mp4#t=0,4" at="0"></video>
</section>
<section id="audio-track" data-label="audio">
<audio id="a1" src="media/a.mp4#t=0,4" at="0"{grade}></audio>
</section>
</body></html>'''

BASIC_DEFAULTS = {
    "exposure_ev": 0.0, "contrast": 1.0, "temperature_shift": 0.0,
    "tint_shift": 0.0, "saturation": 1.0, "vibrance": 0.0,
    "highlights": 0.0, "shadows": 0.0, "whites": 0.0, "blacks": 0.0,
}
BASIC_RANGES = {
    "exposure_ev": (-5.0, 5.0),
    "contrast": (0.0, 4.0),
    "temperature_shift": (-100.0, 100.0),
    "tint_shift": (-100.0, 100.0),
    "saturation": (0.0, 4.0),
    "vibrance": (-100.0, 100.0),
    "highlights": (-100.0, 100.0),
    "shadows": (-100.0, 100.0),
    "whites": (-100.0, 100.0),
    "blacks": (-100.0, 100.0),
}
WHEEL_DEFAULTS = {
    "lift": {"r": 0.0, "g": 0.0, "b": 0.0, "m": 0.0},
    "gamma": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
    "gain": {"r": 1.0, "g": 1.0, "b": 1.0, "m": 1.0},
}
WHEEL_RANGES = {
    "lift": (-1.0, 1.0),
    "gamma": (0.01, 4.0),
    "gain": (0.0, 4.0),
}
WHEEL_CHANNELS = ("r", "g", "b", "m")
CURVE_NAMES = ("master", "red", "green", "blue")
HSL_BANDS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta")
HSL_RANGES = {
    "hue": (-180.0, 180.0),
    "saturation": (-100.0, 100.0),
    "lightness": (-100.0, 100.0),
}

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
V2_GOLDEN = (
    '{"basic":{"blacks":0.0,"contrast":1.0,"exposure_ev":0.0,"highlights":0.0,'
    '"saturation":1.0,"shadows":0.0,"temperature_shift":0.0,"tint_shift":0.0,'
    '"vibrance":25.0,"whites":0.0},"exposure_domain":"display","lut":null,'
    '"space":"rec709","version":2}'
)
V2_GOLDEN_SHA256 = "8157aaf5dc6bcc5afd43fadda7d48957772d0df20195e16730c78878519c3da5"


def _basic(**overrides: float) -> dict[str, float]:
    value = dict(BASIC_DEFAULTS)
    value.update(overrides)
    return value


def _wheels() -> dict[str, dict[str, float]]:
    return {name: dict(channels) for name, channels in WHEEL_DEFAULTS.items()}


def _non_neutral_wheels() -> dict[str, dict[str, float]]:
    wheels = _wheels()
    wheels["lift"]["r"] = 0.1
    return wheels


def _curves() -> dict[str, list[list[float]]]:
    return {name: [[0.0, 0.0], [1.0, 1.0]] for name in CURVE_NAMES}


def _hsl() -> dict[str, dict[str, float]]:
    return {band: {field: 0.0 for field in HSL_RANGES} for band in HSL_BANDS}


def _v3(**overrides) -> dict:
    value = {
        "version": 3,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": _basic(),
        "wheels": _wheels(),
        "curves": _curves(),
        "hsl": _hsl(),
        "lut": None,
    }
    value.update(overrides)
    return value


def _assert_invalid(value, code: str = "INVALID_FILM_GRADE", status: int = 422) -> None:
    with pytest.raises(fd.FilmError) as raised:
        fd._normalize_grade(value)
    assert raised.value.code == code
    assert raised.value.status == status


def _film(grade: dict | str) -> str:
    text = grade if isinstance(grade, str) else json.dumps(grade, ensure_ascii=False)
    return FILM.format(grade=f" data-film-grade='{text}'")


def _project(tmp_path, monkeypatch, text: str):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / "grade-v3-project"
    (project / "media").mkdir(parents=True)
    (project / "media" / "a.mp4").write_bytes(b"")
    (project / "img").mkdir()
    (project / "img" / "p.png").write_bytes(b"")
    (project / "film.html").write_text(text, encoding="utf-8")
    return project


def _clip(project_id: str = "grade-v3-project") -> dict:
    doc = fd.read_project_film(project_id)["doc"]
    return next(clip for track in doc["tracks"] for clip in track["clips"] if clip["id"] == "v1")


def test_v3_canonical_shape_key_order_and_roundtrip():
    wheels = _wheels()
    wheels["lift"]["r"] = 0.125
    hsl = _hsl()
    hsl["red"]["hue"] = 12.5
    grade = _v3(
        basic=_basic(exposure_ev=0.5), wheels=wheels, hsl=hsl,
        lut={"asset_id": "look-1", "strength": 0.75},
    )
    canonical = fd._normalize_grade(grade)
    assert isinstance(canonical, str)
    parsed = json.loads(canonical)
    assert list(parsed) == [
        "basic", "curves", "exposure_domain", "hsl", "lut", "space", "version", "wheels",
    ]
    assert parsed["version"] == 3
    assert parsed["space"] == "rec709"
    assert parsed["exposure_domain"] == "display"
    assert parsed["lut"] == {"asset_id": "look-1", "strength": 0.75}
    assert list(parsed["basic"]) == sorted(BASIC_DEFAULTS)
    assert len(parsed["basic"]) == 10
    assert parsed["basic"]["exposure_ev"] == 0.5
    assert list(parsed["wheels"]) == ["gain", "gamma", "lift"]
    for name in ("lift", "gamma", "gain"):
        assert list(parsed["wheels"][name]) == ["b", "g", "m", "r"]
    assert parsed["wheels"]["lift"]["r"] == 0.125
    assert list(parsed["curves"]) == ["blue", "green", "master", "red"]
    assert parsed["curves"]["master"] == [[0.0, 0.0], [1.0, 1.0]]
    assert list(parsed["hsl"]) == sorted(HSL_BANDS)
    for band in HSL_BANDS:
        assert list(parsed["hsl"][band]) == ["hue", "lightness", "saturation"]
    assert parsed["hsl"]["red"] == {"hue": 12.5, "lightness": 0.0, "saturation": 0.0}
    assert canonical == json.dumps(
        parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert fd._normalize_grade(canonical) == canonical


def test_v3_rounds_all_numeric_fields_to_six_places():
    wheels = _wheels()
    wheels["lift"]["r"] = -0.1234567
    wheels["gamma"]["g"] = 1.2345678
    wheels["gain"]["b"] = 3.9999999
    curves = _curves()
    curves["master"] = [[0.0, 0.0], [0.3333333, 0.1234567], [1.0, 1.0]]
    hsl = _hsl()
    hsl["blue"]["hue"] = 12.3456789
    hsl["blue"]["saturation"] = -33.3333333
    hsl["blue"]["lightness"] = 100.0
    grade = _v3(
        basic=_basic(
            exposure_ev=1.2345678, contrast=1.2345678, temperature_shift=-99.9999999,
        ),
        wheels=wheels, curves=curves, hsl=hsl,
        lut={"asset_id": "look-1", "strength": 0.1234567},
    )
    parsed = json.loads(fd._normalize_grade(grade))
    assert parsed["basic"]["exposure_ev"] == 1.234568
    assert parsed["basic"]["contrast"] == 1.234568
    assert parsed["basic"]["temperature_shift"] == -100.0
    assert parsed["wheels"]["lift"]["r"] == -0.123457
    assert parsed["wheels"]["gamma"]["g"] == 1.234568
    assert parsed["wheels"]["gain"]["b"] == 4.0
    assert parsed["curves"]["master"] == [
        [0.0, 0.0], [0.333333, 0.123457], [1.0, 1.0],
    ]
    assert parsed["hsl"]["blue"] == {
        "hue": 12.345679, "lightness": 100.0, "saturation": -33.333333,
    }
    assert parsed["lut"] == {"asset_id": "look-1", "strength": 0.123457}


def test_v3_optional_space_domain_lut_defaults_in_canonical_output():
    grade = _v3(wheels=_non_neutral_wheels())
    for key in ("space", "exposure_domain", "lut"):
        grade.pop(key)
    parsed = json.loads(fd._normalize_grade(grade))
    assert parsed["version"] == 3
    assert parsed["space"] == "rec709"
    assert parsed["exposure_domain"] == "display"
    assert parsed["lut"] is None

    linear = json.loads(fd._normalize_grade(
        _v3(exposure_domain="linear", wheels=_non_neutral_wheels())))
    assert linear["exposure_domain"] == "linear"


def test_v1_and_v2_golden_bytes_are_unchanged():
    canonical_v1 = fd._normalize_grade(
        {"version": 1, "basic": {"exposure_ev": 0.5, "saturation": 1.2}})
    assert canonical_v1 == V1_GOLDEN
    assert hashlib.sha256(canonical_v1.encode("utf-8")).hexdigest() == V1_GOLDEN_SHA256

    with_lut = fd._normalize_grade({
        "version": 1, "basic": {"contrast": 1.25},
        "lut": {"asset_id": "lut-look", "strength": 0.75},
    })
    assert with_lut == V1_LUT_GOLDEN
    assert hashlib.sha256(with_lut.encode("utf-8")).hexdigest() == V1_LUT_GOLDEN_SHA256

    canonical_v2 = fd._normalize_grade({
        "version": 2, "space": "rec709", "exposure_domain": "display",
        "basic": _basic(vibrance=25.0), "lut": None,
    })
    assert canonical_v2 == V2_GOLDEN
    assert hashlib.sha256(canonical_v2.encode("utf-8")).hexdigest() == V2_GOLDEN_SHA256


def test_v3_all_neutral_sections_normalize_to_none():
    assert fd._normalize_grade(_v3()) is None
    assert fd._normalize_grade(_v3(space="rec709", exposure_domain="display", lut=None)) is None
    grade = _v3()
    grade.pop("space")
    grade.pop("exposure_domain")
    grade.pop("lut")
    assert fd._normalize_grade(grade) is None


def test_v3_neutral_sections_collapse_to_exact_v1_bytes():
    canonical = fd._normalize_grade(_v3(basic=_basic(exposure_ev=0.5, saturation=1.2)))
    assert canonical == V1_GOLDEN
    assert canonical == fd._normalize_grade(
        {"version": 1, "basic": {"exposure_ev": 0.5, "saturation": 1.2}})


def test_v3_neutral_sections_collapse_through_v2_lazy_upgrade():
    canonical = fd._normalize_grade(_v3(basic=_basic(vibrance=25.0)))
    assert canonical == V2_GOLDEN
    assert canonical == fd._normalize_grade({
        "version": 2, "space": "rec709", "exposure_domain": "display",
        "basic": _basic(vibrance=25.0), "lut": None,
    })


def test_v3_neutral_linear_exposure_collapse_and_upgrade():
    assert fd._normalize_grade(_v3(exposure_domain="linear")) is None
    canonical = fd._normalize_grade(
        _v3(exposure_domain="linear", basic=_basic(exposure_ev=0.25)))
    parsed = json.loads(canonical)
    assert parsed["version"] == 2
    assert parsed["exposure_domain"] == "linear"
    assert parsed["basic"]["exposure_ev"] == 0.25


def test_v3_neutral_lut_only_collapses_to_v1_bytes():
    canonical = fd._normalize_grade(
        _v3(lut={"asset_id": "lut-look", "strength": 0.5}))
    assert canonical == fd._normalize_grade({
        "version": 1, "basic": {}, "lut": {"asset_id": "lut-look", "strength": 0.5},
    })
    parsed = json.loads(canonical)
    assert parsed["version"] == 1
    assert parsed["lut"] == {"asset_id": "lut-look", "strength": 0.5}


def test_v3_identity_curve_with_interior_points_counts_as_neutral():
    curves = _curves()
    curves["master"] = [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]]
    curves["red"] = [[0.0, 0.0], [0.25, 0.25], [0.75, 0.75], [1.0, 1.0]]
    grade = _v3(basic=_basic(exposure_ev=0.5), curves=curves)
    assert fd._normalize_grade(grade) == fd._normalize_grade(
        {"version": 1, "basic": {"exposure_ev": 0.5}})

    curves = _curves()
    curves["master"] = [[0.0, 0.0], [0.5, 0.5 + 5e-10], [1.0, 1.0]]
    assert fd._normalize_grade(_v3(curves=curves)) is None


def _non_neutral_grades() -> dict[str, dict]:
    cases: dict[str, dict] = {}
    wheels = _wheels()
    wheels["lift"]["r"] = 0.1
    cases["lift"] = _v3(wheels=wheels)
    wheels = _wheels()
    wheels["gamma"]["m"] = 1.1
    cases["gamma"] = _v3(wheels=wheels)
    wheels = _wheels()
    wheels["gain"]["g"] = 1.1
    cases["gain"] = _v3(wheels=wheels)
    for name in CURVE_NAMES:
        curves = _curves()
        curves[name] = [[0.0, 0.0], [0.5, 0.6 if name == "master" else 0.4], [1.0, 1.0]]
        cases["curve_" + name] = _v3(curves=curves)
    hsl = _hsl()
    hsl["red"]["hue"] = 10.0
    cases["hsl_hue"] = _v3(hsl=hsl)
    hsl = _hsl()
    hsl["orange"]["saturation"] = 5.0
    cases["hsl_saturation"] = _v3(hsl=hsl)
    hsl = _hsl()
    hsl["magenta"]["lightness"] = -5.0
    cases["hsl_lightness"] = _v3(hsl=hsl)
    return cases


def test_any_non_neutral_v3_section_emits_complete_v3():
    for name, grade in _non_neutral_grades().items():
        canonical = fd._normalize_grade(grade)
        assert isinstance(canonical, str), name
        parsed = json.loads(canonical)
        assert parsed["version"] == 3, name
        assert set(parsed) == {
            "version", "space", "exposure_domain", "basic", "wheels", "curves", "hsl", "lut",
        }
        assert len(parsed["basic"]) == 10
        assert set(parsed["wheels"]) == {"lift", "gamma", "gain"}
        assert set(parsed["curves"]) == set(CURVE_NAMES)
        assert set(parsed["hsl"]) == set(HSL_BANDS)
        assert parsed["lut"] is None


def test_non_neutral_v3_keeps_basic_domain_and_lut():
    grade = _v3(
        exposure_domain="linear",
        basic=_basic(exposure_ev=0.5, vibrance=20.0),
        wheels=_non_neutral_wheels(),
        lut={"asset_id": "lut-look", "strength": 0.25},
    )
    parsed = json.loads(fd._normalize_grade(grade))
    assert parsed["version"] == 3
    assert parsed["exposure_domain"] == "linear"
    assert parsed["basic"]["exposure_ev"] == 0.5
    assert parsed["basic"]["vibrance"] == 20.0
    assert parsed["lut"] == {"asset_id": "lut-look", "strength": 0.25}


@pytest.mark.parametrize("version", [True, False, 2.0, 3.0, "3", 4, 0, -1, None])
def test_v3_rejects_non_integer_or_unknown_version(version):
    _assert_invalid(_v3(version=version))


def test_v3_rejects_missing_version():
    grade = _v3()
    grade.pop("version")
    _assert_invalid(grade)


@pytest.mark.parametrize("space", ["p3", None, "", 0, True, "REC709", " rec709"])
def test_v3_rejects_invalid_space(space):
    _assert_invalid(_v3(space=space))


@pytest.mark.parametrize("domain", [None, "", "ACES", "srgb", 0, True])
def test_v3_rejects_invalid_exposure_domain(domain):
    _assert_invalid(_v3(exposure_domain=domain))


@pytest.mark.parametrize("section", ["basic", "wheels", "curves", "hsl"])
def test_v3_requires_complete_top_level_sections(section):
    grade = _v3()
    grade.pop(section)
    _assert_invalid(grade)


def test_v3_rejects_unknown_top_level_keys():
    grade = _v3()
    grade["extra"] = 1
    _assert_invalid(grade)
    grade = _v3()
    grade["sharpen"] = {}
    _assert_invalid(grade)


@pytest.mark.parametrize("bad", [None, [], 3, "not-json", "[]", "3", "null"])
def test_v3_rejects_non_object_grade(bad):
    _assert_invalid(bad)


@pytest.mark.parametrize("key", list(BASIC_DEFAULTS))
def test_v3_basic_requires_all_keys(key):
    grade = _v3()
    grade["basic"].pop(key)
    _assert_invalid(grade)


def test_v3_basic_rejects_unknown_and_non_object():
    grade = _v3()
    grade["basic"]["midtones"] = 10.0
    _assert_invalid(grade)
    for bad in (None, [], "basic", 0, True):
        _assert_invalid(_v3(basic=bad))


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, "0.5", None, [], {}])
def test_v3_basic_rejects_boolean_nonfinite_and_nonnumber(bad):
    for key in BASIC_DEFAULTS:
        grade = _v3()
        grade["basic"][key] = bad
        _assert_invalid(grade)


def test_v3_basic_rejects_out_of_range():
    for key, (low, high) in BASIC_RANGES.items():
        for bad in (low - 0.000001, high + 0.000001):
            grade = _v3()
            grade["basic"][key] = bad
            _assert_invalid(grade)


def test_v3_basic_boundaries_are_accepted():
    for key, (low, high) in BASIC_RANGES.items():
        for value in (low, high):
            grade = _v3(
                basic=_basic(**{key: value}),
                wheels=_non_neutral_wheels(),
            )
            parsed = json.loads(fd._normalize_grade(grade))
            assert parsed["basic"][key] == round(value, 6)


@pytest.mark.parametrize("wheel", ["lift", "gamma", "gain"])
def test_v3_wheels_requires_all_wheels(wheel):
    grade = _v3()
    grade["wheels"].pop(wheel)
    _assert_invalid(grade)


def test_v3_wheels_rejects_unknown_malformed_and_missing_channels():
    grade = _v3()
    grade["wheels"]["offset"] = {}
    _assert_invalid(grade)
    for bad in (None, [], "wheels", 1):
        _assert_invalid(_v3(wheels=bad))
    for wheel in ("lift", "gamma", "gain"):
        for channel in WHEEL_CHANNELS:
            grade = _v3()
            grade["wheels"][wheel].pop(channel)
            _assert_invalid(grade)
        grade = _v3()
        grade["wheels"][wheel]["x"] = 0.0
        _assert_invalid(grade)
        grade = _v3()
        grade["wheels"][wheel] = []
        _assert_invalid(grade)


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, "0", None])
def test_v3_wheels_reject_boolean_nonfinite_and_nonnumber(bad):
    for wheel in ("lift", "gamma", "gain"):
        for channel in WHEEL_CHANNELS:
            grade = _v3()
            grade["wheels"][wheel][channel] = bad
            _assert_invalid(grade)


def test_v3_wheels_reject_out_of_range():
    for wheel, (low, high) in WHEEL_RANGES.items():
        for channel in WHEEL_CHANNELS:
            for bad in (low - 0.000001, high + 0.000001):
                grade = _v3()
                grade["wheels"][wheel][channel] = bad
                _assert_invalid(grade)


def test_v3_wheels_boundaries_are_accepted():
    for wheel, (low, high) in WHEEL_RANGES.items():
        for channel in WHEEL_CHANNELS:
            for value in (low, high):
                grade = _v3()
                grade["wheels"][wheel][channel] = value
                parsed = json.loads(fd._normalize_grade(grade))
                assert parsed["wheels"][wheel][channel] == round(value, 6)


@pytest.mark.parametrize("name", CURVE_NAMES)
def test_v3_curves_require_all_curves(name):
    grade = _v3()
    grade["curves"].pop(name)
    _assert_invalid(grade)


def test_v3_curves_reject_unknown_and_malformed_container():
    grade = _v3()
    grade["curves"]["alpha"] = [[0.0, 0.0], [1.0, 1.0]]
    _assert_invalid(grade)
    for bad in (None, [], "curves", 1):
        _assert_invalid(_v3(curves=bad))


@pytest.mark.parametrize("name", CURVE_NAMES)
def test_v3_each_curve_rejects_invalid_points(name):
    cases = [
        None,
        {},
        "curve",
        [],
        [[0.0, 0.0]],  # too few points
        [[0.0, 0.0], [0.5, 0.2], [0.5, 0.3], [1.0, 1.0]],  # duplicate x
        [[0.0, 0.0], [0.6, 0.2], [0.4, 0.3], [1.0, 1.0]],  # decreasing x
        [[0.1, 0.0], [1.0, 1.0]],  # first x is not 0
        [[0.0, 0.0], [0.9, 1.0]],  # last x is not 1
        [[0.0, 0.0], [0.5, 0.6], [0.7, 0.5], [1.0, 1.0]],  # decreasing y
        [[0.0000001, 0.0], [1.0, 1.0]],  # endpoint only rounds to 0
        [[0.0, 0.0], [0.9999999, 1.0]],  # endpoint only rounds to 1
        [[0.0, 0.0], [0.0000001, 0.1], [0.0000002, 0.2], [1.0, 1.0]],  # rounding collision
    ]
    for points in cases:
        grade = _v3()
        grade["curves"][name] = points
        _assert_invalid(grade)


def test_v3_curves_point_count_bounds():
    grade = _v3()
    grade["curves"]["master"] = [[i / 32, i / 32] for i in range(33)]
    _assert_invalid(grade)

    grade = _v3(wheels=_non_neutral_wheels())
    grade["curves"]["master"] = [[i / 31, i / 31] for i in range(32)]
    parsed = json.loads(fd._normalize_grade(grade))
    assert len(parsed["curves"]["master"]) == 32

    grade = _v3(wheels=_non_neutral_wheels())
    grade["curves"]["master"] = [[0.0, 0.0], [1.0, 1.0]]
    parsed = json.loads(fd._normalize_grade(grade))
    assert parsed["curves"]["master"] == [[0.0, 0.0], [1.0, 1.0]]


@pytest.mark.parametrize("point", [
    [0.0], [0.0, 0.0, 0.0], 0, "0,0", None, {"x": 0, "y": 0}, (0.0, 0.0),
])
def test_v3_curve_rejects_wrong_point_shape(point):
    grade = _v3()
    grade["curves"]["master"] = [[0.0, 0.0], point, [1.0, 1.0]]
    _assert_invalid(grade)


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, "0.5", None])
def test_v3_curves_reject_boolean_nonfinite_and_nonnumber(bad):
    for coordinate in (0, 1):
        point = [0.5, 0.5]
        point[coordinate] = bad
        grade = _v3()
        grade["curves"]["red"] = [[0.0, 0.0], point, [1.0, 1.0]]
        _assert_invalid(grade)


@pytest.mark.parametrize("point", [
    [-0.000001, 0.5], [1.000001, 0.5], [0.5, -0.000001], [0.5, 1.000001],
])
def test_v3_curves_reject_out_of_range_point(point):
    grade = _v3()
    grade["curves"]["green"] = [[0.0, 0.0], point, [1.0, 1.0]]
    _assert_invalid(grade)


def test_v3_curves_accept_equal_y_and_integer_coordinates():
    grade = _v3(wheels=_non_neutral_wheels())
    grade["curves"]["blue"] = [[0, 0], [0.5, 0.2], [0.7, 0.2], [1, 1]]
    parsed = json.loads(fd._normalize_grade(grade))
    assert parsed["curves"]["blue"] == [
        [0.0, 0.0], [0.5, 0.2], [0.7, 0.2], [1.0, 1.0],
    ]


@pytest.mark.parametrize("band", HSL_BANDS)
def test_v3_hsl_requires_all_bands(band):
    grade = _v3()
    grade["hsl"].pop(band)
    _assert_invalid(grade)


def test_v3_hsl_rejects_unknown_and_malformed_fields():
    grade = _v3()
    grade["hsl"]["teal"] = {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
    _assert_invalid(grade)
    for bad in (None, [], "hsl", 1):
        _assert_invalid(_v3(hsl=bad))
    for band in HSL_BANDS:
        grade = _v3()
        grade["hsl"][band] = []
        _assert_invalid(grade)
        for field in HSL_RANGES:
            grade = _v3()
            grade["hsl"][band].pop(field)
            _assert_invalid(grade)
        grade = _v3()
        grade["hsl"][band]["vibrance"] = 0.0
        _assert_invalid(grade)


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, "0", None])
def test_v3_hsl_rejects_boolean_nonfinite_and_nonnumber(bad):
    for band in HSL_BANDS:
        for field in HSL_RANGES:
            grade = _v3()
            grade["hsl"][band][field] = bad
            _assert_invalid(grade)


def test_v3_hsl_rejects_out_of_range():
    for field, (low, high) in HSL_RANGES.items():
        for bad in (low - 0.000001, high + 0.000001):
            for band in HSL_BANDS:
                grade = _v3()
                grade["hsl"][band][field] = bad
                _assert_invalid(grade)


def test_v3_hsl_boundaries_are_accepted():
    for band in HSL_BANDS:
        for field, (low, high) in HSL_RANGES.items():
            for value in (low, high):
                grade = _v3()
                grade["hsl"][band][field] = value
                parsed = json.loads(fd._normalize_grade(grade))
                assert parsed["hsl"][band][field] == round(value, 6)


def test_v3_lut_defaults_and_valid_boundaries():
    grade = _v3(wheels=_non_neutral_wheels(), lut={"asset_id": "a"})
    assert json.loads(fd._normalize_grade(grade))["lut"] == {"asset_id": "a", "strength": 1.0}
    for asset_id in ("a", "A0._-z", "a" + "b" * 127):
        grade = _v3(wheels=_non_neutral_wheels(),
                    lut={"asset_id": asset_id, "strength": 0.0})
        assert json.loads(fd._normalize_grade(grade))["lut"] == {
            "asset_id": asset_id, "strength": 0.0}
    for strength in (0, 1, 0.5):
        grade = _v3(wheels=_non_neutral_wheels(),
                    lut={"asset_id": "lut-a", "strength": strength})
        assert json.loads(fd._normalize_grade(grade))["lut"]["strength"] == float(strength)
    assert json.loads(fd._normalize_grade(_v3(wheels=_non_neutral_wheels(), lut=None)))["lut"] is None


@pytest.mark.parametrize("lut", [
    "lut-a", 1, [], True,
    {"strength": 0.5},
    {"asset_id": "lut-a", "strength": 0.5, "extra": 1},
    {"asset_id": "", "strength": 1.0},
    {"asset_id": "-bad", "strength": 1.0},
    {"asset_id": "bad id", "strength": 1.0},
    {"asset_id": "bad!id", "strength": 1.0},
    {"asset_id": "a/b", "strength": 1.0},
    {"asset_id": "a" * 129, "strength": 1.0},
    {"asset_id": 123, "strength": 1.0},
    {"asset_id": None, "strength": 1.0},
    {"asset_id": True, "strength": 1.0},
    {"asset_id": "lut-a", "strength": -0.000001},
    {"asset_id": "lut-a", "strength": 1.000001},
    {"asset_id": "lut-a", "strength": True},
    {"asset_id": "lut-a", "strength": False},
    {"asset_id": "lut-a", "strength": "0.5"},
    {"asset_id": "lut-a", "strength": None},
    {"asset_id": "lut-a", "strength": math.nan},
    {"asset_id": "lut-a", "strength": math.inf},
    {"asset_id": "lut-a", "strength": -math.inf},
])
def test_v3_rejects_invalid_lut(lut):
    _assert_invalid(_v3(wheels=_non_neutral_wheels(), lut=lut))


def test_v3_rejects_non_standard_json_literals():
    for literal in ("NaN", "Infinity", "-Infinity"):
        grade = _v3(wheels=_non_neutral_wheels())
        grade["basic"]["blacks"] = float(literal)
        text = json.dumps(grade)
        assert literal in text
        _assert_invalid(text)
        grade = _v3(wheels=_non_neutral_wheels())
        grade["curves"]["master"] = [[0.0, 0.0], [1.0, float(literal)]]
        text = json.dumps(grade)
        assert literal in text
        _assert_invalid(text)


def test_v3_string_length_limit_64000_preserves_v1_v2_limits():
    base = json.dumps(_v3(wheels=_non_neutral_wheels()))
    assert len(base) < 20000

    padded = base + " " * (30000 - len(base))
    assert json.loads(fd._normalize_grade(padded))["version"] == 3

    padded64 = base + " " * (64000 - len(base))
    assert len(padded64) == 64000
    assert json.loads(fd._normalize_grade(padded64))["version"] == 3

    too_long = base + " " * (64001 - len(base))
    assert len(too_long) == 64001
    _assert_invalid(too_long, code="FIELD_TOO_LARGE")

    v1_base = json.dumps({"version": 1, "basic": {"exposure_ev": 0.5}})
    padded_v1 = v1_base + " " * (4000 - len(v1_base))
    assert len(padded_v1) == 4000
    assert fd._normalize_grade(padded_v1) == fd._normalize_grade(v1_base)
    _assert_invalid(v1_base + " " * (4001 - len(v1_base)), code="FIELD_TOO_LARGE")

    v2_base = json.dumps({
        "version": 2, "space": "rec709", "exposure_domain": "display",
        "basic": _basic(vibrance=25.0), "lut": None,
    })
    padded_v2 = v2_base + " " * (20000 - len(v2_base))
    assert len(padded_v2) == 20000
    assert json.loads(fd._normalize_grade(padded_v2))["version"] == 2
    _assert_invalid(v2_base + " " * (20001 - len(v2_base)), code="FIELD_TOO_LARGE")


def test_v3_over_v2_limit_invalid_schema_still_reports_schema_error():
    base = json.dumps(_v3(wheels=_non_neutral_wheels()))
    grade = _v3(wheels=_non_neutral_wheels())
    grade["extra"] = 1
    text = json.dumps(grade)
    assert len(text) < 30000
    text = text + " " * (30000 - len(text))
    assert len(text) > 20000
    _assert_invalid(text)
    _assert_invalid("not-json")
    _assert_invalid("{" + " " * (64000 - len(base)) + "}", code="FIELD_TOO_LARGE")


def test_v3_flows_through_parse_film_and_revision_checked_set(tmp_path, monkeypatch):
    grade = _v3(
        basic=_basic(exposure_ev=0.5),
        wheels=_non_neutral_wheels(),
        lut={"asset_id": "look-1", "strength": 0.5},
    )
    canonical = fd._normalize_grade(grade)
    doc = fd.parse_film(_film(grade))
    raw = doc["tracks"][0]["clips"][0]["attrs"]["data-film-grade"]
    assert fd._normalize_grade(raw) == canonical
    assert json.loads(raw)["version"] == 3

    _project(tmp_path, monkeypatch, FILM.format(grade=""))
    revision = fd.read_project_film("grade-v3-project")["rev"]
    result = fd.edit_project_film(
        "grade-v3-project", revision,
        [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": grade}],
        require_base=True, source="grade-v3-contract-test",
    )
    assert result["rev"] != revision
    stored = _clip()["attrs"]["data-film-grade"]
    assert stored == canonical

    collapsed_grade = _v3(basic=_basic(exposure_ev=0.5, saturation=1.2))
    collapsed = fd.edit_project_film(
        "grade-v3-project", result["rev"],
        [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": collapsed_grade}],
        require_base=True, source="grade-v3-contract-test",
    )
    assert collapsed["rev"] != result["rev"]
    stored_collapsed = _clip()["attrs"]["data-film-grade"]
    assert stored_collapsed == V1_GOLDEN
    assert json.loads(stored_collapsed)["version"] == 1

    neutral = fd.edit_project_film(
        "grade-v3-project", collapsed["rev"],
        [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": _v3()}],
        require_base=True, source="grade-v3-contract-test",
    )
    assert neutral["rev"] != collapsed["rev"]
    assert "data-film-grade" not in _clip()["attrs"]


def test_v3_invalid_set_is_rejected_without_writing_film_html(tmp_path, monkeypatch):
    project = _project(tmp_path, monkeypatch, FILM.format(grade=""))
    film_path = project / "film.html"
    before = film_path.read_bytes()
    revision = fd.read_project_film("grade-v3-project")["rev"]

    bad_grade = _v3(wheels=_non_neutral_wheels())
    bad_grade["curves"]["master"] = [[0.0, 0.0], [0.5, 0.6], [0.7, 0.5], [1.0, 1.0]]
    with pytest.raises(fd.FilmError) as raised:
        fd.edit_project_film(
            "grade-v3-project", revision,
            [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": bad_grade}],
            require_base=True, source="grade-v3-contract-test",
        )
    assert raised.value.code == "INVALID_FILM_GRADE"
    assert film_path.read_bytes() == before
    assert fd.read_project_film("grade-v3-project")["rev"] == revision

    oversized = json.dumps(_v3(wheels=_non_neutral_wheels()))
    oversized = oversized + " " * (64001 - len(oversized))
    with pytest.raises(fd.FilmError) as raised:
        fd.edit_project_film(
            "grade-v3-project", revision,
            [{"op": "set", "clip": "v1", "field": "data-film-grade", "value": oversized}],
            require_base=True, source="grade-v3-contract-test",
        )
    assert raised.value.code == "FIELD_TOO_LARGE"
    assert film_path.read_bytes() == before
    assert fd.read_project_film("grade-v3-project")["rev"] == revision


def test_v3_grade_on_audio_clip_is_rejected_by_parse_and_set(tmp_path, monkeypatch):
    grade = _v3(wheels=_non_neutral_wheels())
    text = json.dumps(grade)
    with pytest.raises(fd.FilmError):
        fd.parse_film(FILM_AUDIO.format(grade=f" data-film-grade='{text}'"))

    project = _project(tmp_path, monkeypatch, FILM_AUDIO.format(grade=""))
    film_path = project / "film.html"
    before = film_path.read_bytes()
    revision = fd.read_project_film("grade-v3-project")["rev"]
    with pytest.raises(fd.FilmError) as raised:
        fd.edit_project_film(
            "grade-v3-project", revision,
            [{"op": "set", "clip": "a1", "field": "data-film-grade", "value": grade}],
            require_base=True, source="grade-v3-contract-test",
        )
    assert raised.value.code == "FIELD_NOT_SUPPORTED"
    assert film_path.read_bytes() == before
