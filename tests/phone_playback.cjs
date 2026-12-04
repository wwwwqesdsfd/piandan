// Exercise the paired phone UI using two temporary services and an installed browser.
// Set PHONE_TEST_BROWSER=webkit to check page behavior in Safari's browser engine.
// Optional QR_PYTHON_PATH points to Python with OpenCV to decode the actual QR pixels.
"use strict";

const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const {spawn, spawnSync} = require("node:child_process");
const {once} = require("node:events");

const project = path.resolve(__dirname, "..");
const sample = path.join(project, "apps", "recorder", "sample.webm");
const loopback = "127.0.0.1";
const python = process.env.PYTHON_PATH || "python";

async function startService(args, portPattern, children) {
  const child = spawn(python, ["-B", ...args], {
    cwd: project, windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
    env: {...process.env, PYTHONIOENCODING: "utf-8", PYTHONUNBUFFERED: "1"},
  });
  children.push(child);
  return new Promise((resolve, reject) => {
    let log = "";
    const timer = setTimeout(() => finish(new Error("Temporary service startup timed out")), 20000);
    const exited = code => finish(new Error("Temporary service exited at startup (" + code + ")"));
    function finish(error, port) {
      clearTimeout(timer); child.off("error", finish); child.off("exit", exited);
      for (const stream of [child.stdout, child.stderr]) { stream.off("data", read); stream.resume(); }
      if (error) reject(error); else resolve("http://" + loopback + ":" + port);
    }
    function read(data) {
      log = (log + data.toString()).slice(-4000);
      const m = portPattern.exec(log);
      if (m) finish(null, m[1]);
    }
    child.stdout.on("data", read); child.stderr.on("data", read);
    child.once("exit", exited); child.once("error", finish);
  });
}

async function stopService(child) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return;
  const exit = once(child, "exit");
  child.kill();
  await exit;
}

async function desktopPair(browser, desktop) {
  const management = await browser.newPage();
  const response = management.waitForResponse(r => new URL(r.url()).pathname === "/api/pairing");
  await management.goto(desktop + "/static/pair.html");
  const entries = (await (await response).json()).entries;
  const entry = entries.find(row => new URL(row.url).hostname === loopback);
  assert.ok(entry && entry.qr, "Pairing should include a QR for the fixture network");
  await management.waitForFunction(() => {
    const qr = document.querySelector("#qr");
    return qr && !qr.hidden && qr.complete && qr.naturalWidth > 100;
  });
  const png = await management.locator("#qr").getAttribute("src");
  assert.ok(png === entry.qr);
  if (process.env.QR_PYTHON_PATH) {
    const decode = [
      "import base64,cv2,hashlib,numpy as np,sys",
      "im=cv2.imdecode(np.frombuffer(base64.b64decode(sys.stdin.buffer.read()),np.uint8),cv2.IMREAD_GRAYSCALE)",
      "url=cv2.QRCodeDetector().detectAndDecode(im)[0]",
      "assert url",
      "print(hashlib.sha256(url.encode()).hexdigest())",
    ].join("\n");
    const qr = spawnSync(process.env.QR_PYTHON_PATH, ["-B", "-c", decode], {
      input: png.split(",")[1], encoding: "utf8", windowsHide: true, timeout: 15000,
    });
    assert.equal(qr.status, 0, "Could not decode the pairing QR");
    assert.ok(qr.stdout.trim() === crypto.createHash("sha256").update(entry.url).digest("hex"),
      "Rendered QR must decode to the paired phone URL");
  }
  await management.close();
  return entry.url;
}

