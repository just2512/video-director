import React, {useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore} from "react";
import type {FilmOperation} from "./film-timeline-contract";
import {filmTimelineMath, type FilmTimelineMathBridge, type FilmTimelineSnapCandidate} from "./film-timeline-math";
import {
  filmTimelineGestureController,
  type FilmTimelineMoveControllerInput,
  type FilmTimelineMoveGestureSnapshot,
  type FilmTimelineMoveTrackSnapshot,
  type FilmTimelineGestureStartMode,
} from "./film-timeline-gesture-controller";
import {
  filmStore,
  type FilmStudioAssetMode,
  type FilmStudioStoreBridge,
  type FilmStudioStoreSnapshot,
  type FilmStudioTimelineGesturePreview,
  type FilmStudioTimelineGesturePreviewGeometry,
  type FilmStudioTimelineSnapGuide,
  type FilmStudioTimelineDropTarget,
  type FilmStudioTimelineActiveDragIds,
  type FilmStudioTimelineEnvelopePoint,
  type FilmStudioTimelineEnvelopePreview,
  type FilmStudioTimelineWaveformSource,
  type FilmStudioTimelineWaveformSources,
  type FilmStudioTimelineContextMenu,
  type FilmStudioCanvasElementSelection,
  type FilmStudioTimelineSurfaceClip,
  type FilmStudioTimelineSurfaceTrack,
  type FilmStudioTimelineSurfaceModel,
} from "./film-store";
import {createPortal, flushSync} from "react-dom";
import {createRoot, type Root} from "react-dom/client";
import {FilmScopesPanel} from "./FilmScopesPanel";
import {HistoryStudioPanel} from "./HistoryStudioPanel";
import {
  WorkbenchGate,
  WorkbenchGatesProvider,
  WorkbenchHost,
  deriveWorkbenchGates,
  useWorkbenchGates,
  useWorkbenchPlugins,
} from "./WorkbenchHost";

type Rect = {x?: number; y?: number; width?: number; height?: number};
type FilmStudioGesturePointerInput = Pick<PointerEvent,"pointerId"|"clientX"|"clientY"|"preventDefault"> & {
  skipAutoScroll?: boolean;
};

type FilmStudioGestureCancellationInput = Pick<PointerEvent,"pointerId"> &
  Partial<Pick<PointerEvent,"preventDefault"|"stopPropagation">>;

const cancelReactClipGesture = (
  event:FilmStudioGestureCancellationInput,
  reason?:string,
):boolean => {
  const gesture = filmStore.getField("timelineGestureContext");
  if (!gesture || gesture.pointerId !== event.pointerId) return false;
  event.preventDefault?.();
  event.stopPropagation?.();
  if (reason) window.filmStudioRecordTimelineGestureCancellation?.(event,reason);
  flushSync(() => {
    filmStore.setField("timelineGesturePreview",null);
    filmStore.setField("timelineSnapGuide",null);
    filmStore.setField("timelineDropTarget",null);
    filmStore.setField("timelineActiveDragIds",null);
    filmStore.setField("timelineGestureContext",null);
  });
  if (reason) {
    window.filmStudioShowTimelineStatus?.(
      "React 时间线手势已取消（"+reason+"）；瞬态预览已清理，未回退到旧版编辑路径。","error"
    );
  }
  window.filmStudioFlushPendingExternalRevision?.();
  return true;
};

window.filmStudioCancelReactClipGesture = cancelReactClipGesture;

const dispatchReactClipGesturePreview = (event:FilmStudioGesturePointerInput):void => {
  const bridge = window.filmStudioReactTimeline;
  if (!bridge || typeof bridge.previewClipGesture !== "function") {
    cancelReactClipGesture(event,"React typed preview bridge unavailable");
    return;
  }
  try {
    bridge.previewClipGesture(event);
  } catch (error) {
    cancelReactClipGesture(
      event,"previewClipGesture threw: "+String(error instanceof Error ? error.stack || error.message : error)
    );
  }
};

let reactClipClickSuppressionGeneration = 0;
const clearReactClipClickSuppression = ():void => {
  reactClipClickSuppressionGeneration += 1;
  filmStore.setField("timelineSkipNextClipClick",false);
};
const suppressReactClipClick = ():void => {
  const generation = ++reactClipClickSuppressionGeneration;
  filmStore.setField("timelineSkipNextClipClick",true);
  window.setTimeout(() => {
    if (generation === reactClipClickSuppressionGeneration) {
      filmStore.setField("timelineSkipNextClipClick",false);
    }
  },500);
};

function useFilmStoreField<K extends keyof FilmStudioStoreSnapshot>(key: K): FilmStudioStoreSnapshot[K] {
  const subscribe = useCallback((listener: () => void) => filmStore.subscribeField(key, listener), [key]);
  const getSnapshot = useCallback(() => filmStore.getField(key), [key]);
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

const formatFilmTime = (value: number): string => {
  const time = Math.max(0, Number(value) || 0);
  const minutes = Math.floor(time / 60);
  const seconds = time - minutes * 60;
  return String(minutes).padStart(2, "0") + ":" + seconds.toFixed(3).padStart(6, "0");
};

const resolveReactClipGesturePreview = (
  event:FilmStudioGesturePointerInput,
  forCommit = false,
): FilmOperation[] | undefined => {
  const before = filmStore.getSnapshot();
  const firstGesture = before.timelineGestureContext;
  if (!firstGesture || firstGesture.pointerId !== event.pointerId) return;
  const scroll = document.getElementById("fs-timeline-scroll");
  if (!scroll) return;
  const scrollDelta = scroll.scrollLeft-firstGesture.startScrollLeft;
  const pointerDelta = event.clientX-firstGesture.startX;
  if (!firstGesture.active && Math.hypot(pointerDelta+scrollDelta,event.clientY-firstGesture.startY) < 5) return;

  if (!firstGesture.active) {
    filmStore.setField("timelineGestureContext",{...firstGesture,active:true});
  }
  const state = filmStore.getSnapshot();
  const gesture = state.timelineGestureContext;
  if (!gesture || gesture.pointerId !== event.pointerId) return;
  const film = timelineRecord(state.film);
  const {tracks,candidates} = reactMoveGestureSnapshot(event,state,gesture);
  const rawFps = Number(film.fps);
  const frameRate = Number.isFinite(rawFps) && rawFps > 0
    ? Math.max(1,Math.min(120,rawFps)) : 30;
  const rawDeltaSeconds = filmTimelineMath.dragDeltaSeconds(
    pointerDelta,scrollDelta,state.pixelsPerSecond
  );
  const publish = (
    preview:FilmStudioTimelineGesturePreview,
    snap:FilmTimelineSnapCandidate | null,
  ) => {
    if (forCommit) return;
    filmStore.setField("timelineGesturePreview",preview);
    filmStore.setField("timelineSnapGuide",snap ? {
      at:Math.max(0,snap.at),
      kind:String(snap.kind || "时间点"),
      title:"吸附到 "+String(snap.kind || "时间点")+" · "+formatFilmTime(snap.at),
    } : null);
  };

  if (gesture.mode === "move") {
    const minimumStart = gesture.members.reduce(
      (minimum,member) => Math.min(minimum,member.originalAt),Number.POSITIVE_INFINITY
    );
    const targetTrackId = gesture.targetTrackId || gesture.trackId;
    const input:FilmTimelineMoveControllerInput = {
      gesture: {
        members:gesture.members,
        trackId:gesture.trackId,
        originalTrackIndex:gesture.originalTrackIndex,
        trackOrder:gesture.trackOrder,
        targetTrackId,
        invalidTargetMessage:gesture.invalidTargetMessage,
      },
      tracks,
      targetTrackId,
      minimumStart,
      rawDeltaSeconds,
      candidates,
      pixelsPerSecond:state.pixelsPerSecond,
      thresholdPixels:8,
      snapEnabled:state.snapEnabled,
      frameRate,
    };
    const result = filmTimelineGestureController.buildMovePreview(input);
    if (forCommit) return result.operations ?? [];
    publish(result.preview,result.resolution.snapCandidate);
    return undefined;
  }

  if (gesture.mode === "trim-start" || gesture.mode === "trim-end") {
    if (gesture.originalAt === undefined || gesture.originalEnd === undefined) {
      publish(null,null);
      return forCommit ? [] : undefined;
    }
    const result = filmTimelineGestureController.resolveTrimGesture({
      clipId:gesture.id,
      edge:gesture.mode === "trim-start" ? "start" : "end",
      originalAt:gesture.originalAt,
      originalEnd:gesture.originalEnd,
      clipTag:gesture.clipTag || "video",
      sourceIn:gesture.originalSourceIn ?? 0,
      playbackSpeed:gesture.originalSpeed ?? 1,
      rawDeltaSeconds,
      candidates,
      pixelsPerSecond:state.pixelsPerSecond,
      thresholdPixels:8,
      snapEnabled:state.snapEnabled,
      frameRate,
    });
    if (forCommit) return result ? [result.operation] : [];
    publish(result ? {[gesture.id]:result.preview} : null,result?.resolution.snapCandidate ?? null);
    return undefined;
  }

  if (gesture.mode === "roll") {
    const {leftClipId,rightClipId, rightAt,leftDuration,rightDuration} = gesture;
    if (!leftClipId || !rightClipId || rightAt === undefined ||
        leftDuration === undefined || rightDuration === undefined) {
      publish(null,null);
      return forCommit ? [] : undefined;
    }
    const result = filmTimelineGestureController.resolveRollGesture({
      leftClipId,
      rightClipId,
      activeClipId:gesture.id,
      rightAt,
      leftDuration,
      rightDuration,
      rawDeltaSeconds,
      candidates,
      pixelsPerSecond:state.pixelsPerSecond,
      thresholdPixels:8,
      snapEnabled:state.snapEnabled,
      frameRate,
    });
    if (forCommit) {
      return result && Math.abs(result.resolution.deltaSeconds) >= 0.001
        ? [result.operation] : [];
    }
    publish(result?.preview ?? null,result?.resolution.snapCandidate ?? null);
    return undefined;
  }

  if (gesture.mode === "slide") {
    const {leftClipId,centerClipId,rightClipId,centerAt,rightAt,leftDuration,centerDuration,rightDuration} = gesture;
    if (!leftClipId || !centerClipId || !rightClipId || centerAt === undefined || rightAt === undefined ||
        leftDuration === undefined || centerDuration === undefined || rightDuration === undefined) {
      publish(null,null);
      return forCommit ? [] : undefined;
    }
    const result = filmTimelineGestureController.resolveSlideGesture({
      leftClipId,
      centerClipId,
      rightClipId,
      centerAt,
      rightAt,
      leftDuration,
      centerDuration,
      rightDuration,
      rawDeltaSeconds,
      candidates,
      pixelsPerSecond:state.pixelsPerSecond,
      thresholdPixels:8,
      snapEnabled:state.snapEnabled,
      frameRate,
    });
    if (forCommit) {
      return result && Math.abs(result.resolution.deltaSeconds) >= 0.001
        ? [result.operation] : [];
    }
    publish(result?.preview ?? null,result?.resolution.snapCandidate ?? null);
    return undefined;
  }

  const result = filmTimelineGestureController.resolveSlipGesture({
    clipId:gesture.id,
    rawDeltaSeconds,
    playbackSpeed:gesture.originalSpeed ?? 1,
    snapEnabled:state.snapEnabled,
    frameRate,
  });
  if (forCommit) {
    return result && Math.abs(result.resolution.sourceDeltaSeconds) >= 0.001
      ? [result.operation] : [];
  }
  publish(result?.preview ?? null,null);
  return undefined;
};
type TimelineRecord = Record<string, unknown>;

const timelineRecord = (value: unknown): TimelineRecord =>
  value && typeof value === "object" && !Array.isArray(value) ? value as TimelineRecord : {};

type ReactMoveGestureSnapshot = {
  film: unknown;
  playhead: number;
  pixelsPerSecond: number;
  signature: string;
  tracks: FilmTimelineMoveTrackSnapshot[];
  candidates: FilmTimelineSnapCandidate[];
};

// Both the React drop-target validator and move-preview resolver run for the
// same native pointer event. Share this read-only snapshot so large timelines
// are cloned and scanned for snap points once per event, not twice.
const reactMoveGestureSnapshots = new WeakMap<object, ReactMoveGestureSnapshot>();

const reactMoveGestureSnapshot = (
  event: object,
  state: FilmStudioStoreSnapshot,
  gesture: NonNullable<FilmStudioStoreSnapshot["timelineGestureContext"]>,
): ReactMoveGestureSnapshot => {
  const excludedIds = gesture.mode === "move"
    ? gesture.members.map(member => member.id)
    : gesture.mode === "roll"
      ? [gesture.leftClipId,gesture.rightClipId].filter((id): id is string => !!id)
      : gesture.mode === "slide"
        ? [gesture.leftClipId,gesture.centerClipId,gesture.rightClipId].filter((id): id is string => !!id)
        : [gesture.id];
  const signature = gesture.mode + "\u001f" + gesture.id + "\u001f" + excludedIds.join("\u001e");
  const cached = reactMoveGestureSnapshots.get(event);
  if (cached && cached.film === state.film && cached.playhead === state.playhead &&
      cached.pixelsPerSecond === state.pixelsPerSecond && cached.signature === signature) {
    return cached;
  }

  const film = timelineRecord(state.film);
  const rawTracks = Array.isArray(film.tracks) ? film.tracks : [];
  const tracks:FilmTimelineMoveTrackSnapshot[] = rawTracks.map(rawTrack => {
    const track = timelineRecord(rawTrack);
    const rawClips = Array.isArray(track.clips) ? track.clips : [];
    return {
      id:String(track.id ?? ""),
      attrs:timelineRecord(track.attrs),
      clips:rawClips.map(rawClip => {
        const clip = timelineRecord(rawClip);
        return {
          id:String(clip.id ?? ""),
          at:clip.at,
          end:clip.end,
          attrs:timelineRecord(clip.attrs),
        };
      }),
    };
  });

  const selectedIds = new Set(excludedIds);
  const selectedClipStartIsPlayhead = excludedIds.some(id => {
    for (const track of tracks) {
      const clip = (track.clips || []).find(item => item.id === id);
      if (!clip) continue;
      const at = Number(clip.at);
      return Number.isFinite(at) && Math.abs(filmTimelineMath.secondsToPixels(
        at-state.playhead,state.pixelsPerSecond
      )) <= 0.5;
    }
    return false;
  });
  const candidates:FilmTimelineSnapCandidate[] = [{at:0,kind:"片头"}];
  if (!selectedClipStartIsPlayhead) candidates.push({at:state.playhead,kind:"播放头"});
  for (const track of tracks) {
    for (const clip of track.clips || []) {
      if (selectedIds.has(clip.id)) continue;
      const at = Number(clip.at);
      if (Number.isFinite(at)) candidates.push({at,kind:"片段入点"});
      const end = Number(clip.end);
      if (Number.isFinite(end)) candidates.push({at:end,kind:"片段出点"});
    }
  }
  const snapshot = {film:state.film,playhead:state.playhead,
    pixelsPerSecond:state.pixelsPerSecond,signature,tracks,candidates};
  reactMoveGestureSnapshots.set(event,snapshot);
  return snapshot;
};


const timelineKeyframeMarks = (
  tag: string,
  attrs: TimelineRecord,
  duration: number | null,
): Array<{at: number; properties: string[]}> => {
  const raw = attrs["data-film-keyframes"];
  if (tag === "audio" || typeof raw !== "string" || !raw.trim() ||
      duration == null || !Number.isFinite(duration) || duration <= 0) return [];
  let channels: unknown;
  try { channels = JSON.parse(raw); } catch { return []; }
  if (!Array.isArray(channels)) return [];
  const grouped = new Map<string, {at: number; properties: string[]}>();
  for (const rawChannel of channels) {
    const channel = timelineRecord(rawChannel);
    if (!Array.isArray(channel.keyframes)) continue;
    const property = String(channel.property || "");
    for (const rawPoint of channel.keyframes) {
      const point = timelineRecord(rawPoint);
      const at = Number(point.at);
      if (!Number.isFinite(at) || at < 0 || at > duration + 0.001) continue;
      const boundedAt = Math.max(0, Math.min(duration, Number(at.toFixed(3))));
      const key = String(boundedAt);
      let entry = grouped.get(key);
      if (!entry) {
        entry = {at:boundedAt,properties:[]};
        grouped.set(key,entry);
      }
      if (property && !entry.properties.includes(property)) entry.properties.push(property);
    }
  }
  return Array.from(grouped.values()).sort((a,b) => a.at-b.at).slice(0,500);
};

const timelineEnvelopePoints = (
  attrs: TimelineRecord,
  duration: number | null,
): FilmStudioTimelineEnvelopePoint[] => {
  const raw = attrs.volume_envelope;
  if (typeof raw === "string" && raw) {
    try {
      const parsed: unknown = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        const points = parsed.map(item => {
          const point = timelineRecord(item);
          return {t:Number(point.t),v:Number(point.v)};
        }).filter(point => Number.isFinite(point.t) && Number.isFinite(point.v));
        if (points.length) return points;
      }
    } catch {
      // Retain the legacy flat-envelope fallback for malformed keyframe data.
    }
  }
  const fallbackDuration = Math.max(0.04, duration == null || !Number.isFinite(duration) ? 0.04 : duration);
  return [{t:0,v:1},{t:fallbackDuration,v:1}];
};

const buildTimelineSurfaceModel = (
  filmValue: unknown,
  projectId: string,
  duration: number,
  pixelsPerSecond: number,
  selectedIds: readonly string[],
): FilmStudioTimelineSurfaceModel | null => {
  const film = timelineRecord(filmValue);
  if (film.exists !== true || !Array.isArray(film.tracks)) return null;
  const safeDuration = Number.isFinite(duration) ? Math.max(0,duration) : 0;
  const scale = Number.isFinite(pixelsPerSecond) && pixelsPerSecond > 0 ? pixelsPerSecond : 36;
  const laneWidth = Math.max(720,Math.ceil(filmTimelineMath.secondsToPixels(safeDuration,scale)));
  const tickCount = Math.min(240,Math.ceil(safeDuration/5));
  const ticks = Array.from({length:tickCount+1},(_,index) => {
    const at = Math.min(safeDuration,index*5);
    return {at,label:formatFilmTime(at),left:filmTimelineMath.secondsToPixels(at,scale)};
  });
  const rawMarkers = Array.isArray(film.markers) ? film.markers : [];
  const markers = rawMarkers.map(rawMarker => {
    const marker = timelineRecord(rawMarker);
    const id = String(marker.id ?? "");
    const at = Number(marker.at);
    const label = String(marker.label ?? "").trim();
    if (!id || !label || !Number.isFinite(at) || at < 0) return null;
    return {id,at,label,left:filmTimelineMath.secondsToPixels(at,scale)};
  }).filter((marker): marker is {id:string;at:number;label:string;left:number} => marker !== null);
  const tracks: FilmTimelineSurfaceTrack[] = film.tracks.map(rawTrack => {
    const track = timelineRecord(rawTrack);
    const attrs = timelineRecord(track.attrs);
    const id = String(track.id ?? "");
    const rawClips = Array.isArray(track.clips) ? track.clips : [];
    const clips: FilmTimelineSurfaceClip[] = rawClips.map(rawClip => {
      const clip = timelineRecord(rawClip);
      const clipAttrs = timelineRecord(clip.attrs);
      const clipId = String(clip.id ?? "");
      const tag = String(clip.tag || "");
      const atValue = Number(clip.at);
      const at = Number.isFinite(atValue) ? atValue : 0;
      const rawDuration = clip.duration;
      const parsedDuration = rawDuration == null ? null : Number(rawDuration);
      const clipDuration = parsedDuration == null || !Number.isFinite(parsedDuration) ? null : parsedDuration;
      const assetId = clipAttrs["data-asset-id"] || "";
      const thumbnail = assetId && tag !== "audio"
        ? "/api/asset_thumbnail?asset_id=" + encodeURIComponent(String(assetId)) +
          "&project_id=" + encodeURIComponent(projectId)
        : "";
      const sourceStartNumber = Number(clip.src_in);
      const sourceStart = Number.isFinite(sourceStartNumber) ? sourceStartNumber || 0 : 0;
      const sourceEnd = typeof clip.src_out === "number" && Number.isFinite(clip.src_out) ? clip.src_out : null;
      const locked = Object.prototype.hasOwnProperty.call(clipAttrs,"data-clip-locked");
      return {
        id:clipId,
        trackId:id,
        tag,
        title:String(clipAttrs.title || (tag === "unmatched" ? "\u672a\u5339\u914d\u7d20\u6750" : tag === "gap" ? "有意留白" : clipId)),
        unmatchedRequirement:String(clipAttrs["data-unmatched-requirement"] || ""),
        unmatchedReason:String(clipAttrs["data-unmatched-reason"] || "UNSPECIFIED"),
        at,
        left:filmTimelineMath.clipLeft(at,scale),
        width:filmTimelineMath.clipWidth(clipDuration,scale,24,2,0,false),
        atLabel:formatFilmTime(at),
        durationLabel:clipDuration == null ? "" : " · " + clipDuration.toFixed(2) + "s",
        selected:selectedIds.includes(clipId),
        thumbnail:String(thumbnail),
        duration:clipDuration,
        keyframeMarks:timelineKeyframeMarks(tag,clipAttrs,clipDuration),
        waveform:tag === "audio",
        waveformKey:String(clip.media_url || "").split("#",1)[0],
        sourceStart,
        sourceEnd,
        envelope:(tag === "audio" || tag === "video") && clipDuration != null,
        envelopePoints:timelineEnvelopePoints(clipAttrs,clipDuration),
        locked,
        trimHandles:clipDuration != null && !locked,
      };
    });
    return {
      id,
      label:String(attrs["data-label"] || id),
      locked:Object.prototype.hasOwnProperty.call(attrs,"locked"),
      syncLocked:Object.prototype.hasOwnProperty.call(attrs,"sync-lock"),
      hidden:Object.prototype.hasOwnProperty.call(attrs,"hidden"),
      muted:Object.prototype.hasOwnProperty.call(attrs,"muted"),
      clips,
    };
  });
  return {laneWidth,totalWidth:132+laneWidth,pixelsPerSecond:scale,ticks,tracks,markers};
};


export type CanvasElementSelection = FilmStudioCanvasElementSelection;
type FilmClipInspectorValues = {
  at: string;
  speed: string;
  volume: string;
  muted: "true" | "false";
  fadeIn: string;
  fadeOut: string;
  title: string;
};
export interface FilmClipInspectorModel {
  id: string;
  tag: string;
  at: number;
  duration: number | null;
  attrs: Record<string, string>;
  fps?: number;
  trackLocked?: boolean;
}
type FilmKeyframeProperty = "x"|"y"|"scale"|"scale_x"|"scale_y"|"rotation"|"opacity"|"blur"|"camera_x"|"camera_y"|"camera_scale"|"offset_x"|"offset_y";
type FilmKeyframePreset = "linear"|"ease_in"|"ease_out"|"ease_in_out";
type FilmKeyframeBezier = {type:"bezier";x1:number;y1:number;x2:number;y2:number};
type FilmKeyframeWindow =
  | {type:"window";preset:FilmKeyframePreset;start:number;end:number}
  | {type:"window";curve:FilmKeyframeBezier;start:number;end:number};
type FilmKeyframeEasing = FilmKeyframePreset|FilmKeyframeBezier|FilmKeyframeWindow;
const DEFAULT_FILM_BEZIER: Omit<FilmKeyframeBezier,"type"> = {x1:.25,y1:.1,x2:.25,y2:1};
type FilmKeyframePoint = {at:number;value:number;easing:FilmKeyframeEasing};
type FilmKeyframeChannel = {property:FilmKeyframeProperty;keyframes:FilmKeyframePoint[]};
const FILM_KEYFRAME_PROPERTIES: Array<{value:FilmKeyframeProperty;label:string;min:number;max:number;initial:number}> = [
  {value:"x",label:"水平位置 X",min:0,max:1,initial:.5},
  {value:"y",label:"垂直位置 Y",min:0,max:1,initial:.5},
  {value:"scale",label:"整体缩放",min:.1,max:5,initial:1},
  {value:"scale_x",label:"水平缩放",min:.1,max:5,initial:1},
  {value:"scale_y",label:"垂直缩放",min:.1,max:5,initial:1},
  {value:"rotation",label:"旋转角度",min:-3600,max:3600,initial:0},
  {value:"opacity",label:"不透明度",min:0,max:1,initial:1},
  {value:"blur",label:"模糊",min:0,max:100,initial:0},
  {value:"camera_x",label:"镜头中心 X",min:0,max:1,initial:.5},
  {value:"camera_y",label:"镜头中心 Y",min:0,max:1,initial:.5},
  {value:"camera_scale",label:"镜头缩放",min:.1,max:5,initial:1},
  {value:"offset_x",label:"水平偏移",min:-10000,max:10000,initial:0},
  {value:"offset_y",label:"垂直偏移",min:-10000,max:10000,initial:0},
];
const keyframeInfo = (property:FilmKeyframeProperty) => FILM_KEYFRAME_PROPERTIES.find(item=>item.value===property)!;
const parseBezierEasing = (raw:any):FilmKeyframeBezier|null => {
  if(!raw||typeof raw!=="object"||raw.type!=="bezier")return null;
  const values={x1:Number(raw.x1),y1:Number(raw.y1),x2:Number(raw.x2),y2:Number(raw.y2)};
  if(Object.values(values).some(value=>!Number.isFinite(value)||value<0||value>1)||values.x1>values.x2)return null;
  return {type:"bezier",x1:values.x1,y1:values.y1,x2:values.x2,y2:values.y2};
};
const bezierCurveFor = (easing:FilmKeyframeEasing):FilmKeyframeBezier|null => {
  if(typeof easing==="string")return null;
  if(easing.type==="bezier")return easing;
  return "curve" in easing ? easing.curve : null;
};
const parseFilmKeyframes = (raw:string):FilmKeyframeChannel[] => {
  if(!raw)return [];
  try {
    const input=JSON.parse(raw);
    if(!Array.isArray(input))return [];
    const result:FilmKeyframeChannel[]=[];
    for(const channel of input){
      if(!channel||!FILM_KEYFRAME_PROPERTIES.some(item=>item.value===channel.property)||!Array.isArray(channel.keyframes)||result.some(item=>item.property===channel.property))continue;
      const points:FilmKeyframePoint[]=channel.keyframes.filter((point:any)=>point&&Number.isFinite(Number(point.at))&&Number.isFinite(Number(point.value)))
        .map((point:any)=>{
          const rawEasing=point.easing||"linear";
          let easing:FilmKeyframeEasing="linear";
          if(typeof rawEasing==="string"&&["linear","ease_in","ease_out","ease_in_out"].includes(rawEasing)){
            easing=rawEasing as FilmKeyframePreset;
          }else if(rawEasing&&typeof rawEasing==="object"&&rawEasing.type==="bezier"){
            easing=parseBezierEasing(rawEasing)||"linear";
          }else if(rawEasing&&typeof rawEasing==="object"&&rawEasing.type==="window"
            &&Number.isFinite(Number(rawEasing.start))&&Number.isFinite(Number(rawEasing.end))
            &&Number(rawEasing.start)>=0&&Number(rawEasing.end)<=1&&Number(rawEasing.end)>Number(rawEasing.start)){
            const curve=parseBezierEasing(rawEasing.curve);
            if(curve){
              easing={type:"window",curve,start:Number(rawEasing.start),end:Number(rawEasing.end)};
            }else if(["linear","ease_in","ease_out","ease_in_out"].includes(rawEasing.preset)){
              easing={type:"window",preset:rawEasing.preset as FilmKeyframePreset,start:Number(rawEasing.start),end:Number(rawEasing.end)};
            }
          }
          return {at:Number(point.at),value:Number(point.value),easing};
        })
        .sort((a:FilmKeyframePoint,b:FilmKeyframePoint)=>a.at-b.at);
      if(points.length)result.push({property:channel.property,keyframes:points});
    }
    return result;
  } catch { return []; }
};
const clampKeyframe = (value:number,min:number,max:number)=>Math.max(min,Math.min(max,value));
const keyframeEase = (t:number,easing:FilmKeyframeEasing):number=>{
  const x=clampKeyframe(t,0,1);
  const presetValue=(value:number,preset:FilmKeyframePreset):number=>{
    const v=clampKeyframe(value,0,1);
    if(preset==="ease_in")return v*v;
    if(preset==="ease_out")return 1-(1-v)*(1-v);
    if(preset==="ease_in_out")return v<.5?2*v*v:1-Math.pow(-2*v+2,2)/2;
    return v;
  };
  const bezierValue=(value:number,curve:FilmKeyframeBezier):number=>{
    const target=clampKeyframe(value,0,1);
    const cubic=(u:number,a:number,b:number)=>{
      const inverse=1-u;
      return 3*inverse*inverse*u*a+3*inverse*u*u*b+u*u*u;
    };
    if(target<=0||target>=1)return target;
    let low=0,high=1;
    for(let i=0;i<28;i++){
      const middle=(low+high)*.5;
      if(cubic(middle,curve.x1,curve.x2)<target)low=middle;else high=middle;
    }
    return clampKeyframe(cubic((low+high)*.5,curve.y1,curve.y2),0,1);
  };
  const baseValue=(value:number,spec:FilmKeyframePreset|FilmKeyframeBezier)=>
    typeof spec==="string"?presetValue(value,spec):bezierValue(value,spec);
  if(typeof easing==="string")return presetValue(x,easing);
  if(easing.type==="bezier")return bezierValue(x,easing);
  const start=clampKeyframe(easing.start,0,1),end=clampKeyframe(easing.end,0,1);
  if(end<=start)return x;
  const spec:FilmKeyframePreset|FilmKeyframeBezier="curve" in easing?easing.curve:easing.preset;
  const low=baseValue(start,spec),high=baseValue(end,spec);
  if(Math.abs(high-low)<1e-12)return x;
  return clampKeyframe((baseValue(start+(end-start)*x,spec)-low)/(high-low),0,1);
};
const keyframePath = (channel:FilmKeyframeChannel,duration:number,min:number,max:number)=>{
  if(duration<=0||channel.keyframes.length<2)return "";
  const x=(t:number)=>8+clampKeyframe(t/duration,0,1)*344;
  const y=(v:number)=>8+(1-(clampKeyframe(v,min,max)-min)/Math.max(1e-9,max-min))*72;
  const commands:string[]=[];
  for(let i=1;i<channel.keyframes.length;i++){
    const a=channel.keyframes[i-1],b=channel.keyframes[i],span=b.at-a.at;
    if(span<=0)continue;
    for(let j=0;j<=12;j++){
      if(i>1&&j===0)continue;
      const t=j/12,e=keyframeEase(t,b.easing);
      commands.push((commands.length?"L":"M")+x(a.at+span*t).toFixed(2)+" "+y(a.value+(b.value-a.value)*e).toFixed(2));
    }
  }
  return commands.join(" ");
};
interface CanvasInspectorBridge {
  render(element: CanvasElementSelection | null): void;
  renderClip(emptyMessage?: string): void;
  saveSelected(): Promise<void> | void;
  sync(element: CanvasElementSelection): void;
}
interface FilmStudioReactToolbarBridge {
  render(): void;
  renderTimeline(): void;
  renderScrub(): void;
}
type FilmStudioAssetClip = {
  id: string;
  tag: string;
  title: string;
  meta: string;
  thumbnail: string;
  selected: boolean;
};
type FilmStudioLibraryAsset = {
  id: string;
  kind: string;
  label: string;
  meta: string;
  duration: number | null;
};
type FilmStudioUnmatchedReplacePreview = {
  projectId: string;
  targetClipId: string;
  targetAt: number;
  targetDuration: number | null;
  requirement: string;
  revision: string;
  candidateAssetId: string;
  candidateKind: string;
  candidateLabel: string;
};
type FilmStudioMatchedReplacePreview = {
  projectId: string;
  targetClipId: string;
  targetTag: string;
  targetAt: number;
  targetDuration: number | null;
  targetSrc: string;
  targetLocked: boolean;
  revision: string;
  candidateAssetId: string;
  candidateKind: string;
  candidateLabel: string;
};
type FilmStudioAssetsModel = {
  clips: FilmStudioAssetClip[];
};
interface FilmStudioReactAssetsBridge {
  render(model: FilmStudioAssetsModel): void;
  clear(): void;
}
type FilmTimelineSurfaceClip = FilmStudioTimelineSurfaceClip;
type FilmTimelineSurfaceTrack = FilmStudioTimelineSurfaceTrack;
type FilmTimelineSurfaceModel = FilmStudioTimelineSurfaceModel;
type FilmTimelineContextMenu = FilmStudioTimelineContextMenu;
type FilmTimelineGesturePreviewGeometry = FilmStudioTimelineGesturePreviewGeometry;
type FilmTimelineGesturePreview = FilmStudioTimelineGesturePreview;
type FilmTimelineSnapGuide = FilmStudioTimelineSnapGuide;
type FilmTimelineDropTarget = FilmStudioTimelineDropTarget;
type FilmTimelineActiveDragIds = FilmStudioTimelineActiveDragIds;

interface FilmStudioReactTimelineBridge {
  renderSurface(): void;
  beginClipGesture(event:PointerEvent, context:{clipId:string;trimEdge:"start"|"end"|null;targetIsButton:boolean}):boolean;
  previewClipGesture(event:FilmStudioGesturePointerInput): void;
  prepareClipGestureCommit(event:FilmStudioGesturePointerInput): FilmOperation[] | undefined;
  endClipGesture(event:PointerEvent): Promise<void> | void;
  setGesturePreview(preview: FilmTimelineGesturePreview): void;
  setSnapGuide(guide: FilmTimelineSnapGuide): void;
  setTrackDropTarget(target: FilmTimelineDropTarget): void;
  setActiveDragIds(ids: FilmTimelineActiveDragIds): void;
  setEnvelopePreview(preview: FilmStudioTimelineEnvelopePreview): void;
  beginEnvelopeGesture(event: PointerEvent, context: {
    clipId: string; duration: number; points: FilmStudioTimelineEnvelopePoint[];
    rect: {left: number; top: number; width: number; height: number};
  }): boolean;
  moveEnvelopeGesture(event: PointerEvent, rect: {left: number; top: number; width: number; height: number}): void;
  endEnvelopeGesture(event: Pick<PointerEvent,"pointerId">): Promise<void>;
  cancelEnvelopeGesture(event: Pick<PointerEvent,"pointerId">): void;
  cancelClipGesture(event: Pick<PointerEvent,"pointerId">): void;
  clearSurface(): void;
  hasSurface(): boolean;
  openContextMenu(model: FilmTimelineContextMenu): void;
  closeContextMenu(): void;
  isContextMenuOpen(): boolean;
  zoom(direction: number, anchorClientX?: number): void;
}
type FilmStudioAiMessage = {text: string; role: string};
type FilmStudioAiOperationPreview = {
  id: string; action: string; target: string; detail: string; before: string; after: string;
};
type FilmStudioAiProposal = {
  summary: string; operationCount: number; baseRevision: string;
  operationPreviews: FilmStudioAiOperationPreview[];
  affectedClips: string[];
  affectedTruncatedCount: number;
  truncatedCount: number;
} | null;
type FilmStudioAiDirectorModel = {messages: FilmStudioAiMessage[]; proposal: FilmStudioAiProposal; currentRevision: string};
interface FilmStudioReactAiBridge {
  render(model: FilmStudioAiDirectorModel): void;
}

