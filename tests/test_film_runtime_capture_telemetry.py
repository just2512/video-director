# -*- coding: utf-8 -*-
"""Issue #164 合同测试：视频帧捕获失败的诊断遥测字段。

只断言源码契约：
1. 遥测前缀 MEDIA_FRAME_CAPTURE_TELEMETRY= 存在；
2. 遥测包含全部要求的诊断字段；
3. 原 guard（readyState<2 || !videoWidth || !videoHeight）与 throw 文案未被改动。

这是诊断仪器的字段合同，不模拟浏览器解码，不代替真实 E2E 复现。
"""
from pathlib import Path

RUNTIME_JS = Path(__file__).resolve().parents[1] / "webui" / "static" / "js" / "film-runtime.js"

REQUIRED_FIELDS = [
    "readyState", "videoWidth", "videoHeight", "currentTime", "duration",
    "ended", "paused", "seeking", "networkState", "mediaError",
    "lastPresentedFrames", "lastPresentedMediaTime", "frame", "time",
]


def _source() -> str:
    return RUNTIME_JS.read_text(encoding="utf-8")


def test_telemetry_prefix_present():
    src = _source()
    assert "MEDIA_FRAME_CAPTURE_TELEMETRY=" in src, "遥测日志前缀缺失"


def test_telemetry_contains_all_required_fields():
    src = _source()
    # 遥测对象定义在 console.log 前缀之前：块取 captureTelemetry 对象到前缀之间
    marker = src.index("var captureTelemetry={")
    block_end = src.index("MEDIA_FRAME_CAPTURE_TELEMETRY=", marker)
    block = src[marker:block_end]
    for field in REQUIRED_FIELDS:
        # 字段以 JSON key 形式出现（field + 冒号）
        assert f"{field}:" in block, f"遥测缺失字段：{field}"


def test_guard_and_throw_unchanged():
    src = _source()
    assert "video.readyState<2||!video.videoWidth||!video.videoHeight" in src, (
        "原始 guard 被改动"
    )
    assert "在帧确认后没有可绘制的解码图像" in src, "原始 throw 文案被改动"


def test_telemetry_does_not_log_media_source():
    """遥测不得记录媒体源路径/URL（防止日志泄漏项目媒体路径）。"""
    src = _source()
    marker = src.index("var captureTelemetry={")
    block_end = src.index("MEDIA_FRAME_CAPTURE_TELEMETRY=", marker)
    block = src[marker:block_end]
    for forbidden in ("entry.clip.attrs.src", "clip.attrs.src", "currentSrc"):
        assert forbidden not in block, f"遥测块疑似包含媒体源路径字段：{forbidden}"