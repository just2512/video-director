"""Grade v4 LUT-chain contract — pure, self-contained validation module.

Grade v4 extends the Grade v3 schema with an ordered LUT chain so that one
clip can stack up to ``MAX_CHAIN_LUTS`` LUTs.  This module freezes the
canonical wire format exactly once for reuse by ``film_document`` payload
normalization, asset closure, ``film-runtime.js`` parity and Studio UI
compatibility.  It imports only the Python standard library and must never
import ``video_director.film_document`` (that would create a cycle when
``film_document`` dispatches version 4 here).

Public API
----------
- ``GRADE_CHAIN_VERSION``: ``4``.
- ``MAX_CHAIN_LUTS``: ``4`` maximum explicit entries in ``luts`` (the limit is
  applied before strength-zero entries are dropped).
- ``MAX_GRADE_CHAIN_LENGTH``: ``64000`` characters for raw JSON string input
  (mirrors the Grade v3 limit; the bounded canonical v4 output is always far
  below this length).
- ``GradeChainError(ValueError)``: fail-closed validation error exposing
  ``.code`` (one of the stable codes below), ``.message`` and ``str(exc)``.
- ``normalize_grade_v4(value) -> str | None``: validate a Grade v4 mapping or
  JSON string and return canonical JSON, or ``None`` for the neutral grade.
- ``normalize_grade_chain(value)``: alias of ``normalize_grade_v4``.
- ``chain_asset_ids(value) -> list[str]``: ordered effective LUT asset ids
  (effective = normalized strength > 0) for closure and payload use; returns
  ``[]`` for the neutral grade; raises ``GradeChainError`` on invalid input.

Schema constants are public (``TOP_LEVEL_KEYS``, ``BASE_SECTIONS``,
``BASIC_DEFAULTS``, ``BASIC_RANGES``, ``EXPOSURE_DOMAINS``, ``WHEEL_DEFAULTS``,
``WHEEL_RANGES``, ``WHEEL_CHANNELS``, ``CURVE_NAMES``, ``CURVE_MIN_POINTS``,
``CURVE_MAX_POINTS``, ``HSL_BANDS``, ``HSL_RANGES``, ``ASSET_ID_PATTERN``,
``LUT_ENTRY_KEYS``) so downstream parity code does not re-declare ranges.

Stable error codes (``GradeChainError.code``)
---------------------------------------------
- ``INVALID_GRADE_CHAIN``: input is not a JSON object; malformed JSON; missing
  or non-integer / non-4 ``version``; unknown top-level fields; invalid
  ``space`` or ``exposure_domain``; missing required top-level sections
  (``basic``, ``wheels``, ``curves``, ``hsl``); or any schema / type / range
  error inside those four base sections.  The legacy singular ``lut`` key is
  an unknown field for v4.
- ``INVALID_GRADE_CHAIN_LUTS``: ``luts`` is missing, is not a list, or holds
  more than ``MAX_CHAIN_LUTS`` entries.
- ``INVALID_GRADE_CHAIN_LUT``: a ``luts`` entry is not an object, has unknown
  or missing keys, has an invalid ``asset_id``, or has an invalid ``strength``.
- ``FIELD_TOO_LARGE``: a raw JSON string input exceeds
  ``MAX_GRADE_CHAIN_LENGTH`` characters.

Contract
--------
Top-level object: exact allowed keys ``version``, ``space``,
``exposure_domain``, ``basic``, ``wheels``, ``curves``, ``hsl``, ``luts``.
``version`` must be the integer ``4`` (``True``/``False``/``4.0``/``"4"`` are
rejected).  ``space`` is optional and only ``"rec709"``; ``exposure_domain``
is optional, defaults to ``"display"``, and accepts ``"display"`` or
``"linear"``.  ``basic``, ``wheels``, ``curves``, ``hsl`` and ``luts`` are
required (missing sections fail closed).

Base sections mirror the Grade v3 contract exactly and every numeric value is
rounded to 6 decimal places:

- ``basic``: complete object with the exact ten keys ``exposure_ev`` (0.0,
  [-5, 5]), ``contrast`` (1.0, [0, 4]), ``temperature_shift`` (0.0, [-100,
  100]), ``tint_shift`` (0.0, [-100, 100]), ``saturation`` (1.0, [0, 4]),
  ``vibrance`` (0.0, [-100, 100]), ``highlights`` (0.0, [-100, 100]),
  ``shadows`` (0.0, [-100, 100]), ``whites`` (0.0, [-100, 100]), ``blacks``
  (0.0, [-100, 100]).
- ``wheels``: exact keys ``lift`` (channels r/g/b/m, default 0.0, [-1, 1]),
  ``gamma`` (default 1.0, [0.01, 4]), ``gain`` (default 1.0, [0, 4]).
- ``curves``: exact keys ``master``, ``red``, ``green``, ``blue``; each is an
  array of 2..32 ``[x, y]`` pairs (lists only), finite in [0, 1], x strictly
  increasing, y non-decreasing, first x 0 and last x 1, re-checked after
  rounding to 6 decimal places.
- ``hsl``: exact bands ``red``, ``orange``, ``yellow``, ``green``, ``cyan``,
  ``blue``, ``purple``, ``magenta``; each exact fields ``hue`` ([-180, 180]),
  ``saturation`` ([-100, 100]), ``lightness`` ([-100, 100]), defaults 0.0.
- ``luts``: array of 0..4 objects; each object has exact allowed keys
  ``asset_id`` (required, non-empty string matching
  ``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$``) and optional ``strength`` (number in
  [0, 1], default 1.0, rounded to 6 decimals).  Repeated ``asset_id`` entries
  are allowed and order is preserved.  Entries whose rounded strength is
  ``0.0`` are validated and then dropped from the canonical chain because they
  are pixel no-ops (a 5-LUT input is rejected even if some strengths are 0).
  Booleans, NaN, Infinity and non-numeric values are rejected everywhere.

Canonical output uses ``json.dumps(..., ensure_ascii=False, sort_keys=True,
separators=(",", ":"))`` and always carries ``version: 4``, ``space:
"rec709"``, ``exposure_domain`` (explicit default ``"display"``), the complete
normalized ``basic``/``wheels``/``curves``/``hsl`` sections, and the effective
``luts`` array (possibly empty).

Neutral collapse: mirrors v3's neutral detection on the base sections — all
ten ``basic`` values at defaults (1e-9 tolerance after rounding), wheels at
defaults, all four curves on the identity line (``|x - y| <= 1e-9`` for every
point), all HSL values zero, and no engaged linear exposure
(``exposure_domain == "linear"`` with ``|exposure_ev| > 1e-9``).  If the base
sections are neutral and the effective ``luts`` list is empty, the grade is
neutral and ``normalize_grade_v4`` returns ``None`` (the attribute is removed).
Otherwise the result is canonical version-4 JSON: unlike v3's lazy v2/v1
downgrade, v4 never rewrites to v1/v2/v3, so a non-neutral base or any
effective LUT always keeps explicit ``version: 4``.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

GRADE_CHAIN_VERSION = 4
MAX_CHAIN_LUTS = 4
MAX_GRADE_CHAIN_LENGTH = 64000

CODE_INVALID_GRADE_CHAIN = "INVALID_GRADE_CHAIN"
CODE_INVALID_GRADE_CHAIN_LUTS = "INVALID_GRADE_CHAIN_LUTS"
CODE_INVALID_GRADE_CHAIN_LUT = "INVALID_GRADE_CHAIN_LUT"
CODE_FIELD_TOO_LARGE = "FIELD_TOO_LARGE"

EXPOSURE_DOMAINS = ("display", "linear")

BASIC_DEFAULTS = {
    "exposure_ev": 0.0,
    "contrast": 1.0,
    "temperature_shift": 0.0,
    "tint_shift": 0.0,
    "saturation": 1.0,
    "vibrance": 0.0,
    "highlights": 0.0,
    "shadows": 0.0,
    "whites": 0.0,
    "blacks": 0.0,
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
CURVE_MIN_POINTS = 2
CURVE_MAX_POINTS = 32

HSL_BANDS = (
    "red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta",
)
HSL_RANGES = {
    "hue": (-180.0, 180.0),
    "saturation": (-100.0, 100.0),
    "lightness": (-100.0, 100.0),
}

ASSET_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TOP_LEVEL_KEYS = (
    "version", "space", "exposure_domain", "basic", "wheels", "curves", "hsl",
    "luts",
)
BASE_SECTIONS = ("basic", "wheels", "curves", "hsl")
LUT_ENTRY_KEYS = ("asset_id", "strength")


class GradeChainError(ValueError):
    """Fail-closed Grade v4 LUT-chain validation error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _require_object(value: Any, label: str, keys: Any, code: str) -> dict:
    if not isinstance(value, dict):
        raise GradeChainError(code, f"{label} 必须是对象")
    allowed = set(keys)
    unknown = sorted(set(value) - allowed, key=str)
    if unknown:
        raise GradeChainError(
            code,
            f"{label} 包含未知字段：" + ", ".join(str(item) for item in unknown[:12]),
        )
    missing = sorted(allowed - set(value), key=str)
    if missing:
        raise GradeChainError(
            code,
            f"{label} 缺少字段：" + ", ".join(str(item) for item in missing[:12]),
        )
    return value


