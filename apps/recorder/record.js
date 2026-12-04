"use strict";
const $ = id => document.getElementById(id);
const queue = [];
const MAX_CAPTURE_BYTES = 256 * 1024 * 1024;
let running = false, shouldStop = false, stopCurrent = null, audioGraph = null;
const video = $("video");
function say(message) { $("status").textContent = message; }
function display() {
  $("queue").replaceChildren();
  if (!queue.length) $("queue").textContent = "还没有录制任务。";
  for (const job of queue) {
    const row = document.createElement("div"); row.className = "file-row";
    const text = document.createElement("span"); text.textContent = job.name + " · " + job.status; row.append(text);
    if (job.download) {
      const a = document.createElement("a"); a.className = "button"; a.href = job.download;
      a.download = "片单-" + (job.item || "录制") + (job.complete ? "-完整" : "-待复核") + ".webm";
      a.textContent = "另存文件"; row.append(a);
    }
    $("queue").append(row);
  }
  $("start").disabled = running || !queue.some(job => !job.started);
  $("stop").disabled = !running;
}
function addJob(url, name, sample = false) {
  queue.push({url,name,sample,item:$("item").value,status:"待录制",started:false,complete:false}); display();
}
function waitEvent(target, name, timeout) {
  return new Promise((resolve,reject) => {
    const timer = setTimeout(() => finish(new Error("等待视频超时")),timeout);
    function finish(error) {
      clearTimeout(timer); target.removeEventListener(name,success); target.removeEventListener("error",failed);
      if (error) reject(error); else resolve();
    }
    function success() { finish(); } function failed() { finish(new Error("视频无法读取，请检查格式及跨域许可")); }
    target.addEventListener(name,success); target.addEventListener("error",failed);
  });
}
async function enableSoundCapture() {
  if (!audioGraph) {
    const context = new AudioContext(), source = context.createMediaElementSource(video);
    const destination = context.createMediaStreamDestination(), analyser = context.createAnalyser();
    analyser.fftSize = 512; source.connect(analyser).connect(destination);
    audioGraph = {context,destination,analyser};
  }
  await audioGraph.context.resume();
}
async function capture(job) {
  job.started = true; job.status = "准备播放"; display();
  video.crossOrigin = "anonymous"; video.loop = false; video.playbackRate = 1;
  const loaded = waitEvent(video,"loadeddata",15000); video.src = job.url; video.load(); await loaded;
  if (shouldStop) throw new Error("已停止");
  const expected = job.sample ? 4 : video.duration;
  if (Number.isFinite(expected) && expected > 1800) throw new Error("该视频超过工作台单条 30 分钟录制范围");
  const captured = video.captureStream(), track = captured.getVideoTracks()[0];
  if (!track) { captured.getTracks().forEach(t => t.stop()); throw new Error("来源未提供可录制的视频轨"); }
  const stream = new MediaStream([track,audioGraph.destination.stream.getAudioTracks()[0]]);
  const mime = ["video/webm;codecs=vp8,opus","video/webm;codecs=vp9,opus","video/webm"].find(x => MediaRecorder.isTypeSupported(x));
  if (!mime) throw new Error("此浏览器没有可用的 WebM 编码器");
  const recorder = new MediaRecorder(stream,{mimeType:mime,videoBitsPerSecond:1000000,audioBitsPerSecond:96000}), chunks = [];
  let size = 0, heard = false, visibleFrame = false, reason = "", lastTime = 0, lastProgress = Date.now();
  const probe = document.createElement("canvas"); probe.width = 20; probe.height = 12;
  const pixels = probe.getContext("2d",{willReadFrequently:true});
  let completed, timer;
  const stopped = new Promise(resolve => { completed = resolve; });
  const signal = new Uint8Array(audioGraph.analyser.fftSize);
  function finish(message) {
    if (recorder.state === "inactive") return;
    reason = message; recorder.stop(); video.pause();
  }
  stopCurrent = () => finish("已手动中断");
  recorder.ondataavailable = event => {
    size += event.data.size; chunks.push(event.data);
    if (size > MAX_CAPTURE_BYTES) finish("已到单条录制大小上限");
  };
  recorder.onstop = completed; recorder.onerror = () => finish("编码失败");
  video.onended = () => finish(""); video.onerror = () => finish("播放中断");
  try {
    // A single finalized WebM lets Chromium write the duration and seek index.
    recorder.start(); job.status = "录制中"; display();
    timer = setInterval(() => {
      audioGraph.analyser.getByteTimeDomainData(signal);
      if (signal.some(v => Math.abs(v - 128) > 2)) heard = true;
      if (!visibleFrame && video.readyState >= 2) {
        try {
          pixels.drawImage(video,0,0,probe.width,probe.height);
          visibleFrame = pixels.getImageData(0,0,probe.width,probe.height).data.some((v,i) => i % 4 !== 3 && v > 18);
        } catch { finish("无法校验视频画面"); }
      }
      if (video.currentTime > lastTime + .05) { lastTime = video.currentTime; lastProgress = Date.now(); }
      else if (Date.now() - lastProgress > 18000) finish("播放停滞");
      if (video.currentTime > 1800) finish("已到单条 30 分钟上限");
    },200);
    try { await video.play(); } catch { finish("浏览器未允许播放"); }
    await stopped;
  } finally {
    clearInterval(timer); stopCurrent = null; video.onended = video.onerror = null;
    captured.getTracks().forEach(t => t.stop()); video.pause();
  }
  if (!size) throw new Error(reason || "没有录到视频");
  const elapsed = video.currentTime, blob = new Blob(chunks,{type:mime});
  if (size > MAX_CAPTURE_BYTES) reason = "超过单条文件大小上限";
  job.download = URL.createObjectURL(blob);
  const decoded = document.createElement("video"); decoded.muted = true; decoded.preload = "auto";
  let outputDuration;
  try {
    const ready = waitEvent(decoded,"loadeddata",10000); decoded.src = job.download; await ready;
    if (decoded.videoWidth && decoded.videoHeight) outputDuration = decoded.duration;
  } catch { reason = reason || "输出文件无法解码"; }
  finally { decoded.removeAttribute("src"); decoded.load(); }
  const tolerance = Math.max(.65,expected*.01);
  job.complete = !reason && heard && visibleFrame && expected > 0 && Number.isFinite(expected) &&
    Number.isFinite(outputDuration) && Math.abs(outputDuration-expected) <= tolerance && Math.abs(elapsed-expected) <= tolerance;
  if (!job.complete) {
    job.status = "待复核 · " + (reason || (!heard ? "未检出有效声音" : !visibleFrame ? "未检出有效画面" : "时长未确认"));
    return;
  }
  if (!job.item) { job.status = "已录制，可另存"; return; }
  const response = await fetch("/api/items/" + job.item + "/import",{method:"POST",headers:{
    "X-Library-Request":"1","X-File-Name":"recording.webm","X-Coverage":"full","Content-Type":"application/octet-stream"
  },body:blob});
  if (!response.ok) throw new Error("入库失败，仍可另存文件");
  URL.revokeObjectURL(job.download); job.download = null; job.status = "已保存到收藏";
  if (job.fromInbox) window.dispatchEvent(new CustomEvent("library-recorded",{detail:job.item}));
}
async function start() {
  if (running) return;
  if (!video.captureStream || !window.MediaRecorder || !window.AudioContext) { say("请用桌面 Chrome 或 Edge 打开录制工作台。"); return; }
  running = true; shouldStop = false; display(); $("screen").hidden = false;
  try {
    await enableSoundCapture();
    for (const job of queue) {
      if (shouldStop) break;
      if (job.started) continue;
      try { await capture(job); } catch (e) { job.status = "未完成 · " + e.message; }
      display();
    }
    say(shouldStop ? "本批已停止，未开始的任务仍可继续。" : "本批处理完毕。");
  } catch (e) { say(e.message); }
  finally { running = false; video.removeAttribute("src"); video.load(); $("screen").hidden = true; display(); }
}
$("add-form").onsubmit = event => {
  event.preventDefault(); const url = new URL($("url").value);
  if (url.protocol !== "https:" && url.origin !== location.origin) { say("请填写 HTTPS 媒体直链。"); return; }
  addJob(url.href, url.hostname + " " + url.pathname.split("/").pop()); $("url").value = ""; $("permission").checked = false;
};
$("sample").onclick = () => addJob("/recorder/sample.webm","4 秒音画测试片",true);
$("start").onclick = start; $("stop").onclick = () => { shouldStop = true; if (stopCurrent) stopCurrent(); say("正在停止本批…"); };
window.addEventListener("beforeunload",event => { if (running) { event.preventDefault(); event.returnValue = ""; } });
fetch("/api/items",{headers:{"X-Library-Request":"1"}}).then(r => r.json()).then(data => {
  (data.items || []).forEach(item => $("item").add(new Option(item.title || (item.raw_share_text || "").slice(0,50) || "收藏 " + item.item_id,item.item_id)));
}).catch(() => say("无法读取收藏列表，录制结果仍可另存。"));
display();
