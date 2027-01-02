/* FilmCraft-inspired Source Monitor. Uses the existing project asset catalog,
   shared playhead and versioned editor command path; never writes CompositionIR directly. */
window.SOURCE_MONITOR = window.SOURCE_MONITOR || {assets: [], assetId: "", asset: null, busy: false};

function _smEscape(value) {
  return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}
function _smNode(id) { return document.getElementById(id); }
function _smStatus(message, isError) {
  const node = _smNode("ed-source-status");
  if (node) {
    node.textContent = String(message || "");
    node.style.color = isError ? "var(--danger)" : "";
  }
  if (isError && typeof editorToast === "function") editorToast(String(message || "源监视器操作失败"), true);
}
function _smFrameRate() {
  const comp = window.ED && window.ED.comp;
  const projectFps = Number(comp && comp.project && comp.project.fps);
  const legacyFps = Number(comp && comp.fps);
  if (Number.isFinite(projectFps) && projectFps > 0) return projectFps;
  if (Number.isFinite(legacyFps) && legacyFps > 0) return legacyFps;
  return 30;
}
function _smFrameTime(seconds) {
  const fps = _smFrameRate();
  return Math.round(Number(seconds) * fps) / fps;
}
function _smNumber(id) {
  const node = _smNode(id);
  const value = node ? Number(node.value) : NaN;
  return Number.isFinite(value) ? value : NaN;
}
function _smCurrentVideo() { return _smNode("ed-source-video"); }
function _smSourceUrl(asset) {
  if (!asset) return "";
  const localUrl = String(asset.file_url || "");
  if (localUrl.startsWith("/file?path=") || localUrl.startsWith("/api/asset_preview?")) return localUrl;
  const path = asset.file || asset.asset_file || "";
  return path ? "/file?path=" + encodeURIComponent(path) : "";
}
function _smAssetId(asset) { return String((asset && (asset.asset_id || asset.id)) || ""); }

function editorSourceMonitorRefreshTracks() {
  const select = _smNode("ed-source-target-track");
  if (!select) return;
  const comp = window.ED && ED.comp;
  const tracks = comp && Array.isArray(comp.visual_tracks) ? comp.visual_tracks.slice() : [];
  const previous = select.value;
  if (!comp || !ED.pid || !tracks.length) {
    select.innerHTML = '<option value="">先打开含画面轨道的项目</option>';
    select.disabled = true;
    const add = _smNode("ed-source-add");
    if (add) add.disabled = true;
    return;
  }
  tracks.sort((a, b) => (Number(a.order) || 0) - (Number(b.order) || 0));
  select.innerHTML = tracks.map(track => {
    const locked = Boolean(track.locked);
    const label = (track.name || track.id) + (locked ? " · 已锁定" : "");
    return '<option value="' + _smEscape(track.id) + '"' + (locked ? " disabled" : "") + '>' +
      _smEscape(label) + '</option>';
  }).join("");
  const usable = tracks.filter(track => !track.locked);
  const selected = usable.find(track => String(track.id) === previous) || usable[0];
  select.value = selected ? String(selected.id) : "";
  select.disabled = usable.length === 0;
  const add = _smNode("ed-source-add");
  if (add) add.disabled = !selected || !window.SOURCE_MONITOR.asset;
}
function editorSourceMonitorRefresh() {
  const state = window.SOURCE_MONITOR;
  const select = _smNode("ed-source-asset");
  const meta = _smNode("ed-source-meta");
  if (!select) return Promise.resolve({ok:false});
  if (state.busy) return Promise.resolve({ok:false, busy:true});
  state.busy = true;
  select.disabled = true;
  if (meta) meta.textContent = "正在刷新素材…";
  const request = (typeof apiGet === "function")
    ? apiGet("/api/assets_library")
    : Promise.reject(new Error("素材库 API 未加载"));
  return Promise.resolve(request).then(data => {
    if (!Array.isArray(data)) throw new Error((data && data.error) || "素材库响应格式错误");
    const assets = data.filter(item => item && ["video", "image"].includes(String(item.type || "").toLowerCase()))
      .map(item => Object.assign({}, item, {asset_id: _smAssetId(item)}))
      .filter(item => item.asset_id && _smSourceUrl(item));
    const previous = select.value || state.assetId;
    state.assets = assets;
    select.innerHTML = '<option value="">选择视频或图片素材…</option>' + assets.map(asset => {
      const label = (asset.name || asset.filename || asset.asset_id) + " · " + asset.type;
      return '<option value="' + _smEscape(asset.asset_id) + '">' + _smEscape(label) + '</option>';
    }).join("");
    const picked = assets.find(asset => asset.asset_id === previous) || assets[0] || null;
    select.value = picked ? picked.asset_id : "";
    select.disabled = assets.length === 0;
    if (meta) meta.textContent = assets.length ? (assets.length + " 个可用素材") : "素材库暂无视频 / 图片";
    editorSourceMonitorRefreshTracks();
    editorSourceMonitorSelectAsset();
    if (!assets.length) _smStatus("素材库中没有可预览的视频或图片；先导入素材后刷新。", false);
    return {ok:true, count:assets.length};
  }).catch(error => {
    if (meta) meta.textContent = "素材库不可用";
    _smStatus("素材库读取失败：" + (error.message || error), true);
    return {ok:false, error:String(error)};
  }).finally(() => { state.busy = false; });
}