declare global {
  interface Window {
    filmStudioReactInspector?: CanvasInspectorBridge;
    filmStudioReactToolbar?: FilmStudioReactToolbarBridge;
    filmStudioSaveSelectedElement?: () => Promise<void> | void;
    filmStudioCommitCanvasElement?: (operation: Extract<FilmOperation, {op:"element_set"}>, options?: {allowInspectorDraft?: boolean}) => Promise<void> | void;
    filmStudioShowInspectorError?: (message: string) => void;
    filmStudioCommitInspectorOperations?: (ops: FilmOperation[]) => Promise<void> | void;
    filmStudioSetClipLock?: (clipId: string, locked: boolean) => Promise<void> | void;
    filmStudioCopyGrade?: (clipId?: string) => boolean;
    filmStudioPasteGrade?: (targetIds?: string[]) => Promise<boolean>;
    filmStudioApplyGradeToSelected?: (sourceClipId?: string) => Promise<boolean>;
    filmStudioGradeClipboardState?: () => {
      projectId: string; hasClipboard: boolean; hasGrade: boolean; grade: string | null;
    };
    filmStudioSeek?: (value: string | number) => void;
    filmStudioScrub?: (value: string | number) => void;
    filmStudioJumpToKeyframe?: (clipId: string, at: number) => void;
    filmStudioAddTimelineMarker?: () => Promise<unknown> | unknown;
    filmStudioEditTimelineMarker?: (markerId: string) => Promise<unknown> | unknown;
    filmStudioSetExportRangeIn?: () => number | null;
    filmStudioSetExportRangeOut?: () => number | null;
    filmStudioClearExportRange?: () => boolean;
    filmStudioRenderRange?: () => Promise<void> | void;
    filmStudioTimelineMath?: FilmTimelineMathBridge;
    filmStudioTimelineController?: typeof filmTimelineGestureController;
    filmStudioZoom?: (direction: number, anchorClientX?: number) => void;
    filmStudioStore?: FilmStudioStoreBridge;
    filmStudioReactAssets?: FilmStudioReactAssetsBridge;
    filmStudioReactTimeline?: FilmStudioReactTimelineBridge;
    filmStudioReactAi?: FilmStudioReactAiBridge;
    filmStudioAsk?: () => Promise<void> | void;
    filmStudioSelectClip?: (clipId: string) => void;
    filmStudioClickClip?: (clipId: string, event: MouseEvent) => void;
    filmStudioPrepareClipGestureStart?: (event:PointerEvent, context:{clipId:string;trimEdge:"start"|"end"|null;targetIsButton:boolean}) => {mode:FilmTimelineGestureStartMode}|null;
    filmStudioBeginClipDrag?: (event: PointerEvent, element: HTMLElement) => boolean | void;
    filmStudioBeginClipGesture?: (event: PointerEvent, context: {
      clipId: string; trimEdge: "start" | "end" | null; targetIsButton: boolean;
    }) => boolean | void;
    filmStudioMoveClipGesture?: (event: FilmStudioGesturePointerInput) => void;
    filmStudioEndClipGesture?: (event: PointerEvent) => Promise<void> | void;
    filmStudioCommitPreparedClipOperations?: (operations:FilmOperation[]) => Promise<boolean>;
    filmStudioRecordTimelineGestureCancellation?: (event:FilmStudioGestureCancellationInput,reason:string) => void;
    filmStudioCancelReactClipGesture?: (event:FilmStudioGestureCancellationInput,reason?:string) => boolean;
    filmStudioCancelClipGesture?: (event: PointerEvent) => void;
    filmStudioOwnsClipGesturePointer?: (pointerId: number) => boolean;
    filmStudioBeginEnvelopeGesture?: (event: PointerEvent, context: {clipId: string; rect: {left: number; top: number; width: number; height: number}}) => boolean;
    filmStudioMoveEnvelopeGesture?: (event: PointerEvent, rect: {left: number; top: number; width: number; height: number}) => void;
    filmStudioEndEnvelopeGesture?: (event: PointerEvent) => Promise<void> | void;
    filmStudioCancelEnvelopeGesture?: (event: PointerEvent) => void;
    filmStudioOwnsEnvelopeGesturePointer?: (pointerId: number) => boolean;
    filmStudioCanBeginEnvelopeGesture?: () => boolean;
    filmStudioCommitEnvelopePoints?: (clipId: string, points: FilmStudioTimelineEnvelopePoint[]) => Promise<boolean>;
    filmStudioFlushPendingExternalRevision?: () => boolean;
    filmStudioShowTimelineStatus?: (message: string, kind?: string) => void;
    filmStudioOpenTimelineContextMenu?: (clipId: string, clientX: number, clientY: number) => void;
    filmStudioContextMenuAction?: (action: string, clipId: string, requestedDuration?: string) => void;
    filmStudioToggleTrackLock?: (trackId: string) => Promise<boolean> | void;
    filmStudioToggleTrackFlag?: (trackId: string, field: string) => Promise<boolean> | void;
    filmStudioShowAssetMode?: (mode: string) => void;
    filmStudioAddAsset?: (assetId: string) => Promise<void> | void;
  }
}

const asNumber = (value: unknown, fallback: number): number => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const buildClipInspectorModel = (
  filmValue: unknown,
  selectedId: string,
): FilmClipInspectorModel | null => {
  const film = timelineRecord(filmValue);
  if (film.exists !== true || !selectedId || !Array.isArray(film.tracks)) return null;
  const fps = Math.max(1,Math.min(60,asNumber(film.fps,30)));
  for (const rawTrack of film.tracks) {
    const track = timelineRecord(rawTrack);
    const trackAttrs = timelineRecord(track.attrs);
    const rawClips = Array.isArray(track.clips) ? track.clips : [];
    for (const rawClip of rawClips) {
      const clip = timelineRecord(rawClip);
      if (String(clip.id ?? "") !== selectedId) continue;
      const durationNumber = clip.duration == null ? null : Number(clip.duration);
      const duration = durationNumber == null || !Number.isFinite(durationNumber) ? null : durationNumber;
      const attrs = timelineRecord(clip.attrs) as Record<string,string>;
      return {
        id:selectedId,
        tag:String(clip.tag || ""),
        at:asNumber(clip.at ?? attrs.at,0),
        duration,
        attrs,
        fps,
        trackLocked:Object.prototype.hasOwnProperty.call(trackAttrs,"locked"),
      };
    }
  }
  return null;
};

const toLibraryAsset = (asset: Record<string, unknown>): FilmStudioLibraryAsset => {
  const id=String(asset.asset_id || asset.id || "");
  const kind=String(asset.type || "").toLowerCase();
  const label=String(asset.description || asset.name || asset.filename || id);
  const rawDuration=Number(asset.duration);
  const duration=asset.duration == null || !Number.isFinite(rawDuration) ? null : rawDuration;
  const source=asset.source;
  return {
    id,kind,label,duration,
    meta:kind.toUpperCase()+(duration ? " · "+duration.toFixed(2)+"s" : "")+(source ? " · "+String(source) : ""),
  };
};

const normalizeLibraryAssets = (source: unknown[]): FilmStudioLibraryAsset[] => source
  .filter((asset): asset is Record<string, unknown> =>
    !!asset && typeof asset === "object" && !Array.isArray(asset))
  .filter(asset => ["video","image","audio"].includes(String(asset.type || "").toLowerCase()))
  .map(toLibraryAsset);

const matchedReplaceAssetKind = (clipTag: string): string => {
  if (clipTag === "video") return "video";
  if (clipTag === "audio") return "audio";
  if (clipTag === "img" || clipTag === "iframe") return "image";
  return "";
};

const assetThumbnailUrl = (assetId: string, projectId: string): string =>
  "/api/asset_thumbnail?asset_id=" + encodeURIComponent(assetId) +
  "&project_id=" + encodeURIComponent(projectId);

type ClipInspectorBuildResult =
  | {ok: true; ops: FilmOperation[]}
  | {ok: false; message: string};

type CanvasElementFormValues = {
  text: string; left: string; top: string; width: string; height: string;
  color: string; backgroundEnabled: boolean; backgroundColor: string;
  opacity: string; fontWeight: string; textAlign: string; lineHeight: string; letterSpacing: string;
  fontSize: string; rotate: string;
};
type CanvasElementBuildResult =
  | {ok:true; operation:Extract<FilmOperation,{op:"element_set"}>; changed:boolean}
  | {ok:false; message:string};

/** Validate and build a single element_set intent before the revision-checked JS commit bridge. */
export const buildCanvasElementOperation = (
  element: CanvasElementSelection,
  form: CanvasElementFormValues,
): CanvasElementBuildResult => {
  if (!element.clipId || !element.selector.trim()) return {ok:false,message:"画布元素缺少片段 ID 或 selector；请重新选择元素。"};
  const ranges:Array<[string,string,number,number]>=[
    ["左坐标",form.left,-100000,100000],["上坐标",form.top,-100000,100000],
    ["宽度",form.width,1,10000],["高度",form.height,1,10000],
    ["字号",form.fontSize,1,1000],["旋转角度",form.rotate,-3600,3600],
  ];
  const values:Record<string,number>={};
  for(const [label,raw,min,max] of ranges){
    if(!raw.trim())return {ok:false,message:label+"必须填写有效数字。"};
    const value=Number(raw);
    if(!Number.isFinite(value)||value<min||value>max)return {ok:false,message:label+"必须在 "+min+" 到 "+max+" 之间。"};
    values[label]=value;
  }
  if(!/^#[0-9a-f]{6}$/i.test(form.color) || !/^#[0-9a-f]{6}$/i.test(form.backgroundColor)) {
    return {ok:false,message:"颜色必须是有效的 RGB 颜色。"};
  }
  if(element.textEditable&&form.text.length>4000)return {ok:false,message:"画布元素文本不能超过 4000 个字符。"};
  if(!form.opacity.trim() || !Number.isFinite(Number(form.opacity)) || Number(form.opacity)<0 || Number(form.opacity)>1) {
    return {ok:false,message:"不透明度必须是 0 到 1 之间的有效数字。"};
  }
  if(!form.fontWeight.trim() || !Number.isInteger(Number(form.fontWeight)) || Number(form.fontWeight)<100
      || Number(form.fontWeight)>900 || Number(form.fontWeight)%100!==0) {
    return {ok:false,message:"字重必须是 100 到 900 之间、以 100 为步进的整数。"};
  }
  if(!["left","center","right","justify","start","end"].includes(form.textAlign)) {
    return {ok:false,message:"文字对齐方式无效。"};
  }

  const rect=element.localRect||element.rect||{};
  const styles=element.styles||{};
  const style:Record<string,string>={};
  const nextLeft=values["左坐标"],nextTop=values["上坐标"];
  const nextWidth=values["宽度"],nextHeight=values["高度"];
  const leftChanged=Math.abs(nextLeft-asNumber(rect.x,0))>0.11;
  const topChanged=Math.abs(nextTop-asNumber(rect.y,0))>0.11;
  const widthChanged=Math.abs(nextWidth-asNumber(rect.width,1))>0.11;
  const heightChanged=Math.abs(nextHeight-asNumber(rect.height,1))>0.11;
  const geometryChanged=leftChanged||topChanged||widthChanged||heightChanged;
  // Position is not an Inspector field: materialize it only when geometry changes.
  if(geometryChanged&&String(styles.position||"")!=="fixed")style.position="fixed";
  if(leftChanged)style.left=nextLeft.toFixed(2)+"px";
  if(topChanged)style.top=nextTop.toFixed(2)+"px";
  if(widthChanged)style.width=nextWidth.toFixed(2)+"px";
  if(heightChanged)style.height=nextHeight.toFixed(2)+"px";
  if(toHexColor(String(styles.color||"#ffffff")).toLowerCase()!==form.color.toLowerCase())style.color=form.color;

  const currentFontSize=asNumber(parseFloat(styles.fontSize),24);
  if(Math.abs(values["字号"]-currentFontSize)>0.01)style.fontSize=values["字号"].toFixed(2)+"px";
  if(Math.abs(values["旋转角度"]-rotateDegrees(styles))>0.01)style.rotate=values["旋转角度"].toFixed(2)+"deg";

  const currentBackground = String(styles.backgroundColor || "transparent");
  const currentBackgroundTransparent = isTransparentBackground(currentBackground);
  if(form.backgroundEnabled) {
    if(currentBackgroundTransparent || toHexColor(currentBackground).toLowerCase()!==form.backgroundColor.toLowerCase()) {
      style.backgroundColor=form.backgroundColor;
    }
  } else if(!currentBackgroundTransparent) {
    // Unchecking an existing fill means explicitly restoring transparency.
    style.backgroundColor="transparent";
  }
  const currentOpacity=asNumber(styles.opacity,1);
  if(Math.abs(Number(form.opacity)-currentOpacity)>1e-5)style.opacity=Number(form.opacity).toFixed(3);
  if(normalizedFontWeight(styles.fontWeight)!==Number(form.fontWeight))style.fontWeight=String(Number(form.fontWeight));
  const currentTextAlign=String(styles.textAlign||"left");
  if(currentTextAlign!==form.textAlign)style.textAlign=form.textAlign;

  const appendOptionalCssLength=(key:"lineHeight"|"letterSpacing",raw:string,label:string):string|null=>{
    const value=raw.trim();
    // Blank means preserve the current CSS value (including keywords such as "normal").
    if(!value)return null;
    const match=value.match(/^(-?(?:\d+(?:\.\d+)?|\.\d+))(px|%|em|rem|vh|vw)?$/i);
    if(!match||value.length>120)return label+"必须是有效 CSS 长度值。";
    const magnitude=Number(match[1]);
    if(!Number.isFinite(magnitude))return label+"必须是有限数字。";
    if(key==="lineHeight"&&magnitude<=0)return "行高必须大于 0。";
    if(key==="letterSpacing"&&Math.abs(magnitude)>1000)return "字间距绝对值不能超过 1000。";
    if(String(styles[key]||"").trim()!==value)style[key]=value;
    return null;
  };
  const lineHeightError=appendOptionalCssLength("lineHeight",form.lineHeight,"行高");
  if(lineHeightError)return {ok:false,message:lineHeightError};
  const letterSpacingError=appendOptionalCssLength("letterSpacing",form.letterSpacing,"字间距");
  if(letterSpacingError)return {ok:false,message:letterSpacingError};

  const textChanged=Boolean(element.textEditable)&&form.text!==String(element.text||"");
  const operation:Extract<FilmOperation,{op:"element_set"}>={op:"element_set",clip:element.clipId,selector:element.selector,style};
  if(textChanged)operation.text=form.text;
  return {ok:true,operation,changed:Object.keys(style).length>0||textChanged};
};
const readCanvasElementForm=():CanvasElementFormValues|null=>{
  const ids=["fs-element-text","fs-element-left","fs-element-top","fs-element-width","fs-element-height","fs-element-color",
    "fs-element-background-enabled","fs-element-background-color","fs-element-opacity","fs-element-font-weight","fs-element-text-align",
    "fs-element-line-height","fs-element-letter-spacing","fs-element-font-size","fs-element-rotate"];
  const fields=ids.map(id=>document.getElementById(id) as HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement|null);
  if(fields.some(field=>!field))return null;
  const [text,left,top,width,height,color,backgroundEnabled,backgroundColor,opacity,fontWeight,textAlign,lineHeight,letterSpacing,fontSize,rotate]=fields as Array<HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement>;
  return {
    text:text.value,left:left.value,top:top.value,width:width.value,height:height.value,color:color.value,
    backgroundEnabled:(backgroundEnabled as HTMLInputElement).checked,backgroundColor:backgroundColor.value,
    opacity:opacity.value,fontWeight:fontWeight.value,textAlign:textAlign.value,lineHeight:lineHeight.value,
    letterSpacing:letterSpacing.value,fontSize:fontSize.value,rotate:rotate.value
  };
};

/** Typed intent builder; persistence remains in Studio's revision-checked commit path. */
export const buildClipInspectorOperations = (
  clip: FilmClipInspectorModel,
  form: FilmClipInspectorValues,
): ClipInspectorBuildResult => {
  const attrs = clip.attrs || {};
  const ops: FilmOperation[] = [];
  if (clip.trackLocked) {
    return {ok: false, message: "所在轨道已锁定；请先解锁轨道再修改片段属性。"};
  }
  if (Object.prototype.hasOwnProperty.call(attrs, "data-clip-locked")) {
    return {ok: false, message: "该片段已锁定；请先解锁再修改属性。"};
  }
  const appendNumber = (
    field: "at" | "speed" | "volume",
    raw: string,
    minimum: number,
    maximum: number | null,
    fallback: number,
    label: string,
  ): string | null => {
    if (!raw.trim()) return label + "必须填写有效数字。";
    const value = Number(raw);
    if (!Number.isFinite(value) || value < minimum || (maximum !== null && value > maximum)) {
      return label + "超出允许范围。";
    }
    const previousRaw = attrs[field];
    const previousValue = previousRaw == null ? fallback : Number(previousRaw);
    const previous = Number.isFinite(previousValue) ? previousValue : fallback;
    if (Math.abs(previous - value) > 1e-5) {
      ops.push({op:"set", clip:clip.id, field, value});
    }
    return null;
  };

  let error = appendNumber("at", form.at, 0, null, clip.at, "时间位置");
  if (error) return {ok:false, message:error};
  const mediaControls = clip.tag === "video" || clip.tag === "audio";
  if (mediaControls) {
    error = appendNumber("speed", form.speed, 0.25, 4, 1, "速度");
    if (error) return {ok:false, message:error};
    error = appendNumber("volume", form.volume, 0, 2, 1, "音量");
    if (error) return {ok:false, message:error};
  }

  const title = String(form.title || "");
  if (String(attrs.title || "") !== title) {
    ops.push({op:"set", clip:clip.id, field:"title", value:title || null});
  }

  if (clip.duration != null && clip.tag !== "gap") {
    if (!form.fadeIn.trim() || !form.fadeOut.trim()) {
      return {ok:false, message:"淡入/淡出必须填写有效数字。"};
    }
    const fadeIn = Number(form.fadeIn), fadeOut = Number(form.fadeOut);
    if (!Number.isFinite(fadeIn) || !Number.isFinite(fadeOut)
      || fadeIn < 0 || fadeOut < 0 || fadeIn > 60 || fadeOut > 60) {
      return {ok:false, message:"淡入/淡出必须是 0–60 秒的有效数字。"};
    }
    if (fadeIn + fadeOut > clip.duration + 0.001) {
      return {ok:false, message:"淡入与淡出时长之和不能超过片段时长。"};
    }
    const previousFade = String(attrs.fade || "0,0").split(",");
    if (Math.abs(Number(previousFade[0] || 0) - fadeIn) > 0.001
      || Math.abs(Number(previousFade[1] || 0) - fadeOut) > 0.001) {
      ops.push({
        op:"set", clip:clip.id, field:"fade",
        value:(fadeIn > 0 || fadeOut > 0) ? fadeIn.toFixed(3) + "," + fadeOut.toFixed(3) : null,
      });
    }
  }

  if (mediaControls) {
    const currentlyMuted = Object.prototype.hasOwnProperty.call(attrs, "muted");
    const muted = form.muted === "true";
    if (currentlyMuted !== muted) ops.push({op:"set", clip:clip.id, field:"muted", value:muted});
  }
  return {ok:true, ops};
};


export const FILM_CLIP_COPY_FIELDS = [
  "speed", "volume", "muted", "fade", "title", "data-film-grade", "data-film-keyframes",
] as const;
export type FilmClipCopyField = typeof FILM_CLIP_COPY_FIELDS[number];
export type FilmClipCopyValue = number | boolean | string | null | Record<string, unknown>;
export interface FilmClipAttributeClipboard {
  projectId: string;
  sourceId: string;
  fields: FilmClipCopyField[];
  values: Partial<Record<FilmClipCopyField, FilmClipCopyValue>>;
}
type FilmClipAttributeCopyResult =
  | {ok: true; clipboard: FilmClipAttributeClipboard}
  | {ok: false; message: string};
type FilmClipAttributeApplyResult =
  | {ok: true; ops: FilmOperation[]}
  | {ok: false; message: string};

const FILM_CLIP_COPY_FIELD_LABELS: Record<FilmClipCopyField, string> = {
  speed: "速度",
  volume: "音量",
  muted: "静音",
  fade: "淡入淡出",
  title: "标题",
  "data-film-grade": "调色 Grade",
  "data-film-keyframes": "视觉关键帧",
};

// One per-project clipboard shared by every inspected clip. Values are captured
// at copy time so later edits to the source clip cannot leak into the batch.
let filmClipAttributeClipboard: FilmClipAttributeClipboard | null = null;

const copyFieldFadeValues = (raw: unknown): [number, number] => {
  if (raw == null || raw === "") return [0, 0];
  const parts = String(raw).split(",");
  const fadeIn = Number(parts[0]), fadeOut = Number(parts[1]);
  return [Number.isFinite(fadeIn) ? fadeIn : 0, Number.isFinite(fadeOut) ? fadeOut : 0];
};

/** Capture the selected fields from the inspected clip before any commit. */
export const buildClipAttributeCopy = (
  clip: FilmClipInspectorModel,
  fields: readonly FilmClipCopyField[],
  projectId: string,
): FilmClipAttributeCopyResult => {
  const selected = FILM_CLIP_COPY_FIELDS.filter(field => fields.includes(field));
  if (!selected.length) return {ok: false, message: "请至少选择一个要复制的属性。"};
  const attrs = clip.attrs || {};
  const values: Partial<Record<FilmClipCopyField, FilmClipCopyValue>> = {};
  for (const field of selected) {
    if (field === "speed" || field === "volume") {
      const raw = attrs[field];
      const value = raw == null || raw === "" ? 1 : Number(raw);
      if (!Number.isFinite(value)) {
        return {ok: false, message: "源片段的" + FILM_CLIP_COPY_FIELD_LABELS[field] + "不是有效数字，已拒绝复制。"};
      }
      values[field] = value;
    } else if (field === "muted") {
      values[field] = Object.prototype.hasOwnProperty.call(attrs, "muted");
    } else if (field === "fade") {
      values[field] = attrs.fade == null ? null : String(attrs.fade);
    } else if (field === "title") {
      values[field] = attrs.title == null ? null : String(attrs.title);
    } else if (field === "data-film-keyframes") {
      values[field] = attrs["data-film-keyframes"] == null ? null : String(attrs["data-film-keyframes"]);
    } else {
      const raw = attrs["data-film-grade"];
      if (raw == null || raw === "") {
        values[field] = null;
      } else {
        let parsed: unknown;
        try {
          parsed = JSON.parse(String(raw));
        } catch {
          return {ok: false, message: "源片段的调色 Grade 不是合法 JSON，已拒绝复制。"};
        }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          return {ok: false, message: "源片段的调色 Grade 不是 JSON 对象，已拒绝复制。"};
        }
        values[field] = parsed as Record<string, unknown>;
      }
    }
  }
  return {ok: true, clipboard: {projectId, sourceId: clip.id, fields: selected, values}};
};

const clipCopyFieldSupportsTarget = (field: FilmClipCopyField, target: FilmClipInspectorModel): boolean => {
  const tag = target.tag;
  if (field === "speed" || field === "volume" || field === "muted") {
    return tag === "video" || tag === "audio";
  }
  if (field === "fade") {
    // The FilmDocument only accepts fade on time-based media with a known duration.
    return target.duration != null && tag !== "gap" && tag !== "unmatched";
  }
  if (field === "data-film-grade") return tag === "video" || tag === "img";
  if (field === "data-film-keyframes") {
    return target.duration != null && tag !== "audio" && tag !== "unmatched" && tag !== "gap";
  }
  return true;
};

const clipCopyFieldEqualsTarget = (
  field: FilmClipCopyField,
  value: FilmClipCopyValue,
  target: FilmClipInspectorModel,
): boolean => {
  const attrs = target.attrs || {};
  if (field === "speed" || field === "volume") {
    const raw = attrs[field];
    const current = raw == null || raw === "" ? 1 : Number(raw);
    return Number.isFinite(current) && typeof value === "number" && Math.abs(current - value) <= 1e-5;
  }
  if (field === "muted") {
    return Object.prototype.hasOwnProperty.call(attrs, "muted") === (value === true);
  }
  if (field === "fade") {
    const [currentIn, currentOut] = copyFieldFadeValues(attrs.fade);
    const [nextIn, nextOut] = copyFieldFadeValues(value);
    return Math.abs(currentIn - nextIn) <= 1e-3 && Math.abs(currentOut - nextOut) <= 1e-3;
  }
  if (field === "title") {
    return String(attrs.title ?? "") === String(value ?? "");
  }
  if (field === "data-film-keyframes") {
    return String(attrs["data-film-keyframes"] ?? "") === String(value ?? "");
  }
  const raw = attrs["data-film-grade"];
  if (raw == null || raw === "") return value == null;
  try {
    return JSON.stringify(JSON.parse(String(raw))) === JSON.stringify(value);
  } catch {
    return false;
  }
};

/** Fail-closed batch intent builder; the caller still commits through the revision-checked bridge. */
export const buildClipAttributeApply = (
  targets: readonly FilmClipInspectorModel[],
  clipboard: FilmClipAttributeClipboard | null,
): FilmClipAttributeApplyResult => {
  if (!clipboard || !clipboard.fields.length) {
    return {ok: false, message: "还没有可应用的属性；请先复制属性。"};
  }
  if (!targets.length) {
    return {ok: false, message: "没有可应用的目标片段；请先多选其他片段。"};
  }
  for (const target of targets) {
    if (target.trackLocked) {
      return {ok: false, message: "目标片段 " + target.id + " 所在轨道已锁定；整批已拒绝，未提交。"};
    }
    if (Object.prototype.hasOwnProperty.call(target.attrs || {}, "data-clip-locked")) {
      return {ok: false, message: "目标片段 " + target.id + " 已锁定；整批已拒绝，未提交。"};
    }
    for (const field of clipboard.fields) {
      if (!clipCopyFieldSupportsTarget(field, target)) {
        return {ok: false, message: "属性「" + FILM_CLIP_COPY_FIELD_LABELS[field] +
          "」不支持目标片段 " + target.id + "（" + target.tag + "）；整批已拒绝，未提交。"};
      }
      if (!Object.prototype.hasOwnProperty.call(clipboard.values, field)) {
        return {ok: false, message: "剪贴板缺少属性「" + FILM_CLIP_COPY_FIELD_LABELS[field] +
          "」；请重新复制属性。"};
      }
    }
  }
  const ops: FilmOperation[] = [];
  for (const target of targets) {
    for (const field of clipboard.fields) {
      const value = clipboard.values[field] as FilmClipCopyValue;
      if (clipCopyFieldEqualsTarget(field, value, target)) continue;
      if (field === "speed" || field === "volume") {
        ops.push({op:"set", clip:target.id, field, value:Number(value)});
      } else if (field === "muted") {
        ops.push({op:"set", clip:target.id, field:"muted", value:value === true});
      } else if (field === "data-film-grade") {
        ops.push({op:"set", clip:target.id, field:"data-film-grade",
          value:value == null ? null : value as Record<string, unknown>});
      } else {
        const stringValue = value == null ? null
          : field === "title" && value === "" ? null : String(value);
        ops.push({op:"set", clip:target.id, field, value:stringValue});
      }
    }
  }
  return {ok:true, ops};
};

export interface FilmClipAttributeTargetSummary {
  total: number;
  compatibleIds: string[];
  incompatible: Array<{id: string; message: string}>;
}

/**
 * Live compatibility preview for the current multi-selection. It reuses the same
 * fail-closed checks as buildClipAttributeApply so the summary can never promise
 * an apply that the commit path would reject.
 */
export const summarizeClipAttributeTargets = (
  targets: readonly FilmClipInspectorModel[],
  clipboard: FilmClipAttributeClipboard | null,
): FilmClipAttributeTargetSummary => {
  const compatibleIds: string[] = [];
  const incompatible: Array<{id: string; message: string}> = [];
  for (const target of targets) {
    const result = buildClipAttributeApply([target], clipboard);
    if (result.ok) compatibleIds.push(target.id);
    else incompatible.push({id: target.id, message: result.message});
  }
  return {total: targets.length, compatibleIds, incompatible};
};

const toHexColor = (value: string): string => {
  const text = String(value || "").trim();
  const rgb = text.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i);
  if (rgb) return "#" + rgb.slice(1, 4).map((part) =>
    Math.max(0, Math.min(255, Number(part))).toString(16).padStart(2, "0")
  ).join("");
  if (/^#[0-9a-f]{6}$/i.test(text)) return text;
  if (/^#[0-9a-f]{3}$/i.test(text)) {
    return "#" + text.slice(1).split("").map((part) => part + part).join("");
  }
  return "#ffffff";
};

const isTransparentBackground = (value: string): boolean => {
  const text = String(value || "").trim().toLowerCase();
  if (!text || text === "transparent") return true;
  const rgba = text.match(/^rgba\(\s*[^,]+,\s*[^,]+,\s*[^,]+,\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*\)$/i);
  return Boolean(rgba && Number(rgba[1]) <= 0);
};

const normalizedFontWeight = (value: string): number => {
  const text = String(value || "").trim().toLowerCase();
  if (!text || text === "normal" || text === "lighter") return 400;
  if (text === "bold" || text === "bolder") return 700;
  const number = Number(text);
  return Number.isFinite(number)
    ? Math.max(100, Math.min(900, Math.round(number / 100) * 100))
    : 400;
};

const rotateDegrees = (styles: Record<string, string>): number => {
  const match = String(styles.rotate || "").match(/-?\d+(?:\.\d+)?/);
  return match ? Number(match[0]) : 0;
};

const FilmKeyframePlayheadLine: React.FC<{clipAt:number;clipDuration:number}> = ({clipAt,clipDuration}) => {
  const playhead=useFilmStoreField("playhead");
  const ratio=clipDuration > 0 ? clampKeyframe((playhead-clipAt)/clipDuration,0,1) : 0;
  const x=8+ratio*344;
  return <line x1={x} x2={x} y1="4" y2="84" className="fs-keyframe-playhead" />;
};

type FilmGradeExposureDomain = "display" | "linear";
type FilmGradeV1Key = "exposure_ev" | "contrast" | "temperature_shift" | "tint_shift" | "saturation";
type FilmGradeV2OnlyKey = "vibrance" | "highlights" | "shadows" | "whites" | "blacks";
type FilmGradeBasicKey = FilmGradeV1Key | FilmGradeV2OnlyKey;
type FilmGradeWheelName = "lift" | "gamma" | "gain";
type FilmGradeWheelChannel = "r" | "g" | "b" | "m";
type FilmGradeCurveName = "master" | "red" | "green" | "blue";
type FilmGradeHslBand = "red" | "orange" | "yellow" | "green" | "cyan" | "blue" | "purple" | "magenta";
type FilmGradeHslField = "hue" | "saturation" | "lightness";
type FilmGradeCurvePoint = [number, number];
type FilmGradeWheelValues = Record<FilmGradeWheelChannel, number>;
type FilmGradeWheelsValues = Record<FilmGradeWheelName, FilmGradeWheelValues>;
type FilmGradeCurveValues = Record<FilmGradeCurveName, FilmGradeCurvePoint[]>;
type FilmGradeHslBandValues = Record<FilmGradeHslField, number>;
type FilmGradeHslValues = Record<FilmGradeHslBand, FilmGradeHslBandValues>;
interface FilmGradeV3Values {
  wheels: FilmGradeWheelsValues;
  curves: FilmGradeCurveValues;
  hsl: FilmGradeHslValues;
}
interface FilmGradeWheelDraft {
  r: string;
  g: string;
  b: string;
  m: string;
}
interface FilmGradeHslBandDraft {
  hue: string;
  saturation: string;
  lightness: string;
}
const FILM_GRADE_V1_KEYS: FilmGradeV1Key[] = [
  "exposure_ev", "contrast", "temperature_shift", "tint_shift", "saturation",
];
const FILM_GRADE_V2_ONLY_KEYS: FilmGradeV2OnlyKey[] = [
  "vibrance", "highlights", "shadows", "whites", "blacks",
];
const FILM_GRADE_V1_DEFAULTS: Record<FilmGradeV1Key, number> = {
  exposure_ev: 0, contrast: 1, temperature_shift: 0, tint_shift: 0, saturation: 1,
};
const FILM_GRADE_V3_WHEELS: FilmGradeWheelName[] = ["lift", "gamma", "gain"];
const FILM_GRADE_V3_WHEEL_CHANNELS: FilmGradeWheelChannel[] = ["r", "g", "b", "m"];
const FILM_GRADE_V3_WHEEL_RANGES: Record<FilmGradeWheelName, {min: number; max: number; step: number; default: number}> = {
  lift: {min: -1, max: 1, step: 0.01, default: 0},
  gamma: {min: 0.01, max: 4, step: 0.01, default: 1},
  gain: {min: 0, max: 4, step: 0.01, default: 1},
};
const FILM_GRADE_V3_WHEEL_LABELS: Record<FilmGradeWheelName, string> = {
  lift: "Lift", gamma: "Gamma", gain: "Gain",
};
const FILM_GRADE_V3_CURVES: FilmGradeCurveName[] = ["master", "red", "green", "blue"];
const FILM_GRADE_V3_CURVE_LABELS: Record<FilmGradeCurveName, string> = {
  master: "Master", red: "Red", green: "Green", blue: "Blue",
};
const FILM_GRADE_V3_CURVE_MIN_POINTS = 2;
const FILM_GRADE_V3_CURVE_MAX_POINTS = 32;
const FILM_GRADE_V3_CURVE_X_GAP = 0.001;
const FILM_GRADE_V3_CURVE_PAD = 7;
const FILM_GRADE_V3_CURVE_PLOT = 86;
const FILM_GRADE_V3_HSL_BANDS: FilmGradeHslBand[] = [
  "red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta",
];
const FILM_GRADE_V3_HSL_FIELDS: FilmGradeHslField[] = ["hue", "saturation", "lightness"];
const FILM_GRADE_V3_HSL_RANGES: Record<FilmGradeHslField, {min: number; max: number; step: number}> = {
  hue: {min: -180, max: 180, step: 1},
  saturation: {min: -100, max: 100, step: 1},
  lightness: {min: -100, max: 100, step: 1},
};
const FILM_GRADE_V3_HSL_LABELS: Record<FilmGradeHslField, string> = {
  hue: "色相", saturation: "饱和度", lightness: "明度",
};
const FILM_GRADE_BASIC_RANGES: Record<FilmGradeBasicKey, [number, number]> = {
  exposure_ev: [-5, 5], contrast: [0, 4], temperature_shift: [-100, 100],
  tint_shift: [-100, 100], saturation: [0, 4], vibrance: [-100, 100],
  highlights: [-100, 100], shadows: [-100, 100], whites: [-100, 100], blacks: [-100, 100],
};
const FILM_GRADE_LUT_ASSET_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const gradeV3WheelsDefaults = (): Record<FilmGradeWheelName, FilmGradeWheelDraft> => ({
  lift: {r: "0", g: "0", b: "0", m: "0"},
  gamma: {r: "1", g: "1", b: "1", m: "1"},
  gain: {r: "1", g: "1", b: "1", m: "1"},
});
const gradeV3CurvesDefaults = (): FilmGradeCurveValues => ({
  master: [[0, 0], [1, 1]],
  red: [[0, 0], [1, 1]],
  green: [[0, 0], [1, 1]],
  blue: [[0, 0], [1, 1]],
});
const gradeV3HslDefaults = (): Record<FilmGradeHslBand, FilmGradeHslBandDraft> => ({
  red: {hue: "0", saturation: "0", lightness: "0"},
  orange: {hue: "0", saturation: "0", lightness: "0"},
  yellow: {hue: "0", saturation: "0", lightness: "0"},
  green: {hue: "0", saturation: "0", lightness: "0"},
  cyan: {hue: "0", saturation: "0", lightness: "0"},
  blue: {hue: "0", saturation: "0", lightness: "0"},
  purple: {hue: "0", saturation: "0", lightness: "0"},
  magenta: {hue: "0", saturation: "0", lightness: "0"},
});
interface FilmGradeDraft {
  exposure_ev: string;
  contrast: string;
  temperature_shift: string;
  tint_shift: string;
  saturation: string;
  vibrance: string;
  highlights: string;
  shadows: string;
  whites: string;
  blacks: string;
  exposureDomain: FilmGradeExposureDomain;
  lutAssetId: string;
  lutStrength: string;
  wheels: Record<FilmGradeWheelName, FilmGradeWheelDraft>;
  curves: FilmGradeCurveValues;
  hsl: Record<FilmGradeHslBand, FilmGradeHslBandDraft>;
  sourceVersion: 1 | 2 | 3;
  error: string;
}
interface FilmGradeLutOption {
  id: string;
  file: string;
  name?: string;
}
const gradeDraftDefaults = (): FilmGradeDraft => ({
  exposure_ev: "0", contrast: "1", temperature_shift: "0",
  tint_shift: "0", saturation: "1",
  vibrance: "0", highlights: "0", shadows: "0", whites: "0", blacks: "0",
  exposureDomain: "display",
  lutAssetId: "", lutStrength: "1",
  wheels: gradeV3WheelsDefaults(),
  curves: gradeV3CurvesDefaults(),
  hsl: gradeV3HslDefaults(),
  sourceVersion: 1, error: "",
});
const GRADE_DRAFT_DEFAULTS: FilmGradeDraft = gradeDraftDefaults();
const gradeParseError = (message: string): FilmGradeDraft => ({...gradeDraftDefaults(), error: message});
const gradeV3Error = (message: string): FilmGradeDraft =>
  gradeParseError("不支持的 Grade v3 形状：" + message);