async function checkMediaRange(page, expectedBytes) {
  const result = await page.locator("#phone-video").evaluate(async video => {
    const url = new URL(video.src);
    const response = await fetch(url, {headers:{Range:"bytes=4096-4111"}});
    return {path:url.pathname, hasQuery:!!url.search, sameOrigin:url.origin===location.origin,
      status:response.status, range:response.headers.get("Content-Range"),
      bytes:Array.from(new Uint8Array(await response.arrayBuffer()))};
  });
  assert.match(result.path, /^\/v1\/mobile\/media\/\d+$/);
  assert.ok(result.sameOrigin && !result.hasQuery);
  assert.equal(result.status,206);
  assert.equal(result.range,"bytes 4096-4111/"+expectedBytes.length);
  assert.deepEqual(result.bytes,Array.from(expectedBytes.subarray(4096,4112)));
  return result.path;
}

async function playAndSeek(page) {
  const video = page.locator("#phone-video");
  await video.waitFor({state:"visible"});
  await page.waitForFunction(() => {
    const el = document.querySelector("#phone-video");
    return el.videoWidth > 0 && Number.isFinite(el.duration) && el.currentTime > 0.1 && !el.error;
  });
  const decoded = await video.evaluate(async el => {
    el.pause();
    const seeked = new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("Seek timed out")), 8000);
      el.addEventListener("seeked", () => { clearTimeout(timeout); resolve(); }, {once:true});
    });
    el.currentTime = 2.2;
    await seeked;
    const data = await fetch(el.currentSrc);
    const audio = await new OfflineAudioContext(1, 1, 48000).decodeAudioData(await data.arrayBuffer());
    const channel = audio.getChannelData(0);
    let energy = 0;
    for (const value of channel) energy += value*value;
    return {at:el.currentTime, seconds:el.duration, width:el.videoWidth, height:el.videoHeight,
      rms:Math.sqrt(energy/channel.length)};
  });
  assert.ok(Math.abs(decoded.at-2.2)<0.3 && Math.abs(decoded.seconds-4)<0.5 && decoded.rms>0.002);
  return decoded;
}