def _number(value: Any, label: str, low: float, high: float, code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GradeChainError(code, f"{label} 必须是有限数字")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise GradeChainError(code, f"{label} 必须是有限数字") from None
    if not math.isfinite(number):
        raise GradeChainError(code, f"{label} 必须是有限数字")
    if number < low or number > high:
        raise GradeChainError(code, f"{label} 必须在 [{low}, {high}] 范围内")
    return number


def _normalize_basic(value: Any) -> dict[str, float]:
    basic = _require_object(
        value, "data-film-grade.basic", BASIC_DEFAULTS, CODE_INVALID_GRADE_CHAIN,
    )
    result: dict[str, float] = {}
    for key in BASIC_DEFAULTS:
        low, high = BASIC_RANGES[key]
        number = _number(
            basic[key], "data-film-grade.basic." + key, low, high,
            CODE_INVALID_GRADE_CHAIN,
        )
        result[key] = round(number, 6)
    return result


def _normalize_wheels(value: Any) -> dict[str, dict[str, float]]:
    wheels = _require_object(
        value, "data-film-grade.wheels", WHEEL_DEFAULTS, CODE_INVALID_GRADE_CHAIN,
    )
    result: dict[str, dict[str, float]] = {}
    for name in WHEEL_DEFAULTS:
        label = "data-film-grade.wheels." + name
        wheel = _require_object(
            wheels[name], label, WHEEL_CHANNELS, CODE_INVALID_GRADE_CHAIN,
        )
        low, high = WHEEL_RANGES[name]
        result[name] = {
            channel: round(_number(
                wheel[channel], f"{label}.{channel}", low, high,
                CODE_INVALID_GRADE_CHAIN,
            ), 6)
            for channel in WHEEL_CHANNELS
        }
    return result


def _normalize_curve(value: Any, label: str) -> list[list[float]]:
    code = CODE_INVALID_GRADE_CHAIN
    if not isinstance(value, list):
        raise GradeChainError(code, f"{label} 必须是数组")
    if not (CURVE_MIN_POINTS <= len(value) <= CURVE_MAX_POINTS):
        raise GradeChainError(code, f"{label} 必须包含 2 到 32 个点")
    points: list[tuple[float, float]] = []
    for index, point in enumerate(value):
        point_label = f"{label}[{index}]"
        if not isinstance(point, list) or len(point) != 2:
            raise GradeChainError(code, f"{point_label} 必须是两个数字的数组")
        x = _number(point[0], point_label + ".x", 0.0, 1.0, code)
        y = _number(point[1], point_label + ".y", 0.0, 1.0, code)
        if index > 0:
            prev_x, prev_y = points[-1]
            if x <= prev_x:
                raise GradeChainError(code, f"{point_label}.x 必须严格递增")
            if y < prev_y:
                raise GradeChainError(code, f"{point_label}.y 不能递减")
        points.append((x, y))
    if points[0][0] != 0.0 or points[-1][0] != 1.0:
        raise GradeChainError(code, f"{label} 首尾 x 必须分别为 0 和 1")
    rounded = [[round(x, 6), round(y, 6)] for x, y in points]
    for index in range(1, len(rounded)):
        if rounded[index][0] <= rounded[index - 1][0]:
            raise GradeChainError(code, f"{label} 四舍五入后 x 必须严格递增")
        if rounded[index][1] < rounded[index - 1][1]:
            raise GradeChainError(code, f"{label} 四舍五入后 y 不能递减")
    if rounded[0][0] != 0.0 or rounded[-1][0] != 1.0:
        raise GradeChainError(code, f"{label} 首尾 x 必须分别为 0 和 1")
    return rounded


def _normalize_curves(value: Any) -> dict[str, list[list[float]]]:
    curves = _require_object(
        value, "data-film-grade.curves", CURVE_NAMES, CODE_INVALID_GRADE_CHAIN,
    )
    return {
        name: _normalize_curve(curves[name], "data-film-grade.curves." + name)
        for name in CURVE_NAMES
    }


def _normalize_hsl(value: Any) -> dict[str, dict[str, float]]:
    hsl = _require_object(
        value, "data-film-grade.hsl", HSL_BANDS, CODE_INVALID_GRADE_CHAIN,
    )
    result: dict[str, dict[str, float]] = {}
    for band in HSL_BANDS:
        label = "data-film-grade.hsl." + band
        band_value = _require_object(
            hsl[band], label, HSL_RANGES, CODE_INVALID_GRADE_CHAIN,
        )
        result[band] = {
            field: round(_number(
                band_value[field], f"{label}.{field}", low, high,
                CODE_INVALID_GRADE_CHAIN,
            ), 6)
            for field, (low, high) in HSL_RANGES.items()
        }
    return result


def _normalize_luts(value: Any) -> list[dict]:
    if not isinstance(value, list):
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN_LUTS, "data-film-grade.luts 必须是数组",
        )
    if len(value) > MAX_CHAIN_LUTS:
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN_LUTS,
            f"data-film-grade.luts 最多允许 {MAX_CHAIN_LUTS} 个 LUT",
        )
    code = CODE_INVALID_GRADE_CHAIN_LUT
    result: list[dict] = []
    for index, item in enumerate(value):
        label = f"data-film-grade.luts[{index}]"
        if not isinstance(item, dict):
            raise GradeChainError(code, f"{label} 必须是对象")
        unknown = sorted(set(item) - set(LUT_ENTRY_KEYS), key=str)
        if unknown:
            raise GradeChainError(
                code,
                f"{label} 包含未知字段："
                + ", ".join(str(extra) for extra in unknown[:12]),
            )
        if "asset_id" not in item:
            raise GradeChainError(code, f"{label} 缺少字段：asset_id")
        asset_id = item["asset_id"]
        if not isinstance(asset_id, str) or not ASSET_ID_PATTERN.fullmatch(asset_id):
            raise GradeChainError(code, f"{label}.asset_id 无效")
        strength = round(_number(
            item.get("strength", 1.0), label + ".strength", 0.0, 1.0, code,
        ), 6)
        if strength == 0.0:
            # Validated label with zero strength is a pixel no-op; drop it so
            # the canonical chain and closure ids only carry effective LUTs.
            continue
        result.append({"asset_id": asset_id, "strength": strength})
    return result


