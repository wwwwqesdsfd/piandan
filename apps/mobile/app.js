"use strict";

const el = id => document.getElementById(id);
const tokenKey = "video-library.submit-token";
const draftKey = "video-library.draft";
const textLimit = 16 * 1024;
const receiptLimit = 10;
let database;
let sending = false;
let submitBusy = false;
let timer;
let retryDelay = 5000;
let authRejected = false;
let deliveryRequested = false;
let lastSubmissionId = null;
let lastBatch = null;

function openDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("personal-video-inbox", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("entries", { keyPath: "id" });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function allEntries() {
  const db = await database;
  return new Promise((resolve, reject) => {
    const request = db.transaction("entries").objectStore("entries").getAll();
    request.onsuccess = () => resolve(request.result.sort((a, b) => a.created - b.created));
    request.onerror = () => reject(request.error);
  });
}

async function writeEntries(change) {
  const db = await database;
  return new Promise((resolve, reject) => {
    const tx = db.transaction("entries", "readwrite");
    tx.oncomplete = resolve;
    tx.onerror = tx.onabort = () => reject(tx.error || new Error("storage"));
    change(tx.objectStore("entries"));
  });
}

function currentToken() {
  return localStorage.getItem(tokenKey) || "";
}

function newId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

function showPair(open) {
  el("pair-panel").hidden = !open;
  el("pair-toggle").setAttribute("aria-expanded", String(open));
  const connected = phoneLibrary.isConnected();
  el("pair-toggle").textContent = connected || currentToken() ? "配对设置" : "设备配对";
  el("pair-help").textContent = connected ? "本机已配对，可以添加和播放收藏。" : "扫描电脑「设置 → 手机配对」中的二维码，或使用提交码仅添加链接。";
  el("pair-form").hidden = connected;
  el("forget").hidden = !currentToken() && !phoneLibrary.isConnected();
  if (open && !connected) el("token").focus({ preventScroll: true });
}

function failureMessage() {
  el("feedback").textContent = "无法读写本机暂存空间。请保留原分享文字，检查浏览器的网站存储权限后再试。";
}

function summaryText(pending, confirmed) {
  if (!phoneLibrary.isConnected() && !currentToken()) return "尚未配对。分享内容可以先暂存在本机，配对后再发送。";
  if (authRejected) return "提交码未通过验证。请更新配对设置，待发送内容仍保存在本机。";
  if (pending && !navigator.onLine) return "当前离线，已在本机暂存 " + pending + " 条。";
  if (pending) return "待发送 " + pending + " 条。收件箱确认后会显示“已收下”。";
  return confirmed ? "以下为本机最近的收件箱回执。" : "还没有提交记录。添加第一条收藏后会显示在这里。";
}

async function render() {
  const rows = await allEntries();
  const count = rows.filter(row => !row.received).length;
  const latest = lastSubmissionId && rows.find(row => row.id === lastSubmissionId);
  if (lastBatch) {
    const pending = rows.filter(row => lastBatch.has(row.id) && !row.received);
    el("feedback").dataset.state = pending.length ? "pending" : "confirmed";
    el("feedback").textContent = "本批收件箱已收下 " + (lastBatch.size - pending.length) + " / " + lastBatch.size + " 条。"
      + (pending.some(row => row.blocked) ? "请查看下方的提交记录。" : "");
  } else if (latest) {
    const feedback = el("feedback");
    feedback.dataset.state = latest.received ? "confirmed" : "pending";
    feedback.textContent = latest.received ? "已收到，片单正在同步到收藏。"
      : latest.blocked ? latest.issue
      : "已暂存在本机，等待收件箱确认。";
  }
  el("see-collection").hidden = !phoneLibrary.isConnected() || !(latest?.received || (lastBatch && rows.some(row => lastBatch.has(row.id) && row.received)));
  el("queue-status").textContent = summaryText(count, rows.length - count);
  el("retry").hidden = !count;
  el("retry").disabled = sending;
  const list = document.createDocumentFragment();
  for (const row of rows.reverse()) {
    const item = document.createElement("li");
    item.className = "entry";
    const body = document.createElement("div");
    const title = document.createElement("div");
    title.className = "entry-title";
    title.textContent = row.preview;
    const note = document.createElement("div");
    note.className = "entry-note";
    const time = new Date(row.created).toLocaleString("zh-CN", {
      month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"
    });
    note.textContent = time + (row.issue ? " · " + row.issue : "");
    const status = document.createElement("span");
    status.className = "badge" + (row.received ? "" : " pending");
    status.textContent = row.received ? "已收下" : row.blocked ? "需处理" : "待发送";
    body.append(title, note);
    item.append(body, status);
    list.append(item);
  }
  el("history-list").replaceChildren(list);
}

async function updatePending(id, change) {
  // A stale failure in another open tab must not overwrite an accepted receipt.
  await writeEntries(store => {
    const request = store.get(id);
    request.onsuccess = () => {
      const row = request.result;
      if (row && !row.received) {
        change(row);
        store.put(row);
      }
    };
  });
}

async function keepRecentReceipts() {
  const rows = (await allEntries()).filter(row => row.received);
  const expired = rows.slice(0, Math.max(0, rows.length - receiptLimit));
  if (expired.length) await writeEntries(store => expired.forEach(row => store.delete(row.id)));
}

async function sendOne(row, token) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(token ? "/v1/submissions" : "/v1/mobile/submissions", {
      method: "POST", mode: "same-origin", credentials: "same-origin", redirect: "error",
      cache: "no-store", referrerPolicy: "same-origin", signal: controller.signal,
      headers: { "Content-Type": "application/json", ...(token ? {Authorization: "Bearer " + token} : {"X-Library-Request":"1"}) },
      body: JSON.stringify({ submission_id: row.id, raw_share_text: row.raw })
    });
    if (response.status === 401 || response.status === 403) return "unauthorized";
    if ([400, 409, 413, 422].includes(response.status)) {
      const issue = response.status === 409 ? "提交编号发生冲突，请核对收件箱后重新提交。" : "服务器拒绝了这条分享，请检查文字长度和格式。";
      await updatePending(row.id, entry => Object.assign(entry, { issue, blocked: true }));
      return "blocked";
    }
    if (response.status !== 200 && response.status !== 201) return "retry";
    const receipt = await response.json();
    if (receipt.submission_id !== row.id || !Number.isSafeInteger(receipt.seq) || receipt.seq <= 0) return "retry";
    await updatePending(row.id, entry => {
      delete entry.raw;
      delete entry.issue;
      delete entry.blocked;
      entry.received = true;
      entry.sequence = receipt.seq;
    });
    return "accepted";
  } finally {
    clearTimeout(timeout);
  }
}