async function checkSharedQueue(page, desktop, inbox, linkId, importedItem, mediaPath, bytes, canDecode) {
  const desktopQueue = async () => (await (await fetch(desktop + "/api/playlist")).json()).item_ids;
  const phoneOrder = () => page.locator("#queue-items li[data-item-id]").evaluateAll(
    rows => rows.map(row => Number(row.dataset.itemId)));
  const linkRow = page.locator(`#queue-items [data-item-id="${linkId}"]`);
  const importedRow = page.locator(`#queue-items [data-item-id="${importedItem.item_id}"]`);
  const video = page.locator("#phone-video");
  const mutate = async control => {
    const response = page.waitForResponse(r => new URL(r.url()).pathname === "/v1/mobile/playlist" && r.request().method() === "POST");
    await control.click();
    assert.ok((await response).ok());
  };

  // Attach a real playable file to the submitted link as if the desktop worker had saved it.
  const saved = await fetch(desktop + "/api/items/" + linkId + "/import", {
    method:"POST", body:bytes, headers:{"X-Library-Request":"1","Content-Type":"application/octet-stream",
      "X-File-Name":"saved-link.webm","X-Coverage":"full"}
  });
  assert.equal(saved.status, 201);
  const linkedMedia = (await saved.json()).media_id;
  await page.locator("#show-playlist").click();
  await linkRow.waitFor();
  assert.deepEqual(await phoneOrder(), await desktopQueue());
  await mutate(importedRow.locator(".queue-up"));
  await page.waitForFunction(id => Number(document.querySelector("#queue-items [data-item-id]")?.dataset.itemId) === id, importedItem.item_id);
  assert.deepEqual(await desktopQueue(), [importedItem.item_id, linkId]);
  await page.reload();
  await importedRow.waitFor();
  assert.deepEqual(await phoneOrder(), [importedItem.item_id, linkId]);
  if (canDecode) {
    for (const id of [importedItem.item_id, linkId]) {
      const resume = await fetch(desktop + "/api/items/" + id + "/watch", {
        method:"POST",headers:{"X-Library-Request":"1","Content-Type":"application/json"},
        body:JSON.stringify({watch_state:"watching",last_position_seconds:2})
      });
      assert.ok(resume.ok);
    }
    await page.evaluate(id => localStorage.setItem("video-library.last-queued",String(id)), linkId);
    await page.reload();
    await importedRow.waitFor();
    // A single favorite still remembers its position, even with the same file first in the queue.
    await page.locator("#show-library").click();
    await page.locator(`#phone-items [data-item-id="${importedItem.item_id}"] .play-action`).click();
    await page.waitForFunction(() => {
      const v = document.querySelector("#phone-video");
      return !v.paused && !v.seeking && v.currentTime >= 2;
    });
    await video.evaluate(el => el.pause());
    await page.locator("#show-playlist").click();
    assert.equal(await page.locator("#queue-play").innerText(), "自动连播");
    await page.locator("#queue-play").click();
    await page.waitForFunction(route => {
      const el = document.querySelector("#phone-video");
      return new URL(el.currentSrc || location.href).pathname === route && !el.paused && !el.seeking && el.currentTime < 1;
    }, mediaPath);
    await video.evaluate(el => { el.currentTime = el.duration - .12; });
    await page.waitForFunction(route => {
      const el = document.querySelector("#phone-video");
      return new URL(el.currentSrc || location.href).pathname === route && !el.paused && el.currentTime > .05 && el.currentTime < 1;
    }, "/v1/mobile/media/" + linkedMedia);
    await video.evaluate(el => { el.currentTime = 1.4; });
    await page.waitForFunction(() => {
      const el = document.querySelector("#phone-video");
      return !el.seeking && el.currentTime >= 1.4;
    });
    await page.locator("#queue-play").click();
    await page.waitForFunction(() => document.querySelector("#phone-video").paused);
    await page.waitForFunction(async id => {
      const response = await fetch("/v1/mobile/items",{headers:{"X-Library-Request":"1"}});
      const item = (await response.json()).items.find(v => v.item_id === id);
      return item.watch_state === "watching" && item.last_position_seconds >= 1;
    }, linkId);
    const watched = (await (await fetch(desktop + "/api/items")).json()).items;
    assert.equal(watched.find(item => item.item_id === importedItem.item_id).watch_state, "watched");
    assert.ok(watched.find(item => item.item_id === linkId).last_position_seconds >= 1);
    assert.equal(await page.locator("#queue-play").innerText(), "恢复连播");
    await page.locator("#queue-play").click();
    await page.waitForFunction(() => {
      const v=document.querySelector("#phone-video"); return !v.paused && v.currentTime >= 1.4;
    });
    await video.evaluate(el => { el.currentTime = el.duration - .15; });
    await page.getByText("播放列表已播完。", {exact:true}).waitFor();
    assert.ok(await video.evaluate(el => el.ended));
    assert.equal(await page.locator("#queue-play").innerText(),"自动连播");
  }
  await mutate(importedRow.locator(".queue-membership"));
  await importedRow.waitFor({state:"detached"});
  assert.deepEqual(await desktopQueue(), [linkId]);
  await page.locator("#show-library").click();
  const savedCard = page.locator(`#phone-items li[data-item-id="${importedItem.item_id}"]`);
  await savedCard.waitFor();
  const accessible = await page.request.get(inbox + mediaPath, {headers:{Range:"bytes=0-15"}});
  assert.equal(accessible.status(),206);
  await mutate(savedCard.locator(".queue-membership"));
  assert.deepEqual(await desktopQueue(), [linkId, importedItem.item_id]);
}

