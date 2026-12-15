import React, {
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {filmStore} from "./film-store";

/**
 * W2 Scopes panel.
 *
 * The panel is a manual, revision-checked sampler: it never requests on
 * playhead movement. The W3 analyzer endpoint is the only data source; no
 * scope matrix is derived from Grade parameters.
 */

type ScopeMatrix = number[][];

interface WaveformScope {
  width?: number;
  height?: number;
  values: ScopeMatrix;
}
interface ParadeScope {
  width?: number;
  height?: number;
  red: ScopeMatrix;
  green: ScopeMatrix;
  blue: ScopeMatrix;
}
interface HistogramScope {
  red: number[];
  green: number[];
  blue: number[];
  luma: number[];
}
interface VectorscopeScope {
  width?: number;
  height?: number;
  values: ScopeMatrix;
}
interface ScopeMetadata {
  source?: string;
  color_domain?: string;
  source_dimensions?: unknown;
  sample_dimensions?: unknown;
  sample_pixels?: unknown;
}
interface ScopeSet extends ScopeMetadata {
  waveform?: WaveformScope;
  rgb_parade?: ParadeScope;
  histogram?: HistogramScope;
  vectorscope?: VectorscopeScope;
}
interface RequiredScopes extends ScopeMetadata {
  waveform: WaveformScope;
  rgb_parade: ParadeScope;
  histogram: HistogramScope;
  vectorscope: VectorscopeScope;
}
interface ScopesResponse {
  ok?: boolean;
  project_id?: string;
  revision?: string;
  time?: number;
  scopes?: ScopeSet;
  determinism_status?: string;
  code?: unknown;
  error?: unknown;
  message?: unknown;
  detail?: unknown;
}
interface ScopeRequest {
  project_id: string;
  expected_revision: string;
  time: number;
}

type PanelState =
  | {kind: "idle"}
  | {kind: "loading"}
  | {kind: "ready"; data: ScopesResponse; request: ScopeRequest}
  | {kind: "stale"; message: string}
  | {kind: "error"; message: string};

const WAVEFORM_ROWS = 96;
const WAVEFORM_COLS = 192;
const PARADE_SIZE = 96;
const HISTOGRAM_BINS = 256;
const VECTORSCOPE_SIZE = 128;
const TIME_EPSILON = 1e-6;

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);

const isMatrix = (value: unknown, rows: number, cols: number): value is ScopeMatrix => {
  if (!Array.isArray(value) || value.length !== rows) return false;
  return value.every(
    (row) => Array.isArray(row) && row.length === cols && row.every(isFiniteNumber),
  );
};

const isHistogramChannel = (value: unknown): value is number[] =>
  Array.isArray(value) && value.length === HISTOGRAM_BINS && value.every(isFiniteNumber);

const isValidScopes = (scopes: unknown): scopes is RequiredScopes => {
  if (!scopes || typeof scopes !== "object") return false;
  const value = scopes as ScopeSet;
  const waveform = value.waveform;
  const parade = value.rgb_parade;
  const histogram = value.histogram;
  const vectorscope = value.vectorscope;
  return !!(
    waveform &&
    isMatrix(waveform.values, WAVEFORM_ROWS, WAVEFORM_COLS) &&
    parade &&
    isMatrix(parade.red, PARADE_SIZE, PARADE_SIZE) &&
    isMatrix(parade.green, PARADE_SIZE, PARADE_SIZE) &&
    isMatrix(parade.blue, PARADE_SIZE, PARADE_SIZE) &&
    histogram &&
    isHistogramChannel(histogram.red) &&
    isHistogramChannel(histogram.green) &&
    isHistogramChannel(histogram.blue) &&
    isHistogramChannel(histogram.luma) &&
    vectorscope &&
    isMatrix(vectorscope.values, VECTORSCOPE_SIZE, VECTORSCOPE_SIZE)
  );
};

const errorMessage = (data: ScopesResponse): string => {
  const candidate = data.error ?? data.message ?? data.detail;
  const code = typeof data.code === "string" ? data.code : "";
  let message = "";
  if (typeof candidate === "string" && candidate.trim()) {
    message = candidate;
  } else if (candidate && typeof candidate === "object") {
    const value = candidate as {message?: unknown; code?: unknown};
    if (typeof value.message === "string" && value.message.trim()) message = value.message;
    else if (typeof value.code === "string" && value.code.trim()) message = value.code;
  }
  if (code && message && code !== message) return `${code}: ${message}`;
  return code || message || "示波器 API 返回失败";
};

