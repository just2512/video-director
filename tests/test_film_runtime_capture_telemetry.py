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
    "clipId", "readyState", "videoWidth", "videoHeight", "currentTime",
    "duration", "ended", "paused", "seeking", "networkState", "mediaError",
    "lastPresentedFrames", "lastPresentedMediaTime", "frame", "time",
    "performanceNowMs",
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


def test_confirmed_frame_guard_and_failure_remain_fail_closed():
    """Current main's RVFC metadata path keeps the drawable-frame guard fail-closed."""
    src = _source()
    assert "(!presentedFrameMetadata&&video.readyState<2)" in src
    assert "!Number.isFinite(frameWidth)||frameWidth<1" in src
    assert "!Number.isFinite(frameHeight)||frameHeight<1" in src
    assert "has no drawable dimensions after frame confirmation" in src


def test_telemetry_does_not_log_media_source():
    """遥测不得记录媒体源路径/URL（防止日志泄漏项目媒体路径）。"""
    src = _source()
    marker = src.index("var captureTelemetry={")
    block_end = src.index("MEDIA_FRAME_CAPTURE_TELEMETRY=", marker)
    block = src[marker:block_end]
    for forbidden in ("entry.clip.attrs.src", "clip.attrs.src", "currentSrc"):
        assert forbidden not in block, f"遥测块疑似包含媒体源路径字段：{forbidden}"


def test_bounded_string_fields_use_slice():
    """clipId 与 mediaError.message 必须有长度上限，且使用 slice 原位截断，
    而非对整段 JSON 做截断（后者会产生无效 JSON）。"""
    src = _source()
    assert 'clip.id||\'unknown\').slice(0,200)' in src, "clipId 未做长度上限"
    assert 'mediaError.message||\'\').slice(0,256)' in src, "mediaError.message 未做长度上限"
    # 不允许对 JSON.stringify 结果做截断（会制造无效 JSON）
    assert "JSON.stringify(captureTelemetry)).slice" not in src, "不得截断序列化后的 JSON"


def test_performance_timestamp_present():
    src = _source()
    assert "performanceNowMs:performance.now()" in src, "缺少 performance.now() 时间戳"


def test_serialized_payload_hard_cap():
    """整体序列化 payload 必须有硬上限，且超限时生成更小的合法 JSON，
    而不是截断原 JSON 字符串（后者会产生无效 JSON）。"""
    src = _source()
    assert "MAX_TELEMETRY_JSON_CHARS=2000" in src, "缺少 MAX_TELEMETRY_JSON_CHARS 常量"
    assert "serializedTelemetry.length>MAX_TELEMETRY_JSON_CHARS" in src, "缺少序列化长度检查"
    assert "telemetryTruncated:true" in src, "超限降级对象缺失 telemetryTruncated 标记"
    # 不允许对 JSON.stringify 结果做 .slice 截断
    assert "JSON.stringify(captureTelemetry)).slice" not in src
    assert "JSON.stringify(captureTelemetry).slice" not in src