async function flush() {
  clearTimeout(timer);
  if (sending) {
    deliveryRequested = true;
    return;
  }
  if ((!phoneLibrary.isConnected() && !currentToken()) || !navigator.onLine || authRejected) {
    await render();
    return;
  }
  sending = true;
  let tryAgain = false;
  try {
    const rows = (await allEntries()).filter(row => !row.received && !row.blocked);
    for (const row of rows) {
      const token = phoneLibrary.isConnected() ? "" : currentToken();
      if (!token && !phoneLibrary.isConnected()) break;
      let result;
      try { result = await sendOne(row, token); } catch { result = "retry"; }
      if (result === "unauthorized") {
        if (!token) phoneLibrary.unpaired();
        authRejected = !token || currentToken() === token;
        if (!token && currentToken()) { authRejected = false; deliveryRequested = true; }
        break;
      }
      if (result === "retry") {
        await updatePending(row.id, entry => { entry.issue = "暂未收到回执，将使用原提交编号重试。"; });
        tryAgain = true;
        break;
      }
      if (result === "accepted") retryDelay = 5000;
    }
    await keepRecentReceipts();
  } finally {
    sending = false;
    await render();
    if (deliveryRequested) {
      deliveryRequested = false;
      timer = setTimeout(() => flush().catch(failureMessage), 0);
    } else if (tryAgain && !document.hidden) {
      timer = setTimeout(() => flush().catch(failureMessage), retryDelay);
      retryDelay = Math.min(retryDelay * 2, 120000);
    }
  }
}

function startDelivery() {
  flush().catch(failureMessage);
}

function rememberDraft() {
  try { sessionStorage.setItem(draftKey, el("batch-mode").checked ? "" : el("share-text").value); } catch { /* The current input remains editable. */ }
}

const shareHosts = new Set(["bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv",
  "douyin.com", "www.douyin.com", "v.douyin.com", "www.iesdouyin.com",
  "xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"]);

function batchLinks(text) {
  const links = new Set();
  for (const match of text.matchAll(/https?:\/\/[^\s<>"'【】《》「」。，！？、；]+/gi)) {
    const raw = match[0].replace(/[.,;!?)\]}）]+$/u, "");
    try {
      const safe = raw.replace(/^http:\/\//i, "https://");
      const url = new URL(safe);
      if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
          !raw.includes("\\") && shareHosts.has(url.hostname)) links.add(safe);
    } catch { /* Ignore unrelated text and malformed links. */ }
  }
  return Array.from(links);
}

function updateBatchPreview() {
  const batch = el("batch-mode").checked;
  el("batch-panel").hidden = !batch;
  const links = batch ? batchLinks(el("share-text").value) : [];
  el("batch-links").replaceChildren(...links.map(link => {
    const row = document.createElement("li");
    row.textContent = link;
    return row;
  }));
  el("batch-count").textContent = links.length ? "找到 " + links.length + " 个不同链接，仅保存下列网址。"
    : "从微信文件传输助手等处复制分享文字。每个视频链接会单独收藏。";
  el("submit").disabled = submitBusy || (batch && !links.length);
}