def _base_sections_neutral(
    basic: dict[str, float],
    wheels: dict[str, dict[str, float]],
    curves: dict[str, list[list[float]]],
    hsl: dict[str, dict[str, float]],
    domain: str,
) -> bool:
    for name, defaults in WHEEL_DEFAULTS.items():
        if any(
            abs(wheels[name][channel] - defaults[channel]) > 1e-9
            for channel in WHEEL_CHANNELS
        ):
            return False
    if not all(
        abs(point[0] - point[1]) <= 1e-9
        for name in CURVE_NAMES
        for point in curves[name]
    ):
        return False
    if not all(
        abs(hsl[band][field]) <= 1e-9
        for band in HSL_BANDS
        for field in HSL_RANGES
    ):
        return False
    if any(
        abs(basic[key] - default) > 1e-9
        for key, default in BASIC_DEFAULTS.items()
    ):
        return False
    return not (domain == "linear" and abs(basic["exposure_ev"]) > 1e-9)


def _coerce_object(value: Any) -> dict:
    if isinstance(value, str):
        if len(value) > MAX_GRADE_CHAIN_LENGTH:
            raise GradeChainError(CODE_FIELD_TOO_LARGE, "data-film-grade 太长")
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise GradeChainError(
                CODE_INVALID_GRADE_CHAIN, f"data-film-grade 不是合法 JSON：{exc}",
            ) from exc
    if not isinstance(value, dict):
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN, "data-film-grade 必须是 JSON 对象",
        )
    return value