const gradeRawNumber = (value: unknown): number =>
  typeof value === "number" ? value
    : typeof value === "string" && value.trim() !== "" ? Number(value) : Number.NaN;
const roundGradeNumber = (value: number): number => {
  if (!Number.isFinite(value)) return Number.NaN;
  const rounded = Number(value.toFixed(6));
  return rounded === 0 ? 0 : rounded;
};
const gradeV3ExactObject = (
  value: unknown, keys: readonly string[], label: string,
): Record<string, unknown> | string => {
  if (value === undefined) return label + " 缺少字段。";
  if (!value || typeof value !== "object" || Array.isArray(value)) return label + " 必须是对象。";
  const record = value as Record<string, unknown>;
  const unknown = Object.keys(record).filter(key => !keys.includes(key));
  if (unknown.length) return label + " 包含未知字段：" + unknown.join(", ") + "。";
  const missing = keys.filter(key => !Object.prototype.hasOwnProperty.call(record, key));
  if (missing.length) return label + " 缺少字段：" + missing.join(", ") + "。";
  return record;
};
const gradeV3NumberInRange = (value: unknown, low: number, high: number): number | null =>
  typeof value === "number" && Number.isFinite(value) && value >= low && value <= high ? value : null;
const parseGradeV3Curve = (value: unknown, label: string): FilmGradeCurvePoint[] | string => {
  if (!Array.isArray(value)) return label + " 必须是数组。";
  if (value.length < FILM_GRADE_V3_CURVE_MIN_POINTS || value.length > FILM_GRADE_V3_CURVE_MAX_POINTS) {
    return label + " 必须包含 2 到 32 个点。";
  }
  const points: FilmGradeCurvePoint[] = [];
  for (let index = 0; index < value.length; index++) {
    const point = value[index];
    if (!Array.isArray(point) || point.length !== 2) return label + "[" + index + "] 必须是 [x, y] 两个数字。";
    const x = gradeV3NumberInRange(point[0], 0, 1);
    const y = gradeV3NumberInRange(point[1], 0, 1);
    if (x === null || y === null) return label + "[" + index + "] 必须是 [0, 1] 范围内的有限数字。";
    if (index > 0) {
      const [prevX, prevY] = points[index - 1];
      if (x <= prevX) return label + "[" + index + "].x 必须严格递增。";
      if (y < prevY) return label + "[" + index + "].y 不能递减。";
    }
    points.push([x, y]);
  }
  if (points[0][0] !== 0 || points[points.length - 1][0] !== 1) {
    return label + " 首尾 x 必须分别为 0 和 1。";
  }
  return points;
};
const gradeV3CurveValid = (points: readonly FilmGradeCurvePoint[]): boolean => {
  if (!Array.isArray(points) || points.length < FILM_GRADE_V3_CURVE_MIN_POINTS
      || points.length > FILM_GRADE_V3_CURVE_MAX_POINTS) return false;
  for (let index = 0; index < points.length; index++) {
    const point = points[index];
    if (!Array.isArray(point) || point.length !== 2) return false;
    const [x, y] = point;
    if (!Number.isFinite(x) || !Number.isFinite(y) || x < 0 || x > 1 || y < 0 || y > 1) return false;
    if (index === 0) {
      if (x !== 0) return false;
    } else {
      const [prevX, prevY] = points[index - 1];
      if (x <= prevX || y < prevY) return false;
    }
  }
  return points[points.length - 1][0] === 1;
};
const parseFilmGradeV3Draft = (record: Record<string, unknown>): FilmGradeDraft => {
  const allowedTop = ["version", "space", "exposure_domain", "basic", "wheels", "curves", "hsl", "lut"];
  const unknownTop = Object.keys(record).filter(key => !allowedTop.includes(key));
  if (unknownTop.length) return gradeV3Error("包含未知字段：" + unknownTop.join(", ") + "。");
  if (record.space !== undefined && record.space !== "rec709") {
    return gradeV3Error("space 只支持 rec709。");
  }
  let exposureDomain: FilmGradeExposureDomain = "display";
  if (record.exposure_domain !== undefined) {
    if (record.exposure_domain !== "display" && record.exposure_domain !== "linear") {
      return gradeV3Error("exposure_domain 只支持 display 或 linear。");
    }
    exposureDomain = record.exposure_domain;
  }
  const allBasicKeys: FilmGradeBasicKey[] = [...FILM_GRADE_V1_KEYS, ...FILM_GRADE_V2_ONLY_KEYS];
  const basicCheck = gradeV3ExactObject(record.basic, allBasicKeys, "basic");
  if (typeof basicCheck === "string") return gradeV3Error(basicCheck);
  const numbers: Partial<Record<FilmGradeBasicKey, number>> = {};
  for (const key of allBasicKeys) {
    const range = FILM_GRADE_BASIC_RANGES[key];
    const number = gradeV3NumberInRange(basicCheck[key], range[0], range[1]);
    if (number === null) return gradeV3Error("basic." + key + " 无效或超出范围。");
    numbers[key] = number;
  }
  const wheelsCheck = gradeV3ExactObject(record.wheels, FILM_GRADE_V3_WHEELS, "wheels");
  if (typeof wheelsCheck === "string") return gradeV3Error(wheelsCheck);
  const wheelsDraft = gradeV3WheelsDefaults();
  for (const name of FILM_GRADE_V3_WHEELS) {
    const wheelCheck = gradeV3ExactObject(wheelsCheck[name], FILM_GRADE_V3_WHEEL_CHANNELS, "wheels." + name);
    if (typeof wheelCheck === "string") return gradeV3Error(wheelCheck);
    const range = FILM_GRADE_V3_WHEEL_RANGES[name];
    for (const channel of FILM_GRADE_V3_WHEEL_CHANNELS) {
      const number = gradeV3NumberInRange(wheelCheck[channel], range.min, range.max);
      if (number === null) return gradeV3Error("wheels." + name + "." + channel + " 无效或超出范围。");
      wheelsDraft[name][channel] = String(number);
    }
  }
  const curvesCheck = gradeV3ExactObject(record.curves, FILM_GRADE_V3_CURVES, "curves");
  if (typeof curvesCheck === "string") return gradeV3Error(curvesCheck);
  const curvesDraft = gradeV3CurvesDefaults();
  for (const name of FILM_GRADE_V3_CURVES) {
    const parsedCurve = parseGradeV3Curve(curvesCheck[name], "curves." + name);
    if (typeof parsedCurve === "string") return gradeV3Error(parsedCurve);
    const roundedCurve = parsedCurve.map(
      ([x, y]) => [roundGradeNumber(x), roundGradeNumber(y)] as FilmGradeCurvePoint);
    if (!gradeV3CurveValid(roundedCurve)) {
      return gradeV3Error("curves." + name + " 四舍五入后不满足严格递增或单调不减。");
    }
    curvesDraft[name] = parsedCurve;
  }
  const hslCheck = gradeV3ExactObject(record.hsl, FILM_GRADE_V3_HSL_BANDS, "hsl");
  if (typeof hslCheck === "string") return gradeV3Error(hslCheck);
  const hslDraft = gradeV3HslDefaults();
  for (const band of FILM_GRADE_V3_HSL_BANDS) {
    const bandCheck = gradeV3ExactObject(hslCheck[band], FILM_GRADE_V3_HSL_FIELDS, "hsl." + band);
    if (typeof bandCheck === "string") return gradeV3Error(bandCheck);
    for (const field of FILM_GRADE_V3_HSL_FIELDS) {
      const range = FILM_GRADE_V3_HSL_RANGES[field];
      const number = gradeV3NumberInRange(bandCheck[field], range.min, range.max);
      if (number === null) return gradeV3Error("hsl." + band + "." + field + " 无效或超出范围。");
      hslDraft[band][field] = String(number);
    }
  }
  let lutAssetId = "";
  let lutStrength = "1";
  if (record.lut !== undefined && record.lut !== null) {
    if (!record.lut || typeof record.lut !== "object" || Array.isArray(record.lut)) {
      return gradeV3Error("lut 必须是对象或 null。");
    }
    const lutCheck = record.lut as Record<string, unknown>;
    const unknownLut = Object.keys(lutCheck).filter(key => key !== "asset_id" && key !== "strength");
    if (unknownLut.length) return gradeV3Error("lut 包含未知字段：" + unknownLut.join(", ") + "。");
    if (typeof lutCheck.asset_id !== "string" || !FILM_GRADE_LUT_ASSET_ID.test(lutCheck.asset_id)) {
      return gradeV3Error("lut.asset_id 无效。");
    }
    const strength = gradeV3NumberInRange(
      lutCheck.strength === undefined ? 1 : lutCheck.strength, 0, 1);
    if (strength === null) return gradeV3Error("lut.strength 必须在 [0, 1] 范围内。");
    lutAssetId = lutCheck.asset_id;
    lutStrength = String(strength);
  }
  return {
    ...gradeDraftDefaults(),
    exposure_ev: String(numbers.exposure_ev ?? 0),
    contrast: String(numbers.contrast ?? 1),
    temperature_shift: String(numbers.temperature_shift ?? 0),
    tint_shift: String(numbers.tint_shift ?? 0),
    saturation: String(numbers.saturation ?? 1),
    vibrance: String(numbers.vibrance ?? 0),
    highlights: String(numbers.highlights ?? 0),
    shadows: String(numbers.shadows ?? 0),
    whites: String(numbers.whites ?? 0),
    blacks: String(numbers.blacks ?? 0),
    exposureDomain,
    lutAssetId,
    lutStrength,
    wheels: wheelsDraft,
    curves: curvesDraft,
    hsl: hslDraft,
    sourceVersion: 3,
  };
};
const parseFilmGradeDraft = (raw: string): FilmGradeDraft => {
  if (!raw) return gradeDraftDefaults();
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return gradeParseError("Grade 数据损坏：不是合法 JSON。");
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return gradeParseError("Grade 数据无效：必须是对象。");
  }
  const record = value as Record<string, unknown>;
  const version = record.version;
  if (version === 3) return parseFilmGradeV3Draft(record);
  if (version !== 1 && version !== 2) {
    return gradeParseError("不支持的 Grade 版本：" + String(version ?? "缺失") + "（仅支持 v1/v2/v3）。");
  }
  const allowedTop = version === 2
    ? ["version", "space", "exposure_domain", "basic", "lut"]
    : ["version", "space", "basic", "lut"];
  const unknownTop = Object.keys(record).filter(key => !allowedTop.includes(key));
  if (unknownTop.length) {
    return gradeParseError("Grade 包含未知字段：" + unknownTop.join(", ") + "。");
  }
  if (record.space !== undefined && record.space !== "rec709") {
    return gradeParseError("Grade space 只支持 rec709。");
  }
  const basicValue = record.basic;
  if (basicValue !== undefined || version === 2) {
    if (basicValue === null || typeof basicValue !== "object" || Array.isArray(basicValue)) {
      return gradeParseError("Grade basic 无效。");
    }
  }
  const basic = (basicValue ?? {}) as Record<string, unknown>;
  const numbers: Partial<Record<FilmGradeBasicKey, number>> = {};
  for (const key of FILM_GRADE_V1_KEYS) {
    if (!(key in basic)) continue;
    const number = gradeRawNumber(basic[key]);
    if (!Number.isFinite(number)) return gradeParseError("Grade basic." + key + " 不是有效数值。");
    numbers[key] = number;
  }
  const unknownBasic = Object.keys(basic).filter(key => !(FILM_GRADE_V1_KEYS as string[]).includes(key));
  if (version === 1) {
    if (unknownBasic.length) {
      return gradeParseError("v1 Grade 包含未知字段：" + unknownBasic.join(", ") + "。");
    }
  } else {
    const missing = FILM_GRADE_V2_ONLY_KEYS.filter(key => !(key in basic));
    if (missing.length) return gradeParseError("v2 Grade 缺少字段：" + missing.join(", ") + "。");
    for (const key of FILM_GRADE_V2_ONLY_KEYS) {
      const number = gradeRawNumber(basic[key]);
      if (!Number.isFinite(number)) return gradeParseError("Grade basic." + key + " 不是有效数值。");
      numbers[key] = number;
    }
  }
  let exposureDomain: FilmGradeExposureDomain = "display";
  if (record.exposure_domain !== undefined) {
    if (record.exposure_domain !== "display" && record.exposure_domain !== "linear") {
      return gradeParseError("Grade exposure_domain 只支持 display 或 linear。");
    }
    exposureDomain = record.exposure_domain;
  }
  let lutAssetId = "";
  let lutStrength = "1";
  if (record.lut !== undefined && record.lut !== null) {
    if (typeof record.lut !== "object" || Array.isArray(record.lut)) {
      return gradeParseError("Grade LUT 无效。");
    }
    const lut = record.lut as Record<string, unknown>;
    if (typeof lut.asset_id !== "string" || !lut.asset_id) {
      return gradeParseError("Grade LUT asset_id 无效。");
    }
    const strength = gradeRawNumber(lut.strength === undefined ? 1 : lut.strength);
    if (!Number.isFinite(strength)) return gradeParseError("Grade LUT 强度无效。");
    lutAssetId = lut.asset_id;
    lutStrength = String(strength);
  }
  return {
    ...gradeDraftDefaults(),
    exposure_ev: String(numbers.exposure_ev ?? FILM_GRADE_V1_DEFAULTS.exposure_ev),
    contrast: String(numbers.contrast ?? FILM_GRADE_V1_DEFAULTS.contrast),
    temperature_shift: String(numbers.temperature_shift ?? FILM_GRADE_V1_DEFAULTS.temperature_shift),
    tint_shift: String(numbers.tint_shift ?? FILM_GRADE_V1_DEFAULTS.tint_shift),
    saturation: String(numbers.saturation ?? FILM_GRADE_V1_DEFAULTS.saturation),
    vibrance: String(numbers.vibrance ?? 0),
    highlights: String(numbers.highlights ?? 0),
    shadows: String(numbers.shadows ?? 0),
    whites: String(numbers.whites ?? 0),
    blacks: String(numbers.blacks ?? 0),
    exposureDomain,
    lutAssetId,
    lutStrength,
    sourceVersion: version,
  };
};
const gradeDraftNumbers = (draft: FilmGradeDraft) => ({
  exposure_ev: Number(draft.exposure_ev),
  contrast: Number(draft.contrast),
  temperature_shift: Number(draft.temperature_shift),
  tint_shift: Number(draft.tint_shift),
  saturation: Number(draft.saturation),
  vibrance: Number(draft.vibrance),
  highlights: Number(draft.highlights),
  shadows: Number(draft.shadows),
  whites: Number(draft.whites),
  blacks: Number(draft.blacks),
  lutStrength: Number(draft.lutStrength),
});
const gradeDraftStrictNumber = (raw: string): number => raw.trim() === "" ? Number.NaN : Number(raw);
const gradeV3DraftValues = (draft: FilmGradeDraft): FilmGradeV3Values => {
  const wheels = {} as FilmGradeWheelsValues;
  for (const name of FILM_GRADE_V3_WHEELS) {
    const wheel = {} as FilmGradeWheelValues;
    for (const channel of FILM_GRADE_V3_WHEEL_CHANNELS) {
      wheel[channel] = gradeDraftStrictNumber(draft.wheels[name][channel]);
    }
    wheels[name] = wheel;
  }
  const curves = {} as FilmGradeCurveValues;
  for (const name of FILM_GRADE_V3_CURVES) {
    curves[name] = draft.curves[name].map(([x, y]) => [x, y] as FilmGradeCurvePoint);
  }
  const hsl = {} as FilmGradeHslValues;
  for (const band of FILM_GRADE_V3_HSL_BANDS) {
    hsl[band] = {
      hue: gradeDraftStrictNumber(draft.hsl[band].hue),
      saturation: gradeDraftStrictNumber(draft.hsl[band].saturation),
      lightness: gradeDraftStrictNumber(draft.hsl[band].lightness),
    };
  }
  return {wheels, curves, hsl};
};
const mapGradeWheel = (input: FilmGradeWheelValues, fn: (value: number) => number): FilmGradeWheelValues => ({
  r: fn(input.r), g: fn(input.g), b: fn(input.b), m: fn(input.m),
});
const mapGradeHsl = (input: FilmGradeHslBandValues, fn: (value: number) => number): FilmGradeHslBandValues => ({
  hue: fn(input.hue), saturation: fn(input.saturation), lightness: fn(input.lightness),
});
const roundGradeV3Values = (values: FilmGradeV3Values): FilmGradeV3Values => ({
  wheels: {
    lift: mapGradeWheel(values.wheels.lift, roundGradeNumber),
    gamma: mapGradeWheel(values.wheels.gamma, roundGradeNumber),
    gain: mapGradeWheel(values.wheels.gain, roundGradeNumber),
  },
  curves: {
    master: values.curves.master.map(([x, y]) => [roundGradeNumber(x), roundGradeNumber(y)] as FilmGradeCurvePoint),
    red: values.curves.red.map(([x, y]) => [roundGradeNumber(x), roundGradeNumber(y)] as FilmGradeCurvePoint),
    green: values.curves.green.map(([x, y]) => [roundGradeNumber(x), roundGradeNumber(y)] as FilmGradeCurvePoint),
    blue: values.curves.blue.map(([x, y]) => [roundGradeNumber(x), roundGradeNumber(y)] as FilmGradeCurvePoint),
  },
  hsl: {
    red: mapGradeHsl(values.hsl.red, roundGradeNumber),
    orange: mapGradeHsl(values.hsl.orange, roundGradeNumber),
    yellow: mapGradeHsl(values.hsl.yellow, roundGradeNumber),
    green: mapGradeHsl(values.hsl.green, roundGradeNumber),
    cyan: mapGradeHsl(values.hsl.cyan, roundGradeNumber),
    blue: mapGradeHsl(values.hsl.blue, roundGradeNumber),
    purple: mapGradeHsl(values.hsl.purple, roundGradeNumber),
    magenta: mapGradeHsl(values.hsl.magenta, roundGradeNumber),
  },
});
const gradeV3ValuesValid = (values: FilmGradeV3Values): boolean => {
  for (const name of FILM_GRADE_V3_WHEELS) {
    const range = FILM_GRADE_V3_WHEEL_RANGES[name];
    for (const channel of FILM_GRADE_V3_WHEEL_CHANNELS) {
      const value = values.wheels[name][channel];
      if (!Number.isFinite(value) || value < range.min || value > range.max) return false;
    }
  }
  for (const name of FILM_GRADE_V3_CURVES) {
    if (!gradeV3CurveValid(values.curves[name])) return false;
  }
  for (const band of FILM_GRADE_V3_HSL_BANDS) {
    for (const field of FILM_GRADE_V3_HSL_FIELDS) {
      const range = FILM_GRADE_V3_HSL_RANGES[field];
      const value = values.hsl[band][field];
      if (!Number.isFinite(value) || value < range.min || value > range.max) return false;
    }
  }
  return true;
};
const gradeV3SectionsNeutral = (values: FilmGradeV3Values): boolean => {
  for (const name of FILM_GRADE_V3_WHEELS) {
    const defaultValue = FILM_GRADE_V3_WHEEL_RANGES[name].default;
    for (const channel of FILM_GRADE_V3_WHEEL_CHANNELS) {
      if (Math.abs(values.wheels[name][channel] - defaultValue) > 1e-9) return false;
    }
  }
  for (const name of FILM_GRADE_V3_CURVES) {
    for (const [x, y] of values.curves[name]) {
      if (Math.abs(x - y) > 1e-9) return false;
    }
  }
  for (const band of FILM_GRADE_V3_HSL_BANDS) {
    for (const field of FILM_GRADE_V3_HSL_FIELDS) {
      if (Math.abs(values.hsl[band][field]) > 1e-9) return false;
    }
  }
  return true;
};
const gradeDraftBasicInV3Range = (numbers: ReturnType<typeof gradeDraftNumbers>): boolean => {
  for (const key of [...FILM_GRADE_V1_KEYS, ...FILM_GRADE_V2_ONLY_KEYS]) {
    const [low, high] = FILM_GRADE_BASIC_RANGES[key];
    const value = numbers[key];
    if (!Number.isFinite(value) || value < low || value > high) return false;
  }
  return true;
};
const gradeDraftIsValid = (draft: FilmGradeDraft): boolean => {
  if (draft.error !== "") return false;
  const numbers = gradeDraftNumbers(draft);
  if (!Object.values(numbers).every(Number.isFinite)) return false;
  const roundedV3 = roundGradeV3Values(gradeV3DraftValues(draft));
  if (!gradeV3ValuesValid(roundedV3)) return false;
  if (gradeV3SectionsNeutral(roundedV3)) return true;
  if (!gradeDraftBasicInV3Range(numbers)) return false;
  if (draft.lutAssetId) {
    if (!FILM_GRADE_LUT_ASSET_ID.test(draft.lutAssetId)) return false;
    if (!(numbers.lutStrength >= 0 && numbers.lutStrength <= 1)) return false;
  }
  return true;
};
const filmGradeValueFromDraft = (draft: FilmGradeDraft): Record<string, unknown> | null => {
  if (draft.error) return null;
  const numbers = gradeDraftNumbers(draft);
  if (!Object.values(numbers).every(Number.isFinite)) return null;
  const lut = draft.lutAssetId
    ? { asset_id: draft.lutAssetId, strength: numbers.lutStrength } : null;
  const v3Values = roundGradeV3Values(gradeV3DraftValues(draft));
  if (!gradeV3ValuesValid(v3Values)) return null;
  if (!gradeV3SectionsNeutral(v3Values)) {
    if (!gradeDraftBasicInV3Range(numbers)) return null;
    if (draft.lutAssetId && (!FILM_GRADE_LUT_ASSET_ID.test(draft.lutAssetId)
        || !(numbers.lutStrength >= 0 && numbers.lutStrength <= 1))) return null;
    return {
      version: 3,
      space: "rec709",
      exposure_domain: draft.exposureDomain,
      basic: {
        exposure_ev: roundGradeNumber(numbers.exposure_ev),
        contrast: roundGradeNumber(numbers.contrast),
        temperature_shift: roundGradeNumber(numbers.temperature_shift),
        tint_shift: roundGradeNumber(numbers.tint_shift),
        saturation: roundGradeNumber(numbers.saturation),
        vibrance: roundGradeNumber(numbers.vibrance),
        highlights: roundGradeNumber(numbers.highlights),
        shadows: roundGradeNumber(numbers.shadows),
        whites: roundGradeNumber(numbers.whites),
        blacks: roundGradeNumber(numbers.blacks),
      },
      wheels: v3Values.wheels,
      curves: v3Values.curves,
      hsl: v3Values.hsl,
      lut: lut ? { asset_id: lut.asset_id, strength: roundGradeNumber(lut.strength) } : null,
    };
  }
  const v2OnlyNeutral = FILM_GRADE_V2_ONLY_KEYS.every(key => numbers[key] === 0);
  const linearExposure = draft.exposureDomain === "linear" && numbers.exposure_ev !== 0;
  if (!v2OnlyNeutral || linearExposure) {
    return {
      version: 2,
      space: "rec709",
      exposure_domain: draft.exposureDomain,
      basic: {
        exposure_ev: numbers.exposure_ev,
        contrast: numbers.contrast,
        temperature_shift: numbers.temperature_shift,
        tint_shift: numbers.tint_shift,
        saturation: numbers.saturation,
        vibrance: numbers.vibrance,
        highlights: numbers.highlights,
        shadows: numbers.shadows,
        whites: numbers.whites,
        blacks: numbers.blacks,
      },
      lut,
    };
  }
  const neutral = !lut && FILM_GRADE_V1_KEYS.every(
    key => numbers[key] === FILM_GRADE_V1_DEFAULTS[key]);
  if (neutral) return null;
  return {
    version: 1,
    space: "rec709",
    basic: {
      exposure_ev: numbers.exposure_ev,
      contrast: numbers.contrast,
      temperature_shift: numbers.temperature_shift,
      tint_shift: numbers.tint_shift,
      saturation: numbers.saturation,
    },
    lut,
  };
};

const GradeWheelPad: React.FC<{
  name: FilmGradeWheelName;
  values: FilmGradeWheelDraft;
  disabled: boolean;
  onSelect: () => void;
  onChangeRgb: (r: number, g: number, b: number) => void;
  onReset: () => void;
}> = ({name, values, disabled, onSelect, onChangeRgb, onReset}) => {
  const draggingRef = useRef(false);
  const movedRef = useRef(false);
  const lastDownRef = useRef(0);
  const range = FILM_GRADE_V3_WHEEL_RANGES[name];
  const center = range.default;
  const amplitude = Math.max(1e-6, Math.min(center - range.min, range.max - center));
  const numeric = (raw: string, fallback: number): number => {
    const value = raw.trim() === "" ? Number.NaN : Number(raw);
    return Number.isFinite(value) ? value : fallback;
  };
  const r = numeric(values.r, center);
  const g = numeric(values.g, center);
  const b = numeric(values.b, center);
  const rawDx = clampKeyframe((r - center) / amplitude, -1, 1);
  const rawDy = clampKeyframe((g - b) / (2 * 0.8660254037844386 * amplitude), -1, 1);
  const radius = Math.hypot(rawDx, rawDy);
  const dx = radius > 1 ? rawDx / radius : rawDx;
  const dy = radius > 1 ? rawDy / radius : rawDy;
  const applyPointer = (event: React.PointerEvent<HTMLDivElement>) => {
    if (disabled) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    let nextDx = clampKeyframe((event.clientX - rect.left) / rect.width * 2 - 1, -1, 1);
    let nextDy = clampKeyframe(1 - (event.clientY - rect.top) / rect.height * 2, -1, 1);
    const length = Math.hypot(nextDx, nextDy);
    if (length > 1) {
      nextDx /= length;
      nextDy /= length;
    }
    const nextR = clampKeyframe(center + amplitude * nextDx, range.min, range.max);
    const nextG = clampKeyframe(
      center + amplitude * (-0.5 * nextDx + 0.8660254037844386 * nextDy), range.min, range.max);
    const nextB = clampKeyframe(
      center + amplitude * (-0.5 * nextDx - 0.8660254037844386 * nextDy), range.min, range.max);
    onChangeRgb(nextR, nextG, nextB);
  };
  return (
    <div
      data-grade-wheel={name}
      aria-label={FILM_GRADE_V3_WHEEL_LABELS[name] + " 色轮；拖动调整 R/G/B，双击重置"}
      tabIndex={disabled ? -1 : 0}
      style={{
        position: "relative", width: "96px", height: "96px", flex: "0 0 96px",
        borderRadius: "50%",
        background: "conic-gradient(from 0deg, #e05a5a, #e0d85a, #5ad86a, #5ad8d8, #5a6ee0, #d85ad8, #e05a5a)",
        opacity: disabled ? 0.45 : 1,
        cursor: disabled ? "not-allowed" : "crosshair",
        touchAction: "none", userSelect: "none",
      }}
      onPointerDown={event => {
        if (disabled) return;
        event.preventDefault();
        onSelect();
        const now = Date.now();
        if (now - lastDownRef.current <= 400) {
          lastDownRef.current = 0;
          movedRef.current = false;
          draggingRef.current = false;
          onReset();
          return;
        }
        lastDownRef.current = now;
        movedRef.current = false;
        draggingRef.current = true;
        event.currentTarget.setPointerCapture(event.pointerId);
        applyPointer(event);
      }}
      onPointerMove={event => {
        if (!draggingRef.current) return;
        movedRef.current = true;
        applyPointer(event);
      }}
      onPointerUp={() => {
        if (movedRef.current) lastDownRef.current = 0;
        movedRef.current = false;
        draggingRef.current = false;
      }}
      onPointerCancel={() => {
        if (movedRef.current) lastDownRef.current = 0;
        movedRef.current = false;
        draggingRef.current = false;
      }}
      onDoubleClick={event => {
        if (disabled) return;
        event.preventDefault();
        onReset();
      }}
    >
      <svg viewBox="0 0 100 100" aria-hidden="true"
        style={{position: "absolute", inset: 0, width: "100%", height: "100%", pointerEvents: "none"}}>
        <circle cx="50" cy="50" r="49" fill="rgba(8,8,8,0.35)" stroke="#333" strokeWidth="1"/>
        <line x1="50" y1="2" x2="50" y2="98" stroke="rgba(255,255,255,0.35)" strokeWidth="0.8"/>
        <line x1="2" y1="50" x2="98" y2="50" stroke="rgba(255,255,255,0.35)" strokeWidth="0.8"/>
        <circle cx={50 + dx * 48} cy={50 - dy * 48} r="5" fill="#fff" stroke="#111" strokeWidth="1.5"
          data-grade-wheel-handle={name}/>
      </svg>
    </div>
  );
};