function receiveLaunchData() {
  const url = new URL(location.href);
  const fragment = new URLSearchParams(url.hash.slice(1));
  const proposedToken = fragment.get("token");
  const libraryKey = fragment.get("library");
  const parts = ["title", "text", "url"].map(name => url.searchParams.get(name)?.trim()).filter(Boolean);
  if (proposedToken && /^[!-~]+$/.test(proposedToken)) localStorage.setItem(tokenKey, proposedToken);
  if (proposedToken || libraryKey || parts.length) {
    history.replaceState(null, "", url.pathname + (libraryKey ? "#library=" + encodeURIComponent(libraryKey) : ""));
  }
  const combined = [...new Set(parts)].join("\n");
  el("share-text").value = combined || sessionStorage.getItem(draftKey) || "";
  rememberDraft();
  if (libraryKey) phoneLibrary.connect(libraryKey, !combined);
  else phoneLibrary.restoreView(Boolean(combined) || Boolean(proposedToken));
}

el("share-text").addEventListener("input", () => { rememberDraft(); updateBatchPreview(); });
el("batch-mode").addEventListener("change", () => { rememberDraft(); updateBatchPreview(); });
el("share-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (submitBusy) return;
  const input = el("share-text");
  const raw = input.value;
  const batch = el("batch-mode").checked;
  const shares = batch ? batchLinks(raw) : [raw];
  if (!shares.length || shares.some(share => !share.trim() || share.includes("\0") || new TextEncoder().encode(share).length > textLimit)) {
    el("feedback").textContent = "请输入有效分享文字，每条最多 16 KiB。";
    return;
  }
  submitBusy = true;
  el("submit").disabled = true;
  try {
    const created = Date.now();
    const rows = shares.map((share, index) => ({
      id: newId(), raw: share, preview: share.trim().replace(/\s+/g, " ").slice(0, 100),
      created: created + index / shares.length
    }));
    await writeEntries(store => rows.forEach(row => store.add(row)));
    lastSubmissionId = batch ? null : rows[0].id;
    lastBatch = batch ? new Set(rows.map(row => row.id)) : null;
    if (input.value === raw) {
      input.value = "";
      rememberDraft();
    }
    el("feedback").textContent = "已加入本机提交记录，可继续添加下一条。";
    await render();
    startDelivery();
  } catch { failureMessage(); }
  finally {
    submitBusy = false;
    updateBatchPreview();
  }
});

el("pair-toggle").addEventListener("click", () => showPair(el("pair-panel").hidden));
el("pair-form").addEventListener("submit", event => {
  event.preventDefault();
  const token = el("token").value.trim();
  if (!/^[!-~]+$/.test(token)) {
    el("pair-status").textContent = "请输入收件箱提供的完整提交码。";
    return;
  }
  try {
    localStorage.setItem(tokenKey, token);
    el("token").value = "";
    authRejected = false;
    el("pair-status").textContent = "已保存到此设备，提交收藏时会验证。";
    phoneLibrary.openCollect();
    showPair(true);
    startDelivery();
  } catch { failureMessage(); }
});
el("forget").addEventListener("click", async () => {
  el("forget").disabled = true;
  try {
    await phoneLibrary.logout();
  } catch {
    el("pair-status").textContent = "未能解除本机配对，请连接电脑后再试。";
    return;
  } finally {
    el("forget").disabled = false;
  }
  localStorage.removeItem(tokenKey);
  authRejected = false;
  el("pair-status").textContent = "已解除本机配对。";
  showPair(true);
  render().catch(failureMessage);
});
el("retry").addEventListener("click", () => {
  if ((!phoneLibrary.isConnected() && !currentToken()) || authRejected) showPair(true);
  else startDelivery();
});
window.addEventListener("online", startDelivery);
window.addEventListener("phone-session-ready", () => {
  authRejected = false;
  showPair(!el("pair-panel").hidden);
  startDelivery();
});
el("see-collection").addEventListener("click", () => phoneLibrary.openLibrary());
window.addEventListener("offline", () => render().catch(failureMessage));
window.addEventListener("storage", event => {
  if (event.key === tokenKey) {
    if (!event.newValue) phoneLibrary.unpaired();
    authRejected = false;
    showPair(!el("pair-panel").hidden);
    startDelivery();
  }
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) startDelivery();
});
window.addEventListener("hashchange", () => {
  const credentials = new URLSearchParams(location.hash.slice(1));
  if (!credentials.has("token") && !credentials.has("library")) return;
  try {
    receiveLaunchData();
    authRejected = false;
    showPair(false);
    startDelivery();
  } catch { failureMessage(); }
});

async function initialize() {
  database = openDatabase();
  receiveLaunchData();
  updateBatchPreview();
  showPair(false);
  await render();
  startDelivery();
  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("/mobile/sw.js", { scope: "/mobile/" }).catch(() => {
      el("feedback").textContent = "未启用离线启动。已打开的页面仍可暂存分享。";
    });
  }
}
if (location.pathname === "/" || location.pathname === "/mobile") {
  location.replace("/mobile/index.html" + location.search + location.hash);
} else {
  initialize().catch(failureMessage);
}
