"""Strict .cube LUT parsing shared by the Grade import endpoint.

The parser accepts the interoperable subset used by Resolve/OpenFilm-style
files: one LUT_3D_SIZE or LUT_1D_SIZE header, optional DOMAIN_MIN/MAX, then
exactly size^3 (3D) or size (1D) RGB rows.  Unknown rows, duplicate size
headers, non-finite numbers, size mismatches and reversed or non-finite
DOMAIN bounds fail closed.  DOMAIN bounds the sampled input coordinates, not
the output rows, so LUT rows may legitimately leave the 0..1 range.
"""
from __future__ import annotations

import hashlib
import math

MAX_CUBE_BYTES = 8 * 1024 * 1024
MAX_3D_SIZE = 64
MAX_1D_SIZE = 4096


class LutError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _triple(parts: list[str], line_number: int, label: str) -> tuple[float, float, float]:
    if len(parts) != 3:
        raise LutError("LUT_INVALID_DOMAIN", f"第 {line_number} 行 {label} 必须是 3 个数字")
    try:
        values = tuple(float(item) for item in parts)
    except ValueError as exc:
        raise LutError("LUT_INVALID_DOMAIN", f"第 {line_number} 行 {label} 不是数字") from exc
    if not all(math.isfinite(value) for value in values):
        raise LutError("LUT_NON_FINITE", f"第 {line_number} 行 {label} 含非有限数字")
    return values  # type: ignore[return-value]


def parse_cube(text: str) -> dict:
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_CUBE_BYTES:
        raise LutError("LUT_TOO_LARGE", "LUT 文件超过 8 MiB")
    size_3d = None
    size_1d = None
    domain_min = (0.0, 0.0, 0.0)
    domain_max = (1.0, 1.0, 1.0)
    data: list[float] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        keyword = parts[0].upper()
        if keyword == "TITLE":
            continue
        if keyword == "LUT_3D_SIZE":
            if size_3d is not None or size_1d is not None or len(parts) != 2:
                raise LutError("LUT_INVALID_HEADER", f"第 {line_number} 行 LUT_3D_SIZE 无效或重复")
            try:
                size_3d = int(parts[1])
            except ValueError as exc:
                raise LutError("LUT_INVALID_HEADER", f"第 {line_number} 行 LUT_3D_SIZE 不是整数") from exc
            if not 2 <= size_3d <= MAX_3D_SIZE:
                raise LutError("LUT_INVALID_SIZE", f"3D LUT 尺寸必须在 2..{MAX_3D_SIZE}")
            continue
        if keyword == "LUT_1D_SIZE":
            if size_3d is not None or size_1d is not None or len(parts) != 2:
                raise LutError("LUT_INVALID_HEADER", f"第 {line_number} 行 LUT_1D_SIZE 无效或重复")
            try:
                size_1d = int(parts[1])
            except ValueError as exc:
                raise LutError("LUT_INVALID_HEADER", f"第 {line_number} 行 LUT_1D_SIZE 不是整数") from exc
            if not 2 <= size_1d <= MAX_1D_SIZE:
                raise LutError("LUT_INVALID_SIZE", f"1D LUT 尺寸必须在 2..{MAX_1D_SIZE}")
            continue
        if keyword == "DOMAIN_MIN":
            domain_min = _triple(parts[1:], line_number, "DOMAIN_MIN")
            continue
        if keyword == "DOMAIN_MAX":
            domain_max = _triple(parts[1:], line_number, "DOMAIN_MAX")
            continue
        if keyword.startswith("LUT_"):
            raise LutError("LUT_UNSUPPORTED", f"第 {line_number} 行不支持的头：{keyword}")
        if size_3d is None and size_1d is None:
            raise LutError("LUT_MISSING_SIZE", "缺少 LUT_3D_SIZE 或 LUT_1D_SIZE")
        try:
            values = tuple(float(item) for item in parts)
        except ValueError as exc:
            raise LutError("LUT_INVALID_ROW", f"第 {line_number} 行不是 RGB 数字") from exc
        if len(values) != 3:
            raise LutError("LUT_INVALID_ROW", f"第 {line_number} 行必须恰好 3 个数字")
        if not all(math.isfinite(value) for value in values):
            raise LutError("LUT_NON_FINITE", f"第 {line_number} 行含非有限数字")
        data.extend(values)
    if size_3d is None and size_1d is None:
        raise LutError("LUT_MISSING_SIZE", "缺少 LUT_3D_SIZE 或 LUT_1D_SIZE")
    for axis in range(3):
        if not domain_min[axis] < domain_max[axis]:
            raise LutError(
                "LUT_INVALID_DOMAIN",
                f"DOMAIN_MIN 通道 {axis + 1} 必须小于 DOMAIN_MAX",
            )
    kind = "3d" if size_3d is not None else "1d"
    size = size_3d if size_3d is not None else size_1d
    expected = (size ** 3) if kind == "3d" else size
    actual = len(data) // 3
    if actual != expected:
        raise LutError(
            "LUT_ROW_COUNT_MISMATCH",
            f"{kind} LUT 需要 {expected} 行，实际 {actual} 行",
        )
    return {
        "kind": kind,
        "size": int(size),
        "domain_min": list(domain_min),
        "domain_max": list(domain_max),
        "data": data,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "size_bytes": len(encoded),
        "row_count": actual,
    }