const GradeCurveEditor: React.FC<{
  name: FilmGradeCurveName;
  points: FilmGradeCurvePoint[];
  disabled: boolean;
  onChange: (points: FilmGradeCurvePoint[]) => void;
}> = ({name, points, disabled, onChange}) => {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const draggingRef = useRef<number | null>(null);
  const curveMovedRef = useRef(false);
  const lastDownRef = useRef<{index: number; time: number} | null>(null);
  const curveX = (x: number) => FILM_GRADE_V3_CURVE_PAD + clampKeyframe(x, 0, 1) * FILM_GRADE_V3_CURVE_PLOT;
  const curveY = (y: number) => FILM_GRADE_V3_CURVE_PAD
    + (1 - clampKeyframe(y, 0, 1)) * FILM_GRADE_V3_CURVE_PLOT;
  const toPoint = (event: React.PointerEvent): [number, number] | null => {
    const svg = svgRef.current;
    if (!svg) return null;
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const padX = rect.width * (FILM_GRADE_V3_CURVE_PAD / 100);
    const padY = rect.height * (FILM_GRADE_V3_CURVE_PAD / 100);
    const plotWidth = rect.width * (FILM_GRADE_V3_CURVE_PLOT / 100);
    const plotHeight = rect.height * (FILM_GRADE_V3_CURVE_PLOT / 100);
    const x = clampKeyframe((event.clientX - rect.left - padX) / plotWidth, 0, 1);
    const y = clampKeyframe(1 - (event.clientY - rect.top - padY) / plotHeight, 0, 1);
    return [x, y];
  };
  const copyPoints = (): FilmGradeCurvePoint[] =>
    points.map(point => [point[0], point[1]] as FilmGradeCurvePoint);
  const movePoint = (index: number, xRaw: number, yRaw: number) => {
    const current = copyPoints();
    const point = current[index];
    if (!point) return;
    if (index === 0) {
      point[1] = clampKeyframe(yRaw, 0, current.length > 1 ? current[1][1] : 1);
    } else if (index === current.length - 1) {
      point[1] = clampKeyframe(yRaw, current.length > 1 ? current[index - 1][1] : 0, 1);
    } else {
      const prev = current[index - 1];
      const next = current[index + 1];
      const gap = Math.min(FILM_GRADE_V3_CURVE_X_GAP, Math.max(0, (next[0] - prev[0]) / 4));
      point[0] = clampKeyframe(xRaw, prev[0] + gap, next[0] - gap);
      point[1] = clampKeyframe(yRaw, prev[1], next[1]);
    }
    onChange(current);
  };
  const addPoint = (xRaw: number, yRaw: number) => {
    if (disabled || points.length >= FILM_GRADE_V3_CURVE_MAX_POINTS) return;
    let insertAt = -1;
    for (let index = 0; index < points.length - 1; index++) {
      if (xRaw > points[index][0] && xRaw < points[index + 1][0]) {
        insertAt = index + 1;
        break;
      }
    }
    if (insertAt < 1) return;
    const prev = points[insertAt - 1];
    const next = points[insertAt];
    const gap = Math.min(FILM_GRADE_V3_CURVE_X_GAP, Math.max(0, (next[0] - prev[0]) / 4));
    if (xRaw <= prev[0] + gap * 0.25 || xRaw >= next[0] - gap * 0.25) return;
    const x = clampKeyframe(xRaw, prev[0] + gap, next[0] - gap);
    const y = clampKeyframe(yRaw, prev[1], next[1]);
    const current = copyPoints();
    onChange([...current.slice(0, insertAt), [x, y], ...current.slice(insertAt)]);
  };
  const removePoint = (index: number) => {
    if (index <= 0 || index >= points.length - 1) return;
    onChange(copyPoints().filter((_point, pointIndex) => pointIndex !== index));
  };
  const path = points.map((point, index) =>
    (index === 0 ? "M " : "L ") + curveX(point[0]).toFixed(3) + " " + curveY(point[1]).toFixed(3)
  ).join(" ");
  return (
    <div data-grade-curve-group={name} style={{display: "grid", gap: "4px", justifyItems: "start", minWidth: 0}}>
      <div className="fs-keyframe-labels" style={{width: "160px", maxWidth: "100%"}}>
        <strong>{FILM_GRADE_V3_CURVE_LABELS[name]}</strong>
        <span>{points.length} 点</span>
      </div>
      <svg
        ref={svgRef}
        className="fs-keyframe-graph"
        data-grade-curve={name}
        data-grade-curve-points={JSON.stringify(points)}
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        role="img"
        aria-label={FILM_GRADE_V3_CURVE_LABELS[name] + " 曲线；点击添加节点，拖动调整，双击删除内部节点"}
        style={{
          width: "160px", height: "160px", maxWidth: "100%",
          border: "1px solid #343434", borderRadius: "4px",
          cursor: disabled ? "not-allowed" : "crosshair",
          userSelect: "none",
        }}
        onPointerDown={event => {
          if (disabled) return;
          if ((event.target as Element | null)?.closest?.("[data-grade-curve-point]")) return;
          const mapped = toPoint(event);
          if (!mapped) return;
          event.preventDefault();
          addPoint(mapped[0], mapped[1]);
        }}
        onPointerMove={event => {
          const index = draggingRef.current;
          if (index === null) return;
          const mapped = toPoint(event);
          if (!mapped) return;
          event.preventDefault();
          curveMovedRef.current = true;
          movePoint(index, mapped[0], mapped[1]);
        }}
        onPointerUp={() => {
          if (curveMovedRef.current) lastDownRef.current = null;
          curveMovedRef.current = false;
          draggingRef.current = null;
        }}
        onPointerCancel={() => {
          if (curveMovedRef.current) lastDownRef.current = null;
          curveMovedRef.current = false;
          draggingRef.current = null;
        }}
      >
        <rect x="0" y="0" width="100" height="100" fill="#141414"/>
        {[0, 25, 50, 75, 100].map(value => (
          <line key={"h" + value} x1={curveX(0)} x2={curveX(1)} y1={curveY(value / 100)}
            y2={curveY(value / 100)} className="fs-keyframe-grid"/>
        ))}
        {[0, 25, 50, 75, 100].map(value => (
          <line key={"v" + value} x1={curveX(value / 100)} x2={curveX(value / 100)}
            y1={curveY(1)} y2={curveY(0)} className="fs-keyframe-grid"/>
        ))}
        <rect x={curveX(0)} y={curveY(1)} width={FILM_GRADE_V3_CURVE_PLOT}
          height={FILM_GRADE_V3_CURVE_PLOT} fill="none" stroke="#343434" strokeWidth="0.7"/>
        <line x1={curveX(0)} y1={curveY(0)} x2={curveX(1)} y2={curveY(1)}
          stroke="#555" strokeWidth="0.6" strokeDasharray="2 2"/>
        <path data-grade-curve-path={name} d={path} className="fs-keyframe-curve" fill="none"/>
        {points.map((point, index) => (
          <circle
            key={name + "-" + index}
            data-grade-curve-point={index}
            data-curve-x={point[0]}
            data-curve-y={point[1]}
            cx={curveX(point[0])}
            cy={curveY(point[1])}
            r="4.5"
            className="fs-keyframe-point"
            tabIndex={disabled ? -1 : 0}
            role="slider"
            aria-label={FILM_GRADE_V3_CURVE_LABELS[name] + " 节点 " + (index + 1)}
            onPointerDown={event => {
              if (disabled) return;
              event.stopPropagation();
              const now = Date.now();
              const previous = lastDownRef.current;
              if (previous && previous.index === index && now - previous.time <= 400) {
                lastDownRef.current = null;
                draggingRef.current = null;
                curveMovedRef.current = false;
                removePoint(index);
                return;
              }
              lastDownRef.current = {index, time: now};
              curveMovedRef.current = false;
              draggingRef.current = index;
              svgRef.current?.setPointerCapture(event.pointerId);
            }}
            onKeyDown={event => {
              if (disabled) return;
              if (event.key === "Delete" || event.key === "Backspace") {
                event.preventDefault();
                removePoint(index);
              }
            }}
          />
        ))}
      </svg>
    </div>
  );
};

const ClipInspector: React.FC<{clip: FilmClipInspectorModel | null; projectId?: string; emptyMessage?: string}> = ({clip, projectId, emptyMessage}) => {
  const workbenchGates = useWorkbenchGates();
  const [feedback, setFeedback] = useState("");
  const [copyFields,setCopyFields] = useState<FilmClipCopyField[]>(()=>[...FILM_CLIP_COPY_FIELDS]);
  const [copyFeedback,setCopyFeedback] = useState("");
  const [copyStateVersion,setCopyStateVersion] = useState(0);
  const selectedIdsVersion = useFilmStoreField("selectedIdsVersion");
  const inspectorFilmValue = useFilmStoreField("film");
  void selectedIdsVersion;
  const [gradeDraft,setGradeDraft] = useState<FilmGradeDraft>(()=>parseFilmGradeDraft(String(clip?.attrs?.["data-film-grade"]||"")));
  const [gradeDirty,setGradeDirty] = useState(false);
  const [gradeFeedback,setGradeFeedback] = useState("");
  const [selectedWheel,setSelectedWheel] = useState<FilmGradeWheelName>("lift");
  const [lutOptions,setLutOptions] = useState<FilmGradeLutOption[]>([]);
  const [lutPending,setLutPending] = useState(false);
  const keyframesAttribute = clip?.attrs?.["data-film-keyframes"] || "";
  const currentAttrs = clip?.attrs || {};
  const currentFade = String(currentAttrs.fade || "0,0").split(",");
  const clipFormDefaults:FilmClipInspectorValues = {
    at:String(currentAttrs.at ?? clip?.at ?? 0),
    speed:String(currentAttrs.speed || 1),
    volume:String(currentAttrs.volume == null ? 1 : currentAttrs.volume),
    muted:Object.prototype.hasOwnProperty.call(currentAttrs,"muted")?"true":"false",
    fadeIn:currentFade[0]||"0",
    fadeOut:currentFade[1]||"0",
    title:String(currentAttrs.title||""),
  };
  const clipFormSignature=JSON.stringify(clipFormDefaults);
  const [keyframeChannels,setKeyframeChannels] = useState<FilmKeyframeChannel[]>(()=>parseFilmKeyframes(keyframesAttribute));
  const [keyframeDirty,setKeyframeDirty] = useState(false);
  const [animationProperty,setAnimationProperty] = useState<FilmKeyframeProperty>("opacity");
  const [newKeyframeAt,setNewKeyframeAt] = useState("0");
  const [newKeyframeValue,setNewKeyframeValue] = useState("1");
  const [newKeyframeEasing,setNewKeyframeEasing] = useState<FilmKeyframePreset|"bezier">("linear");
  const [newBezierCurve,setNewBezierCurve] = useState<Omit<FilmKeyframeBezier,"type">>({...DEFAULT_FILM_BEZIER});
  const [draggingKeyframe,setDraggingKeyframe] = useState<number|null>(null);
  const [draggingBezier,setDraggingBezier] = useState<{index:number;handle:"p1"|"p2"}|null>(null);
  const [keyframeFeedback,setKeyframeFeedback] = useState("");
  const [form, setForm] = useState<FilmClipInspectorValues>(() => ({...clipFormDefaults}));
  // Keep the DOM form's baseline identity explicit. React effects reset form
  // drafts after a selected-clip change; until that effect commits, legacy
  // guards must not interpret the previous clip's inputs as edits to this clip.
  const [formClipId, setFormClipId] = useState(clip?.id || "");
  const update = <K extends keyof FilmClipInspectorValues>(field: K, value: FilmClipInspectorValues[K]) => {
    setForm((current) => ({...current, [field]: value}));
  };
  useEffect(()=>{
    // The same React component is reused when the selected clip changes. Reset
    // scalar and keyframe drafts from the new revision instead of leaking values
    // from the previously selected clip.
    setForm({...clipFormDefaults});
    setFormClipId(clip?.id || "");
    setFeedback("");
    setKeyframeChannels(parseFilmKeyframes(keyframesAttribute));
    setKeyframeDirty(false);setDraggingKeyframe(null);setKeyframeFeedback("");
    const duration=clip?.duration;
    const livePlayhead=asNumber(filmStore.getField("playhead"),0);
    const relative=clip?livePlayhead-clip.at:0;
    setNewKeyframeAt((duration!=null&&duration>0?clampKeyframe(relative,0,duration):0).toFixed(3));
    setNewKeyframeValue(String(keyframeInfo(animationProperty).initial));
    setNewKeyframeEasing("linear");setNewBezierCurve({...DEFAULT_FILM_BEZIER});
    setDraggingBezier(null);
  },[clip?.id,clipFormSignature,keyframesAttribute]);
  useEffect(()=>{
    if(!projectId) return undefined;
    let cancelled=false;
    void fetch("/api/editor/film/grade-luts?project_id="+encodeURIComponent(projectId))
      .then(response=>response.json())
      .then((data: unknown)=>{
        if(cancelled) return;
        const payload=data as {ok?: boolean; luts?: unknown};
        if(payload && payload.ok && Array.isArray(payload.luts)){
          setLutOptions(payload.luts.filter((item): item is FilmGradeLutOption =>
            !!item && typeof item==="object"
            && typeof (item as FilmGradeLutOption).id==="string"
            && typeof (item as FilmGradeLutOption).file==="string"));
        }
      })
      .catch(()=>undefined);
    return ()=>{cancelled=true;};
  },[projectId,clip?.id]);
  const importGradeLut = (file: File) => {
    if(!projectId){setGradeFeedback("缺少项目，无法导入 LUT");return;}
    const body=new FormData();
    body.append("project_id",projectId);
    body.append("file",file);
    setLutPending(true);setGradeFeedback("");
    void fetch("/api/editor/film/grade-lut",{method:"POST",body})
      .then(async response=>{
        const data=await response.json().catch(()=>({})) as Record<string, unknown>;
        if(!response.ok||data.ok!==true) throw new Error(String(data.error||"LUT 导入失败"));
        const imported:FilmGradeLutOption={id:String(data.asset_id||""),file:String(data.file||""),name:file.name};
        setLutOptions(current=>[...current.filter(item=>item.id!==imported.id),imported]);
        setGradeDraft(current=>({...current,lutAssetId:imported.id,
          lutStrength:current.lutStrength||"1"}));
        setGradeDirty(true);
      })
      .catch((error: unknown)=>{
        setGradeFeedback("LUT 导入失败："+String(error instanceof Error?error.message:error));
      })
      .finally(()=>setLutPending(false));
  };
  if (!clip) {
    return <div className="fs-empty" data-react-clip-inspector-empty="true">{emptyMessage || "选择时间线片段后编辑属性。"}</div>;
  }
  const attrs = clip.attrs || {};
  const clipLocked = Object.prototype.hasOwnProperty.call(attrs, "data-clip-locked");
  const trackLocked = Boolean(clip.trackLocked);
  const readOnly = clipLocked || trackLocked;
  const gradeControlsDisabled = readOnly || gradeDraft.error !== "";
  const currentProject = projectId || filmStore.getField("projectId") || "";
  const clipboardForProject = filmClipAttributeClipboard &&
    filmClipAttributeClipboard.projectId === currentProject
    ? filmClipAttributeClipboard : null;
  void copyStateVersion;
  const selectedTargetIds = (filmStore.getField("selectedIds") || [])
    .filter(id => id !== clip.id);
  const selectedTargetModels = selectedTargetIds
    .map(id => buildClipInspectorModel(inspectorFilmValue, id))
    .filter((target): target is FilmClipInspectorModel => target !== null);
  const targetSummary = clipboardForProject && selectedTargetModels.length
    ? summarizeClipAttributeTargets(selectedTargetModels, clipboardForProject)
    : null;
  const markGradeChanged = () => {
    setGradeDirty(true);
    setGradeFeedback("");
  };
  const updateGradeWheel = (wheel: FilmGradeWheelName, channel: FilmGradeWheelChannel, value: string) => {
    setGradeDraft(current => ({
      ...current,
      wheels: {...current.wheels, [wheel]: {...current.wheels[wheel], [channel]: value}},
    }));
    markGradeChanged();
  };
  const updateGradeWheelRgb = (wheel: FilmGradeWheelName, r: number, g: number, b: number) => {
    const format = (value: number) => {
      const rounded = Math.round(value * 10000) / 10000;
      return String(rounded === 0 ? 0 : rounded);
    };
    setGradeDraft(current => ({
      ...current,
      wheels: {...current.wheels, [wheel]: {
        ...current.wheels[wheel], r: format(r), g: format(g), b: format(b)}},
    }));
    markGradeChanged();
  };
  const resetGradeWheel = (wheel: FilmGradeWheelName) => {
    const defaults = gradeV3WheelsDefaults()[wheel];
    setGradeDraft(current => ({
      ...current,
      wheels: {...current.wheels, [wheel]: defaults},
    }));
    markGradeChanged();
  };
  const updateGradeCurve = (name: FilmGradeCurveName, points: FilmGradeCurvePoint[]) => {
    setGradeDraft(current => ({...current, curves: {...current.curves, [name]: points}}));
    markGradeChanged();
  };
  const resetGradeCurve = (name: FilmGradeCurveName) => {
    setGradeDraft(current => ({...current, curves: {...current.curves, [name]: [[0, 0], [1, 1]]}}));
    markGradeChanged();
  };
  const updateGradeHsl = (band: FilmGradeHslBand, field: FilmGradeHslField, value: string) => {
    setGradeDraft(current => ({
      ...current,
      hsl: {...current.hsl, [band]: {...current.hsl[band], [field]: value}},
    }));
    markGradeChanged();
  };
  const speed = Number(form.speed || 1);
  const hasMediaControls = clip.tag === "video" || clip.tag === "audio";
  const animationInfo=keyframeInfo(animationProperty);
  const activeChannel=keyframeChannels.find(channel=>channel.property===animationProperty)||null;
  const clipDuration=clip.duration||0;
  const frameStep=1/Math.max(1,Math.min(60,clip.fps||30));
  const updateKeyframePoint=(index:number,patch:Partial<FilmKeyframePoint>)=>{
    setKeyframeDirty(true);
    setKeyframeChannels(current=>current.map(channel=>{
      if(channel.property!==animationProperty)return channel;
      const points=channel.keyframes.map(point=>({...point})),point=points[index];
      if(!point)return channel;
      if(typeof patch.value==="number")point.value=clampKeyframe(patch.value,animationInfo.min,animationInfo.max);
      if(patch.easing)point.easing=patch.easing;
      if(typeof patch.at==="number"){
        const lower=index>0?points[index-1].at+frameStep:0;
        const upper=index<points.length-1?points[index+1].at-frameStep:clipDuration;
        point.at=clampKeyframe(Math.round(patch.at/frameStep)*frameStep,Math.min(lower,upper),Math.max(lower,upper));
      }
      return {...channel,keyframes:points};
    }));
    setKeyframeFeedback("");
  };
  const updateBezierControl=(index:number,handle:"p1"|"p2",axis:"x"|"y",rawValue:number)=>{
    if(!Number.isFinite(rawValue))return;
    const field=(handle==="p1"?(axis==="x"?"x1":"y1"):(axis==="x"?"x2":"y2"));
    const value=clampKeyframe(rawValue,0,1);
    setKeyframeChannels(current=>current.map(channel=>{
      if(channel.property!==animationProperty)return channel;
      const points=channel.keyframes.map(point=>({...point})),point=points[index];
      if(!point)return channel;
      const curve=bezierCurveFor(point.easing)||{type:"bezier" as const,...DEFAULT_FILM_BEZIER};
      const next={...curve,[field]:value};
      if(next.x1>next.x2){
        if(field==="x1")next.x1=next.x2;
        if(field==="x2")next.x2=next.x1;
      }
      point.easing=typeof point.easing!=="string"&&point.easing.type==="window"
        ? {...point.easing,curve:next,preset:undefined} as FilmKeyframeWindow
        : next;
      return {...channel,keyframes:points};
    }));
    setKeyframeDirty(true);setKeyframeFeedback("");
  };
  const updateNewBezierControl=(handle:"p1"|"p2",axis:"x"|"y",rawValue:number)=>{
    if(!Number.isFinite(rawValue))return;
    const field=(handle==="p1"?(axis==="x"?"x1":"y1"):(axis==="x"?"x2":"y2"));
    setNewBezierCurve(current=>{
      const next={...current,[field]:clampKeyframe(rawValue,0,1)};
      if(next.x1>next.x2){
        if(field==="x1")next.x1=next.x2;
        if(field==="x2")next.x2=next.x1;
      }
      return next;
    });
  };
  const addKeyframe=()=>{
    if(clip.duration==null||clip.duration<=0){setKeyframeFeedback("片段时长未知，不能安全添加关键帧。");return;}
    const at=Number(newKeyframeAt),value=Number(newKeyframeValue);
    if(!newKeyframeAt.trim()||!Number.isFinite(at)||at<0||at>clip.duration){setKeyframeFeedback("关键帧时间必须位于片段内（剪辑相对秒数）。");return;}
    if(!newKeyframeValue.trim()||!Number.isFinite(value)||value<animationInfo.min||value>animationInfo.max){setKeyframeFeedback("关键帧数值超出当前属性允许范围。");return;}
    const snapped=Math.round(at/frameStep)*frameStep;
    const channel=keyframeChannels.find(item=>item.property===animationProperty);
    if(channel?.keyframes.some(point=>Math.abs(point.at-snapped)<frameStep*0.5)){setKeyframeFeedback("该时间点已经存在关键帧；请编辑已有节点。");return;}
    setKeyframeChannels(current=>{
      const existing=current.find(item=>item.property===animationProperty);
      const easing:FilmKeyframeEasing=newKeyframeEasing==="bezier"
        ? {type:"bezier",...newBezierCurve}
        : newKeyframeEasing;
      const points=[...(existing?.keyframes||[]),{at:snapped,value,easing}].sort((a,b)=>a.at-b.at);
      const nextChannel:FilmKeyframeChannel={property:animationProperty,keyframes:points};
      return existing?current.map(item=>item.property===animationProperty?nextChannel:item):[...current,nextChannel];
    });
    setKeyframeDirty(true);setKeyframeFeedback("");
  };
  const removeKeyframe=(index:number)=>{
    setKeyframeChannels(current=>current.flatMap(channel=>{
      if(channel.property!==animationProperty)return [channel];
      const points=channel.keyframes.filter((_point,i)=>i!==index);
      return points.length?[{...channel,keyframes:points}]:[];
    }));
    setKeyframeDirty(true);setKeyframeFeedback("");
  };
  const handleKeyframePointerMove=(event:React.PointerEvent<SVGSVGElement>)=>{
    if(draggingKeyframe==null||!activeChannel||clip.duration==null||clip.duration<=0)return;
    const rect=event.currentTarget.getBoundingClientRect();
    if(!rect.width||!rect.height)return;
    const x=(event.clientX-rect.left)/rect.width*360,y=(event.clientY-rect.top)/rect.height*96;
    updateKeyframePoint(draggingKeyframe,{
      at:clampKeyframe((x-8)/344*clip.duration,0,clip.duration),
      value:animationInfo.max-(y-8)/72*(animationInfo.max-animationInfo.min)
    });
    event.preventDefault();
  };
  const handleBezierPointerMove=(event:React.PointerEvent<SVGSVGElement>)=>{
    if(!draggingBezier)return;
    const rect=event.currentTarget.getBoundingClientRect();
    if(!rect.width||!rect.height)return;
    const x=clampKeyframe((event.clientX-rect.left)/rect.width*100,10,90);
    const y=clampKeyframe((event.clientY-rect.top)/rect.height*100,10,90);
    const controlX=clampKeyframe((x-10)/80,0,1);
    const controlY=clampKeyframe((90-y)/80,0,1);
    updateBezierControl(draggingBezier.index,draggingBezier.handle,"x",controlX);
    updateBezierControl(draggingBezier.index,draggingBezier.handle,"y",controlY);
    event.preventDefault();
  };
  return (
    <div data-react-clip-inspector="true" data-clip-form-id={formClipId}>
      <div className="fs-inspector-description">
        <strong>{clip.id}</strong><br />{clip.tag}<br />{clip.tag === "unmatched" || clip.tag === "gap" ? "" : (attrs.src || "")}
      </div>
      {clip.tag === "gap" ? <section className="fs-inspector-section fs-gap-inspector" data-gap-inspector={clip.id}>
        <strong>{"有意留白 · 黑场区间"}</strong>
        <p>{"该区间由上游或用户明确留空。预览和导出按不透明黑场处理；它不是缺失素材，不会触发 UNMATCHED 阻断。"}</p>
      </section> : null}
      {clip.tag === "unmatched" ? <section className="fs-inspector-section fs-unmatched-inspector" data-unmatched-inspector={clip.id}>
        <strong>{"\u672a\u5339\u914d\u7d20\u6750 \u00b7 \u5f85\u8865\u955c\u5934"}</strong>
        <p className="fs-unmatched-requirement">{String(attrs["data-unmatched-requirement"] || "\u9700\u6c42\u6587\u672c\u7f3a\u5931")}</p>
        <p className="fs-unmatched-reason">{"\u539f\u56e0\uff1a"}{String(attrs["data-unmatched-reason"] || "UNSPECIFIED")}</p>
        <p className="fs-inspector-description">{"\u8fd9\u662f\u65f6\u95f4\u7ebf\u5360\u4f4d\uff0c\u4e0d\u4ee3\u8868\u771f\u5b9e\u7d20\u6750\u3002\u66ff\u6362\u4e3a\u53ef\u8bbf\u95ee\u7d20\u6750\u524d\uff0c\u6b64\u955c\u5934\u4ecd\u5c5e\u4e8e\u672a\u89e3\u51b3\u72b6\u6001\u3002"}</p>
      </section> : null}
      <div className="fs-inspector-section">
        <label className="fs-inspector-field">
          时间位置（秒）
          <input id="fs-field-at" type="number" min={0} step={1 / Math.max(1, Math.min(60, clip.fps || 30))} value={form.at} disabled={readOnly}
            onChange={(event) => update("at", event.currentTarget.value)} />
        </label>
        {hasMediaControls && (
          <>
            <label className="fs-inspector-field">
              速度
              <input id="fs-field-speed" type="number" min={0.25} max={4} step={0.05} value={form.speed} disabled={readOnly}
                onChange={(event) => update("speed", event.currentTarget.value)} />
            </label>
            <div className="fs-speed-presets">
              <span>预设倍率</span>
              <div>{[0.5, 1, 1.5, 2, 4].map((value) => (
                <button type="button" key={value}
                  className={"fs-speed-chip" + (Math.abs(speed - value) < 0.001 ? " fs-speed-chip-active" : "")}
                  data-speed-preset={value} title={"设置速度为 " + value + " 倍"} disabled={readOnly}
                  onClick={() => update("speed", String(value))}
                >{value}×</button>
              ))}</div>
            </div>
            <label className="fs-inspector-field">
              音量
              <input id="fs-field-volume" type="number" min={0} max={2} step={0.05} value={form.volume} disabled={readOnly}
                onChange={(event) => update("volume", event.currentTarget.value)} />
            </label>
            <label className="fs-inspector-field">
              静音
              <select id="fs-field-muted" value={form.muted} disabled={readOnly}
                onChange={(event) => update("muted", event.currentTarget.value === "true" ? "true" : "false")}>
                <option value="false">否</option><option value="true">是</option>
              </select>
            </label>
          </>
        )}
        {clip.duration != null && clip.tag !== "unmatched" && clip.tag !== "gap" && (
          <>
            <label className="fs-inspector-field">
              淡入（秒）
              <input id="fs-field-fade-in" type="number" min={0} max={60} step={0.05} value={form.fadeIn} disabled={readOnly}
                onChange={(event) => update("fadeIn", event.currentTarget.value)} />
            </label>
            <label className="fs-inspector-field">
              淡出（秒）
              <input id="fs-field-fade-out" type="number" min={0} max={60} step={0.05} value={form.fadeOut} disabled={readOnly}
                onChange={(event) => update("fadeOut", event.currentTarget.value)} />
            </label>
          </>
        )}
        <label className="fs-inspector-field">
          片段标题
          <input id="fs-field-title" type="text" maxLength={200} value={form.title} disabled={readOnly}
            onChange={(event) => update("title", event.currentTarget.value)} />
        </label>
      </div>
      {clip.tag === "video" || clip.tag === "img" ? (workbenchGates.color ? <section className="fs-inspector-section fs-grade-editor" data-film-grade-editor="true"
        data-grade-version={gradeDraft.error ? "unsupported" : gradeDraft.sourceVersion} data-grade-supported={gradeDraft.error ? "false" : "true"}>
        <h4>调色 Grade</h4>
        <p className="fs-inspector-description">Color Workbench：Basic + Color Wheels + Curves + HSL + LUT。v1/v2 保持原有懒折叠行为；v3 区段全部中性时回退 v1/v2，任一区段非中性时写入完整 v3 文档。预览、Screening 与导出共用同一 Runtime 帧变换；中性值不写入文档。</p>
        {gradeDraft.error ? <div className="fs-alert fs-visible fs-error" role="alert" data-grade-error="true">
          {gradeDraft.error} 已停止编辑该 Grade；请手动修复片段属性或明确移除，不会自动按 v1 覆盖。
        </div> : null}
        <label className="fs-inspector-field">曝光（EV）<input id="fs-grade-exposure" type="number" min={-5} max={5} step={0.05} value={gradeDraft.exposure_ev} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,exposure_ev:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">对比度<input id="fs-grade-contrast" type="number" min={0} max={4} step={0.01} value={gradeDraft.contrast} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,contrast:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">色温<input id="fs-grade-temperature" type="number" min={-100} max={100} step={1} value={gradeDraft.temperature_shift} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,temperature_shift:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">Tint<input id="fs-grade-tint" type="number" min={-100} max={100} step={1} value={gradeDraft.tint_shift} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,tint_shift:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">饱和度<input id="fs-grade-saturation" type="number" min={0} max={4} step={0.01} value={gradeDraft.saturation} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,saturation:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">自然饱和度<input id="fs-grade-vibrance" type="number" min={-100} max={100} step={1} value={gradeDraft.vibrance} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,vibrance:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">高光<input id="fs-grade-highlights" type="number" min={-100} max={100} step={1} value={gradeDraft.highlights} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,highlights:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">阴影<input id="fs-grade-shadows" type="number" min={-100} max={100} step={1} value={gradeDraft.shadows} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,shadows:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">白色<input id="fs-grade-whites" type="number" min={-100} max={100} step={1} value={gradeDraft.whites} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,whites:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">黑色<input id="fs-grade-blacks" type="number" min={-100} max={100} step={1} value={gradeDraft.blacks} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,blacks:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">曝光域<select id="fs-grade-exposure-domain" value={gradeDraft.exposureDomain} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value==="linear"?"linear":"display";setGradeDraft(current=>({...current,exposureDomain:value}));setGradeDirty(true);}}>
          <option value="display">display（显示域，默认）</option>
          <option value="linear">linear（线性光）</option>
        </select></label>
        <p className="fs-inspector-description" data-grade-domain-note="true">linear 仅改变曝光的计算域：先按 sRGB 解码、曝光后再编码；对比度、饱和度、色温、Tint 与五个色调控件仍按显示域处理。曝光为 0 时与 display 等价。</p>
        <div className="fs-grade-workbench" data-grade-workbench="true">
          <div className="fs-grade-workbench-section" data-grade-section="wheels">
            <h5>Color Wheels</h5>
            <p className="fs-inspector-description">Lift / Gamma / Gain 色轮：拖动圆盘调整 R/G/B，双击圆盘重置该色轮；M 为色轮主强度。修改色轮后写入完整 v3 文档。</p>
            <div className="fs-inspector-description" data-grade-wheel-context={selectedWheel}>
              当前色轮：{FILM_GRADE_V3_WHEEL_LABELS[selectedWheel]} · R {gradeDraft.wheels[selectedWheel].r} / G {gradeDraft.wheels[selectedWheel].g} / B {gradeDraft.wheels[selectedWheel].b} / M {gradeDraft.wheels[selectedWheel].m}
            </div>
            {FILM_GRADE_V3_WHEELS.map(name => {
              const range = FILM_GRADE_V3_WHEEL_RANGES[name];
              return <div key={name} data-grade-wheel-group={name}
                style={{display:"grid", gap:"6px", margin:"8px 0", padding:"8px", border:"1px solid #343434", borderRadius:"6px", minWidth:0}}>
                <div className="fs-keyframe-labels"><strong>{FILM_GRADE_V3_WHEEL_LABELS[name]}</strong><span>{range.min} 至 {range.max}</span></div>
                <div style={{display:"flex", gap:"10px", alignItems:"center", flexWrap:"wrap"}}>
                  <GradeWheelPad name={name} values={gradeDraft.wheels[name]} disabled={gradeControlsDisabled}
                    onSelect={()=>setSelectedWheel(name)}
                    onChangeRgb={(r,g,b)=>updateGradeWheelRgb(name,r,g,b)}
                    onReset={()=>resetGradeWheel(name)}/>
                  <div style={{flex:"1 1 160px", minWidth:0}}>
                    <div className="fs-keyframe-bezier-values">
                      {FILM_GRADE_V3_WHEEL_CHANNELS.map(channel=><label key={channel}>{channel.toUpperCase()}
                        <input id={"fs-grade-"+name+"-"+channel} data-grade-wheel-input={name+"-"+channel}
                          type="number" min={range.min} max={range.max} step={range.step}
                          value={gradeDraft.wheels[name][channel]} disabled={gradeControlsDisabled}
                          onFocus={()=>setSelectedWheel(name)}
                          onChange={event=>updateGradeWheel(name,channel,event.currentTarget.value)}/>
                      </label>)}
                    </div>
                    <button type="button" className="fs-btn" id={"fs-grade-"+name+"-reset"} data-grade-wheel-reset={name}
                      disabled={gradeControlsDisabled} onClick={()=>resetGradeWheel(name)} style={{marginTop:"6px"}}>重置 {FILM_GRADE_V3_WHEEL_LABELS[name]}</button>
                  </div>
                </div>
              </div>;
            })}
          </div>
          <div className="fs-grade-workbench-section" data-grade-section="curves">
            <h5>Curves</h5>
            <p className="fs-inspector-description">Master / Red / Green / Blue 曲线：点击曲线框添加内部节点，拖动节点调整，双击内部节点删除；首尾 x 固定为 0 和 1，x 严格递增且 y 单调不减，节点数 2 至 32。</p>
            <div style={{display:"grid", gridTemplateColumns:"repeat(auto-fit, minmax(170px, 1fr))", gap:"10px"}}>
              {FILM_GRADE_V3_CURVES.map(name=><div key={name} data-grade-curve-card={name} style={{display:"grid", gap:"4px", justifyItems:"start", minWidth:0}}>
                <GradeCurveEditor name={name} points={gradeDraft.curves[name]} disabled={gradeControlsDisabled}
                  onChange={points=>updateGradeCurve(name,points)}/>
                <button type="button" className="fs-btn" id={"fs-grade-curve-reset-"+name} data-grade-curve-reset={name}
                  disabled={gradeControlsDisabled} onClick={()=>resetGradeCurve(name)}>重置 {FILM_GRADE_V3_CURVE_LABELS[name]}</button>
              </div>)}
            </div>
          </div>
          <div className="fs-grade-workbench-section" data-grade-section="hsl">
            <h5>HSL</h5>
            <p className="fs-inspector-description">八个色相带：色相 -180 至 180 度，饱和度与明度 -100 至 100。</p>
            <div style={{display:"grid", gap:"6px"}}>
              {FILM_GRADE_V3_HSL_BANDS.map(band=><div key={band} data-grade-hsl-band={band}
                style={{display:"grid", gap:"5px", padding:"7px", border:"1px solid #343434", borderRadius:"5px", minWidth:0}}>
                <strong style={{fontSize:"11px"}}>{band}</strong>
                <div className="fs-keyframe-bezier-values" style={{gridTemplateColumns:"repeat(3, minmax(46px, 1fr))"}}>
                  {FILM_GRADE_V3_HSL_FIELDS.map(field=>{
                    const range = FILM_GRADE_V3_HSL_RANGES[field];
                    return <label key={field}>{FILM_GRADE_V3_HSL_LABELS[field]}
                      <input id={"fs-grade-hsl-"+band+"-"+field} data-grade-hsl-input={band+"-"+field}
                        type="number" min={range.min} max={range.max} step={range.step}
                        value={gradeDraft.hsl[band][field]} disabled={gradeControlsDisabled}
                        onChange={event=>updateGradeHsl(band,field,event.currentTarget.value)}/>
                    </label>;
                  })}
                </div>
              </div>)}
            </div>
          </div>
        </div>
        <label className="fs-inspector-field">LUT<select id="fs-grade-lut" value={gradeDraft.lutAssetId} disabled={gradeControlsDisabled}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,lutAssetId:value}));setGradeDirty(true);}}>
          <option value="">无</option>
          {lutOptions.map(item=><option key={item.id} value={item.id}>{item.name||item.id}</option>)}
        </select></label>
        <label className="fs-inspector-field">LUT 强度<input id="fs-grade-lut-strength" type="number" min={0} max={1} step={0.01} value={gradeDraft.lutStrength} disabled={gradeControlsDisabled||!gradeDraft.lutAssetId}
          onChange={event=>{const value=event.currentTarget.value;setGradeDraft(current=>({...current,lutStrength:value}));setGradeDirty(true);}}/></label>
        <label className="fs-inspector-field">导入 .cube<input id="fs-grade-lut-file" type="file" accept=".cube" disabled={gradeControlsDisabled||!projectId||lutPending}
          onChange={event=>{const file=event.currentTarget.files?.[0];if(file) importGradeLut(file);event.currentTarget.value="";}}/></label>
        <button type="button" id="fs-grade-remove" className="fs-btn" disabled={readOnly}
          onClick={()=>{setGradeDraft(gradeDraftDefaults());setSelectedWheel("lift");setGradeDirty(true);setGradeFeedback("");}}>移除 Grade</button>
        <div className="fs-grade-batch-actions">
          <button type="button" id="fs-grade-copy" className="fs-btn"
            onClick={()=>{
              const copy=window.filmStudioCopyGrade;
              if(!copy){setGradeFeedback("批量 Grade 接口不可用。");return;}
              try{copy(clip.id);}
              catch(error: unknown){setGradeFeedback("复制调色失败："+String(error instanceof Error?error.message:error));}
            }}>复制调色</button>
          <button type="button" id="fs-grade-paste" className="fs-btn"
            onClick={()=>{
              const paste=window.filmStudioPasteGrade;
              if(!paste){setGradeFeedback("批量 Grade 接口不可用。");return;}
              void Promise.resolve(paste()).catch((error: unknown)=>{
                setGradeFeedback("粘贴调色失败："+String(error instanceof Error?error.message:error));
              });
            }}>粘贴调色</button>
          <button type="button" id="fs-grade-apply-selected" className="fs-btn"
            onClick={()=>{
              const apply=window.filmStudioApplyGradeToSelected;
              if(!apply){setGradeFeedback("批量 Grade 接口不可用。");return;}
              void Promise.resolve(apply(clip.id)).catch((error: unknown)=>{
                setGradeFeedback("应用调色失败："+String(error instanceof Error?error.message:error));
              });
            }}>应用到所选片段</button>
        </div>
        {gradeFeedback?<div className="fs-alert fs-visible fs-error" role="status">{gradeFeedback}</div>:null}
      </section> : <section className="fs-inspector-section fs-grade-editor" data-film-grade-editor="true" data-workbench-disabled="color">
        <h4>调色 Grade</h4>
        <p className="fs-inspector-description" data-grade-disabled-notice="true">调色工作台（Color）已在本项目禁用。已有 Grade 数据保持不变，不会修改 film.html；可在“工作台”面板重新启用。</p>
      </section>) : null}
      {clip.tag!=="audio" && clip.tag!=="unmatched" && clip.tag!=="gap" ? <section className="fs-inspector-section fs-keyframe-editor" data-film-keyframe-editor="true">
        <h4>视觉关键帧</h4>
        <p className="fs-inspector-description">关键帧使用片段相对时间。拖动曲线节点调整时间和值；缓动由右侧节点决定。修改后点击“应用片段属性”。</p>
        <input type="hidden" id="fs-field-keyframes" readOnly value={keyframeDirty?JSON.stringify(keyframeChannels):(clip.attrs["data-film-keyframes"]||"")} />
        <label className="fs-inspector-field">动画属性
          <select id="fs-keyframe-property" value={animationProperty} disabled={readOnly||clip.duration==null}
            onChange={event=>{const property=event.currentTarget.value as FilmKeyframeProperty;setAnimationProperty(property);setNewKeyframeValue(String(keyframeInfo(property).initial));setKeyframeFeedback("");}}>
            {FILM_KEYFRAME_PROPERTIES.map(item=><option key={item.value} value={item.value}>{item.label}</option>)}
          </select>
        </label>
        <div className="fs-keyframe-range">{animationInfo.min} 至 {animationInfo.max} · {clip.duration==null?"时长未知":clip.duration.toFixed(3)+" 秒"}</div>
        {clip.duration!=null&&clip.duration>0 ? <>
          <svg className="fs-keyframe-graph" viewBox="0 0 360 96" preserveAspectRatio="none" role="img"
            aria-label={animationInfo.label+" 关键帧曲线；拖动圆点修改"}
            onPointerMove={handleKeyframePointerMove} onPointerUp={()=>setDraggingKeyframe(null)} onPointerCancel={()=>setDraggingKeyframe(null)}>
            {[0,.25,.5,.75,1].map(ratio=><line key={"h"+ratio} x1="8" x2="352" y1={8+ratio*72} y2={8+ratio*72} className="fs-keyframe-grid"/>)}
            {[0,.25,.5,.75,1].map(ratio=><line key={"v"+ratio} x1={8+ratio*344} x2={8+ratio*344} y1="8" y2="80" className="fs-keyframe-grid"/>)}
            <FilmKeyframePlayheadLine clipAt={clip.at} clipDuration={clip.duration} />
            {activeChannel&&activeChannel.keyframes.length>1&&<path d={keyframePath(activeChannel,clip.duration,animationInfo.min,animationInfo.max)} className="fs-keyframe-curve" fill="none"/>}
            {activeChannel?.keyframes.map((point,index)=><circle key={point.at}
              cx={8+clampKeyframe(point.at/clipDuration,0,1)*344}
              cy={8+(1-(clampKeyframe(point.value,animationInfo.min,animationInfo.max)-animationInfo.min)/Math.max(1e-9,animationInfo.max-animationInfo.min))*72}
              r="4.5" className={"fs-keyframe-point"+(draggingKeyframe===index?" is-dragging":"")}
              tabIndex={readOnly?-1:0} role="slider" aria-label={"关键帧 "+(index+1)}
              onPointerDown={event=>{if(readOnly)return;event.stopPropagation();event.currentTarget.setPointerCapture(event.pointerId);setDraggingKeyframe(index);}}
              onKeyDown={event=>{
                if(readOnly)return;const delta=event.shiftKey?10:1;
                if(event.key==="ArrowLeft"||event.key==="ArrowRight"){event.preventDefault();updateKeyframePoint(index,{at:point.at+(event.key==="ArrowRight"?delta:-delta)*frameStep});}
                else if(event.key==="ArrowUp"||event.key==="ArrowDown"){event.preventDefault();updateKeyframePoint(index,{value:point.value+(event.key==="ArrowUp"?1:-1)*(animationInfo.max-animationInfo.min)/100});}
              }}/>)}
          </svg>
          <div className="fs-keyframe-labels"><span>0.000s</span><span>{clip.duration.toFixed(3)}s</span></div>
          <div className="fs-keyframe-list">
            {activeChannel?activeChannel.keyframes.map((point,index)=>{
              const bezier=bezierCurveFor(point.easing);
              const pointEasingValue=typeof point.easing==="string"?point.easing:(bezier?"bezier":"window");
              const pointWindow=typeof point.easing!=="string"&&point.easing.type==="window";
              return <div className="fs-keyframe-point-editor" key={point.at}>
                <div className="fs-keyframe-row">
                  <label>时间<input type="number" min={0} max={clipDuration} step={frameStep} value={point.at.toFixed(3)} disabled={readOnly} aria-label={"关键帧 "+(index+1)+" 时间"}
                    onChange={event=>{const value=Number(event.currentTarget.value);if(Number.isFinite(value))updateKeyframePoint(index,{at:value});}}/></label>
                  <label>数值<input type="number" min={animationInfo.min} max={animationInfo.max} step="0.01" value={point.value} disabled={readOnly} aria-label={"关键帧 "+(index+1)+" 数值"}
                    onChange={event=>{const value=Number(event.currentTarget.value);if(Number.isFinite(value))updateKeyframePoint(index,{value});}}/></label>
                  <label>缓动<select value={pointEasingValue} disabled={readOnly} aria-label={"关键帧 "+(index+1)+" 缓动"}
                    onChange={event=>{
                      const selected=event.currentTarget.value;
                      if(selected==="bezier"){
                        if(!bezier)updateKeyframePoint(index,{easing:{type:"bezier",...DEFAULT_FILM_BEZIER}});
                      }else if(selected!=="window")updateKeyframePoint(index,{easing:selected as FilmKeyframePreset});
                    }}>
                    <option value="linear">线性</option><option value="ease_in">缓入</option><option value="ease_out">缓出</option><option value="ease_in_out">缓入缓出</option>
                    <option value="bezier">自定义贝塞尔</option>
                    <option value="window" disabled>裁剪保真的曲线分段</option>
                  </select></label>
                  <button type="button" className="fs-btn" aria-label={"删除关键帧 "+(index+1)} disabled={readOnly} onClick={()=>removeKeyframe(index)}>删除</button>
                </div>
                {bezier?<div className="fs-keyframe-bezier-editor" data-bezier-editor={"keyframe-"+(index+1)}>
                  <svg className="fs-keyframe-bezier-graph" viewBox="0 0 100 100" preserveAspectRatio="none" role="img"
                    aria-label={"关键帧 "+(index+1)+" 贝塞尔控制柄"}
                    onPointerMove={handleBezierPointerMove} onPointerUp={()=>setDraggingBezier(null)} onPointerCancel={()=>setDraggingBezier(null)}>
                    <line x1="10" y1="90" x2="90" y2="10" className="fs-keyframe-bezier-diagonal"/>
                    <line x1="10" y1="90" x2={10+80*bezier.x1} y2={90-80*bezier.y1} className="fs-keyframe-bezier-handle-line"/>
                    <line x1="90" y1="10" x2={10+80*bezier.x2} y2={90-80*bezier.y2} className="fs-keyframe-bezier-handle-line"/>
                    <path d={"M 10 90 C "+(10+80*bezier.x1)+" "+(90-80*bezier.y1)+", "+(10+80*bezier.x2)+" "+(90-80*bezier.y2)+", 90 10"} className="fs-keyframe-bezier-curve"/>
                    <circle data-bezier-handle="p1" cx={10+80*bezier.x1} cy={90-80*bezier.y1} r="4.5" className="fs-keyframe-bezier-handle"
                      tabIndex={readOnly?-1:0} role="slider" aria-label={"关键帧 "+(index+1)+" 控制柄 1"}
                      onPointerDown={event=>{if(readOnly)return;event.preventDefault();event.stopPropagation();event.currentTarget.setPointerCapture(event.pointerId);setDraggingBezier({index,handle:"p1"});}}/>
                    <circle data-bezier-handle="p2" cx={10+80*bezier.x2} cy={90-80*bezier.y2} r="4.5" className="fs-keyframe-bezier-handle"
                      tabIndex={readOnly?-1:0} role="slider" aria-label={"关键帧 "+(index+1)+" 控制柄 2"}
                      onPointerDown={event=>{if(readOnly)return;event.preventDefault();event.stopPropagation();event.currentTarget.setPointerCapture(event.pointerId);setDraggingBezier({index,handle:"p2"});}}/>
                  </svg>
                  <div className="fs-keyframe-bezier-values">
                    {(["x1","y1","x2","y2"] as const).map(field=><label key={field}>{field}
                      <input type="number" min="0" max="1" step="0.01" value={bezier[field]} disabled={readOnly}
                        aria-label={"关键帧 "+(index+1)+" "+field}
                        onChange={event=>{const value=Number(event.currentTarget.value);if(Number.isFinite(value))updateBezierControl(index,field==="x1"||field==="y1"?"p1":"p2",field==="x1"||field==="x2"?"x":"y",value);}}/>
                    </label>)}
                  </div>
                  {pointWindow?<span className="fs-keyframe-bezier-note">此曲线保留了分割/修剪前的窗口区间；调整控制柄会继续保留该区间。</span>:null}
                </div>:null}
              </div>;
            }):<div className="fs-empty">该属性还没有关键帧。</div>}
          </div>
          <div className="fs-keyframe-add">
            <label className="fs-inspector-field">时间（相对秒）<input id="fs-keyframe-new-at" type="number" min={0} max={clip.duration} step={frameStep} value={newKeyframeAt} disabled={readOnly} onChange={event=>setNewKeyframeAt(event.currentTarget.value)}/></label>
            <label className="fs-inspector-field">数值<input id="fs-keyframe-new-value" type="number" min={animationInfo.min} max={animationInfo.max} step="0.01" value={newKeyframeValue} disabled={readOnly} onChange={event=>setNewKeyframeValue(event.currentTarget.value)}/></label>
            <label className="fs-inspector-field">缓动<select id="fs-keyframe-new-easing" value={newKeyframeEasing} disabled={readOnly} onChange={event=>setNewKeyframeEasing(event.currentTarget.value as FilmKeyframePreset|"bezier")}>
              <option value="linear">线性</option><option value="ease_in">缓入</option><option value="ease_out">缓出</option><option value="ease_in_out">缓入缓出</option><option value="bezier">自定义贝塞尔</option>
            </select></label>
            {newKeyframeEasing==="bezier"?<div className="fs-keyframe-bezier-values fs-keyframe-new-bezier">
              {(["x1","y1","x2","y2"] as const).map(field=><label key={field}>{field}
                <input type="number" min="0" max="1" step="0.01" value={newBezierCurve[field]} disabled={readOnly} aria-label={"新关键帧 "+field}
                  onChange={event=>{const value=Number(event.currentTarget.value);if(Number.isFinite(value))updateNewBezierControl(field==="x1"||field==="y1"?"p1":"p2",field==="x1"||field==="x2"?"x":"y",value);}}/>
              </label>)}
            </div>:null}
            <button type="button" className="fs-btn" id="fs-keyframe-add" disabled={readOnly} onClick={addKeyframe}>添加关键帧</button>
          </div>
        </>:<div className="fs-empty">该片段没有可验证的明确时长，暂不能编辑动画关键帧。</div>}
        {keyframeFeedback?<div className="fs-alert fs-visible fs-error" role="status">{keyframeFeedback}</div>:null}
        <button type="button" className="fs-btn" id="fs-keyframe-clear" disabled={readOnly||!keyframeChannels.length}
          onClick={()=>{setKeyframeChannels([]);setKeyframeDirty(true);setKeyframeFeedback("");}}>清空全部视觉关键帧</button>
      </section> : null}
      <div className="fs-inspector-description fs-inspector-section">
        更改经统一编辑 API 写入 film.html。锁定轨道会拒绝修改；同轨片段不可重叠。
      </div>
      {trackLocked ? <div className="fs-alert fs-visible fs-error" role="status">所在轨道已锁定；解锁轨道后才能编辑该片段。</div> : clipLocked ? <div className="fs-alert fs-visible fs-error" role="status">该片段来自已锁定图层，只读保留其原始时间线位置与画面。</div> : null}
      {feedback ? <div id="fs-clip-inspector-feedback" className="fs-alert fs-visible fs-error" role="status">{feedback}</div> : null}
      <section className="fs-inspector-section fs-clip-attribute-copy" data-clip-attribute-copy="true"
        data-clip-attribute-project={currentProject}>
        <h4>复制属性到所选片段</h4>
        <p className="fs-inspector-description">勾选要复制的属性，先“复制属性”，再“应用到所选片段”。目标取当前多选片段（不含当前片段）；任一目标不兼容、已锁定或 revision 已变化时整批拒绝，不会部分写入。属性通过单个精确 revision 事务提交。</p>
        <div className="fs-copy-field-list">
          {FILM_CLIP_COPY_FIELDS.map(field => (
            <label className="fs-inspector-field" key={field}>
              <input id={"fs-copy-field-" + field} data-clip-copy-field={field} type="checkbox"
                checked={copyFields.includes(field)}
                onChange={() => setCopyFields(current => {
                  const next = new Set(current);
                  if (next.has(field)) next.delete(field); else next.add(field);
                  return FILM_CLIP_COPY_FIELDS.filter(item => next.has(item));
                })} />
              {FILM_CLIP_COPY_FIELD_LABELS[field]}
            </label>
          ))}
        </div>
        {clipboardForProject ? <div id="fs-copied-attributes-state" className="fs-alert fs-visible"
          role="status" data-clip-attribute-indicator="true"
          data-clip-attribute-source={clipboardForProject.sourceId}
          data-clip-attribute-fields={clipboardForProject.fields.join(",")}>
          <span>已复制属性（来源 {clipboardForProject.sourceId}）：{clipboardForProject.fields.map(field => FILM_CLIP_COPY_FIELD_LABELS[field]).join("、")}</span>
          <button type="button" id="fs-clear-copied-attributes" className="fs-btn" data-clip-attribute-clear="true"
            onClick={() => { filmClipAttributeClipboard = null; setCopyStateVersion(current => current + 1); setCopyFeedback(""); }}>清除复制状态</button>
        </div> : null}
        <div id="fs-copy-target-summary" className="fs-inspector-description"
          data-clip-attribute-targets={selectedTargetIds.length}
          data-clip-attribute-compatible={targetSummary ? targetSummary.compatibleIds.length : 0}
          data-clip-attribute-incompatible={targetSummary ? targetSummary.incompatible.map(item => item.id).join(",") : ""}>
          {!clipboardForProject
            ? "还没有复制的属性；先“复制属性”，再按住 Ctrl/⌘ 多选要应用的其他片段。"
            : !selectedTargetIds.length
              ? "已复制属性，但还没有选择其他目标片段；请按住 Ctrl/⌘ 多选目标片段。"
              : !targetSummary
                ? "所选目标片段已不存在；请重新选择。"
                : targetSummary.incompatible.length
                  ? "已选择 " + targetSummary.total + " 个目标片段，其中 " + targetSummary.compatibleIds.length +
                    " 个兼容；不兼容：" + targetSummary.incompatible.map(item => item.id).join("、") + "（应用时整批拒绝）。"
                  : "已选择 " + targetSummary.total + " 个兼容目标片段；应用将作为一个精确 revision 事务提交。"}
        </div>
        <div className="fs-grade-batch-actions">
          <button type="button" id="fs-copy-attributes" className="fs-btn" data-clip-copy-action="copy"
            onClick={() => {
              const result = buildClipAttributeCopy(
                clip, copyFields, projectId || filmStore.getField("projectId") || ""
              );
              if (!result.ok) { setCopyFeedback(result.message); return; }
              filmClipAttributeClipboard = result.clipboard;
              setCopyStateVersion(current => current + 1);
              setCopyFeedback("已复制 " + result.clipboard.fields.length + " 项属性（来源 " +
                result.clipboard.sourceId + "）：" +
                result.clipboard.fields.map(field => FILM_CLIP_COPY_FIELD_LABELS[field]).join("、"));
            }}>复制属性</button>
          <button type="button" id="fs-apply-attributes-selected" className="fs-btn" data-clip-apply-action="apply"
            onClick={() => {
              if (!filmClipAttributeClipboard) {
                setCopyFeedback("还没有可应用的属性；请先复制属性。"); return;
              }
              const applyProject = projectId || filmStore.getField("projectId") || "";
              if (filmClipAttributeClipboard.projectId !== applyProject) {
                setCopyFeedback("属性剪贴板属于其他项目；请重新复制属性。"); return;
              }
              const film = filmStore.getField("film");
              const targets: FilmClipInspectorModel[] = [];
              for (const id of filmStore.getField("selectedIds") || []) {
                if (id === clip.id) continue;
                const target = buildClipInspectorModel(film, id);
                if (!target) {
                  setCopyFeedback("目标片段 " + id + " 不存在或已被删除；整批已拒绝，未提交。"); return;
                }
                targets.push(target);
              }
              const result = buildClipAttributeApply(targets, filmClipAttributeClipboard);
              if (!result.ok) { setCopyFeedback(result.message); return; }
              if (!result.ops.length) { setCopyFeedback("属性没有变化"); return; }
              const commit = window.filmStudioCommitPreparedClipOperations;
              if (!commit) {
                setCopyFeedback("批量应用属性失败：Studio 精确 revision 提交接口不可用；整批已拒绝，未提交。"); return;
              }
              const opCount = result.ops.length;
              setCopyFeedback("");
              void Promise.resolve(commit(result.ops)).then(
                (committed) => {
                  if (!committed) {
                    const detail = String(document.getElementById("film-studio-alert")?.textContent || "").trim();
                    setCopyFeedback("批量应用属性失败：" + (detail ||
                      "影片 revision 已变化、存在未提交草稿或服务端拒绝了整批提交；未提交任何目标。"));
                    return;
                  }
                  setCopyFeedback("已应用 " + opCount + " 项属性到 " + targets.length + " 个片段。");
                },
                (error: unknown) => setCopyFeedback("批量应用属性失败：" +
                  String(error instanceof Error ? error.message : error)),
              );
            }}>应用到所选片段</button>
        </div>
        {copyFeedback ? <div id="fs-copy-attributes-feedback" data-clip-copy-feedback="true" className="fs-alert fs-visible fs-error" role="status">{copyFeedback}</div> : null}
      </section>
      <button type="button" id="fs-apply-clip-inspector" className="fs-btn fs-primary" disabled={readOnly}
        onClick={() => {
          const result = buildClipInspectorOperations(clip, {...form});
          if (!result.ok) { setFeedback(result.message); return; }
          const operations=[...result.ops];
          const existingChannels=parseFilmKeyframes(String(attrs["data-film-keyframes"]||""));
          if(JSON.stringify(existingChannels)!==JSON.stringify(keyframeChannels)){
            operations.push({op:"set",clip:clip.id,field:"data-film-keyframes",
              value:keyframeChannels.length?JSON.stringify(keyframeChannels.map(channel=>({
                property:channel.property,keyframes:channel.keyframes.slice().sort((a,b)=>a.at-b.at)
                  .map(point=>({at:Number(point.at.toFixed(6)),value:Number(point.value.toFixed(6)),easing:point.easing}))
              }))):null});
          }
          if(gradeDirty && (clip.tag==="video"||clip.tag==="img")){
            if(gradeDraft.error){setGradeFeedback(gradeDraft.error);return;}
            if(!gradeDraftIsValid(gradeDraft)){
              setGradeFeedback("Grade 数值无效，请检查输入。");
              return;
            }
            const gradeValue=filmGradeValueFromDraft(gradeDraft);
            const currentGrade=String(attrs["data-film-grade"]||"");
            if(gradeValue!==null||currentGrade){
              operations.push({op:"set",clip:clip.id,field:"data-film-grade",value:gradeValue});
            }
          }
          if (!operations.length) { setFeedback("属性没有变化。"); return; }
          const commit = window.filmStudioCommitInspectorOperations;
          if (!commit) { setFeedback("Studio 编辑提交接口不可用。"); return; }
          setFeedback("");
          void Promise.resolve(commit(operations)).catch((error: unknown) => {
            setFeedback("属性提交失败：" + String(error instanceof Error ? error.message : error));
          });
        }}
      >应用片段属性</button>
      <button type="button" id="fs-toggle-clip-lock" className="fs-btn" disabled={trackLocked}
        onClick={() => { void window.filmStudioSetClipLock?.(clip.id, !clipLocked); }}
      >{clipLocked ? "解锁片段" : "锁定片段"}</button>
    </div>
  );
};

