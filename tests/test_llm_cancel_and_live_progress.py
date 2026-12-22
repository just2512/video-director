# -*- coding: utf-8 -*-
"""2026-10-26 用户裁决回归锁：LLM 停止即时生效 + 进度动态可见 + SDK 内重试关闭。

用户四问：
1. 「10s 后重试实测超 5 分钟」——openai SDK 默认 max_retries=2 且遵守网关
   Retry-After 头，外层每次尝试实际 ≈ 6-8 分钟。锁：SDK 内重试必须点掉。
2. 「停止为什么还要把当前步骤完成」——取消标志只在节点边界检测，正在执行的
   LLM 重试循环不响应。锁：generate 在尝试前 + 每秒等待间隙检测取消，抛
   GenerationCancelled → worker 收口 CANCELLED（非 FAILED）。
3. 「换供应商救不了正在跑的节点」——provider 实例构造时固化 base_url/model。
   锁：重试前 _refresh_runtime_config 刷新当前生效配置，变了就换新端点。
4. 「执行中只有三个字，不知道在干什么」——get_run 注入 RUNNING 节点的动作
   说明 + llm_retry 实时快照。锁：两者都进响应体。
"""
import base64
import sys
import threading
import types

import pytest

from video_director import llm_provider as lp
from video_director import workflow_run as wr


# ---------------------------------------------------------------------------
# 1. SDK 内部重试点掉
# ---------------------------------------------------------------------------
class TestSdkInternalRetryDisabled:
    def test_openai_client_max_retries_zero(self, monkeypatch):
        """_ensure_client 构造 OpenAI 客户端时必须显式 max_retries=0。"""
        captured = {}

        class _FakeOpenAI:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        fake_module = types.ModuleType("openai")
        fake_module.OpenAI = _FakeOpenAI
        monkeypatch.setitem(sys.modules, "openai", fake_module)

        p = lp.OpenAICompatibleProvider.__new__(lp.OpenAICompatibleProvider)
        p._api_key = "k"
        p._base_url = "https://example.com/v1"
        p._model = "m"
        p._client = None
        p._ensure_client()

        assert captured.get("max_retries") == 0


# ---------------------------------------------------------------------------
# 2. 停止即时生效（重试循环内检测取消）
# ---------------------------------------------------------------------------
class _AlwaysFail:
    def __init__(self):
        self.calls = 0

    def chat_completions_create(self, **kwargs):
        self.calls += 1
        raise TimeoutError("read timeout")


def _fake_client(factory):
    class _C:
        chat = types.SimpleNamespace()
    _C.chat.completions = types.SimpleNamespace(create=factory.chat_completions_create)
    return _C()


def _provider():
    p = lp.OpenAICompatibleProvider.__new__(lp.OpenAICompatibleProvider)
    p._api_key = "k"
    p._base_url = "https://example.com/v1"
    p._model = "m"
    return p


