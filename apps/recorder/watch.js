"use strict";
const ruleKey = "personal-video-library/record-origin/v1";
let timer = null, releaseLock = null, scanning = false, rule = null;
try { rule = JSON.parse(localStorage.getItem(ruleKey)); } catch { /* No saved rule. */ }
if (rule && rule.origin) $("watch-origin").value = rule.origin;
const platformDomains = ["douyin.com","iesdouyin.com","bilibili.com","b23.tv","xiaohongshu.com","xhslink.com","xhslink.cn"];
function watchStatus(text) { $("watch-status").textContent = text; }
function persist() { localStorage.setItem(ruleKey, JSON.stringify(rule)); }
function sourceOf(raw) {
  const links = [...new Set((raw || "").match(/https?:\/\/[^\s<>"'【】《》。，！？、；]+/gi) || [])];
  if (links.length !== 1) return null;
  try {
    const url = new URL(links[0]);
    if (url.origin === rule.origin && !url.username && !url.password && /\.(mp4|webm)$/i.test(url.pathname)) return url.href;
  } catch { /* The share text can contain incomplete addresses. */ }
  return null;
}
async function libraryItems() {
  const r = await fetch("/api/items",{cache:"no-store",headers:{"X-Library-Request":"1"}});
  if (!r.ok) throw new Error("暂时无法读取收藏库"); return (await r.json()).items;
}
async function scan() {
  if (scanning || !releaseLock) return;
  scanning = true;
  try {
    const rows = (await libraryItems()).sort((a,b) => a.item_id-b.item_id);
    if (!releaseLock) return;
    for (const item of rows) {
      if (item.item_id <= rule.cursor) continue;
      const url = sourceOf(item.raw_share_text);
      if (url && item.content_type !== "image_text") rule.pending.push({url,name:titleFor(item),item:item.item_id});
      rule.cursor = item.item_id;
    }
    const full = new Set(rows.filter(r => (r.media || []).some(m => m.available && m.coverage === "full")).map(r => r.item_id));
    const present = new Set(rows.map(row => row.item_id));
    rule.pending = rule.pending.filter(j => present.has(j.item) && !full.has(j.item)); persist();
    for (const job of queue) {
      if (job.fromInbox && !job.started && !present.has(job.item)) {
        job.started = true;
        job.status = "收藏已删除";
      }
    }
    for (const entry of rule.pending) {
      if (!queue.some(j => j.fromInbox && j.item === entry.item)) {
        queue.push({...entry, started:false,complete:false,fromInbox:true,status:"待录制",sample:false});
      }
    }
    display();
    if (!running && queue.some(j => j.fromInbox && !j.started)) await start();
  } catch (e) { watchStatus(e.message + "；下次自动重试。"); }
  finally { scanning = false; }
}
function titleFor(item) { return (item.title || item.raw_share_text || "收藏").slice(0,90); }
window.addEventListener("library-recorded",event => {
  if (rule) { rule.pending = rule.pending.filter(j => j.item !== event.detail); persist(); }
});
$("watch-form").onsubmit = async event => {
  event.preventDefault(); if (releaseLock) return;
  try {
    const site = new URL($("watch-origin").value);
    if (site.origin !== location.origin && site.protocol !== "https:") throw new Error("请填写 HTTPS 网站地址。");
    if (site.username || site.password || platformDomains.some(d => site.hostname === d || site.hostname.endsWith("." + d))) throw new Error("此地址不支持网站级自动录制。");
    if (!navigator.locks || !video.captureStream || !window.MediaRecorder) throw new Error("请在桌面 Chrome 或 Edge 中使用。");
    await enableSoundCapture();
    await navigator.locks.request("pvl-recorder-watch",{ifAvailable:true},async lock => {
      if (!lock) { watchStatus("另一个工作台正在监听。"); return; }
      if (!rule || rule.origin !== site.origin) {
        const existing = await libraryItems();
        rule = {origin:site.origin,cursor:existing.reduce((n,x)=>Math.max(n,x.item_id),0),pending:[]}; persist();
      }
      const released = new Promise(resolve => {releaseLock = resolve;});
      $("watch-on").disabled = $("watch-origin").disabled = true; $("watch-off").disabled = false;
      watchStatus("已监听 " + rule.origin + " 的新收藏。请保持本页打开。");
      timer = setInterval(scan,5000); scan(); await released;
      clearInterval(timer); releaseLock = null;
      $("watch-on").disabled = $("watch-origin").disabled = false; $("watch-off").disabled = true;
      watchStatus("监听已关闭。");
    });
  } catch (e) { watchStatus(e.message); }
};
$("watch-off").onclick = () => { if (releaseLock) releaseLock(); };