def _normalize_v4_object(value: Any) -> dict | None:
    raw = _coerce_object(value)
    version = raw.get("version")
    if type(version) is not int or version != GRADE_CHAIN_VERSION:
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN,
            f"data-film-grade.version 必须是 {GRADE_CHAIN_VERSION}",
        )
    unknown = sorted(set(raw) - set(TOP_LEVEL_KEYS), key=str)
    if unknown:
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN,
            "data-film-grade 包含未知字段："
            + ", ".join(str(item) for item in unknown[:12]),
        )
    if "space" in raw:
        space = raw["space"]
        if type(space) is not str or space != "rec709":
            raise GradeChainError(
                CODE_INVALID_GRADE_CHAIN, "data-film-grade.space 只支持 rec709",
            )
    domain = raw.get("exposure_domain", "display")
    if type(domain) is not str or domain not in EXPOSURE_DOMAINS:
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN,
            "data-film-grade.exposure_domain 只支持 display 或 linear",
        )
    for section in BASE_SECTIONS:
        if section not in raw:
            raise GradeChainError(
                CODE_INVALID_GRADE_CHAIN, f"data-film-grade 缺少字段：{section}",
            )
    basic = _normalize_basic(raw["basic"])
    wheels = _normalize_wheels(raw["wheels"])
    curves = _normalize_curves(raw["curves"])
    hsl = _normalize_hsl(raw["hsl"])
    if "luts" not in raw:
        raise GradeChainError(
            CODE_INVALID_GRADE_CHAIN_LUTS, "data-film-grade 缺少字段：luts",
        )
    luts = _normalize_luts(raw["luts"])
    if not luts and _base_sections_neutral(basic, wheels, curves, hsl, domain):
        return None
    return {
        "version": GRADE_CHAIN_VERSION,
        "space": "rec709",
        "exposure_domain": domain,
        "basic": basic,
        "wheels": wheels,
        "curves": curves,
        "hsl": hsl,
        "luts": luts,
    }