const StudioAiDirector: React.FC<{model: FilmStudioAiDirectorModel}> = ({model}) => {
  // 欢迎提示不再作为假消息常驻聊天记录（用户裁决：帮助文字气泡式显示
  // 一下即自动消失）。真正的对话历史从用户第一条指令开始累积。
  const messages = model.messages;
  const proposal = model.proposal;
  const proposalIsStale = !!proposal &&
    (!model.currentRevision || proposal.baseRevision !== model.currentRevision);
  return (
    <>
      {proposal ? (
        <div className="fs-proposal-panel" id="fs-proposal-panel" data-react-ai-proposal="true">
          <strong id="fs-proposal-summary">{proposal.summary || "AI 候选修改"}</strong>
          <p id="fs-proposal-detail">{proposal.operationCount} 项操作 · 基于 revision {proposal.baseRevision} · 尚未写入正式文档</p>
          {proposalIsStale ? (
            <p id="fs-proposal-stale-warning" className="fs-proposal-stale-warning" role="alert">
              当前影片 revision 已变化（当前：{model.currentRevision || "未知"}）。此提案基于旧 revision {proposal.baseRevision}，不能预览或应用。请重新生成提案，或拒绝此提案。
            </p>
          ) : null}
          <details className="fs-proposal-operation-list" data-react-proposal-details="true">
            <summary>查看具体改动（{proposal.operationCount} 项）</summary>
            <ol>
              {proposal.operationPreviews.map((item) => (
                <li key={item.id}>
                  <strong>{item.action}</strong> · {item.target}
                  <p>{item.detail}</p>
                  {item.before ? <p className="fs-proposal-before">修改前：{item.before}</p> : null}
                  {item.after ? <p className="fs-proposal-after">修改后：{item.after}</p> : null}
                </li>
              ))}
            </ol>
            {proposal.truncatedCount ? <p>另有 {proposal.truncatedCount} 项操作未在此展开。</p> : null}
            {proposal.affectedClips.length ? <p className="fs-proposal-affected">影响对象：{proposal.affectedClips.join("；")}</p> : null}
            {proposal.affectedTruncatedCount ? <p>另有 {proposal.affectedTruncatedCount} 个受影响对象未列出。</p> : null}
          </details>
          <div className="fs-proposal-actions">
            <button className="fs-btn" type="button" data-film-action="preview-proposal"
              disabled={proposalIsStale} title={proposalIsStale ? "提案基于旧 revision，请重新生成" : undefined}>重新预览</button>
            <button className="fs-btn" type="button" data-film-action="reject-proposal">拒绝</button>
            <button className="fs-btn fs-primary" type="button" data-film-action="apply-proposal"
              disabled={proposalIsStale} title={proposalIsStale ? "提案基于旧 revision，请重新生成" : undefined}>确认应用</button>
          </div>
        </div>
      ) : null}
      <div id="fs-chat-log" className="fs-chat-log" aria-live="polite" data-react-ai-chat-log="true">
        {messages.map((message, index) => (
          <div
            className={"fs-chat-message " + (message.role === "user" ? "fs-user" : "fs-assistant")}
            key={index}
          >{message.text}</div>
        ))}
      </div>
      <div className="fs-chat-input-row">
        <input
          id="fs-chat-input"
          type="text"
          placeholder="描述你要修改的影片……"
          aria-label="给 AI 导演的修改指令"
          onKeyDown={(event) => { if (event.key === "Enter") void window.filmStudioAsk?.(); }}
        />
        <button className="fs-btn" type="button" data-film-action="cancel-ai" title="停止本轮生成；生成中再次发送新指令会中止并按新方向重新规划">停止 / 转向</button>
        <button className="fs-btn fs-primary" type="button" data-film-action="ask">发送指令</button>
      </div>
    </>
  );
};

const StudioTimelineContextMenu: React.FC<{model: FilmTimelineContextMenu}> = ({model}) => {
  const menuRef = useRef<HTMLDivElement | null>(null);
  const [menuPosition,setMenuPosition] = useState(() => ({
    left:Math.max(8,Math.min(model.x,window.innerWidth-300)),
    top:Math.max(8,Math.min(model.y,window.innerHeight-430)),
  }));
  useLayoutEffect(() => {
    const reposition = () => {
      const menu = menuRef.current;
      if (!menu) return;
      const bounds = menu.getBoundingClientRect();
      const next = {
        left:Math.max(8,Math.min(model.x,window.innerWidth-bounds.width-8)),
        top:Math.max(8,Math.min(model.y,window.innerHeight-bounds.height-8)),
      };
      setMenuPosition(current =>
        Math.abs(current.left-next.left)<0.5 && Math.abs(current.top-next.top)<0.5
          ? current : next
      );
    };
    reposition();
    window.addEventListener("resize",reposition);
    return () => window.removeEventListener("resize",reposition);
  }, [model.x,model.y]);
  const [transitionDuration,setTransitionDuration] = useState("0.5");
  const [transitionDurationTouched,setTransitionDurationTouched] = useState(false);
  const action = (name: string) => (event: React.MouseEvent<HTMLButtonElement>) => {
    event.preventDefault();
    event.stopPropagation();
    window.filmStudioContextMenuAction?.(name, model.clipId);
  };
  const transitionAction = (name:string) => (event:React.MouseEvent<HTMLButtonElement>) => {
    event.preventDefault();
    event.stopPropagation();
    window.filmStudioContextMenuAction?.(name,model.clipId,transitionDurationTouched?transitionDuration:undefined);
  };
  return createPortal(
    <div ref={menuRef} className="fs-context-menu" role="menu" data-react-context-menu="true"
      style={{position:"fixed",left:menuPosition.left,top:menuPosition.top}}
      onContextMenu={event => { event.preventDefault(); event.stopPropagation(); }}
      onPointerDown={event => event.stopPropagation()}>
      <button type="button" role="menuitem" data-context-action="copy" onClick={action("copy")}>复制所选片段</button>
      <button type="button" role="menuitem" data-context-action="duplicate" onClick={action("duplicate")}>重复所选片段</button>
      <button type="button" role="menuitem" data-context-action="paste" onClick={action("paste")}>粘贴到播放头</button>
      <div className="fs-context-separator" />
      <button type="button" role="menuitem" data-context-action="split" onClick={action("split")}>在播放头切分</button>
      <div className="fs-context-transition-settings">
        <label htmlFor="fs-context-transition-duration">转场时长（秒）
          <input id="fs-context-transition-duration" type="number" min={0.05} max={60} step={0.05}
            value={transitionDuration} data-transition-duration="true" aria-label="转场时长（秒）"
            onChange={event=>{setTransitionDuration(event.currentTarget.value);setTransitionDurationTouched(true);}} />
        </label>
        <small>未修改时按默认时长和现有淡化属性计算；无重叠接续保留位置，交叉淡化会左移后续同轨片段。</small>
      </div>
      <button type="button" role="menuitem" data-context-action="fade-transition" onClick={transitionAction("fade-transition")} title="同轨相邻片段淡出/淡入；不重叠、不改变位置">淡出/淡入接续（无重叠）</button>
      <button type="button" role="menuitem" data-context-action="crossfade-transition" onClick={transitionAction("crossfade-transition")} title="交叉重叠淡化；下一片段提前，后续同轨片段随之左移">交叉淡化（重叠）</button>
      <button type="button" role="menuitem" data-context-action="delete" onClick={action("delete")} title="只移除所选片段，后续内容时间不变">删除并保留空隙</button>
      <button type="button" role="menuitem" data-context-action="ripple" onClick={action("ripple")} title="删除所选时间段，并收拢所有受影响轨道">波纹删除（收拢时间线）</button>
      <div className="fs-context-separator" />
      <button type="button" role="menuitem" data-context-action="inspector" onClick={action("inspector")}>打开属性检查器</button>
    </div>,
    document.body
  );
};

const StudioToolbar: React.FC = () => {
  const rendering = useFilmStoreField("rendering");
  const projectId = useFilmStoreField("projectId");
  const revision = useFilmStoreField("revision");
  const filmValue = useFilmStoreField("film") as {fps?: number; duration?: number} | null;
  const durationValue = useFilmStoreField("duration");
  const playhead = useFilmStoreField("playhead");
  const rangeStart = useFilmStoreField("exportRangeStartFrame");
  const rangeEnd = useFilmStoreField("exportRangeEndFrame");
  const rangeProjectId = useFilmStoreField("exportRangeProjectId");
  const rangeRevision = useFilmStoreField("exportRangeRevision");
  const rawFps = Number(filmValue?.fps);
  const fps = Number.isFinite(rawFps) && rawFps > 0 ? Math.max(1, Math.min(60, rawFps)) : 30;
  const rawDuration = Number(filmValue?.duration);
  const duration = Number.isFinite(rawDuration) && rawDuration > 0 ? rawDuration : Math.max(0, Number(durationValue) || 0);
  const totalFrames = Math.max(0, Math.ceil(duration * fps - 1e-8));
  const hasRange = rangeStart != null || rangeEnd != null;
  const rangeBound = rangeProjectId === projectId && rangeRevision === revision;
  const start = rangeBound ? rangeStart : null;
  const end = rangeBound ? rangeEnd : null;
  const rangeValid = !rendering && start != null && end != null &&
    Number.isInteger(start) && Number.isInteger(end) &&
    start >= 0 && start < end && end <= totalFrames;
  const playheadFrame = Math.max(0, Math.min(totalFrames, Math.round((Number(playhead) || 0) * fps)));
  const frameLabel = (frame: number | null): string =>
    frame == null ? "未设置" : `帧 ${frame} · ${formatFilmTime(frame / fps)}`;
  const rangeSummary = hasRange && !rangeBound
    ? "区间已失效（项目或 revision 已变化），请重新设定"
    : rangeValid
      ? `区间 ${start}–${end} 帧（${((end! - start!) / fps).toFixed(3)} 秒）· 当前播放头帧 ${playheadFrame}`
      : `当前播放头帧 ${playheadFrame} / 共 ${totalFrames} 帧`;
  return (
    <>
      <button className="fs-btn" type="button" data-film-action="undo">撤销</button>
      <button className="fs-btn" type="button" data-film-action="redo">重做</button>
      <button className="fs-btn" type="button" data-film-action="reload">重新载入</button>
      <span className="fs-export-range" data-export-range="true"
        style={{display:"inline-flex",alignItems:"center",gap:"4px",flexWrap:"wrap"}}>
        <span data-export-range-status="true" title={rangeSummary}
          style={{fontSize:"11px",color:"#a9bfba",maxWidth:"360px"}}>
          In {frameLabel(start)} / Out {frameLabel(end)} · {rangeSummary}
        </span>
        <button className="fs-btn" type="button" data-film-action="export-range-in"
          disabled={rendering || !filmValue}
          title="将当前播放头帧设为区间起点（包含）">设 In</button>
        <button className="fs-btn" type="button" data-film-action="export-range-out"
          disabled={rendering || !filmValue}
          title="将当前播放头帧设为区间终点（不包含）">设 Out</button>
        <button className="fs-btn" type="button" data-film-action="export-range-clear"
          disabled={rendering || (rangeStart == null && rangeEnd == null)}
          title="清除本次 Studio 会话的区间选择">清除区间</button>
        <button className="fs-btn fs-primary" type="button" data-film-action="render-range"
          disabled={!rangeValid} aria-busy={rendering}
          title={rangeValid ? "只导出所选帧区间到独立 MP4/QC" : "请先设定有效的 In/Out 帧区间"}>导出区间 MP4</button>
      </span>
      <button className="fs-btn fs-primary" type="button" data-film-action="render"
        disabled={rendering} aria-busy={rendering}
        title={rendering ? "导出任务进行中" : undefined}>导出 MP4</button>
      <button className="fs-btn" type="button" data-film-action="close" title="退出全屏 Studio，不切回旧编辑状态">退出 Studio</button>
    </>
  );
};

type AudioWaveformCanvasProps = {
  clipId: string;
  waveformKey: string;
  duration: number;
  pixelsPerSecond: number;
  sourceStart: number;
  sourceEnd: number | null;
  source: FilmStudioTimelineWaveformSource | undefined;
};