class TestCancelInterruptsRetry:
    def _wire(self, p, factory, monkeypatch):
        p._client = _fake_client(factory)

        def _rebuild(self):
            self._client = _fake_client(factory)

        monkeypatch.setattr(lp.OpenAICompatibleProvider, "_ensure_client", _rebuild)
        # 等待循环里每秒 sleep 一次；这里 noop 让测试快速跑
        monkeypatch.setattr(lp.time, "sleep", lambda s: None)

    def test_cancel_before_attempt_raises_generation_cancelled(self, monkeypatch):
        """尝试前检测：cancel hook 返回 True → GenerationCancelled（不发起请求）。"""
        p = _provider()
        factory = _AlwaysFail()
        factory.calls = 0
        self._wire(p, factory, monkeypatch)
        lp.set_cancel_check(lambda: True)
        try:
            with pytest.raises(lp.GenerationCancelled):
                p.generate("hi")
            assert factory.calls == 0  # 一次请求都没发
        finally:
            lp.set_cancel_check(None)

    def test_cancel_during_wait_raises(self, monkeypatch):
        """等待间隙检测：第一次失败后、重试等待期间取消 → 立即中断。"""
        p = _provider()
        factory = _AlwaysFail()
        factory.calls = 0
        self._wire(p, factory, monkeypatch)
        # 第一次尝试允许，进入等待后第二秒触发取消
        state = {"enabled": False}

        def _cancel_after_first():
            return state["enabled"]

        lp.set_cancel_check(_cancel_after_first)
        try:
            # sleep 是 noop，无法真实「等待期间」切换；改为每次等待循环第一次
            # 检查即触发（monkeypatch 后 loop 内第一个 if 就命中）。这里用一个
            # 在等待循环里被反复调用的 hook：第一次返回 False，之后 True。
            calls = {"n": 0}

            def _toggle():
                calls["n"] += 1
                return calls["n"] > 1

            lp.set_cancel_check(_toggle)
            with pytest.raises(lp.GenerationCancelled):
                p.generate("hi")
            # 第一次尝试（hook 第 1 次调用 False）→ 失败 → 进入等待循环
            # hook 第 2 次调用 True → 中断。请求只发了 1 次。
            assert calls["n"] >= 2
        finally:
            lp.set_cancel_check(None)

    def test_no_cancel_check_retries_normally(self, monkeypatch):
        """无取消钩子时照常重试（不误伤正常路径）。"""
        p = _provider()
        factory = _AlwaysFail()
        factory.calls = 0
        self._wire(p, factory, monkeypatch)
        lp.set_cancel_check(None)
        with pytest.raises(RuntimeError) as exc:
            p.generate("hi")
        # 2026-10-27 LLM_MAX_RETRIES 10→3。本 mock 的 create 对流式/非流式
        # 都 raise 同一 TimeoutError → 流式 create 即抛（不进 TypeError 降级
        # 分支），每次尝试只发 1 次：3 次尝试 = 3 发。
        assert factory.calls == lp.LLM_MAX_RETRIES
        # 结束时取消钩子保持 None
        assert "失败" in str(exc.value)


# ---------------------------------------------------------------------------
# 3. 换供应商在重试期间生效
# ---------------------------------------------------------------------------
class TestRuntimeConfigRefresh:
    def test_refresh_flips_base_url_and_model(self, monkeypatch):
        p = _provider()
        # 运行时配置走 get_llm_config()：环境变量注入新端点
        monkeypatch.setenv("VD_LLM_API_KEY", "newkey")
        monkeypatch.setenv("VD_LLM_BASE_URL", "https://new-gw.example.com/v1")
        monkeypatch.setenv("VD_LLM_MODEL", "new-model")
        lp.set_llm_config("", None, None)  # 清 runtime → 回退 env
        try:
            changed = p._refresh_runtime_config()
            assert changed is True
            assert p._base_url == "https://new-gw.example.com/v1"
            assert p._model == "new-model"
        finally:
            lp.reset_llm_cache()

    def test_refresh_no_change_noop(self, monkeypatch):
        p = _provider()
        monkeypatch.delenv("VD_LLM_API_KEY", raising=False)
        changed = p._refresh_runtime_config()
        assert changed is False  # 无 key → 不刷新（保持原配置重试）
        assert p._base_url == "https://example.com/v1"


