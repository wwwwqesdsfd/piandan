"use strict";

const node = id => document.getElementById(id);
let connection = null;
let registration = {state: "idle"};
let editing = false;
let busy = false;
let revision = 0;
let polling = false;
const stateLabels = {
  disabled: "未连接", connecting: "连接中", connected: "已连接", error: "连接异常"
};

async function request(path, data) {
  const options = {cache: "no-store"};
  if (data !== undefined) {
    options.method = "POST";
    options.headers = {"X-Library-Request": "1", "Content-Type": "application/json"};
    options.body = JSON.stringify(data);
  }
  let response;
  try { response = await fetch("/api/feishu" + path, options); }
  catch { throw new Error("暂时无法连接本机片单。"); }
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) throw new Error(result?.error || "无法读取本机飞书设置。");
  return result;
}

function report(message, failed = false) {
  node("feedback").classList.toggle("error", failed);
  node("feedback").textContent = message;
}

function acceptingRegistration() {
  return registration.state === "loading" || registration.state === "waiting";
}

function render() {
  if (!connection) return;
  const configured = Boolean(connection.configured);
  const pending = acceptingRegistration();
  const state = node("connection-state");
  state.dataset.state = connection.state;
  state.textContent = configured && !connection.enabled ? "已暂停" : (stateLabels[connection.state] || "状态未知");
  let detail = "首次连接时，用手机飞书扫码创建并绑定自己的机器人。";
  if (configured && !connection.enabled) detail = "收件已暂停。恢复后会使用已保存的应用凭证重新连接。";
  else if (configured || connection.state === "error") detail = connection.message || "正在读取连接状态。";
  node("state-detail").textContent = detail;
  node("connection-facts").hidden = !configured;
  node("bound-app").textContent = connection.app_id || "—";
  const received = Number(connection.last_received_at);
  node("last-received").textContent = received > 0 ? new Date(received * 1000).toLocaleString("zh-CN", {hour12: false}) : "尚未收到链接";
  node("last-event-row").hidden = !connection.last_event_at;
  if (connection.last_event_at) {
    const time = new Date(connection.last_event_at * 1000).toLocaleTimeString("zh-CN", {hour12: false});
    node("last-event").textContent = time + " · " + connection.last_event_result;
  }
  node("connection-actions").hidden = !configured || editing;
  node("toggle-connection").textContent = connection.enabled ? "暂停收件" : "恢复收件";
  node("quick-connect").hidden = configured || editing;
  node("start-registration").hidden = pending;
  node("cancel-registration").hidden = !pending;
  node("cancel-registration").disabled = busy;
  node("start-registration").textContent = registration.state === "error" ? "重新获取绑定码" : "用飞书扫码连接";
  node("edit-credentials").hidden = editing;
  node("edit-credentials").textContent = configured ? "更换应用凭证" : "手动填写应用凭证";
  node("credentials").hidden = !editing;
  node("edit-credentials").setAttribute("aria-expanded", String(editing));
  for (const id of ["save", "toggle-connection", "cancel-edit", "edit-credentials", "start-registration"]) {
    node(id).disabled = busy || pending;
  }
}

function showRegistration(result) {
  registration = result;
  const active = acceptingRegistration();
  const showCard = active || result.state === "error";
  const card = node("registration-card");
  card.hidden = !showCard;
  const qr = node("registration-qr");
  const validQr = active && typeof result.qr === "string" && result.qr.startsWith("data:image/png;base64,");
  qr.hidden = !validQr;
  if (validQr) {
    if (qr.getAttribute("src") !== result.qr) qr.src = result.qr;
  } else { qr.removeAttribute("src"); }
  const link = node("registration-link");
  link.hidden = true;
  link.removeAttribute("href");
  if (active && result.url) {
    try {
      const url = new URL(result.url);
      if (url.protocol === "https:" && !url.username && !url.password && /(^|\.)(feishu\.cn|larksuite\.com)$/.test(url.hostname)) {
        link.href = url.href;
        link.hidden = false;
      }
    } catch { /* A QR code still works without a separate link. */ }
  }
  let text = result.message || (active ? "等待飞书确认绑定…" : "");
  if (active && Number(result.expires_at) > 0) {
    text += " 有效至 " + new Date(Number(result.expires_at) * 1000).toLocaleTimeString("zh-CN", {hour12: false}) + "。";
  }
  node("registration-message").textContent = text;
  render();
}

async function refresh(restoreRegistration = false) {
  if (busy || polling) return;
  const ticket = revision;
  polling = true;
  try {
    const [status, binding] = await Promise.all([
      request(""),
      !connection || restoreRegistration || acceptingRegistration() ? request("/registration") : Promise.resolve(null)
    ]);
    if (ticket !== revision) return;
    connection = status;
    if (binding) {
      const becameReady = acceptingRegistration() && binding.state === "done";
      showRegistration(binding);
      if (becameReady) {
        report("已完成飞书绑定，正在更新连接状态。");
        const updated = await request("");
        if (ticket !== revision) return;
        connection = updated;
      }
    }
    render();
  } catch {
    if (ticket !== revision) return;
    node("state-detail").textContent = "未能读取收件设置，稍后会自动重试。";
    node("connection-state").textContent = "暂时离线";
    node("connection-state").dataset.state = "error";
  } finally { polling = false; }
}

async function change(action) {
  if (busy) return;
  busy = true;
  revision++;
  render();
  report("");
  try { await action(); }
  catch (error) { report(error.message, true); }
  finally { busy = false; render(); }
}

function setEditing(open) {
  editing = open;
  node("app-secret").value = "";
  node("app-id").value = open && connection?.configured ? connection.app_id : "";
  render();
  if (open) node("app-id").focus();
  else node("edit-credentials").focus();
}

node("start-registration").addEventListener("click", () => change(async () => {
  const result = await request("/registration", {});
  showRegistration(result);
  if (result.state === "done") connection = await request("");
}));
node("cancel-registration").addEventListener("click", () => change(async () => {
  showRegistration(await request("/registration/cancel", {}));
  report("已取消此次绑定。");
}));
node("edit-credentials").addEventListener("click", () => { report(""); setEditing(true); });
node("cancel-edit").addEventListener("click", () => { report(""); setEditing(false); });
node("credentials").addEventListener("submit", event => {
  event.preventDefault();
  const app_id = node("app-id").value.trim();
  const app_secret = node("app-secret").value.trim();
  if (!app_id || !app_secret) { report("请填写 App ID 和 App Secret。", true); return; }
  change(async () => {
    connection = await request("", {app_id, app_secret});
    setEditing(false);
    report("应用凭证已保存。");
  });
});
node("toggle-connection").addEventListener("click", () => change(async () => {
  connection = connection.enabled ? await request("/disconnect", {}) : await request("", {enabled: true});
}));
refresh(true);
setInterval(() => { if (!document.hidden) refresh(); }, 3000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });
