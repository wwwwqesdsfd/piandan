"""Exercise the XHS picture-only player with a real local Edge MediaStream."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from apps.desktop import browser_capture


class XhsStreamPlayerTests(unittest.TestCase):
    @unittest.skipUnless(browser_capture.available(edge_only=True), "需要 Edge 和浏览器连接组件")
    def test_declared_source_is_scoped_to_one_work_and_one_display(self):
        source = Path(browser_capture.__file__).with_name("player_capture.js").read_text(encoding="utf-8")
        # The head and stream are real DOM objects. Only the fixture's location is
        # substituted so this test can never open the site or contact its CDN.
        work = "123456789012345678abcdef"
        frame_url = "https://www.xiaohongshu.com/explore/" + work
        run = f"(() => {{ const location = new URL('{frame_url}'); return ({source}\n); }})()"
        with TemporaryDirectory() as scratch, browser_capture._browser(scratch, lambda: False, edge_only=True) as cdp:
            frame = cdp.call("Page.getFrameTree")["frameTree"]["frame"]
            context = browser_capture._frame_id(cdp, frame)

            def evaluate(js):
                return cdp.evaluate(js, context)

            evaluate(f"""
                globalThis.__pvlXhsWorkId = '{work}';
                globalThis.__pvlInspectSource = true;
                document.head.innerHTML = `<link rel="canonical" href="{frame_url}">
                    <meta property="og:url" content="{frame_url}">
                    <meta property="og:type" content="video.other">
                    <meta property="og:videotime" content="11:58">
                    <meta property="og:video" content="http://sns-video-v6.xhscdn.com/fixture.mp4">`;
                document.body.innerHTML = '<main class="note-container"><video width="320" height="180" autoplay muted></video></main>';
                globalThis.v = document.querySelector('video');
                globalThis.canvas = document.createElement('canvas');
                canvas.width=320; canvas.height=180;
                globalThis.stream = canvas.captureStream(10);
                v.srcObject=stream;
                globalThis.paint = setInterval(() => canvas.getContext('2d').fillRect(0,0,320,180), 50);
                v.play()
            """)
            self.assertTrue(evaluate("!v.currentSrc && v.videoWidth>0 && stream.getAudioTracks().length===0"))
            published = {"source": "https://sns-video-v6.xhscdn.com/fixture.mp4", "duration": 718, "published": True}
            self.assertEqual(evaluate(run), published)
            evaluate("document.querySelector('main').className='recommendations'")
            self.assertIn("原笔记", evaluate(run)["waitingReason"])
            evaluate("document.querySelector('main').className='note-container';"
                     "document.querySelector('link').setAttribute('href', '');"
                     "document.querySelector('meta[property=\"og:url\"]').content=''")
            self.assertIn("对应的笔记", evaluate(run)["waitingReason"])
            evaluate(f"document.querySelector('link').href='{frame_url}'")
            evaluate("globalThis.__pvlInspectSource = false")
            self.assertIn("画面轨道", evaluate(run)["error"])
            evaluate("globalThis.__pvlInspectSource = true; document.querySelector('link').href='https://example.org/'")
            self.assertIn("无法确认", evaluate(run)["error"])
            evaluate(f"document.querySelector('link').href='{frame_url}';"
                     "document.querySelector('meta[property=\"og:video\"]').content='https://xhscdn.com.example.org/evil'")
            self.assertIn("画面轨道", evaluate(run)["error"])
            evaluate("const copy=v.cloneNode();document.body.append(copy);copy.srcObject=stream")
            self.assertEqual(evaluate(run), {"ready": False, "multiple": True})
            evaluate("clearInterval(paint);stream.getTracks().forEach(t=>t.stop())")
