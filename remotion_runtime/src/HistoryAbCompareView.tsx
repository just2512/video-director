import {useCallback, useEffect, useRef, useState, type CSSProperties} from "react";

/**
 * Read-only historical A/B compare view for Video Director Studio.
 *
 * Data source:
 *   GET  /api/editor/film/history/versions?project_id=...
 *   POST /api/editor/film/history/compare {project_id, version_a, version_b, time}
 *
 * The two panes render ONLY the historical PNG bytes returned by the compare
 * API (images.base.image.data_url / images.target.image.data_url). The live
 * Program Monitor image is never used as historical evidence, and this
 * component never writes FilmDocument or Project History.
 */

export type HistoryAbVersionRow = {
  version_id: string;
  parents?: string[];
  label?: string | null;
  film_revision?: string | null;
  entry_count?: number;
  total_bytes?: number | null;
  closure_status?: string | null;
  is_head?: boolean;
};

export type HistoryAbImage = {
  mime_type: string;
  sha256: string;
  byte_length: number;
  data_url: string;
};

export type HistoryAbResource = {
  src?: string;
  sha256?: string;
  size_bytes?: number;
  [key: string]: unknown;
};

export type HistoryAbSnapshot = {
  project_id?: string;
  version_id?: string;
  resources?: HistoryAbResource[];
  [key: string]: unknown;
};

export type HistoryAbActiveClip = {
  clip_id: string;
  kind: string;
  title?: string | null;
};

export type HistoryAbSide = {
  version_id?: string;
  status?: "READY" | "BLOCKED" | string;
  code?: string;
  error?: string | null;
  revision?: string | null;
  source?: string;
  provenance?: string;
  time?: number | null;
  image?: HistoryAbImage | null;
  resource_snapshot?: HistoryAbSnapshot | null;
  active_clip_id?: string | null;
  active_clips?: HistoryAbActiveClip[];
  determinism_status?: string | null;
  snapshot_code?: string | null;
  ref?: string | null;
  image_withheld?: boolean;
};

export type HistoryAbImages = {
  schema?: string;
  status: "READY" | "BLOCKED" | "NOT_APPLICABLE" | string;
  code?: string;
  reason?: string;
  time_seconds?: number;
  base?: HistoryAbSide | null;
  target?: HistoryAbSide | null;
};

export type HistoryAbReason = {
  code?: string;
  message?: string;
  [key: string]: unknown;
};

export type HistoryAbCompareResponse = {
  ok: true;
  project_id?: string;
  status: "COMPARABLE" | "NOT_COMPARABLE" | string;
  comparable?: boolean;
  time_seconds?: number;
  reasons?: HistoryAbReason[];
  mapping?: unknown[];
  images?: HistoryAbImages;
};

export type HistoryAbCompareViewProps = {
  projectId: string;
  apiBase?: string;
  versions?: HistoryAbVersionRow[];
  initialVersionA?: string | null;
  initialVersionB?: string | null;
  initialTime?: number;
  fetchImpl?: typeof fetch;
  onSelectionChange?: (state: {
    versionA: string | null;
    versionB: string | null;
    time: number;
  }) => void;
};

type VersionsState =
  | {kind: "loading"}
  | {kind: "ready"; versions: HistoryAbVersionRow[]}
  | {kind: "error"; code: string; message: string};

type CompareError = {
  kind: "error";
  code: string;
  message: string;
  images?: HistoryAbImages | null;
};

type CompareResult = {
  kind: "result";
  payload: HistoryAbCompareResponse;
};

type CompareState = {kind: "idle"} | {kind: "loading"} | CompareResult | CompareError;

const panelStyle: CSSProperties = {
  display: "grid",
  gap: "8px",
  border: "1px solid #3f3f46",
  borderRadius: "8px",
  background: "#18181b",
  color: "#e4e4e7",
  padding: "8px",
  fontSize: "12px",
};

const sidePanelStyle: CSSProperties = {
  display: "grid",
  gap: "6px",
  border: "1px solid #3f3f46",
  borderRadius: "6px",
  background: "#111113",
  padding: "6px",
  minWidth: 0,
};

