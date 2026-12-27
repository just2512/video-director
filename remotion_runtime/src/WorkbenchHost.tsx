import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

/**
 * B6 phase 2 built-in Workbench Host.
 *
 * The Host is rendered inside the single Studio React root through the existing
 * `studioPortal` mechanism. It reads the built-in plugin registry from
 * `/api/editor/film/plugins`, toggles enabled state through the existing POST
 * endpoint, and statically maps built-in manifest entrypoints to adapters for
 * the workbenches that already exist in Studio. It never imports or executes
 * manifest strings, never creates a second React root or FilmStore, and never
 * writes film.html itself.
 */

export type WorkbenchName = "edit" | "screening" | "color" | "history";

export interface WorkbenchGates {
  edit: boolean;
  screening: boolean;
  color: boolean;
  history: boolean;
}

export interface PluginEntry {
  id: string;
  version: string;
  api_version: string;
  type: string;
  entrypoint: string;
  capabilities: string[];
  permissions: Record<string, boolean>;
  state: "enabled" | "disabled";
}

export interface PluginDiagnostic {
  source?: string;
  plugin_id?: string | null;
  code?: string;
  reason?: string;
}

export interface WorkbenchHostState {
  projectId: string;
  status: "idle" | "loading" | "ready" | "error";
  plugins: PluginEntry[];
  diagnostics: PluginDiagnostic[];
  error: {code: string; message: string} | null;
}

export interface WorkbenchAdapter {
  pluginId: string;
  label: string;
  workbench: WorkbenchName;
  core?: boolean;
}

/**
 * Fixed allowlist: manifest entrypoint string -> real built-in Studio surface.
 * Only these entrypoints are ever mounted. Anything else is reported as
 * unknown/incompatible and never shown as a success state.
 */
export const BUILTIN_WORKBENCH_ADAPTERS: Readonly<Record<string, WorkbenchAdapter>> = {
  "studio/workbenches/timeline": {
    pluginId: "video-director.edit",
    label: "剪辑时间线（Edit）",
    workbench: "edit",
    core: true,
  },
  "studio/workbenches/screening": {
    pluginId: "video-director.screening",
    label: "审看（Screening）",
    workbench: "screening",
  },
  "studio/workbenches/color": {
    pluginId: "video-director.color",
    label: "调色（Color）",
    workbench: "color",
  },
  "studio/workbenches/history": {
    pluginId: "video-director.history",
    label: "项目历史（History）",
    workbench: "history",
  },
};

const WORKBENCH_ORDER: WorkbenchName[] = ["edit", "screening", "color", "history"];

export const DEFAULT_WORKBENCH_GATES: WorkbenchGates = {
  edit: true,
  screening: true,
  color: true,
  history: true,
};

const EMPTY_HOST_STATE: WorkbenchHostState = {
  projectId: "",
  status: "idle",
  plugins: [],
  diagnostics: [],
  error: null,
};

const createLoadingHostState = (projectId: string): WorkbenchHostState => ({
  projectId,
  status: "loading",
  plugins: [],
  diagnostics: [],
  error: null,
});

const WorkbenchGatesContext = React.createContext<WorkbenchGates>(
  DEFAULT_WORKBENCH_GATES,
);
export const WorkbenchGatesProvider = WorkbenchGatesContext.Provider;
export const useWorkbenchGates = (): WorkbenchGates =>
  React.useContext(WorkbenchGatesContext);

/**
 * Effective UI gates. While the API is loading or errored, existing Studio
 * surfaces stay enabled so the core Edit/timeline/playback/export path can
 * never be blocked by plugin state. Edit is always enabled.
 */
export const deriveWorkbenchGates = (
  state: WorkbenchHostState,
): WorkbenchGates => {
  const gates: WorkbenchGates = {...DEFAULT_WORKBENCH_GATES};
  if (state.status !== "ready") return gates;
  for (const plugin of state.plugins) {
    const adapter = BUILTIN_WORKBENCH_ADAPTERS[plugin.entrypoint];
    if (!adapter || adapter.core || adapter.pluginId !== plugin.id) continue;
    gates[adapter.workbench] = plugin.state !== "disabled";
  }
  return gates;
};

export interface WorkbenchRow {
  key: string;
  pluginId: string;
  label: string;
  entrypoint: string;
  workbench: WorkbenchName | null;
  core: boolean;
  apiState: "enabled" | "disabled" | "missing";
  effectiveState: "enabled" | "disabled" | "unavailable";
  warning: string | null;
}