function editorSourceMonitorSelectAsset() {
  const state = window.SOURCE_MONITOR;
  const select = _smNode("ed-source-asset");
  const stage = _smNode("ed-source-stage");
  const meta = _smNode("ed-source-meta");
  const inputIn = _smNode("ed-source-in");
  const inputOut = _smNode("ed-source-out");
  const markIn = _smNode("ed-source-mark-in");
  const markOut = _smNode("ed-source-mark-out");
  const audioRow = _smNode("ed-source-audio-row");
  const audioToggle = _smNode("ed-source-audio-enabled");
  const asset = state.assets.find(item => item.asset_id === (select && select.value)) || null;
  state.assetId = asset ? asset.asset_id : "";
  state.asset = asset;
  if (inputIn) inputIn.value = "0";
  const duration = Number(asset && asset.duration);
  const maxSource = Number.isFinite(duration) && duration > 0 ? duration : 3;
  if (inputOut) inputOut.value = Math.min(3, maxSource).toFixed(3);
  if (audioToggle) audioToggle.checked = false;
  const isVideo = !!asset && String(asset.type).toLowerCase() === "video";
  if (markIn) markIn.disabled = !isVideo;
  if (markOut) markOut.disabled = !isVideo;
  if (audioRow) audioRow.style.display = isVideo && asset.has_audio !== false && asset.asset_has_audio !== false ? "" : "none";
  if (meta) meta.textContent = asset ? ((asset.name || asset.asset_id) + " · " + (duration > 0 ? duration.toFixed(2) + "s" : asset.type)) : "先选择项目素材";
  if (!stage) { editorSourceMonitorRefreshTracks(); return; }
  if (!asset) {
    stage.textContent = "选择素材后在此监看源画面。";
    editorSourceMonitorRefreshTracks();
    return;
  }
  const src = _smSourceUrl(asset);
  if (!src) {
    stage.textContent = "该素材没有安全可用的预览地址。";
    editorSourceMonitorRefreshTracks();
    return;
  }
  if (isVideo) {
    stage.innerHTML = '<video id="ed-source-video" controls playsinline preload="metadata" src="' + _smEscape(src) + '"></video>';
    const video = _smCurrentVideo();
    if (video) {
      video.addEventListener("loadedmetadata", () => {
        if (!state.asset || state.asset.asset_id !== asset.asset_id) return;
        const actualDuration = Number(video.duration);
        if (Number.isFinite(actualDuration) && actualDuration > 0) {
          // Trust decoded media metadata over an absent or rounded catalog duration.
          asset.duration = actualDuration;
          const currentOut = _smNumber("ed-source-out");
          if (!Number.isFinite(currentOut) || currentOut > actualDuration) {
            _smNode("ed-source-out").value = actualDuration.toFixed(3);
          }
          if (meta) meta.textContent = (asset.name || asset.asset_id) + " · " + actualDuration.toFixed(2) + "s";
        }
      });
      video.addEventListener("timeupdate", () => {
        if (state.asset && state.asset.asset_id === asset.asset_id && meta) {
          meta.textContent = (asset.name || asset.asset_id) + " · " + Number(video.currentTime || 0).toFixed(2) + " / " +
            (Number.isFinite(video.duration) ? video.duration.toFixed(2) : "—") + "s";
        }
      });
      video.addEventListener("error", () => {
        if (state.asset && state.asset.asset_id === asset.asset_id) _smStatus("源视频无法预览；检查素材文件及浏览器支持的编码。", true);
      });
    }
  } else {
    stage.innerHTML = '<img id="ed-source-image" src="' + _smEscape(src) + '" alt="' + _smEscape(asset.name || "源图片") + '">';
  }
  editorSourceMonitorRefreshTracks();
  _smStatus(isVideo ? "可播放 / 拖动源视频，并标记入点和出点。" : "静态图片：设置片段时长后放置到轨道。", false);
}
function editorSourceMonitorMarkIn() {
  const video = _smCurrentVideo();
  if (!video || !Number.isFinite(Number(video.currentTime))) {
    _smStatus("请先在源监视器加载视频并定位到入点。", true);
    return;
  }
  const at = _smFrameTime(video.currentTime);
  _smNode("ed-source-in").value = at.toFixed(6);
  _smStatus("源入点已标记：" + at.toFixed(3) + "s。", false);
}
function editorSourceMonitorMarkOut() {
  const video = _smCurrentVideo();
  if (!video || !Number.isFinite(Number(video.currentTime))) {
    _smStatus("请先在源监视器加载视频并定位到出点。", true);
    return;
  }
  const at = _smFrameTime(video.currentTime);
  _smNode("ed-source-out").value = at.toFixed(6);
  _smStatus("源出点已标记：" + at.toFixed(3) + "s。", false);
}
async function editorSourceMonitorAddToTimeline() {
  const state = window.SOURCE_MONITOR;
  if (!window.ED || !ED.pid || !ED.comp) {
    _smStatus("请先打开项目，再把素材放置到时间线。", true);
    return;
  }
  const asset = state.asset;
  if (!asset) {
    _smStatus("请先从素材箱选择源素材。", true);
    return;
  }
  editorSourceMonitorRefreshTracks();
  const trackId = String((_smNode("ed-source-target-track") || {}).value || "");
  const track = (ED.comp.visual_tracks || []).find(item => String(item.id) === trackId);
  if (!track || track.locked) {
    _smStatus("请选择一条已解锁的目标画面轨。", true);
    return;
  }
  const isVideo = String(asset.type).toLowerCase() === "video";
  let sourceIn = isVideo ? _smNumber("ed-source-in") : 0;
  let sourceOut = _smNumber("ed-source-out");
  if (!Number.isFinite(sourceIn) || !Number.isFinite(sourceOut) || sourceIn < 0 || sourceOut <= sourceIn) {
    _smStatus(isVideo ? "入点 / 出点无效：出点必须大于入点。" : "静态图片时长必须大于 0。", true);
    return;
  }
  sourceIn = _smFrameTime(sourceIn);
  sourceOut = _smFrameTime(sourceOut);
  const duration = sourceOut - sourceIn;
  if (!Number.isFinite(duration) || duration < (1 / _smFrameRate()) / 2) {
    _smStatus("有效片段太短：请至少选择半帧以上的区间。", true);
    return;
  }
  const sourceDuration = Number(asset.duration);
  if (isVideo && Number.isFinite(sourceDuration) && sourceDuration > 0 && sourceIn + duration > sourceDuration + 0.02) {
    _smStatus("源区间超出素材时长；请重新标记出点。", true);
    return;
  }
  const total = Number(ED.comp.duration) || 0;
  // Zero is a valid playhead position; do not use || to fall through to a stale second clock.
  const timelineAt = window.PLAYHEAD ? Number(window.PLAYHEAD.at) : NaN;
  const previewAt = window.PV ? Number(window.PV.playhead) : NaN;
  const rawStart = Number.isFinite(timelineAt) ? timelineAt : (Number.isFinite(previewAt) ? previewAt : 0);
  const start = _smFrameTime(rawStart);
  const placementMode = String((_smNode("ed-source-operation") || {}).value || "overlay");
  const fits = placementMode === "insert"
    ? start <= total + 1e-6
    : start + duration <= total + 1e-6;
  if (!Number.isFinite(total) || total <= 0 || start < 0 || !fits) {
    _smStatus(placementMode === "insert"
      ? "插入点不能晚于时间线末尾。"
      : "当前播放头之后放不下整个片段。请移动播放头或缩短源区间。", true);
    return;
  }
  const presentationMode = String((_smNode("ed-source-presentation") || {}).value || "full_frame");
  const sourceAudioEnabled = isVideo && !!(_smNode("ed-source-audio-enabled") || {}).checked;
  const button = _smNode("ed-source-add");
  if (button) button.disabled = true;
  state.busy = true;
  try {
    const result = await executeCommand({
      command: "add_visual_overlay",
      targetId: "overlays",
      payload: {assetId:asset.asset_id, start, duration, sourceIn, trackId, presentationMode, sourceAudioEnabled, placementMode}
    });
    if (!result || !result.ok) {
      _smStatus("放置失败：" + ((result && result.error) || "编辑命令未通过。"), true);
      return;
    }
    const operationLabel = placementMode === "insert" ? "插入" : (placementMode === "overwrite" ? "覆盖" : "叠加");
    _smStatus(operationLabel + "已提交：" + (asset.name || asset.asset_id) + " → " + (track.name || track.id) +
      " · " + start.toFixed(2) + "–" + (start + duration).toFixed(2) + "s。", false);
    await refreshWorkspace();
    editorSourceMonitorRefreshTracks();
  } catch (error) {
    _smStatus("放置失败：" + (error.message || error), true);
  } finally {
    state.busy = false;
    editorSourceMonitorRefreshTracks();
  }
}

