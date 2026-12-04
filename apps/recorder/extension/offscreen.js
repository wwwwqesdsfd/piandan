"use strict";

let session;
const byteLimit = 96 * 1024 * 1024;
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
function stop(kind, reason) {
  const s = session;
  if (!s) return;
  if (kind === "ended" && Date.now() - s.tick > 12000) {
    kind = "partial";
    reason = "采集时间出现中断，无法确认完整录制。";
  }
  if (!s.kind || kind === "discard" || (s.kind === "ended" && kind === "partial")) {
    s.kind = kind;
    s.reason = reason;
  }
  if (s.recorder && s.recorder.state !== "inactive") s.recorder.stop();
}
function inspect(s) {
  const now = Date.now();
  if (now - s.tick > 12000) return stop("partial", "采集时间出现中断，电脑可能已休眠。");
  s.tick = now;
  if (now - s.start > (s.duration + 45) * 1000) return stop("partial", "已超过预计录制时间。");
  s.analyser.getFloatTimeDomainData(s.wave);
  if (s.wave.some(value => Math.abs(value) > .001)) s.hasSound = true;
  const video = s.preview;
  if (!video.videoWidth || !video.videoHeight) return;
  const [x, y, w, h] = s.region;
  s.paint.drawImage(video, x * video.videoWidth, y * video.videoHeight,
    w * video.videoWidth, h * video.videoHeight, 0, 0, 24, 16);
  const pixels = s.paint.getImageData(0, 0, 24, 16).data;
  for (let i = 0; i < pixels.length; i += 4) {
    if (Math.max(pixels[i], pixels[i + 1], pixels[i + 2]) > 20) {
      s.hasImage = true;
      break;
    }
  }
}
function release(s) {
  clearInterval(s.timer);
  if (s.stream) for (const t of s.stream.getTracks()) { t.onended = null; t.stop(); }
  if (s.preview) { s.preview.pause(); s.preview.srcObject = null; }
  if (s.audio) s.audio.close().catch(() => {});
}
function finish(s) {
  release(s);
  let complete = s.kind === "ended" && s.hasSound && s.hasImage;
  let reason = s.reason || "采集中断";
  if (s.kind === "ended" && !s.hasSound) reason = "未检测到可确认的播放声音。";
  if (s.kind === "ended" && !s.hasImage) reason = "未检测到可确认的视频画面。";
  let url;
  if (s.kind !== "discard" && s.bytes > 0) {
    s.output = URL.createObjectURL(new Blob(s.chunks, { type: s.mime }));
    url = s.output;
  } else {
    complete = false;
    if (!s.reason) reason = "未获得可用的视频数据。";
  }
  s.chunks.length = 0;
  chrome.runtime.sendMessage({ target: "worker", op: "export", id: s.id, complete, reason, url }).catch(() => {});
}
async function begin(data) {
  if (session) throw Error("已有采集会话。");
  const s = { id: data.id, duration: data.duration, region: data.region, chunks: [], bytes: 0 };
  session = s;
  try {
    const constraint = { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: data.streamId } };
    s.stream = await navigator.mediaDevices.getUserMedia({ audio: constraint, video: constraint });
    if (!s.stream.getAudioTracks().length || !s.stream.getVideoTracks().length) throw Error("缺少标签页音轨或视频轨。");
    s.preview = document.createElement("video");
    s.preview.muted = true;
    s.preview.srcObject = s.stream;
    await s.preview.play();
    const deadline = Date.now() + 5000;
    while (!s.preview.videoWidth || s.preview.readyState < 2) {
      if (Date.now() > deadline) throw Error("未读到采集首帧。");
      await wait(50);
    }
    s.audio = new AudioContext();
    const source = s.audio.createMediaStreamSource(s.stream);
    s.analyser = s.audio.createAnalyser();
    const silent = s.audio.createGain();
    silent.gain.value = 0;
    source.connect(s.analyser).connect(silent).connect(s.audio.destination);
    s.wave = new Float32Array(s.analyser.fftSize);
    await s.audio.resume();
    const canvas = document.createElement("canvas");
    canvas.width = 24;
    canvas.height = 16;
    s.paint = canvas.getContext("2d", { willReadFrequently: true });
    s.mime = ["video/webm;codecs=vp8,opus", "video/webm;codecs=vp9,opus", "video/webm"].find(type => MediaRecorder.isTypeSupported(type));
    if (!s.mime) throw Error("当前浏览器缺少 WebM 编码器。");
    s.recorder = new MediaRecorder(s.stream, { mimeType: s.mime, videoBitsPerSecond: 1200000, audioBitsPerSecond: 96000 });
    s.recorder.ondataavailable = event => {
      if (event.data.size === 0) return;
      if (s.bytes + event.data.size > byteLimit) { stop("partial", "已达到单次 96 MiB 文件上限。"); return; }
      s.bytes += event.data.size;
      s.chunks.push(event.data);
    };
    s.recorder.onstop = () => finish(s);
    s.recorder.onerror = () => stop("partial", "编码器中断。");
    for (const track of s.stream.getTracks()) track.onended = () => stop("partial", "标签页采集已停止。");
    s.tick = s.start = Date.now();
    s.recorder.start(500);
    s.timer = setInterval(() => {
      try { inspect(s); } catch { stop("partial", "无法继续检查采集画面。"); }
    }, 200);
  } catch (error) {
    release(s);
    session = undefined;
    throw error;
  }
}
chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  if (msg?.target !== "offscreen" || sender.id !== chrome.runtime.id ||
      sender.url !== chrome.runtime.getURL("worker.js")) return;
  if (msg.op === "begin") {
    begin(msg).then(() => respond({ ok: true }), error => respond({ error: error.message }));
    return true;
  }
  if (msg.op === "end" && session?.id === msg.id) stop(msg.kind, msg.reason);
  respond({ ok: true });
});
window.addEventListener("pagehide", () => {
  if (session) {
    release(session);
    if (session.output) URL.revokeObjectURL(session.output);
  }
});
