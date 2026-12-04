"""Read a thumbnail from a registered local video when no source cover is available."""

import base64
import tempfile
import time
from pathlib import Path

from . import browser_capture


FRAME = """
(async () => {
  const video = document.querySelector("video");
  if (!video) return null;
  video.pause();
  const deadline = performance.now() + 2800;
  const waitFor = async condition => {
    while (!condition() && performance.now() < deadline)
      await new Promise(resolve => setTimeout(resolve, 50));
    return condition();
  };
  if (!await waitFor(() => video.readyState >= 1 && video.videoWidth > 0)) return null;
  if (video.mediaKeys || !Number.isFinite(video.duration) || video.duration <= 0) return null;
  video.currentTime = Math.min(3, video.duration * 0.14);
  if (!await waitFor(() => !video.seeking && video.readyState >= 2)) return null;
  const scale = Math.min(1, 360 / video.videoWidth, 220 / video.videoHeight);
  const width = Math.max(1, Math.round(video.videoWidth * scale));
  const height = Math.max(1, Math.round(video.videoHeight * scale));
  video.controls = false;
  Object.assign(video.style, {
    position: "fixed", top: "0", left: "0", width: width + "px", height: height + "px",
    margin: "0", objectFit: "contain"
  });
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  return {width, height};
})()
"""


def thumbnail(path, cancelled):
    if cancelled() or not browser_capture.available():
        return None
    try:
        address = Path(path).resolve(strict=True).as_uri()
        with tempfile.TemporaryDirectory(prefix="cover-frame-") as folder:
            with browser_capture._browser(Path(folder), cancelled) as session:
                session.call("Page.navigate", {"url": address}, timeout=8)
                deadline = time.monotonic() + 4
                while not cancelled() and time.monotonic() < deadline:
                    root = session.call("Page.getFrameTree")["frameTree"]["frame"]
                    if root["url"] == address and root.get("mimeType", "").startswith("video/"):
                        size = session.evaluate(FRAME, browser_capture._frame_id(session, root))
                        if size:
                            # Capture only this frame of our registered local file, with controls removed.
                            clip = {"x": 0, "y": 0, "width": size["width"], "height": size["height"], "scale": 1}
                            result = session.call("Page.captureScreenshot", {"format": "jpeg", "quality": 84, "clip": clip})
                            raw = base64.b64decode(result["data"], validate=True)
                            if 0 < len(raw) <= 1024 * 1024 and raw.startswith(b"\xff\xd8\xff"):
                                return "image/jpeg", raw
                            return None
                    time.sleep(0.1)
    except (KeyError, OSError, RuntimeError, ValueError):
        return None
    return None