async function workflow(browser, desktop, inbox, inboxData) {
  const pairUrl = await desktopPair(browser, desktop);
  assert.ok(new URL(pairUrl).origin === inbox);
  const phone = await browser.newContext({viewport:{width:390,height:844}, isMobile:true, hasTouch:true});
  const page = await phone.newPage();
  const exchange = page.waitForResponse(r => new URL(r.url()).pathname === "/v1/mobile/session");
  await page.goto(pairUrl);
  const paired = await exchange;
  assert.equal(paired.status(), 200, "The browser must be able to exchange the QR credential");
  const sessionCookie = await paired.headerValue("set-cookie");
  assert.ok(/; HttpOnly\b/i.test(sessionCookie) && /; SameSite=Strict\b/i.test(sessionCookie), "The session cookie must be private");
  await page.locator("#library-content").waitFor({state:"visible"});
  assert.ok(!new URL(page.url()).hash, "The page should discard pairing credentials from its URL");
  const cookies = await phone.cookies(inbox+"/v1/mobile/items");
  const exposed = await page.evaluate(() => document.cookie);
  assert.ok(!cookies.some(cookie => cookie.httpOnly && exposed.includes(cookie.value)));
  // A bookmarked page and a paired session must suffice without a submission token.
  await page.evaluate(() => localStorage.removeItem("video-library.submit-token"));
  await page.goto(inbox + "/mobile/index.html");
  await page.locator("#library-content").waitFor({state:"visible"});
  await page.locator("#show-collect").click();
  assert.equal(await page.locator(".history").evaluate(details => details.open), false);
  await page.locator("#share-text").fill("【手机链接验收】 https://www.bilibili.com/video/BV1TESTCASEB");
  const post = page.waitForResponse(r => new URL(r.url()).pathname === "/v1/mobile/submissions" && r.request().method() === "POST");
  await page.locator("#submit").click();
  assert.equal((await post).status(), 201);
  await page.locator("#see-collection").click();
  const savedLink = page.locator("#phone-items li").filter({hasText:"手机链接验收"});
  await savedLink.waitFor({timeout:45000});
  assert.equal(await savedLink.locator("h2").textContent(), "手机链接验收");
  assert.equal(await savedLink.locator(".item-platform").getAttribute("data-platform"), "bilibili");

  const bytes = await fs.readFile(sample);
  await page.locator("#import-file").setInputFiles({name:"手机测试短片.webm", mimeType:"video/webm", buffer:bytes});
  const imported = page.waitForResponse(r => new URL(r.url()).pathname === "/v1/mobile/import" && r.request().method() === "POST");
  await page.locator("#upload-file").click();
  const uploaded = await imported;
  assert.ok(uploaded.ok());
  const importedItem = await uploaded.json();
  const entry = page.locator("#phone-items li").filter({hasText:"手机测试短片"});
  await entry.getByRole("button", {name:"播放",exact:true}).click();
  assert.equal(await entry.locator("h2").textContent(), "手机测试短片");
  assert.equal(await entry.locator("p").count(), 0);
  const mediaPath = await checkMediaRange(page, bytes);
  // Playwright's Windows WebKit is useful for request checks but has a different decoder from iOS Safari.
  const windowsWebKit = process.platform === "win32" && browser.browserType().name() === "webkit";
  const decoded = windowsWebKit ? null : await playAndSeek(page);
  await page.reload(); await page.locator("#show-library").click();
  await entry.getByRole("button", {name:"播放",exact:true}).waitFor();
  const [{item_id:linkId}] = (await (await fetch(desktop + "/api/items")).json()).items.filter(item => item.item_id !== importedItem.item_id);
  await checkSharedQueue(page, desktop, inbox, linkId, importedItem, mediaPath, bytes, !windowsWebKit);
  const sharedText = "稍后提交的分享文字";
  await page.goto(inbox + "/mobile/index.html?text=" + encodeURIComponent(sharedText));
  await page.locator("#collect-view").waitFor({state:"visible"});
  assert.equal(await page.locator("#share-text").inputValue(), sharedText);
  assert.ok(!new URL(page.url()).search, "The web share target should discard share text from the address");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));

  const visitor = await browser.newContext({extraHTTPHeaders:{"X-Library-Request":"1"}});
  for (const [method, route] of [["get","/v1/mobile/items"],["get",mediaPath],["head",mediaPath],
    ["get","/v1/mobile/covers/1"],["head","/v1/mobile/covers/1"],["post","/v1/mobile/import"],
    ["get","/v1/mobile/playlist"],["post","/v1/mobile/playlist"],["post","/v1/mobile/submissions"],["post","/v1/mobile/items/" + linkId + "/watch"]]) {
    const response = await visitor.request[method](inbox + route);
    assert.ok([401,403].includes(response.status()), "Unpaired phone must not access "+route);
  }
  const submit = (await fs.readFile(path.join(inboxData,"submit.token"),"utf8")).trim();
  const limited = await visitor.request.post(inbox+"/v1/mobile/session",{headers:{Authorization:"Bearer "+submit}});
  assert.ok([401,403].includes(limited.status()), "A collection-only QR cannot grant video library access");
  await visitor.close();

  await page.locator("#pair-toggle").click();
  const logout = page.waitForResponse(r => new URL(r.url()).pathname === "/v1/mobile/logout");
  await page.locator("#forget").click();
  assert.equal((await logout).status(), 200, "The browser must be able to revoke its session");
  assert.equal((await phone.request.get(inbox+"/v1/mobile/items")).status(), 401);
  await phone.close();
  console.log("PASS phone pairing, cookie-only collection, local import, shared queue order and membership, private byte ranges and logout");
  if (decoded) console.log("PASS favorite resume, ordered autoplay from zero, pause, resume, end of queue and saved progress");
  if (decoded) console.log("PASS playback with seek: "+decoded.width+"x"+decoded.height+", "+
    decoded.seconds.toFixed(2)+" s, audio RMS "+decoded.rms.toFixed(4));
}

