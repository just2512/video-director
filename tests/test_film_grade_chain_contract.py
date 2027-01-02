"""Grade v4 LUT-chain contract: strict schema, canonical bytes and neutral collapse.

The test keeps its own schema constants instead of importing them from the
module, so the contract is frozen independently from the implementation and
never imports ``film_document``.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
from pathlib import Path

import pytest

from video_director import film_grade_chain as gc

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
HSL_BANDS = (
    "red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta",
)
HSL_RANGES = {
    "hue": (-180.0, 180.0),
    "saturation": (-100.0, 100.0),
    "lightness": (-100.0, 100.0),
}
TOP_LEVEL_KEYS = [
    "basic", "curves", "exposure_domain", "hsl", "luts", "space", "version",
    "wheels",
]

V4_GOLDEN = (
    '{"basic":{"blacks":0.0,"contrast":1.0,"exposure_ev":0.5,"highlights":0.0,'
    '"saturation":1.0,"shadows":0.0,"temperature_shift":0.0,"tint_shift":0.0,'
    '"vibrance":0.0,"whites":0.0},"curves":{"blue":[[0.0,0.0],[1.0,1.0]],'
    '"green":[[0.0,0.0],[1.0,1.0]],"master":[[0.0,0.0],[1.0,1.0]],'
    '"red":[[0.0,0.0],[1.0,1.0]]},"exposure_domain":"display","hsl":{'
    '"blue":{"hue":0.0,"lightness":0.0,"saturation":0.0},'
    '"cyan":{"hue":0.0,"lightness":0.0,"saturation":0.0},'
    '"green":{"hue":0.0,"lightness":0.0,"saturation":0.0},'
    '"magenta":{"hue":0.0,"lightness":0.0,"saturation":0.0},'
    '"orange":{"hue":0.0,"lightness":0.0,"saturation":0.0},'
    '"purple":{"hue":0.0,"lightness":0.0,"saturation":0.0},'
    '"red":{"hue":12.5,"lightness":0.0,"saturation":0.0},'
    '"yellow":{"hue":0.0,"lightness":0.0,"saturation":0.0}},"luts":['
    '{"asset_id":"look-1","strength":0.75},'
    '{"asset_id":"look-2","strength":1.0}],"space":"rec709","version":4,'
    '"wheels":{"gain":{"b":1.0,"g":1.0,"m":1.0,"r":1.0},'
    '"gamma":{"b":1.0,"g":1.0,"m":1.0,"r":1.0},'
    '"lift":{"b":0.0,"g":0.0,"m":0.0,"r":0.125}}}'
)
V4_GOLDEN_SHA256 = "c956fef0ae01d3648d84e1936bf549cd01dafc2c0cafe42cf9010a97d1ceee2d"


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


def _v4(**overrides) -> dict:
    value = {
        "version": 4,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": _basic(),
        "wheels": _wheels(),
        "curves": _curves(),
        "hsl": _hsl(),
        "luts": [],
    }
    value.update(overrides)
    return value


def _assert_invalid(value, code: str = gc.CODE_INVALID_GRADE_CHAIN):
    with pytest.raises(gc.GradeChainError) as raised:
        gc.normalize_grade_v4(value)
    exc = raised.value
    assert isinstance(exc, ValueError)
    assert exc.code == code
    assert exc.message == str(exc)
    return exc


def _assert_ids_invalid(value, code: str = gc.CODE_INVALID_GRADE_CHAIN):
    with pytest.raises(gc.GradeChainError) as raised:
        gc.chain_asset_ids(value)
    assert raised.value.code == code


def test_module_constants_and_error_class():
    assert gc.GRADE_CHAIN_VERSION == 4
    assert gc.MAX_CHAIN_LUTS == 4
    assert gc.MAX_GRADE_CHAIN_LENGTH == 64000
    assert gc.CODE_INVALID_GRADE_CHAIN == "INVALID_GRADE_CHAIN"
    assert gc.CODE_INVALID_GRADE_CHAIN_LUTS == "INVALID_GRADE_CHAIN_LUTS"
    assert gc.CODE_INVALID_GRADE_CHAIN_LUT == "INVALID_GRADE_CHAIN_LUT"
    assert gc.CODE_FIELD_TOO_LARGE == "FIELD_TOO_LARGE"
    assert issubclass(gc.GradeChainError, ValueError)
    error = gc.GradeChainError("X_CODE", "boom")
    assert error.code == "X_CODE"
    assert error.message == "boom"
    assert str(error) == "boom"
    assert gc.TOP_LEVEL_KEYS == (
        "version", "space", "exposure_domain", "basic", "wheels", "curves",
        "hsl", "luts",
    )
    assert gc.BASE_SECTIONS == ("basic", "wheels", "curves", "hsl")
    assert dict(gc.BASIC_DEFAULTS) == BASIC_DEFAULTS
    assert dict(gc.BASIC_RANGES) == BASIC_RANGES
    assert gc.WHEEL_DEFAULTS == WHEEL_DEFAULTS
    assert gc.WHEEL_RANGES == WHEEL_RANGES
    assert gc.WHEEL_CHANNELS == WHEEL_CHANNELS
    assert gc.CURVE_NAMES == CURVE_NAMES
    assert (gc.CURVE_MIN_POINTS, gc.CURVE_MAX_POINTS) == (2, 32)
    assert gc.HSL_BANDS == HSL_BANDS
    assert gc.HSL_RANGES == HSL_RANGES
    assert gc.EXPOSURE_DOMAINS == ("display", "linear")
    assert gc.ASSET_ID_PATTERN.fullmatch("a")
    assert not gc.ASSET_ID_PATTERN.fullmatch("-bad")


def test_v4_canonical_shape_key_order_and_roundtrip():
    wheels = _wheels()
    wheels["lift"]["r"] = 0.125
    hsl = _hsl()
    hsl["red"]["hue"] = 12.5
    luts = [
        {"asset_id": "look-1", "strength": 0.75},
        {"asset_id": "look-2"},
    ]
    grade = _v4(
        basic=_basic(exposure_ev=0.5), wheels=wheels, hsl=hsl, luts=luts,
    )
    before = copy.deepcopy(grade)
    canonical = gc.normalize_grade_v4(grade)
    assert grade == before
    assert isinstance(canonical, str)
    parsed = json.loads(canonical)
    assert list(parsed) == TOP_LEVEL_KEYS
    assert parsed["version"] == 4
    assert parsed["space"] == "rec709"
    assert parsed["exposure_domain"] == "display"
    assert "lut" not in parsed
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
        assert parsed["hsl"][band] == {
            "hue": 12.5 if band == "red" else 0.0,
            "lightness": 0.0,
            "saturation": 0.0,
        }
    assert parsed["luts"] == [
        {"asset_id": "look-1", "strength": 0.75},
        {"asset_id": "look-2", "strength": 1.0},
    ]
    assert [entry["asset_id"] for entry in parsed["luts"]] == ["look-1", "look-2"]
    assert canonical == json.dumps(
        parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert gc.normalize_grade_v4(canonical) == canonical
    assert gc.normalize_grade_v4(parsed) == canonical


def test_v4_golden_bytes_and_sha256():
    wheels = _wheels()
    wheels["lift"]["r"] = 0.125
    hsl = _hsl()
    hsl["red"]["hue"] = 12.5
    grade = _v4(
        basic=_basic(exposure_ev=0.5),
        wheels=wheels,
        hsl=hsl,
        luts=[
            {"asset_id": "look-1", "strength": 0.75},
            {"asset_id": "look-2"},
        ],
    )
    canonical = gc.normalize_grade_v4(grade)
    assert canonical == V4_GOLDEN
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == V4_GOLDEN_SHA256
    assert gc.normalize_grade_v4(V4_GOLDEN) == V4_GOLDEN


def test_v4_rounds_all_numeric_fields_and_strength_to_six_places():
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
    grade = _v4(
        basic=_basic(
            exposure_ev=1.2345678, contrast=1.2345678,
            temperature_shift=-99.9999999,
        ),
        wheels=wheels,
        curves=curves,
        hsl=hsl,
        luts=[
            {"asset_id": "look-1", "strength": 0.1234567},
            {"asset_id": "look-2", "strength": 0.9999999},
            {"asset_id": "look-3", "strength": 0},
        ],
    )
    parsed = json.loads(gc.normalize_grade_v4(grade))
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
    assert parsed["luts"] == [
        {"asset_id": "look-1", "strength": 0.123457},
        {"asset_id": "look-2", "strength": 1.0},
    ]


def test_v4_optional_space_domain_defaults_and_required_luts():
    grade = _v4(wheels=_non_neutral_wheels())
    grade.pop("space")
    grade.pop("exposure_domain")
    parsed = json.loads(gc.normalize_grade_v4(grade))
    assert parsed["version"] == 4
    assert parsed["space"] == "rec709"
    assert parsed["exposure_domain"] == "display"
    assert parsed["luts"] == []

    linear = json.loads(gc.normalize_grade_v4(
        _v4(exposure_domain="linear", wheels=_non_neutral_wheels())))
    assert linear["exposure_domain"] == "linear"

    missing_luts = _v4(wheels=_non_neutral_wheels())
    missing_luts.pop("luts")
    _assert_invalid(missing_luts, code=gc.CODE_INVALID_GRADE_CHAIN_LUTS)


def test_v4_lut_chain_length_zero_to_four_and_order():
    for count in range(5):
        luts = [{"asset_id": f"look-{index}"} for index in range(count)]
        canonical = gc.normalize_grade_v4(
            _v4(wheels=_non_neutral_wheels(), luts=luts))
        parsed = json.loads(canonical)
        assert parsed["luts"] == [
            {"asset_id": f"look-{index}", "strength": 1.0}
            for index in range(count)
        ]


def test_v4_lut_chain_rejects_more_than_four_entries():
    luts = [{"asset_id": f"look-{index}"} for index in range(5)]
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(), luts=luts),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUTS,
    )
    zeros = [{"asset_id": "look", "strength": 0} for _ in range(5)]
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(), luts=zeros),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUTS,
    )
    many = [{"asset_id": "look"} for _ in range(100)]
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(), luts=many),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUTS,
    )


def test_v4_repeated_asset_ids_are_allowed_and_ordered():
    luts = [
        {"asset_id": "look-a", "strength": 0.25},
        {"asset_id": "look-b", "strength": 0.5},
        {"asset_id": "look-a", "strength": 0.75},
        {"asset_id": "look-a"},
    ]
    canonical = gc.normalize_grade_v4(
        _v4(wheels=_non_neutral_wheels(), luts=luts))
    assert json.loads(canonical)["luts"] == [
        {"asset_id": "look-a", "strength": 0.25},
        {"asset_id": "look-b", "strength": 0.5},
        {"asset_id": "look-a", "strength": 0.75},
        {"asset_id": "look-a", "strength": 1.0},
    ]
    assert gc.chain_asset_ids(canonical) == [
        "look-a", "look-b", "look-a", "look-a",
    ]


def test_v4_strength_zero_entries_are_dropped_after_validation():
    luts = [
        {"asset_id": "drop-int", "strength": 0},
        {"asset_id": "keep", "strength": 0.5},
        {"asset_id": "drop-float", "strength": 0.0},
        {"asset_id": "drop-rounds-to-zero", "strength": 0.0000004},
    ]
    canonical = gc.normalize_grade_v4(
        _v4(wheels=_non_neutral_wheels(), luts=luts))
    assert json.loads(canonical)["luts"] == [
        {"asset_id": "keep", "strength": 0.5},
    ]
    assert gc.chain_asset_ids(canonical) == ["keep"]

    tiny = [{"asset_id": "tiny", "strength": 0.0000006}]
    parsed = json.loads(gc.normalize_grade_v4(
        _v4(wheels=_non_neutral_wheels(), luts=tiny)))
    assert parsed["luts"] == [{"asset_id": "tiny", "strength": 0.000001}]

    all_zero = _v4(
        wheels=_non_neutral_wheels(),
        luts=[{"asset_id": "a", "strength": 0}, {"asset_id": "b", "strength": 0.0}],
    )
    parsed = json.loads(gc.normalize_grade_v4(all_zero))
    assert parsed["version"] == 4
    assert parsed["luts"] == []

    bad_zero = [{"asset_id": "-bad", "strength": 0}]
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(), luts=bad_zero),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUT,
    )


def test_v4_neutral_collapse_returns_none():
    assert gc.normalize_grade_v4(_v4()) is None
    assert gc.normalize_grade_v4(
        _v4(space="rec709", exposure_domain="display", luts=[])) is None
    for key in ("space", "exposure_domain"):
        grade = _v4()
        grade.pop(key)
        assert gc.normalize_grade_v4(grade) is None
    assert gc.normalize_grade_v4(
        _v4(luts=[{"asset_id": "a", "strength": 0}])) is None
    assert gc.normalize_grade_v4(
        _v4(luts=[
            {"asset_id": "a", "strength": 0.0},
            {"asset_id": "b", "strength": 0.0000004},
        ])) is None
    assert gc.normalize_grade_v4(_v4(exposure_domain="linear")) is None


def test_v4_neutral_tolerance_after_rounding():
    curves = _curves()
    curves["master"] = [[0.0, 0.0], [0.5, 0.5 + 5e-10], [1.0, 1.0]]
    assert gc.normalize_grade_v4(_v4(curves=curves)) is None
    curves = _curves()
    curves["master"] = [[0.0, 0.0], [0.5, 0.5 + 0.000001], [1.0, 1.0]]
    assert gc.normalize_grade_v4(_v4(curves=curves)) is not None

    hsl = _hsl()
    hsl["red"]["hue"] = 4e-7
    assert gc.normalize_grade_v4(_v4(hsl=hsl)) is None
    hsl = _hsl()
    hsl["red"]["hue"] = 6e-7
    assert gc.normalize_grade_v4(_v4(hsl=hsl)) is not None

    wheels = _wheels()
    wheels["lift"]["r"] = 4e-7
    assert gc.normalize_grade_v4(_v4(wheels=wheels)) is None
    wheels = _wheels()
    wheels["lift"]["r"] = 6e-7
    assert gc.normalize_grade_v4(_v4(wheels=wheels)) is not None

    assert gc.normalize_grade_v4(_v4(basic=_basic(blacks=4e-7))) is None
    assert gc.normalize_grade_v4(_v4(basic=_basic(blacks=6e-7))) is not None


def test_v4_identity_curve_with_interior_points_counts_as_neutral():
    curves = _curves()
    curves["master"] = [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]]
    curves["red"] = [[0.0, 0.0], [0.25, 0.25], [0.75, 0.75], [1.0, 1.0]]
    assert gc.normalize_grade_v4(_v4(curves=curves)) is None
    assert gc.normalize_grade_v4(
        _v4(basic=_basic(exposure_ev=0.5), curves=curves)) is not None


def test_v4_effective_lut_with_neutral_base_emits_version4():
    canonical = gc.normalize_grade_v4(
        _v4(luts=[{"asset_id": "lut-look", "strength": 0.5}]))
    assert isinstance(canonical, str)
    parsed = json.loads(canonical)
    assert parsed["version"] == 4
    assert "lut" not in parsed
    assert parsed["luts"] == [{"asset_id": "lut-look", "strength": 0.5}]
    assert parsed["basic"] == BASIC_DEFAULTS
    assert parsed["wheels"] == WHEEL_DEFAULTS
    assert parsed["curves"] == _curves()
    assert parsed["hsl"] == _hsl()
    assert gc.chain_asset_ids(parsed) == ["lut-look"]


def test_v4_non_neutral_base_with_empty_luts_keeps_version4():
    grades = {
        "basic_ev": _v4(basic=_basic(exposure_ev=0.5)),
        "basic_vibrance": _v4(basic=_basic(vibrance=25.0)),
        "basic_rounds_non_zero": _v4(basic=_basic(blacks=6e-7)),
        "linear_exposure": _v4(
            exposure_domain="linear", basic=_basic(exposure_ev=0.25)),
    }
    for name, grade in grades.items():
        canonical = gc.normalize_grade_v4(grade)
        assert isinstance(canonical, str), name
        parsed = json.loads(canonical)
        assert parsed["version"] == 4, name
        assert parsed["space"] == "rec709", name
        assert parsed["luts"] == [], name
        assert set(parsed) == set(TOP_LEVEL_KEYS), name
        assert gc.normalize_grade_v4(canonical) == canonical, name


def _non_neutral_grades() -> dict[str, dict]:
    cases: dict[str, dict] = {}
    wheels = _wheels()
    wheels["lift"]["r"] = 0.1
    cases["lift"] = _v4(wheels=wheels)
    wheels = _wheels()
    wheels["gamma"]["m"] = 1.1
    cases["gamma"] = _v4(wheels=wheels)
    wheels = _wheels()
    wheels["gain"]["g"] = 1.1
    cases["gain"] = _v4(wheels=wheels)
    for name in CURVE_NAMES:
        curves = _curves()
        curves[name] = [[0.0, 0.0], [0.5, 0.6 if name == "master" else 0.4], [1.0, 1.0]]
        cases["curve_" + name] = _v4(curves=curves)
    hsl = _hsl()
    hsl["red"]["hue"] = 10.0
    cases["hsl_hue"] = _v4(hsl=hsl)
    hsl = _hsl()
    hsl["orange"]["saturation"] = 5.0
    cases["hsl_saturation"] = _v4(hsl=hsl)
    hsl = _hsl()
    hsl["magenta"]["lightness"] = -5.0
    cases["hsl_lightness"] = _v4(hsl=hsl)
    return cases


def test_any_non_neutral_v4_section_emits_complete_v4():
    for name, grade in _non_neutral_grades().items():
        canonical = gc.normalize_grade_v4(grade)
        assert isinstance(canonical, str), name
        parsed = json.loads(canonical)
        assert parsed["version"] == 4, name
        assert set(parsed) == set(TOP_LEVEL_KEYS), name
        assert len(parsed["basic"]) == 10, name
        assert set(parsed["wheels"]) == {"lift", "gamma", "gain"}, name
        assert set(parsed["curves"]) == set(CURVE_NAMES), name
        assert set(parsed["hsl"]) == set(HSL_BANDS), name
        assert parsed["luts"] == [], name


def test_non_neutral_v4_keeps_domain_basic_and_lut_chain():
    grade = _v4(
        exposure_domain="linear",
        basic=_basic(exposure_ev=0.5, vibrance=20.0),
        wheels=_non_neutral_wheels(),
        luts=[
            {"asset_id": "lut-look-a", "strength": 0.25},
            {"asset_id": "lut-look-b", "strength": 1.0},
        ],
    )
    parsed = json.loads(gc.normalize_grade_v4(grade))
    assert parsed["version"] == 4
    assert parsed["exposure_domain"] == "linear"
    assert parsed["basic"]["exposure_ev"] == 0.5
    assert parsed["basic"]["vibrance"] == 20.0
    assert parsed["luts"] == [
        {"asset_id": "lut-look-a", "strength": 0.25},
        {"asset_id": "lut-look-b", "strength": 1.0},
    ]


@pytest.mark.parametrize(
    "version", [True, False, 3, 5, 4.0, "4", 0, -1, None, [], {}])
def test_v4_rejects_non_integer_or_unknown_version(version):
    _assert_invalid(_v4(version=version))


def test_v4_rejects_missing_version():
    grade = _v4()
    grade.pop("version")
    _assert_invalid(grade)


@pytest.mark.parametrize(
    "space", ["p3", None, "", 0, True, "REC709", " rec709", "rec709 "])
def test_v4_rejects_invalid_space(space):
    _assert_invalid(_v4(space=space))


@pytest.mark.parametrize(
    "domain", [None, "", "ACES", "srgb", 0, True, "Display", "linear "])
def test_v4_rejects_invalid_exposure_domain(domain):
    _assert_invalid(_v4(exposure_domain=domain, wheels=_non_neutral_wheels()))


@pytest.mark.parametrize("section", ["basic", "wheels", "curves", "hsl"])
def test_v4_requires_complete_base_sections(section):
    grade = _v4()
    grade.pop(section)
    _assert_invalid(grade)


def test_v4_rejects_unknown_top_level_keys():
    for extra in ({"extra": 1}, {"sharpen": {}}, {"lut": None}):
        grade = _v4(wheels=_non_neutral_wheels())
        grade.update(extra)
        _assert_invalid(grade)
    grade = _v4(wheels=_non_neutral_wheels())
    grade[1] = "x"
    _assert_invalid(grade)


@pytest.mark.parametrize(
    "bad", [
        None, [], [1], 4, 4.0, True, "not-json", "[]", "4", "null", "",
        "true", "{}", "NaN",
    ])
def test_v4_rejects_non_object_or_bad_json(bad):
    _assert_invalid(bad)


@pytest.mark.parametrize("key", list(BASIC_DEFAULTS))
def test_v4_basic_requires_all_keys(key):
    grade = _v4()
    grade["basic"].pop(key)
    _assert_invalid(grade)


def test_v4_basic_rejects_unknown_and_non_object():
    grade = _v4()
    grade["basic"]["midtones"] = 10.0
    _assert_invalid(grade)
    grade = _v4()
    grade["basic"] = {1: 0.0}
    _assert_invalid(grade)
    for bad in (None, [], "basic", 0, True):
        _assert_invalid(_v4(basic=bad))


@pytest.mark.parametrize(
    "bad", [True, False, math.nan, math.inf, -math.inf, "0.5", None, [], {}])
def test_v4_basic_rejects_boolean_nonfinite_and_nonnumber(bad):
    for key in BASIC_DEFAULTS:
        grade = _v4()
        grade["basic"][key] = bad
        _assert_invalid(grade)


def test_v4_basic_rejects_overflowing_integer():
    grade = _v4()
    grade["basic"]["blacks"] = 10 ** 400
    _assert_invalid(grade)


def test_v4_basic_rejects_out_of_range():
    for key, (low, high) in BASIC_RANGES.items():
        for bad in (low - 0.000001, high + 0.000001):
            grade = _v4()
            grade["basic"][key] = bad
            _assert_invalid(grade)


def test_v4_basic_boundaries_are_accepted():
    for key, (low, high) in BASIC_RANGES.items():
        for value in (low, high):
            grade = _v4(basic=_basic(**{key: value}))
            parsed = json.loads(gc.normalize_grade_v4(grade))
            assert parsed["version"] == 4
            assert parsed["basic"][key] == round(value, 6)


@pytest.mark.parametrize("wheel", ["lift", "gamma", "gain"])
def test_v4_wheels_requires_all_wheels(wheel):
    grade = _v4()
    grade["wheels"].pop(wheel)
    _assert_invalid(grade)


def test_v4_wheels_rejects_unknown_malformed_and_missing_channels():
    grade = _v4()
    grade["wheels"]["offset"] = {}
    _assert_invalid(grade)
    for bad in (None, [], "wheels", 1):
        _assert_invalid(_v4(wheels=bad))
    for wheel in ("lift", "gamma", "gain"):
        for channel in WHEEL_CHANNELS:
            grade = _v4()
            grade["wheels"][wheel].pop(channel)
            _assert_invalid(grade)
        grade = _v4()
        grade["wheels"][wheel]["x"] = 0.0
        _assert_invalid(grade)
        grade = _v4()
        grade["wheels"][wheel] = []
        _assert_invalid(grade)


@pytest.mark.parametrize(
    "bad", [True, False, math.nan, math.inf, -math.inf, "0", None])
def test_v4_wheels_reject_boolean_nonfinite_and_nonnumber(bad):
    for wheel in ("lift", "gamma", "gain"):
        for channel in WHEEL_CHANNELS:
            grade = _v4()
            grade["wheels"][wheel][channel] = bad
            _assert_invalid(grade)


def test_v4_wheels_reject_out_of_range():
    for wheel, (low, high) in WHEEL_RANGES.items():
        for channel in WHEEL_CHANNELS:
            for bad in (low - 0.000001, high + 0.000001):
                grade = _v4()
                grade["wheels"][wheel][channel] = bad
                _assert_invalid(grade)


def test_v4_wheels_boundaries_are_accepted():
    for wheel, (low, high) in WHEEL_RANGES.items():
        for channel in WHEEL_CHANNELS:
            for value in (low, high):
                grade = _v4()
                grade["wheels"][wheel][channel] = value
                parsed = json.loads(gc.normalize_grade_v4(grade))
                assert parsed["wheels"][wheel][channel] == round(value, 6)


@pytest.mark.parametrize("name", CURVE_NAMES)
def test_v4_curves_require_all_curves(name):
    grade = _v4()
    grade["curves"].pop(name)
    _assert_invalid(grade)


def test_v4_curves_reject_unknown_and_malformed_container():
    grade = _v4()
    grade["curves"]["alpha"] = [[0.0, 0.0], [1.0, 1.0]]
    _assert_invalid(grade)
    for bad in (None, [], "curves", 1):
        _assert_invalid(_v4(curves=bad))


@pytest.mark.parametrize("name", CURVE_NAMES)
def test_v4_each_curve_rejects_invalid_points(name):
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
        [[0.0, 0.0], [0.0000001, 0.1], [0.0000002, 0.2], [1.0, 1.0]],
        [(0.0, 0.0), (1.0, 1.0)],  # tuples are not arrays
        [[-0.000001, 0.0], [1.0, 1.0]],
        [[0.0, 0.0], [1.0, 1.000001]],
    ]
    for points in cases:
        grade = _v4()
        grade["curves"][name] = points
        _assert_invalid(grade)


def test_v4_curves_point_count_bounds():
    grade = _v4(
        wheels=_non_neutral_wheels(),
        curves=_curves(),
    )
    grade["curves"]["master"] = [[i / 32, i / 32] for i in range(33)]
    _assert_invalid(grade)

    grade = _v4(wheels=_non_neutral_wheels())
    grade["curves"]["master"] = [[i / 31, i / 31] for i in range(32)]
    parsed = json.loads(gc.normalize_grade_v4(grade))
    assert len(parsed["curves"]["master"]) == 32

    grade = _v4(wheels=_non_neutral_wheels())
    grade["curves"]["master"] = [[0.0, 0.0], [1.0, 1.0]]
    parsed = json.loads(gc.normalize_grade_v4(grade))
    assert parsed["curves"]["master"] == [[0.0, 0.0], [1.0, 1.0]]


@pytest.mark.parametrize("point", [
    [0.0], [0.0, 0.0, 0.0], 0, "0,0", None, {"x": 0, "y": 0}, (0.0, 0.0),
])
def test_v4_curve_rejects_wrong_point_shape(point):
    grade = _v4()
    grade["curves"]["master"] = [[0.0, 0.0], point, [1.0, 1.0]]
    _assert_invalid(grade)


@pytest.mark.parametrize(
    "bad", [True, False, math.nan, math.inf, -math.inf, "0.5", None])
def test_v4_curves_reject_boolean_nonfinite_and_nonnumber(bad):
    for coordinate in (0, 1):
        point = [0.5, 0.5]
        point[coordinate] = bad
        grade = _v4()
        grade["curves"]["red"] = [[0.0, 0.0], point, [1.0, 1.0]]
        _assert_invalid(grade)


@pytest.mark.parametrize("point", [
    [-0.000001, 0.5], [1.000001, 0.5], [0.5, -0.000001], [0.5, 1.000001],
])
def test_v4_curves_reject_out_of_range_point(point):
    grade = _v4()
    grade["curves"]["green"] = [[0.0, 0.0], point, [1.0, 1.0]]
    _assert_invalid(grade)


def test_v4_curves_accept_equal_y_and_integer_coordinates():
    grade = _v4(wheels=_non_neutral_wheels())
    grade["curves"]["blue"] = [[0, 0], [0.5, 0.2], [0.7, 0.2], [1, 1]]
    parsed = json.loads(gc.normalize_grade_v4(grade))
    assert parsed["curves"]["blue"] == [
        [0.0, 0.0], [0.5, 0.2], [0.7, 0.2], [1.0, 1.0],
    ]


@pytest.mark.parametrize("band", HSL_BANDS)
def test_v4_hsl_requires_all_bands(band):
    grade = _v4()
    grade["hsl"].pop(band)
    _assert_invalid(grade)


def test_v4_hsl_rejects_unknown_and_malformed_fields():
    grade = _v4()
    grade["hsl"]["teal"] = {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
    _assert_invalid(grade)
    for bad in (None, [], "hsl", 1):
        _assert_invalid(_v4(hsl=bad))
    for band in HSL_BANDS:
        grade = _v4()
        grade["hsl"][band] = []
        _assert_invalid(grade)
        for field in HSL_RANGES:
            grade = _v4()
            grade["hsl"][band].pop(field)
            _assert_invalid(grade)
        grade = _v4()
        grade["hsl"][band]["vibrance"] = 0.0
        _assert_invalid(grade)


@pytest.mark.parametrize(
    "bad", [True, False, math.nan, math.inf, -math.inf, "0", None])
def test_v4_hsl_rejects_boolean_nonfinite_and_nonnumber(bad):
    for band in HSL_BANDS:
        for field in HSL_RANGES:
            grade = _v4()
            grade["hsl"][band][field] = bad
            _assert_invalid(grade)


def test_v4_hsl_rejects_out_of_range():
    for field, (low, high) in HSL_RANGES.items():
        for bad in (low - 0.000001, high + 0.000001):
            for band in HSL_BANDS:
                grade = _v4()
                grade["hsl"][band][field] = bad
                _assert_invalid(grade)


def test_v4_hsl_boundaries_are_accepted():
    for band in HSL_BANDS:
        for field, (low, high) in HSL_RANGES.items():
            for value in (low, high):
                grade = _v4()
                grade["hsl"][band][field] = value
                parsed = json.loads(gc.normalize_grade_v4(grade))
                assert parsed["hsl"][band][field] == round(value, 6)


@pytest.mark.parametrize(
    "luts", [None, {}, "luts", 1, True, (), {"asset_id": "a"}])
def test_v4_luts_rejects_non_list_container(luts):
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(), luts=luts),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUTS,
    )


def test_v4_luts_rejects_missing_container():
    grade = _v4(wheels=_non_neutral_wheels())
    grade.pop("luts")
    _assert_invalid(grade, code=gc.CODE_INVALID_GRADE_CHAIN_LUTS)


@pytest.mark.parametrize(
    "item", [None, [], "lut-a", 1, True, 0.5])
def test_v4_lut_entry_rejects_non_object(item):
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(), luts=[item]),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUT,
    )


def test_v4_lut_entry_rejects_unknown_and_missing_keys():
    bad_entries = [
        {},
        {"strength": 0.5},
        {"extra": 1},
        {"asset_id": "lut-a", "strength": 0.5, "extra": 1},
        {"asset_id": "lut-a", "lut": None},
        {1: "x", "asset_id": "lut-a"},
    ]
    for entry in bad_entries:
        _assert_invalid(
            _v4(wheels=_non_neutral_wheels(), luts=[entry]),
            code=gc.CODE_INVALID_GRADE_CHAIN_LUT,
        )


@pytest.mark.parametrize("asset_id", [
    "", "-bad", ".bad", "_bad", "bad id", "bad!id", "a/b", "a\\b", "a\n",
    "a" * 129, "中文", 123, None, True, False,
])
def test_v4_lut_entry_rejects_invalid_asset_id(asset_id):
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(),
            luts=[{"asset_id": asset_id, "strength": 1.0}]),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUT,
    )


@pytest.mark.parametrize("asset_id", ["a", "A0._-z", "a" + "b" * 127])
def test_v4_lut_entry_asset_id_boundaries_are_accepted(asset_id):
    grade = _v4(
        wheels=_non_neutral_wheels(),
        luts=[{"asset_id": asset_id, "strength": 0.5}],
    )
    parsed = json.loads(gc.normalize_grade_v4(grade))
    assert parsed["luts"] == [{"asset_id": asset_id, "strength": 0.5}]


@pytest.mark.parametrize("strength", [
    True, False, math.nan, math.inf, -math.inf, "0.5", None, [],
    -0.000001, 1.000001, 10 ** 400,
])
def test_v4_lut_entry_rejects_invalid_strength(strength):
    _assert_invalid(
        _v4(wheels=_non_neutral_wheels(),
            luts=[{"asset_id": "lut-a", "strength": strength}]),
        code=gc.CODE_INVALID_GRADE_CHAIN_LUT,
    )


def test_v4_lut_entry_strength_default_and_boundaries():
    grade = _v4(wheels=_non_neutral_wheels(), luts=[{"asset_id": "a"}])
    assert json.loads(gc.normalize_grade_v4(grade))["luts"] == [
        {"asset_id": "a", "strength": 1.0},
    ]
    for strength in (1, 1.0, 0.5, 0.000001):
        grade = _v4(
            wheels=_non_neutral_wheels(),
            luts=[{"asset_id": "lut-a", "strength": strength}],
        )
        assert json.loads(gc.normalize_grade_v4(grade))["luts"] == [
            {"asset_id": "lut-a", "strength": float(strength)},
        ]


def test_v4_rejects_non_standard_json_literals():
    for literal in ("NaN", "Infinity", "-Infinity"):
        grade = _v4(wheels=_non_neutral_wheels())
        grade["basic"]["blacks"] = float(literal)
        text = json.dumps(grade)
        assert literal in text
        _assert_invalid(text)

        grade = _v4(wheels=_non_neutral_wheels())
        grade["curves"]["master"] = [[0.0, 0.0], [1.0, float(literal)]]
        text = json.dumps(grade)
        assert literal in text
        _assert_invalid(text)

        grade = _v4(
            wheels=_non_neutral_wheels(),
            luts=[{"asset_id": "lut-a", "strength": float(literal)}],
        )
        text = json.dumps(grade)
        assert literal in text
        _assert_invalid(text, code=gc.CODE_INVALID_GRADE_CHAIN_LUT)


def test_v4_string_input_roundtrip_and_length_limit():
    grade = _v4(wheels=_non_neutral_wheels())
    base = json.dumps(grade)
    canonical = gc.normalize_grade_v4(base)
    assert json.loads(canonical)["version"] == 4
    assert gc.normalize_grade_v4(canonical) == canonical

    padded = base + " " * (64000 - len(base))
    assert len(padded) == 64000
    assert json.loads(gc.normalize_grade_v4(padded))["version"] == 4

    too_long = base + " " * (64001 - len(base))
    assert len(too_long) == 64001
    _assert_invalid(too_long, code=gc.CODE_FIELD_TOO_LARGE)

    invalid_too_long = "not-json" + " " * (64001 - len("not-json"))
    assert len(invalid_too_long) == 64001
    _assert_invalid(invalid_too_long, code=gc.CODE_FIELD_TOO_LARGE)

    _assert_invalid("not-json")
    _assert_invalid('{"version":4,' + " " * (64000 - len('{"version":4,')) + "}",
                    code=gc.CODE_FIELD_TOO_LARGE)


def test_chain_asset_ids_dict_canonical_order_and_neutral():
    grade = _v4(
        wheels=_non_neutral_wheels(),
        luts=[
            {"asset_id": "look-a", "strength": 0.25},
            {"asset_id": "look-zero", "strength": 0},
            {"asset_id": "look-b"},
            {"asset_id": "look-a", "strength": 0.5},
        ],
    )
    canonical = gc.normalize_grade_v4(grade)
    assert gc.chain_asset_ids(grade) == ["look-a", "look-b", "look-a"]
    assert gc.chain_asset_ids(canonical) == ["look-a", "look-b", "look-a"]

    first = gc.chain_asset_ids(grade)
    first.append("mutated")
    assert gc.chain_asset_ids(grade) == ["look-a", "look-b", "look-a"]

    assert gc.chain_asset_ids(_v4()) == []
    assert gc.chain_asset_ids(
        _v4(luts=[{"asset_id": "a", "strength": 0}])) == []
    assert gc.chain_asset_ids(
        _v4(luts=[{"asset_id": "a", "strength": 0.5}])) == ["a"]


def test_chain_asset_ids_fail_closed():
    v3_doc = {
        "version": 3, "space": "rec709", "exposure_domain": "display",
        "basic": _basic(), "wheels": _wheels(), "curves": _curves(), "hsl": _hsl(),
        "lut": {"asset_id": "look-1", "strength": 1.0},
    }
    _assert_ids_invalid(v3_doc)
    _assert_ids_invalid("not-json")
    _assert_ids_invalid(None)
    _assert_ids_invalid([])
    _assert_ids_invalid(_v4(wheels=_non_neutral_wheels(), luts=[
        {"asset_id": f"look-{index}"} for index in range(5)
    ]), code=gc.CODE_INVALID_GRADE_CHAIN_LUTS)
    _assert_ids_invalid(_v4(wheels=_non_neutral_wheels(), luts=[
        {"asset_id": "look-1", "strength": 2},
    ]), code=gc.CODE_INVALID_GRADE_CHAIN_LUT)
    missing = _v4(wheels=_non_neutral_wheels())
    missing.pop("luts")
    _assert_ids_invalid(missing, code=gc.CODE_INVALID_GRADE_CHAIN_LUTS)
    _assert_ids_invalid(
        "not-json" + " " * (64001 - len("not-json")),
        code=gc.CODE_FIELD_TOO_LARGE,
    )


def test_normalize_grade_chain_alias_matches_v4():
    grade = _v4(wheels=_non_neutral_wheels(), luts=[{"asset_id": "look-1"}])
    assert gc.normalize_grade_chain(grade) == gc.normalize_grade_v4(grade)
    assert gc.normalize_grade_chain(_v4()) is None
    with pytest.raises(gc.GradeChainError) as raised:
        gc.normalize_grade_chain(_v4(version=3))
    assert raised.value.code == gc.CODE_INVALID_GRADE_CHAIN


def test_module_is_pure_stdlib_and_never_imports_film_document():
    module_path = Path(gc.__file__)
    assert module_path.name == "film_grade_chain.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "json", "math", "re", "typing"}
    assert "video_director" not in imported
