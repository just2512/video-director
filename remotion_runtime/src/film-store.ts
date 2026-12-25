/** Shared Film Studio project state. Legacy gesture code binds to this store instead of owning duplicate context. */
export interface FilmStudioPendingTransaction {
  kind: string;
  baseRevision: string;
  operations: readonly unknown[];
  operationCount: number;
}

export type FilmStudioTimelineGesturePreviewGeometry = {
  left?: number;
  width?: number;
  targetTrackId?: string;
  at?: number;
  duration?: number | null;
  fadeIn?: number;
  fadeOut?: number;
  added?: boolean;
  removed?: boolean;
  previewTitle?: string;
  previewTag?: string;
  previewTrack?: boolean;
  trackLabel?: string;
  trackKind?: "video" | "audio";
  trackIndex?: number;
  mode?: "roll" | "slide" | "slip";
  deltaLabel?: string;
};
export type FilmStudioTimelineGesturePreviewEntry = number | FilmStudioTimelineGesturePreviewGeometry;
export type FilmStudioTimelineGesturePreview = Record<string, FilmStudioTimelineGesturePreviewEntry> | null;
export type FilmStudioTimelineSnapGuide = {at: number; kind: string; title: string} | null;
export type FilmStudioTimelineDropTarget = {trackId: string; invalid: boolean} | null;
export type FilmStudioTimelineContextMenu = {clipId: string; x: number; y: number};
export type FilmStudioAssetMode = "clips" | "library" | "director";
export type FilmStudioTimelineClipboardItem = {
  sourceId: string; trackId: string; tag: string; duration: number; offset: number; attrs: Record<string, unknown>;
};
export type FilmStudioTimelineClipboard = {projectId: string; items: FilmStudioTimelineClipboardItem[]; duration: number} | null;
export type FilmStudioTimelineActiveDragIds = string[] | null;
export type FilmStudioTimelineGestureMode = "move" | "trim-start" | "trim-end" | "roll" | "slide" | "slip";
export type FilmStudioTimelineGestureMember = {
  id: string;
  originalAt: number;
  originalEnd: number;
  trackId: string;
  trackIndex: number;
};
export type FilmStudioTimelineGestureContext = {
  id: string;
  mode: FilmStudioTimelineGestureMode;
  pointerId: number;
  startX: number;
  startY: number;
  startScrollLeft: number;
  active: boolean;
  members: FilmStudioTimelineGestureMember[];
  trackOrder: string[];
  originalAt: number | undefined;
  originalEnd: number | undefined;
  trackId: string | undefined;
  originalTrackIndex: number | undefined;
  clipTag: string | undefined;
  originalSourceIn: number | undefined;
  originalSpeed: number | undefined;
  targetTrackId: string | undefined;
  invalidTargetMessage: string | undefined;
  leftClipId: string | undefined;
  centerClipId: string | undefined;
  rightClipId: string | undefined;
  rightAt: number | undefined;
  centerAt: number | undefined;
  leftDuration: number | undefined;
  centerDuration: number | undefined;
  rightDuration: number | undefined;
};
export type FilmStudioTimelineEnvelopePoint = {t: number; v: number};
export type FilmStudioTimelineEnvelopeRect = {left: number; top: number; width: number; height: number};
export type FilmStudioTimelineEnvelopeGesture = {
  clipId: string;
  pointerId: number;
  rect: FilmStudioTimelineEnvelopeRect;
  points: FilmStudioTimelineEnvelopePoint[];
  index: number;
  duration: number;
  active: boolean;
  changed: boolean;
} | null;
export type FilmStudioTimelineEnvelopePreview = {clipId: string; points: FilmStudioTimelineEnvelopePoint[]} | null;
export type FilmStudioTimelineWaveformSource = {duration: number; peaks: Uint8Array};
export type FilmStudioTimelineWaveformSources = Record<string, FilmStudioTimelineWaveformSource>;

export type FilmStudioTimelineSurfaceClip = {
  id: string; trackId: string; tag: string; title: string;
  unmatchedRequirement: string; unmatchedReason: string;
  left: number; width: number; duration: number | null; at: number; atLabel: string; durationLabel: string;
  selected: boolean; locked: boolean; thumbnail: string; waveform: boolean; waveformKey: string;
  sourceStart: number; sourceEnd: number | null; envelope: boolean;
  envelopePoints: FilmStudioTimelineEnvelopePoint[];
  keyframeMarks: Array<{at: number; properties: string[]}>; trimHandles: boolean;
};
export type FilmStudioTimelineSurfaceTrack = {
  id: string; label: string; locked: boolean; syncLocked: boolean; hidden: boolean; muted: boolean;
  clips: FilmStudioTimelineSurfaceClip[];
};
export type FilmStudioTimelineSurfaceModel = {
  laneWidth: number; totalWidth: number; pixelsPerSecond: number;
  ticks: Array<{at: number; label: string; left: number}>;
  markers: Array<{id: string; at: number; label: string; left: number}>;
  tracks: FilmStudioTimelineSurfaceTrack[];
};

export type FilmStudioCanvasRect = {x?: number; y?: number; width?: number; height?: number};
export interface FilmStudioCanvasElementSelection {
  clipId: string;
  selector: string;
  tag: string;
  text: string;
  textEditable: boolean;
  styles: Record<string, string>;
  rect: FilmStudioCanvasRect;
  localRect: FilmStudioCanvasRect;
  baseRevision: string;
}