const AudioWaveformCanvas: React.FC<AudioWaveformCanvasProps> = ({
  clipId,waveformKey,duration,pixelsPerSecond,sourceStart,sourceEnd,source,
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    delete canvas.dataset.reactWaveformPainted;
    const width = filmTimelineMath.clipWidth(duration || 1,pixelsPerSecond,16,1,1800,true);
    const height = Math.max(18,Math.min(40,canvas.parentElement ? canvas.parentElement.clientHeight - 6 : 30));
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0,0,width,height);
    if (!source || !Number.isFinite(source.duration) || source.duration <= 0 || !source.peaks.length) {
      canvas.title = "音频波形等待解码";
      return;
    }
    const start = Math.max(0,Math.min(source.duration,sourceStart || 0));
    const end = sourceEnd == null || !Number.isFinite(sourceEnd)
      ? source.duration
      : Math.max(start,Math.min(source.duration,sourceEnd));
    const first = Math.max(0,Math.min(source.peaks.length - 1,Math.floor(start / source.duration * source.peaks.length)));
    const last = Math.max(first + 1,Math.min(source.peaks.length,Math.ceil(end / source.duration * source.peaks.length)));
    const count = Math.max(1,last - first), mid = height / 2;
    ctx.fillStyle = "rgba(211,250,241,.72)";
    for (let x = 0; x < width; x++) {
      const index = first + Math.min(count - 1,Math.floor(x / width * count));
      const amplitude = (source.peaks[index] || 0) / 255;
      const bar = Math.max(1,amplitude * (height - 4));
      ctx.fillRect(x,mid - bar / 2,1,bar);
    }
    canvas.title = "素材波形 · 源区间 " + start.toFixed(2) + "–" + end.toFixed(2) + " 秒";
    canvas.dataset.reactWaveformPainted = "true";
  },[clipId,waveformKey,duration,pixelsPerSecond,sourceStart,sourceEnd,source]);
  return <canvas className="fs-clip-waveform" data-waveform-clip={clipId} data-waveform-key={waveformKey}
    aria-label="音频波形" ref={canvasRef} />;
};

const drawVolumeEnvelopeCanvas = (
  canvas: HTMLCanvasElement,
  duration: number,
  pixelsPerSecond: number,
  points: readonly FilmStudioTimelineEnvelopePoint[],
): void => {
  if (!Number.isFinite(duration) || duration <= 0) return;
  const width = filmTimelineMath.clipWidth(duration,pixelsPerSecond,24,1,1800,true);
  const height = Math.max(24,canvas.parentElement ? canvas.parentElement.clientHeight - 2 : 40);
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.clearRect(0,0,width,height);
  const xy = (point: FilmStudioTimelineEnvelopePoint) => ({
    x:Math.max(0,Math.min(width,point.t / duration * width)),
    y:height - 4 - Math.max(0,Math.min(1,point.v)) * (height - 8),
  });
  const plotted = points
    .filter(point => Number.isFinite(point.t) && Number.isFinite(point.v) && point.t >= 0 && point.t <= duration)
    .slice()
    .sort((a,b) => a.t - b.t);
  if (!plotted.length) plotted.push({t:0,v:1},{t:duration,v:1});
  const first = plotted[0], last = plotted[plotted.length - 1];
  if (first.t > 0) plotted.unshift({t:0,v:first.v});
  if (last.t < duration) plotted.push({t:duration,v:last.v});
  ctx.strokeStyle = "rgba(255,220,134,.95)";
  ctx.lineWidth = 1.5;
  ctx.beginPath();
  plotted.forEach((point,index) => {
    const p = xy(point);
    if (index === 0) ctx.moveTo(p.x,p.y);
    else ctx.lineTo(p.x,p.y);
  });
  ctx.stroke();
  ctx.fillStyle = "#fff0b3";
  ctx.strokeStyle = "#4a3620";
  ctx.lineWidth = 1;
  points.filter(point => point.t >= 0 && point.t <= duration).forEach(point => {
    const p = xy(point);
    ctx.beginPath();
    ctx.arc(p.x,p.y,3,0,Math.PI * 2);
    ctx.fill();
    ctx.stroke();
  });
  canvas.title = "音量包络倍率 0–1 · " + points.length + " 个关键帧。拖动曲线添加/调整，Shift 或右键删除内部点。";
  canvas.dataset.reactEnvelopePainted = "true";
};

type VolumeEnvelopeCanvasProps = {
  clipId: string;
  duration: number;
  pixelsPerSecond: number;
  points: FilmStudioTimelineEnvelopePoint[];
  preview: FilmStudioTimelineEnvelopePreview;
  onContextMenu?: React.MouseEventHandler<HTMLCanvasElement>;
  onClick?: React.MouseEventHandler<HTMLCanvasElement>;
  onPointerDown?: React.PointerEventHandler<HTMLCanvasElement>;
  onPointerMove?: React.PointerEventHandler<HTMLCanvasElement>;
  onPointerUp?: React.PointerEventHandler<HTMLCanvasElement>;
  onPointerCancel?: React.PointerEventHandler<HTMLCanvasElement>;
};

const VolumeEnvelopeCanvas: React.FC<VolumeEnvelopeCanvasProps> = ({
  clipId,duration,pixelsPerSecond,points,preview,
  onContextMenu,onClick,onPointerDown,onPointerMove,onPointerUp,onPointerCancel,
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const isPreview = preview?.clipId === clipId;
  const visiblePoints = isPreview ? preview.points : points;
  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    delete canvas.dataset.reactEnvelopePainted;
    drawVolumeEnvelopeCanvas(canvas,duration,pixelsPerSecond,visiblePoints);
  },[clipId,duration,pixelsPerSecond,visiblePoints]);
  return (
    <canvas
      ref={canvasRef}
      className="fs-clip-envelope"
      data-envelope-clip={clipId}
      data-react-envelope-source={isPreview ? "preview" : "document"}
      aria-label="音量包络：拖动添加或调整关键帧；Shift 或右键删除内部点"
      onContextMenu={onContextMenu}
      onClick={onClick}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerCancel}
    />
  );
};

const TimelinePlayheadLine: React.FC<{pixelsPerSecond:number}> = ({pixelsPerSecond}) => {
  const playhead=useFilmStoreField("playhead");
  return <div className="fs-playhead" id="fs-playhead-line"
    style={{left:132 + filmTimelineMath.clipLeft(playhead,pixelsPerSecond)}} />;
};

const TimelineScrubRuler: React.FC<{model:FilmTimelineSurfaceModel}> = ({model}) => {
  const playhead=useFilmStoreField("playhead");
  const duration=useFilmStoreField("duration");
  const activeScrubPointerId = useRef<number | null>(null);
  const pendingScrubPointer = useRef<{
    pointerId: number; startX: number; startY: number; startedOnTick: boolean; tickAt: number | null;
  } | null>(null);
  const seekFromRulerPointer = (clientX: number, body: HTMLDivElement) => {
    const rect = body.getBoundingClientRect();
    const localX = clientX - rect.left;
    const seconds = Math.max(0, Math.min(duration, localX / Math.max(0.000001, model.pixelsPerSecond)));
    window.filmStudioSeek?.(seconds);
  };
  return (
    <div className="fs-ruler" style={{width:model.totalWidth}}>
      <div className="fs-ruler-head">
        <span>时码</span>
        <button type="button" className="fs-ruler-add-marker" data-film-add-marker="true"
          title="在当前播放头位置添加影片标记" aria-label="添加影片标记"
          onClick={() => { void window.filmStudioAddTimelineMarker?.(); }}>＋标记</button>
      </div>
      <div
        className="fs-ruler-body"
        id="fs-ruler-body"
        data-react-scrub-ready="true"
        role="slider"
        aria-label="时间尺播放头位置；点击刻度跳转，拖动或使用方向键定位"
        aria-valuemin={0}
        aria-valuemax={duration}
        aria-valuenow={Math.min(duration, Math.max(0, playhead))}
        aria-valuetext={Math.min(duration, Math.max(0, playhead)).toFixed(2) + " 秒"}
        tabIndex={0}
        style={{width:model.laneWidth}}
        onKeyDown={event => {
          if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
          event.preventDefault();
          event.stopPropagation();
          const ruler = event.currentTarget;
          const step = event.shiftKey ? 0.1 : 1;
          const currentPlayhead = asNumber(filmStore.getField("playhead"),playhead);
          window.filmStudioSeek?.(currentPlayhead + (event.key === "ArrowRight" ? step : -step));
          // Legacy seek/runtime synchronization may touch other editor surfaces. Keep
          // successive keyboard nudges anchored to the accessible React ruler.
          if (document.activeElement !== ruler) ruler.focus({preventScroll:true});
        }}
        onPointerDown={event => {
          if (event.button !== 0) return;
          const target = event.target;
          const tick = target instanceof Element ? target.closest(".fs-ruler-mark") : null;
          const rawTickAt = tick ? Number(tick.getAttribute("data-at")) : NaN;
          const tickAt = Number.isFinite(rawTickAt) ? rawTickAt : null;
          pendingScrubPointer.current = {
            pointerId:event.pointerId,startX:event.clientX,startY:event.clientY,
            startedOnTick:!!tick,tickAt
          };
          // Capture once, at the owning surface. Clicks on marks are resolved by
          // pointerup using data-at; a real drag is activated only after 4px.
          event.currentTarget.setPointerCapture(event.pointerId);
          if (!tick) seekFromRulerPointer(event.clientX, event.currentTarget);
        }}
        onPointerMove={event => {
          const pending = pendingScrubPointer.current;
          if (!pending || pending.pointerId !== event.pointerId) return;
          if (activeScrubPointerId.current !== event.pointerId) {
            const dx = event.clientX - pending.startX;
            const dy = event.clientY - pending.startY;
            if (Math.hypot(dx, dy) < 4) return;
            activeScrubPointerId.current = event.pointerId;
          }
          if (activeScrubPointerId.current === event.pointerId) {
            seekFromRulerPointer(event.clientX, event.currentTarget);
          }
        }}
        onPointerUp={event => {
          const pending = pendingScrubPointer.current;
          if (pending?.pointerId === event.pointerId) {
            // Manual tick resolution avoids depending on synthetic child click after
            // pointer capture, and prevents a drag started on a tick from snapping back.
            if (activeScrubPointerId.current !== event.pointerId &&
                pending.startedOnTick && pending.tickAt !== null) {
              window.filmStudioSeek?.(pending.tickAt);
            }
            pendingScrubPointer.current = null;
          }
          if (activeScrubPointerId.current !== event.pointerId) return;
          activeScrubPointerId.current = null;
        }}
        onPointerCancel={event => {
          if (pendingScrubPointer.current?.pointerId === event.pointerId) {
            pendingScrubPointer.current = null;
          }
          if (activeScrubPointerId.current !== event.pointerId) return;
          activeScrubPointerId.current = null;
        }}
      >
        {model.ticks.map((tick) => (
          <div className="fs-ruler-mark" data-at={tick.at} style={{left:tick.left}} key={tick.at}>{tick.label}</div>
        ))}
      </div>
      <div className="fs-ruler-film-markers-layer" style={{width:model.laneWidth}} role="group" aria-label="影片标记">
        {model.markers.map(marker => (
          <button type="button" key={marker.id} className="fs-ruler-film-marker"
            data-film-timeline-marker-id={marker.id} data-at={marker.at}
            style={{left:marker.left}} title={marker.label + " · " + formatFilmTime(marker.at) + "；左键跳转，右键编辑/删除"}
            aria-label={"跳转到影片标记 " + marker.label + "，" + formatFilmTime(marker.at)}
            onClick={event => {
              event.preventDefault(); event.stopPropagation();
              window.filmStudioSeek?.(marker.at);
            }}
            onContextMenu={event => {
              event.preventDefault(); event.stopPropagation();
              void window.filmStudioEditTimelineMarker?.(marker.id);
            }}>◆</button>
        ))}
      </div>
    </div>
  );
};

const TimelineSurface: React.FC<{model: FilmTimelineSurfaceModel}> = React.memo(({model}) => {
  const gesturePreview = useFilmStoreField("timelineGesturePreview");
  const snapGuide = useFilmStoreField("timelineSnapGuide");
  const dropTarget = useFilmStoreField("timelineDropTarget");
  const activeDragIds = useFilmStoreField("timelineActiveDragIds");
  const envelopePreview = useFilmStoreField("timelineEnvelopePreview");
  const waveformSources = useFilmStoreField("timelineWaveformSources");
  const envelopeMode = useFilmStoreField("envelopeMode");
  const slideMode = useFilmStoreField("slideMode");
  const slipMode = useFilmStoreField("slipMode");
  const selectedIdsVersion=useFilmStoreField("selectedIdsVersion");
  const selectedIds=filmStore.getSnapshot().selectedIds;
  // The version is the scalar subscription token; the array proxy is stable by design.
  void selectedIdsVersion;
  const previewForClip = (clipId: string): FilmTimelineGesturePreviewGeometry | null => {
    const entry = gesturePreview?.[clipId];
    if (typeof entry === "number") return {left:entry};
    return entry || null;
  };
  const previewForTrack = (trackId: string): FilmStudioTimelineGesturePreviewGeometry | null => {
    const entry = gesturePreview?.["__proposal_track_removed__:" + trackId];
    return typeof entry === "number" ? null : (entry || null);
  };
  const proposalAddedTracks: Array<{id:string;preview:FilmStudioTimelineGesturePreviewGeometry}> = [];
  const crossTrackGhostsByTrack = new Map<string, FilmTimelineSurfaceClip[]>();
  const proposalAdditionsByTrack = new Map<string, Array<{id:string; preview:FilmStudioTimelineGesturePreviewGeometry}>>();
  for (const [previewKey,rawEntry] of Object.entries(gesturePreview || {})) {
    if (typeof rawEntry === "number" || !rawEntry) continue;
    if (rawEntry.previewTrack === true && rawEntry.added === true && rawEntry.targetTrackId) {
      proposalAddedTracks.push({id:rawEntry.targetTrackId,preview:rawEntry});
    }
    if (rawEntry.added !== true) continue;
    const id = previewKey.startsWith("__proposal_added__:") ? previewKey.slice("__proposal_added__:".length) : previewKey;
    const targetTrackId = rawEntry.targetTrackId;
    if (!id || !targetTrackId || rawEntry.at == null) continue;
    const additions = proposalAdditionsByTrack.get(targetTrackId) || [];
    additions.push({id,preview:rawEntry});
    proposalAdditionsByTrack.set(targetTrackId,additions);
  }
  for (const sourceTrack of model.tracks) {
    for (const clip of sourceTrack.clips) {
      const targetTrackId = previewForClip(clip.id)?.targetTrackId;
      if (!targetTrackId || targetTrackId === clip.trackId) continue;
      const ghosts = crossTrackGhostsByTrack.get(targetTrackId) || [];
      ghosts.push(clip);
      crossTrackGhostsByTrack.set(targetTrackId, ghosts);
    }
  }
  proposalAddedTracks.sort((left,right) =>
    Number(left.preview.trackIndex ?? model.tracks.length) - Number(right.preview.trackIndex ?? model.tracks.length));
  const removedTracks = model.tracks.filter(track => !!previewForTrack(track.id)?.removed);
  const survivingTracks = model.tracks.filter(track => !previewForTrack(track.id)?.removed);
  const candidateTrackCount = survivingTracks.length + proposalAddedTracks.length;
  const proposalTrackAtIndex = new Map<number, typeof proposalAddedTracks[number]>();
  proposalAddedTracks.forEach(item => {
    const rawIndex = item.preview.trackIndex;
    const index = Number.isInteger(rawIndex)
      ? Math.max(0,Math.min(Math.max(0,candidateTrackCount-1),Number(rawIndex)))
      : Math.max(0,candidateTrackCount-1);
    proposalTrackAtIndex.set(index,item);
  });
  const candidateTrackRows: Array<
    {kind:"existing";track:(typeof model.tracks)[number]} |
    {kind:"added";item:(typeof proposalAddedTracks)[number]}
  > = [];
  let survivingTrackIndex = 0;
  for (let candidateIndex=0;candidateIndex<candidateTrackCount;candidateIndex++) {
    const addedTrack=proposalTrackAtIndex.get(candidateIndex);
    if (addedTrack) {
      candidateTrackRows.push({kind:"added",item:addedTrack});
      continue;
    }
    const existingTrack=survivingTracks[survivingTrackIndex++];
    if (existingTrack) candidateTrackRows.push({kind:"existing",track:existingTrack});
  }
  const renderProposalTrack = ({id,preview}: {id:string;preview:FilmStudioTimelineGesturePreviewGeometry}) => {
    const additions = proposalAdditionsByTrack.get(id) || [];
    const movedGhosts = crossTrackGhostsByTrack.get(id) || [];
    return (
      <div
        className="fs-track fs-track-proposal-added"
        data-track={id}
        data-proposal-track-added={id}
        key={"proposal-track-added-" + id}
        aria-hidden="true"
        style={{opacity:0.92,outline:"2px dashed #65a7dc",outlineOffset:"-2px",background:"rgba(80,145,200,.08)"}}
      >
        <div className="fs-track-head">
          <span className="fs-track-label" title={String(preview.trackLabel || id)}>
            {String(preview.trackLabel || id)} · 候选新增轨道
          </span>
          <span className="fs-track-controls"><span className="fs-proposal-track-state">候选</span></span>
        </div>
        <div className="fs-track-body" style={{width:model.laneWidth}}>
          {movedGhosts.map(clip => {
            const clipPreview = previewForClip(clip.id);
            if (!clipPreview) return null;
            return (
              <div
                className="fs-clip fs-clip-gesture-ghost"
                key={"proposal-track-moved-" + clip.id}
                data-gesture-ghost-for={clip.id}
                data-gesture-target-track={id}
                data-kind={clip.tag}
                aria-hidden="true"
                title={"候选移动：" + clip.title}
                style={{
                  left:clipPreview.at != null ? filmTimelineMath.clipLeft(Number(clipPreview.at),model.pixelsPerSecond)
                    : clipPreview.left ?? filmTimelineMath.clipLeft(clip.at,model.pixelsPerSecond),
                  width:clipPreview.duration !== undefined
                    ? filmTimelineMath.clipWidth(clipPreview.duration ?? null,model.pixelsPerSecond,24,2,0,false)
                    : clipPreview.width ?? filmTimelineMath.clipWidth(clip.duration,model.pixelsPerSecond,24,2),
                  opacity:0.88,outline:"2px dashed #65a7dc",outlineOffset:"-2px",
                  background:"rgba(80,145,200,.2)",
                }}
              >
                <span className="fs-clip-title">{clip.title} · 候选移动</span>
                <span className="fs-clip-subtitle">{formatFilmTime(Number(clipPreview.at ?? clip.at))} · {clipPreview.duration == null ? "时长未知" : Number(clipPreview.duration ?? clip.duration).toFixed(2)+"s"}</span>
              </div>
            );
          })}
          {additions.map(({id:clipId,preview:clipPreview}) => (
            <div
              className="fs-clip fs-clip-gesture-ghost fs-clip-proposal-added"
              key={"proposal-track-clip-" + clipId}
              data-proposal-added={clipId}
              data-gesture-target-track={id}
              data-kind={clipPreview.previewTag || "video"}
              aria-hidden="true"
              title={"候选新增：" + String(clipPreview.previewTitle || clipId)}
              style={{
                left:filmTimelineMath.clipLeft(Number(clipPreview.at || 0),model.pixelsPerSecond),
                width:filmTimelineMath.clipWidth(clipPreview.duration ?? null,model.pixelsPerSecond,24,2,0,false),
                opacity:0.88,outline:"2px dashed #65a7dc",outlineOffset:"-2px",
                background:"rgba(80,145,200,.2)",
              }}
            >
              <span className="fs-clip-title">{String(clipPreview.previewTitle || clipId)} · 候选新增</span>
              <span className="fs-clip-subtitle">{formatFilmTime(Number(clipPreview.at || 0))} · {clipPreview.duration == null ? "时长未知" : Number(clipPreview.duration).toFixed(2)+"s"}</span>
            </div>
          ))}
          {additions.length === 0 && movedGhosts.length === 0 ? <span className="fs-empty fs-proposal-empty-track">候选新增空轨道</span> : null}
        </div>
      </div>
    );
  };
  const activePointerId = useRef<number | null>(null);
  const activeEnvelopePointerId = useRef<number | null>(null);
  const dragPointerSample = useRef<{pointerId:number; clientX:number; clientY:number} | null>(null);
  const dragAutoScrollFrame = useRef<number | null>(null);
  const dragAutoScrollLastFrameTime = useRef<number | null>(null);

  const stopReactDragAutoScroll = useCallback(() => {
    if (dragAutoScrollFrame.current !== null) {
      window.cancelAnimationFrame(dragAutoScrollFrame.current);
      dragAutoScrollFrame.current = null;
    }
    dragAutoScrollLastFrameTime.current = null;
  }, []);

  const startReactDragAutoScroll = useCallback(() => {
    if (dragAutoScrollFrame.current !== null) return;
    const clampScroll = (value:number,max:number):number => Math.max(0,Math.min(max,value));
    const tick = (timestamp:number) => {
      dragAutoScrollFrame.current = null;
      const sample = dragPointerSample.current;
      if (!sample || activePointerId.current !== sample.pointerId) {
        dragAutoScrollLastFrameTime.current = null;
        return;
      }
      const scroll = document.getElementById("fs-timeline-scroll");
      if (!scroll) {
        dragAutoScrollLastFrameTime.current = null;
        return;
      }
      const rect = scroll.getBoundingClientRect();
      const dirX = sample.clientX < rect.left + 28 ? -1
        : sample.clientX > rect.right - 28 ? 1 : 0;
      const dirY = sample.clientY < rect.top + 28 ? -1
        : sample.clientY > rect.bottom - 28 ? 1 : 0;
      if (!dirX && !dirY) {
        dragAutoScrollLastFrameTime.current = null;
        return;
      }
      const maxScrollLeft = Math.max(0,scroll.scrollWidth-scroll.clientWidth);
      const maxScrollTop = Math.max(0,scroll.scrollHeight-scroll.clientHeight);
      const beforeLeft = scroll.scrollLeft;
      const beforeTop = scroll.scrollTop;
      const previous = dragAutoScrollLastFrameTime.current;
      const elapsed = previous === null ? 16 : Math.max(0,Math.min(32,timestamp-previous));
      dragAutoScrollLastFrameTime.current = timestamp;
      // Keep a steady ~650px/s edge scroll independent of display refresh rate.
      const delta = Math.max(1,elapsed*0.65);
      if (dirX) scroll.scrollLeft = clampScroll(beforeLeft+dirX*delta,maxScrollLeft);
      if (dirY) scroll.scrollTop = clampScroll(beforeTop+dirY*delta,maxScrollTop);
      const moved = Math.abs(scroll.scrollLeft-beforeLeft) >= 0.5 ||
        Math.abs(scroll.scrollTop-beforeTop) >= 0.5;
      const atBoundary =
        (dirX === 0 || (dirX < 0 ? scroll.scrollLeft <= 0 : scroll.scrollLeft >= maxScrollLeft)) &&
        (dirY === 0 || (dirY < 0 ? scroll.scrollTop <= 0 : scroll.scrollTop >= maxScrollTop));
      if (moved) {
        const current = dragPointerSample.current;
        if (current && current.pointerId === sample.pointerId) {
          dispatchReactClipGesturePreview({
            pointerId:current.pointerId,
            clientX:current.clientX,
            clientY:current.clientY,
            skipAutoScroll:true,
            preventDefault:() => {},
          });
        }
      } else if (atBoundary) {
        dragAutoScrollLastFrameTime.current = null;
        return;
      }
      dragAutoScrollFrame.current = window.requestAnimationFrame(tick);
    };
    dragAutoScrollFrame.current = window.requestAnimationFrame(tick);
  }, []);

  const updateReactDragAutoScroll = useCallback((event:PointerEvent) => {
    dragPointerSample.current = {
      pointerId:event.pointerId,
      clientX:event.clientX,
      clientY:event.clientY,
    };
    const scroll = document.getElementById("fs-timeline-scroll");
    if (!scroll) {
      stopReactDragAutoScroll();
      return;
    }
    const rect = scroll.getBoundingClientRect();
    const atEdge = event.clientX < rect.left + 28 || event.clientX > rect.right - 28 ||
      event.clientY < rect.top + 28 || event.clientY > rect.bottom - 28;
    if (atEdge) startReactDragAutoScroll();
    else stopReactDragAutoScroll();
  }, [startReactDragAutoScroll, stopReactDragAutoScroll]);

  const updateReactGestureTarget = useCallback((event:PointerEvent) => {
    const state = filmStore.getSnapshot();
    const gesture = state.timelineGestureContext;
    if (!gesture || gesture.mode !== "move" || gesture.pointerId !== event.pointerId) return;
    const deltaX = event.clientX-gesture.startX;
    const deltaY = event.clientY-gesture.startY;
    if (!gesture.active && Math.hypot(deltaX,deltaY) < 5) return;

    const scroll = document.getElementById("fs-timeline-scroll");
    if (!scroll) return;
    const {tracks,candidates} = reactMoveGestureSnapshot(event,state,gesture);

    const element = document.elementFromPoint(event.clientX,event.clientY);
    const row = element instanceof Element ? element.closest(".fs-track") : null;
    const rowTrackId = row?.getAttribute("data-track") || "";
    const hasTargetTrack = !!row && !!rowTrackId && gesture.trackOrder.includes(rowTrackId);
    const targetTrackId = hasTargetTrack
      ? rowTrackId
      : String(gesture.trackId || gesture.members[0]?.trackId || "");
    let invalidTargetMessage:string | undefined;

    if (hasTargetTrack) {
      const rawFps = Number(timelineRecord(state.film).fps);

      const frameRate = Number.isFinite(rawFps) && rawFps > 0
        ? Math.max(1,Math.min(120,rawFps)) : 30;
      const minimumStart = gesture.members.reduce(
        (minimum,member) => Math.min(minimum,member.originalAt),Number.POSITIVE_INFINITY
      );
      const rawDeltaSeconds = filmTimelineMath.dragDeltaSeconds(
        event.clientX-gesture.startX,
        scroll.scrollLeft-gesture.startScrollLeft,
        state.pixelsPerSecond
      );
      const moveGesture:FilmTimelineMoveGestureSnapshot = {
        members:gesture.members,
        trackId:gesture.trackId,
        originalTrackIndex:gesture.originalTrackIndex,
        trackOrder:gesture.trackOrder,
        targetTrackId,
        invalidTargetMessage:gesture.invalidTargetMessage,
      };
      const input:FilmTimelineMoveControllerInput = {
        gesture:moveGesture,
        tracks,
        targetTrackId,
        minimumStart,
        rawDeltaSeconds,
        candidates,
        pixelsPerSecond:state.pixelsPerSecond,
        thresholdPixels:8,
        snapEnabled:state.snapEnabled,
        frameRate,
      };
      invalidTargetMessage = filmTimelineGestureController.validateMoveTarget(input) || undefined;
    } else {
      invalidTargetMessage = row
        ? "目标轨道不存在，多选移动已取消。"
        : "请将片段放置到有效轨道上，多选移动已取消。";
    }

    const normalizedError = invalidTargetMessage || undefined;
    const contextChanged = gesture.targetTrackId !== targetTrackId ||
      gesture.invalidTargetMessage !== normalizedError;
    if (contextChanged) {
      filmStore.setField("timelineGestureContext", {
        ...gesture,
        targetTrackId,
        invalidTargetMessage:normalizedError,
      });
    }
    const shouldHighlight = hasTargetTrack &&
      (targetTrackId !== gesture.trackId || !!normalizedError || contextChanged);
    const nextDropTarget = shouldHighlight
      ? {trackId:targetTrackId,invalid:!!normalizedError}
      : null;
    const currentDropTarget = state.timelineDropTarget;
    if (currentDropTarget?.trackId !== nextDropTarget?.trackId ||
        currentDropTarget?.invalid !== nextDropTarget?.invalid) {
      filmStore.setField("timelineDropTarget",nextDropTarget);
    }
  }, []);

  const finishReactDragAutoScroll = useCallback((pointerId:number) => {
    if (dragPointerSample.current?.pointerId === pointerId) dragPointerSample.current = null;
    stopReactDragAutoScroll();
  }, [stopReactDragAutoScroll]);

  useEffect(() => () => {
    dragPointerSample.current = null;
    stopReactDragAutoScroll();
  }, [stopReactDragAutoScroll]);
  useLayoutEffect(() => {
    const ownsPointer = (pointerId:number) => activePointerId.current === pointerId;
    window.filmStudioOwnsClipGesturePointer = ownsPointer;
    return () => {
      if (window.filmStudioOwnsClipGesturePointer === ownsPointer) {
        window.filmStudioOwnsClipGesturePointer = undefined;
      }
    };
  }, []);
  useLayoutEffect(() => {
    const ownsEnvelopePointer = (pointerId:number) => activeEnvelopePointerId.current === pointerId;
    window.filmStudioOwnsEnvelopeGesturePointer = ownsEnvelopePointer;
    return () => {
      if (window.filmStudioOwnsEnvelopeGesturePointer === ownsEnvelopePointer) {
        window.filmStudioOwnsEnvelopeGesturePointer = undefined;
      }
    };
  }, []);
  useEffect(() => {
    const scroll = document.getElementById("fs-timeline-scroll");
    if (!scroll) return;
    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault();
        const direction = event.deltaY < 0 ? 1 : -1;
        const timeline = window.filmStudioReactTimeline;
        if (timeline && typeof timeline.zoom === "function") {
          timeline.zoom(direction,event.clientX);
        } else {
          window.filmStudioZoom?.(direction,event.clientX);
        }
        return;
      }
      // Match the documented trackpad convention: non-100px vertical deltas
      // without modifiers represent two-finger pan, not a discrete mouse wheel.
      // Native horizontal deltaX remains untouched for horizontal trackpad swipes.
      const deltaX = Math.abs(event.deltaX || 0);
      const deltaY = Number(event.deltaY || 0);
      const trackpadPan = deltaX === 0 && deltaY !== 0 && deltaY % 100 !== 0;
      if (trackpadPan) {
        event.preventDefault();
        scroll.scrollLeft += deltaY;
      }
    };
    scroll.addEventListener("wheel", onWheel, {passive:false});
    scroll.dataset.reactZoomReady = "true";
    return () => {
      scroll.removeEventListener("wheel", onWheel);
      delete scroll.dataset.reactZoomReady;
    };
  }, []);
  return (
  <div
    className={"fs-react-timeline-surface" +
      (envelopeMode ? " fs-envelope-mode" : "") +
      (slideMode ? " fs-slide-mode" : "") +
      (slipMode ? " fs-slip-mode" : "")}
    data-react-timeline-surface="true"
    data-envelope-mode={envelopeMode ? "true" : "false"}
    data-slide-mode={slideMode ? "true" : "false"}
    data-slip-mode={slipMode ? "true" : "false"}
    style={{width:model.totalWidth,position:"relative"}}>
    <TimelineScrubRuler model={model} />
    {candidateTrackRows.map((row) => {
      if (row.kind === "added") return renderProposalTrack(row.item);
      const track = row.track;
      const trackProposal = previewForTrack(track.id);
      return (
      <div
        className={"fs-track" + (track.locked ? " fs-track-locked" : "") +
          (track.syncLocked ? " fs-sync-locked" : "") + (track.hidden ? " fs-hidden-track" : "") +
          (track.muted ? " fs-muted-track" : "") +
          (trackProposal?.removed ? " fs-track-proposal-removed" : "") +
          (dropTarget?.trackId === track.id ? (dropTarget.invalid ? " fs-track-drop-invalid" : " fs-track-drop-target") : "")}
        data-track={track.id}
        data-proposal-track-removed={trackProposal?.removed ? track.id : undefined}
        key={track.id}
        style={trackProposal?.removed ? {opacity:0.48,outline:"2px dashed #e5a23d",outlineOffset:"-2px"} : undefined}
      >
        <div className="fs-track-head">
          <span className="fs-track-label" title={track.label}>{track.label}{trackProposal?.removed ? " · 候选删除" : ""}</span>
          <span className="fs-track-controls">
            <button type="button" className="fs-btn" data-track-lock={track.id}
              title={track.locked ? "解锁轨道" : "锁定轨道"}
              onClick={(event) => { event.stopPropagation(); void window.filmStudioToggleTrackLock?.(track.id); }}
            >{track.locked ? "🔒" : "锁"}</button>
            <button type="button" className="fs-btn" data-track-flag="sync-lock" data-track-key={track.id} aria-pressed={track.syncLocked ? "true" : "false"} title={track.syncLocked ? "取消同步锁定" : "启用同步锁定"} onClick={(event) => { event.stopPropagation(); void window.filmStudioToggleTrackFlag?.(track.id, "sync-lock"); }}>{track.syncLocked ? "⇄" : "同步"}</button>
            <button type="button" className="fs-btn" data-track-flag="hidden" data-track-key={track.id} title={track.hidden ? "显示轨道" : "隐藏轨道"} onClick={(event) => { event.stopPropagation(); void window.filmStudioToggleTrackFlag?.(track.id, "hidden"); }}>{track.hidden ? "显" : "隐"}</button>
            <button type="button" className="fs-btn" data-track-flag="muted" data-track-key={track.id} title={track.muted ? "取消静音" : "静音轨道"} onClick={(event) => { event.stopPropagation(); void window.filmStudioToggleTrackFlag?.(track.id, "muted"); }}>{track.muted ? "🔊" : "🔇"}</button>
          </span>
        </div>
        <div className="fs-track-body" style={{width:model.laneWidth}}>
          {track.clips.map((clip) => (
            <div
              className={"fs-clip" +
                (clip.tag === "unmatched" ? " fs-clip-unmatched" : "") +
                (clip.tag === "gap" ? " fs-clip-intentional-gap" : "") +
                (selectedIds.includes(clip.id) ? " fs-clip-selected" : "") +
                (clip.locked ? " fs-clip-locked" : "") +
                (activeDragIds?.includes(clip.id) ? " fs-dragging" : "") +
                (previewForClip(clip.id)?.mode === "roll" ? " fs-rolling" : "") +
                (previewForClip(clip.id)?.mode === "slide" ? " fs-sliding" : "") +
                (previewForClip(clip.id)?.mode === "slip" ? " fs-slipping" : "") +
                (previewForClip(clip.id)?.removed ? " fs-clip-proposal-removed" : "")}
              data-clip={clip.id}
              data-clip-locked={clip.locked ? "true" : "false"}
              data-track={clip.trackId}
              data-kind={clip.tag}
              data-react-timeline-clip={clip.id}
              data-react-gesture-preview={previewForClip(clip.id) ? "true" : "false"}
              data-preview-fade-in={previewForClip(clip.id)?.fadeIn}
              data-preview-fade-out={previewForClip(clip.id)?.fadeOut}
              data-proposal-removed={previewForClip(clip.id)?.removed ? "true" : undefined}
              data-roll-delta={previewForClip(clip.id)?.mode === "roll" ? previewForClip(clip.id)?.deltaLabel : undefined}
              data-slide-delta={previewForClip(clip.id)?.mode === "slide" ? previewForClip(clip.id)?.deltaLabel : undefined}
              data-slip-delta={previewForClip(clip.id)?.mode === "slip" ? previewForClip(clip.id)?.deltaLabel : undefined}
              style={{
                left:previewForClip(clip.id)?.at != null
                  ? filmTimelineMath.clipLeft(Number(previewForClip(clip.id)?.at),model.pixelsPerSecond)
                  : previewForClip(clip.id)?.left ?? filmTimelineMath.clipLeft(clip.at,model.pixelsPerSecond),
                width:previewForClip(clip.id)?.duration !== undefined
                  ? filmTimelineMath.clipWidth(previewForClip(clip.id)?.duration ?? null,model.pixelsPerSecond,24,2,0,false)
                  : previewForClip(clip.id)?.width ?? filmTimelineMath.clipWidth(clip.duration,model.pixelsPerSecond,24,2),
                opacity:previewForClip(clip.id)?.removed ? 0.32 : undefined,
                outline:previewForClip(clip.id)?.removed ? "2px dashed #e5a23d" : undefined,
                outlineOffset:previewForClip(clip.id)?.removed ? "-2px" : undefined,
                 backgroundColor:clip.tag === "gap" ? "#111111" : undefined,
                 border:clip.tag === "gap" ? "1px solid rgba(255,255,255,.24)" : undefined,
              }}
              title={clip.tag === "unmatched"
                ? "\u672a\u5339\u914d\u7d20\u6750\uff1a" + clip.unmatchedRequirement + " \u00b7 \u539f\u56e0\uff1a" + clip.unmatchedReason
                : clip.title}
              key={clip.id}
              onClick={event => window.filmStudioClickClip?.(clip.id,event.nativeEvent)}
              onContextMenu={event => {
                event.preventDefault();
                event.stopPropagation();
                window.filmStudioOpenTimelineContextMenu?.(clip.id,event.clientX,event.clientY);
              }}
              onPointerDown={event => {
                const target = event.target;
                const elementTarget = target instanceof Element ? target : null;
                const trim = elementTarget?.closest("[data-trim]");
                const rawTrimEdge = trim?.getAttribute("data-trim");
                const trimEdge:"start"|"end"|null = rawTrimEdge === "start" ? "start"
                  : rawTrimEdge === "end" ? "end" : null;
                const gestureContext={
                  clipId:clip.id,
                  trimEdge,
                  targetIsButton:!!elementTarget?.closest("button"),
                };
                const timelineBridge=window.filmStudioReactTimeline;
                if (!timelineBridge || typeof timelineBridge.beginClipGesture !== "function") {
                  // A mounted React timeline must not fall back into the legacy
                  // pointer/DOM editor when its typed start contract is incomplete.
                  event.stopPropagation();
                  window.filmStudioShowTimelineStatus?.(
                    "React 时间线片段起手接口不可用；本次编辑已拒绝，未回退到旧版编辑路径。","error"
                  );
                  return;
                }
                const started=timelineBridge.beginClipGesture(event.nativeEvent,gestureContext);
                if(started){
                  activePointerId.current=event.nativeEvent.pointerId;
                  try { event.currentTarget.setPointerCapture(event.nativeEvent.pointerId); } catch { /* synthetic events have no active pointer to capture */ }
                }
              }}
              onPointerMove={event => {
                const pointerEvent=event.nativeEvent;
                if(activePointerId.current!==pointerEvent.pointerId)return;
                updateReactGestureTarget(pointerEvent);
                dispatchReactClipGesturePreview(pointerEvent);
                updateReactDragAutoScroll(pointerEvent);
              }}
              onPointerUp={event => {
                const pointerId=event.nativeEvent.pointerId;
                if(activePointerId.current!==pointerId)return;
                updateReactGestureTarget(event.nativeEvent);
                finishReactDragAutoScroll(pointerId);
                const timelineBridge=window.filmStudioReactTimeline;
                let pending:Promise<void>|void|boolean;
                if (timelineBridge && typeof timelineBridge.endClipGesture === "function") {
                  pending = timelineBridge.endClipGesture(event.nativeEvent);
                } else {
                  // A missing or partial typed bridge cancels the FilmStore gesture;
                  // it must never route pointerup through the legacy editor.
                  pending = cancelReactClipGesture(
                    event.nativeEvent,"React pointer-up bridge unavailable"
                  );
                }
                const clear=()=>{if(activePointerId.current===pointerId)activePointerId.current=null;};
                Promise.resolve(pending).then(clear,clear);
              }}
              onPointerCancel={event => {
                const pointerId=event.nativeEvent.pointerId;
                if(activePointerId.current!==pointerId)return;
                finishReactDragAutoScroll(pointerId);
                event.stopPropagation();
                cancelReactClipGesture(event.nativeEvent);
                Promise.resolve().then(() => {
                  if(activePointerId.current===pointerId)activePointerId.current=null;
                });
              }}
            >
              {clip.thumbnail ? <img className="fs-clip-thumb" src={clip.thumbnail} loading="lazy" alt="" onError={(event) => { event.currentTarget.style.display = "none"; }} /> : null}
              {clip.waveform ? <AudioWaveformCanvas
                clipId={clip.id}
                waveformKey={clip.waveformKey}
                duration={clip.duration ?? 1}
                pixelsPerSecond={model.pixelsPerSecond}
                sourceStart={clip.sourceStart}
                sourceEnd={clip.sourceEnd}
                source={waveformSources[clip.waveformKey]}
              /> : null}
              {clip.envelope ? <VolumeEnvelopeCanvas
                clipId={clip.id}
                duration={clip.duration ?? 0}
                pixelsPerSecond={model.pixelsPerSecond}
                points={clip.envelopePoints}
                preview={envelopePreview}
                onContextMenu={event => event.preventDefault()}
                onClick={event => event.stopPropagation()}
                onPointerDown={event => {
                  if (event.button !== 0 && event.button !== 2) return;
                  event.preventDefault();
                  event.stopPropagation();
                  const pointerId = event.nativeEvent.pointerId;
                  const bounds = event.currentTarget.getBoundingClientRect();
                  const started = window.filmStudioReactTimeline?.beginEnvelopeGesture(event.nativeEvent, {
                    clipId:clip.id,
                    duration:clip.duration ?? 0,
                    points:clip.envelopePoints,
                    rect:{left:bounds.left,top:bounds.top,width:bounds.width,height:bounds.height},
                  });
                  if (started) {
                    activeEnvelopePointerId.current = pointerId;
                    try { event.currentTarget.setPointerCapture(pointerId); } catch { /* synthetic events have no active pointer to capture */ }
                  }
                }}
                onPointerMove={event => {
                  if (activeEnvelopePointerId.current === event.nativeEvent.pointerId) {
                    event.preventDefault();
                    event.stopPropagation();
                    const bounds = event.currentTarget.getBoundingClientRect();
                    window.filmStudioReactTimeline?.moveEnvelopeGesture(event.nativeEvent, {
                      left:bounds.left,top:bounds.top,width:bounds.width,height:bounds.height,
                    });
                  }
                }}
                onPointerUp={event => {
                  const pointerId = event.nativeEvent.pointerId;
                  if (activeEnvelopePointerId.current !== pointerId) return;
                  event.preventDefault();
                  event.stopPropagation();
                  const pending = window.filmStudioReactTimeline?.endEnvelopeGesture(event.nativeEvent);
                  const clear = () => { if (activeEnvelopePointerId.current === pointerId) activeEnvelopePointerId.current = null; };
                  Promise.resolve(pending).then(clear, clear);
                }}
                onPointerCancel={event => {
                  const pointerId = event.nativeEvent.pointerId;
                  if (activeEnvelopePointerId.current !== pointerId) return;
                  event.preventDefault();
                  event.stopPropagation();
                  window.filmStudioReactTimeline?.cancelEnvelopeGesture(event.nativeEvent);
                  Promise.resolve().then(() => {
                    if (activeEnvelopePointerId.current === pointerId) activeEnvelopePointerId.current = null;
                  });
                }}
              /> : null}
              {clip.keyframeMarks.map(mark => (
                <button
                  type="button"
                  className="fs-clip-keyframe-marker"
                  data-film-keyframe-marker={clip.id}
                  data-keyframe-at={mark.at}
                  title={"关键帧 "+mark.at.toFixed(3)+"s · "+mark.properties.join(", ")}
                  aria-label={"跳转到 "+mark.at.toFixed(3)+" 秒关键帧"}
                  style={{left:(clip.duration && clip.duration>0 ? Math.max(0,Math.min(100,mark.at/clip.duration*100)) : 0)+"%"}}
                  key={mark.at}
                  onPointerDown={(event) => {
                    // A marker is a seek target, never the parent clip's drag surface.
                    event.stopPropagation();
                  }}
                  onClick={(event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    window.filmStudioJumpToKeyframe?.(clip.id, mark.at);
                  }}
                />
              ))}
              {previewForClip(clip.id)?.removed ? <span
                data-proposal-remove-label={clip.id}
                aria-hidden="true"
                style={{position:"absolute",zIndex:6,right:4,top:2,pointerEvents:"none",fontSize:10,fontWeight:700,color:"#6b3710",background:"rgba(255,238,208,.96)",border:"1px dashed #e5a23d",padding:"1px 3px"}}
              >候选删除</span> : null}
              {clip.locked ? <span className="fs-clip-lock-mark" aria-label="片段已锁定">🔒</span> : null}
              {clip.trimHandles ? <>
                <span className="fs-trim-handle fs-trim-left" data-trim="start" title="修剪入点" />
                <span className="fs-trim-handle fs-trim-right" data-trim="end" title="修剪出点" />
              </> : null}
              {(previewForClip(clip.id)?.fadeIn ?? 0) > 0 ? <span
                className="fs-clip-fade-preview fs-clip-fade-in" data-fade-preview="in" aria-hidden="true"
                title={"候选淡入 " + Number(previewForClip(clip.id)?.fadeIn || 0).toFixed(2) + "s"}
                style={{
                  position:"absolute",zIndex:5,pointerEvents:"none",top:0,bottom:0,left:0,
                  width:(Math.max(0,Math.min(100,(previewForClip(clip.id)?.fadeIn || 0)/Math.max(0.001,clip.duration ?? 1)*100)))+"%",
                  background:"linear-gradient(to right, rgba(255,255,255,.72), rgba(255,255,255,0))",
                  borderLeft:"2px solid rgba(255,255,255,.82)",
                }}
              /> : null}
              {(previewForClip(clip.id)?.fadeOut ?? 0) > 0 ? <span
                className="fs-clip-fade-preview fs-clip-fade-out" data-fade-preview="out" aria-hidden="true"
                title={"候选淡出 " + Number(previewForClip(clip.id)?.fadeOut || 0).toFixed(2) + "s"}
                style={{
                  position:"absolute",zIndex:5,pointerEvents:"none",top:0,bottom:0,right:0,
                  width:(Math.max(0,Math.min(100,(previewForClip(clip.id)?.fadeOut || 0)/Math.max(0.001,clip.duration ?? 1)*100)))+"%",
                  background:"linear-gradient(to left, rgba(255,255,255,.72), rgba(255,255,255,0))",
                  borderRight:"2px solid rgba(255,255,255,.82)",
                }}
              /> : null}
              {clip.tag === "unmatched" ? <>
                <span className="fs-clip-title">
                  {"\u672a\u5339\u914d\u7d20\u6750 \u00b7 " + (clip.unmatchedRequirement || "\u9700\u6c42\u6587\u672c\u7f3a\u5931")}
                </span>
                <span className="fs-clip-subtitle">
                  {clip.atLabel}{clip.durationLabel}{" \u00b7 "}{clip.unmatchedReason}
                </span>
              </> : clip.tag === "gap" ? <>
                <span className="fs-clip-title">有意留白 · 黑场</span>
                <span className="fs-clip-subtitle">{clip.atLabel}{clip.durationLabel} · 不代表素材缺失</span>
              </> : <>
                <span className="fs-clip-title">{clip.title}</span>
                <span className="fs-clip-subtitle">{clip.atLabel}{clip.durationLabel}</span>
              </>}
            </div>
          ))}
          {(crossTrackGhostsByTrack.get(track.id) || []).map((clip) => {
            const preview = previewForClip(clip.id);
            if (!preview) return null;
            return (
              <div
                className="fs-clip fs-clip-gesture-ghost"
                key={"gesture-ghost-" + clip.id}
                data-gesture-ghost-for={clip.id}
                data-gesture-target-track={track.id}
                data-kind={clip.tag}
                aria-hidden="true"
                style={{
                  left:preview.at != null
                    ? filmTimelineMath.clipLeft(Number(preview.at),model.pixelsPerSecond)
                    : preview.left ?? filmTimelineMath.clipLeft(clip.at,model.pixelsPerSecond),
                  width:preview.duration !== undefined
                    ? filmTimelineMath.clipWidth(preview.duration ?? null,model.pixelsPerSecond,24,2,0,false)
                    : preview.width ?? filmTimelineMath.clipWidth(clip.duration,model.pixelsPerSecond,24,2),
                }}
              >
                <span className="fs-clip-title">{clip.title}</span>
                <span className="fs-clip-subtitle">{clip.atLabel}{clip.durationLabel}</span>
              </div>
            );
          })}
          {(proposalAdditionsByTrack.get(track.id) || []).map(({id,preview}) => (
            <div
              className="fs-clip fs-clip-gesture-ghost fs-clip-proposal-added"
              key={"proposal-added-" + id}
              data-proposal-added={id}
              data-gesture-target-track={track.id}
              data-kind={preview.previewTag || "video"}
              aria-hidden="true"
              title={"候选新增：" + String(preview.previewTitle || id)}
              style={{
                left:filmTimelineMath.clipLeft(Number(preview.at || 0),model.pixelsPerSecond),
                width:filmTimelineMath.clipWidth(preview.duration ?? null,model.pixelsPerSecond,24,2,0,false),
                opacity:0.88,
                outline:"2px dashed #65a7dc",
                outlineOffset:"-2px",
                background:"rgba(80,145,200,.2)",
              }}
            >
              <span className="fs-clip-title">{String(preview.previewTitle || id)} · 候选新增</span>
              <span className="fs-clip-subtitle">{formatFilmTime(Number(preview.at || 0))} · {preview.duration == null ? "时长未知" : Number(preview.duration).toFixed(2)+"s"}</span>
            </div>
          ))}
        </div>
      </div>
      );
    })}
    {removedTracks.map(track => (
      <div
        className="fs-track fs-track-proposal-removed"
        data-track={track.id}
        data-proposal-track-removed={track.id}
        key={"proposal-track-removed-" + track.id}
        aria-hidden="true"
        style={{opacity:0.48,outline:"2px dashed #e5a23d",outlineOffset:"-2px"}}
      >
        <div className="fs-track-head">
          <span className="fs-track-label" title={track.label}>{track.label} · 候选删除</span>
          <span className="fs-track-controls"><span className="fs-proposal-track-state">候选</span></span>
        </div>
        <div className="fs-track-body" style={{width:model.laneWidth}}>
          <span className="fs-empty fs-proposal-empty-track">应用提案后删除这条空轨道</span>
        </div>
      </div>
    ))}
    {snapGuide ? <div id="fs-snap-guide" className="fs-snap-guide"
      style={{left:132 + filmTimelineMath.clipLeft(snapGuide.at,model.pixelsPerSecond)}}
      title={snapGuide.title} data-snap-kind={snapGuide.kind} /> : null}
    <TimelinePlayheadLine pixelsPerSecond={model.pixelsPerSecond} />
  </div>
  );
});