const imageStyle: CSSProperties = {
  display: "block",
  width: "100%",
  height: "auto",
  border: "1px solid #3f3f46",
  borderRadius: "4px",
  background: "#000",
};

const errorStyle: CSSProperties = {
  display: "grid",
  gap: "4px",
  padding: "6px 8px",
  border: "1px solid #7f1d1d",
  borderRadius: "6px",
  background: "#2a1215",
  color: "#fecaca",
};

const blockedStyle: CSSProperties = {
  display: "grid",
  gap: "4px",
  padding: "6px 8px",
  border: "1px solid #92400e",
  borderRadius: "6px",
  background: "#26180a",
  color: "#fde68a",
};

const statusStyle: CSSProperties = {
  display: "flex",
  flexWrap: "wrap",
  alignItems: "center",
  gap: "6px",
  fontSize: "11px",
};

const shortId = (value: string | null | undefined): string => {
  if (!value) return "—";
  return value.length > 12 ? `${value.slice(0, 12)}…` : value;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const isAbortError = (error: unknown): boolean =>
  isRecord(error) && error.name === "AbortError";

const isHistoryAbVersionRow = (value: unknown): value is HistoryAbVersionRow =>
  isRecord(value) && typeof value.version_id === "string" && value.version_id.length > 0;

const extractError = (payload: unknown): {code: string; message: string; images?: HistoryAbImages | null} => {
  if (!isRecord(payload)) return {code: "", message: ""};
  const code = typeof payload.code === "string" ? payload.code : "";
  const message =
    typeof payload.error === "string"
      ? payload.error
      : typeof payload.message === "string"
        ? payload.message
        : "";
  const images = isRecord(payload.images) ? (payload.images as HistoryAbImages) : null;
  return {code, message, images};
};

const formatBytes = (value: number | null | undefined): string => {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(2)} MB`;
};

const parseTimeInput = (raw: string): {ok: true; value: number} | {ok: false; message: string} => {
  const trimmed = raw.trim();
  if (!trimmed) return {ok: false, message: "请输入比较时间（秒）。"};
  if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(trimmed)) {
    return {ok: false, message: "比较时间必须是有限数字（秒）。"};
  }
  const value = Number(trimmed);
  if (!Number.isFinite(value)) {
    return {ok: false, message: "比较时间必须是有限数字（秒）。"};
  }
  if (value < 0) {
    return {ok: false, message: "比较时间不能为负数。"};
  }
  return {ok: true, value};
};

const SidePanel: React.FC<{
  side: "base" | "target";
  label: string;
  versionId: string;
  data: HistoryAbSide | null | undefined;
  compareTime: number | null;
}> = ({side, label, versionId, data, compareTime}) => {
  const prefix = side === "base" ? "history-ab-base" : "history-ab-target";
  const status = data?.status ?? "BLOCKED";
  const image = data?.image;
  const hasImage = status === "READY" && isRecord(image)
    && typeof image.data_url === "string" && image.data_url.startsWith("data:image/");
  const imageSrc = hasImage ? image.data_url : null;
  const resolvedVersion = data?.version_id || versionId || null;
  const activeClips = Array.isArray(data?.active_clips) ? data.active_clips : [];
  const resources = Array.isArray(data?.resource_snapshot?.resources)
    ? data.resource_snapshot?.resources ?? []
    : [];
  return (
    <div data-testid={`${prefix}-panel`} style={sidePanelStyle}>
      <strong className="text-[11px] text-zinc-100">
        {label} · 历史版本 {shortId(resolvedVersion)}
      </strong>
      {hasImage && imageSrc ? (
        <img
          data-testid={`${prefix}-image`}
          src={imageSrc}
          alt={`历史版本 ${label} 画面（${resolvedVersion ?? ""}，${compareTime ?? data?.time ?? 0}s）`}
          style={imageStyle}
        />
      ) : (
        <div data-testid={`${prefix}-blocked`} style={blockedStyle}>
          <span>无法显示历史 {label} 画面：{data?.code || "IMAGE_UNAVAILABLE"}</span>
          {data?.error ? <span>{data.error}</span> : null}
          {data?.snapshot_code ? <span>snapshot_code: {data.snapshot_code}</span> : null}
          {data?.ref ? <span>ref: {data.ref}</span> : null}
        </div>
      )}
      <dl data-testid={`${prefix}-provenance`} className="grid gap-0.5 text-[11px] text-zinc-400">
        <div>
          <dt className="inline text-zinc-500">version: </dt>
          <dd className="inline font-mono" title={resolvedVersion ?? undefined}>
            {resolvedVersion ?? "—"}
          </dd>
        </div>
        <div>
          <dt className="inline text-zinc-500">revision: </dt>
          <dd className="inline font-mono" title={data?.revision ?? undefined}>
            {data?.revision ? shortId(data.revision) : "—"}
          </dd>
        </div>
        <div>
          <dt className="inline text-zinc-500">source: </dt>
          <dd className="inline">{data?.source || data?.provenance || "history"}</dd>
        </div>
        <div>
          <dt className="inline text-zinc-500">sha256: </dt>
          <dd className="inline font-mono" title={image?.sha256}>
            {image?.sha256 ? shortId(image.sha256) : "—"}
          </dd>
        </div>
        <div>
          <dt className="inline text-zinc-500">status: </dt>
          <dd className="inline">{status}{data?.code ? ` (${data.code})` : ""}</dd>
        </div>
        <div>
          <dt className="inline text-zinc-500">active clips: </dt>
          <dd className="inline">
            {activeClips.length
              ? activeClips.map((clip) => `${clip.clip_id}${clip.title ? `「${clip.title}」` : ""}`).join(", ")
              : "—"}
          </dd>
        </div>
        <div>
          <dt className="inline text-zinc-500">resources: </dt>
          <dd className="inline">{resources.length}</dd>
        </div>
      </dl>
    </div>
  );
};

const BlockedSideSummary: React.FC<{side: "base" | "target"; label: string; data: HistoryAbSide | null | undefined}> = ({
  side,
  label,
  data,
}) => {
  if (!data) return null;
  const prefix = side === "base" ? "history-ab-base" : "history-ab-target";
  return (
    <div data-testid={`${prefix}-panel`} style={blockedStyle}>
      <strong>{label}：{data.status || "BLOCKED"}{data.code ? ` (${data.code})` : ""}</strong>
      <span className="font-mono text-[11px]" title={data.version_id}>{data.version_id ?? "—"}</span>
      {data.error ? <span>{data.error}</span> : null}
      {data.snapshot_code ? <span>snapshot_code: {data.snapshot_code}</span> : null}
      {data.ref ? <span>ref: {data.ref}</span> : null}
      <span data-testid={`${prefix}-provenance`} className="text-[11px] text-zinc-400">
        image withheld: {data.image ? "no" : "yes"}
      </span>
    </div>
  );
};

export function HistoryAbCompareView({
  projectId,
  apiBase,
  versions: versionsProp,
  initialVersionA,
  initialVersionB,
  initialTime,
  fetchImpl,
  onSelectionChange,
}: HistoryAbCompareViewProps) {
  const [versionsState, setVersionsState] = useState<VersionsState>(() =>
    versionsProp
      ? {kind: "ready", versions: versionsProp}
      : {kind: "loading"},
  );
  const [versionA, setVersionA] = useState<string>(initialVersionA ?? "");
  const [versionB, setVersionB] = useState<string>(initialVersionB ?? "");
  const [timeText, setTimeText] = useState<string>(
    typeof initialTime === "number" && Number.isFinite(initialTime) ? String(initialTime) : "0",
  );
  const [compareState, setCompareState] = useState<CompareState>({kind: "idle"});
  const fetchImplRef = useRef(fetchImpl);
  fetchImplRef.current = fetchImpl;
  const abortRef = useRef<AbortController | null>(null);
  const requestSeqRef = useRef(0);

  // Single invalidation entry: abort in-flight compare, drop stale responses,
  // and clear any previously shown A/B images/provenance/error/result.
  const invalidateCompare = useCallback((): void => {
    abortRef.current?.abort();
    abortRef.current = null;
    requestSeqRef.current += 1;
    setCompareState({kind: "idle"});
  }, []);

  useEffect(() => {
    invalidateCompare();
    if (initialVersionA !== undefined) setVersionA(initialVersionA ?? "");
  }, [initialVersionA, invalidateCompare]);
  useEffect(() => {
    invalidateCompare();
    if (initialVersionB !== undefined) setVersionB(initialVersionB ?? "");
  }, [initialVersionB, invalidateCompare]);
  useEffect(() => {
    invalidateCompare();
    if (typeof initialTime === "number" && Number.isFinite(initialTime)) {
      setTimeText(String(initialTime));
    }
  }, [initialTime, invalidateCompare]);

  useEffect(() => {
    invalidateCompare();
  }, [projectId, apiBase, invalidateCompare]);

  useEffect(() => {
    if (versionsProp) {
      setVersionsState({kind: "ready", versions: versionsProp});
      return;
    }
    const project = projectId.trim();
    if (!project) {
      setVersionsState({
        kind: "error",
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
    setVersionsState({kind: "loading"});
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
        setVersionsState({
          kind: "error",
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
      if (!response.ok || !parsed || !isRecord(payload) || payload.ok !== true) {
        const detail = extractError(parsed ? payload : null);
        setVersionsState({
          kind: "error",
          code: detail.code || `HTTP_${response.status}`,
          message: detail.message || `历史版本请求失败：HTTP ${response.status}`,
        });
        return;
      }
      if (!Array.isArray(payload.versions) || !payload.versions.every(isHistoryAbVersionRow)) {
        setVersionsState({
          kind: "error",
          code: "INVALID_RESPONSE",
          message: "历史版本响应缺少有效的 versions 数组。",
        });
        return;
      }
      setVersionsState({kind: "ready", versions: payload.versions as HistoryAbVersionRow[]});
    })();
    return () => {
      active = false;
      controller.abort();
    };
  }, [projectId, apiBase, versionsProp]);

  useEffect(() => () => {
    abortRef.current?.abort();
  }, []);

  const notifySelection = (nextA: string, nextB: string, nextTime: number): void => {
    if (!onSelectionChange) return;
    onSelectionChange({
      versionA: nextA || null,
      versionB: nextB || null,
      time: Number.isFinite(nextTime) ? nextTime : 0,
    });
  };

  const handleVersionAChange = (value: string): void => {
    invalidateCompare();
    setVersionA(value);
    const parsed = parseTimeInput(timeText);
    notifySelection(value, versionB, parsed.ok ? parsed.value : 0);
  };
  const handleVersionBChange = (value: string): void => {
    invalidateCompare();
    setVersionB(value);
    const parsed = parseTimeInput(timeText);
    notifySelection(versionA, value, parsed.ok ? parsed.value : 0);
  };
  const handleTimeChange = (value: string): void => {
    invalidateCompare();
    setTimeText(value);
    const parsed = parseTimeInput(value);
    notifySelection(versionA, versionB, parsed.ok ? parsed.value : 0);
  };

  const submitCompare = (): void => {
    invalidateCompare();
    const project = projectId.trim();
    if (!project) {
      setCompareState({kind: "error", code: "MISSING_PROJECT_ID", message: "未提供 projectId，无法比较历史版本。"});
      return;
    }
    if (!versionA || !versionB) {
      setCompareState({kind: "error", code: "VERSION_REQUIRED", message: "请选择历史版本 A 和 B 后再比较。"});
      return;
    }
    const parsedTime = parseTimeInput(timeText);
    if (!parsedTime.ok) {
      setCompareState({kind: "error", code: "INVALID_COMPARE_TIME", message: parsedTime.message});
      return;
    }
    const controller = new AbortController();
    abortRef.current = controller;
    const sequence = ++requestSeqRef.current;
    const fetchFn: typeof fetch = fetchImplRef.current ?? fetch;
    const base = (apiBase ?? "").replace(/\/+$/, "");
    const url = `${base}/api/editor/film/history/compare`;
    setCompareState({kind: "loading"});
    void (async () => {
      let response: Response;
      try {
        response = await fetchFn(url, {
          method: "POST",
          headers: {"Content-Type": "application/json", Accept: "application/json"},
          body: JSON.stringify({
            project_id: project,
            version_a: versionA,
            version_b: versionB,
            time: parsedTime.value,
          }),
          signal: controller.signal,
        });
      } catch (error) {
        if (controller.signal.aborted || isAbortError(error) || sequence !== requestSeqRef.current) return;
        setCompareState({
          kind: "error",
          code: "NETWORK_ERROR",
          message: `历史 A/B 比较请求失败：${error instanceof Error ? error.message : String(error)}`,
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
      if (controller.signal.aborted || sequence !== requestSeqRef.current) return;
      if (!parsed || !isRecord(payload)) {
        setCompareState({
          kind: "error",
          code: "INVALID_RESPONSE",
          message: `历史 A/B 比较响应不是有效 JSON（HTTP ${response.status}）。`,
        });
        return;
      }
      if (!response.ok || payload.ok !== true) {
        const detail = extractError(payload);
        setCompareState({
          kind: "error",
          code: detail.code || `HTTP_${response.status}`,
          message: detail.message || `历史 A/B 比较失败：HTTP ${response.status}`,
          images: detail.images,
        });
        return;
      }
      if (!isRecord(payload.images) || typeof payload.images.status !== "string") {
        setCompareState({
          kind: "error",
          code: "INVALID_RESPONSE",
          message: "历史 A/B 比较响应缺少有效的 images 对象。",
        });
        return;
      }
      setCompareState({kind: "result", payload: payload as unknown as HistoryAbCompareResponse});
    })();
  };

  const readyVersions = versionsState.kind === "ready" ? versionsState.versions : [];
  const busy = compareState.kind === "loading";
  const result = compareState.kind === "result" ? compareState.payload : null;
  const errorState = compareState.kind === "error" ? compareState : null;
  const images = result?.images ?? null;
  const reasons = Array.isArray(result?.reasons) ? result.reasons : [];
  const compareTime = typeof result?.time_seconds === "number" ? result.time_seconds : null;

  return (
    <section
      data-testid="history-ab-compare-view"
      data-history-ab-status={compareState.kind}
      aria-label="历史版本 A/B 比较"
      style={panelStyle}
      className="grid gap-2 rounded-lg border border-zinc-700 bg-zinc-900 p-2 text-xs text-zinc-200"
    >
      <header className="flex flex-wrap items-center gap-2">
        <strong className="text-[12px] text-zinc-100">历史版本 A/B 比较</strong>
        <span className="text-[11px] text-zinc-400">只显示历史快照画面，不使用实时节目监视器画面</span>
      </header>

      {!versionsProp ? (
        <div className="text-[11px] text-zinc-400">
          {versionsState.kind === "loading" ? "正在读取历史版本…" : null}
          {versionsState.kind === "error" ? (
            <span style={errorStyle}>读取历史版本失败：{versionsState.code} {versionsState.message}</span>
          ) : null}
          {versionsState.kind === "ready" ? `已载入 ${versionsState.versions.length} 个历史版本。` : null}
        </div>
      ) : null}

      <div className="grid grid-cols-2 gap-2">
        <label className="grid gap-1 text-[11px] text-zinc-400">
          历史版本 A
          <select
            data-testid="history-ab-version-a"
            value={versionA}
            onChange={(event) => handleVersionAChange(event.target.value)}
            className="rounded border border-zinc-700 bg-zinc-800 px-1.5 py-1 text-xs text-zinc-100"
          >
            <option value="">选择版本 A</option>
            {readyVersions.map((row) => (
              <option key={row.version_id} value={row.version_id}>
                {shortId(row.version_id)}{row.label ? ` · ${row.label}` : ""}{row.is_head ? " · HEAD" : ""}
              </option>
            ))}
          </select>
        </label>
        <label className="grid gap-1 text-[11px] text-zinc-400">
          历史版本 B
          <select
            data-testid="history-ab-version-b"
            value={versionB}
            onChange={(event) => handleVersionBChange(event.target.value)}
            className="rounded border border-zinc-700 bg-zinc-800 px-1.5 py-1 text-xs text-zinc-100"
          >
            <option value="">选择版本 B</option>
            {readyVersions.map((row) => (
              <option key={row.version_id} value={row.version_id}>
                {shortId(row.version_id)}{row.label ? ` · ${row.label}` : ""}{row.is_head ? " · HEAD" : ""}
              </option>
            ))}
          </select>
        </label>
      </div>

      <div className="flex flex-wrap items-end gap-2">
        <label className="grid gap-1 text-[11px] text-zinc-400">
          比较时间（秒）
          <input
            data-testid="history-ab-time"
            type="number"
            min={0}
            step={0.001}
            value={timeText}
            onChange={(event) => handleTimeChange(event.target.value)}
            className="w-28 rounded border border-zinc-700 bg-zinc-800 px-1.5 py-1 text-xs text-zinc-100"
          />
        </label>
        <button
          type="button"
          data-testid="history-ab-submit"
          disabled={busy}
          onClick={submitCompare}
          className="rounded border border-amber-600 bg-amber-700 px-2.5 py-1 text-xs font-semibold text-white disabled:opacity-50"
        >
          {busy ? "比较中…" : "比较 A/B"}
        </button>
      </div>

      <div data-testid="history-ab-status" style={statusStyle}>
        {compareState.kind === "idle" ? <span>尚未比较。</span> : null}
        {busy ? <span>正在请求历史 A/B 比较…</span> : null}
        {result ? (
          <>
            <span>映射：{result.status}{result.comparable === false ? "（不可直接比较）" : ""}</span>
            <span>images：{images?.status || "UNKNOWN"}{images?.code ? ` (${images.code})` : ""}</span>
            {compareTime !== null ? <span>time={compareTime}s</span> : null}
          </>
        ) : null}
        {errorState ? <span>FAILED {errorState.code}</span> : null}
      </div>

      {errorState ? (
        <div data-testid="history-ab-error" style={errorStyle}>
          <strong>比较失败：{errorState.code}</strong>
          {errorState.message ? <span>{errorState.message}</span> : null}
          {errorState.images ? (
            <div className="grid grid-cols-2 gap-2">
              <BlockedSideSummary side="base" label="A" data={errorState.images.base} />
              <BlockedSideSummary side="target" label="B" data={errorState.images.target} />
            </div>
          ) : null}
        </div>
      ) : null}

      {result && !errorState ? (
        <div className="grid gap-2">
          {images?.status === "READY" ? (
            <div className="grid grid-cols-2 gap-2">
              <SidePanel
                side="base"
                label="A"
                versionId={versionA}
                data={images.base}
                compareTime={compareTime}
              />
              <SidePanel
                side="target"
                label="B"
                versionId={versionB}
                data={images.target}
                compareTime={compareTime}
              />
            </div>
          ) : images?.status === "BLOCKED" ? (
            <div className="grid gap-2">
              <div style={blockedStyle}>
                <strong>历史画面被阻止：{images.code || "BLOCKED"}</strong>
                {images.reason ? <span>{images.reason}</span> : null}
              </div>
              <div className="grid grid-cols-2 gap-2">
                <BlockedSideSummary side="base" label="A" data={images.base} />
                <BlockedSideSummary side="target" label="B" data={images.target} />
              </div>
            </div>
          ) : images?.status === "NOT_APPLICABLE" || result.status === "NOT_COMPARABLE" ? (
            <div data-testid="history-ab-reasons" style={blockedStyle}>
              <strong>两份历史版本在该时刻不可直接比较（{images?.code || "NOT_COMPARABLE"}）</strong>
              {images?.reason ? <span>{images.reason}</span> : null}
              {reasons.length ? (
                <ul className="m-0 list-disc pl-4">
                  {reasons.map((reason, index) => (
                    <li key={`${reason.code ?? "reason"}-${index}`}>
                      {reason.code || "REASON"}{reason.message ? `：${reason.message}` : ""}
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          ) : (
            <div style={blockedStyle}>历史 A/B 状态不可识别：{String(images?.status ?? "MISSING")}</div>
          )}
        </div>
      ) : null}
    </section>
  );
}

export default HistoryAbCompareView;