export interface FilmStudioStoreSnapshot {
  projectId: string;
  film: unknown | null;
  assetsModel: unknown | null;
  assetMode: FilmStudioAssetMode;
  libraryAssets: unknown[];
  aiDirectorModel: unknown | null;
  clipInspectorEmptyMessage: string | null;
  revision: string;
  canvasElementSelection: FilmStudioCanvasElementSelection | null;
  selectedId: string;
  selectedIds: string[];
  selectedIdsVersion: number;
  selectionAnchor: string;
  playhead: number;
  playing: boolean;
  duration: number;
  pixelsPerSecond: number;
  timelineGesturePreview: FilmStudioTimelineGesturePreview;
  timelineSnapGuide: FilmStudioTimelineSnapGuide;
  timelineDropTarget: FilmStudioTimelineDropTarget;
  timelineActiveDragIds: FilmStudioTimelineActiveDragIds;
  timelineGestureContext: FilmStudioTimelineGestureContext | null;
  timelineEnvelopeGesture: FilmStudioTimelineEnvelopeGesture;
  timelineEnvelopePreview: FilmStudioTimelineEnvelopePreview;
  timelineWaveformSources: FilmStudioTimelineWaveformSources;
  timelineContextMenu: FilmStudioTimelineContextMenu | null;
  timelineSkipNextClipClick: boolean;
  timelineClipboard: FilmStudioTimelineClipboard;
  timelineVisible: boolean;
  toolbarVisible: boolean;
  timelineToolbarVisible: boolean;
  scrubVisible: boolean;
  clipInspectorVisible: boolean;
  canvasInspectorVisible: boolean;
  canvasElementInspectMode: boolean;
  pendingExternalRevision: string;
  insertMode: boolean;
  overwriteMode: boolean;
  snapEnabled: boolean;
  envelopeMode: boolean;
  slideMode: boolean;
  slipMode: boolean;
  rendering: boolean;
  exportRangeStartFrame: number | null;
  exportRangeEndFrame: number | null;
  exportRangeProjectId: string;
  exportRangeRevision: string;
  busy: boolean;
  broken: boolean;
  pendingTransaction: FilmStudioPendingTransaction | null;
}

export interface FilmStudioStoreBridge {
  getSnapshot: () => FilmStudioStoreSnapshot;
  subscribe: (listener: () => void) => () => void;
  subscribeField<K extends keyof FilmStudioStoreSnapshot>(key: K, listener: () => void): () => void;
  getField<K extends keyof FilmStudioStoreSnapshot>(key: K): FilmStudioStoreSnapshot[K];
  setField<K extends keyof FilmStudioStoreSnapshot>(key: K, value: FilmStudioStoreSnapshot[K]): void;
  bindLegacyState: (target: Record<string, unknown>) => void;
  dispatchTransaction<T>(
    context: FilmStudioPendingTransaction,
    submitter: () => Promise<T> | T,
  ): Promise<T>;
}

const asString = (value: unknown): string =>
  typeof value === "string" ? value : value == null ? "" : String(value);
const asBoolean = (value: unknown): boolean => value === true;
const asFilmStudioAssetMode = (value: unknown): FilmStudioAssetMode =>
  value === "library" || value === "director" ? value : "clips";

const asFiniteNumber = (value: unknown, fallback: number): number => {
  const parsed = typeof value === "number" ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const asOptionalFiniteNumber = (value: unknown): number | undefined => {
  if (value === undefined || value === null || value === "") return undefined;
  const parsed = typeof value === "number" ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
};

const asRangeFrame = (value: unknown): number | null =>
  typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;

const asFilmStudioCanvasRect = (value: unknown): FilmStudioCanvasRect => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const raw = value as Record<string, unknown>;
  const rect: FilmStudioCanvasRect = {};
  for (const key of ["x","y","width","height"] as const) {
    const number = asOptionalFiniteNumber(raw[key]);
    if (number !== undefined && ((key !== "width" && key !== "height") || number >= 0)) rect[key] = number;
  }
  return rect;
};

const asCanvasElementSelection = (value: unknown): FilmStudioCanvasElementSelection | null => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const clipId = asString(raw.clipId);
  const selector = asString(raw.selector);
  const tag = asString(raw.tag);
  if (!clipId || !selector || !tag) return null;
  const styles: Record<string, string> = {};
  if (raw.styles && typeof raw.styles === "object" && !Array.isArray(raw.styles)) {
    for (const [key, styleValue] of Object.entries(raw.styles as Record<string, unknown>)) {
      if (typeof styleValue === "string") styles[key] = styleValue;
    }
  }
  return {
    clipId, selector, tag,
    text: asString(raw.text),
    textEditable: raw.textEditable !== false,
    styles,
    rect: asFilmStudioCanvasRect(raw.rect),
    localRect: asFilmStudioCanvasRect(raw.localRect),
    baseRevision: asString(raw.baseRevision),
  };
};

