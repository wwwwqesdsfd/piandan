"use strict";

const stateKey = "recordingState";
const popup = chrome.runtime.getURL("popup.html");
const offscreen = chrome.runtime.getURL("offscreen.html");
const blockedDomains = ["douyin.com", "iesdouyin.com", "douyinvod.com", "bilibili.com", "b23.tv",
  "bilibili.tv", "bilivideo.com", "xiaohongshu.com", "xhslink.com", "xhslink.cn", "xhscdn.com"];
let operations = Promise.resolve();
function exclusive(operation) {
  const result = operations.then(operation);
  operations = result.catch(() => {});
  return result;
}
const read = async () => (await chrome.storage.session.get(stateKey))[stateKey] || { phase: "idle" };
function withDeadline(operation, limit) {
  let timeout;
  const expired = new Promise((_, reject) => {
    timeout = setTimeout(() => reject(Error("准备或开始播放超时。")), limit);
  });
  return Promise.race([operation, expired]).finally(() => clearTimeout(timeout));
}
async function write(state) {
  await chrome.storage.session.set({ [stateKey]: state });
  const badge = { starting: "…", recording: "REC", stopping: "…", saving: "↓" }[state.phase] || "";
  await chrome.action.setBadgeText({ text: badge });
  await chrome.action.setBadgeBackgroundColor({ color: "#ae492e" });
}
function pageAllowed(value) {
  const url = new URL(value);
  const host = url.hostname.toLowerCase().replace(/\.$/, "");
  const loopback = ["127.0.0.1", "[::1]", "localhost"].includes(host);
  return !url.username && !url.password && (url.protocol === "https:" || (loopback && url.protocol === "http:"))
    && !blockedDomains.some(domain => host === domain || host.endsWith("." + domain));
}
const sendOff = (op, data = {}) => chrome.runtime.sendMessage({ target: "offscreen", op, ...data });
async function hasOffscreen() {
  return (await chrome.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"], documentUrls: [offscreen] })).length > 0;
}
async function source(state, method) {
  const results = await chrome.scripting.executeScript({
    target: { tabId: state.tabId, documentIds: [state.doc] },
    func: async (name, id) => {
      try { return { value: await globalThis.personalVideoSource[name](id) }; }
      catch (error) { return { error: error.message }; }
    }, args: [method, state.id]
  });
  if (!results[0]?.result || results[0].result.error) throw Error(results[0]?.result?.error || "无法控制原视频页面。");
  return results[0].result.value;
}
async function tidy(state) {
  if (state.doc) await source(state, "release").catch(() => {});
  if (await hasOffscreen()) await chrome.offscreen.closeDocument().catch(() => {});
}
async function start(message) {
  const previous = await read();
  if (["starting", "recording", "stopping", "saving"].includes(previous.phase)) throw Error("已有录制或导出正在进行。");
  if (message.allowed !== true) throw Error("请先确认录制许可。");
  const tab = await chrome.tabs.get(message.tabId);
  if (!tab.active || tab.discarded || !tab.url || !pageAllowed(tab.url)) throw Error("请选择自己有权录制的普通 HTTPS 视频页面，或本机测试页。");
  const state = { id: crypto.randomUUID(), tabId: tab.id, phase: "starting", message: "正在检查视频并准备采集…" };
  await write(state);
  try {
    const [{ documentId }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["source.js"] });
    state.doc = documentId;
    const { duration, region } = await source(state, "prepare");
    if (!await hasOffscreen()) await chrome.offscreen.createDocument({
      url: "offscreen.html", reasons: ["USER_MEDIA", "BLOBS"], justification: "在上一次手动选择的标签页中编码画面和声音，导出本地视频。"
    });
    const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
    const ready = await withDeadline(sendOff("begin", { id: state.id, streamId, duration, region }), 10000);
    if (!ready?.ok) throw Error(ready?.error || "无法采集这个标签页。");
    await withDeadline(source(state, "play"), 6000);
    await write({ ...state, phase: "recording", message: "正在录制已选标签页。可以切换标签，或在此停止。" });
  } catch (error) {
    await tidy(state);
    await write({ phase: "failed", message: "没有开始录制。" + error.message });
    throw error;
  }
}
async function stop(state, reason, kind = "partial") {
  if (!["recording", "stopping"].includes(state.phase)) return;
  if (state.phase === "stopping" && kind !== "discard") return;
  if (!await hasOffscreen()) {
    await write({ phase: "failed", message: "采集进程已结束，无法导出。" });
    return;
  }
  await write({ ...state, phase: "stopping", message: "正在停止采集…" });
  await sendOff("end", { id: state.id, reason, kind });
  await source(state, "release").catch(() => {});
}
async function checkDownload(state) {
  const [download] = await chrome.downloads.search({ id: state.downloadId });
  if (!download || download.state === "in_progress") return;
  await tidy(state);
  const done = download.state === "complete";
  await write({
    phase: done ? "done" : "failed",
    message: done ? state.outcome + " 已保存到下载目录的 PersonalVideoLibrary 文件夹。" :
      "下载未完成，请检查可用空间和浏览器下载记录。"
  });
}
async function exportResult(data) {
  const state = await read();
  if (state.id !== data.id || !["recording", "stopping"].includes(state.phase)) return;
  if (!data.url || !data.url.startsWith("blob:" + chrome.runtime.getURL("").slice(0, -1) + "/")) {
    await tidy(state);
    await write({ phase: "failed", message: data.reason || "没有可导出的媒体。" });
    return;
  }
  try {
    const prefix = data.complete ? "full" : "clip";
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    const filename = "PersonalVideoLibrary/" + prefix + "-" + stamp + ".webm";
    const downloadId = await chrome.downloads.download({ url: data.url, filename,
      saveAs: false, conflictAction: "uniquify" });
    const saving = { ...state, phase: "saving", downloadId, message: "正在写入浏览器下载目录…",
      outcome: (data.complete ? "已录完整播放。" : "已保留片段。") + data.reason };
    await write(saving);
    await checkDownload(saving);
  } catch (error) {
    await tidy(state);
    await write({ phase: "failed", message: "导出失败。" + error.message });
  }
}
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (message?.target !== "worker" || sender.id !== chrome.runtime.id) return;
  if (message.op === "status" && sender.url === popup) {
    read().then(respond);
    return true;
  }
  exclusive(async () => {
    if (sender.url === popup) {
      if (message.op === "start") await start(message);
      else if (message.op === "stop") await stop(await read(), "手动停止");
    } else if (sender.url === offscreen && message.op === "export") {
      await exportResult(message);
    } else if (sender.tab && ["ended", "partial", "discard"].includes(message.op)) {
      const state = await read();
      if (state.tabId === sender.tab.id && state.doc === sender.documentId && state.id === message.id)
        await stop(state, message.reason, message.op);
    }
    return { ok: true };
  }).then(respond, error => respond({ error: error.message }));
  return true;
});
function leftDocument(tabId) {
  exclusive(async () => {
    const state = await read();
    if (state.tabId === tabId) await stop(state, "原标签页已跳转或关闭，已停止采集。", "discard");
  }).catch(() => {});
}
chrome.tabs.onRemoved.addListener(leftDocument);
chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (change.status === "loading" || change.url) leftDocument(tabId);
});
chrome.downloads.onChanged.addListener(delta => {
  if (!delta.state) return;
  exclusive(async () => {
    const state = await read();
    if (state.phase === "saving" && state.downloadId === delta.id) await checkDownload(state);
  }).catch(() => {});
});