const matrixScale = (matrix: ScopeMatrix): number => {
  let peak = 0;
  for (const row of matrix) {
    for (const value of row) peak = Math.max(peak, Math.abs(value));
  }
  // W3 matrices are integer counts; normalize by the real peak so small
  // counts (e.g. 0..12) stay visible. A 0 peak must not divide by zero.
  return Math.max(1, peak);
};

const channelScale = (values: number[]): number => {
  let peak = 0;
  for (const value of values) peak = Math.max(peak, Math.abs(value));
  return Math.max(1, peak);
};

const peakIndex = (values: number[]): number => {
  let best = 0;
  for (let index = 1; index < values.length; index += 1) {
    if (values[index] > values[best]) best = index;
  }
  return best;
};

const formatDimensions = (value: unknown): string => {
  if (Array.isArray(value) && value.length >= 2) {
    return `${String(value[0])} × ${String(value[1])}`;
  }
  if (value && typeof value === "object") {
    const object = value as {width?: unknown; height?: unknown};
    if (isFiniteNumber(object.width) && isFiniteNumber(object.height)) {
      return `${object.width} × ${object.height}`;
    }
  }
  if (typeof value === "string" && value.trim()) return value;
  return "—";
};

const formatColorDomain = (value: unknown): string => {
  const raw = typeof value === "string" ? value.trim() : "";
  if (!raw) return "—";
  // The W3 analyzer reports display-referred-srgb-encoded; show the readable
  // form in the UI without silently calling the source scene-linear.
  if (raw === "display-referred-srgb-encoded") return "display-referred sRGB encoded";
  return raw;
};

const formatPlayhead = (value: number): string => {
  const time = Math.max(0, Number(value) || 0);
  const minutes = Math.floor(time / 60);
  const seconds = time - minutes * 60;
  return `${String(minutes).padStart(2, "0")}:${seconds.toFixed(3).padStart(6, "0")}`;
};

const drawWaveform = (canvas: HTMLCanvasElement | null, scope: WaveformScope): void => {
  if (!canvas) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const rows = WAVEFORM_ROWS;
  const cols = WAVEFORM_COLS;
  canvas.width = cols;
  canvas.height = rows;
  const scale = matrixScale(scope.values);
  const image = context.createImageData(cols, rows);
  for (let y = 0; y < rows; y += 1) {
    for (let x = 0; x < cols; x += 1) {
      const value = Math.max(0, Math.min(1, scope.values[y][x] / scale));
      const offset = (y * cols + x) * 4;
      const level = Math.round(255 * value);
      image.data[offset] = level;
      image.data[offset + 1] = level;
      image.data[offset + 2] = level;
      image.data[offset + 3] = 255;
    }
  }
  context.putImageData(image, 0, 0);
};

const drawParade = (canvas: HTMLCanvasElement | null, scope: ParadeScope): void => {
  if (!canvas) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const size = PARADE_SIZE;
  canvas.width = size * 3;
  canvas.height = size;
  const channels: Array<[number, ScopeMatrix, number[]]> = [
    [0, scope.red, [0, 1, 2]],
    [1, scope.green, [1, 0, 2]],
    [2, scope.blue, [2, 1, 0]],
  ];
  const image = context.createImageData(size * 3, size);
  for (const [channel, matrix, order] of channels) {
    const scale = matrixScale(matrix);
    for (let y = 0; y < size; y += 1) {
      for (let x = 0; x < size; x += 1) {
        const value = Math.max(0, Math.min(1, matrix[y][x] / scale));
        const offset = (y * size * 3 + channel * size + x) * 4;
        image.data[offset + order[0]] = Math.round(255 * value);
        image.data[offset + order[1]] = Math.round(128 * value);
        image.data[offset + order[2]] = Math.round(96 * value);
        image.data[offset + 3] = 255;
      }
    }
  }
  context.putImageData(image, 0, 0);
};