async function main() {
  const parent = await fs.realpath(os.tmpdir());
  const data = await fs.mkdtemp(path.join(parent,"pvl-phone-test-"));
  const children=[];
  let browser;
  try {
    for (const name of ["TEMP","TMP","TMPDIR"]) process.env[name]=data;
    const {chromium, webkit} = require("playwright");
    const inboxData=path.join(data,"inbox"), library=path.join(data,"library");
    const inbox = await startService(["-m","apps.inbox.service","--data-dir",inboxData,
      "--library-dir",library,"--port","0","--host",loopback],/Inbox listening on 127\.0\.0\.1:(\d+)/,children);
    // Restrict the demo QR and both real services to loopback on random ports.
    const boot = "from apps.desktop import pairing,service,video_metadata; pairing.lan_addresses=lambda:[('127.0.0.1','test network')]; video_metadata.lookup=lambda *args:('样片作者',None); service.main()";
    const desktop=await startService(["-c",boot,"--data-dir",library,"--port","0","--lan","--inbox-url",inbox,
      "--sync-token-file",path.join(inboxData,"sync.token"),"--submit-token-file",path.join(inboxData,"submit.token"),
      "--phone-token-file",path.join(inboxData,"phone.token")],
      /http:\/\/127\.0\.0\.1:(\d+)\//,children);
    const pause=await fetch(desktop+"/api/recording",{method:"POST",headers:{"X-Library-Request":"1","Content-Type":"application/json"},
      body:JSON.stringify({enabled:false})});
    assert.ok(pause.ok,"The isolated test should not fetch external works");
    browser=process.env.PHONE_TEST_BROWSER === "webkit" ? await webkit.launch({headless:true})
      : await chromium.launch(process.env.CHROME_PATH ? {headless:true,executablePath:process.env.CHROME_PATH} : {channel:"chrome",headless:true});
    await workflow(browser,desktop,inbox,inboxData);
  } finally {
    try {if(browser) await browser.close();}
    finally {
      await Promise.all(children.map(stopService));
      const actual=await fs.realpath(data);
      assert.equal(path.dirname(actual),parent);
      assert.ok(path.basename(actual).startsWith("pvl-phone-test-") && !(await fs.lstat(data)).isSymbolicLink());
      await fs.rm(data,{recursive:true,maxRetries:5,retryDelay:250});
      await assert.rejects(fs.stat(data),{code:"ENOENT"});
    }
  }
}

main().catch(error => {
  console.error(error.message.replace(/#[^\s"']+/g,"#(hidden)"));
  process.exitCode=1;
});