const asTimelineGestureContext = (value: unknown): FilmStudioTimelineGestureContext | null => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const modes: FilmStudioTimelineGestureMode[] = ["move", "trim-start", "trim-end", "roll", "slide", "slip"];
  const mode = typeof raw.mode === "string" && modes.includes(raw.mode as FilmStudioTimelineGestureMode)
    ? raw.mode as FilmStudioTimelineGestureMode : null;
  const id = asString(raw.id);
  const pointerId = asOptionalFiniteNumber(raw.pointerId);
  const startX = asOptionalFiniteNumber(raw.startX);
  const startY = asOptionalFiniteNumber(raw.startY);
  const startScrollLeft = asOptionalFiniteNumber(raw.startScrollLeft);
  const rawMembers = Array.isArray(raw.members) ? raw.members : null;
  const rawTrackOrder = Array.isArray(raw.trackOrder) ? raw.trackOrder : null;
  if (!id || !mode || pointerId === undefined || !Number.isInteger(pointerId) || pointerId < 0 ||
      startX === undefined || startY === undefined || startScrollLeft === undefined ||
      !rawMembers || !rawMembers.length || !rawTrackOrder || !rawTrackOrder.length ||
      rawTrackOrder.some(item => typeof item !== "string" || item.length === 0) ||
      new Set(rawTrackOrder).size !== rawTrackOrder.length) return null;

  const trackOrder = rawTrackOrder as string[];
  const members: FilmStudioTimelineGestureMember[] = [];
  const memberIds = new Set<string>();
  for (const item of rawMembers) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return null;
    const member = item as Record<string, unknown>;
    const memberId = asString(member.id);
    const originalAt = asOptionalFiniteNumber(member.originalAt);
    const originalEnd = asOptionalFiniteNumber(member.originalEnd);
    const trackId = asString(member.trackId);
    const trackIndex = asOptionalFiniteNumber(member.trackIndex);
    if (!memberId || memberIds.has(memberId) ||
        originalAt === undefined || originalEnd === undefined || originalAt < 0 || originalEnd < originalAt ||
        !trackId || !Number.isInteger(trackIndex) || trackIndex === undefined || trackIndex < 0 ||
        trackOrder[trackIndex] !== trackId) return null;
    memberIds.add(memberId);
    members.push({id:memberId,originalAt,originalEnd,trackId,trackIndex});
  }
  if (!memberIds.has(id)) return null;

  const optionalString = (key: string): string | undefined => {
    const value = asString(raw[key]);
    return value || undefined;
  };
  const optionalNumber = (key: string): number | undefined => {
    const number = asOptionalFiniteNumber(raw[key]);
    return number;
  };
  const numberKeys = [
    "originalAt","originalEnd","originalTrackIndex","originalSourceIn","originalSpeed",
    "rightAt","centerAt","leftDuration","centerDuration","rightDuration",
  ];
  if (numberKeys.some(key => raw[key] !== undefined && raw[key] !== null && optionalNumber(key) === undefined)) {
    return null;
  }
  const originalAt = optionalNumber("originalAt");
  const originalEnd = optionalNumber("originalEnd");
  const clipTag = optionalString("clipTag");
  const originalSourceIn = optionalNumber("originalSourceIn");
  const originalSpeed = optionalNumber("originalSpeed");
  const trackId = optionalString("trackId");
  const originalTrackIndex = optionalNumber("originalTrackIndex");
  const targetTrackId = optionalString("targetTrackId");
  const leftClipId = optionalString("leftClipId");
  const centerClipId = optionalString("centerClipId");
  const rightClipId = optionalString("rightClipId");
  const rightAt = optionalNumber("rightAt");
  const centerAt = optionalNumber("centerAt");
  const leftDuration = optionalNumber("leftDuration");
  const centerDuration = optionalNumber("centerDuration");
  const rightDuration = optionalNumber("rightDuration");

  if ((originalSourceIn !== undefined && originalSourceIn < 0) ||
      (originalSpeed !== undefined && originalSpeed <= 0) ||
      (clipTag !== undefined && !["video","audio","img","iframe"].includes(clipTag)) ||
      (originalAt === undefined) !== (originalEnd === undefined) ||
      (originalAt !== undefined && originalEnd !== undefined && originalEnd < originalAt) ||
      (trackId === undefined) !== (originalTrackIndex === undefined) ||
      (trackId && !trackOrder.includes(trackId)) ||
      (targetTrackId && !trackOrder.includes(targetTrackId)) ||
      (originalTrackIndex !== undefined &&
        (!Number.isInteger(originalTrackIndex) || originalTrackIndex < 0 ||
         trackOrder[originalTrackIndex] !== trackId))) return null;

  const primaryMember = members.find(member => member.id === id);
  if (!primaryMember ||
      (originalAt !== undefined && primaryMember.originalAt !== originalAt) ||
      (originalEnd !== undefined && primaryMember.originalEnd !== originalEnd) ||
      (trackId !== undefined && primaryMember.trackId !== trackId) ||
      (originalTrackIndex !== undefined && primaryMember.trackIndex !== originalTrackIndex) ||
      (mode !== "move" && members.length !== 1)) return null;

  const hasClipBaseline = originalAt !== undefined && originalEnd !== undefined &&
    !!trackId && originalTrackIndex !== undefined && !!targetTrackId;
  if ((mode === "move" || mode === "trim-start" || mode === "trim-end" || mode === "slip") &&
      !hasClipBaseline) return null;
  if (mode === "roll" && (
      !leftClipId || !rightClipId || leftClipId === rightClipId ||
      (id !== leftClipId && id !== rightClipId) ||
      primaryMember.trackId !== targetTrackId ||
      rightAt === undefined || rightAt < 0 ||
      leftDuration === undefined || leftDuration <= 0 ||
      rightDuration === undefined || rightDuration <= 0 || !targetTrackId)) return null;
  if (mode === "slide" && (
      !leftClipId || !centerClipId || !rightClipId ||
      centerClipId !== id || primaryMember.trackId !== targetTrackId ||
      new Set([leftClipId,centerClipId,rightClipId]).size !== 3 ||
      centerAt === undefined || centerAt < 0 || rightAt === undefined || rightAt < centerAt ||
      leftDuration === undefined || leftDuration <= 0 ||
      centerDuration === undefined || centerDuration <= 0 ||
      rightDuration === undefined || rightDuration <= 0 || !targetTrackId)) return null;

  return {
    id, mode, pointerId,
    startX, startY, startScrollLeft, active: raw.active === true, members,
    trackOrder,
    originalAt,
    originalEnd,
    trackId,
    originalTrackIndex,
    clipTag,
    originalSourceIn,
    originalSpeed,
    targetTrackId,
    invalidTargetMessage: optionalString("invalidTargetMessage"),
    leftClipId,
    centerClipId,
    rightClipId,
    rightAt,
    centerAt,
    leftDuration,
    centerDuration,
    rightDuration,
  };
};
const asTimelineEnvelopeGesture = (value: unknown): FilmStudioTimelineEnvelopeGesture => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const clipId = typeof raw.clipId === "string" ? raw.clipId : "";
  const pointerId = asOptionalFiniteNumber(raw.pointerId);
  const duration = asOptionalFiniteNumber(raw.duration);
  const index = asOptionalFiniteNumber(raw.index);
  const rawRect = raw.rect && typeof raw.rect === "object" && !Array.isArray(raw.rect)
    ? raw.rect as Record<string, unknown> : null;
  if (!clipId || pointerId === undefined || !Number.isInteger(pointerId) || pointerId < 0 ||
      duration === undefined || duration <= 0.02 ||
      index === undefined || !Number.isInteger(index) ||
      typeof raw.active !== "boolean" || typeof raw.changed !== "boolean" || !rawRect) return null;
  const rect = {
    left: asOptionalFiniteNumber(rawRect.left),
    top: asOptionalFiniteNumber(rawRect.top),
    width: asOptionalFiniteNumber(rawRect.width),
    height: asOptionalFiniteNumber(rawRect.height),
  };
  if (Object.values(rect).some(item => item === undefined) ||
      rect.width! <= 0 || rect.height! <= 0) return null;
  if (!Array.isArray(raw.points) || raw.points.length < 2 || index < 0 || index >= raw.points.length) return null;
  const points: FilmStudioTimelineEnvelopePoint[] = [];
  for (const item of raw.points) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return null;
    const point = item as Record<string, unknown>;
    const at = asOptionalFiniteNumber(point.t);
    const value = asOptionalFiniteNumber(point.v);
    if (at === undefined || value === undefined || at < 0 || at > duration || value < 0 || value > 1) return null;
    if (points.length && at < points[points.length - 1].t) return null;
    points.push({t:at,v:value});
  }
  return {
    clipId, pointerId,
    rect: {left:rect.left!,top:rect.top!,width:rect.width!,height:rect.height!},
    points, index, duration, active:raw.active, changed:raw.changed,
  };
};

