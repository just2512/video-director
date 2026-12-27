"""MCP tools for the authoritative film.html workflow.
This adapter delegates to the existing revision-checked Film CLI. It does not create
a parallel editor, write film.html directly, or accept shell commands from an agent.
Run with: python -m video_director.film_mcp_server
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from video_director.mcp_schema import validate_json_schema
from video_director.mcp_protocol import (
    LEGACY_PROTOCOL_VERSION,
    MODERN_PROTOCOL_VERSION,
    discover_result,
    modern_result,
    request_protocol_version,
    unsupported_protocol_version_response,
    validate_modern_request_metadata,
)

PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSION
SERVER_INFO = {"name": "video-director-film", "version": "1.0.0"}
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MAX_OPERATIONS = 200

_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "film.status",
        "description": "Read the authoritative film.html revision, stage, duration, tracks, and stable clip IDs.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string", "minLength": 1}, "selected_variant_id": {"type": "string", "minLength": 1}},
            "required": ["project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "film.initialize",
        "description": "Initialize the authoritative film.html timeline from the current CompositionIR snapshot. Requires the exact source_composition_version returned by film.status. Migration warnings are fail-closed until explicitly accepted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "minLength": 1},
                "expected_composition_version": {"type": "integer", "minimum": 1},
                "selected_variant_id": {"type": "string", "minLength": 1},
                "accept_warnings": {"type": "boolean", "default": False}
            },
            "required": ["project_id", "expected_composition_version"],
            "additionalProperties": False
        },
    },
    {
        "name": "film.validate",
        "description": "Strictly parse the film document and verify local media references and migration source snapshot integrity. This does not prove frame(t) determinism.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string", "minLength": 1}},
            "required": ["project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "film.edit",
        "description": "Apply 1–200 typed operations against an exact base revision. A stale revision is rejected; operations are validated and enter the same undo history as Studio edits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "minLength": 1},
                "base_revision": {"type": "string", "minLength": 1},
                "operations": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_OPERATIONS,
                    "items": {"type": "object"},
                },
            },
            "required": ["project_id", "base_revision", "operations"],
            "additionalProperties": False,
        },
    },
    {
        "name": "film.diff",
        "description": "Show a unified text diff from a retained film revision to the current document. History is bounded.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "minLength": 1},
                "from_revision": {"type": "string", "minLength": 1},
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "film.look",
        "description": "Render real-browser contact sheets and repeat selected timestamps to check supported frame(t) determinism. Inspect the returned image path and warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "minLength": 1},
                "revision": {"type": "string", "minLength": 1},
                "times": {
                    "type": "array",
                    "items": {"type": "number", "minimum": 0},
                    "minItems": 1,
                },
            },
            "required": ["project_id", "revision"],
            "additionalProperties": False,
        },
    },
    {
        "name": "film.render",
        "description": "Export the exact film revision returned by film.status. expected_revision is mandatory; stale revisions are rejected before rendering. Returns the pinned revision and QC evidence; technical PASS does not replace human visual/audio review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "minLength": 1},
                "expected_revision": {"type": "string", "minLength": 1},
                "fps": {"type": "integer", "minimum": 1, "maximum": 60},
            },
            "required": ["project_id", "expected_revision"],
            "additionalProperties": False,
        },
    },
]


def tool_definitions() -> list[dict[str, Any]]:
    """Return defensive copies of this server's MCP schemas for gateway composition."""
    from copy import deepcopy
    return deepcopy(_TOOL_DEFINITIONS)