function editorSourceMonitorInit() {
  if (!_smNode("ed-source-asset")) return;
  editorSourceMonitorRefresh();
  editorSourceMonitorRefreshTracks();
}
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", editorSourceMonitorInit, {once:true});
} else {
  editorSourceMonitorInit();
}

/* Film Studio Source Monitor placement mode (ripple / overwrite).
   This file loads before film-studio.js; DOMContentLoaded runs after
   film-studio.js has mounted #fs-source-monitor, so the insert bridge is
   wrapped here without editing film-studio.js or keeping a second timeline. */
function _fsSmNode(id) { return document.getElementById(id); }
function _fsSmStore() {
  const store = window.filmStudioStore;
  return store && typeof store.getSnapshot === "function" ? store : null;
}
function _fsSmSnapshot() {
  const store = _fsSmStore();
  if (!store) return null;
  try { return store.getSnapshot(); } catch (_) { return null; }
}
function _fsSmStatus(message, isError) {
  if (typeof window.filmStudioShowTimelineStatus === "function") {
    window.filmStudioShowTimelineStatus(String(message || ""), isError ? "error" : "success");
    return;
  }
  const el = _fsSmNode("film-studio-alert"), text = _fsSmNode("film-studio-alert-text");
  if (!el) return;
  el.className = "fs-alert fs-visible" + (isError ? " fs-error" : " fs-success");
  (text || el).textContent = String(message || "");
}
function _fsSmPlacement() {
  const select = _fsSmNode("fs-source-placement");
  return select && select.value === "overwrite" ? "overwrite" : "ripple";
}
function _fsSmApplyPlacement() {
  const placement = _fsSmPlacement();
  window.FILM_STUDIO_SOURCE_MONITOR_PLACEMENT = placement;
  const button = _fsSmNode("fs-source-insert");
  if (!button) return;
  button.textContent = placement === "overwrite" ? "覆盖到时间线" : "插入到时间线";
  button.setAttribute("data-placement-mode", placement);
}
function _fsSmNum(value, fallback) {
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}
function _fsSmSnap(value, fps) {
  const rate = Number(fps);
  if (!Number.isFinite(rate) || rate <= 0) return Number(value);
  return Math.round(Number(value) * rate) / rate;
}
function _fsSmSyncInsertEnabled() {
  const button = _fsSmNode("fs-source-insert");
  if (!button) return;
  const state = typeof window.filmStudioSourceState === "function" ? window.filmStudioSourceState() : null;
  const snapshot = _fsSmSnapshot();
  const select = _fsSmNode("fs-source-track");
  let valid = false;
  if (state && snapshot && !snapshot.busy) {
    const option = select && select.value && select.selectedOptions ? select.selectedOptions[0] : null;
    const trackOk = !!(option && !option.disabled);
    if (state.kind === "image") {
      const stillInput = _fsSmNode("fs-source-still");
      const still = stillInput ? _fsSmNum(stillInput.value, 0) : 0;
      valid = trackOk && still > 0;
    } else {
      valid = trackOk && Number(state.out) > Number(state.in);
    }
  }
  button.disabled = !valid;
}
function _fsSmTargetTrack(snapshot) {
  const select = _fsSmNode("fs-source-track");
  const option = select && select.value && select.selectedOptions ? select.selectedOptions[0] : null;
  const trackId = String((select && select.value) || "");
  if (!trackId || !option || option.disabled) {
    return {error: "请选择一个未锁定的目标画面轨，本次覆盖编辑未写入。", trackId: ""};
  }
  const tracks = snapshot && snapshot.film && Array.isArray(snapshot.film.tracks) ? snapshot.film.tracks : [];
  const track = tracks.find(item => String(item.id) === trackId);
  if (!track) return {error: "目标画面轨已不在当前影片中，本次覆盖编辑未写入。", trackId: trackId};
  const attrs = track.attrs || {};
  if (Object.prototype.hasOwnProperty.call(attrs, "locked")) {
    return {error: "目标画面轨已锁定，本次覆盖编辑未写入。", trackId: trackId};
  }
  if (String(attrs["data-kind"] || "").toLowerCase() === "audio") {
    return {error: "覆盖编辑只能写入画面轨道，不能写入音频轨。", trackId: trackId};
  }
  return {error: "", trackId: trackId, track: track};
}

