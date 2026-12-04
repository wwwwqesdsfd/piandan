const $ = id => document.getElementById(id);
const inProgress = ["starting", "recording", "stopping"];
let sending = false;

async function refresh() {
  const state = await chrome.runtime.sendMessage({ target: "worker", op: "status" });
  $("status").textContent = state.message || "选择要录制的视频页面。";
  const active = inProgress.includes(state.phase);
  $("stop").hidden = !active;
  $("stop").disabled = sending || state.phase === "stopping";
  $("prepare").hidden = active || state.phase === "saving";
  $("start").disabled = sending || !$("allowed").checked;
}

async function command(op) {
  sending = true;
  $("start").disabled = $("stop").disabled = true;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const result = await chrome.runtime.sendMessage({ target: "worker", op, tabId: tab?.id, allowed: $("allowed").checked });
    if (result?.error) throw new Error(result.error);
    $("allowed").checked = false;
    await refresh();
  } catch (error) {
    $("status").textContent = error.message;
  } finally {
    sending = false;
    $("stop").disabled = false;
    $("start").disabled = !$("allowed").checked;
  }
}
$("allowed").onchange = () => { $("start").disabled = !$("allowed").checked || sending; };
$("start").onclick = () => command("start");
$("stop").onclick = () => command("stop");
chrome.storage.onChanged.addListener(() => refresh().catch(() => {}));
refresh().catch(() => { $("status").textContent = "无法读取扩展状态，请重新打开。"; });