const drawHistogram = (canvas: HTMLCanvasElement | null, scope: HistogramScope): void => {
  if (!canvas) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const width = HISTOGRAM_BINS * 2;
  const height = 128;
  canvas.width = width;
  canvas.height = height;
  context.clearRect(0, 0, width, height);
  context.fillStyle = "#101418";
  context.fillRect(0, 0, width, height);
  const peak = Math.max(
    channelScale(scope.red),
    channelScale(scope.green),
    channelScale(scope.blue),
    channelScale(scope.luma),
  );
  const channels: Array<[number[], string]> = [
    [scope.luma, "rgba(230,236,240,0.55)"],
    [scope.red, "rgba(255,72,72,0.9)"],
    [scope.green, "rgba(72,255,120,0.9)"],
    [scope.blue, "rgba(72,140,255,0.9)"],
  ];
  for (const [values, color] of channels) {
    context.fillStyle = color;
    for (let index = 0; index < HISTOGRAM_BINS; index += 1) {
      const value = Math.max(0, Math.min(1, values[index] / peak));
      const bar = Math.round(value * (height - 1));
      if (bar > 0) context.fillRect(index * 2, height - bar, 2, bar);
    }
  }
};

const drawVectorscope = (canvas: HTMLCanvasElement | null, scope: VectorscopeScope): void => {
  if (!canvas) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const size = VECTORSCOPE_SIZE;
  canvas.width = size;
  canvas.height = size;
  const scale = matrixScale(scope.values);
  const image = context.createImageData(size, size);
  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      const value = Math.max(0, Math.min(1, scope.values[y][x] / scale));
      const offset = (y * size + x) * 4;
      image.data[offset] = Math.round(32 * value);
      image.data[offset + 1] = Math.round(255 * value);
      image.data[offset + 2] = Math.round(150 * value);
      image.data[offset + 3] = 255;
    }
  }
  context.putImageData(image, 0, 0);
};

const clearCanvas = (canvas: HTMLCanvasElement | null): void => {
  if (!canvas) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  context.clearRect(0, 0, canvas.width, canvas.height);
};