# ---------------------------------------------------------------------------
# 4. RUNNING 节点进度动态可见
# ---------------------------------------------------------------------------
class TestLiveProgressInRun:
    def test_running_step_gets_action_detail(self, monkeypatch, tmp_path):
        """RUNNING 节点无 detail 时 get_run 注入动作说明（非三字「执行中」）。"""
        import video_director.config as cfg
        (tmp_path / "c").mkdir(parents=True)
        monkeypatch.setattr(cfg, "composer_storage_root", lambda: tmp_path / "c")
        run_id = wr.start_run("compose", project_id="proj-live",
                              steps=["scene_plan"])
        wr.step_update(run_id, "scene_plan", "RUNNING")
        try:
            run = wr.get_run(run_id)
            scene = next(s for s in run["steps"] if s["id"] == "scene_plan")
            assert scene["status"] == "RUNNING"
            # 动作说明注入（含关键词）
            assert "分镜" in scene["detail"] or "大模型" in scene["detail"]
        finally:
            wr.delete_run(run_id, allow_waiting=True)

    def test_llm_retry_snapshot_in_response(self, monkeypatch, tmp_path):
        """活跃重试状态进 get_run 响应（attempt>0 且未过期 → llm_retry 非空）。"""
        import video_director.config as cfg
        (tmp_path / "c").mkdir(parents=True)
        monkeypatch.setattr(cfg, "composer_storage_root", lambda: tmp_path / "c")
        run_id = wr.start_run("compose", project_id="proj-retry", steps=["a"])
        try:
            # 伪造近期的重试快照
            lp._last_retry_state.update({
                "attempt": 3, "max": 10, "last_error": "Request timed out",
                "ts": __import__("time").time(),
            })
            run = wr.get_run(run_id)
            assert run.get("llm_retry") and run["llm_retry"]["attempt"] == 3
            assert "Request timed out" in run["llm_retry"]["last_error"]
        finally:
            lp._last_retry_state.update({"attempt": 0, "last_error": "", "ts": 0.0})
            wr.delete_run(run_id, allow_waiting=True)


# ---------------------------------------------------------------------------
# 5. worker 捕获 GenerationCancelled → CANCELLED
# ---------------------------------------------------------------------------
class TestWorkerCancelledCloseout:
    def test_generation_cancelled_finishes_cancelled(self, monkeypatch, tmp_path):
        """_compose_worker 收口 GenerationCancelled 为 CANCELLED（非 FAILED）。"""
        import video_director.config as cfg
        (tmp_path / "c").mkdir(parents=True)
        monkeypatch.setattr(cfg, "composer_storage_root", lambda: tmp_path / "c")
        run_id = wr.start_run("director_create", project_id="proj-cc", steps=["a"])

        def _boom(run_id, spec):
            raise lp.GenerationCancelled("创作已停止，文本模型调用被中断")

        monkeypatch.setattr(wr, "_execute_director_create", _boom)
        try:
            wr._compose_worker(run_id, {"_run_kind": "director_create",
                                        "project_id": "proj-cc",
                                        "director_plan": {}})
            run = wr.get_run(run_id)
            assert run["status"] == "CANCELLED"
            assert "停止" in (run.get("error") or "")
            # 收口后取消钩子已清除（finally）
            assert lp._cancel_check is None
        finally:
            wr.delete_run(run_id, allow_waiting=True)
            lp.set_cancel_check(None)


# ---------------------------------------------------------------------------
# 6. 视觉（PNG 图片）输入：generate_with_images + VisionInputUnsupportedError
# ---------------------------------------------------------------------------
PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _vision_chunk(content=None, reasoning=None):
    delta = types.SimpleNamespace(content=content, reasoning_content=reasoning)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])


class _VisionStream:
    def __init__(self, events, on_iter=None, error=None):
        self._events = list(events)
        self._on_iter = on_iter
        self._error = error
        self.closed = False

    def __iter__(self):
        for event in self._events:
            if self._on_iter is not None:
                self._on_iter(event)
            yield event
        if self._error is not None:
            raise self._error

    def close(self):
        self.closed = True


