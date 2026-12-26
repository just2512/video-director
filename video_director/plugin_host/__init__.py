"""B6 phase 1: built-in workbench registry / manifest host (manifest-only).

This package discovers and validates built-in plugin manifests, checks API and
capability compatibility, and tracks per-project enabled/disabled state.  It
does not load plugin code, create a second FilmStore/React root, or add a
dynamic plugin platform.
"""
from video_director.plugin_host.manifest import (
    HOST_CAPABILITIES,
    MAX_MANIFEST_BYTES,
    PLUGIN_TYPES,
    SUPPORTED_API_VERSION,
    PluginManifestError,
    builtin_manifest_dir,
    discover_manifests,
    load_manifest_file,
    validate_manifest,
)
from video_director.plugin_host.registry import PluginHost, PluginHostError
from video_director.plugin_host.state import (
    PLUGIN_STATE_REF,
    PLUGIN_STATE_SCHEMA,
    PluginStateError,
    read_plugin_state,
    set_plugin_enabled,
)

__all__ = [
    "HOST_CAPABILITIES",
    "MAX_MANIFEST_BYTES",
    "PLUGIN_STATE_REF",
    "PLUGIN_STATE_SCHEMA",
    "PLUGIN_TYPES",
    "SUPPORTED_API_VERSION",
    "PluginHost",
    "PluginHostError",
    "PluginManifestError",
    "PluginStateError",
    "builtin_manifest_dir",
    "discover_manifests",
    "load_manifest_file",
    "read_plugin_state",
    "set_plugin_enabled",
    "validate_manifest",
]