def normalize_grade_v4(value: Any) -> str | None:
    """Validate a Grade v4 mapping/JSON string and return canonical JSON.

    Returns ``None`` only when the base sections are neutral and the effective
    LUT chain is empty.  Any invalid input raises ``GradeChainError``.
    """
    normalized = _normalize_v4_object(value)
    if normalized is None:
        return None
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


normalize_grade_chain = normalize_grade_v4


def chain_asset_ids(value: Any) -> list[str]:
    """Return ordered effective LUT asset ids for a valid Grade v4 value.

    Accepts a mapping or JSON string.  A neutral grade yields ``[]``.  Invalid
    input raises ``GradeChainError``; strength-zero entries are never included.
    """
    normalized = _normalize_v4_object(value)
    if normalized is None:
        return []
    return [entry["asset_id"] for entry in normalized["luts"]]


__all__ = [
    "ASSET_ID_PATTERN",
    "BASE_SECTIONS",
    "BASIC_DEFAULTS",
    "BASIC_RANGES",
    "CODE_FIELD_TOO_LARGE",
    "CODE_INVALID_GRADE_CHAIN",
    "CODE_INVALID_GRADE_CHAIN_LUT",
    "CODE_INVALID_GRADE_CHAIN_LUTS",
    "CURVE_MAX_POINTS",
    "CURVE_MIN_POINTS",
    "CURVE_NAMES",
    "EXPOSURE_DOMAINS",
    "GRADE_CHAIN_VERSION",
    "HSL_BANDS",
    "HSL_RANGES",
    "LUT_ENTRY_KEYS",
    "MAX_CHAIN_LUTS",
    "MAX_GRADE_CHAIN_LENGTH",
    "TOP_LEVEL_KEYS",
    "WHEEL_CHANNELS",
    "WHEEL_DEFAULTS",
    "WHEEL_RANGES",
    "GradeChainError",
    "chain_asset_ids",
    "normalize_grade_chain",
    "normalize_grade_v4",
]
