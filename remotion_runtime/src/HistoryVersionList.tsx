import {useEffect, useRef, useState, type CSSProperties} from "react";

/**
 * Read-only Project History version list for Video Director Studio.
 *
 * Data source: GET /api/editor/film/history/versions?project_id=...
 * This component never writes history, never selects a version on its own,
 * and never edits FilmDocument. Selection is fully controlled by the parent
 * through `selectedVersionId` / `onSelectVersion`.
 */

export type HistoryVersionRow = {
  version_id: string;
  parents: string[];
  label: string | null;
  film_revision: string | null;
  entry_count: number;
  total_bytes: number | null;
  closure_status: string | null;
  is_head: boolean;
};

export type HistoryVersionStatus = "READY" | "UNINITIALIZED";

export type HistoryVersionsResponse = {
  ok: true;
  project_id: string;
  status: HistoryVersionStatus;
  versions: HistoryVersionRow[];
};

export type HistoryVersionListProps = {
  projectId: string;
  apiBase?: string;
  selectedVersionId?: string | null;
  onSelectVersion?: (versionId: string, row: HistoryVersionRow) => void;
  fetchImpl?: typeof fetch;
  refreshToken?: number | string;
};

type LoadState =
  | {kind: "loading"}
  | {kind: "ready"; key: string; status: HistoryVersionStatus; versions: HistoryVersionRow[]}
  | {kind: "error"; key: string; code: string; message: string};

const requestKey = (
  projectId: string,
  apiBase: string | undefined,
  refreshToken: number | string | undefined,
): string => `${projectId.trim()}\u0000${apiBase ?? ""}\u0000${String(refreshToken ?? "")}`;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === "object" && !Array.isArray(value);

const isNullableString = (value: unknown): value is string | null =>
  value === null || typeof value === "string";

const isHistoryVersionRow = (value: unknown): value is HistoryVersionRow => {
  if (!isRecord(value)) return false;
  return (
    typeof value.version_id === "string" &&
    value.version_id.length > 0 &&
    Array.isArray(value.parents) &&
    value.parents.every((parent) => typeof parent === "string") &&
    isNullableString(value.label) &&
    isNullableString(value.film_revision) &&
    typeof value.entry_count === "number" &&
    Number.isFinite(value.entry_count) &&
    value.entry_count >= 0 &&
    (value.total_bytes === null ||
      (typeof value.total_bytes === "number" &&
        Number.isFinite(value.total_bytes) &&
        value.total_bytes >= 0)) &&
    isNullableString(value.closure_status) &&
    typeof value.is_head === "boolean"
  );
};

const extractError = (payload: unknown): {code: string; message: string} => {
  if (!isRecord(payload)) return {code: "", message: ""};
  const code = typeof payload.code === "string" ? payload.code.trim() : "";
  const rawMessage = payload.error ?? payload.message;
  const message = typeof rawMessage === "string" ? rawMessage.trim() : "";
  return {code, message};
};

const formatBytes = (value: number | null): string => {
  if (value === null || !Number.isFinite(value)) return "—";
  if (value < 1024) return `${value} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let size = value;
  let unit = -1;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(size >= 10 ? 1 : 2)} ${units[unit]}`;
};

const shortId = (value: string): string =>
  value.length > 8 ? `${value.slice(0, 8)}…` : value;

const isAbortError = (error: unknown): boolean =>
  !!error && typeof error === "object" &&
  (error as {name?: unknown}).name === "AbortError";

const panelStyle: CSSProperties = {
  display: "grid",
  gap: "6px",
  padding: "8px",
  border: "1px solid #3f3f46",
  borderRadius: "8px",
  background: "#18181b",
  color: "#e4e4e7",
  fontSize: "12px",
  lineHeight: 1.4,
};

const listStyle: CSSProperties = {
  display: "grid",
  gap: "4px",
  listStyle: "none",
  margin: 0,
  padding: 0,
};

const metaStyle: CSSProperties = {
  display: "flex",
  flexWrap: "wrap",
  gap: "4px 10px",
  color: "#a1a1aa",
  fontSize: "11px",
};

const itemButtonStyle = (selected: boolean): CSSProperties => ({
  display: "block",
  width: "100%",
  padding: "6px 8px",
  border: `1px solid ${selected ? "#f59e0b" : "#3f3f46"}`,
  borderRadius: "6px",
  background: selected ? "#27272a" : "#1f1f23",
  color: "inherit",
  font: "inherit",
  textAlign: "left",
  cursor: "pointer",
});

const badgeStyle: CSSProperties = {
  display: "inline-block",
  padding: "0 5px",
  borderRadius: "9999px",
  border: "1px solid #52525b",
  background: "#27272a",
  color: "#fbbf24",
  fontSize: "10px",
  fontWeight: 600,
};

