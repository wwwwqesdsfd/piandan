"use strict";
const field = id => document.getElementById(id);
let entries = [];

function updateAddress() {
  const entry = entries[field("address").selectedIndex];
  if (!entry) return;
  field("manual").value = "";
  field("manual").hidden = true;
  field("qr").hidden = !entry.qr;
  field("no-qr").hidden = Boolean(entry.qr);
  if (entry.qr) field("qr").src = entry.qr;
  else field("qr").removeAttribute("src");
  field("bookmark").textContent = entry.address + "/mobile/";
  if (entry.network === "public") {
    field("intro").textContent = "用手机浏览器扫码。外出时可以直接使用手机流量。";
    field("note").textContent = "二维码 5 分钟内有效，供一台手机配对。配对后收藏下面的网址。";
    return;
  }
  field("intro").textContent = entry.address.startsWith("https:")
    ? "用手机相机扫码，连接你的私人收件箱。"
    : "请连接相应的局域网或 Tailscale 私人网络。";
  field("note").textContent = entry.qr
    ? "配对后，用同一浏览器收藏这个地址，日常打开即可。"
    : "此地址较长，可复制配对链接到自己的手机。";
}

async function refresh() {
  field("refresh").disabled = true;
  field("card").hidden = true;
  field("unavailable").hidden = true;
  field("qr").removeAttribute("src");
  field("manual").value = "";
  field("address").replaceChildren();
  entries = [];
  try {
    const response = await fetch("/api/pairing", {
      method: "POST", headers: {"X-Library-Request": "1"}, cache: "no-store"
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "配对设置读取失败。");
    entries = result.entries;
    if (!entries.length) {
      field("intro").textContent = "连接收件箱后，即可在手机上添加收藏。";
      field("unavailable-detail").textContent = result.mode === "local"
        ? "当前收件箱仅在电脑上开放。请在可信 Wi-Fi 下启用局域网模式，然后刷新配对信息。"
        : result.message;
      field("unavailable").hidden = false;
      return;
    }
    field("pair-capabilities").textContent = result.library
      ? "在「添加」里粘贴视频分享文字，在「收藏」里找片，在「播放列表」里按电脑上的顺序连播。"
      : "扫码后可以粘贴分享文字，加入收藏。";
    entries.forEach((entry, index) => field("address").add(new Option(entry.label + " · " + entry.address, index)));
    const requested = new URLSearchParams(location.search).get("network");
    const publicIndex = entries.findIndex(entry => entry.network === "public");
    if (publicIndex >= 0 && !["lan", "tailscale"].includes(requested)) {
      field("address").selectedIndex = publicIndex;
    } else if (requested === "lan" && publicIndex >= 0) {
      const index = entries.findIndex(entry => entry.network !== "public" && !entry.label.toLowerCase().includes("tailscale"));
      if (index >= 0) field("address").selectedIndex = index;
    } else if (requested !== "lan") {
      const index = entries.findIndex(entry => entry.label.toLowerCase().includes("tailscale"));
      if (index >= 0) field("address").selectedIndex = index;
    }
    field("card").hidden = false;
    updateAddress();
  } catch (error) {
    field("intro").textContent = "无法读取配对信息。" + error.message;
    field("unavailable-detail").textContent = "请确认电脑应用正在运行，然后刷新配对信息。";
    field("unavailable").hidden = false;
  } finally {
    field("refresh").disabled = false;
  }
}

field("address").addEventListener("change", updateAddress);
field("refresh").addEventListener("click", refresh);
field("copy").addEventListener("click", async () => {
  const entry = entries[field("address").selectedIndex];
  if (!entry) return;
  try {
    await navigator.clipboard.writeText(entry.url);
    field("note").textContent = "已复制。用自己的手机打开该链接即可配对。";
  } catch {
    const manual = field("manual");
    manual.value = entry.url; manual.hidden = false; manual.focus(); manual.select();
    field("note").textContent = "已选中配对链接，请复制后在自己的手机上打开。";
  }
});

refresh();