async function _fsSmInsertOverwrite() {
  const store = _fsSmStore();
  const snapshot = _fsSmSnapshot();
  const state = typeof window.filmStudioSourceState === "function" ? window.filmStudioSourceState() : null;
  if (!store || !snapshot) {
    _fsSmStatus("源监视器覆盖编辑不可用：FilmStore 尚未就绪，本次未写入。", true);
    return false;
  }
  if (snapshot.busy || snapshot.pendingTransaction !== null) {
    _fsSmStatus("上一项编辑仍在保存，本次覆盖编辑未写入；请保存结束后重试。", true);
    return false;
  }
  if (!snapshot.projectId || !snapshot.revision || !snapshot.film || snapshot.film.exists !== true) {
    _fsSmStatus("请先打开并载入影片文档，再进行覆盖编辑。", true);
    return false;
  }
  if (!state || !state.assetId) {
    _fsSmStatus("请先在源监视器打开视频或图片素材。", true);
    return false;
  }
  const target = _fsSmTargetTrack(snapshot);
  if (target.error) {
    _fsSmStatus(target.error, true);
    return false;
  }
  const isImage = state.kind === "image";
  const fps = Number(state.fps) > 0 ? Number(state.fps) : 30;
  const stillInput = _fsSmNode("fs-source-still");
  const still = _fsSmNum(stillInput && stillInput.value, 5);
  const sourceIn = isImage ? 0 : _fsSmSnap(state.in, fps);
  const sourceOut = isImage ? still : _fsSmSnap(state.out, fps);
  if (!Number.isFinite(sourceIn) || !Number.isFinite(sourceOut) || sourceIn < 0 || !(sourceOut > sourceIn)) {
    _fsSmStatus(isImage
      ? "静态图片时长无效：必须大于 0，本次覆盖编辑未写入。"
      : "入点/出点无效：出点必须大于入点，本次覆盖编辑未写入。", true);
    return false;
  }
  if (typeof apiPost !== "function") {
    _fsSmStatus("请求 API 未加载，本次覆盖编辑未写入。", true);
    return false;
  }
  const at = _fsSmNum(snapshot.playhead, 0);
  const request = {
    project_id: snapshot.projectId,
    base: snapshot.revision,
    asset_id: state.assetId,
    at: at,
    still_duration: still,
    placement_mode: "overwrite",
    track_id: target.trackId,
    source_in: sourceIn,
    source_out: sourceOut
  };
  const transactionOperation = {
    op: "insert-asset",
    asset_id: String(state.assetId),
    placement_mode: "overwrite",
    at: at,
    track_id: target.trackId,
    source_in: sourceIn,
    source_out: sourceOut
  };
  const button = _fsSmNode("fs-source-insert");
  if (button) button.disabled = true;
  const handleRevisionConflict = function () {
    const latest = _fsSmSnapshot();
    if (store && latest && !latest.pendingExternalRevision) store.setField("pendingExternalRevision", "__reload__");
    _fsSmStatus("影片 revision 已变化；本次源监视器覆盖编辑未写入，正在重新载入最新版本。", true);
  };
  try {
    return await store.dispatchTransaction({
      kind: "source-monitor-overwrite",
      baseRevision: snapshot.revision,
      operations: [transactionOperation],
      operationCount: 1
    }, async function () {
      const response = await apiPost("/api/editor/film/insert-asset", request);
      if (!response || !response.ok) {
        if (response && response.code === "REVISION_CONFLICT") {
          handleRevisionConflict();
          return false;
        }
        _fsSmStatus((response && response.error) || "源监视器覆盖编辑失败，本次未写入。", true);
        return false;
      }
      // Reflect the authoritative server document through the existing store;
      // the insertion bridge selects the inserted clip and re-renders the UI.
      store.setField("film", response);
      const insertedClipId = String(response.inserted_clip_id || "");
      if (insertedClipId && typeof window.filmStudioSelectClip === "function") {
        window.filmStudioSelectClip(insertedClipId);
      } else if (typeof window.filmStudioLoad === "function") {
        await window.filmStudioLoad(true);
      }
      const trackAttrs = (target.track && target.track.attrs) || {};
      const trackLabel = String(trackAttrs["data-label"] || target.trackId);
      _fsSmStatus("源监视器覆盖编辑完成：" + (sourceOut - sourceIn).toFixed(2) + "s 已替换画面轨「" +
        trackLabel + "」的重叠区间，后续片段和其他轨道未推移，可撤销。", false);
      return true;
    });
  } catch (error) {
    const code = error && (error.code || "");
    if (code === "FILM_REVISION_CONFLICT" || code === "FILM_EXTERNAL_REVISION_PENDING") {
      handleRevisionConflict();
    } else if (code === "FILM_TRANSACTION_BUSY") {
      _fsSmStatus("上一项编辑仍在保存，本次覆盖编辑未写入；请保存结束后重试。", true);
    } else {
      _fsSmStatus("源监视器覆盖编辑失败：" + String((error && error.message) || error), true);
    }
    return false;
  } finally {
    if (typeof window.filmStudioFlushPendingExternalRevision === "function") {
      window.filmStudioFlushPendingExternalRevision();
    }
    _fsSmSyncInsertEnabled();
  }
}