const asTimelineClipboard = (value: unknown): FilmStudioTimelineClipboard => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const projectId = asString(raw.projectId);
  const duration = asOptionalFiniteNumber(raw.duration);
  const rawItems = Array.isArray(raw.items) ? raw.items : null;
  if (!projectId || duration === undefined || duration <= 0 || !rawItems?.length) return null;

  const items: FilmStudioTimelineClipboardItem[] = [];
  for (const rawItem of rawItems) {
    if (!rawItem || typeof rawItem !== "object" || Array.isArray(rawItem)) return null;
    const item = rawItem as Record<string, unknown>;
    const sourceId = asString(item.sourceId);
    const trackId = asString(item.trackId);
    const tag = asString(item.tag);
    const itemDuration = asOptionalFiniteNumber(item.duration);
    const offset = asOptionalFiniteNumber(item.offset);
    const rawAttrs = item.attrs && typeof item.attrs === "object" && !Array.isArray(item.attrs)
      ? item.attrs as Record<string, unknown> : null;
    if (!sourceId || !trackId || !tag || itemDuration === undefined || itemDuration <= 0 ||
        offset === undefined || offset < 0 || !rawAttrs || !asString(rawAttrs.src)) return null;
    items.push({sourceId,trackId,tag,duration:itemDuration,offset,attrs:{...rawAttrs}});
  }

  const requiredDuration = Math.max(...items.map(item => item.offset + item.duration));
  if (!Number.isFinite(requiredDuration) || duration < requiredDuration - 0.001) return null;
  return {projectId,items,duration:Math.max(duration,requiredDuration)};
};

const asPendingTransaction = (value: unknown): FilmStudioPendingTransaction | null => {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const operations = Array.isArray(raw.operations) ? raw.operations.slice() : [];
  const count = Number(raw.operationCount);
  return {
    kind: asString(raw.kind) || "unknown",
    baseRevision: asString(raw.baseRevision),
    operations,
    operationCount: Number.isFinite(count) && count >= 0 ? count : operations.length,
  };
};

type FilmTransactionErrorCode =
  | "FILM_TRANSACTION_BUSY"
  | "FILM_TRANSACTION_CONTEXT_INVALID"
  | "FILM_EXTERNAL_REVISION_PENDING"
  | "FILM_REVISION_CONFLICT";

const filmTransactionError = (code: FilmTransactionErrorCode): Error & {code: FilmTransactionErrorCode} => {
  const error = new Error(code) as Error & {code: FilmTransactionErrorCode};
  error.code = code;
  return error;
};

class FilmStore implements FilmStudioStoreBridge {
  private readonly listeners = new Set<() => void>();
  private readonly fieldListeners = new Map<keyof FilmStudioStoreSnapshot, Set<() => void>>();
  private readonly selectedIdsTarget: string[] = [];
  private selectedIdsProxy: string[];
  private mutingSelectedIds = false;
  private boundLegacyTarget: Record<string, unknown> | null = null;
  private snapshot: FilmStudioStoreSnapshot;

  constructor() {
    this.selectedIdsProxy = new Proxy(this.selectedIdsTarget, {
      set: (target, property, value) => {
        const changed = Reflect.set(target, property, value, target);
        if (changed && !this.mutingSelectedIds) {
          this.publish({...this.snapshot, selectedIds: this.selectedIdsProxy,
            selectedIdsVersion: this.snapshot.selectedIdsVersion + 1});
        }
        return changed;
      },
      deleteProperty: (target, property) => {
        const changed = Reflect.deleteProperty(target, property);
        if (changed && !this.mutingSelectedIds) {
          this.publish({...this.snapshot, selectedIds: this.selectedIdsProxy,
            selectedIdsVersion: this.snapshot.selectedIdsVersion + 1});
        }
        return changed;
      },
    });
    this.snapshot = {
      projectId: "",
      film: null,
      assetsModel: null,
      assetMode: "clips",
      libraryAssets: [],
      aiDirectorModel: null,
      clipInspectorEmptyMessage: null,
      revision: "",
      canvasElementSelection: null,
      selectedId: "",
      selectedIds: this.selectedIdsProxy,
      selectedIdsVersion: 0,
      selectionAnchor: "",
      playhead: 0,
      playing: false,
      duration: 10,
      pixelsPerSecond: 36,
      timelineGesturePreview: null,
      timelineSnapGuide: null,
      timelineDropTarget: null,
      timelineActiveDragIds: null,
      timelineGestureContext: null,
      timelineEnvelopeGesture: null,
      timelineEnvelopePreview: null,
      timelineWaveformSources: {},
      timelineContextMenu: null,
      timelineSkipNextClipClick: false,
      timelineClipboard: null,
      timelineVisible: false,
      toolbarVisible: false,
      timelineToolbarVisible: false,
      scrubVisible: false,
      clipInspectorVisible: false,
      canvasInspectorVisible: false,
      canvasElementInspectMode: false,
      pendingExternalRevision: "",
      insertMode: false,
      overwriteMode: false,
      snapEnabled: true,
      envelopeMode: false,
      slideMode: false,
      slipMode: false,
      rendering: false,
      exportRangeStartFrame: null,
      exportRangeEndFrame: null,
      exportRangeProjectId: "",
      exportRangeRevision: "",
      busy: false,
      broken: false,
      pendingTransaction: null,
    };
  }