class _VisionClient:
    def __init__(self, stream=None, create_error=None):
        self.calls = []
        self._stream = stream
        self._create_error = create_error
        self.chat = types.SimpleNamespace(
            completions=types.SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._create_error is not None:
            raise self._create_error
        return self._stream


class _ProviderError(Exception):
    def __init__(self, message, status_code=None, status=None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if status is not None:
            self.status = status


def _vision_provider(client, api_key="test-key", model="vision-model"):
    p = lp.OpenAICompatibleProvider.__new__(lp.OpenAICompatibleProvider)
    p._api_key = api_key
    p._base_url = "https://example.com/v1"
    p._model = model
    p._client = client
    p._read_timeout_s = lp.LLM_ATTEMPT_TIMEOUT_S
    return p


def _capture_loguru():
    messages = []
    sink_id = lp.logger.add(
        lambda message: messages.append(str(message)),
        level="DEBUG",
        format="{message}",
    )
    return messages, sink_id


class TestGenerateWithImagesRequest:
    def test_sends_openai_image_content_and_returns_text(self, monkeypatch):
        monkeypatch.delenv("VD_LLM_MAX_TOKENS", raising=False)
        img1 = PNG_SIG + b"first-png-bytes"
        img2 = PNG_SIG + b"second-png-bytes"
        stream = _VisionStream([_vision_chunk("描述"), _vision_chunk("结果")])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client, model="vision-model")

        result = p.generate_with_images("请描述图片", [img1, img2], system="你是助手")

        assert result == "描述结果"
        assert len(client.calls) == 1
        req = client.calls[0]
        assert req["model"] == "vision-model"
        assert req["stream"] is True
        assert "timeout" in req
        assert req["max_tokens"] == lp.LLM_DEFAULT_MAX_TOKENS
        messages = req["messages"]
        assert messages[0] == {"role": "system", "content": "你是助手"}
        assert messages[1]["role"] == "user"
        content = messages[1]["content"]
        assert content[0] == {"type": "text", "text": "请描述图片"}
        assert len(content) == 3
        prefix = "data:image/png;base64,"
        for item, expected in zip(content[1:], [img1, img2]):
            assert item["type"] == "image_url"
            url = item["image_url"]["url"]
            assert url.startswith(prefix)
            assert base64.b64decode(url[len(prefix):]) == expected
        assert stream.closed is True

    def test_optional_system_message_omitted(self):
        stream = _VisionStream([_vision_chunk("ok")])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client)

        assert p.generate_with_images("hi", [PNG_SIG + b"payload"]) == "ok"
        messages = client.calls[0]["messages"]
        assert len(messages) == 1
        assert messages[0]["role"] == "user"

    def test_accepts_bytearray_png(self):
        payload = PNG_SIG + b"bytearray-png"
        stream = _VisionStream([_vision_chunk("ok")])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client)

        assert p.generate_with_images("看图", [bytearray(payload)]) == "ok"
        url = client.calls[0]["messages"][-1]["content"][1]["image_url"]["url"]
        assert base64.b64decode(url.split(",", 1)[1]) == payload


