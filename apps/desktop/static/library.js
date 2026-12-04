"use strict";
const $ = id => document.getElementById(id);
const sources = {douyin:"抖音", bilibili:"B 站", xiaohongshu:"小红书", local:"本地"};
const viewLabels = {all:"收藏列表", playlist:"播放列表", watched:"已经看过", local:"可播放视频"};
let items = [], selected = null, view = "all", playingMedia = null, generation = 0;
let deleteTargetId = null;
let playlistIds = [], playlistChanging = false, autoAdd = null;
let renderedRows = "";
const recordingLabels = {pending:"排队中",running:"保存中",retry:"等待自动重试",needs_action:"需要处理",failed:"保存失败",cancelled:"已取消"};
const xhsActionLabels = {xhs_login:"等待小红书登录", xhs_access_restricted:"小红书访问受限"};
let recordingSettings = null, recordingVersion = 0, savingRecording = false, recordingError = "";
let xhsVersion = 0, openingXhs = false;
const recordRequests = new Map();
const pendingNasShares = new Set();

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function button(text, handler, style) {
  const node = element("button", text, style);
  node.type = "button"; node.addEventListener("click", handler); return node;
}
function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", "glyph"); svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use"); use.setAttribute("href", "#icon-" + name); svg.append(use);
  return svg;
}
function report(text) { $("sync-status").textContent = text; }
async function request(path, options = {}) {
  const headers = {"X-Library-Request":"1", ...(options.headers || {})};
  const response = await fetch(path, {...options, headers, cache:"no-store"});
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.message || payload.error || "请求失败");
  return payload;
}
function update(path, value) {
  return request(path, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(value)});
}
function safeUrl(value) {
  try { const url = new URL(value); return ["https:","http:"].includes(url.protocol) ? url : null; }
  catch { return null; }
}
function title(item) { return item.title || "未命名视频"; }
function coverUrl(item) {
  const expected = "/api/covers/" + item.item_id;
  return item.cover_url === expected ? expected : "";
}
function visualLabel(item) {
  const label = element("span", undefined, "item-label");
  label.append(element("span", title(item), "item-title"));
  if (item.author) label.append(element("span", item.author, "item-author"));
  return label;
}
function current() { return items.find(item => item.item_id === selected); }
function available(item) { return (item.media || []).filter(file => file.available !== false); }
function bindable(item) { return (item.media || []).filter(file => file.local_available || file.nas_bound || file.available); }
function fullFile(item) { return available(item).find(file => file.coverage === "full"); }
function renderRecordingSettings() {
  const toggle = $("recording-toggle");
  toggle.disabled = !recordingSettings || savingRecording;
  toggle.setAttribute("aria-checked",String(recordingSettings?.enabled === true));
  $("recording-mode").textContent = savingRecording ? "保存中" : !recordingSettings ? "未连接" : recordingSettings.enabled ? "已开启" : "已暂停";
  let summary = recordingSettings?.enabled === false ? "已开始的任务会继续保存。" : "";
  if (recordingSettings?.available === false) summary = recordingSettings.message || "本机录制服务暂不可用。";
  $("recording-summary").textContent = recordingError || summary;
  const item = current(); if (item) renderRecordingItem(item);
}
async function refreshRecordingSettings() {
  if (savingRecording) return;
  const ticket = ++recordingVersion;
  try {
    const data = await request("/api/recording");
    if (ticket !== recordingVersion) return;
    recordingSettings = data; recordingError = "";
  } catch (error) {
    if (ticket !== recordingVersion) return;
    recordingSettings = null; recordingError = "无法读取录制设置 · " + error.message;
  }
  renderRecordingSettings();
}
function showXhsSession(status) {
  const action = $("xhs-session-open"), summary = $("xhs-session-summary");
  const signingIn = status.state === "opening" || status.state === "waiting";
  const waiting = status.waiting_count > 0 ? status.waiting_count + " 条收藏正在等你登录。" : "";
  const hints = {
    idle: "需要账号才能播放的笔记，可在这里登录一次。",
    opening: "正在打开小红书官方登录窗口…",
    waiting: "请在小红书窗口完成登录，片单会自动继续保存。",
    ready: "已登录。片单会在后台保存新收藏。",
    error: "请重新打开小红书登录窗口。"
  };
  const message = [waiting, status.message || hints[status.state]].filter(Boolean).join(" ");
  if (summary.textContent !== message) summary.textContent = message;
  action.disabled = signingIn;
  action.textContent = signingIn ? "等待登录" : status.state === "ready" ? "重新登录" : "登录小红书";
}
async function refreshXhsSession() {
  if (openingXhs) return;
  const version = ++xhsVersion;
  try {
    const status = await request("/api/xhs-session");
    if (version === xhsVersion) showXhsSession(status);
  } catch {
    if (version === xhsVersion) showXhsSession({state:"error", message:"暂时无法读取小红书登录状态。"});
  }
}
$("xhs-session-open").onclick = async () => {
  if (openingXhs || $("xhs-session-open").disabled) return;
  openingXhs = true; xhsVersion++;
  showXhsSession({state:"opening"});
  try {
    showXhsSession(await update("/api/xhs-session/open", {}));
  } catch (error) {
    showXhsSession({state:"error", message:error.message});
  } finally { openingXhs = false; }
};
async function refreshNasSync() {
  const panel = $("nas-sync"), summary = $("nas-sync-summary");
  let message;
  try {
    const status = await request("/api/nas-sync");
    panel.hidden = !status.enabled;
    $("nas-folder-renew").hidden = !status.auto_publish?.prepared;
    const share = status.auto_publish?.folder_share, expiry = $("nas-folder-expiry");
    expiry.hidden = !share;
    if (share) {
      const date = share.expires_on ? `${share.estimated ? "预计到期" : "到期日"} ${share.expires_on}` : "到期日待确认";
      expiry.textContent = `当前目录分享 · ${date}${share.needs_renewal ? " · 请更新分享" : ""}`;
    }
    if (!status.enabled) return;
    const publishing = status.auto_publish;
    const phone = publishing?.needs_renewal ? "请更新手机播放目录分享" : publishing?.enabled
      ? (publishing.pending ? `正在发布到手机 ${publishing.pending} 个` : "新片自动发布到手机") : "";
    message = [status.destination, status.pending ? `待交给绿联 ${status.pending} 个` : "", phone,
      publishing?.last_error, status.last_error, status.client_launch?.message].filter(Boolean).join(" · ");
  } catch {
    if (panel.hidden) return;
    message = "暂时无法读取 NAS 同步状态。";
  }
  if (summary.textContent !== message) summary.textContent = message;
}
$("nas-folder-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector("button"), status = $("nas-folder-status");
  if (button.disabled) return;
  button.disabled = true;
  status.textContent = "正在更新绿联分享…";
  try {
    const values = {share_url: $("nas-folder-url").value.trim(), code: $("nas-folder-code").value.trim()};
    if ($("nas-folder-date").value) values.expires_on = $("nas-folder-date").value;
    await update("/api/nas-sync/folder-share", values);
    form.reset();
    status.textContent = "已更新。等待同步的视频会继续发布。";
    await refreshNasSync();
  } catch (error) { status.textContent = error.message; }
  finally { button.disabled = false; }
});
function renderRecordingItem(item) {
  const state = item.recording?.state;
  const xhsLabel = state === "needs_action" && xhsActionLabels[item.recording.reason];
  const full = bindable(item).some(file => file.coverage === "full"), image = item.content_type === "image_text";
  const info = $("record-state"), action = $("record-item");
  info.closest(".item-recording").hidden = Boolean(full || image);
  if (full || image) return;
  let label = recordingLabels[state] || "未排队";
  let reason = item.recording?.message || "";
  let tone = "neutral";
  if (state === "done") { label = "文件缺失"; reason = "可重新录制。"; tone = "attention"; }
  else if (state === "running") { tone = "active"; }
  else if (state === "retry") {
    const retryAt = item.recording.next_retry_at;
    if (recordingSettings?.enabled === false) {
      reason = [reason, "自动录制已暂停，可在录制设置中开启。"].filter(Boolean).join(" ");
    } else if (retryAt * 1000 > Date.now()) {
      const time = new Date(retryAt * 1000).toLocaleTimeString("zh-CN", {
        hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23"
      });
      reason = [reason, `预计 ${time} 重试。`].filter(Boolean).join(" ");
    }
  }
  else if (state === "failed" || state === "needs_action") { tone = "attention"; }
  if (xhsLabel) label = xhsLabel;
  if (recordingSettings?.enabled === false && !reason && state !== "running") reason = "自动录制已暂停。";
  info.textContent = label; info.dataset.tone = tone;
  const id = item.item_id, busy = recordRequests.get(id) === "";
  $("record-reason").textContent = recordRequests.get(id) || reason;
  $("record-settings").textContent = xhsLabel ? "小红书账号设置" : "录制设置";
  action.hidden = (xhsLabel && item.recording.reason === "xhs_login") || ["running","pending"].includes(state);
  action.disabled = busy || savingRecording || !recordingSettings?.enabled || recordingSettings.available === false;
  let actionLabel = state ? "重新录制" : "加入录制队列";
  if (state === "retry") actionLabel = "立即重试";
  action.textContent = busy ? "正在提交…" : actionLabel;
}
function playbackQueue() {
  const byId = new Map(items.map(item => [item.item_id, item]));
  return playlistIds.map(id => byId.get(id)).filter(Boolean);
}
function filtered() {
  if (view === "playlist") return playbackQueue();
  const needle = $("query").value.trim().toLocaleLowerCase();
  const membership = $("queue-filter").value, queued = new Set(playlistIds);
  return items.filter(item => (!$("platform").value || item.platform === $("platform").value)
    && (!membership || queued.has(item.item_id) === (membership === "inside"))
    && (view !== "watched" || item.watch_state === "watched")
    && (view !== "local" || available(item).length)
    && (!needle || [title(item), item.author, item.raw_share_text].join(" ").toLocaleLowerCase().includes(needle)));
}
function canPlayInQueue(item) { return item.content_type !== "image_text" && available(item).length > 0; }
function queuePlayback(rows) {
  const video = $("player").querySelector('video[data-queue="true"]');
  const active = video && !video.ended && !video.error && rows.some(item => item.item_id === selected) ? video : null;
  const candidate = rows.find(canPlayInQueue);
  const index = rows.findIndex(item => item.item_id === selected);
  const next = active ? rows.slice(index + 1).find(canPlayInQueue) : candidate;
  return {active, candidate, next};
}
function renderQueueTools(rows, playback) {
  const {active, candidate, next} = playback;
  const connecting = active && !active.hasAttribute("src");
  const command = !active ? "自动连播" : connecting ? "正在连接…" : active.paused ? "恢复连播" : "暂停连播";
  $("queue-command").textContent = command;
  $("queue-play").disabled = connecting || (!active && !candidate);
  $("queue-next").hidden = !active;
  $("queue-next").disabled = !next;
  $("queue-play").classList.toggle("queue-pause", Boolean(active && !active.paused));
  const position = rows.findIndex(item => item.item_id === (active ? selected : candidate?.item_id));
  $("queue-summary").textContent = !rows.length ? "" : position < 0 ? "暂无可连播的视频"
    : `第 ${position + 1} 条 · ${title(rows[position])}`;
  $("queue-auto-add").checked = autoAdd === true;
  $("queue-auto-add").disabled = autoAdd === null || playlistChanging;
}
function renderList() {
  if (playlistDrag.isActive()) return;
  const rows = filtered(), list = $("list");
  $("view-title").textContent = viewLabels[view];
  $("section-title").textContent = view === "playlist" ? "播放队列" : "收藏条目";
  const playlist = view === "playlist", total = playlist ? playlistIds.length : items.length;
  const orderable = playlist && !playlistChanging;
  document.querySelector(".workspace").dataset.page = view;
  list.classList.toggle("collection-grid", !playlist);
  $("source-filter-wrap").hidden = playlist;
  $("queue-filter-wrap").hidden = playlist;
  $("playlist-tools").hidden = !playlist;
  $("item-management").hidden = playlist;
  $("background-settings").hidden = playlist;
  const playback = playlist ? queuePlayback(rows) : null;
  if (playlist) renderQueueTools(rows, playback);
  $("counter").textContent = rows.length === total ? total + " 条" : rows.length + " / " + total + " 条";
  const queued = new Set(playlistIds);
  const snapshot = JSON.stringify([view, selected, orderable, total, items.length,
    playback?.active?.paused, playback?.next?.item_id,
    rows.map(item => [item.item_id, item.platform, title(item), item.author, item.cover_url,
      item.content_type, queued.has(item.item_id), playlist && Boolean(available(item).length)])]);
  if (snapshot === renderedRows) return;
  renderedRows = snapshot;
  const focused = document.activeElement;
  const focusedRow = playlist && list.contains(focused) && focused.closest(".playlist-row");
  list.replaceChildren();
  if (!rows.length) {
    const empty = element("div",undefined,"list-empty");
    const message = total ? "没有符合当前条件的收藏" : playlist ? "还没有加入播放列表的视频" : "还没有收藏记录";
    empty.append(icon(total ? "search" : "shelf"), element("span",message));
    if (items.length) empty.append(button("查看收藏列表", () => {
      $("query").value = ""; $("platform").value = ""; $("queue-filter").value = ""; setView("all");
    }));
    list.append(empty);
  }
  for (const [index, item] of rows.entries()) {
    if (!playlist) {
      const inPlaylist = queued.has(item.item_id);
      list.append(createCollectionCard(item, {
        selected: selected === item.item_id, inPlaylist,
        onSelect: () => selectItem(item.item_id),
        onToggleQueue: () => changePlaylist({action: inPlaylist ? "remove" : "add", item_id:item.item_id})
      }));
      continue;
    }
    const row = button("", () => {
      const entry = items.find(candidate => candidate.item_id === item.item_id);
      if (entry) playPlaylistItem(entry);
    }, "item");
    row.setAttribute("aria-current", String(selected === item.item_id));
    row.dataset.itemId = item.item_id;
    const badge = element("span", undefined, "item-platform");
    badge.dataset.platform = item.platform;
    badge.title = sources[item.platform] || "其他来源";
    badge.append(icon(["douyin","bilibili","xiaohongshu"].includes(item.platform) ? item.platform : "link"));
    row.append(badge);
    const cover = coverUrl(item);
    if (cover) {
      const image = element("img", undefined, "item-cover");
      image.src = cover; image.alt = ""; image.loading = "lazy"; image.decoding = "async";
      image.addEventListener("error", () => { image.remove(); renderedRows = ""; }, {once:true});
      row.append(image);
    }
    row.append(visualLabel(item));
    list.append(playlistRow(item, index, row, orderable, playback));
  }
  if (focusedRow) {
    const selector = focused.matches(".queue-remove") ? ".queue-remove"
      : focused.dataset.direction ? `[data-direction="${focused.dataset.direction}"]:not(:disabled)` : ".item";
    list.querySelector(`.playlist-row[data-item-id="${focusedRow.dataset.itemId}"] ${selector}`)?.focus({preventScroll:true});
  }
}
function playlistRow(item, index, itemButton, orderable, playback) {
  const id = item.item_id;
  const row = element("div", undefined, "playlist-row"); row.dataset.itemId = id;
  const state = playback.active && selected === id ? (playback.active.paused ? "paused" : "playing")
    : playback.next?.item_id === id ? "next" : "";
  row.dataset.queueState = state;
  const status = {playing:"正在播放", paused:"已暂停", next:playback.active ? "下一条" : "待播放"}[state];
  const note = status || (!available(item).length ? "暂无可播放视频" : "");
  if (note) itemButton.querySelector(".item-label").append(element("span", note, "queue-state"));
  const number = element("span", String(index + 1).padStart(2,"0"), "queue-number");
  number.setAttribute("aria-label", `第 ${index + 1} 条`);
  itemButton.querySelector(".item-platform").after(number);
  const handle = element("span", undefined, "playlist-handle");
  handle.append(icon("grip"));
  handle.dataset.dragEnabled = String(orderable);
  handle.title = "拖动调整顺序";
  handle.setAttribute("aria-hidden", "true");
  const order = element("div", undefined, "playlist-order");
  for (const [direction, label, glyph] of [[-1, "上移", "up"], [1, "下移", "down"]]) {
    const control = document.createElement("button");
    control.type = "button"; control.className = "playlist-move"; control.append(icon(glyph));
    control.dataset.direction = direction;
    control.title = label; control.setAttribute("aria-label", label + " " + title(item));
    control.disabled = !orderable || index + direction < 0 || index + direction >= playlistIds.length;
    control.addEventListener("click", () => {
      const ids = [...playlistIds];
      [ids[index], ids[index + direction]] = [ids[index + direction], ids[index]];
      changePlaylist({action:"reorder", item_ids:ids}, id, direction);
    });
    order.append(control);
  }
  const focusAfterRemove = playlistIds[index + 1] ?? playlistIds[index - 1];
  const remove = button("", () => changePlaylist({action:"remove", item_id:id}, focusAfterRemove, "remove"), "queue-remove");
  remove.title = "移出队列，保留收藏";
  remove.setAttribute("aria-label", "移出播放队列：" + title(item));
  remove.append(icon("plus"));
  order.append(remove);
  row.append(handle, itemButton, order);
  return row;
}
function acceptPlaylist(data) {
  playlistIds = data.item_ids;
  if (typeof data.auto_add === "boolean") autoAdd = data.auto_add;
}
async function changePlaylist(values, focusId, direction) {
  if (playlistChanging || playlistDrag.isActive()) return;
  const removedIndex = values.action === "remove" ? playlistIds.indexOf(values.item_id) : -1;
  playlistChanging = true; generation++;
  $("playlist-toggle").disabled = true;
  $("queue-auto-add").disabled = true;
  try {
    const change = values.action === "reorder" ? {...values, expected_item_ids:[...playlistIds]} : values;
    const data = await update("/api/playlist", change);
    acceptPlaylist(data);
    if (values.action === "add") report("已加入播放列表。");
    if (values.action === "remove") report("已从播放列表移除。");
  } catch (error) {
    report(error.message);
    try { acceptPlaylist(await request("/api/playlist")); } catch {}
  } finally {
    playlistChanging = false;
    renderedRows = "";
    if (removedIndex >= 0 && view === "playlist" && selected === values.item_id && !playlistIds.includes(selected)) {
      selectItem(playlistIds[removedIndex] ?? playlistIds[removedIndex - 1] ?? null);
    } else { refilter(); renderDetail(); }
    if (focusId !== undefined) {
      const row = $("list").querySelector(`[data-item-id="${focusId}"]`);
      const control = row?.querySelector(direction === "remove" ? ".queue-remove" : `[data-direction="${direction}"]:not(:disabled)`) || row?.querySelector(".item");
      control?.focus({preventScroll:true});
    } else if (values.action === "remove" && view === "playlist" && !playlistIds.length) {
      $("list").querySelector(".list-empty button")?.focus({preventScroll:true});
    }
  }
}
function stopPlayer(save = true) {
  const video = $("player").querySelector("video");
  if (video) {
    if (save) saveProgress(video);
    video.onplay = null; video.onpause = null; video.onended = null; video.onerror = null; video.pause();
    video.removeAttribute("src"); video.load();
  }
  playingMedia = null; $("player").replaceChildren();
  $("browser-grid").classList.remove("has-player");
}
function saveProgress(video, leaving = false) {
  const item = current();
  if (!item || video.dataset.full !== "true" || video.ended || item.watch_state === "watched" || video.currentTime < 1) return;
  const position = Math.floor(video.currentTime);
  if (position === item.last_position_seconds && item.watch_state === "watching") return;
  const body = {watch_state:"watching",last_position_seconds:position}; Object.assign(item,body);
  request("/api/items/" + item.item_id + "/watch",{method:"POST",keepalive:leaving,headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}).catch(e => report(e.message));
}
function selectItem(id) {
  if (selected !== id) {
    stopPlayer();
    $("item-details").open = false;
    closeItemManagement();
  }
  selected = id;
  renderList(); renderDetail();
}
function closeItemManagement() {
  $("item-management").open = false;
  $("nas-playback").open = false;
  $("edit").open = false;
  clearNasShare();
}
function clearNasShare() {
  $("nas-share-url").value = "";
  $("nas-share-code").value = "";
  $("nas-share-status").textContent = "";
}
function renderNasShare(item) {
  const files = bindable(item);
  const select = $("nas-media");
  const keys = files.map(file => file.media_id).join(",");
  if (select.dataset.mediaIds !== keys) {
    const previous = select.value;
    select.replaceChildren(...files.map(file => {
      const filename = file.relative_path?.split(/[\\/]/).pop();
      const label = filename || ((file.coverage === "full" ? "完整版" : "片段") + " · " + file.media_id);
      return new Option(label, String(file.media_id));
    }));
    if (files.some(file => String(file.media_id) === previous)) select.value = previous;
    else clearNasShare();
    select.dataset.mediaIds = keys;
  }
  $("nas-playback").hidden = !files.length;
  $("nas-media-label").hidden = files.length < 2;
  const file = files.find(entry => String(entry.media_id) === select.value);
  const busy = pendingNasShares.has(select.value);
  $("nas-share-save").disabled = !file || busy;
  $("nas-share-url").disabled = busy;
  $("nas-share-code").disabled = busy;
  $("nas-share-save").textContent = busy ? "正在核对文件…" : file?.nas_bound ? "验证并更换分享" : "验证并绑定";
}
$("nas-media").addEventListener("change", () => {
  clearNasShare();
  if (current()) renderNasShare(current());
});
$("nas-share-form").addEventListener("submit", async event => {
  event.preventDefault();
  const id = $("nas-media").value;
  const item = current();
  if (!item || !bindable(item).some(file => String(file.media_id) === id) || pendingNasShares.has(id)) return;
  const values = {share_url:$("nas-share-url").value.trim(), code:$("nas-share-code").value.trim()};
  pendingNasShares.add(id);
  renderNasShare(item);
  $("nas-share-status").textContent = "正在通过绿联核对所选视频，请稍候。";
  try {
    await update("/api/media/" + id + "/nas-share", values);
    if (selected === item.item_id && $("nas-media").value === id) {
      clearNasShare();
      const file = current()?.media.find(entry => String(entry.media_id) === id);
      if (file) Object.assign(file, {nas_bound:true, available:true, playback_source:"nas", play_url:"/api/nas-play/" + id});
      $("nas-share-status").textContent = "已绑定，电脑和手机现在都可以从绿联播放。";
    }
  } catch (error) {
    if (selected === item.item_id && $("nas-media").value === id) $("nas-share-status").textContent = error.message;
  } finally {
    pendingNasShares.delete(id);
    if (current()) renderNasShare(current());
  }
});
function originalAction(item) {
  const link = safeUrl(item.source_url || item.original_url);
  if (!link) return null;
  const a = element("a","打开原作","button"); a.href = link.href; a.target = "_blank"; a.rel = "noopener noreferrer";
  return a;
}
function openEmbed(item) {
  const embed = safeUrl(item.embed_url);
  if (!embed || embed.origin !== "https://player.bilibili.com") return false;
  stopPlayer(); const frame = document.createElement("iframe"); frame.src = embed.href;
  frame.title = title(item); frame.allow = "autoplay; fullscreen; picture-in-picture"; frame.allowFullscreen = true;
  $("player").append(frame);
  $("browser-grid").classList.add("has-player");
  renderList();
  report("");
  return true;
}
function renderDetail() {
  const item = current();
  $("empty").hidden = items.length > 0 || view === "playlist"; $("detail").hidden = !item; $("viewer").hidden = !item;
  $("browser-grid").classList.toggle("has-local-video", Boolean(item && available(item).length));
  $("browser-grid").classList.toggle("has-detail", !!item);
  if (!item) return;
  renderNasShare(item);
  $("source").textContent = [sources[item.platform], item.selected_part > 1 ? `第 ${item.selected_part} 集` : "",
    item.content_type === "image_text" ? "图文" : ""].filter(Boolean).join(" · ");
  $("source").hidden = !$("source").textContent;
  $("title").textContent = title(item);
  $("detail-author").textContent = item.author || "";
  $("detail-author").hidden = !item.author;
  if (!$("edit").open) { $("kind").value = item.content_type || "unknown"; $("source-url").value = item.source_url || ""; $("edit-status").textContent = ""; }
  $("actions").replaceChildren(); $("detail-actions").replaceChildren(); $("files").replaceChildren();
  const full = fullFile(item), clip = available(item).find(file => file.coverage === "clip");
  const addToPlaylist = $("playlist-toggle"), inPlaylist = playlistIds.includes(item.item_id);
  addToPlaylist.textContent = inPlaylist ? "从播放列表移除" : "加入播放列表";
  addToPlaylist.setAttribute("aria-pressed", String(inPlaylist));
  addToPlaylist.hidden = !inPlaylist && item.content_type === "image_text";
  addToPlaylist.disabled = playlistChanging;
  renderRecordingItem(item);
  if (view !== "playlist") {
    const file = full || clip;
    if (file) {
      const location = file.playback_source === "nas" ? " NAS " : "本地";
      $("actions").append(button("播放" + location + (full ? "完整版" : "片段"), () => playFile(item,file),"primary"));
    }
  }
  const embed = safeUrl(item.embed_url);
  if (embed && embed.origin === "https://player.bilibili.com") {
    (full ? $("detail-actions") : $("actions")).append(button("在这里看 B 站", () => openEmbed(item), full || clip ? "" : "primary"));
  }
  const a = originalAction(item);
  if (a) (full ? $("detail-actions") : $("actions")).append(a);
  const primary = full || clip;
  const files = (item.media || []).filter(file => file.nas_number || file !== primary);
  $("media-wrap").hidden = !files.length;
  files.forEach(file => {
    const row = element("div",undefined,"file-row");
    const kind = file.coverage === "full" ? "完整版" : "片段";
    if (file === primary) row.append(element("span",kind));
    else {
      const b = button("播放" + kind,() => playFile(item,file));
      b.disabled = file.available === false; row.append(b);
    }
    if (file.nas_number) row.append(element("code","NAS 编号 " + file.nas_number,"nas-number"));
    if (file.available === false) row.append(element("small",file.playback_source === "nas" ? "等待验证绿联分享" : "文件缺失"));
    else if (files.length > 1) row.append(element("small", (file.byte_size / 1048576).toFixed(1) + " MB"));
    $("files").append(row);
  });
  $("watched").textContent = item.watch_state === "watched" ? "标为未看" : "标为看过";
}
async function watch(item, state, position) {
  const value = {watch_state:state};
  if (Number.isFinite(position)) value.last_position_seconds = Math.floor(position);
  await update("/api/items/" + item.item_id + "/watch",value);
  Object.assign(item,value);
}
async function playFile(item,file,queued = view === "playlist") {
  stopPlayer(); const video = document.createElement("video");
  video.controls = true; video.playsInline = true; video.preload = "metadata";
  const poster = coverUrl(item);
  if (poster) video.poster = poster;
  playingMedia = file.media_id; $("player").append(video);
  video.dataset.queue = String(queued);
  $("browser-grid").classList.add("has-player");
  report("");
  if (file.coverage === "full") {
    video.dataset.full = "true";
    if (!queued) video.onloadedmetadata = () => {
      const position = item.last_position_seconds;
      if (item.watch_state !== "watched" && position > 0 && position < video.duration - 1) video.currentTime = position;
    };
  }
  video.onplay = renderList;
  video.onpause = () => { saveProgress(video); renderList(); };
  video.onended = () => advance(true, file.coverage === "full", video).catch(e => report(e.message));
  video.onerror = () => {
    const message = file.playback_source === "nas" ? "绿联视频播放中断，请重新点播放。"
      : "浏览器无法播放这份文件。可以打开原作，或关联浏览器支持的视频。";
    renderList(); report(message);
  };
  if (file.playback_source === "nas") {
    const status = element("p", file.nas_first_check ? "首次从 NAS 播放这部旧片，正在核对文件内容…" : "正在连接绿联 NAS…", "player-status");
    $("player").prepend(status); video.hidden = true; renderList();
    try {
      const result = await request("/api/nas-play/" + file.media_id);
      if (!video.isConnected) return;
      const source = new URL(result.url);
      if (source.protocol !== "https:" || !/^s\d+\.ugreen\.cloud$/.test(source.hostname) ||
          source.port || source.username || source.password) throw new Error("绿联返回的播放地址无效。");
      video.src = source.href; video.hidden = false; status.remove();
    } catch (error) {
      if (!video.isConnected) return;
      video.remove(); playingMedia = null;
      status.textContent = error instanceof TypeError ? "暂时无法连接绿联，请重新点播放。" : error.message;
      renderList();
      return;
    }
  } else {
    video.src = "/api/media/" + file.media_id;
  }
  renderList();
  video.play().catch(() => { if (video.isConnected && !video.error) report("点击播放器中的播放按钮即可开始。"); });
}
function playPlaylistItem(item) {
  selectItem(item.item_id);
  const file = fullFile(item) || available(item)[0];
  const video = $("player").querySelector("video");
  if (file && playingMedia === file.media_id && video?.dataset.queue === "true" && !video.ended && !video.error) {
    if (!video.hasAttribute("src")) return;
    video.play().catch(() => report("点击播放器中的播放按钮即可开始。"));
    renderList();
  } else if (file) playFile(item, file, true);
  else if (item.media?.some(file => file.playback_source === "nas")) report("等待绿联验证这份视频，可在收藏详情中查看。");
  else if (!openEmbed(item)) report("这条视频暂无可播放文件，可打开原作。");
}
async function advance(automatic, markWatched = true, player = null) {
  const item = current(); if (!item) return;
  if (markWatched) {
    try { await watch(item,"watched",0); }
    catch (error) { if (!automatic) throw error; }
  }
  if (selected !== item.item_id || (player && player.parentNode !== $("player"))) return;
  const inPlaylist = automatic ? player?.dataset.queue === "true" : view === "playlist";
  const rows = inPlaylist ? playbackQueue() : automatic ? [] : filtered();
  const index = rows.findIndex(x => x.item_id === item.item_id);
  const next = index < 0 ? undefined : rows.slice(index + 1).find(x =>
    inPlaylist ? canPlayInQueue(x) : x.content_type !== "image_text");
  if (!next) { renderList(); renderDetail(); report("播放结束。"); return; }
  if (inPlaylist) { playPlaylistItem(next); return; }
  selectItem(next.item_id);
  report("已切换到下一条收藏。");
}
async function load() {
  if (playlistDrag.isActive() || playlistChanging) return;
  const ticket = ++generation;
  const [data, playlist] = await Promise.all([request("/api/items"), request("/api/playlist")]);
  if (ticket !== generation || playlistDrag.isActive() || playlistChanging) return;
  items = data.items.sort((a,b) => b.created_at - a.created_at || b.item_id - a.item_id);
  acceptPlaylist(playlist);
  const rows = filtered();
  if (!current() || (!rows.some(x => x.item_id === selected) && !playingMedia && !$("player").firstChild))
    selectItem(rows.length ? rows[0].item_id : null);
  else { renderList(); renderDetail(); }
}
async function openCollector() {
  if ($("collect").disabled) return;
  $("collect").disabled = true;
  try {
    const result = await update("/api/collection-entry",{}); const url = safeUrl(result.url);
    if (!url) throw new Error("收件箱地址无效。");
    if (window.chrome?.webview) {
      const link = document.createElement("a"); link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer";
      document.body.append(link); link.click(); link.remove();
    } else {
      const tab = window.open(url.href, "_blank");
      if (tab) tab.opener = null;
      else location.assign(url.href);
    }
  } catch (e) { report(e.message); }
  finally { $("collect").disabled = false; }
}
function refilter() {
  const rows = filtered();
  if (!rows.some(item => item.item_id === selected)) selectItem(rows[0]?.item_id ?? null);
  else renderList();
}
$("query").oninput = refilter; $("platform").onchange = refilter; $("queue-filter").onchange = refilter;
function setView(nextView) {
  const enterQueue = nextView === "playlist" && view !== "playlist" && !$("player").firstChild;
  if (nextView !== view) {
    closeItemManagement();
    $("item-details").open = false;
    $("background-settings").open = false;
  }
  view = nextView;
  for (const b of $("tabs").querySelectorAll("[data-view]")) b.setAttribute("aria-pressed",String(b.dataset.view === view));
  if (enterQueue) {
    const rows = playbackQueue();
    selectItem((queuePlayback(rows).candidate || rows[0])?.item_id ?? null);
  } else { refilter(); renderDetail(); }
}
$("queue-play").onclick = () => {
  const {active, candidate} = queuePlayback(playbackQueue());
  if (!active) {
    if (candidate) playPlaylistItem(candidate);
  } else if (active.paused) {
    active.play().catch(() => report("点击播放器中的播放按钮即可开始。"));
  } else {
    active.pause();
  }
};
$("queue-next").onclick = () => {
  const {active, next} = queuePlayback(playbackQueue());
  if (active && next) playPlaylistItem(next);
};
$("queue-auto-add").onchange = () => changePlaylist({action:"set_auto_add", enabled:$("queue-auto-add").checked});
$("tabs").addEventListener("click",event => {
  const target = event.target.closest("[data-view]"); if (target) setView(target.dataset.view);
});
$("playlist-toggle").onclick = () => {
  const item = current();
  if (item) changePlaylist({action:playlistIds.includes(item.item_id) ? "remove" : "add", item_id:item.item_id});
};
const playlistDrag = createPlaylistDrag($("list"), ids => changePlaylist({action:"reorder",item_ids:ids}), () => !playlistChanging);
document.addEventListener("keydown",event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k" && !document.querySelector("dialog[open]")) {
    event.preventDefault();
    if (view === "playlist") setView("all");
    $("query").focus(); $("query").select();
  }
});
$("preview-sample").onclick = () => {
  $("sample-dialog").showModal();
  const sample = $("sample-video"); sample.currentTime = 0;
  sample.play().catch(() => report("可以使用播放器中的播放按钮试播。"));
};
$("close-sample").onclick = () => $("sample-dialog").close();
$("sample-dialog").addEventListener("close",() => $("sample-video").pause());
$("sync").onclick = async () => {
  $("sync").disabled = true; report("正在同步…");
  try { const result = await update("/api/sync",{}); await load(); report("同步完成 · 本次接收 " + result.imported + " 条"); }
  catch (e) { report("同步失败 · " + e.message); } finally { $("sync").disabled = false; }
};
$("collect").onclick = openCollector;
$("recording-toggle").onclick = async () => {
  if (!recordingSettings || savingRecording) return;
  const enabled = !recordingSettings.enabled;
  recordingVersion++; savingRecording = true; recordingError = ""; renderRecordingSettings();
  try {
    const data = await update("/api/recording",{enabled});
    recordingSettings = typeof data.enabled === "boolean" ? {...recordingSettings,...data} : await request("/api/recording");
  } catch (error) {
    recordingError = "录制设置未能更新 · " + error.message;
  } finally {
    savingRecording = false; renderRecordingSettings();
  }
};
function openRecordingSettings() {
  if (view === "playlist") setView("all");
  $("background-settings").open = true;
  $("recording-heading").scrollIntoView({block:"center"});
  $("recording-toggle").focus({preventScroll:true});
}
$("record-settings").onclick = () => {
  const recording = current()?.recording;
  if (recording?.state !== "needs_action" || !xhsActionLabels[recording.reason]) return openRecordingSettings();
  $("background-settings").open = true;
  $("xhs-session-heading").scrollIntoView({block:"center"});
  const action = $("xhs-session-open");
  if (!action.disabled) action.focus({preventScroll:true});
};
$("background-settings").addEventListener("toggle", () => {
  if ($("background-settings").open) refreshXhsSession();
});
window.addEventListener("focus", () => {
  if ($("background-settings").open) refreshXhsSession();
});
$("sidebar-record-settings").onclick = openRecordingSettings;
$("record-item").onclick = async () => {
  const item = current();
  if (!item || $("record-item").hidden || $("record-item").disabled) return;
  const id = item.item_id;
  recordRequests.set(id,""); renderRecordingItem(item);
  try {
    await update("/api/items/" + id + "/record",{});
    recordRequests.delete(id); await load();
  } catch (error) {
    recordRequests.set(id,"提交录制任务失败 · " + error.message);
  } finally {
    if (current()?.item_id === id) renderRecordingItem(current());
  }
};
$("watched").onclick = async () => {
  const item = current(); if (!item) return;
  try { await watch(item,item.watch_state === "watched" ? "unwatched" : "watched",0); refilter(); renderDetail(); }
  catch (e) { report(e.message); }
};
$("next").onclick = () => advance(false).catch(e => report(e.message));
$("delete-item").onclick = () => {
  const item = current();
  if (!item) return;
  deleteTargetId = item.item_id;
  $("delete-title").textContent = title(item);
  $("delete-error").textContent = "";
  $("delete-dialog").showModal();
};
$("cancel-delete").onclick = () => $("delete-dialog").close();
$("delete-dialog").oncancel = event => {
  if ($("confirm-delete").disabled) event.preventDefault();
};
$("confirm-delete").onclick = async () => {
  const id = deleteTargetId;
  if (!$("delete-dialog").open || id === null || $("confirm-delete").disabled) return;
  $("confirm-delete").disabled = $("cancel-delete").disabled = true;
  $("delete-error").textContent = "";
  try {
    if (selected === id) stopPlayer(false);
    const result = await update("/api/items/" + id + "/delete", {});
    // A list fetched before this commit must not restore the deleted row.
    generation++;
    const index = filtered().findIndex(item => item.item_id === id);
    items = items.filter(item => item.item_id !== id);
    playlistIds = playlistIds.filter(itemId => itemId !== id);
    $("delete-dialog").close();
    if (selected === id) {
      const rows = filtered();
      selectItem((rows[index] || rows[rows.length - 1])?.item_id ?? null);
    } else {
      renderList(); renderDetail();
    }
    const focusTarget = $("list").querySelector("[aria-current=true], .list-empty button") || $("collect");
    focusTarget.focus({preventScroll: true});
    const messages = ["已删除收藏。"];
    if (result.pending) messages.push(`${result.pending} 个本地文件等待后台清理。`);
    if (result.protected) messages.push(`${result.protected} 个文件无法确认归属，已保留。`);
    report(messages.join(" "));
  } catch (error) {
    $("delete-error").textContent = "删除未完成 · " + error.message;
  } finally {
    $("confirm-delete").disabled = $("cancel-delete").disabled = false;
  }
};
$("cancel").onclick = () => $("import-dialog").close();
$("import-media").onclick = () => {
  $("import-form").reset(); $("import-status").textContent = ""; $("import-dialog").showModal();
};
$("edit-form").onsubmit = async event => {
  event.preventDefault(); const item = current(); if (!item) return;
  const value = {content_type:$("kind").value}; const url = $("source-url").value.trim();
  if (url) value.source_url = url;
  try { await update("/api/items/" + item.item_id + "/details",value); $("edit").open = false; await load(); report("已保存作品信息。"); }
  catch (e) { $("edit-status").textContent = e.message; }
};
$("import-form").onsubmit = async event => {
  event.preventDefault(); const file = $("file").files[0], item = current(); if (!file || !item) return;
  $("do-import").disabled = true; $("cancel").disabled = true; $("import-status").textContent = "正在保存视频…";
  try {
    await request("/api/items/" + item.item_id + "/import",{method:"POST",headers:{"X-File-Name":encodeURIComponent(file.name),"X-Coverage":$("coverage").value,"Content-Type":"application/octet-stream"},body:file});
    await load(); $("import-dialog").close(); report("已关联本地文件。");
  } catch (e) { $("import-status").textContent = e.message; }
  finally { $("do-import").disabled = false; $("cancel").disabled = false; }
};
load().catch(e => report(e.message));
async function checkHealth() {
  const warning = $("sync-warning");
  try { const health = await request("/health"); warning.hidden = !health.sync_error; warning.textContent = health.sync_error ? "收件箱同步暂停 · " + health.sync_error : ""; }
  catch { warning.hidden = false; warning.textContent = "暂时无法连接本机收藏库，请重新打开片单。"; }
  $("health-dot").dataset.failed = String(!warning.hidden);
}
checkHealth();
refreshRecordingSettings();
refreshXhsSession();
refreshNasSync();
setInterval(() => {
  const video = $("player").querySelector("video"); if (video && !video.paused) saveProgress(video);
  if (!document.hidden && !$("import-dialog").open) {
    load().catch(e => report(e.message)); checkHealth(); refreshRecordingSettings(); refreshNasSync(); refreshXhsSession();
  }
},12000);
window.addEventListener("pagehide",() => { const v = $("player").querySelector("video"); if (v) saveProgress(v,true); });