  getSnapshot = (): FilmStudioStoreSnapshot => this.snapshot;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  subscribeField<K extends keyof FilmStudioStoreSnapshot>(key: K, listener: () => void): () => void {
    let listeners = this.fieldListeners.get(key);
    if (!listeners) {
      listeners = new Set<() => void>();
      this.fieldListeners.set(key, listeners);
    }
    listeners.add(listener);
    return () => {
      const current = this.fieldListeners.get(key);
      if (!current) return;
      current.delete(listener);
      if (!current.size) this.fieldListeners.delete(key);
    };
  }

  getField<K extends keyof FilmStudioStoreSnapshot>(key: K): FilmStudioStoreSnapshot[K] {
    return this.snapshot[key];
  }

  setField<K extends keyof FilmStudioStoreSnapshot>(key: K, value: FilmStudioStoreSnapshot[K]): void {
    this.setValue(key, value);
  }

  dispatchTransaction<T>(
    context: FilmStudioPendingTransaction,
    submitter: () => Promise<T> | T,
  ): Promise<T> {
    const pending = asPendingTransaction(context);
    if (!pending || !pending.kind || !pending.baseRevision) {
      return Promise.reject(filmTransactionError("FILM_TRANSACTION_CONTEXT_INVALID"));
    }
    if (this.snapshot.busy) {
      return Promise.reject(filmTransactionError("FILM_TRANSACTION_BUSY"));
    }
    if (this.snapshot.pendingExternalRevision) {
      return Promise.reject(filmTransactionError("FILM_EXTERNAL_REVISION_PENDING"));
    }
    if (pending.baseRevision !== this.snapshot.revision) {
      return Promise.reject(filmTransactionError("FILM_REVISION_CONFLICT"));
    }
    this.publish({...this.snapshot, busy: true, pendingTransaction: pending});
    return Promise.resolve()
      .then(submitter)
      .finally(() => {
        this.publish({...this.snapshot, busy: false, pendingTransaction: null});
      });
  }

  private publish(snapshot: FilmStudioStoreSnapshot): void {
    const previous = this.snapshot;
    this.snapshot = snapshot;
    for (const listener of Array.from(this.listeners)) listener();
    for (const [key, listeners] of Array.from(this.fieldListeners.entries())) {
      if (!Object.is(previous[key], snapshot[key])) {
        for (const listener of Array.from(listeners)) listener();
      }
    }
  }

  private replaceSelectedIds(value: unknown, shouldPublish = true): void {
    const values = Array.isArray(value)
      ? value.filter((item): item is string => typeof item === "string")
      : [];
    this.mutingSelectedIds = true;
    this.selectedIdsTarget.splice(0, this.selectedIdsTarget.length, ...values);
    this.mutingSelectedIds = false;
    if (shouldPublish) {
      this.publish({...this.snapshot, selectedIds: this.selectedIdsProxy,
        selectedIdsVersion: this.snapshot.selectedIdsVersion + 1});
    }
  }