class TestGenerateWithImagesStreamingCallbacks:
    def test_callbacks_order_and_reasoning_not_forwarded(self):
        stream = _VisionStream([
            _vision_chunk(content="第一段"),
            _vision_chunk(reasoning="私有思考不应泄露"),
            _vision_chunk(content=[types.SimpleNamespace(text="第二段")]),
            _vision_chunk(content="第三段"),
        ])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client)
        opened = []
        deltas = []
        log_messages, sink_id = _capture_loguru()
        try:
            result = p.generate_with_images(
                "看图", [PNG_SIG + b"abc"],
                on_stream_open=opened.append, on_delta=deltas.append,
            )
        finally:
            lp.logger.remove(sink_id)

        assert result == "第一段第二段第三段"
        assert opened == [stream]
        assert deltas == ["第一段", "第二段", "第三段"]
        assert "私有思考不应泄露" not in result
        assert "私有思考不应泄露" not in deltas
        assert all("私有思考不应泄露" not in m for m in log_messages)

    def test_cancel_event_during_iteration_closes_stream_no_retry(self):
        cancel_event = threading.Event()
        stream = _VisionStream([_vision_chunk("片段1"), _vision_chunk("片段2")])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client)
        deltas = []

        def _on_delta(fragment):
            deltas.append(fragment)
            cancel_event.set()

        with pytest.raises(RuntimeError) as exc:
            p.generate_with_images(
                "看图", [PNG_SIG + b"abc"],
                on_delta=_on_delta, cancel_event=cancel_event,
            )

        assert "取消" in str(exc.value)
        assert deltas == ["片段1"]
        assert stream.closed is True
        assert len(client.calls) == 1

    def test_global_cancel_check_during_iteration(self):
        state = {"cancel": False}
        stream = _VisionStream([_vision_chunk("片段1"), _vision_chunk("片段2")])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client)
        deltas = []

        def _on_delta(fragment):
            deltas.append(fragment)
            state["cancel"] = True

        lp.set_cancel_check(lambda: state["cancel"])
        try:
            with pytest.raises(RuntimeError) as exc:
                p.generate_with_images(
                    "看图", [PNG_SIG + b"abc"], on_delta=_on_delta,
                )
        finally:
            lp.set_cancel_check(None)

        assert "取消" in str(exc.value)
        assert deltas == ["片段1"]
        assert stream.closed is True
        assert len(client.calls) == 1


class TestGenerateWithImagesRejection:
    @pytest.mark.parametrize("error", [
        _ProviderError("bad request", status_code=400),
        _ProviderError("not found", status_code=404),
        _ProviderError("unsupported media type", status_code=415),
        _ProviderError("unprocessable entity", status_code=422),
        _ProviderError("bad request", status=400),
        _ProviderError("bad request", status="400 Bad Request"),
        _ProviderError("model does not support image input"),
        _ProviderError("vision is not supported by this model"),
        _ProviderError("multimodal content unsupported"),
        _ProviderError("multi-modal input not allowed"),
        _ProviderError("invalid image_url value"),
        _ProviderError("unsupported content type"),
    ])
    def test_rejection_at_create_raises_vision_unsupported(self, error, monkeypatch):
        client = _VisionClient(create_error=error)
        p = _vision_provider(client)
        fallback = {"called": False}

        def _no_fallback(*args, **kwargs):
            fallback["called"] = True
            raise AssertionError("text fallback must not be used")

        monkeypatch.setattr(p, "generate", _no_fallback)
        monkeypatch.setattr(p, "generate_stream", _no_fallback)

        with pytest.raises(lp.VisionInputUnsupportedError) as exc:
            p.generate_with_images("看图", [PNG_SIG + b"abc"], system="s")

        assert exc.value.code == "VISION_INPUT_UNSUPPORTED"
        assert "VISION_INPUT_UNSUPPORTED" in str(exc.value)
        assert fallback["called"] is False
        assert len(client.calls) == 1
        assert client.calls[0]["messages"][-1]["content"][1]["type"] == "image_url"

    @pytest.mark.parametrize("error", [
        _ProviderError("upstream rejected image", status_code=422),
        _ProviderError("this model has no vision capability"),
        _ProviderError("image input is unsupported"),
    ])
    def test_rejection_during_stream_raises_vision_unsupported(self, error, monkeypatch):
        stream = _VisionStream([_vision_chunk("部分")], error=error)
        client = _VisionClient(stream=stream)
        p = _vision_provider(client)
        fallback = {"called": False}

        def _no_fallback(*args, **kwargs):
            fallback["called"] = True
            raise AssertionError("text fallback must not be used")

        monkeypatch.setattr(p, "generate", _no_fallback)
        monkeypatch.setattr(p, "generate_stream", _no_fallback)

        with pytest.raises(lp.VisionInputUnsupportedError) as exc:
            p.generate_with_images("看图", [PNG_SIG + b"abc"])

        assert exc.value.code == "VISION_INPUT_UNSUPPORTED"
        assert fallback["called"] is False
        assert len(client.calls) == 1
        assert client.calls[0]["stream"] is True
        assert stream.closed is True

    def test_non_vision_error_raises_safe_runtime_error(self):
        secret = "sk-secret-in-error-message"
        error = _ProviderError(f"upstream unavailable key={secret}")
        client = _VisionClient(create_error=error)
        p = _vision_provider(client)

        with pytest.raises(RuntimeError) as exc:
            p.generate_with_images("看图", [PNG_SIG + b"abc"])

        assert not isinstance(exc.value, lp.VisionInputUnsupportedError)
        assert secret not in str(exc.value)
        assert "exception_chain=_ProviderError" in str(exc.value)
        assert len(client.calls) == 1