def _json_result(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return _text_result(json.dumps(payload, ensure_ascii=False), is_error)


def _text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _validate_project_id_arg(arguments: dict[str, Any]) -> str:
    value = arguments.get("project_id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("project_id 必须是非空字符串。")
    return value.strip()


def _run_cli(args: list[str], timeout: int) -> dict[str, Any]:
    """Run only the fixed Video Director CLI command family; never use a shell."""
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "video_director", *args],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _text_result(
            f"FILM_COMMAND_TIMEOUT：影片命令超过 {timeout} 秒。检查后台进程和当前项目状态后再重试。",
            True,
        )
    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode == 0:
        return _text_result(stdout or "命令已完成，但 CLI 没有返回文本。")
    detail = stdout or stderr or f"CLI exit code {completed.returncode}"
    if stdout and stderr:
        try:
            json.loads(stdout)
        except (TypeError, ValueError):
            detail += "\n\nstderr:\n" + stderr
    return _text_result(detail, True)


def call_tool(name: str, arguments: Any) -> dict[str, Any]:
    """Execute one declared tool and return the MCP CallToolResult."""
    if not isinstance(arguments, dict):
        return _text_result("MCP 工具参数必须是 JSON 对象。", True)
    known = {tool["name"] for tool in _TOOL_DEFINITIONS}
    if name not in known:
        return _text_result(f"UNKNOWN_TOOL：不支持的影片工具 {name!r}。", True)

    definition = next(tool for tool in _TOOL_DEFINITIONS if tool["name"] == name)
    schema = definition.get("inputSchema", {})
    validation_error = validate_json_schema(arguments, schema)
    if validation_error:
        return _text_result(f"INVALID_ARGUMENTS：{validation_error}。", True)

    try:
        project_id = _validate_project_id_arg(arguments)

        if name == "film.initialize":
            from video_director import editor as vd_editor
            from video_director import film_document as fd

            expected = arguments.get("expected_composition_version")
            selected_variant_id = arguments.get("selected_variant_id")
            accept_warnings = arguments.get("accept_warnings", False)
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
                raise ValueError("expected_composition_version 必须是 film.status 返回的正整数。")
            if selected_variant_id is not None and (not isinstance(selected_variant_id, str) or not selected_variant_id.strip()):
                raise ValueError("selected_variant_id 必须是非空字符串。")
            if not isinstance(accept_warnings, bool):
                raise ValueError("accept_warnings 必须是布尔值。")
            pid = fd.validate_project_id(project_id)
            try:
                ir, current_version, _revisions = vd_editor.load_composition_snapshot(pid)
            except Exception as exc:
                return _json_result({"ok": False, "code": getattr(exc, "code", "COMPOSITION_NOT_FOUND"),
                                     "error": str(exc)}, True)
            if current_version != expected:
                return _json_result({
                    "ok": False, "code": "COMPOSITION_CHANGED",
                    "error": "初始化前 Composition 已变化，请重新调用 film.status 并检查迁移预览。",
                    "source_composition_version": current_version,
                }, True)
            try:
                plan = fd.build_film_from_composition(pid, ir, selected_variant_id=selected_variant_id)
            except Exception as exc:
                return _json_result({"ok": False, "code": getattr(exc, "code", "MIGRATION_PLAN_FAILED"),
                                     "error": str(exc), "source_composition_version": current_version}, True)
            warnings = list(plan.get("warnings") or [])
            if warnings and not accept_warnings:
                return _json_result({
                    "ok": False, "code": "MIGRATION_WARNINGS_REQUIRE_CONFIRMATION",
                    "error": "迁移存在警告；必须先审阅 warnings，再以 accept_warnings=true 明确接受。",
                    "warnings": warnings,
                    "migration_preview": {
                        "duration": plan["duration"], "track_count": plan["track_count"],
                        "clip_count": plan["clip_count"],
                        "source_composition_version": current_version,
                        "selected_variant_id": plan.get("selected_variant_id"),
                    },
                }, True)
            try:
                initialized = fd.initialize_project_film(
                    pid, plan["document"], plan["pages"], current_version, warnings,
                    selected_variant_id=plan.get("selected_variant_id"),
                )
                state = fd.read_project_film(pid)
                payload = {**fd.film_payload(pid, state), "initialized": True,
                           "warnings": initialized["warnings"], "migration": initialized["migration"]}
                return _json_result(payload)
            except Exception as exc:
                return _json_result({"ok": False, "code": getattr(exc, "code", "FILM_INITIALIZE_FAILED"),
                                     "error": str(exc)}, True)

        args = ["film", name.split(".", 1)[1], "--project-id", project_id]
        timeout = 60

        if name == "film.edit":
            base_revision = arguments.get("base_revision")
            operations = arguments.get("operations")
            if not isinstance(base_revision, str) or not base_revision.strip():
                raise ValueError("base_revision 必须是从 film.status 获取的精确 revision。")
            if (not isinstance(operations, list) or not operations
                    or len(operations) > MAX_OPERATIONS
                    or any(not isinstance(operation, dict) for operation in operations)):
                raise ValueError(f"operations 必须是 1–{MAX_OPERATIONS} 个 JSON 对象组成的数组。")
            with tempfile.TemporaryDirectory(prefix="video-director-film-mcp-") as temp_dir:
                ops_path = Path(temp_dir) / "film-ops.json"
                ops_path.write_text(
                    json.dumps(operations, ensure_ascii=False, allow_nan=False),
                    encoding="utf-8",
                )
                return _run_cli(
                    args + ["--base-revision", base_revision.strip(), "--ops-file", str(ops_path)],
                    timeout=60,
                )

        if name == "film.diff":
            from_revision = arguments.get("from_revision")
            if from_revision is not None:
                if not isinstance(from_revision, str) or not from_revision.strip():
                    raise ValueError("from_revision 必须是非空 revision 字符串。")
                args += ["--from-revision", from_revision.strip()]

        elif name == "film.look":
            revision = arguments.get("revision")
            if revision is not None:
                if not isinstance(revision, str) or not revision.strip():
                    raise ValueError("revision 必须是非空 revision 字符串。")
                args += ["--revision", revision.strip()]
            times = arguments.get("times")
            if times is not None:
                if not isinstance(times, list) or not times:
                    raise ValueError("times 必须是非空数字数组。")
                checked: list[str] = []
                for value in times:
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                        raise ValueError("times 中每个时间必须是非负有限数字。")
                    checked.append(format(float(value), ".9g"))
                args += ["--times", ",".join(checked)]
            timeout = 1800

        elif name == "film.render":
            expected_revision = arguments.get("expected_revision")
            if not isinstance(expected_revision, str) or not expected_revision.strip():
                raise ValueError("expected_revision 必须是从 film.status 获取的精确 revision。")
            args += ["--expected-revision", expected_revision.strip()]
            fps = arguments.get("fps")
            if fps is not None:
                if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
                    raise ValueError("fps 必须是 1–60 之间的整数。")
                args += ["--fps", str(fps)]
            timeout = 3600

        result = _run_cli(args, timeout=timeout)
        if name != "film.status" or result.get("isError"):
            return result
        try:
            status = json.loads(result["content"][0]["text"])
        except (KeyError, TypeError, json.JSONDecodeError):
            return result
        if not status.get("exists"):
            from video_director import editor as vd_editor
            from video_director import film_document as fd
            selected_variant_id = arguments.get("selected_variant_id")
            if selected_variant_id is not None and (not isinstance(selected_variant_id, str) or not selected_variant_id.strip()):
                raise ValueError("selected_variant_id 必须是非空字符串。")
            try:
                pid = fd.validate_project_id(project_id)
                ir, source_version, _revisions = vd_editor.load_composition_snapshot(pid)
                status["source_composition_available"] = True
                status["source_composition_version"] = source_version
                try:
                    plan = fd.build_film_from_composition(pid, ir, selected_variant_id=selected_variant_id)
                    status["migration_preview"] = {
                        "duration": plan["duration"], "track_count": plan["track_count"],
                        "clip_count": plan["clip_count"], "warnings": list(plan.get("warnings") or []),
                        "selected_variant_id": plan.get("selected_variant_id"),
                        "source_composition_version": source_version,
                    }
                except Exception as exc:
                    status["migration_issue"] = {
                        "code": getattr(exc, "code", "MIGRATION_PLAN_FAILED"),
                        "error": str(exc), "source_composition_version": source_version,
                    }
            except Exception as exc:
                status["source_composition_available"] = False
                status["migration_issue"] = {
                    "code": getattr(exc, "code", "COMPOSITION_NOT_FOUND"),
                    "error": str(exc),
                }
        return _json_result(status)
    except (ValueError, TypeError, OverflowError) as exc:
        return _text_result(str(exc), True)


def _valid_jsonrpc_id(value: Any) -> bool:
    """JSON-RPC ids may be null, strings, or finite numbers; bool is not a number here."""
    if value is None or isinstance(value, str):
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_message(message: Any) -> dict[str, Any] | None:
    """Validate and handle one JSON-RPC message. Notifications intentionally produce no response."""
    if not isinstance(message, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    request_id = message.get("id")
    method = message.get("method")
    valid_id = _valid_jsonrpc_id(request_id)
    if (message.get("jsonrpc") != "2.0"
            or not isinstance(method, str)
            or not method
            or ("id" in message and not valid_id)):
        return _rpc_error(request_id if valid_id else None, -32600, "Invalid Request")
    is_notification = "id" not in message
    if method.startswith("notifications/"):
        if is_notification:
            return None
        return _rpc_error(request_id, -32600, "Notifications must not include an id")
    # A valid JSON-RPC message without id is a notification and must never
    # produce a result/error response or execute a side-effecting tool call.
    if is_notification:
        return None
    params = message.get("params")
    if params is not None and not isinstance(params, dict):
        return _rpc_error(request_id, -32602, "Invalid params: params must be an object")
    has_protocol_version, requested_protocol_version = request_protocol_version(params)
    if has_protocol_version and (
        not isinstance(requested_protocol_version, str)
        or requested_protocol_version not in {
            MODERN_PROTOCOL_VERSION,
            PROTOCOL_VERSION,
        }
    ):
        return unsupported_protocol_version_response(request_id, requested_protocol_version)
    is_modern = has_protocol_version and requested_protocol_version == MODERN_PROTOCOL_VERSION
    if is_modern:
        metadata_error = validate_modern_request_metadata(params)
        if metadata_error:
            return _rpc_error(request_id, -32602, f"Invalid params: {metadata_error}")
    if method == "server/discover":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": discover_result(
                SERVER_INFO,
                {"tools": {}},
                instructions="Video Director Film tools manage the authoritative film.html timeline. Read film.status first, use revision-checked film.edit, then film.validate and film.look before film.render.",
            ),
        }
    if is_modern and method == "initialize":
        return _rpc_error(
            request_id, -32601,
            "initialize is not part of MCP 2026-07-28; use server/discover",
        )
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        tool_result = {"tools": _TOOL_DEFINITIONS}
        if is_modern:
            tool_result = modern_result(tool_result, cacheable=True)
        return {"jsonrpc": "2.0", "id": request_id, "result": tool_result}
    if method == "tools/call":
        params = params or {}
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return _rpc_error(request_id, -32602, "Invalid params: tools/call requires a non-empty tool name")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _rpc_error(request_id, -32602, "Invalid params: tool arguments must be an object")
        result = call_tool(name, arguments)
        if is_modern:
            result = modern_result(result)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if is_notification:
        return None
    return _rpc_error(request_id, -32601, f"Method not found: {method}")


def main() -> None:
    """Serve newline-delimited JSON-RPC on stdio; stdout is reserved for protocol."""
    for line in sys.stdin:
        if not line.strip():
            continue
        message: Any = None
        try:
            message = json.loads(line)
            response = handle_message(message)
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            response = _rpc_error(None, -32700, "Parse error")
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        except Exception as exc:
            request_id = message.get("id") if isinstance(message, dict) else None
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}: {exc}"},
            }
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