function _fsSmEnhance() {
  const panel = _fsSmNode("fs-source-monitor");
  if (!panel) return false;
  if (panel.getAttribute("data-overwrite-placement") === "1") return true;
  const trackSelect = _fsSmNode("fs-source-track");
  const insertButton = _fsSmNode("fs-source-insert");
  if (!insertButton || !trackSelect || typeof window.filmStudioInsertSource !== "function") return false;
  // Keep the control in the existing insert-button row so the Source Monitor
  // does not grow taller and squeeze the library list in the flex pane.
  const row = document.createElement("div");
  row.id = "fs-source-placement-row";
  row.style.cssText = "display:flex;align-items:center;gap:6px;min-width:0";
  const field = document.createElement("label");
  field.className = "fs-source-field";
  field.setAttribute("for", "fs-source-placement");
  field.style.cssText = "flex:1;min-width:0;gap:4px;justify-content:flex-start;margin:0";
  field.appendChild(document.createTextNode("放置"));
  const select = document.createElement("select");
  select.id = "fs-source-placement";
  select.setAttribute("aria-label", "源监视器放置模式");
  select.title = "插入编辑（ripple）/ 覆盖编辑（overwrite）";
  select.style.cssText = "flex:1;min-width:0;max-width:none";
  [["ripple", "插入编辑"], ["overwrite", "覆盖编辑"]].forEach(function (entry) {
    const option = document.createElement("option");
    option.value = entry[0];
    option.textContent = entry[1];
    select.appendChild(option);
  });
  select.value = "ripple";
  field.appendChild(select);
  row.appendChild(field);
  if (insertButton.parentNode) {
    insertButton.parentNode.insertBefore(row, insertButton);
    row.appendChild(insertButton);
  } else {
    panel.appendChild(row);
  }
  select.addEventListener("change", function () { _fsSmApplyPlacement(); });
  const originalInsertSource = window.filmStudioInsertSource;
  window.filmStudioInsertSource = async function () {
    if (_fsSmPlacement() !== "overwrite") return originalInsertSource.apply(this, arguments);
    return _fsSmInsertOverwrite();
  };
  panel.setAttribute("data-overwrite-placement", "1");
  _fsSmApplyPlacement();
  return true;
}
function _fsSmInit() { _fsSmEnhance(); }
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", _fsSmInit, {once: true});
} else {
  _fsSmInit();
}