class TestGenerateWithImagesValidation:
    def test_rejects_empty_images(self):
        client = _VisionClient(stream=_VisionStream([]))
        p = _vision_provider(client)

        with pytest.raises(ValueError):
            p.generate_with_images("看图", [])
        assert client.calls == []

    @pytest.mark.parametrize("bad", [
        None,
        b"\x89PNG\r\n\x1a\npayload",
        ["not-bytes"],
        [b"not a png"],
        [b"\xff\xd8\xff\xe0jpeg"],
        [b""],
        [PNG_SIG + b"ok", "second-not-bytes"],
        [PNG_SIG + b"ok", b"missing-signature"],
    ])
    def test_rejects_invalid_images_safely(self, bad):
        client = _VisionClient(stream=_VisionStream([]))
        p = _vision_provider(client)

        with pytest.raises(ValueError) as exc:
            p.generate_with_images("看图", bad)

        assert client.calls == []
        assert "payload" not in str(exc.value)
        assert "not-bytes" not in str(exc.value)


class TestGenerateWithImagesLoggingPrivacy:
    def test_success_logs_no_image_bytes_base64_or_api_key(self):
        api_key = "sk-super-secret-vision-key-987"
        payload = PNG_SIG + b"UNIQUE-PNG-PAYLOAD-12345"
        encoded = base64.b64encode(payload).decode("ascii")
        stream = _VisionStream([_vision_chunk("完成")])
        client = _VisionClient(stream=stream)
        p = _vision_provider(client, api_key=api_key)
        log_messages, sink_id = _capture_loguru()
        try:
            result = p.generate_with_images("看图", [payload])
        finally:
            lp.logger.remove(sink_id)

        assert result == "完成"
        joined = "\n".join(log_messages)
        for secret in (api_key, encoded, "iVBORw0KGgo", "UNIQUE-PNG-PAYLOAD"):
            assert secret not in joined

    @pytest.mark.parametrize("error_kind", ["generic", "vision"])
    def test_failure_logs_no_image_bytes_base64_or_api_key(self, error_kind):
        api_key = "sk-super-secret-vision-key-987"
        payload = PNG_SIG + b"UNIQUE-PNG-PAYLOAD-12345"
        encoded = base64.b64encode(payload).decode("ascii")
        detail = f"bad output key={api_key} b64={encoded}"
        if error_kind == "vision":
            error = _ProviderError(f"image rejected: {detail}", status_code=400)
        else:
            error = _ProviderError(f"upstream 500: {detail}")
        client = _VisionClient(create_error=error)
        p = _vision_provider(client, api_key=api_key)
        log_messages, sink_id = _capture_loguru()
        try:
            with pytest.raises(RuntimeError) as exc:
                p.generate_with_images("看图", [payload])
        finally:
            lp.logger.remove(sink_id)

        assert log_messages  # 失败路径确实写了日志
        joined = "\n".join(log_messages)
        for secret in (api_key, encoded, "iVBORw0KGgo", "UNIQUE-PNG-PAYLOAD"):
            assert secret not in joined
            assert secret not in str(exc.value)
        assert "exception_chain=_ProviderError" in joined
        assert "image_count=1" in joined