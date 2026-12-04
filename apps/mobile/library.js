"use strict";

const phoneLibrary = (() => {
  const field = id => document.getElementById(id);
  const headers = {"X-Library-Request":"1"};
  const platforms = {douyin:"抖音", bilibili:"B 站", xiaohongshu:"小红书", local:"本地"};
  let authenticated = false, snapshot = 0, pairingKey = "", pairing = null;
  let importId = "", transfer = null;
  let playingItem = null, playingMedia = null;
  let nasOnly = false, connectingNas = false, playbackRequest = 0;
  let items = [], order = [], view = "collect", changing = false;
  let queuedPlayback = false, fullPlayback = false, lastSaved = -1, renderKey = "";
  const video = field("phone-video");
  const writes = new Map();
  const apiOptions = {mode:"same-origin", credentials:"same-origin", cache:"no-store", redirect:"error", referrerPolicy:"same-origin"};

  function progress(state, force = false) {
    const item = items.find(row => row.item_id === playingItem);
    if (!item || !fullPlayback || !authenticated) return;
    const position = state === "watched" ? 0 : Math.floor(video.currentTime);
    if (state === "watching" && (!Number.isFinite(position) || position < 1 || video.ended ||
        item.watch_state === "watched" || position === lastSaved || (!force && lastSaved >= 0 && Math.abs(position - lastSaved) < 8))) return;
    lastSaved = position;
    const body = {watch_state:state, last_position_seconds:position};
    Object.assign(item, body);
    const id = item.item_id;
    const save = async () => {
      if (!authenticated) return;
      const result = await fetch("/v1/mobile/items/" + id + "/watch", {...apiOptions, method:"POST", keepalive:true,
        headers:{...headers,"Content-Type":"application/json"}, body:JSON.stringify(body)});
      if (!result.ok) throw new Error("观看进度暂未同步。");
    };
    const pending = (writes.get(id) || Promise.resolve()).then(save).catch(() => {
      if (playingItem === id) {
        field("player-status").textContent = "观看进度暂未同步。";
        if (lastSaved === position) lastSaved = -1;
      }
    }).finally(() => { if (writes.get(id) === pending) writes.delete(id); });
    writes.set(id, pending);
  }

  function closePlayer() {
    playbackRequest++;
    progress("watching", true);
    playingItem = playingMedia = null;
    connectingNas = false;
    queuedPlayback = fullPlayback = false;
    lastSaved = -1;
    video.onloadedmetadata = null;
    if (video.hasAttribute("src")) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
    field("phone-player").hidden = true;
    field("now-playing").textContent = field("player-status").textContent = "";
    renderQueueControls();
  }

  function clearLibrary() {
    snapshot++;
    authenticated = false;
    if (transfer) transfer.abort();
    field("library-content").hidden = true;
    renderFolderShare(null);
    field("phone-items").replaceChildren();
    field("queue-items").replaceChildren();
    items = []; order = []; renderKey = "";
    field("library-status").textContent = "";
    field("library-count").textContent = "";
    field("file-name").textContent = field("upload-status").textContent = "";
    field("file-choice").hidden = field("upload-progress").hidden = true;
    field("import-file").value = "";
    importId = "";
    closePlayer();
  }

  function renderFolderShare(share) {
    const panel = field("folder-share"), date = field("folder-share-date"), status = field("folder-share-status");
    panel.hidden = !share;
    if (!share) panel.open = false;
    let display = share ? "日期未记录" : "";
    let note = "";
    const iso = share?.expires_on;
    if (typeof iso === "string" && /^\d{4}-\d{2}-\d{2}$/.test(iso)) {
      const end = new Date(iso + "T00:00:00Z");
      if (Number.isFinite(end.getTime()) && end.toISOString().slice(0, 10) === iso) {
        const day = 86400000;
        // Compare calendar days in the NAS's China time zone. Keep the recorded date as written.
        const daysLeft = end.getTime() / day - Math.floor((Date.now() + 8 * 3600000) / day);
        display = (share.estimated ? "预计 " : "") + iso.slice(0, 4) + "年" + Number(iso.slice(5, 7)) + "月" + Number(iso.slice(8)) + "日";
        if (daysLeft < 0) note = share.estimated ? "已过预计日期" : "已到期";
        else if (daysLeft === 0) note = "今天到期";
        else if (daysLeft <= 3) note = "还剩 " + daysLeft + " 天";
      }
    }
    if (share?.needs_renewal) note = "分享需更新";
    date.textContent = display;
    status.textContent = note;
    status.hidden = !note;
  }

  function notice(text, pair = false) {
    field("library-locked").hidden = false;
    field("library-notice").textContent = text;
    field("library-pair").hidden = !pair;
  }

  function unpaired() {
    clearLibrary();
    notice("请扫描电脑端「手机配对」里的二维码，连接后即可导入和播放视频。", true);
    showPair(!field("pair-panel").hidden);
  }

  function setView(next, remember = true) {
    view = next;
    field("collect-view").hidden = view !== "collect";
    field("library-view").hidden = view === "collect";
    field("favorites-pane").hidden = view !== "library";
    field("playlist-pane").hidden = view !== "playlist";
    field("library-title").textContent = view === "playlist" ? "播放列表" : "我的收藏";
    for (const page of ["library","playlist","collect"]) {
      field("show-" + page).setAttribute("aria-pressed", String(view === page));
    }
    if (remember) try { localStorage.setItem("video-library.mobile-view", view); } catch {}
    renderQueueControls();
  }

  function open(next) {
    setView(next);
    if (next !== "collect") refresh();
  }

  async function exchange(key) {
    const result = await fetch("/v1/mobile/session", {
      method:"POST", mode:"same-origin", credentials:"same-origin", cache:"no-store", redirect:"error",
      referrerPolicy:"same-origin",
      headers:{...headers, Authorization:"Bearer " + key}
    });
    if (result.status === 401) throw new Error("配对码已失效。请重新扫描电脑端的配对码。");
    if (result.status === 403) throw new Error("浏览器未通过连接检查。请用 Safari 或 Chrome 重新打开配对链接。");
    if (!result.ok) throw new Error("无法连接收藏库。请检查手机与电脑的网络后点刷新。");
    if (key !== pairingKey) return;
    pairingKey = "";
    const url = new URL(location.href);
    if (new URLSearchParams(url.hash.slice(1)).get("library") === key) history.replaceState(null, "", url.pathname + url.search);
  }

  async function connect(key, showLibrary) {
    if (key !== pairingKey) pairing = null;
    pairingKey = key;
    setView(showLibrary ? "library" : "collect");
    await refresh();
  }

  function restoreView(hasShare) {
    let saved;
    try { saved = localStorage.getItem("video-library.mobile-view"); } catch {}
    const preferred = ["library","playlist","collect"].includes(saved) ? saved : "library";
    setView(hasShare ? "collect" : preferred, false);
    refresh();
  }

  async function play(item, file, fromQueue) {
    const reuse = playingMedia === file.media_id && video.hasAttribute("src") && !video.ended && !video.error;
    if (!reuse) {
      closePlayer();
      playingItem = item.item_id;
      playingMedia = file.media_id;
      queuedPlayback = fromQueue;
      let url = file.play_url;
      if (nasOnly) {
        const request = playbackRequest;
        connectingNas = true;
        field("phone-player").hidden = false;
        field("now-playing").textContent = item.title || "未命名视频";
        field("player-status").textContent = "正在连接绿联…";
        field("phone-player").scrollIntoView({block:"nearest"});
        renderQueueControls();
        try {
          const result = await fetch(url, {...apiOptions, headers});
          const data = await result.json();
          if (request !== playbackRequest) return;
          if (!result.ok) throw new Error(data.message || "暂时无法连接绿联，请重试。");
          const source = new URL(data.url);
          if (source.protocol !== "https:" || !/^s[0-9]+\.ugreen\.cloud$/.test(source.hostname) ||
              source.username || source.password || source.port) throw new Error("绿联返回的播放地址无效。");
          url = source.href;
        } catch (error) {
          if (request !== playbackRequest) return;
          connectingNas = queuedPlayback = false;
          playingItem = playingMedia = null;
          field("player-status").textContent = error instanceof TypeError ? "连接中断，请稍后重新点播放。" : error.message;
          renderQueueControls();
          return;
        }
        connectingNas = false;
      }
      fullPlayback = file.coverage === "full";
      video.onloadedmetadata = () => {
        const position = item.last_position_seconds;
        if (!queuedPlayback && fullPlayback && item.watch_state === "watching" && position > 0 && position < video.duration - 1) video.currentTime = position;
      };
      const cover = "/v1/mobile/covers/" + item.item_id;
      if (item.cover_url === cover) video.poster = cover;
      else video.removeAttribute("poster");
      video.src = url;
    } else if (fromQueue && !queuedPlayback) {
      progress("watching", true);
      video.currentTime = 0;
      lastSaved = -1;
    }
    queuedPlayback = fromQueue;
    field("phone-player").hidden = false;
    field("now-playing").textContent = item.title || "未命名视频";
    field("player-status").textContent = nasOnly ? "绿联 NAS 播放" : "";
    renderQueueControls();
    video.play().catch(() => {
      if (video.error || playingMedia !== file.media_id) return;
      field("player-status").textContent = "点播放器上的播放键开始。";
    });
    field("phone-player").scrollIntoView({block:"nearest"});
  }

  function playable(item) {
    return (item.media || []).filter(file => file.available !== false && Number.isSafeInteger(file.media_id)
      && file.play_url === (nasOnly ? "/v1/mobile/nas-play/" : "/v1/mobile/media/") + file.media_id);
  }
  function orderedItems() {
    const byId = new Map(items.map(item => [item.item_id,item]));
    return order.map(id => byId.get(id)).filter(Boolean);
  }
  function firstPlayable() {
    return orderedItems().find(item => playable(item).length);
  }
  function renderQueueControls() {
    const current = queuedPlayback && order.includes(playingItem) && !video.ended && !video.error;
    const first = firstPlayable();
    const index = order.indexOf(current ? playingItem : first?.item_id);
    field("queue-play").disabled = (connectingNas && queuedPlayback) || (!current && !first);
    field("choose-file").hidden = nasOnly || !authenticated || view !== "library";
    field("queue-play").textContent = current ? (connectingNas ? "正在连接…" : video.paused ? "恢复连播" : "暂停连播") : "自动连播";
    field("queue-summary").textContent = index >= 0 ? "第 " + (index+1) + " 条，共 " + order.length + " 条"
      : order.length ? "正在等待视频保存" : "";
    field("library-count").textContent = authenticated ? (view === "playlist" ? order.length : items.length) + " 条" : "";
    for (const row of field("queue-items").children) {
      row.toggleAttribute("data-playing", Boolean(current && Number(row.dataset.itemId) === playingItem));
    }
  }

  function action(text, style, onClick, label) {
    const button = document.createElement("button");
    button.type = "button"; button.className = style; button.textContent = text;
    if (label) button.setAttribute("aria-label", label);
    button.addEventListener("click", onClick);
    return button;
  }

  async function requestRecording(item, button) {
    if (!authenticated || button.disabled) return;
    button.disabled = true;
    try {
      const result = await fetch("/v1/mobile/items/" + item.item_id + "/record", {...apiOptions, method:"POST",
        headers:{...headers, "Content-Type":"application/json"}, body:"{}"});
      if (result.status === 401) { unpaired(); return; }
      const data = await result.json();
      if (!result.ok) throw new Error(data.message || "提交录制失败。");
      button.textContent = "已排队";
      await refresh();
    } catch (error) {
      field("library-status").textContent = error instanceof TypeError ? "连接中断，请重试。" : error.message;
      button.disabled = false;
    }
  }

  function appendFavoriteDetails(row, item) {
    const files = item.nas_files || [];
    const retryable = ["retry", "failed", "needs_action", "cancelled"].includes(item.recording_state);
    if (!files.length && !retryable) return;
    const details = document.createElement("details"), summary = document.createElement("summary");
    details.className = "favorite-details";
    summary.textContent = "详情";
    details.append(summary);
    for (const file of files) {
      const line = document.createElement("p"), value = document.createElement("code");
      line.append(files.length === 1 ? "NAS 编号 " : (file.coverage === "clip" ? "片段编号 " : "完整版编号 "));
      value.textContent = file.nas_number;
      line.append(value); details.append(line);
    }
    if (retryable) {
      const button = action(item.recording_state === "retry" ? "立即重试" : "重新保存 / 录制", "text-button",
        () => requestRecording(item, button));
      details.append(button);
    }
    row.append(details);
  }

  function itemRow(item, inQueueView) {
    const row = document.createElement("li");
    row.className = "phone-item";
    row.dataset.itemId = String(item.item_id);
    const heading = document.createElement("div"), badge = document.createElement("span");
    heading.className = "phone-item-heading";
    badge.className = "item-platform"; badge.dataset.platform = item.platform;
    badge.title = platforms[item.platform] || "其他来源";
    const svgNamespace = "http://www.w3.org/2000/svg";
    const logo = document.createElementNS(svgNamespace, "svg"), use = document.createElementNS(svgNamespace, "use");
    logo.setAttribute("viewBox", "0 0 24 24");
    logo.setAttribute("aria-hidden", "true");
    logo.setAttribute("fill", "none");
    logo.setAttribute("stroke", "currentColor");
    logo.setAttribute("stroke-width", "1.7");
    logo.setAttribute("stroke-linecap", "round");
    logo.setAttribute("stroke-linejoin", "round");
    const icon = ["douyin","bilibili","xiaohongshu"].includes(item.platform) ? item.platform : "link";
    use.setAttribute("href", "/mobile/platforms.svg#" + icon);
    logo.append(use); badge.append(logo); heading.append(badge);
    const cover = "/v1/mobile/covers/" + item.item_id;
    if (item.cover_url === cover) {
      const image = document.createElement("img");
      image.className = "item-cover"; image.src = cover; image.alt = "";
      image.loading = "lazy"; image.decoding = "async";
      image.addEventListener("error", () => image.remove(), {once:true});
      heading.append(image);
    }
    const label = document.createElement("div"), title = document.createElement("h2");
    label.className = "item-label";
    title.textContent = item.title || "未命名视频";
    label.append(title);
    if (item.author) {
      const author = document.createElement("p");
      author.className = "item-author"; author.textContent = item.author; label.append(author);
    }
    heading.append(label); row.append(heading);

    const controls = document.createElement("div");
    controls.className = "phone-item-actions";
    let clip = 0, full = 0;
    for (const file of playable(item)) {
      const isClip = file.coverage === "clip";
      const number = isClip ? ++clip : ++full;
      controls.append(action((isClip ? "播放片段" : "播放") + (number > 1 ? " " + number : ""),
        "play-action", () => play(item, file, inQueueView)));
    }
    if (!controls.childElementCount) {
      const status = document.createElement("span");
      status.className = "file-status";
      const labels = {running:"保存中", retry:"等待重试", needs_action:"需在电脑处理", failed:"保存失败"};
      status.textContent = item.content_type === "image_text" ? "图文" : item.nas_share_needs_renewal ? "等待更新绿联目录分享" :
        item.nas_auto_pending ? "正在同步到绿联…" : item.nas_unbound ? "待绑定 NAS 播放" : labels[item.recording_state] || "待保存";
      controls.append(status);
    }
    const id = item.item_id, index = order.indexOf(id);
    if (inQueueView) {
      for (const [step, name] of [[-1,"上移"],[1,"下移"]]) {
        const button = action(step === -1 ? "↑" : "↓", step === -1 ? "queue-up" : "queue-down", () => {
          const position = order.indexOf(id), next = position + step;
          if (position < 0 || next < 0 || next >= order.length) return;
          const ids = [...order];
          [ids[position],ids[next]] = [ids[next],ids[position]];
          changeQueue({action:"reorder", item_ids:ids, expected_item_ids:[...order]});
        }, name + " " + title.textContent);
        button.disabled = index + step < 0 || index + step >= order.length;
        controls.append(button);
      }
    }
    if (item.content_type !== "image_text") {
      const member = index >= 0;
      const toggle = action(inQueueView ? "移出" : member ? "已入队" : "加入队列", "queue-membership",
        () => changeQueue({action:member ? "remove" : "add", item_id:id}),
        (member ? "移出队列 " : "加入队列 ") + title.textContent);
      toggle.setAttribute("aria-pressed", String(member));
      controls.append(toggle);
    }
    row.append(controls);
    if (!inQueueView) appendFavoriteDetails(row, item);
    return row;
  }

  function renderItems() {
    const key = JSON.stringify([items,order]);
    if (renderKey !== key) {
      renderKey = key;
      const favorites = field("phone-items");
      const expanded = new Set([...favorites.querySelectorAll(".favorite-details[open]")]
        .map(detail => detail.closest("li").dataset.itemId));
      favorites.replaceChildren(...items.map(item => itemRow(item,false)));
      for (const detail of favorites.querySelectorAll(".favorite-details")) {
        detail.open = expanded.has(detail.closest("li").dataset.itemId);
      }
      field("queue-items").replaceChildren(...orderedItems().map(item => itemRow(item,true)));
      field("favorites-empty").hidden = Boolean(items.length);
      field("playlist-empty").hidden = Boolean(order.length);
    }
    renderQueueControls();
  }

  async function changeQueue(change) {
    if (changing || !authenticated) return;
    changing = true;
    snapshot++;
    field("library-status").textContent = "";
    try {
      const response = await fetch("/v1/mobile/playlist", {...apiOptions, method:"POST",
        headers:{...headers,"Content-Type":"application/json"}, body:JSON.stringify(change)});
      if (response.status === 401 || response.status === 403) { unpaired(); return; }
      if (!response.ok) throw new Error(response.status === 409 ? "播放顺序已变化，请按最新列表再试。" : "播放列表未能更新，请重试。");
      const data = await response.json();
      if (!authenticated) return;
      order = data.item_ids;
      if (queuedPlayback && !order.includes(playingItem)) closePlayer();
      renderItems();
    } catch (error) {
      field("library-status").textContent = error instanceof TypeError ? "连接中断，请刷新播放列表。" : error.message;
    } finally { changing = false; await refresh(); }
  }

  async function refresh() {
    if (changing) return;
    const request = ++snapshot;
    if (!authenticated) notice(pairingKey ? "正在配对…" : "正在连接收藏库…");
    field("refresh-library").disabled = true;
    try {
      if (pairingKey) {
        if (!pairing) pairing = exchange(pairingKey).finally(() => { pairing = null; });
        await pairing;
      }
      const response = await fetch("/v1/mobile/items", {...apiOptions, headers});
      if (request !== snapshot) return;
      if (response.status === 401 || response.status === 403) { unpaired(); return; }
      if (response.status === 404) {
        clearLibrary();
        notice("当前地址仅支持添加链接。请扫描运行片单的电脑上的「手机配对」二维码。", true);
        return;
      }
      if (!response.ok) throw new Error("收藏库暂时不可用，请检查电脑上的片单是否仍在运行。");
      const data = await response.json();
      if (!Array.isArray(data.items)) throw new Error("收藏列表读取失败，请刷新重试。");
      const result = await fetch("/v1/mobile/playlist", {...apiOptions, headers});
      if (request !== snapshot) return;
      if (result.status === 401 || result.status === 403) { unpaired(); return; }
      if (!result.ok) throw new Error("播放列表读取失败，请刷新重试。");
      const queue = await result.json();
      if (request !== snapshot) return;
      if (!Array.isArray(queue.item_ids)) throw new Error("播放列表读取失败，请刷新重试。");
      const newlyPaired = !authenticated;
      authenticated = true;
      nasOnly = data.nas_only === true;
      renderFolderShare(data.folder_share);
      for (const entry of data.items) {
        if (!writes.has(entry.item_id)) continue;
        const previous = items.find(item => item.item_id === entry.item_id);
        if (previous) Object.assign(entry, {watch_state:previous.watch_state, last_position_seconds:previous.last_position_seconds});
      }
      items = data.items; order = queue.item_ids;
      field("forget").hidden = false;
      field("library-locked").hidden = true;
      field("library-content").hidden = false;
      if (playingItem !== null && (!items.some(item => item.item_id === playingItem &&
          playable(item).some(media => media.media_id === playingMedia)) || (queuedPlayback && !order.includes(playingItem)))) closePlayer();
      renderItems();
      if (newlyPaired) window.dispatchEvent(new Event("phone-session-ready"));
    } catch (e) {
      if (request === snapshot) notice(e instanceof TypeError ? "无法连接电脑，请检查网络后再刷新。" : e.message, Boolean(pairingKey));
    } finally { if (request === snapshot || !authenticated) field("refresh-library").disabled = false; }
  }

  async function logout() {
    if (pairing) await pairing.catch(() => {});
    clearLibrary();
    notice("正在解除本机配对…");
    const response = await fetch("/v1/mobile/logout", {
      method:"POST", mode:"same-origin", credentials:"same-origin", cache:"no-store", redirect:"error",
      referrerPolicy:"same-origin", headers
    });
    if (!response.ok && ![401,404].includes(response.status)) throw new Error("解除配对未完成，请重试。");
    pairingKey = "";
    if (location.hash) history.replaceState(null, "", location.pathname + location.search);
    unpaired();
  }

  field("choose-file").addEventListener("click", () => field("import-file").click());
  field("import-file").addEventListener("change", () => {
    const file = field("import-file").files[0];
    field("file-choice").hidden = !file;
    field("file-name").textContent = file ? file.name : "";
    field("upload-status").textContent = "";
    field("upload-file").textContent = "开始导入";
    importId = file ? newId() : "";
  });
  field("upload-file").addEventListener("click", () => {
    const file = field("import-file").files[0];
    if (!file || transfer || !authenticated) return;
    if (!/\.(mp4|m4v|mov|webm|mkv)$/i.test(file.name) || !file.size) {
      field("upload-status").textContent = "请选择 MP4、M4V、MOV、WebM 或 MKV 视频文件。";
      return;
    }
    const xhr = new XMLHttpRequest();
    transfer = xhr;
    field("choose-file").disabled = field("upload-file").disabled = true;
    field("upload-progress").value = 0;
    field("upload-progress").hidden = false;
    field("upload-status").textContent = "正在上传，请保持此页面打开。";
    xhr.open("POST", "/v1/mobile/import");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader("X-Library-Request", "1");
    xhr.setRequestHeader("X-File-Name", encodeURIComponent(file.name));
    xhr.setRequestHeader("X-Import-Id", importId);
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) field("upload-progress").value = 100 * event.loaded / event.total;
      if (event.lengthComputable && event.loaded === event.total) field("upload-status").textContent = "正在保存到电脑…";
    };
    xhr.onload = () => {
      if (xhr.status === 401 || xhr.status === 403) { unpaired(); return; }
      let data;
      try { data = JSON.parse(xhr.responseText); } catch { data = {}; }
      if (xhr.status >= 200 && xhr.status < 300 && Number.isSafeInteger(data.media_id)) {
        field("upload-status").textContent = "已导入到收藏库。";
        field("import-file").value = "";
        field("file-choice").hidden = true;
        importId = "";
        refresh();
      } else {
        field("upload-status").textContent = typeof data.message === "string" ? data.message : "导入未完成，可以重试。";
        field("upload-file").textContent = "重试导入";
      }
    };
    xhr.onerror = () => {
      field("upload-status").textContent = "连接中断，请检查网络后重试。";
      field("upload-file").textContent = "重试导入";
    };
    xhr.onloadend = () => {
      transfer = null;
      field("choose-file").disabled = field("upload-file").disabled = false;
      field("upload-progress").hidden = true;
    };
    xhr.send(file);
  });
  field("show-library").addEventListener("click", () => open("library"));
  field("show-playlist").addEventListener("click", () => open("playlist"));
  field("show-collect").addEventListener("click", () => open("collect"));
  field("refresh-library").addEventListener("click", refresh);
  field("library-pair").addEventListener("click", () => showPair(true));
  field("close-player").addEventListener("click", closePlayer);
  field("queue-play").addEventListener("click", () => {
    if (queuedPlayback && order.includes(playingItem) && !video.ended && !video.error) {
      if (video.paused) video.play().catch(() => { field("player-status").textContent = "点播放器上的播放键继续。"; });
      else video.pause();
      return;
    }
    const next = firstPlayable();
    if (next) play(next,playable(next)[0],true);
  });
  video.addEventListener("timeupdate", () => progress("watching"));
  video.addEventListener("pause", () => { progress("watching", true); renderQueueControls(); });
  video.addEventListener("play", renderQueueControls);
  video.addEventListener("ended", () => {
    progress("watched");
    if (queuedPlayback) {
      const rows = orderedItems(), pos = rows.findIndex(row => row.item_id === playingItem);
      const next = pos >= 0 && rows.slice(pos+1).find(item => playable(item).length);
      if (next) { play(next,playable(next)[0],true); return; }
      queuedPlayback = false;
      field("player-status").textContent = "播放列表已播完。";
    }
    renderQueueControls();
  });
  video.addEventListener("error", () => {
    if (playingItem !== null) field("player-status").textContent = "无法播放。请检查网络与配对状态，或试用支持此编码的浏览器。";
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) refresh();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) progress("watching",true);
    else refresh();
  });
  window.addEventListener("pagehide", () => progress("watching",true));
  window.addEventListener("online", refresh);
  setInterval(() => { if (authenticated && !document.hidden && view !== "collect" && !field("refresh-library").disabled) refresh(); }, 7500);
  return {connect, restoreView, logout, unpaired, isConnected: () => authenticated,
    openLibrary:() => open("library"), openCollect:() => open("collect")};
})();
