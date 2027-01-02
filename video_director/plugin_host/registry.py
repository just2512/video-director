"""B6 phase 1: workbench registry / manifest host.

Scope: discover built-in manifests from one fixed package directory and
project-local extension manifests from ``<project>/.video-director/plugins``,
validate them with the same strict manifest/capability contract, and manage
each plugin's enabled/disabled state per project.

Explicitly out of scope: importing or executing arbitrary plugin code, dynamic
plugin code loading, OS-level sandboxing, a plugin marketplace, a second
FilmStore or a second React root.  Local manifests are read-only metadata;
Film reads/writes remain with FilmDocument, revision checks and typed
operations.  This host only reads manifests and stores a small per-project
disabled-id list.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from video_director.plugin_host.manifest import (
    LOCAL_PLUGIN_SOURCE,
    PLUGIN_ID_RE,
    PluginManifestError,
    builtin_manifest_dir,
    discover_local_manifests,
    discover_manifests,
)
from video_director.plugin_host.state import (
    PluginStateError,
    local_plugin_manifest_dir,
    read_plugin_state,
    set_plugin_enabled,
)


class PluginHostError(RuntimeError):
    """A plugin host operation was refused with a stable code."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class PluginHost:
    """Manifest-only host for built-in and project-local plugins.

    Never loads, imports or executes plugin code.
    """

    def __init__(self, builtin_dir: Path | None = None):
        self._builtin_dir = (
            Path(builtin_dir) if builtin_dir is not None else builtin_manifest_dir()
        )

    def _discover(
        self, project_id: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        try:
            builtin_manifests, builtin_diagnostics = discover_manifests(
                self._builtin_dir)
        except PluginManifestError as exc:
            raise PluginHostError(exc.code, str(exc)) from exc
        reserved_ids = {item["id"] for item in builtin_manifests}
        reserved_ids.update(
            item["plugin_id"] for item in builtin_diagnostics
            if item.get("plugin_id")
        )
        local_dir = local_plugin_manifest_dir(project_id)
        try:
            local_manifests, local_diagnostics = discover_local_manifests(
                local_dir, reserved_ids=reserved_ids)
        except PluginManifestError as exc:
            raise PluginHostError(exc.code, str(exc)) from exc
        return (
            builtin_manifests,
            local_manifests,
            builtin_diagnostics + local_diagnostics,
        )

    def list_plugins(self, project_id: str) -> dict[str, Any]:
        """Return validated built-in + local plugins and diagnostics."""
        state = read_plugin_state(project_id)
        builtin_manifests, local_manifests, diagnostics = self._discover(
            project_id)
        disabled = set(state["disabled"])
        plugins = [
            {**manifest, "state": ("disabled" if manifest["id"] in disabled else "enabled")}
            for manifest in builtin_manifests
        ]
        plugins.extend(
            {
                **manifest,
                "source": LOCAL_PLUGIN_SOURCE,
                "state": ("disabled" if manifest["id"] in disabled else "enabled"),
            }
            for manifest in local_manifests
        )
        plugins.sort(key=lambda item: item["id"])
        return {"plugins": plugins, "diagnostics": diagnostics}

    def set_enabled(
        self, project_id: str, plugin_id: str, *, enabled: bool,
    ) -> dict[str, Any]:
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            raise PluginHostError("INVALID_PLUGIN_ID", "插件 ID 格式无效")
        builtin_manifests, local_manifests, diagnostics = self._discover(
            project_id)
        known = {item["id"] for item in builtin_manifests}
        known.update(item["id"] for item in local_manifests)
        if plugin_id not in known:
            for item in diagnostics:
                if item.get("plugin_id") == plugin_id:
                    raise PluginHostError("PLUGIN_INCOMPATIBLE", str(item["reason"]))
            raise PluginHostError("UNKNOWN_PLUGIN", f"未找到插件：{plugin_id}")
        set_plugin_enabled(project_id, plugin_id, enabled=enabled)
        return self.list_plugins(project_id)

    def enable(self, project_id: str, plugin_id: str) -> dict[str, Any]:
        return self.set_enabled(project_id, plugin_id, enabled=True)

    def disable(self, project_id: str, plugin_id: str) -> dict[str, Any]:
        return self.set_enabled(project_id, plugin_id, enabled=False)


__all__ = [
    "PluginHost",
    "PluginHostError",
    "PluginStateError",
]