const StudioAssets: React.FC<{model: FilmStudioAssetsModel; mode: FilmStudioAssetMode}> = ({model,mode}) => {
  const libraryAssetsSource = useFilmStoreField("libraryAssets");
  const libraryAssets = useMemo<FilmStudioLibraryAsset[]>(() => libraryAssetsSource
    .filter((asset): asset is Record<string, unknown> =>
      !!asset && typeof asset === "object" && !Array.isArray(asset))
    .filter(asset => ["video","image","audio"].includes(String(asset.type || "").toLowerCase()))
    .map(toLibraryAsset), [libraryAssetsSource]);
  const selectedId=useFilmStoreField("selectedId");
  const film=useFilmStoreField("film");
  const projectId=useFilmStoreField("projectId");
  const revision=useFilmStoreField("revision");
  const timelineVisible=useFilmStoreField("timelineVisible");
  const [preview,setPreview]=useState<FilmStudioUnmatchedReplacePreview | null>(null);
  const [thumbnailState,setThumbnailState]=useState<"loading"|"loaded"|"error">("loading");
  const thumbnailRef=useRef<HTMLImageElement | null>(null);
  const [replacePreview,setReplacePreview]=useState<FilmStudioMatchedReplacePreview | null>(null);
  const [replaceThumbnailState,setReplaceThumbnailState]=useState<"loading"|"loaded"|"error">("loading");
  const replaceThumbnailRef=useRef<HTMLImageElement | null>(null);
  const [replaceError,setReplaceError]=useState("");
  // Closing Studio clears the timeline surface but leaves the assets portal mounted;
  // drop the transient preview so reopening never shows an obsolete snapshot.
  useEffect(() => {
    if (!timelineVisible) {
      setPreview(null);
      setReplacePreview(null);
      setReplaceError("");
    }
  }, [timelineVisible]);

  const selectedClip=useMemo(() => buildClipInspectorModel(film,selectedId),[film,selectedId]);
  const selectedClipUnmatched=selectedClip?.tag === "unmatched";
  const selectedClipReplaceKind=matchedReplaceAssetKind(selectedClip?.tag || "");
  const selectedClipLocked=!!selectedClip && (
    selectedClip.trackLocked ||
    Object.prototype.hasOwnProperty.call(selectedClip.attrs,"data-clip-locked")
  );
  const selectedRequirement=selectedClip ? String(selectedClip.attrs["data-unmatched-requirement"] || "") : "";
  const previewStale=preview != null && (
    preview.projectId !== projectId ||
    preview.targetClipId !== selectedId ||
    preview.revision !== revision ||
    !selectedClip ||
    selectedClip.tag !== "unmatched" ||
    selectedClip.at !== preview.targetAt ||
    selectedClip.duration !== preview.targetDuration ||
    selectedRequirement !== preview.requirement
  );
  const previewState:"loading"|"ready"|"error"|"stale"=previewStale
    ? "stale"
    : thumbnailState === "error"
      ? "error"
      : thumbnailState === "loading"
        ? "loading"
        : "ready";
  const previewCandidate=preview == null ? null
    : libraryAssets.find(asset => asset.id === preview.candidateAssetId) || null;

  const startPreview=(asset:FilmStudioLibraryAsset) => {
    if (!selectedClip || selectedClip.tag !== "unmatched") return;
    // Reopening the same candidate reuses the mounted <img> with an unchanged src;
    // the browser fires no new load event, so derive the state from the decoded image.
    const expectedSrc=assetThumbnailUrl(asset.id, projectId);
    const image=thumbnailRef.current;
    if (image && image.getAttribute("src") === expectedSrc) {
      setThumbnailState(image.complete ? (image.naturalWidth > 0 ? "loaded" : "error") : "loading");
    } else {
      setThumbnailState("loading");
    }
    setPreview({
      projectId,
      targetClipId:selectedId,
      targetAt:selectedClip.at,
      targetDuration:selectedClip.duration,
      requirement:selectedRequirement,
      revision,
      candidateAssetId:asset.id,
      candidateKind:asset.kind,
      candidateLabel:asset.label,
    });
  };
  const confirmPreview=() => {
    if (!preview) return;
    const snapshot=filmStore.getSnapshot();
    const current=buildClipInspectorModel(snapshot.film,snapshot.selectedId);
    const currentRequirement=current ? String(current.attrs["data-unmatched-requirement"] || "") : "";
    const mismatch=snapshot.projectId !== preview.projectId ||
      snapshot.selectedId !== preview.targetClipId ||
      snapshot.revision !== preview.revision ||
      !current ||
      current.tag !== "unmatched" ||
      current.at !== preview.targetAt ||
      current.duration !== preview.targetDuration ||
      currentRequirement !== preview.requirement;
    if (mismatch) {
      setPreview(null);
      return;
    }
    const image=thumbnailRef.current;
    if (!image || !image.complete || image.naturalWidth <= 0) return;
    const candidate=normalizeLibraryAssets(snapshot.libraryAssets)
      .find(asset => asset.id === preview.candidateAssetId);
    if (!candidate || (candidate.kind !== "video" && candidate.kind !== "image")) {
      setPreview(null);
      return;
    }
    void window.filmStudioAddAsset?.(preview.candidateAssetId);
  };

  const previewPanel=preview ? (
    <div
      id="fs-unmatched-replace-preview"
      className="fs-unmatched-replace-preview"
      data-preview-state={previewState}
      data-preview-base-revision={preview.revision}
      data-preview-target-clip={preview.targetClipId}
    >
      <div className="fs-unmatched-replace-preview-head">替换 UNMATCHED 镜头预览</div>
      <div className="fs-unmatched-replace-preview-meta">
        <span>候选：{preview.candidateLabel}</span>
        <span>类型：{preview.candidateKind.toUpperCase()}</span>
        <span>素材时长：{previewCandidate?.duration != null ? previewCandidate.duration.toFixed(2)+"s" : "未知"}</span>
      </div>
      <div className="fs-unmatched-replace-preview-meta">
        <span>目标片段：{preview.targetClipId}</span>
        <span>需求：{preview.requirement || "需求文本缺失"}</span>
      </div>
      <img
        ref={thumbnailRef}
        data-preview-thumbnail
        className="fs-unmatched-replace-preview-thumb"
        alt=""
        src={assetThumbnailUrl(preview.candidateAssetId, preview.projectId)}
        onLoad={() => setThumbnailState("loaded")}
        onError={() => setThumbnailState("error")}
      />
      {previewState === "loading"
        ? <div className="fs-unmatched-replace-preview-status">缩略图生成中，确认暂不可用。</div>
        : previewState === "error"
          ? <div className="fs-unmatched-replace-preview-status fs-error">缩略图加载失败，无法确认替换。</div>
          : previewState === "stale"
            ? <div className="fs-unmatched-replace-preview-status fs-error">目标片段或影片已变化，请重新打开预览。</div>
            : null}
      <div className="fs-unmatched-replace-preview-actions">
        <button
          type="button"
          className="fs-btn fs-primary"
          data-preview-confirm
          disabled={previewState !== "ready"}
          onClick={(event) => { event.stopPropagation(); confirmPreview(); }}
        >确认替换</button>
        <button
          type="button"
          className="fs-btn"
          data-preview-cancel
          onClick={(event) => { event.stopPropagation(); setPreview(null); }}
        >取消</button>
      </div>
    </div>
  ) : null;

  const replacePreviewStale=replacePreview != null && (
    replacePreview.projectId !== projectId ||
    replacePreview.targetClipId !== selectedId ||
    replacePreview.revision !== revision ||
    !selectedClip ||
    selectedClip.tag !== replacePreview.targetTag ||
    selectedClip.at !== replacePreview.targetAt ||
    selectedClip.duration !== replacePreview.targetDuration ||
    String(selectedClip.attrs["src"] || "") !== replacePreview.targetSrc ||
    selectedClipLocked ||
    replacePreview.targetLocked
  );
  const replaceNeedsThumbnail=replacePreview != null && replacePreview.candidateKind !== "audio";
  const replacePreviewState:"loading"|"ready"|"error"|"stale"=replacePreviewStale
    ? "stale"
    : replaceError
      ? "error"
      : replaceNeedsThumbnail && replaceThumbnailState === "error"
        ? "error"
        : replaceNeedsThumbnail && replaceThumbnailState === "loading"
          ? "loading"
          : "ready";
  const replaceCandidate=replacePreview == null ? null
    : libraryAssets.find(asset => asset.id === replacePreview.candidateAssetId) || null;

  const startReplacePreview=(asset:FilmStudioLibraryAsset) => {
    if (!selectedClip || !selectedClipReplaceKind || selectedClipLocked) return;
    if (asset.kind !== selectedClipReplaceKind) return;
    setReplaceError("");
    if (asset.kind === "audio") {
      setReplaceThumbnailState("loaded");
    } else {
      // Same decoded-image reuse rule as the UNMATCHED preview.
      const expectedSrc="/api/asset_thumbnail?asset_id="+encodeURIComponent(asset.id)+
        "&project_id="+encodeURIComponent(projectId);
      const image=replaceThumbnailRef.current;
      if (image && image.getAttribute("src") === expectedSrc) {
        setReplaceThumbnailState(image.complete ? (image.naturalWidth > 0 ? "loaded" : "error") : "loading");
      } else {
        setReplaceThumbnailState("loading");
      }
    }
    setReplacePreview({
      projectId,
      targetClipId:selectedId,
      targetTag:selectedClip.tag,
      targetAt:selectedClip.at,
      targetDuration:selectedClip.duration,
      targetSrc:String(selectedClip.attrs["src"] || ""),
      targetLocked:selectedClipLocked,
      revision,
      candidateAssetId:asset.id,
      candidateKind:asset.kind,
      candidateLabel:asset.label,
    });
  };
  const confirmReplacePreview=async () => {
    if (!replacePreview) return;
    const snapshot=filmStore.getSnapshot();
    const current=buildClipInspectorModel(snapshot.film,snapshot.selectedId);
    const currentLocked=!!current && (
      current.trackLocked ||
      Object.prototype.hasOwnProperty.call(current.attrs,"data-clip-locked")
    );
    const mismatch=snapshot.projectId !== replacePreview.projectId ||
      snapshot.selectedId !== replacePreview.targetClipId ||
      snapshot.revision !== replacePreview.revision ||
      !current ||
      current.tag !== replacePreview.targetTag ||
      current.at !== replacePreview.targetAt ||
      current.duration !== replacePreview.targetDuration ||
      String(current.attrs["src"] || "") !== replacePreview.targetSrc ||
      currentLocked;
    if (mismatch) {
      setReplacePreview(null);
      setReplaceError("");
      return;
    }
    if (replacePreview.candidateKind !== "audio") {
      const image=replaceThumbnailRef.current;
      if (!image || !image.complete || image.naturalWidth <= 0) return;
    }
    const candidate=normalizeLibraryAssets(snapshot.libraryAssets)
      .find(asset => asset.id === replacePreview.candidateAssetId);
    if (!candidate || candidate.kind !== matchedReplaceAssetKind(replacePreview.targetTag)) {
      setReplacePreview(null);
      setReplaceError("");
      return;
    }
    const commit=window.filmStudioCommitPreparedClipOperations;
    if (typeof commit !== "function") {
      setReplaceError("当前 Studio 未提供编辑提交接口，无法替换片段媒体。");
      return;
    }
    setReplaceError("");
    try {
      const committed=await commit([{
        op:"replace_media",
        clip:replacePreview.targetClipId,
        asset_id:replacePreview.candidateAssetId,
        source_in:0,
      }] as unknown as FilmOperation[]);
      if (!committed) {
        setReplaceError("替换未提交：影片 revision 已变化或服务端拒绝了该素材，请查看状态提示后重试。");
        return;
      }
      setReplacePreview(null);
    } catch (error) {
      setReplaceError("替换片段媒体失败：" + String(error instanceof Error ? error.message : error));
    }
  };

  const replacePreviewPanel=replacePreview ? (
    <div
      id="fs-clip-replace-preview"
      className="fs-unmatched-replace-preview"
      data-replace-state={replacePreviewState}
      data-replace-base-revision={replacePreview.revision}
      data-replace-target-clip={replacePreview.targetClipId}
    >
      <div className="fs-unmatched-replace-preview-head">替换当前片段媒体预览</div>
      <div className="fs-unmatched-replace-preview-meta">
        <span>候选：{replacePreview.candidateLabel}</span>
        <span>类型：{replacePreview.candidateKind.toUpperCase()}</span>
        <span>素材时长：{replaceCandidate?.duration != null ? replaceCandidate.duration.toFixed(2)+"s" : "未知"}</span>
      </div>
      <div className="fs-unmatched-replace-preview-meta">
        <span>目标片段：{replacePreview.targetClipId}</span>
        <span>目标类型：{replacePreview.targetTag.toUpperCase()}</span>
        <span>目标时长：{replacePreview.targetDuration != null ? replacePreview.targetDuration.toFixed(2)+"s" : "未知"}</span>
      </div>
      {replacePreview.candidateKind !== "audio" ? <img
        ref={replaceThumbnailRef}
        data-replace-thumbnail
        className="fs-unmatched-replace-preview-thumb"
        alt=""
        src={assetThumbnailUrl(replacePreview.candidateAssetId, replacePreview.projectId)}
        onLoad={() => setReplaceThumbnailState("loaded")}
        onError={() => setReplaceThumbnailState("error")}
      /> : <div className="fs-unmatched-replace-preview-status">音频素材无需缩略图；替换前需确认素材真实时长足以覆盖目标片段。</div>}
      {replacePreviewState === "loading"
        ? <div className="fs-unmatched-replace-preview-status">缩略图生成中，确认暂不可用。</div>
        : replacePreviewState === "error"
          ? <div className="fs-unmatched-replace-preview-status fs-error">{replaceError || "缩略图加载失败，无法确认替换。"}</div>
          : replacePreviewState === "stale"
            ? <div className="fs-unmatched-replace-preview-status fs-error">目标片段或影片已变化，请重新打开预览。</div>
            : null}
      <div className="fs-unmatched-replace-preview-actions">
        <button
          type="button"
          className="fs-btn fs-primary"
          data-replace-confirm
          disabled={replacePreviewState !== "ready"}
          onClick={(event) => { event.stopPropagation(); void confirmReplacePreview(); }}
        >确认替换</button>
        <button
          type="button"
          className="fs-btn"
          data-replace-cancel
          onClick={(event) => { event.stopPropagation(); setReplacePreview(null); setReplaceError(""); }}
        >取消</button>
      </div>
    </div>
  ) : null;

  if (mode === "director") return null;
  if (mode === "library") {
    return <>
      <div className="fs-react-asset-items" data-react-asset-list="true">
        {!libraryAssets.length
          ? <div className="fs-empty">素材库没有可直接加入时间线的视频或图片。已上传的项目素材和全局素材会在此显示。</div>
          : libraryAssets.map((asset) => {
            const canPreview=selectedClipUnmatched && (asset.kind === "video" || asset.kind === "image");
            const canReplace=!!selectedClipReplaceKind && asset.kind === selectedClipReplaceKind;
            return (
              <div className="fs-asset-item" data-react-library-asset={asset.id} key={asset.id}>
                <span className="fs-asset-icon">{asset.kind.toUpperCase()}</span>
                <span className="fs-asset-name" title={asset.label}>
                  {asset.label}<span className="fs-asset-meta">{asset.meta}</span>
                </span>
                {canPreview ? <button
                  type="button"
                  className="fs-btn"
                  data-preview-asset={asset.id}
                  title="预览替换当前 UNMATCHED 镜头（不写入）"
                  onClick={(event) => {
                    event.stopPropagation();
                    startPreview(asset);
                  }}
                >预览</button> : null}
                {canReplace ? <button
                  type="button"
                  className="fs-btn"
                  data-replace-asset={asset.id}
                  disabled={selectedClipLocked}
                  title={selectedClipLocked
                    ? "片段或所在轨道已锁定，不能替换媒体"
                    : "预览替换当前片段的媒体（不写入）"}
                  onClick={(event) => {
                    event.stopPropagation();
                    startReplacePreview(asset);
                  }}
                >替换</button> : null}
                <button
                  type="button"
                  className="fs-btn fs-primary"
                  data-add-asset={asset.id}
                  title="在播放头位置新建轨道并添加"
                  onClick={(event) => {
                    event.stopPropagation();
                    void window.filmStudioAddAsset?.(asset.id);
                  }}
                >添加</button>
              </div>
            );
          })}
      </div>
      {previewPanel}
      {replacePreviewPanel}
    </>;
  }
  if (!model.clips.length) {
    return <div className="fs-react-asset-items" data-react-asset-list="true">
      <div className="fs-empty">此影片没有片段。可从素材库添加视频或图片。</div>
    </div>;
  }
  return <div className="fs-react-asset-items" data-react-asset-list="true">
    {model.clips.map((clip) => (
      <button
        type="button"
        key={clip.id}
        className={"fs-asset-item" + (clip.selected ? " fs-selected" : "")}
        data-clip={clip.id}
        data-react-asset-clip={clip.id}
        title={clip.title}
        onClick={() => window.filmStudioSelectClip?.(clip.id)}
      >
        <span className="fs-asset-icon">
          {clip.thumbnail
            ? <img className="fs-asset-thumb" src={clip.thumbnail} loading="lazy" alt="" onError={(event) => { event.currentTarget.style.display = "none"; }} />
            : clip.tag.toUpperCase()}
        </span>
        <span className="fs-asset-name">
          {clip.title}<span className="fs-asset-meta">{clip.meta}</span>
        </span>
      </button>
    ))}
  </div>;
};

const StudioScrubRow: React.FC = () => {
  const playhead=useFilmStoreField("playhead");
  const playing=useFilmStoreField("playing");
  const duration=useFilmStoreField("duration");
  return (
  <>
    <button className="fs-btn" type="button" data-film-action="frame-prev">上一帧</button>
    <button className="fs-btn" type="button" id="fs-play-toggle" data-film-action="play-toggle"
      aria-pressed={playing} title={playing ? "暂停预览" : "播放预览"}>{playing ? "暂停" : "播放"}</button>
    <input
      id="fs-playhead"
      type="range"
      min={0}
      max={Math.max(0.001,duration)}
      step={0.033333}
      value={Math.max(0,Math.min(duration,playhead))}
      onChange={(event) => window.filmStudioScrub?.(event.currentTarget.value)}
      onPointerUp={(event) => window.filmStudioSeek?.(event.currentTarget.value)}
      aria-label="播放头"
    />
    <button className="fs-btn" type="button" data-film-action="frame-next">下一帧</button>
    <button className="fs-btn" id="fs-element-inspect-toggle" type="button" data-film-action="canvas-inspect" aria-pressed="false" title="在节目监视器中点选 HTML 镜头里的文字或图层">选择画面元素</button>
    <span id="fs-playhead-value">{formatFilmTime(playhead)}</span>
  </>
  );
};