  private setValue(key: keyof FilmStudioStoreSnapshot, value: unknown): void {
    if (key === "selectedIds") {
      this.replaceSelectedIds(value);
      return;
    }
    let normalized: unknown = value;
    if (key === "projectId" || key === "revision" || key === "selectedId" ||
        key === "selectionAnchor" || key === "pendingExternalRevision" ||
        key === "exportRangeProjectId" || key === "exportRangeRevision") {
      normalized = asString(value);
    } else if (key === "exportRangeStartFrame" || key === "exportRangeEndFrame") {
      normalized = asRangeFrame(value);
    } else if (key === "assetMode") {
      normalized = asFilmStudioAssetMode(value);
    } else if (key === "libraryAssets") {
      normalized = Array.isArray(value) ? value.slice() : [];
    } else if (key === "assetsModel" || key === "aiDirectorModel") {
      normalized = value == null ? null : value;
    } else if (key === "clipInspectorEmptyMessage") {
      normalized = typeof value === "string" && value.length ? value : null;
    } else if (key === "busy" || key === "broken" || key === "playing" ||
        key === "insertMode" || key === "overwriteMode" || key === "snapEnabled" ||
        key === "envelopeMode" || key === "slideMode" || key === "slipMode" || key === "rendering" ||
        key === "timelineVisible" || key === "toolbarVisible" || key === "timelineToolbarVisible" ||
        key === "scrubVisible" || key === "clipInspectorVisible" || key === "canvasInspectorVisible" ||
        key === "timelineSkipNextClipClick" || key === "canvasElementInspectMode") {
      normalized = value === true;
    } else if (key === "pixelsPerSecond") {
      normalized = Math.max(12, Math.min(120, asFiniteNumber(value, 36)));
    } else if (key === "playhead" || key === "duration") {
      const parsed = asFiniteNumber(value, key === "duration" ? 10 : 0);
      normalized = key === "duration" ? Math.max(0.001, parsed) : Math.max(0, parsed);
    } else if (key === "canvasElementSelection") {
      normalized = asCanvasElementSelection(value);
    } else if (key === "pendingTransaction") {
      normalized = asPendingTransaction(value);
    } else if (key === "timelineGesturePreview") {
      if (!value || typeof value !== "object" || Array.isArray(value)) {
        normalized = null;
      } else {
        const entries: Record<string, FilmStudioTimelineGesturePreviewEntry> = {};
        for (const [clipId, rawEntry] of Object.entries(value as Record<string, unknown>)) {
          if (!clipId) continue;
          if (typeof rawEntry === "number" && Number.isFinite(rawEntry)) {
            entries[clipId] = rawEntry;
            continue;
          }
          if (!rawEntry || typeof rawEntry !== "object" || Array.isArray(rawEntry)) continue;
          const raw = rawEntry as Record<string, unknown>;
          const geometry: FilmStudioTimelineGesturePreviewGeometry = {};
          if (typeof raw.left === "number" && Number.isFinite(raw.left)) geometry.left = raw.left;
          if (typeof raw.width === "number" && Number.isFinite(raw.width) && raw.width > 0) geometry.width = raw.width;
          if (typeof raw.targetTrackId === "string" && raw.targetTrackId.trim()) geometry.targetTrackId = raw.targetTrackId;
          if (typeof raw.at === "number" && Number.isFinite(raw.at) && raw.at >= 0) geometry.at = raw.at;
          if (raw.duration === null) geometry.duration = null;
          else if (typeof raw.duration === "number" && Number.isFinite(raw.duration) && raw.duration >= 0) geometry.duration = raw.duration;
          if (typeof raw.fadeIn === "number" && Number.isFinite(raw.fadeIn) && raw.fadeIn >= 0) geometry.fadeIn = raw.fadeIn;
          if (typeof raw.fadeOut === "number" && Number.isFinite(raw.fadeOut) && raw.fadeOut >= 0) geometry.fadeOut = raw.fadeOut;
          if (raw.added === true) geometry.added = true;
          if (raw.removed === true) geometry.removed = true;
          if (typeof raw.previewTitle === "string") geometry.previewTitle = raw.previewTitle.slice(0, 240);
          if (typeof raw.previewTag === "string" && ["iframe", "video", "img", "audio"].includes(raw.previewTag)) geometry.previewTag = raw.previewTag;
          if (raw.previewTrack === true) geometry.previewTrack = true;
          if (typeof raw.trackLabel === "string") geometry.trackLabel = raw.trackLabel.slice(0, 160);
          if (raw.trackKind === "video" || raw.trackKind === "audio") geometry.trackKind = raw.trackKind;
          if (typeof raw.trackIndex === "number" && Number.isInteger(raw.trackIndex) && raw.trackIndex >= 0 && raw.trackIndex <= 500) geometry.trackIndex = raw.trackIndex;
          if (raw.mode === "roll" || raw.mode === "slide" || raw.mode === "slip") geometry.mode = raw.mode;
          if (typeof raw.deltaLabel === "string") geometry.deltaLabel = raw.deltaLabel;
          if (Object.keys(geometry).length) entries[clipId] = geometry;
        }
        normalized = Object.keys(entries).length ? entries : null;
      }
    } else if (key === "timelineSnapGuide") {
      if (!value || typeof value !== "object" || Array.isArray(value)) normalized = null;
      else {
        const raw = value as Record<string, unknown>;
        const at = Number(raw.at);
        normalized = Number.isFinite(at) && at >= 0 && typeof raw.kind === "string" && typeof raw.title === "string"
          ? {at, kind: raw.kind, title: raw.title}
          : null;
      }
    } else if (key === "timelineDropTarget") {
      if (!value || typeof value !== "object" || Array.isArray(value)) normalized = null;
      else {
        const raw = value as Record<string, unknown>;
        normalized = typeof raw.trackId === "string" && raw.trackId
          ? {trackId: raw.trackId, invalid: raw.invalid === true}
          : null;
      }
    } else if (key === "timelineActiveDragIds") {
      const ids = Array.isArray(value) ? value.filter((item): item is string => typeof item === "string" && item.length > 0) : [];
      normalized = ids.length ? Array.from(new Set(ids)) : null;
    } else if (key === "timelineClipboard") {
      normalized = asTimelineClipboard(value);
    } else if (key === "timelineContextMenu") {
      if (!value || typeof value !== "object" || Array.isArray(value)) normalized = null;
      else {
        const raw = value as Record<string, unknown>;
        const clipId = asString(raw.clipId);
        const x = asOptionalFiniteNumber(raw.x);
        const y = asOptionalFiniteNumber(raw.y);
        normalized = clipId && x !== undefined && y !== undefined ? {clipId,x,y} : null;
      }
    } else if (key === "timelineGestureContext") {
      normalized = asTimelineGestureContext(value);
    } else if (key === "timelineEnvelopeGesture") {
      normalized = asTimelineEnvelopeGesture(value);
    } else if (key === "timelineEnvelopePreview") {
      if (!value || typeof value !== "object" || Array.isArray(value)) normalized = null;
      else {
        const raw = value as Record<string, unknown>;
        const clipId = typeof raw.clipId === "string" ? raw.clipId : "";
        const points = Array.isArray(raw.points)
          ? raw.points.filter((item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item))
              .map(item => ({t:Number(item.t),v:Number(item.v)}))
              .filter(point => Number.isFinite(point.t) && point.t >= 0 && Number.isFinite(point.v))
              .map(point => ({t:point.t,v:Math.max(0,Math.min(1,point.v))}))
              .sort((a,b) => a.t - b.t)
          : [];
        normalized = clipId && points.length >= 2 ? {clipId,points} : null;
      }
    } else if (key === "timelineWaveformSources") {
      const sources: FilmStudioTimelineWaveformSources = {};
      if (value && typeof value === "object" && !Array.isArray(value)) {
        for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
          if (!key || !entry || typeof entry !== "object" || Array.isArray(entry)) continue;
          const raw = entry as Record<string, unknown>;
          const duration = Number(raw.duration);
          const rawPeaks = raw.peaks;
          const peaks = rawPeaks instanceof Uint8Array
            ? rawPeaks
            : Array.isArray(rawPeaks)
              ? Uint8Array.from(rawPeaks.map(item => Math.max(0,Math.min(255,Math.round(Number(item)||0)))))
              : null;
          if (Number.isFinite(duration) && duration > 0 && peaks && peaks.length > 0) sources[key] = {duration,peaks};
        }
      }
      normalized = sources;
    } else if (key === "film") {
      normalized = value ?? null;
      const record = normalized && typeof normalized === "object"
        ? normalized as Record<string, unknown>
        : null;
      const revision = record && typeof record.rev === "string" ? record.rev : "";
      if (!record || record.exists !== true) {
        // No active FilmDocument means all clip/gesture selections refer to stale
        // content. Clear transient timeline state before React renders the next view.
        this.replaceSelectedIds([], false);
        const previous = this.snapshot;
        this.publish({
          ...previous,
          film: normalized,
          revision,
          assetsModel: null,
          clipInspectorEmptyMessage: null,
          canvasElementSelection: null,
          canvasElementInspectMode: false,
          selectedId: "",
          selectedIds: this.selectedIdsProxy,
          selectedIdsVersion: previous.selectedIdsVersion + 1,
          selectionAnchor: "",
          playhead: 0,
          playing: false,
          duration: 10,
          insertMode: false,
          overwriteMode: false,
          envelopeMode: false,
          slideMode: false,
          slipMode: false,
          timelineGesturePreview: null,
          timelineSnapGuide: null,
          timelineDropTarget: null,
          timelineActiveDragIds: null,
          timelineGestureContext: null,
          timelineEnvelopeGesture: null,
          timelineEnvelopePreview: null,
          timelineWaveformSources: {},
          timelineContextMenu: null,
          timelineSkipNextClipClick: false,
          pendingExternalRevision: "",
        });
        return;
      }
      if (revision !== this.snapshot.revision) {
        // Gesture geometry and menus belong to one exact FilmDocument revision.
        // Retain only selected clip IDs that still exist, then discard every preview
        // derived from the previous document before React projects the new revision.
        const validClipIds = new Set<string>();
        if (Array.isArray(record.tracks)) {
          for (const rawTrack of record.tracks) {
            if (!rawTrack || typeof rawTrack !== "object" || Array.isArray(rawTrack)) continue;
            const track = rawTrack as Record<string, unknown>;
            if (!Array.isArray(track.clips)) continue;
            for (const rawClip of track.clips) {
              if (!rawClip || typeof rawClip !== "object" || Array.isArray(rawClip)) continue;
              const clipId = asString((rawClip as Record<string, unknown>).id);
              if (clipId) validClipIds.add(clipId);
            }
          }
        }
        const previous = this.snapshot;
        const selectedIds = Array.from(new Set(previous.selectedIds.filter(id => validClipIds.has(id))));
        const selectedIdsChanged = selectedIds.length !== previous.selectedIds.length ||
          selectedIds.some((id, index) => id !== previous.selectedIds[index]);
        if (selectedIdsChanged) this.replaceSelectedIds(selectedIds, false);
        const selectedId = selectedIds.includes(previous.selectedId) ? previous.selectedId : (selectedIds[0] || "");
        const selectionAnchor = validClipIds.has(previous.selectionAnchor) ? previous.selectionAnchor : selectedId;
        const previousCanvasSelection = previous.canvasElementSelection;
        const canvasElementSelection = previousCanvasSelection &&
          validClipIds.has(previousCanvasSelection.clipId) &&
          previousCanvasSelection.baseRevision === previous.revision
          ? {...previousCanvasSelection, baseRevision: revision}
          : null;
        this.publish({
          ...previous,
          film: normalized,
          revision,
          selectedId,
          selectedIds: this.selectedIdsProxy,
          selectedIdsVersion: previous.selectedIdsVersion + (selectedIdsChanged ? 1 : 0),
          selectionAnchor,
          canvasElementSelection,
          clipInspectorEmptyMessage: null,
          timelineGesturePreview: null,
          timelineSnapGuide: null,
          timelineDropTarget: null,
          timelineActiveDragIds: null,
          timelineGestureContext: null,
          timelineEnvelopeGesture: null,
          timelineEnvelopePreview: null,
          timelineWaveformSources: {},
          timelineContextMenu: null,
          timelineSkipNextClipClick: false,
          pendingExternalRevision: "",
        });
        return;
      }
    }
    if (key === "projectId" && !Object.is(this.snapshot.projectId, normalized)) {
      // Project-derived UI state must not survive while the next film.html is loading.
      // The clipboard is intentionally retained with its projectId guard; paste rejects
      // cross-project use. All live gesture previews and derived asset/AI models reset.
      this.replaceSelectedIds([], false);
      const previous = this.snapshot;
      this.publish({
        ...previous,
        projectId: normalized as string,
        film: null,
        assetsModel: null,
        aiDirectorModel: null,
        clipInspectorEmptyMessage: null,
        revision: "",
        canvasElementSelection: null,
        selectedId: "",
        selectedIds: this.selectedIdsProxy,
        selectedIdsVersion: previous.selectedIdsVersion + 1,
        selectionAnchor: "",
        playhead: 0,
        playing: false,
        duration: 10,
        canvasElementInspectMode: false,
        insertMode: false,
        overwriteMode: false,
        envelopeMode: false,
        slideMode: false,
        slipMode: false,
        timelineGesturePreview: null,
        timelineSnapGuide: null,
        timelineDropTarget: null,
        timelineActiveDragIds: null,
        timelineGestureContext: null,
        timelineEnvelopeGesture: null,
        timelineEnvelopePreview: null,
        timelineWaveformSources: {},
        timelineContextMenu: null,
        timelineSkipNextClipClick: false,
        pendingExternalRevision: "",
        broken: false,
      });
      return;
    }
    if (Object.is(this.snapshot[key], normalized)) return;
    this.publish({...this.snapshot, [key]: normalized} as FilmStudioStoreSnapshot);
  }

  bindLegacyState(target: Record<string, unknown>): void {
    if (this.boundLegacyTarget === target) return;
    this.replaceSelectedIds(target.selectedIds, false);
    const film = target.data ?? null;
    const filmRevision = film && typeof film === "object" &&
      typeof (film as Record<string, unknown>).rev === "string"
      ? (film as Record<string, unknown>).rev as string
      : asString(target.rev);

    this.snapshot = {
      projectId: asString(target.projectId),
      film,
      assetsModel: this.snapshot.assetsModel,
      assetMode: asFilmStudioAssetMode(target.assetMode),
      libraryAssets: Array.isArray(target.libraryAssets) ? target.libraryAssets.slice() : [],
      aiDirectorModel: this.snapshot.aiDirectorModel,
      clipInspectorEmptyMessage: this.snapshot.clipInspectorEmptyMessage,
      revision: filmRevision,
      canvasElementSelection: asCanvasElementSelection(target.selectedElement),
      selectedId: asString(target.selectedId),
      selectedIds: this.selectedIdsProxy,
      selectedIdsVersion: this.snapshot.selectedIdsVersion,
      selectionAnchor: asString(target.selectionAnchor),
      playhead: asFiniteNumber(target.playhead, 0),
      playing: target.playing === true,
      duration: Math.max(0.001, asFiniteNumber(target.duration, 10)),
      pixelsPerSecond: Math.max(12, Math.min(120, asFiniteNumber(target.pxPerSec, 36))),
      timelineGesturePreview: null,
      timelineSnapGuide: null,
      timelineDropTarget: null,
      timelineActiveDragIds: null,
      timelineGestureContext: null,
      timelineEnvelopeGesture: null,
      timelineEnvelopePreview: null,
      timelineWaveformSources: {},
      timelineContextMenu: null,
      timelineSkipNextClipClick: asBoolean(target.skipNextClipClick),
      timelineClipboard: asTimelineClipboard(target.clipClipboard),
      timelineVisible: false,
      toolbarVisible: this.snapshot.toolbarVisible,
      timelineToolbarVisible: this.snapshot.timelineToolbarVisible,
      scrubVisible: this.snapshot.scrubVisible,
      clipInspectorVisible: this.snapshot.clipInspectorVisible,
      canvasInspectorVisible: this.snapshot.canvasInspectorVisible,
      canvasElementInspectMode: target.elementInspect === true,
      pendingExternalRevision: asString(target.pendingExternalRevision),
      insertMode: target.insertMode === true,
      overwriteMode: target.overwriteMode === true,
      snapEnabled: target.snapEnabled !== false,
      envelopeMode: target.envelopeMode === true,
      slideMode: target.slideMode === true,
      slipMode: target.slipMode === true,
      rendering: target.rendering === true,
      exportRangeStartFrame: asRangeFrame(target.exportRangeStartFrame),
      exportRangeEndFrame: asRangeFrame(target.exportRangeEndFrame),
      exportRangeProjectId: asString(target.exportRangeProjectId),
      exportRangeRevision: asString(target.exportRangeRevision),
      busy: target.busy === true,
      broken: target.broken === true,
      pendingTransaction: asPendingTransaction(target.pendingTransaction),
    };
    this.boundLegacyTarget = target;
    this.publish(this.snapshot);

    const bindings: Array<[string, keyof FilmStudioStoreSnapshot]> = [
      ["projectId", "projectId"],
      ["assetMode", "assetMode"],
      ["libraryAssets", "libraryAssets"],
      ["data", "film"],
      ["rev", "revision"],
      ["selectedElement", "canvasElementSelection"],
      ["selectedId", "selectedId"],
      ["selectedIds", "selectedIds"],
      ["selectionAnchor", "selectionAnchor"],
      ["playhead", "playhead"],
      ["playing", "playing"],
      ["duration", "duration"],
      ["pxPerSec", "pixelsPerSecond"],
      ["drag", "timelineGestureContext"],
      ["envelopeDrag", "timelineEnvelopeGesture"],
      ["pendingExternalRevision", "pendingExternalRevision"],
      ["skipNextClipClick", "timelineSkipNextClipClick"],
      ["elementInspect", "canvasElementInspectMode"],
      ["clipClipboard", "timelineClipboard"],
      ["insertMode", "insertMode"],
      ["overwriteMode", "overwriteMode"],
      ["snapEnabled", "snapEnabled"],
      ["envelopeMode", "envelopeMode"],
      ["slideMode", "slideMode"],
      ["slipMode", "slipMode"],
      ["rendering", "rendering"],
      ["exportRangeStartFrame", "exportRangeStartFrame"],
      ["exportRangeEndFrame", "exportRangeEndFrame"],
      ["exportRangeProjectId", "exportRangeProjectId"],
      ["exportRangeRevision", "exportRangeRevision"],
      ["busy", "busy"],
      ["broken", "broken"],
      ["pendingTransaction", "pendingTransaction"],
    ];
    for (const [legacyKey, storeKey] of bindings) {
      Object.defineProperty(target, legacyKey, {
        configurable: true,
        enumerable: true,
        get: () => this.snapshot[storeKey],
        set: (nextValue: unknown) => this.setValue(storeKey, nextValue),
      });
    }
  }
}

export const filmStore = new FilmStore();
window.filmStudioStore = filmStore;