export const buildWorkbenchRows = (plugins: PluginEntry[]): WorkbenchRow[] => {
  const rows: WorkbenchRow[] = [];
  const seenEntrypoints = new Set<string>();
  for (const plugin of plugins) {
    const adapter = BUILTIN_WORKBENCH_ADAPTERS[plugin.entrypoint];
    if (!adapter) {
      rows.push({
        key: `${plugin.id}:${plugin.entrypoint}`,
        pluginId: plugin.id,
        label: plugin.id,
        entrypoint: plugin.entrypoint,
        workbench: null,
        core: false,
        apiState: plugin.state,
        effectiveState: "unavailable",
        warning: `未知或不兼容的 entrypoint：${plugin.entrypoint}（未挂载内置适配器）`,
      });
      continue;
    }
    if (adapter.pluginId !== plugin.id) {
      rows.push({
        key: `${plugin.id}:${plugin.entrypoint}`,
        pluginId: plugin.id,
        label: adapter.label,
        entrypoint: plugin.entrypoint,
        workbench: adapter.workbench,
        core: Boolean(adapter.core),
        apiState: plugin.state,
        effectiveState: "unavailable",
        warning: `entrypoint ${plugin.entrypoint} 与内置插件 ID 不匹配（期望 ${adapter.pluginId}）`,
      });
      continue;
    }
    seenEntrypoints.add(plugin.entrypoint);
    const core = Boolean(adapter.core);
    const effectiveState: WorkbenchRow["effectiveState"] = core
      ? "enabled"
      : (plugin.state === "disabled" ? "disabled" : "enabled");
    rows.push({
      key: plugin.id,
      pluginId: plugin.id,
      label: adapter.label,
      entrypoint: plugin.entrypoint,
      workbench: adapter.workbench,
      core,
      apiState: plugin.state,
      effectiveState,
      warning: null,
    });
  }
  for (const [entrypoint, adapter] of Object.entries(BUILTIN_WORKBENCH_ADAPTERS)) {
    if (seenEntrypoints.has(entrypoint)) continue;
    rows.push({
      key: `missing:${adapter.pluginId}`,
      pluginId: adapter.pluginId,
      label: adapter.label,
      entrypoint,
      workbench: adapter.workbench,
      core: Boolean(adapter.core),
      apiState: "missing",
      effectiveState: "unavailable",
      warning: `内置 Manifest 未返回（entrypoint ${entrypoint}），未加载适配器`,
    });
  }
  const rank = (row: WorkbenchRow): number => {
    if (!row.workbench) return WORKBENCH_ORDER.length;
    return WORKBENCH_ORDER.indexOf(row.workbench);
  };
  rows.sort((left, right) => rank(left) - rank(right) || left.key.localeCompare(right.key));
  return rows;
};

export interface WorkbenchPluginsController {
  state: WorkbenchHostState;
  busyPluginId: string | null;
  toggle: (pluginId: string, enabled: boolean) => Promise<void>;
  refresh: () => void;
}

const errorFromPayload = (
  body: unknown,
  fallbackCode: string,
  fallbackMessage: string,
): {code: string; message: string} => {
  if (body && typeof body === "object") {
    const record = body as {code?: unknown; error?: unknown};
    return {
      code: typeof record.code === "string" && record.code ? record.code : fallbackCode,
      message: typeof record.error === "string" && record.error ? record.error : fallbackMessage,
    };
  }
  return {code: fallbackCode, message: fallbackMessage};
};