const errorStyle: CSSProperties = {
  display: "grid",
  gap: "2px",
  padding: "6px 8px",
  border: "1px solid #7f1d1d",
  borderRadius: "6px",
  background: "#2a1215",
  color: "#fecaca",
};

const emptyStyle: CSSProperties = {
  padding: "6px 8px",
  border: "1px dashed #3f3f46",
  borderRadius: "6px",
  color: "#a1a1aa",
};

export function HistoryVersionList({
  projectId,
  apiBase,
  selectedVersionId,
  onSelectVersion,
  fetchImpl,
  refreshToken,
}: HistoryVersionListProps) {
  const [state, setState] = useState<LoadState>({kind: "loading"});
  const fetchImplRef = useRef(fetchImpl);
  fetchImplRef.current = fetchImpl;

  useEffect(() => {
    const project = projectId.trim();
    const key = requestKey(projectId, apiBase, refreshToken);
    if (!project) {
      setState({
        kind: "error",
        key,
        code: "MISSING_PROJECT_ID",
        message: "未提供 projectId，无法读取历史版本。",
      });
      return;
    }

    const controller = new AbortController();
    let active = true;
    const fetchFn: typeof fetch = fetchImplRef.current ?? fetch;
    const base = (apiBase ?? "").replace(/\/+$/, "");
    const url = `${base}/api/editor/film/history/versions?project_id=${encodeURIComponent(project)}`;

    setState({kind: "loading"});

    void (async () => {
      let response: Response;
      try {
        response = await fetchFn(url, {
          method: "GET",
          headers: {Accept: "application/json"},
          signal: controller.signal,
        });
      } catch (error) {
        if (!active || controller.signal.aborted || isAbortError(error)) return;
        setState({
          kind: "error",
          key,
          code: "NETWORK_ERROR",
          message: `历史版本请求失败：${error instanceof Error ? error.message : String(error)}`,
        });
        return;
      }

      let payload: unknown = null;
      let parsed = true;
      try {
        payload = await response.json();
      } catch {
        parsed = false;
      }
      if (!active || controller.signal.aborted) return;

      if (!response.ok) {
        const detail = extractError(parsed ? payload : null);
        const httpStatus = `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ""}`;
        setState({
          kind: "error",
          key,
          code: detail.code || `HTTP_${response.status}`,
          message: detail.message || httpStatus,
        });
        return;
      }

      if (!parsed || !isRecord(payload)) {
        setState({
          kind: "error",
          key,
          code: "INVALID_RESPONSE",
          message: "历史版本响应不是有效的 JSON 对象。",
        });
        return;
      }

      if (payload.ok === false) {
        const detail = extractError(payload);
        setState({
          kind: "error",
          key,
          code: detail.code || "HISTORY_REQUEST_FAILED",
          message: detail.message || "历史版本 API 返回失败。",
        });
        return;
      }

      if (payload.ok !== true) {
        setState({
          kind: "error",
          key,
          code: "INVALID_RESPONSE",
          message: "历史版本响应缺少 ok:true。",
        });
        return;
      }

      if (typeof payload.project_id !== "string" || payload.project_id !== project) {
        setState({
          kind: "error",
          key,
          code: "PROJECT_MISMATCH",
          message: `历史版本响应的 project_id 与请求不一致（请求 ${project}）。`,
        });
        return;
      }

      const status = payload.status;
      if (status !== "READY" && status !== "UNINITIALIZED") {
        setState({
          kind: "error",
          key,
          code: "INVALID_RESPONSE",
          message: `历史版本响应包含未知状态：${String(status)}。`,
        });
        return;
      }

      const versions = payload.versions;
      if (!Array.isArray(versions)) {
        setState({
          kind: "error",
          key,
          code: "INVALID_RESPONSE",
          message: "历史版本响应缺少 versions 数组。",
        });
        return;
      }

      const invalidIndex = versions.findIndex((row) => !isHistoryVersionRow(row));
      if (invalidIndex !== -1) {
        setState({
          kind: "error",
          key,
          code: "INVALID_RESPONSE",
          message: `历史版本响应第 ${invalidIndex + 1} 行字段不完整或类型无效。`,
        });
        return;
      }

      if (status === "UNINITIALIZED" && versions.length > 0) {
        setState({
          kind: "error",
          key,
          code: "INVALID_RESPONSE",
          message: "历史版本响应状态为 UNINITIALIZED，却包含版本记录。",
        });
        return;
      }

      setState({
        kind: "ready",
        key,
        status,
        versions: versions as HistoryVersionRow[],
      });
    })();

    return () => {
      active = false;
      controller.abort();
    };
  }, [projectId, apiBase, refreshToken]);

  const currentKey = requestKey(projectId, apiBase, refreshToken);
  const view: LoadState =
    state.kind !== "loading" && state.key !== currentKey
      ? {kind: "loading"}
      : state;

  const statusText = (() => {
    if (view.kind === "loading") return "正在读取历史版本…";
    if (view.kind === "error") return `读取历史版本失败：${view.code}`;
    if (view.status === "UNINITIALIZED") return "历史尚未初始化。";
    return `已载入 ${view.versions.length} 个历史版本。`;
  })();

  const summaryStatus = view.kind === "ready" ? view.status : view.kind;

  return (
    <section
      data-testid="history-version-list"
      data-history-status={summaryStatus}
      aria-label="历史版本列表"
      className="grid gap-1.5 rounded-lg border border-zinc-700 bg-zinc-900 p-2 text-xs text-zinc-200"
      style={panelStyle}
    >
      <header className="flex items-center justify-between gap-2">
        <h4 className="m-0 text-xs font-semibold">历史版本</h4>
        {view.kind === "ready" && view.status === "READY" ? (
          <span className="text-[11px] text-zinc-400">
            {view.versions.length} 个版本
          </span>
        ) : null}
      </header>

      <p
        data-testid="history-version-status"
        data-history-status={summaryStatus}
        role="status"
        aria-live="polite"
        className="m-0 text-[11px] text-zinc-400"
      >
        {statusText}
      </p>

      {view.kind === "loading" ? (
        <div className="text-[11px] text-zinc-400" aria-busy="true">
          正在读取…
        </div>
      ) : null}

      {view.kind === "error" ? (
        <div
          data-testid="history-version-error"
          data-error-code={view.code}
          role="alert"
          className="grid gap-0.5 rounded-md border border-red-900 bg-red-950/40 px-2 py-1.5 text-red-200"
          style={errorStyle}
        >
          <code className="font-mono text-[11px] font-semibold">{view.code}</code>
          <span>{view.message}</span>
        </div>
      ) : null}

      {view.kind === "ready" && view.versions.length === 0 ? (
        <div
          data-testid="history-version-empty"
          className="rounded-md border border-dashed border-zinc-700 px-2 py-1.5 text-[11px] text-zinc-400"
          style={emptyStyle}
        >
          {view.status === "UNINITIALIZED"
            ? "历史尚未初始化：该项目还没有保存任何版本。"
            : "历史已初始化，但还没有保存的版本。"}
        </div>
      ) : null}

      {view.kind === "ready" && view.versions.length > 0 ? (
        <ul className="grid gap-1" style={listStyle}>
          {view.versions.map((row) => {
            const selected = selectedVersionId != null &&
              selectedVersionId === row.version_id;
            return (
              <li
                key={row.version_id}
                data-testid={`history-version-item-${row.version_id}`}
                data-selected={selected ? "true" : "false"}
                data-is-head={row.is_head ? "true" : "false"}
                className="block"
              >
                <button
                  type="button"
                  data-testid={`history-version-select-${row.version_id}`}
                  data-selected={selected ? "true" : "false"}
                  aria-pressed={selected}
                  aria-label={`选择版本 ${row.version_id}${row.label ? `（${row.label}）` : ""}${row.is_head ? "，当前 HEAD" : ""}`}
                  title={row.version_id}
                  className="block w-full rounded-md border border-zinc-700 bg-zinc-800 px-2 py-1.5 text-left text-xs text-zinc-200"
                  style={itemButtonStyle(selected)}
                  onClick={() => onSelectVersion?.(row.version_id, row)}
                >
                  <span className="flex flex-wrap items-center gap-1.5">
                    <code
                      className="font-mono text-[11px] text-zinc-100"
                      title={row.version_id}
                    >
                      {shortId(row.version_id)}
                    </code>
                    {row.is_head ? (
                      <span
                        className="inline-block rounded-full border border-zinc-600 bg-zinc-800 px-1.5 text-[10px] font-semibold text-amber-300"
                        style={badgeStyle}
                      >
                        HEAD
                      </span>
                    ) : null}
                    {row.label ? (
                      <span className="font-medium text-zinc-100">{row.label}</span>
                    ) : null}
                    {selected ? (
                      <span className="text-[10px] text-amber-300">已选</span>
                    ) : null}
                  </span>
                  <span className="mt-0.5 flex flex-wrap gap-x-2.5 gap-y-0.5 text-[11px] text-zinc-400" style={metaStyle}>
                    <span>
                      revision{" "}
                      <code
                        className="font-mono"
                        title={row.film_revision ?? undefined}
                      >
                        {row.film_revision ? shortId(row.film_revision) : "—"}
                      </code>
                    </span>
                    <span>
                      closure{" "}
                      <span className="text-zinc-300">
                        {row.closure_status ?? "—"}
                      </span>
                    </span>
                    <span>{row.entry_count} 项</span>
                    <span>{formatBytes(row.total_bytes)}</span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}

export default HistoryVersionList;
