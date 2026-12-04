/* Evaluated by the recorder in an isolated browser world, inside the player frame. */
(() => {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const timeout = async (action, ms, message) => {
    let timer;
    try {
      return await Promise.race([action, new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(message)), ms);
      })]);
    } finally { clearTimeout(timer); }
  };
  const visibleVideos = Array.from(document.querySelectorAll("video")).filter(v => {
    const rect = v.getBoundingClientRect();
    const style = getComputedStyle(v);
    return rect.width > 80 && rect.height > 48 && style.visibility !== "hidden" &&
      style.display !== "none" && rect.right > 0 && rect.bottom > 0 &&
      rect.left < innerWidth && rect.top < innerHeight;
  });
  const visible = node => {
    const r = node.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(node).visibility !== "hidden";
  };
  const restricted = () => Array.from(document.querySelectorAll(
    ".bpx-player-toast-pay,.bpx-player-toast-pay-wrap,.bpx-player-ending-panel-pay,.bpx-player-ad-wrap," +
    ".bpx-player-trial-toast,[data-e2e='ad-tag'],[data-e2e='video-pay-info'],[class*='trial-tip']"
  )).some(el => visible(el) && /试看|试播|仅可观看|购买|广告|开通会员/.test(el.textContent));

  // Some note players display decoded frames through a MediaStream. Its empty
  // currentSrc and infinite duration describe the display, not the published work.
  const workId = globalThis.__pvlXhsWorkId;
  if (workId && visibleVideos.some(v => !v.currentSrc && v.srcObject instanceof MediaStream)) {
    if (visibleVideos.length !== 1) return {ready:false, multiple:true};
    const video = visibleVideos[0];
    if (!video.closest(".note-container")) {
      return {ready:false, waitingReason:"小红书页面已打开，原笔记里的播放器尚未加载"};
    }
    if (video.mediaKeys) return {error:"播放器使用了内容保护，无法录制"};
    if (restricted()) return {error:"当前播放器展示广告或试看内容"};
    if (!video.videoWidth || !video.srcObject.getVideoTracks().some(t => t.readyState === "live")) {
      return {ready:false};
    }
    const noteId = address => {
      try {
        const u = new URL(address, location.href);
        if (!/^https?:$/.test(u.protocol) || u.username || u.password || u.port ||
            !["www.xiaohongshu.com","xiaohongshu.com"].includes(u.hostname)) return null;
        return /^\/(?:explore|discovery\/item)\/([0-9a-f]{16,32})\/?$/i.exec(u.pathname)?.[1].toLowerCase();
      } catch { return null; }
    };
    const meta = key => Array.from(document.head.querySelectorAll(
      `meta[property="${key}"],meta[name="${key}"]`
    ), tag => tag.content.trim());
    const canonical = Array.from(document.head.querySelectorAll('link[rel~="canonical"][href]'),
      link => link.getAttribute("href").trim());
    const identities = [...meta("og:url"), ...canonical].filter(Boolean);
    const matches = address => noteId(address) === String(workId).toLowerCase();
    if (location.protocol !== "https:" || !matches(location.href) || !identities.every(matches)) {
      return {error:"无法确认网页标注的视频属于这条小红书笔记"};
    }
    if (!identities.length) return {ready:false, waitingReason:"小红书已显示播放器，但网页尚未标明它对应的笔记"};
    const kinds = meta("og:type");
    const lengths = new Set(meta("og:videotime"));
    if (globalThis.__pvlInspectSource && kinds.length && kinds.every(s => /^video(?:\.|$)/i.test(s)) && lengths.size === 1) {
      const clock = /^(?:(\d{1,4}):([0-5]\d)|([0-9]{1,4})):([0-5]\d)$/.exec([...lengths][0]);
      const duration = clock ? Number(clock[1] || 0)*3600 + Number(clock[2] || clock[3])*60 + Number(clock[4]) : 0;
      const urls = new Set();
      for (const candidate of [...meta("og:video:secure_url"), ...meta("og:video:url"), ...meta("og:video")]) {
        try {
          const url = new URL(candidate);
          if (!/^https?:$/.test(url.protocol) || url.username || url.password || url.port ||
              !/(^|\.)xhscdn\.com$/.test(url.hostname)) continue;
          url.protocol = "https:";
          urls.add(url.href);
        } catch { /* Ignore malformed addresses. */ }
      }
      if (duration > 0 && urls.size === 1) return {source:[...urls][0], duration, published:true};
    }
    if (!video.srcObject.getAudioTracks().some(t => t.readyState === "live")) {
      return {error:"小红书播放器只提供了画面轨道，未能保存含声音的完整视频"};
    }
    return {error:"小红书播放器使用媒体流，无法核实完整音视频的起止时间"};
  }
  const loaded = visibleVideos.filter(v => v.currentSrc);
  const videos = loaded.length ? loaded : visibleVideos.filter(v => v.getAttribute("src") || v.querySelector("source[src]"));
  if (videos.length !== 1) return {ready:false, multiple:videos.length > 1};
  const video = videos[0];
  if (video.mediaKeys) return {error:"播放器使用了内容保护，无法录制"};
  if (video.duration === Infinity) return {error:"直播暂不支持自动录制"};
  if (!video.currentSrc || !Number.isFinite(video.duration) || video.duration <= 0 || !video.videoWidth) {
    if (!video.error && video.preload === "none") video.preload = "auto";
    return {ready:false};
  }
  const duration = video.duration;
  const originalURL = location.origin + location.pathname + location.search;
  const originalMedia = video.currentSrc;
  if (restricted()) return {error:"当前播放器展示广告或试看内容"};
  const declared = document.querySelector('meta[itemprop="duration"]')?.content || "";
  const iso = /^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$/i.exec(declared);
  if (iso) {
    const length = Number(iso[1]||0)*3600 + Number(iso[2]||0)*60 + Number(iso[3]||0);
    if (length > 0 && duration < length - Math.max(2,length*0.015)) return {error:"播放器时长短于作品标注，可能仅供试看"};
  }
  if (globalThis.__pvlInspectSource) return {source:video.currentSrc,duration};
  if (!video.captureStream || !self.MediaRecorder || !self.AudioContext) return {error:"此播放器环境不支持音视频录制"};

  const pending = [];
  let queued = 0, total = 0, stopped = false, failure = "", complete = false;
  let audioContext, recorder, timer, captured, audioStream;
  const state = {duration};
  Object.defineProperty(globalThis, "__pvlRecording", {value:state, configurable:true});
  const fail = msg => {
    failure = String(msg).slice(0,160);
    if (recorder && recorder.state !== "inactive") recorder.stop();
    else stopped = true;
  };
  const liveTrack = (stream, kind) => stream.getTracks().find(t => t.kind === kind && t.readyState === "live");
  const waitForTrack = async (stream, kind) => {
    // Finite media can attach selected tracks shortly after metadata is ready.
    for (let i = 0; i < 20 && !liveTrack(stream,kind); i++) await sleep(100);
    return liveTrack(stream,kind);
  };
  const run = async () => {
    video.pause();
    const wasLooping = video.loop;
    video.loop = false;
    video.playbackRate = 1;
    if (video.currentTime > 0.05 || video.seeking) {
      video.currentTime = 0;
      for (let i = 0; i < 80 && (video.seeking || video.currentTime > 0.15); i++) await sleep(100);
      if (video.seeking || video.currentTime > 0.15) throw Error("无法定位到作品开头");
    }
    captured = video.captureStream();
    const [picture, primarySound] = await Promise.all([waitForTrack(captured,"video"),waitForTrack(captured,"audio")]);
    let sound = primarySound;
    let separate;
    if (!sound) {
      const sources = Array.from(document.querySelectorAll("audio")).filter(a =>
        a.currentSrc && Number.isFinite(a.duration) && Math.abs(a.duration-duration) < 1);
      if (sources.length === 1 && sources[0].captureStream) {
        separate = sources[0];
        separate.pause(); separate.currentTime = 0; separate.playbackRate = 1;
        audioStream = separate.captureStream();
        sound = await waitForTrack(audioStream,"audio");
      }
    }
    if (!picture || !sound) throw Error("作品播放器没有提供可录制的完整音轨和画面");
    const stream = new MediaStream([picture,sound]);
    audioContext = new AudioContext();
    const analyser = audioContext.createAnalyser();
    const audioSource = audioContext.createMediaStreamSource(new MediaStream([sound]));
    audioSource.connect(analyser);
    await timeout(audioContext.resume(), 4000, "音频解码无法启动");
    const signal = new Uint8Array(analyser.fftSize);
    const canvas = document.createElement("canvas");
    canvas.width = 24; canvas.height = 16;
    const ctx = canvas.getContext("2d", {willReadFrequently:true});
    const mime = ["video/webm;codecs=vp8,opus","video/webm;codecs=vp9,opus"].find(t => MediaRecorder.isTypeSupported(t));
    if (!mime) throw Error("浏览器缺少 WebM 音视频编码器");
    recorder = new MediaRecorder(stream,{mimeType:mime,videoBitsPerSecond:2000000,audioBitsPerSecond:128000});
    let heard = false, seen = false, lastTime = 0, progressed = Date.now();
    recorder.ondataavailable = e => {
      if (!e.data.size) return;
      total += e.data.size; queued += e.data.size;
      if (total > 16*1024*1024*1024 || queued > 32*1024*1024) { fail("录制文件或等待写盘的数据超过上限"); return; }
      pending.push(e.data);
    };
    recorder.onerror = () => fail("浏览器编码失败");
    const sample = () => {
      if (!video.isConnected || video.mediaKeys || originalMedia !== video.currentSrc ||
          originalURL !== location.origin+location.pathname+location.search ||
          Math.abs(video.duration-duration) > 0.75 || restricted()) {
        fail("播放来源已切换或仅提供试看"); return;
      }
      if (!heard) { analyser.getByteTimeDomainData(signal); heard = signal.some(v => Math.abs(v-128)>2); }
      if (!seen && video.readyState >= 2) {
        try {
          ctx.drawImage(video,0,0,24,16);
          seen = ctx.getImageData(0,0,24,16).data.some((v,i)=>i%4!==3 && v>18);
        } catch { fail("当前来源不允许读取视频画面"); return; }
      }
      if (video.currentTime > lastTime + 0.03) { lastTime = video.currentTime; progressed = Date.now(); }
      if (Date.now() - progressed > 20000) fail("播放器长时间没有继续播放");
    };
    const tolerance = Math.min(0.25, duration * 0.05);
    let reachedEnd = false, resolveEnded, recordingStarted;
    const endEvent = new Promise(resolve => { resolveEnded = resolve; });
    const checkEnd = () => {
      if (!video.ended || Math.abs(video.currentTime-duration) > tolerance) return;
      sample();
      // A seek to the final frame also fires "ended". Check actual playback from the start.
      const played = video.played;
      let covered = 0;
      for (let i = 0; i < played.length; i++) {
        if (played.start(i) > covered + tolerance) return;
        covered = played.end(i);
      }
      const recordedSeconds = (performance.now() - recordingStarted) / 1000;
      reachedEnd = !failure && covered >= duration - tolerance && recordedSeconds >= duration - tolerance;
    };
    const onEnded = event => {
      if (event.target !== video || !event.isTrusted) return;
      // Read before a site's target listener rewinds the element or loads the next work.
      checkEnd();
      clearInterval(timer);
      if (recorder.state !== "inactive") recorder.stop();
      resolveEnded();
    };
    const onVideoError = () => { if (!reachedEnd) fail("来源播放中断"); };
    document.addEventListener("ended", onEnded, true);
    video.addEventListener("error", onVideoError);
    recorder.onstop = async () => {
      clearInterval(timer);
      if (!reachedEnd && !failure && Math.abs(video.currentTime-duration) <= Math.min(tolerance, 0.01)) {
        checkEnd();
        // Captured tracks can finish just before the media element dispatches "ended".
        if (!reachedEnd) await Promise.race([endEvent, sleep(300)]);
      }
      document.removeEventListener("ended", onEnded, true);
      video.removeEventListener("error", onVideoError);
      complete = !failure && heard && seen && reachedEnd;
      if (!complete && !failure) failure = !heard ? "没有检测到有效声音" : !seen ? "没有检测到有效画面" : "播放未完整结束";
      stopped = true;
      video.pause(); if (separate) separate.pause(); video.loop = wasLooping;
      audioContext.close().catch(()=>{});
      for (const s of [captured,audioStream]) if (s) s.getTracks().forEach(t=>t.stop());
    };
    recordingStarted = performance.now();
    recorder.start(750);
    timer = setInterval(sample,100);
    await timeout(Promise.all([video.play(),separate ? separate.play() : Promise.resolve()]),10000,"播放器不允许后台播放");
  };
  state.read = async () => {
    let encoded = "";
    if (pending.length) {
      const blob = pending.shift(); queued -= blob.size;
      if (blob.size > 8*1024*1024) throw Error("单个编码块超过写盘限制");
      const bytes = new Uint8Array(await blob.arrayBuffer());
      const parts = [];
      for (let offset=0; offset<bytes.length; offset+=32768) parts.push(String.fromCharCode(...bytes.subarray(offset,offset+32768)));
      encoded = btoa(parts.join(""));
    }
    return {encoded,done:stopped && !pending.length,complete,error:failure};
  };
  run().catch(e=>fail(e.message || "无法从作品播放器捕捉音视频"));
  return {ready:true,duration};
})()