export const useWorkbenchPlugins = (projectId: string): WorkbenchPluginsController => {
  const normalizedProjectId = (projectId || "").trim();
  const [state, setState] = useState<WorkbenchHostState>(EMPTY_HOST_STATE);
  const [busyPluginId, setBusyPluginId] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const generationRef = useRef(0);
  const exposedState = useMemo(() => {
    if (state.projectId === normalizedProjectId) return state;
    return normalizedProjectId ? createLoadingHostState(normalizedProjectId) : EMPTY_HOST_STATE;
  }, [state, normalizedProjectId]);

  useEffect(() => {
    generationRef.current += 1;
    const generation = generationRef.current;
    if (!normalizedProjectId) {
      setState(EMPTY_HOST_STATE);
      setBusyPluginId(null);
      return;
    }
    const controller = new AbortController();
    setState(createLoadingHostState(normalizedProjectId));
    setBusyPluginId(null);
    const url = `/api/editor/film/plugins?project_id=${encodeURIComponent(normalizedProjectId)}`;
    fetch(url, {signal: controller.signal, cache: "no-store", credentials: "same-origin"})
      .then(async (response) => {
        let body: unknown = null;
        try {
          body = await response.json();
        } catch {
          body = null;
        }
        if (!response.ok || !body || (body as {ok?: unknown}).ok !== true) {
          throw errorFromPayload(body, "WORKBENCH_API_ERROR", "读取工作台状态失败");
        }
        return body as {plugins?: unknown; diagnostics?: unknown};
      })
      .then((body) => {
        if (generation !== generationRef.current) return;
        setState({
          projectId: normalizedProjectId,
          status: "ready",
          plugins: Array.isArray(body.plugins) ? (body.plugins as PluginEntry[]) : [],
          diagnostics: Array.isArray(body.diagnostics) ? (body.diagnostics as PluginDiagnostic[]) : [],
          error: null,
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (generation !== generationRef.current) return;
        const failure = error as {code?: unknown; message?: unknown};
        setState({
          projectId: normalizedProjectId,
          status: "error",
          plugins: [],
          diagnostics: [],
          error: {
            code: typeof failure?.code === "string" && failure.code ? failure.code : "WORKBENCH_API_ERROR",
            message: typeof failure?.message === "string" && failure.message ? failure.message : "读取工作台状态失败",
          },
        });
      });
    return () => {
      controller.abort();
    };
  }, [normalizedProjectId, reloadToken]);

  const refresh = useCallback(() => {
    setReloadToken((value) => value + 1);
  }, []);

  const toggle = useCallback(async (pluginId: string, enabled: boolean) => {
    const project = normalizedProjectId;
    if (!project) return;
    const generation = generationRef.current;
    setBusyPluginId(pluginId);
    try {
      const response = await fetch("/api/editor/film/plugins", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "same-origin",
        body: JSON.stringify({
          project_id: project,
          plugin_id: pluginId,
          action: enabled ? "enable" : "disable",
        }),
      });
      let body: unknown = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      if (!response.ok || !body || (body as {ok?: unknown}).ok !== true) {
        throw errorFromPayload(body, "WORKBENCH_API_ERROR", "插件状态更新失败");
      }
      if (generation !== generationRef.current) return;
      const payload = body as {plugins?: unknown; diagnostics?: unknown};
      setState({
        projectId: project,
        status: "ready",
        plugins: Array.isArray(payload.plugins) ? (payload.plugins as PluginEntry[]) : [],
        diagnostics: Array.isArray(payload.diagnostics) ? (payload.diagnostics as PluginDiagnostic[]) : [],
        error: null,
      });
    } catch (error: unknown) {
      if (generation !== generationRef.current) return;
      const failure = error as {code?: unknown; message?: unknown};
      setState((previous) => ({
        ...previous,
        error: {
          code: typeof failure?.code === "string" && failure.code ? failure.code : "WORKBENCH_API_ERROR",
          message: typeof failure?.message === "string" && failure.message ? failure.message : "插件状态更新失败",
        },
      }));
    } finally {
      if (generation === generationRef.current) setBusyPluginId(null);
    }
  }, [normalizedProjectId]);

  return {state: exposedState, busyPluginId, toggle, refresh};
};

export interface WorkbenchHostProps {
  state: WorkbenchHostState;
  busyPluginId: string | null;
  onToggle: (pluginId: string, enabled: boolean) => void | Promise<void>;
  onRetry: () => void;
}

export const WorkbenchHost: React.FC<WorkbenchHostProps> = ({
  state,
  busyPluginId,
  onToggle,
  onRetry,
}) => {
  const rows = useMemo(
    () => (state.status === "ready" ? buildWorkbenchRows(state.plugins) : []),
    [state.status, state.plugins],
  );
  const gates = useMemo(() => deriveWorkbenchGates(state), [state]);

  // Legacy Screening UI (FilmStrip / review toolbar / overlay) lives outside
  // the React root; expose the effective gate on the existing Studio panel so
  // CSS can hide only those interaction entry points without touching data.
  useEffect(() => {
    const panel = document.getElementById("film-studio-panel");
    if (!panel) return;
    panel.setAttribute("data-workbench-screening", gates.screening ? "enabled" : "disabled");
    panel.setAttribute("data-workbench-color", gates.color ? "enabled" : "disabled");
    panel.setAttribute("data-workbench-history", gates.history ? "enabled" : "disabled");
  }, [gates.screening, gates.color, gates.history]);

  useEffect(() => () => {
    const panel = document.getElementById("film-studio-panel");
    if (!panel) return;
    panel.removeAttribute("data-workbench-screening");
    panel.removeAttribute("data-workbench-color");
    panel.removeAttribute("data-workbench-history");
  }, []);

  return (
    <section
      id="fs-workbench-host"
      className="fs-inspector-section fs-workbench-host"
      data-workbench-host="true"
      data-workbench-project-id={state.projectId}
      data-workbench-status={state.status}
      aria-label="工作台插件"
    >
      <h4>工作台</h4>
      <p className="fs-inspector-description">
        内置工作台由插件宿主管理启停。禁用只隐藏对应入口，不删除 Grade / Review / History 数据，也不修改 film.html。
      </p>
      {state.status === "idle" ? (
        <p className="fs-inspector-description" data-workbench-idle="true">载入项目后显示工作台状态。</p>
      ) : null}
      {state.status === "loading" ? (
        <p className="fs-inspector-description" data-workbench-loading="true">正在读取工作台状态…</p>
      ) : null}
      {state.error ? (
        <div className="fs-alert fs-visible fs-error" role="alert" data-workbench-error={state.error.code}>
          <span>{state.error.message}</span>
          <button type="button" className="fs-btn" data-workbench-retry="true" onClick={onRetry}>重试</button>
        </div>
      ) : null}
      {state.status === "ready" ? (
        <ul className="fs-workbench-list">
          {rows.map((row) => (
            <li
              key={row.key}
              className="fs-workbench-row"
              data-workbench-id={row.pluginId}
              data-workbench-entrypoint={row.entrypoint}
              data-workbench-state={row.effectiveState}
              data-workbench-api-state={row.apiState}
            >
              <span className="fs-workbench-copy">
                <strong className="fs-workbench-label">{row.label}</strong>
                <span className="fs-workbench-id">{row.pluginId}</span>
                {row.warning ? (
                  <span className="fs-workbench-warning" role="status" data-workbench-unsupported="true">
                    {row.warning}
                  </span>
                ) : null}
              </span>
              {row.core ? (
                <span className="fs-workbench-core" data-workbench-core="true">核心（始终启用）</span>
              ) : row.effectiveState === "unavailable" ? (
                <span className="fs-workbench-unavailable" data-workbench-unavailable="true">不可用</span>
              ) : (
                <button
                  type="button"
                  className="fs-btn"
                  data-workbench-toggle={row.pluginId}
                  aria-pressed={row.effectiveState === "enabled" ? "true" : "false"}
                  disabled={busyPluginId !== null}
                  onClick={() => { void onToggle(row.pluginId, row.effectiveState !== "enabled"); }}
                >
                  {busyPluginId === row.pluginId
                    ? "处理中…"
                    : (row.effectiveState === "enabled" ? "禁用" : "启用")}
                </button>
              )}
            </li>
          ))}
        </ul>
      ) : null}
      {state.status === "ready" && state.diagnostics.length > 0 ? (
        <div className="fs-workbench-diagnostics" data-workbench-diagnostics="true">
          {state.diagnostics.map((diagnostic, index) => (
            <p
              key={`${diagnostic.code || "diagnostic"}-${index}`}
              className="fs-inspector-description"
              data-workbench-diagnostic-code={diagnostic.code || "UNKNOWN"}
            >
              {diagnostic.plugin_id || diagnostic.source || "manifest"}
              ：{diagnostic.code || "UNKNOWN"} · {diagnostic.reason || "未提供原因"}
            </p>
          ))}
        </div>
      ) : null}
    </section>
  );
};

export const WorkbenchGate: React.FC<{
  workbench: Exclude<WorkbenchName, "edit">;
  label: string;
  children: React.ReactNode;
}> = ({workbench, label, children}) => {
  const gates = useWorkbenchGates();
  if (gates[workbench]) return <>{children}</>;
  return (
    <section
      className="fs-inspector-section fs-workbench-disabled"
      data-workbench-disabled={workbench}
      aria-label={`${label} 已禁用`}
    >
      <h4>{label}（已禁用）</h4>
      <p className="fs-inspector-description">
        {label} 工作台已在本项目禁用。已有数据保持不变，不会修改 film.html；可在“工作台”面板重新启用。
      </p>
    </section>
  );
};

export default WorkbenchHost;