export const FilmScopesPanel: React.FC = () => {
  const snapshot = useSyncExternalStore(
    filmStore.subscribe,
    filmStore.getSnapshot,
    filmStore.getSnapshot,
  );
  const [state, setState] = useState<PanelState>({kind: "idle"});
  const requestToken = useRef(0);
  const waveformRef = useRef<HTMLCanvasElement | null>(null);
  const paradeRef = useRef<HTMLCanvasElement | null>(null);
  const histogramRef = useRef<HTMLCanvasElement | null>(null);
  const vectorscopeRef = useRef<HTMLCanvasElement | null>(null);

  const projectId = snapshot.projectId;
  const revision = snapshot.revision;
  const playhead = Number(snapshot.playhead) || 0;
  const loading = state.kind === "loading";

  const refresh = useCallback(async () => {
    const live = filmStore.getSnapshot();
    const request: ScopeRequest = {
      project_id: String(live.projectId || ""),
      expected_revision: String(live.revision || ""),
      time: Number(live.playhead) || 0,
    };
    if (!request.project_id || !request.expected_revision) {
      setState({kind: "error", message: "尚未载入影片文档，无法采样示波器。"});
      return;
    }
    const token = ++requestToken.current;
    setState({kind: "loading"});
    try {
      const response = await fetch("/api/editor/film/scopes", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(request),
      });
      if (token !== requestToken.current) return;
      if (!response.ok) {
        let detail = "";
        try {
          const body = (await response.json()) as {code?: unknown; error?: unknown; message?: unknown};
          if (body && typeof body === "object") {
            const code = typeof body.code === "string" ? body.code : "";
            const message =
              typeof body.error === "string" ? body.error
                : typeof body.message === "string" ? body.message
                  : "";
            detail = [code, message].filter(Boolean).join(": ");
          }
        } catch {
          // Non-JSON error body: fall back to the HTTP status below.
        }
        const httpStatus = `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ""}`;
        setState({kind: "error", message: detail ? `${httpStatus} — ${detail}` : httpStatus});
        return;
      }
      let payload: ScopesResponse;
      try {
        payload = (await response.json()) as ScopesResponse;
      } catch {
        setState({kind: "error", message: "示波器响应不是有效 JSON。"});
        return;
      }
      if (token !== requestToken.current) return;
      if (!payload || payload.ok !== true) {
        setState({kind: "error", message: errorMessage(payload || {})});
        return;
      }
      const current = filmStore.getSnapshot();
      const problems: string[] = [];
      if (String(payload.project_id || "") !== request.project_id) {
        problems.push("project_id 不匹配");
      }
      if (String(payload.revision || "") !== request.expected_revision) {
        problems.push(`revision 不匹配（请求 ${request.expected_revision}，返回 ${String(payload.revision || "")}）`);
      }
      if (!isFiniteNumber(payload.time) || Math.abs(payload.time - request.time) > TIME_EPSILON) {
        problems.push(`time 不匹配（请求 ${request.time}s，返回 ${String(payload.time)}）`);
      }
      if (String(current.revision || "") !== request.expected_revision) {
        problems.push("当前 FilmDocument revision 已变化");
      }
      if (Math.abs((Number(current.playhead) || 0) - request.time) > TIME_EPSILON) {
        problems.push("当前播放头已变化");
      }
      if (problems.length) {
        setState({
          kind: "stale",
          message: `示波器结果已过期并丢弃：${problems.join("；")}。旧数据不会显示为当前数据，请重新刷新。`,
        });
        return;
      }
      if (!isValidScopes(payload.scopes)) {
        setState({kind: "error", message: "示波器响应缺少完整的波形/parade/直方图/矢量图矩阵。"});
        return;
      }
      setState({kind: "ready", data: payload, request});
    } catch (error) {
      if (token !== requestToken.current) return;
      setState({
        kind: "error",
        message: "示波器请求失败：" + String(error instanceof Error ? error.message : error),
      });
    }
  }, []);

  const liveMismatch =
    state.kind === "ready" &&
    (state.request.expected_revision !== revision ||
      Math.abs(state.request.time - playhead) > TIME_EPSILON);
  const data = state.kind === "ready" && !liveMismatch ? state.data : null;
  const status: PanelState["kind"] | "stale" =
    state.kind === "ready" && liveMismatch ? "stale" : state.kind;
  const scopes = data?.scopes as RequiredScopes | undefined;

  useEffect(() => {
    if (!scopes) {
      clearCanvas(waveformRef.current);
      clearCanvas(paradeRef.current);
      clearCanvas(histogramRef.current);
      clearCanvas(vectorscopeRef.current);
      return;
    }
    drawWaveform(waveformRef.current, scopes.waveform as WaveformScope);
    drawParade(paradeRef.current, scopes.rgb_parade as ParadeScope);
    drawHistogram(histogramRef.current, scopes.histogram as HistogramScope);
    drawVectorscope(vectorscopeRef.current, scopes.vectorscope as VectorscopeScope);
  }, [scopes]);

  if (!projectId && !revision) return null;

  const histogramPeaks = scopes
    ? [
        peakIndex(scopes.histogram.red),
        peakIndex(scopes.histogram.green),
        peakIndex(scopes.histogram.blue),
        peakIndex(scopes.histogram.luma),
      ].join(",")
    : "";

  const statusMessage = (() => {
    if (state.kind === "loading") return "正在采样当前播放头画面…";
    if (state.kind === "error") return state.message;
    if (state.kind === "stale") return state.message;
    if (state.kind === "ready" && liveMismatch) {
      return "示波器数据已过期：当前播放头或 FilmDocument revision 已变化，旧数据已隐藏。请刷新示波器。";
    }
    if (state.kind === "ready") {
      return `示波器数据对应当前播放头 ${formatPlayhead(state.request.time)}（${state.request.time.toFixed(3)} s）与 revision ${state.request.expected_revision}。`;
    }
    return "尚未采样。点击“刷新示波器”生成当前播放头画面的示波器。";
  })();

  return (
    <section
      id="fs-scopes-panel"
      className="fs-inspector-section fs-scopes-panel"
      data-film-scopes-panel="true"
      data-scopes-status={status}
      data-scopes-time={String(playhead)}
      data-scopes-revision={revision}
      data-scopes-loaded-time={data ? String(data.time) : ""}
      data-scopes-loaded-revision={data ? String(data.revision || "") : ""}
      data-scopes-source={data ? String(scopes?.source || "") : ""}
      data-scopes-color-domain={data ? formatColorDomain(scopes?.color_domain) : ""}
      data-scopes-source-dimensions={data ? formatDimensions(scopes?.source_dimensions) : ""}
      data-scopes-sample-dimensions={data ? formatDimensions(scopes?.sample_dimensions) : ""}
      data-scopes-sample-pixels={data && isFiniteNumber(scopes?.sample_pixels) ? String(scopes?.sample_pixels) : ""}
      data-scopes-determinism={data ? String(data.determinism_status || "") : ""}
      aria-label="示波器 Scopes"
    >
      <h4>示波器 Scopes</h4>
      <p className="fs-inspector-description">
        手动采样当前播放头画面。静态采样结果，不是实时示波器，也不代表全分辨率；色彩域为 display-referred sRGB encoded（显示参考 sRGB 编码）。
      </p>
      <div className="fs-scopes-meta" style={{display: "grid", gap: "4px", marginBottom: "8px"}}>
        <span>
          播放头：<strong id="fs-scopes-time">{formatPlayhead(playhead)}</strong>（{playhead.toFixed(3)} s）
        </span>
        <span title={revision}>
          FilmDocument revision：<strong id="fs-scopes-revision">{revision || "—"}</strong>
        </span>
      </div>
      <button
        id="fs-scopes-refresh"
        className="fs-btn"
        type="button"
        onClick={() => { void refresh(); }}
        disabled={loading || !projectId || !revision}
        aria-busy={loading}
        data-scopes-pending={loading ? "true" : "false"}
      >
        {loading ? "正在刷新…" : "刷新示波器"}
      </button>
      <p
        id="fs-scopes-status"
        role="status"
        className="fs-inspector-description"
        data-scopes-status={status}
        style={{whiteSpace: "pre-wrap"}}
      >
        {statusMessage}
      </p>
      {data ? (
        <dl className="fs-scopes-metadata" data-scopes-metadata="true" style={{display: "grid", gridTemplateColumns: "auto 1fr", gap: "2px 8px", margin: "8px 0"}}>
          <dt>源 source</dt><dd>{String(scopes?.source || "—")}</dd>
          <dt>色彩域</dt><dd>{formatColorDomain(scopes?.color_domain)}</dd>
          <dt>源尺寸 source</dt><dd>{formatDimensions(scopes?.source_dimensions)}</dd>
          <dt>采样尺寸 sample</dt><dd>{formatDimensions(scopes?.sample_dimensions)}</dd>
          <dt>采样像素</dt><dd>{isFiniteNumber(scopes?.sample_pixels) ? String(scopes?.sample_pixels) : "—"}</dd>
          <dt>determinism</dt><dd>{String(data.determinism_status || "—")}</dd>
        </dl>
      ) : null}
      <div
        className="fs-scopes-grid"
        style={{display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px", marginTop: "8px"}}
      >
        <figure style={{margin: 0}}>
          <figcaption>波形 Waveform</figcaption>
          <canvas
            ref={waveformRef}
            id="fs-scope-waveform"
            data-scope-canvas="waveform"
            data-scope-ready={data ? "true" : "false"}
            aria-label="波形示波器"
            style={{width: "100%", height: "auto", background: "#0b0f12", imageRendering: "pixelated"}}
          />
        </figure>
        <figure style={{margin: 0}}>
          <figcaption>RGB Parade</figcaption>
          <canvas
            ref={paradeRef}
            id="fs-scope-parade"
            data-scope-canvas="rgb_parade"
            data-scope-ready={data ? "true" : "false"}
            aria-label="RGB Parade 示波器"
            style={{width: "100%", height: "auto", background: "#0b0f12", imageRendering: "pixelated"}}
          />
        </figure>
        <figure style={{margin: 0, gridColumn: "1 / -1"}}>
          <figcaption>直方图 Histogram</figcaption>
          <canvas
            ref={histogramRef}
            id="fs-scope-histogram"
            data-scope-canvas="histogram"
            data-scope-ready={data ? "true" : "false"}
            data-histogram-peaks={histogramPeaks}
            aria-label="直方图示波器"
            style={{width: "100%", height: "auto", background: "#0b0f12", imageRendering: "pixelated"}}
          />
        </figure>
        <figure style={{margin: 0, gridColumn: "1 / -1", justifySelf: "center", width: "60%"}}>
          <figcaption>矢量图 Vectorscope</figcaption>
          <canvas
            ref={vectorscopeRef}
            id="fs-scope-vectorscope"
            data-scope-canvas="vectorscope"
            data-scope-ready={data ? "true" : "false"}
            aria-label="矢量图示波器"
            style={{width: "100%", height: "auto", background: "#0b0f12", imageRendering: "pixelated"}}
          />
        </figure>
      </div>
    </section>
  );
};