const StudioTimelineToolbar: React.FC = () => {
  const insertMode=useFilmStoreField("insertMode");
  const overwriteMode=useFilmStoreField("overwriteMode");
  const snapEnabled=useFilmStoreField("snapEnabled");
  const envelopeMode=useFilmStoreField("envelopeMode");
  const slideMode=useFilmStoreField("slideMode");
  const slipMode=useFilmStoreField("slipMode");
  return (
  <>
    <button className={"fs-btn" + (insertMode ? " fs-primary" : "")} type="button" data-film-action="insert-mode" aria-pressed={insertMode} title="开启后，素材插入所选轨道并推移后续片段及同步锁定轨道">插入编辑：{insertMode ? "开" : "关"}</button>
    <button className={"fs-btn" + (overwriteMode ? " fs-primary" : "")} type="button" data-film-action="overwrite-mode" aria-pressed={overwriteMode} title="覆盖编辑只替换所选轨道的重叠区间，不推移其他片段或音频轨道">覆盖编辑：{overwriteMode ? "开" : "关"}</button>
    <button className="fs-btn" type="button" data-film-action="toggle-snap" aria-pressed={snapEnabled} title="吸附到播放头、片头和其他片段边缘；吸附距离按屏幕像素计算">吸附：{snapEnabled ? "开" : "关"}</button>
    <button className="fs-btn" type="button" data-film-action="split" title="在播放头切分（S）">在播放头切分</button>
    <button className="fs-btn" type="button" data-film-action="copy-clips" title="复制选中片段（Ctrl/⌘+C）">复制</button>
    <button className="fs-btn" type="button" data-film-action="paste-clips" title="按原相对布局粘贴到播放头附近的可用区间（Ctrl/⌘+V）">粘贴</button>
    <button className="fs-btn" type="button" data-film-action="join-cut" title="合并同轨相邻、同源连续且属性一致的切分片段">愈合切口</button>
    <button className="fs-btn" type="button" data-film-action="remove" title="Lift：仅移除所选片段，保留时间线空隙；后续片段不移动。">删除并保留空隙</button>
    <button className="fs-btn" type="button" data-film-action="ripple-delete" title="波纹删除：删除时间段并收拢所有受影响轨道">波纹删除（收拢时间线）</button>
    <button className={"fs-btn" + (envelopeMode ? " fs-envelope-mode-active" : "")} type="button" data-film-action="envelope-mode" aria-pressed={envelopeMode} title="切换音量关键帧编辑模式；普通模式下可正常拖动片段">音量曲线：{envelopeMode ? "开" : "关"}</button>
    <button className={"fs-btn" + (slideMode ? " fs-slide-mode-active" : "")} type="button" data-film-action="slide-mode" aria-pressed={slideMode} title="切换滑移修剪模式；拖动中间视频/音频片段主体，外侧时间线边界保持不变">滑移修剪：{slideMode ? "开" : "关"}</button>
    <button className={"fs-btn" + (slipMode ? " fs-slip-mode-active" : "")} type="button" data-film-action="slip-mode" aria-pressed={slipMode} title="切换源区间滑移模式；只改变素材源范围，片段时间线位置与长度不变">源区间滑移：{slipMode ? "开" : "关"}</button>
    <button className="fs-btn" type="button" data-film-action="add-track">＋轨道</button>
    <button className="fs-btn" type="button" data-film-action="remove-empty-track">删空轨</button>
    <button className="fs-btn" type="button" data-film-action="zoom-out">−</button>
    <button className="fs-btn" type="button" data-film-action="zoom-in">＋</button>
    <button className="fs-btn fs-primary" type="button" data-film-action="apply-inspector">应用属性</button>
  </>
  );
};

const editableCssLength = (value: unknown): string => {
  const text=String(value||"").trim();
  return /^-?(?:\d+(?:\.\d+)?|\.\d+)(?:px|%|em|rem|vh|vw)?$/i.test(text) ? text : "";
};

const CanvasInspector: React.FC<{element: CanvasElementSelection}> = ({element}) => {
  const rect = element.localRect || element.rect || {};
  const styles = element.styles || {};
  const backgroundColor = String(styles.backgroundColor || "transparent");
  const currentTextAlign = ["left", "center", "right", "justify", "start", "end"].includes(String(styles.textAlign || "left"))
    ? String(styles.textAlign || "left") : "left";
  return (
    <section className="fs-inspector-element focus-within:ring-2 focus-within:ring-teal-400" data-react-canvas-inspector="true">
      <h4>画布元素 · {element.tag} · {element.selector}</h4>
      <label className="fs-inspector-field">
        文本
        <textarea
          id="fs-element-text"
          rows={2}
          disabled={!element.textEditable}
          title={!element.textEditable ? "该元素包含子元素，为避免破坏内部结构，暂不允许整体替换文本" : undefined}
          defaultValue={element.text || ""}
        />
      </label>
      <label className="fs-inspector-field">
        左坐标
        <input id="fs-element-left" type="number" step={1} defaultValue={asNumber(rect.x, 0).toFixed(1)} />
      </label>
      <label className="fs-inspector-field">
        上坐标
        <input id="fs-element-top" type="number" step={1} defaultValue={asNumber(rect.y, 0).toFixed(1)} />
      </label>
      <label className="fs-inspector-field">
        宽度
        <input id="fs-element-width" type="number" min={1} max={10000} step={1} defaultValue={asNumber(rect.width, 1).toFixed(1)} />
      </label>
      <label className="fs-inspector-field">
        高度
        <input id="fs-element-height" type="number" min={1} max={10000} step={1} defaultValue={asNumber(rect.height, 1).toFixed(1)} />
      </label>
      <label className="fs-inspector-field">
        文字颜色
        <input id="fs-element-color" type="color" defaultValue={toHexColor(styles.color || "#ffffff")} />
      </label>
      <div className="fs-inspector-field">
        <span>背景填色</span>
        <div className="flex items-center gap-2">
          <label className="inline-flex items-center gap-1">
            <input id="fs-element-background-enabled" type="checkbox" defaultChecked={!isTransparentBackground(backgroundColor)} />
            启用
          </label>
          <input id="fs-element-background-color" type="color" aria-label="背景颜色" defaultValue={toHexColor(backgroundColor)} />
        </div>
      </div>
      <label className="fs-inspector-field">
        不透明度（0–1）
        <input id="fs-element-opacity" type="number" min={0} max={1} step={0.05} defaultValue={asNumber(styles.opacity, 1)} />
      </label>
      <label className="fs-inspector-field">
        字重
        <select id="fs-element-font-weight" defaultValue={String(normalizedFontWeight(styles.fontWeight))}>
          {[100, 200, 300, 400, 500, 600, 700, 800, 900].map((weight) => (
            <option key={weight} value={weight}>{weight}{weight === 400 ? "（常规）" : weight === 700 ? "（粗体）" : ""}</option>
          ))}
        </select>
      </label>
      <label className="fs-inspector-field">
        文字对齐
        <select id="fs-element-text-align" defaultValue={currentTextAlign}>
          {["left", "center", "right", "justify", "start", "end"].map((align) => (
            <option key={align} value={align}>{({left:"左对齐",center:"居中",right:"右对齐",justify:"两端对齐",start:"起始对齐",end:"末端对齐"} as Record<string,string>)[align]}</option>
          ))}
        </select>
      </label>
      <label className="fs-inspector-field">
        行高（CSS 长度）
        <input id="fs-element-line-height" type="text" maxLength={120} inputMode="decimal"
          placeholder={"留空不修改；当前值："+String(styles.lineHeight||"未提供")}
          defaultValue={editableCssLength(styles.lineHeight)} />
      </label>
      <label className="fs-inspector-field">
        字间距（CSS 长度）
        <input id="fs-element-letter-spacing" type="text" maxLength={120} inputMode="decimal"
          placeholder={"留空不修改；当前值："+String(styles.letterSpacing||"未提供")}
          defaultValue={editableCssLength(styles.letterSpacing)} />
      </label>
      <label className="fs-inspector-field">
        字号（px）
        <input id="fs-element-font-size" type="number" min={1} max={1000} step={1} defaultValue={asNumber(parseFloat(styles.fontSize), 24)} />
      </label>
      <label className="fs-inspector-field">
        旋转（度）
        <input id="fs-element-rotate" type="number" min={-3600} max={3600} step={1} defaultValue={rotateDegrees(styles)} />
      </label>
      <button
        type="button"
        className="fs-btn fs-primary transition-colors duration-150 hover:brightness-110 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-teal-400"
        id="fs-apply-element"
        onClick={() => { void window.filmStudioSaveSelectedElement?.(); }}
      >
        应用画布修改
      </button>
    </section>
  );
};

let studioRoot: Root | null = null;
let studioRootMount: HTMLElement | null = null;

const studioPortal = (targetId: string, child: React.ReactNode): React.ReactPortal | null => {
  const target = document.getElementById(targetId);
  return target ? createPortal(child, target, targetId) : null;
};

/**
 * A single React root owns every React-rendered Studio surface.
 * Portals preserve the existing layout slots while preventing independent roots
 * from racing over the same editor state or remounting shared surfaces.
 */
const FilmStoreDiagnostics: React.FC = () => {
  const filmSnapshot=useSyncExternalStore(filmStore.subscribe,filmStore.getSnapshot,filmStore.getSnapshot);
  return (
      <div id="fs-react-film-store-state" hidden aria-hidden="true"
        data-film-project-id={filmSnapshot.projectId}
        data-film-revision={filmSnapshot.revision}
        data-selected-clip={filmSnapshot.selectedId}
        data-selected-clips={filmSnapshot.selectedIds.join(",")}
        data-asset-mode={filmSnapshot.assetMode}
        data-pending-revision={filmSnapshot.pendingExternalRevision}
        data-insert-mode={filmSnapshot.insertMode ? "true" : "false"}
        data-overwrite-mode={filmSnapshot.overwriteMode ? "true" : "false"}
        data-snap-enabled={filmSnapshot.snapEnabled ? "true" : "false"}
        data-envelope-mode={filmSnapshot.envelopeMode ? "true" : "false"}
        data-slide-mode={filmSnapshot.slideMode ? "true" : "false"}
        data-slip-mode={filmSnapshot.slipMode ? "true" : "false"}
        data-canvas-element-inspect={filmSnapshot.canvasElementInspectMode ? "true" : "false"}
        data-busy={filmSnapshot.busy ? "true" : "false"}
        data-broken={filmSnapshot.broken ? "true" : "false"}
        data-pending-transaction-kind={filmSnapshot.pendingTransaction?.kind || ""}
        data-pending-transaction-base={filmSnapshot.pendingTransaction?.baseRevision || ""}
        data-pending-transaction-operation-count={String(filmSnapshot.pendingTransaction?.operationCount || 0)}
      />
  );
};

const StudioClipInspectorPanel: React.FC = () => {
  const timelineFilm = useFilmStoreField("film");
  const timelineRevision = useFilmStoreField("revision");
  const clipInspectorEmptyMessage = useFilmStoreField("clipInspectorEmptyMessage");
  const clipInspectorSelectedId = useFilmStoreField("selectedId");
  const projectId = useFilmStoreField("projectId") as string;
  const clip = useMemo(
    () => buildClipInspectorModel(timelineFilm,clipInspectorSelectedId),
    [timelineFilm,timelineRevision,clipInspectorSelectedId],
  );
  const clipKey = clip
    ? clip.id + ":" + JSON.stringify(clip.attrs || {})
    : "empty:" + (clipInspectorEmptyMessage || "");
  return <ClipInspector key={clipKey} clip={clip} projectId={projectId || ""} emptyMessage={clipInspectorEmptyMessage ?? undefined} />;
};

const StudioReactOwner: React.FC = () => {
  const assetsModel = useFilmStoreField("assetsModel") as FilmStudioAssetsModel | null;
  const assetMode = useFilmStoreField("assetMode");
  const aiModel = useFilmStoreField("aiDirectorModel") as FilmStudioAiDirectorModel | null;
  const toolbarVisible = useFilmStoreField("toolbarVisible");
  const timelineToolbarVisible = useFilmStoreField("timelineToolbarVisible");
  const scrubVisible = useFilmStoreField("scrubVisible");
  const clipInspectorVisible = useFilmStoreField("clipInspectorVisible");
  const canvasInspectorVisible = useFilmStoreField("canvasInspectorVisible");
  const timelineVisible = useFilmStoreField("timelineVisible");
  const timelineFilm = useFilmStoreField("film");
  const timelineProjectId = useFilmStoreField("projectId");
  const timelineRevision = useFilmStoreField("revision");
  const workbenchPlugins = useWorkbenchPlugins(timelineProjectId);
  const workbenchGates = deriveWorkbenchGates(workbenchPlugins.state);
  const timelineDuration = useFilmStoreField("duration");
  const timelinePixelsPerSecond = useFilmStoreField("pixelsPerSecond");
  const timelineSelectedIdsVersion = useFilmStoreField("selectedIdsVersion");
  const timelineSurface = useMemo(
    () => timelineVisible
      ? buildTimelineSurfaceModel(
          timelineFilm,
          timelineProjectId,
          timelineDuration,
          timelinePixelsPerSecond,
          filmStore.getSnapshot().selectedIds,
        )
      : null,
    [timelineVisible,timelineFilm,timelineProjectId,timelineRevision,timelineDuration,timelinePixelsPerSecond,timelineSelectedIdsVersion],
  );
  const timelineContextMenu = useFilmStoreField("timelineContextMenu");
  const canvasElement = useFilmStoreField("canvasElementSelection");
  const element = canvasElement;
  return (
    <WorkbenchGatesProvider value={workbenchGates}>
      <FilmStoreDiagnostics />
      {assetsModel ? studioPortal("fs-assets-list", <StudioAssets model={assetsModel} mode={assetMode} />) : null}
      {timelineSurface ? studioPortal("fs-timeline", <TimelineSurface model={timelineSurface} />) : null}
      {toolbarVisible ? studioPortal("fs-react-toolbar", <StudioToolbar />) : null}
      {timelineToolbarVisible ? studioPortal("fs-react-timeline-toolbar", <StudioTimelineToolbar />) : null}
      {scrubVisible ? studioPortal("fs-react-scrub-row", <StudioScrubRow />) : null}
      {aiModel ? studioPortal("fs-react-ai-director", <StudioAiDirector key="ai-director" model={aiModel} />) : null}
      {clipInspectorVisible ? studioPortal("fs-inspector", <StudioClipInspectorPanel />) : null}
      {canvasInspectorVisible ? studioPortal(
        "fs-react-canvas-inspector",
        element ? <CanvasInspector key={element.clipId + "::" + element.selector} element={element} /> : null
      ) : null}
      {studioPortal("fs-side-inspector", <WorkbenchGate workbench="color" label="Scopes"><FilmScopesPanel /></WorkbenchGate>)}
      {timelineProjectId ? studioPortal(
        "fs-react-history-panel",
        <WorkbenchGate workbench="history" label="项目历史 History">
          <HistoryStudioPanel key={timelineProjectId} projectId={timelineProjectId} revision={timelineRevision} />
        </WorkbenchGate>
      ) : null}
      {studioPortal(
        "fs-react-workbench-host",
        <WorkbenchHost
          state={workbenchPlugins.state}
          busyPluginId={workbenchPlugins.busyPluginId}
          onToggle={workbenchPlugins.toggle}
          onRetry={workbenchPlugins.refresh}
        />
      )}
      {timelineContextMenu ? <StudioTimelineContextMenu model={timelineContextMenu} /> : null}
    </WorkbenchGatesProvider>
  );
};

function renderStudioReactOwner(): void {
  const mount = document.getElementById("fs-react-root");
  if (!mount) return;
  if (!studioRoot || studioRootMount !== mount) {
    studioRoot = createRoot(mount);
    studioRootMount = mount;
  }
  flushSync(() => {
    studioRoot?.render(<StudioReactOwner />);
  });
}

window.filmStudioTimelineMath = filmTimelineMath;
window.filmStudioTimelineController = filmTimelineGestureController;

window.filmStudioReactAssets = {
  render(model) {
    filmStore.setField("assetsModel", model);
    renderStudioReactOwner();
  },
  clear() {
    // Mirror timeline clearSurface: unmount the assets portal synchronously so the
    // legacy migration/broken path may safely replace #fs-assets-list children.
    flushSync(() => {
      filmStore.setField("assetsModel", null);
    });
  },
};

window.filmStudioReactTimeline = {
  beginClipGesture(event, context) {
    const initial = filmStore.getSnapshot();
    const blocked = initial.busy || initial.broken || initial.pendingTransaction !== null ||
      !!initial.pendingExternalRevision || !!initial.timelineGestureContext ||
      !!initial.timelineEnvelopeGesture;
    if (!event || event.button !== 0 || !context?.clipId || context.targetIsButton) return false;
    clearReactClipClickSuppression();
    if (blocked || !initial.film || timelineRecord(initial.film).exists !== true) {
      event.preventDefault();
      window.filmStudioShowTimelineStatus?.(
        "当前影片状态不允许开始新的片段手势；请先完成保存或载入外部 revision。","error"
      );
      return false;
    }
    const prepare = window.filmStudioPrepareClipGestureStart;
    if (typeof prepare !== "function") {
      event.preventDefault();
      window.filmStudioShowTimelineStatus?.(
        "片段手势准备接口不可用；本次操作已拒绝，没有回退到旧版 DOM 手势。","error"
      );
      return false;
    }
    let prepared:{mode:FilmTimelineGestureStartMode}|null;
    try {
      prepared = prepare(event,context);
    } catch (error) {
      event.preventDefault();
      window.filmStudioShowTimelineStatus?.(
        "准备片段手势失败："+String(error instanceof Error ? error.message : error),"error"
      );
      return false;
    }
    const mode = prepared?.mode;
    if (!mode || (mode !== "move" && mode !== "trim-start" && mode !== "trim-end" &&
        mode !== "roll" && mode !== "slide" && mode !== "slip")) {
      event.preventDefault();
      return false;
    }
    const state = filmStore.getSnapshot();
    const film = timelineRecord(state.film);
    const scroll = document.getElementById("fs-timeline-scroll");
    if (state.busy || state.broken || state.pendingTransaction !== null ||
        state.pendingExternalRevision || state.timelineGestureContext || state.timelineEnvelopeGesture ||
        film.exists !== true || !Array.isArray(film.tracks) || !scroll) {
      event.preventDefault();
      return false;
    }
    const startScrollLeft = Number(scroll.scrollLeft);
    const result = filmTimelineGestureController.createGestureStart({
      tracks:film.tracks,
      clipId:String(context.clipId),
      mode,
      trimEdge:context.trimEdge,
      selectedIds:state.selectedIds,
      pointerId:event.pointerId,
      startX:event.clientX,
      startY:event.clientY,
      startScrollLeft,
    });
    if (!result || result.ok !== true) {
      const failure = result && result.error;
      if (failure?.code === "MOVE_MEMBER_BLOCKED") {
        const blockedLabel = failure.reason === "已锁定" ? "锁定" : "不存在的";
        window.filmStudioShowTimelineStatus?.(
          "多选移动包含"+blockedLabel+failure.kind+" "+failure.id+"，整组移动已取消。","error"
        );
      } else if (failure?.code === "ROLL_CUT_REQUIRED") {
        window.filmStudioShowTimelineStatus?.("Ctrl 拖动切口只支持同轨相邻片段共用的切口。","error");
      } else if (failure?.code === "SLIDE_NEIGHBORS_REQUIRED") {
        window.filmStudioShowTimelineStatus?.("Alt+Shift 滑移式修剪要求所选片段左右都有时间上连续的邻接片段。","error");
      }
      event.preventDefault();
      return false;
    }
    const gestureContext = result.context as unknown as NonNullable<FilmStudioStoreSnapshot["timelineGestureContext"]>;
    flushSync(() => {
      filmStore.setField("timelineGestureContext",gestureContext);
      filmStore.setField("timelineActiveDragIds",result.memberIds);
    });
    event.preventDefault();
    return true;
  },
  previewClipGesture(event) {
    resolveReactClipGesturePreview(event);
  },
  prepareClipGestureCommit(event) {
    const state = filmStore.getSnapshot();
    const gesture = state.timelineGestureContext;
    if (!gesture || gesture.pointerId !== event.pointerId) return undefined;
    const scroll = document.getElementById("fs-timeline-scroll");
    if (!scroll) return undefined;
    const scrollDelta = scroll.scrollLeft-gesture.startScrollLeft;
    const pointerDelta = event.clientX-gesture.startX;
    // A native pointerup also follows a plain click. That is a valid no-op edit,
    // not a missing bridge contract; let the subsequent click-to-seek handler run.
    if (!gesture.active &&
        Math.hypot(pointerDelta+scrollDelta,event.clientY-gesture.startY) < 5) return [];
    return resolveReactClipGesturePreview(event,true);
  },
  endClipGesture(event) {
    const state = filmStore.getSnapshot();
    const gesture = state.timelineGestureContext;
    if (!gesture || gesture.pointerId !== event.pointerId) return;

    const bridge = window.filmStudioReactTimeline;
    const controller = window.filmStudioTimelineController;
    const requiredControllerMethods = [
      "resolveGestureStartMode","createGestureStart","resolveMoveGesture",
      "resolveTrimGesture","resolveRollGesture","resolveSlideGesture",
      "resolveSlipGesture","validateMoveTarget","buildMovePreview",
      "buildMoveOperations",
    ] as const;
    const controllerReady = !!controller && requiredControllerMethods.every(
      method => typeof controller[method] === "function"
    );
    const cancel = (reason:string):void => {
      cancelReactClipGesture(event,reason);
    };
    if (!bridge || typeof bridge.prepareClipGestureCommit !== "function" || !controllerReady) {
      cancel("missing commit runtime bridge/controller contract");
      return;
    }

    let prepared:FilmOperation[]|undefined;
    try {
      prepared = bridge.prepareClipGestureCommit(event);
    } catch (error) {
      cancel("prepareClipGestureCommit threw: "+String(error instanceof Error ? error.stack || error.message : error));
      return;
    }
    if (!Array.isArray(prepared)) {
      cancel("prepareClipGestureCommit returned "+(prepared === null ? "null" : typeof prepared));
      return;
    }

    const finalState = filmStore.getSnapshot();
    const finalGesture = finalState.timelineGestureContext;
    if (!finalGesture || finalGesture.pointerId !== event.pointerId) return;
    const commit = window.filmStudioCommitPreparedClipOperations;
    if (prepared.length && typeof commit !== "function") {
      cancel("missing exact-revision commit adapter");
      return;
    }

    // React owns the entire gesture lifecycle. Clear all transient FilmStore fields
    // before any revision-bound write; React derives its classes and geometry from them.
    if (finalGesture.active) suppressReactClipClick();
    flushSync(() => {
      filmStore.setField("timelineGesturePreview",null);
      filmStore.setField("timelineSnapGuide",null);
      filmStore.setField("timelineDropTarget",null);
      filmStore.setField("timelineActiveDragIds",null);
      filmStore.setField("timelineGestureContext",null);
    });

    if (finalState.pendingExternalRevision) {
      window.filmStudioShowTimelineStatus?.(
        "影片 revision 在拖动期间变化；本次旧画面拖动未提交，先载入外部版本。","error"
      );
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    if (!finalGesture.active) {
      if (finalGesture.mode === "slide" || finalGesture.mode === "slip") {
        const film = timelineRecord(finalState.film);
        const tracks = Array.isArray(film.tracks) ? film.tracks : [];
        let clickedAt:number|null = null;
        for (const rawTrack of tracks) {
          const track = timelineRecord(rawTrack);
          const clips = Array.isArray(track.clips) ? track.clips : [];
          for (const rawClip of clips) {
            const clip = timelineRecord(rawClip);
            if (String(clip.id || "") !== finalGesture.id) continue;
            const at = Number(clip.at);
            if (Number.isFinite(at)) clickedAt = at;
            break;
          }
          if (clickedAt !== null) break;
        }
        if (clickedAt !== null) window.filmStudioSeek?.(clickedAt);
      }
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    if (finalGesture.invalidTargetMessage) {
      window.filmStudioShowTimelineStatus?.(finalGesture.invalidTargetMessage,"error");
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    if (!prepared.length) {
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    try {
      return Promise.resolve(commit!(prepared)).then(
        () => undefined,
        error => {
          window.filmStudioShowTimelineStatus?.(
            "保存片段操作失败："+String(error instanceof Error ? error.message : error),"error"
          );
          window.filmStudioFlushPendingExternalRevision?.();
        }
      );
    } catch (error) {
      window.filmStudioShowTimelineStatus?.(
        "保存片段操作失败："+String(error instanceof Error ? error.message : error),"error"
      );
      window.filmStudioFlushPendingExternalRevision?.();
    }
  },
  zoom(direction,anchorClientX) {
    const scroll = document.getElementById("fs-timeline-scroll");
    const rect = scroll?.getBoundingClientRect() ?? null;
    const snapshot = filmStore.getSnapshot();
    const localX = rect
      ? (Number.isFinite(anchorClientX) ? Number(anchorClientX)-rect.left : rect.width/2)
      : 0;
    const anchorTime = scroll && rect
      ? Math.max(0,filmTimelineMath.zoomAnchorTime(
          scroll.scrollLeft,localX,snapshot.pixelsPerSecond,132
        ))
      : snapshot.playhead;
    const nextScale = filmTimelineMath.zoomScale(snapshot.pixelsPerSecond,direction,12,120);
    flushSync(() => {
      filmStore.setField("pixelsPerSecond",nextScale);
    });
    if (scroll && rect) {
      scroll.scrollLeft = filmTimelineMath.zoomScrollLeft(
        anchorTime,localX,filmStore.getField("pixelsPerSecond"),132
      );
    }
  },
  renderSurface() {
    const mount = document.getElementById("fs-react-root");
    if (mount && (!studioRoot || studioRootMount !== mount)) {
      filmStore.setField("timelineVisible", true);
      renderStudioReactOwner();
      return;
    }
    flushSync(() => {
      filmStore.setField("timelineVisible", true);
    });
  },
  setGesturePreview(preview) {
    filmStore.setField("timelineGesturePreview", preview);
  },
  setSnapGuide(guide) {
    filmStore.setField("timelineSnapGuide", guide);
  },
  setTrackDropTarget(target) {
    filmStore.setField("timelineDropTarget", target);
  },
  setActiveDragIds(ids) {
    filmStore.setField("timelineActiveDragIds", ids);
  },
  setEnvelopePreview(preview) {
    filmStore.setField("timelineEnvelopePreview", preview);
  },
  beginEnvelopeGesture(event, context) {
    const state = filmStore.getSnapshot();
    const rect = context?.rect;
    const clipId = String(context?.clipId || "");
    const duration = Number(context?.duration);
    const points = Array.isArray(context?.points) ? context.points : [];
    if (!event || !clipId || (event.button !== 0 && event.button !== 2) ||
        !Number.isFinite(duration) || duration <= 0.02 ||
        !rect || ![rect.left,rect.top,rect.width,rect.height].every(Number.isFinite) ||
        rect.width <= 0 || rect.height <= 0 || points.length < 2 ||
        state.busy || state.broken || state.pendingTransaction !== null ||
        state.pendingExternalRevision || state.timelineGestureContext ||
        state.timelineEnvelopeGesture || !state.film || (state.film as Record<string,unknown>).exists !== true) {
      return false;
    }
    if (window.filmStudioCanBeginEnvelopeGesture?.() === false) return false;
    const resolution = filmTimelineMath.resolveEnvelopePointerDown(
      points,duration,rect.width,rect.height,
      event.clientX-rect.left,event.clientY-rect.top,event.button,event.shiftKey,
    );
    if (resolution.kind === "none") return false;
    if (resolution.kind === "minimum-points") {
      window.filmStudioShowTimelineStatus?.("至少需要两个音量关键帧。","error");
      return false;
    }
    if (resolution.kind === "remove") {
      const commit = window.filmStudioCommitEnvelopePoints;
      if (!commit) {
        window.filmStudioShowTimelineStatus?.("音量曲线提交接口不可用；本次删除未写入。","error");
        return false;
      }
      void commit(clipId,resolution.points).catch(error => {
        window.filmStudioShowTimelineStatus?.("删除音量关键帧失败："+String(error instanceof Error ? error.message : error),"error");
      });
      return false;
    }
    const gesture = {
      clipId,pointerId:event.pointerId,rect:{...rect},
      points:resolution.points,index:resolution.index,duration,
      active:resolution.added,changed:resolution.added,
    };
    filmStore.setField("timelineEnvelopeGesture",gesture);
    filmStore.setField("timelineEnvelopePreview",{clipId,points:resolution.points});
    return true;
  },
  moveEnvelopeGesture(event, rect) {
    const gesture = filmStore.getField("timelineEnvelopeGesture");
    if (!gesture || gesture.pointerId !== event.pointerId) return;
    const state = filmStore.getSnapshot();
    if (state.pendingExternalRevision || !rect ||
        ![rect.left,rect.top,rect.width,rect.height].every(Number.isFinite) ||
        rect.width <= 0 || rect.height <= 0) return;
    const points = filmTimelineMath.moveEnvelopeKeyframe(
      gesture.points,gesture.index,gesture.duration,rect.width,rect.height,
      event.clientX-rect.left,event.clientY-rect.top,
    );
    if (!points) return;
    filmStore.setField("timelineEnvelopeGesture",{
      ...gesture,rect:{...rect},points,active:true,changed:true,
    });
    filmStore.setField("timelineEnvelopePreview",{clipId:gesture.clipId,points});
  },
  async endEnvelopeGesture(event) {
    const gesture = filmStore.getField("timelineEnvelopeGesture");
    if (!gesture || gesture.pointerId !== event.pointerId) return;
    filmStore.setField("timelineEnvelopeGesture",null);
    filmStore.setField("timelineEnvelopePreview",null);
    const state = filmStore.getSnapshot();
    if (state.pendingExternalRevision) {
      window.filmStudioShowTimelineStatus?.("影片 revision 在音量曲线拖动期间变化；本次拖动未提交，正在载入外部版本。","error");
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    if (!gesture.changed) {
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    const points = filmTimelineMath.normalizeEnvelopePoints(gesture.points);
    if (points.length < 2) {
      window.filmStudioShowTimelineStatus?.("音量曲线至少需要两个关键帧；本次修改未提交。","error");
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    const commit = window.filmStudioCommitEnvelopePoints;
    if (!commit) {
      window.filmStudioShowTimelineStatus?.("音量曲线提交接口不可用；本次修改未写入。","error");
      window.filmStudioFlushPendingExternalRevision?.();
      return;
    }
    try {
      await commit(gesture.clipId,points);
    } catch (error) {
      window.filmStudioShowTimelineStatus?.("保存音量曲线失败："+String(error instanceof Error ? error.message : error),"error");
    } finally {
      window.filmStudioFlushPendingExternalRevision?.();
    }
  },
  cancelEnvelopeGesture(event) {
    const gesture = filmStore.getField("timelineEnvelopeGesture");
    if (!gesture || gesture.pointerId !== event.pointerId) return;
    filmStore.setField("timelineEnvelopeGesture",null);
    filmStore.setField("timelineEnvelopePreview",null);
    window.filmStudioFlushPendingExternalRevision?.();
  },
  cancelClipGesture(event) {
    cancelReactClipGesture(event);
  },
  clearSurface() {
    // The legacy project-switch path may immediately replace #fs-timeline children
    // after this bridge returns. Flush the portal unmount first so React never tries
    // to remove DOM nodes that the imperative fallback has already removed.
    flushSync(() => {
      filmStore.setField("timelineGesturePreview", null);
      filmStore.setField("timelineSnapGuide", null);
      filmStore.setField("timelineDropTarget", null);
      filmStore.setField("timelineActiveDragIds", null);
      filmStore.setField("timelineGestureContext", null);
      filmStore.setField("timelineEnvelopeGesture", null);
      filmStore.setField("timelineEnvelopePreview", null);
      filmStore.setField("timelineContextMenu", null);
      filmStore.setField("timelineSkipNextClipClick", false);
      filmStore.setField("timelineVisible", false);
    });
  },
  hasSurface() {
    return filmStore.getField("timelineVisible") === true;
  },
  openContextMenu(model) {
    filmStore.setField("timelineContextMenu", model);
  },
  closeContextMenu() {
    if (filmStore.getField("timelineContextMenu") !== null) filmStore.setField("timelineContextMenu", null);
  },
  isContextMenuOpen() {
    return filmStore.getField("timelineContextMenu") !== null;
  },
};

window.filmStudioReactToolbar = {
  render() {
    filmStore.setField("toolbarVisible", true);
    renderStudioReactOwner();
  },
  renderTimeline() {
    filmStore.setField("timelineToolbarVisible", true);
    renderStudioReactOwner();
  },
  renderScrub() {
    filmStore.setField("scrubVisible", true);
    renderStudioReactOwner();
  },
};

window.filmStudioReactAi = {
  render(model) {
    filmStore.setField("aiDirectorModel", model);
    renderStudioReactOwner();
  },
};

window.filmStudioReactInspector = {
  saveSelected() {
    const element=filmStore.getField("canvasElementSelection");
    if(!element){window.filmStudioShowInspectorError?.("请先在预览画布中选中一个 HTML 元素。");return;}
    const form=readCanvasElementForm();
    if(!form){window.filmStudioShowInspectorError?.("画布检查器尚未挂载完成，请重新选择元素。");return;}
    const result=buildCanvasElementOperation(element,form);
    if(!result.ok){window.filmStudioShowInspectorError?.(result.message);return;}
    if(!result.changed)return;
    if(!window.filmStudioCommitCanvasElement){
      window.filmStudioShowInspectorError?.("画布编辑提交桥尚未就绪；本次没有写入 film.html。");return;
    }
    return window.filmStudioCommitCanvasElement(result.operation, {allowInspectorDraft:true});
  },
  renderClip(emptyMessage) {
    filmStore.setField("clipInspectorVisible", true);
    filmStore.setField("clipInspectorEmptyMessage", emptyMessage ?? null);
    renderStudioReactOwner();
  },
  render(element) {
    filmStore.setField("canvasElementSelection", element);
    filmStore.setField("canvasInspectorVisible", true);
    renderStudioReactOwner();
    if (element) this.sync(element);
  },
  sync(element) {
    const rect = element.localRect || element.rect || {};
    const styles = element.styles || {};
    const values: Array<[string, string]> = [
      ["fs-element-text", element.text || ""],
      ["fs-element-left", asNumber(rect.x, 0).toFixed(1)],
      ["fs-element-top", asNumber(rect.y, 0).toFixed(1)],
      ["fs-element-width", asNumber(rect.width, 1).toFixed(1)],
      ["fs-element-height", asNumber(rect.height, 1).toFixed(1)],
      ["fs-element-color", toHexColor(styles.color || "#ffffff")],
      ["fs-element-background-color", toHexColor(styles.backgroundColor || "#ffffff")],
      ["fs-element-opacity", String(asNumber(styles.opacity, 1))],
      ["fs-element-font-weight", String(normalizedFontWeight(styles.fontWeight))],
      ["fs-element-text-align", ["left", "center", "right", "justify", "start", "end"].includes(String(styles.textAlign || "left")) ? String(styles.textAlign || "left") : "left"],
      ["fs-element-font-size", String(asNumber(parseFloat(styles.fontSize), 24))],
      ["fs-element-rotate", String(rotateDegrees(styles))],
    ];
    for (const [id, value] of values) {
      const input = document.getElementById(id) as HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement | null;
      if (input && !(id === "fs-element-text" && input.disabled)) input.value = value;
    }
    const backgroundToggle = document.getElementById("fs-element-background-enabled") as HTMLInputElement | null;
    if (backgroundToggle) backgroundToggle.checked = !isTransparentBackground(String(styles.backgroundColor || "transparent"));
  },
};
