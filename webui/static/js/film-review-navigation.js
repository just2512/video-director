/* Screening review navigation: locate saved review items on the real monitor.
 * Read-only enhancement: never writes FilmDocument or review state. */
(function () {
  'use strict';
  var TYPE_LABELS = {annotation: '标注', comment: '评论', question: '问题'};
  var active = {projectId: '', revision: '', itemId: ''};
  var boundList = null;
  var listObserver = null;
  var discoveryObserver = null;
  var subscribedStore = null;
  var enhancing = false;

  function logError(message, error) {
    if (window.console && typeof window.console.error === 'function') {
      window.console.error('[film-review-navigation] ' + message, error);
    }
  }

  function readReviewState() {
    if (typeof window.filmStudioReviewState !== 'function') return null;
    try {
      return window.filmStudioReviewState();
    } catch (error) {
      logError('read review state failed', error);
      return null;
    }
  }

  function readSnapshot() {
    var store = window.filmStudioStore;
    if (!store || typeof store.getSnapshot !== 'function') return null;
    try {
      return store.getSnapshot();
    } catch (error) {
      logError('read store snapshot failed', error);
      return null;
    }
  }

  function currentContext() {
    var state = readReviewState();
    var snapshot = readSnapshot();
    var projectId = String((snapshot && snapshot.projectId) || (state && state.projectId) || '');
    var snapshotRevision = snapshot && snapshot.revision != null ? String(snapshot.revision) : '';
    var stateRevision = state && state.revision != null ? String(state.revision) : '';
    return {state: state, snapshot: snapshot, projectId: projectId, revision: snapshotRevision || stateRevision};
  }

  function toFinite(value) {
    var n = Number(value);
    return Number.isFinite(n) ? n : NaN;
  }

  function formatTime(value) {
    var n = Number(value);
    if (!Number.isFinite(n)) return '--:--.---';
    n = Math.max(0, n);
    var minutes = Math.floor(n / 60);
    var seconds = n - minutes * 60;
    return String(minutes).padStart(2, '0') + ':' + seconds.toFixed(3).padStart(6, '0');
  }

  function validRange(item) {
    if (!Array.isArray(item.time_range) || item.time_range.length < 2) return null;
    var start = toFinite(item.time_range[0]);
    var end = toFinite(item.time_range[1]);
    if (!Number.isFinite(start) || !Number.isFinite(end)) return null;
    if (start < 0 || end < start) return null;
    return [start, end];
  }

  function locateTarget(item) {
    if (item.type === 'comment' || item.type === 'question') {
      var range = validRange(item);
      if (range) return {time: range[0], range: range};
      return {time: toFinite(item.time), range: null};
    }
    return {time: toFinite(item.time), range: null};
  }

  function currentDuration(snapshot) {
    var film = snapshot && snapshot.film;
    var duration = toFinite(snapshot && snapshot.duration);
    if (!Number.isFinite(duration) || duration <= 0) duration = toFinite(film && film.duration);
    return Number.isFinite(duration) && duration > 0 ? duration : NaN;
  }

  function filmHasClip(snapshot, clipId) {
    var film = snapshot && snapshot.film;
    var tracks = film && Array.isArray(film.tracks) ? film.tracks : [];
    for (var i = 0; i < tracks.length; i++) {
      var clips = tracks[i] && Array.isArray(tracks[i].clips) ? tracks[i].clips : [];
      for (var j = 0; j < clips.length; j++) {
        if (clips[j] && String(clips[j].id) === String(clipId)) return true;
      }
    }
    return false;
  }

  function locateLabel(item, target, isCurrent) {
    var label = '定位' + (TYPE_LABELS[item.type] || '审看记录') + ' ' + formatTime(target.time);
    if (target.range) {
      label += '（范围 ' + formatTime(target.range[0]) + '–' + formatTime(target.range[1]) + '）';
    }
    label += ' · ' + (item.clip_id ? 'clip ' + item.clip_id : '无片段');
    if (isCurrent) {
      label += ' · 当前版本';
    } else {
      var revision = String(item.film_revision || '');
      label += ' · 历史版本 ' + (revision ? revision.slice(0, 12) : '未知') + ' · 仅定位时间，不迁移片段';
    }
    return label;
  }

  function setRowAttribute(row, name, value) {
    if (row.getAttribute(name) !== value) row.setAttribute(name, value);
  }

  function ensureLocateButton(row, item, target, isCurrent) {
    var label = locateLabel(item, target, isCurrent);
    var existing = row.querySelector('[data-review-locate]');
    if (existing) {
      if (existing.getAttribute('aria-label') !== label) existing.setAttribute('aria-label', label);
      if (existing.title !== label) existing.title = label;
      return;
    }
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'fs-btn fs-review-locate';
    button.setAttribute('data-review-locate', String(item.id));
    button.setAttribute('aria-label', label);
    button.title = label;
    button.textContent = '定位';
    row.appendChild(button);
  }

  function paintActiveRows(list, context) {
    if (active.itemId && (context.projectId !== active.projectId || context.revision !== active.revision)) {
      active = {projectId: '', revision: '', itemId: ''};
    }
    var rows = list.querySelectorAll('.fs-review-entry[data-review-id]');
    var matched = false;
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      var id = String(row.getAttribute('data-review-id') || '');
      if (active.itemId && id === active.itemId) {
        matched = true;
        if (row.getAttribute('aria-current') !== 'true') row.setAttribute('aria-current', 'true');
      } else if (row.hasAttribute('aria-current')) {
        row.removeAttribute('aria-current');
      }
    }
    if (active.itemId && !matched) active = {projectId: '', revision: '', itemId: ''};
  }

  function paintActive() {
    var list = document.getElementById('fs-review-list');
    if (!list) return;
    paintActiveRows(list, currentContext());
  }

  function setActive(projectId, revision, itemId) {
    active = {projectId: projectId, revision: revision, itemId: itemId};
    paintActive();
  }

  function enhance() {
    if (enhancing) return;
    var list = document.getElementById('fs-review-list');
    if (!list) return;
    enhancing = true;
    try {
      var context = currentContext();
      var state = context.state;
      var items = state && Array.isArray(state.items) ? state.items : [];
      var byId = Object.create(null);
      for (var i = 0; i < items.length; i++) {
        var entry = items[i];
        if (entry && entry.id != null) byId[String(entry.id)] = entry;
      }
      var rows = list.querySelectorAll('.fs-review-entry[data-review-id]');
      for (var j = 0; j < rows.length; j++) {
        var row = rows[j];
        var id = String(row.getAttribute('data-review-id') || '');
        var item = byId[id];
        if (!item) continue;
        var target = locateTarget(item);
        var isCurrent = String(item.film_revision || '') === context.revision;
        setRowAttribute(row, 'data-review-time', Number.isFinite(target.time) ? String(target.time) : '');
        setRowAttribute(row, 'data-review-clip', String(item.clip_id || ''));
        setRowAttribute(row, 'data-review-revision', String(item.film_revision || ''));
        setRowAttribute(row, 'data-review-current', isCurrent ? 'true' : 'false');
        ensureLocateButton(row, item, target, isCurrent);
      }
      paintActiveRows(list, context);
    } catch (error) {
      logError('enhance review list failed', error);
    } finally {
      enhancing = false;
    }
  }

  function showNotice(message, kind) {
    if (typeof window.filmStudioShowTimelineStatus === 'function') {
      window.filmStudioShowTimelineStatus(message, kind || 'info');
    }
  }

  function locateById(itemId) {
    var context = currentContext();
    var state = context.state;
    var snapshot = context.snapshot;
    var items = state && Array.isArray(state.items) ? state.items : [];
    var item = null;
    for (var i = 0; i < items.length; i++) {
      if (items[i] && String(items[i].id) === String(itemId)) {
        item = items[i];
        break;
      }
    }
    if (!item) {
      showNotice('该审看记录已不在当前审看状态中，无法定位。', 'error');
      return false;
    }
    if (!snapshot || !snapshot.film) {
      showNotice('当前没有可定位的影片文档。', 'error');
      return false;
    }
    var target = locateTarget(item);
    var duration = currentDuration(snapshot);
    var historical = String(item.film_revision || '') !== context.revision;
    var timeValid = Number.isFinite(target.time) && target.time >= 0 &&
      Number.isFinite(duration) && target.time <= duration;
    if (!timeValid) {
      var detail = Number.isFinite(target.time)
        ? '时间 ' + formatTime(target.time) + ' 超出当前影片范围（0–' +
          formatTime(Number.isFinite(duration) ? duration : 0) + '），未定位。'
        : '审看记录缺少有效时间，未定位。';
      if (historical) detail = '历史版本记录：仅定位时间，不迁移片段。' + detail;
      showNotice(detail, 'error');
      return false;
    }
    if (typeof window.filmStudioSeek !== 'function') {
      showNotice('影片播放头定位接口不可用，未定位。', 'error');
      return false;
    }
    if (historical) {
      // Historical items only move the playhead. Never select or migrate a clip
      // from the old revision into the current film.
      window.filmStudioSeek(target.time);
      setActive(context.projectId, context.revision, String(item.id));
      showNotice('历史版本记录：仅定位时间，不迁移片段。已定位到 ' + formatTime(target.time) +
        (item.clip_id ? '；片段 ' + item.clip_id + ' 未选中或迁移。' : '。'), 'info');
      return true;
    }
    var clipId = item.clip_id == null ? '' : String(item.clip_id);
    var clipExists = !!clipId && filmHasClip(snapshot, clipId);
    if (clipExists && typeof window.filmStudioSelectClip === 'function') {
      window.filmStudioSelectClip(clipId);
    }
    // selectClip moves the playhead to the clip start, so the exact review
    // frame time must be applied afterwards.
    window.filmStudioSeek(target.time);
    setActive(context.projectId, context.revision, String(item.id));
    if (clipId && !clipExists) {
      showNotice('审看记录引用的片段 ' + clipId + ' 已不在当前版本，已仅定位到 ' +
        formatTime(target.time) + '。', 'info');
    }
    return true;
  }

  function onListClick(event) {
    var target = event.target;
    var button = target && typeof target.closest === 'function'
      ? target.closest('[data-review-locate]')
      : null;
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    var itemId = button.getAttribute('data-review-locate');
    if (!itemId) return;
    try {
      locateById(itemId);
    } catch (error) {
      logError('locate review item failed', error);
      showNotice('审看记录定位失败：' + String(error && error.message || error), 'error');
    }
  }

  function bindStore() {
    var store = window.filmStudioStore;
    if (!store || typeof store.subscribe !== 'function' || subscribedStore === store) return;
    subscribedStore = store;
    store.subscribe(function () {
      if (!active.itemId) return;
      var context = currentContext();
      if (context.projectId !== active.projectId || context.revision !== active.revision) {
        active = {projectId: '', revision: '', itemId: ''};
        paintActive();
      }
    });
  }

  function attachToList(list) {
    if (boundList === list) return;
    if (listObserver) listObserver.disconnect();
    boundList = list;
    listObserver = new MutationObserver(function () { enhance(); });
    listObserver.observe(list, {childList: true});
    list.addEventListener('click', onListClick);
    enhance();
  }

  function discover() {
    var list = document.getElementById('fs-review-list');
    if (!list) return false;
    attachToList(list);
    bindStore();
    if (discoveryObserver) {
      discoveryObserver.disconnect();
      discoveryObserver = null;
    }
    return true;
  }

  function start() {
    bindStore();
    if (discover()) return;
    if (typeof MutationObserver !== 'function') return;
    discoveryObserver = new MutationObserver(function () { discover(); });
    discoveryObserver.observe(document.documentElement || document.body, {childList: true, subtree: true});
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
