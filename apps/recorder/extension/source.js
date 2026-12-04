// Chrome's isolated content-script world, injected into the top document on request.
(() => {
  if (globalThis.personalVideoSource) return;
  let active;
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  function report(session, op, reason) {
    return chrome.runtime.sendMessage({ target: "worker", op, id: session.id, reason }).catch(() => {});
  }
  function release(session) {
    if (active !== session) return;
    active = undefined;
    for (const [target, name, handler] of session.listeners) target.removeEventListener(name, handler);
    clearInterval(session.watch);
    session.video.pause();
  }
  function on(session, target, name, handler) {
    target.addEventListener(name, handler);
    session.listeners.push([target, name, handler]);
  }
  function visibleBox(video) {
    const box = video.getBoundingClientRect();
    const style = getComputedStyle(video);
    return box.width >= 32 && box.height >= 32 && box.left >= -2 && box.top >= -2 &&
      box.right <= innerWidth + 2 && box.bottom <= innerHeight + 2 &&
      style.visibility === "visible" && Number(style.opacity) > 0 ? box : null;
  }
  function sameView(session) {
    const box = visibleBox(session.video);
    return box && ["x", "y", "width", "height"].every(key => Math.abs(box[key] - session.box[key]) <= 3)
      && session.viewWidth === innerWidth && session.viewHeight === innerHeight;
  }
  async function prepare(id) {
    if (active) release(active);
    const videos = document.querySelectorAll("video");
    if (videos.length !== 1 || document.querySelector("audio,iframe,frame")) throw Error("需为仅含一个视频的独立页面，且不能有音频或嵌入框架。");
    const video = videos[0];
    const src = new URL(video.currentSrc || video.src || video.querySelector("source")?.src || "", location.href);
    if (src.origin !== location.origin || !/^https?:$/.test(src.protocol) || video.mediaKeys || video.srcObject) {
      throw Error("仅支持本页同源的普通视频文件。");
    }
    if (video.readyState < 1 || !Number.isFinite(video.duration) || video.duration <= 0 || video.duration > 1200) {
      throw Error("请等待视频加载时长，单次最长支持 20 分钟。");
    }
    if (video.loop || video.muted || video.volume === 0 || video.playbackRate !== 1) {
      throw Error("请关闭循环、取消播放器静音，并设为正常播放速度。");
    }
    const duration = video.duration;
    video.pause();
    video.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" });
    if (video.currentTime !== 0) video.currentTime = 0;
    const deadline = Date.now() + 6000;
    while (video.seeking || video.currentTime > 0.12 || video.readyState < 2 || !video.videoWidth) {
      if (Date.now() > deadline) throw Error("播放器未能在起点准备好首帧。");
      await wait(60);
    }
    const box = visibleBox(video);
    if (!box) throw Error("播放器需要完整显示在标签页内，请调整页面缩放或窗口大小。");
    const session = { id, video, listeners: [], src: video.currentSrc, page: location.href, duration,
      box, viewWidth: innerWidth, viewHeight: innerHeight };
    active = session;
    const left = Math.max(0, box.left), top = Math.max(0, box.top);
    const right = Math.min(innerWidth, box.right), bottom = Math.min(innerHeight, box.bottom);
    if (right <= left || bottom <= top) { release(session); throw Error("视频画面未显示在标签页内。"); }
    return { duration, region: [left / innerWidth, top / innerHeight,
      (right - left) / innerWidth, (bottom - top) / innerHeight] };
  }
  function play(id) {
    const session = active;
    if (!session || session.id !== id) throw Error("播放器准备状态已改变。");
    const v = session.video;
    const end = (op, reason) => {
      if (active !== session) return;
      release(session);
      report(session, op, reason);
    };
    on(session, v, "ended", () => {
      const ranges = v.played;
      const whole = v.ended && ranges.length === 1 && ranges.start(0) < .25 &&
        ranges.end(0) >= session.duration - .25 && v.currentSrc === session.src && sameView(session);
      end(whole ? "ended" : "partial", whole ? "已播放到结尾" : "未能确认完整播放范围");
    });
    for (const name of ["error", "emptied", "encrypted", "seeking", "ratechange", "volumechange"]) {
      on(session, v, name, () => end("partial", "播放内容或播放设置发生变化"));
    }
    on(session, v, "pause", () => {
      if (!v.ended) end("partial", "播放已暂停");
    });
    on(session, window, "pagehide", () => end("discard", "原页面已关闭或跳转"));
    let lastTime = 0, lastProgress = Date.now();
    session.watch = setInterval(() => {
      if (location.href !== session.page || !v.isConnected || v.currentSrc !== session.src ||
          document.querySelectorAll("video,audio,iframe,frame").length !== 1) {
        end("discard", "目标页面或媒体已改变");
      } else if (!sameView(session)) {
        end("partial", "播放器位置或窗口大小发生变化");
      } else if (v.currentTime > lastTime + .01) {
        lastTime = v.currentTime;
        lastProgress = Date.now();
      } else if (Date.now() - lastProgress > 20000) end("partial", "播放长时间没有进展");
    }, 1000);
    return v.play().then(() => true);
  }
  globalThis.personalVideoSource = {
    prepare, play, release(id) { if (active?.id === id) release(active); }
  };
})();
