// Optional developer test: Node 18+, Playwright, installed Chrome, Python 3.8+.
// Run: node tests/browser_workflow.cjs   (optional CHROME_PATH, PYTHON_PATH, NODE_PATH)
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const {spawn} = require("node:child_process");
const {once} = require("node:events");

const project = path.resolve(__dirname, "..");
const host = "127.0.0.1";
const localUrl = port => `http://${host}:${port}`;

function launchService(module, args, portPattern, children, boot) {
  const entry = boot ? ["-c", boot] : ["-m", module];
  const child = spawn(process.env.PYTHON_PATH || "python", ["-B", ...entry, ...args], {
    cwd: project, windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
    env: {...process.env, PYTHONIOENCODING: "utf-8", PYTHONUNBUFFERED: "1"},
  });
  children.push(child);
  return new Promise((resolve, reject) => {
    let log = "";
    const timer = setTimeout(() => finish(new Error(`${module} startup timed out: ${log}`)), 20000);
    const earlyExit = code => finish(new Error(`${module} exited (${code}): ${log}`));
    function finish(error, port) {
      clearTimeout(timer);
      child.stdout.off("data", inspect);
      child.stderr.off("data", inspect);
      child.off("error", finish);
      child.off("exit", earlyExit);
      child.stdout.resume();
      child.stderr.resume();
      if (error) reject(error); else resolve(localUrl(port));
    }
    function inspect(chunk) {
      log = (log + chunk.toString()).slice(-4000);
      const match = portPattern.exec(log);
      if (match) finish(null, Number(match[1]));
    }
    child.stdout.on("data", inspect);
    child.stderr.on("data", inspect);
    child.once("error", finish);
    child.once("exit", earlyExit);
  });
}

async function stopService(child) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return;
  const exited = once(child, "exit");
  child.kill();
  await exited;
}

async function checkPlayback(page, media) {
  await page.getByRole("button", {name: "播放本地完整版", exact: true}).click();
  await page.waitForFunction(() => {
    const video = document.querySelector("#player video");
    return video && video.videoWidth > 0 && video.currentTime > 0.2 && !video.error;
  });
  const result = await page.evaluate(async id => {
    const video = document.querySelector("#player video");
    const url = new URL("/api/media/" + id, location.origin).href;
    const range = await fetch(url, {headers: {Range: "bytes=0-15"}});
    const firstBytes = new Uint8Array(await range.arrayBuffer());
    const full = await fetch(url);
    if (!full.ok) throw new Error("Cannot fetch the saved recording");
    const decoder = new OfflineAudioContext(1, 1, 48000);
    const sound = await decoder.decodeAudioData(await full.arrayBuffer());
    const channel = sound.getChannelData(0);
    let energy = 0;
    for (const sample of channel) energy += sample * sample;
    return {source: video.currentSrc, expected: url, width: video.videoWidth, height: video.videoHeight,
      duration: video.duration, soundSeconds: sound.duration, rms: Math.sqrt(energy / channel.length),
      status: range.status, contentRange: range.headers.get("Content-Range"), prefix: [...firstBytes]};
  }, media.media_id);
  assert.equal(result.source, result.expected);
  assert.equal(result.status, 206);
  assert.equal(result.contentRange, `bytes 0-15/${media.byte_size}`);
  assert.equal(result.prefix.length, 16);
  assert.deepEqual(result.prefix.slice(0, 4), [0x1a, 0x45, 0xdf, 0xa3]);
  assert.ok(result.width > 0 && result.height > 0);
  assert.ok(Math.abs(result.duration - 4) < 0.8, "recorded video duration");
  assert.ok(Math.abs(result.soundSeconds - 4) < 0.8 && result.rms > 0.001, "audible decoded soundtrack");
  return result;
}

async function checkChatBatch(phone, collection, inbox, desktop) {
  const xhs = "https://xhslink.cn/o/pvlUnit";
  const bili = "https://www.bilibili.com/video/BV1TESTCASEB";
  const douyin = "https://v.douyin.com/pvlUnit/";
  const expected = [xhs, bili, douyin];
  const privateNote = "测试聊天备注，不应进入收藏";
  await phone.locator("#batch-mode").check();
  await phone.locator("#share-text").fill(privateNote + " https://unrelated.invalid/article");
  assert.ok(await phone.locator("#submit").isDisabled());
  await phone.locator("#share-text").fill([
    privateNote,
    "发件人甲 " + xhs.replace("https:", "http:") + "。",
    "发件人乙 " + bili + " 另一个网站 https://unrelated.invalid/article",
    "重复分享 " + xhs + " 以及 " + bili,
    "还有这个 " + douyin,
  ].join("\n"));
  assert.deepEqual(await phone.locator("#batch-links li").allTextContents(), expected);
  assert.equal(await phone.evaluate(() => sessionStorage.getItem("video-library.draft")), "");
  const sent = [];
  const inspect = request => {
    if (request.url() === inbox + "/v1/submissions" && request.method() === "POST")
      sent.push(request.postDataJSON().raw_share_text);
  };
  phone.on("request", inspect);
  try {
    await phone.locator("#submit").click();
    await phone.waitForFunction(() => document.querySelector("#feedback").textContent.includes("已收下 3 / 3 条"));
  } finally {
    phone.off("request", inspect);
  }
  assert.deepEqual(sent, expected);
  const sync = collection.waitForResponse(r => r.url() === desktop + "/api/sync" && r.request().method() === "POST");
  await collection.locator("#sync").click();
  assert.equal((await sync).status(), 200);
  const items = await collection.evaluate(async () => (await (await fetch("/api/items")).json()).items);
  assert.deepEqual(items.slice(-3).map(item => item.raw_share_text), expected);
  assert.deepEqual(items.slice(-3).map(item => item.platform), ["xiaohongshu", "bilibili", "douyin"]);
  console.log("PASS chat batch → three ordered URL-only submissions and library items across all three platforms");
}

async function checkPlaylist(collection, desktop, recordedItem) {
  const rows = collection.locator("#list .item");
  await rows.nth(3).waitFor();
  const titles = () => rows.locator(".item-title").allTextContents();
  const card = id => collection.locator(`.collection-card[data-item-id="${id}"]`);
  const queueRow = id => collection.locator(`.playlist-row[data-item-id="${id}"]`);
  const playlistPost = () => collection.waitForResponse(response =>
    new URL(response.url()).pathname === "/api/playlist" && response.request().method() === "POST");
  const settings = collection.locator("#sidebar-settings");
  const pairing = settings.getByRole("link", {name:"手机配对"});
  assert.equal(await pairing.isVisible(), false);
  await settings.locator("summary").click();
  assert.equal(await pairing.isVisible(), true);
  await settings.locator("summary").click();

  const recent = await titles();
  const favorites = await (await collection.request.get(desktop + "/api/items")).json();
  const expected = favorites.items.sort((a,b) => b.created_at - a.created_at || b.item_id - a.item_id);
  assert.deepEqual(recent, expected.map(item => item.title));
  assert.equal(await collection.locator("#list.collection-grid .collection-card").count(), expected.length);
  assert.equal(await collection.locator("[data-view=pending]").count(), 0);
  assert.deepEqual(await rows.evaluateAll(nodes => nodes.map(row => row.firstElementChild.dataset.platform)),
    expected.map(item => item.platform));
  assert.equal(await collection.locator(".source-card").count(), 0);
  assert.equal(await collection.locator("#platform").isVisible(), true);
  assert.equal(await collection.locator("#queue-filter").isVisible(), true);
  assert.equal(await collection.locator("#queue-play").isVisible(), false);
  const douyin = expected.find(item => item.platform === "douyin");
  await card(douyin.item_id).getByText("样片作者", {exact: true}).waitFor();
  const cover = card(douyin.item_id).locator("img");
  await cover.scrollIntoViewIfNeeded();
  await collection.waitForFunction(id => {
    const img = document.querySelector(`.collection-card[data-item-id="${id}"] img`);
    return img && img.complete && img.naturalWidth > 0;
  }, douyin.item_id);
  await collection.locator("#platform").selectOption("douyin");
  assert.deepEqual(await titles(), [douyin.title]);
  await collection.locator("#platform").selectOption("");
  const playlistIds = async () => (await (await collection.request.get(desktop + "/api/playlist")).json()).item_ids;
  const initial = await playlistIds();
  assert.deepEqual([...initial].sort(), expected.map(item => item.item_id).sort());
  assert.equal(initial[0], recordedItem.item_id);

  const management = collection.locator("#item-management");
  const recording = collection.locator("#background-settings");
  assert.equal(await management.evaluate(panel => panel.open), false);
  await management.locator(":scope > summary").click();
  assert.equal(await collection.locator("#import-media").isVisible(), true);
  await recording.locator(":scope > summary").click();
  assert.equal(await collection.locator("#recording-toggle").isVisible(), true);
  const queueTab = collection.locator("#tabs [data-view=playlist]");
  await queueTab.click();
  assert.equal(await management.isVisible(), false);
  assert.equal(await recording.isVisible(), false);
  assert.equal(await collection.locator("#nas-folder-expiry").isVisible(), false);
  assert.equal(await collection.locator("#import-media").isVisible(), false);
  assert.equal(await collection.locator("#list.collection-grid").count(), 0);
  assert.equal(await collection.locator("#queue-filter").isVisible(), false);
  assert.equal(await collection.locator("#queue-play").isVisible(), true);
  const auto = collection.locator("#queue-auto-add");
  assert.equal(await auto.isChecked(), true);
  const preference = playlistPost();
  await auto.uncheck();
  assert.equal((await (await preference).json()).auto_add, false);
  assert.equal(await collection.locator("#item-details").evaluate(details => details.open), false);
  assert.equal(await collection.getByRole("button", {name:"从头播放", exact:true}).count(), 0);
  const readOrder = () => collection.locator(".playlist-row").evaluateAll(nodes => nodes.map(row => Number(row.dataset.itemId)));
  assert.deepEqual(await readOrder(), initial);
  assert.equal(await rows.locator(".item-platform").count(), initial.length);
  assert.equal(await collection.locator(".playlist-handle").first().innerText(), "");
  const reordered = playlistPost();
  const source = await collection.locator(".playlist-handle").last().boundingBox();
  const row = await collection.locator(".playlist-row").last().boundingBox();
  const target = await collection.locator(".playlist-row").first().boundingBox();
  const x = source.x + source.width / 2, grabY = source.y + source.height / 2, dropY = target.y + 7;
  await collection.mouse.move(x, grabY);
  await collection.mouse.down();
  await collection.mouse.move(x, dropY, {steps:12});
  const preview = collection.locator(".playlist-drag-preview");
  await preview.waitFor();
  await collection.waitForFunction(expectedTop => {
    const active = document.querySelector(".playlist-drag-preview");
    return active && Math.abs(active.getBoundingClientRect().top - expectedTop) < 3;
  }, row.y + dropY - grabY);
  await collection.mouse.up();
  assert.equal((await reordered).status(), 200);
  const order = [initial.at(-1), ...initial.slice(0,-1)];
  assert.deepEqual(await readOrder(), order);
  await collection.reload();
  await queueTab.click();
  await rows.nth(3).waitFor();
  assert.equal(await auto.isChecked(), false);
  assert.deepEqual(await readOrder(), order);

  const nextId = initial[1], sample = await fs.readFile(path.join(project,"apps","recorder","sample.webm"));
  const upload = await collection.request.post(desktop + "/api/items/" + nextId + "/import", {data:sample,
    headers:{"X-Library-Request":"1","X-File-Name":"next.webm","X-Coverage":"full","Content-Type":"application/octet-stream"}});
  assert.equal(upload.status(), 201);
  const nextMedia = (await upload.json()).media_id;
  const bookmark = async id => {
    const response = await collection.request.post(desktop + "/api/items/" + id + "/watch", {
      headers:{"X-Library-Request":"1"}, data:{watch_state:"watching", last_position_seconds:2}
    });
    assert.equal(response.status(), 200);
  };
  await bookmark(recordedItem.item_id);
  await bookmark(nextId);
  const nextItem = expected.find(item => item.item_id === nextId);
  await collection.evaluate(item => localStorage.setItem("video-library.last-queue-item",
    item.item_id + "/" + item.created_at), nextItem);
  await collection.reload();
  await queueTab.click();
  await collection.evaluate(() => {
    window.testPlayStarts = [];
    document.addEventListener("playing", event => {
      if (event.target.matches("#player video")) window.testPlayStarts.push(event.target.currentTime);
    }, true);
  });
  const play = collection.locator("#queue-play");
  await play.getByText("自动连播", {exact:true}).waitFor();
  await play.click();
  const playing = collection.locator('.playlist-row[data-queue-state="playing"]');
  await playing.waitFor();
  assert.equal(await playing.getAttribute("data-item-id"), String(recordedItem.item_id));
  assert.equal(await queueRow(nextId).getAttribute("data-queue-state"), "next");
  await collection.waitForFunction(() => document.querySelector("#player video")?.currentTime >= 1);
  assert.ok(await collection.evaluate(() => window.testPlayStarts[0] < 0.5));
  await play.click();
  await collection.locator(`.playlist-row[data-item-id="${recordedItem.item_id}"][data-queue-state="paused"]`).waitFor();
  assert.equal(await collection.locator("#player video").evaluate(video => video.paused), true);
  assert.equal(await play.innerText(), "恢复连播");
  await play.click();
  await collection.waitForFunction(() => {
    const video = document.querySelector("#player video");
    return video && !video.paused && video.readyState >= 2;
  });
  await collection.locator("#player video").evaluate(video => { video.currentTime = video.duration - 0.15; });
  await collection.locator(`#player video[src="/api/media/${nextMedia}"]`).waitFor();
  await collection.waitForFunction(() => window.testPlayStarts.length >= 3);
  assert.ok(await collection.evaluate(() => window.testPlayStarts.at(-1) < 0.5));
  assert.equal(await collection.locator("#queue-next").isDisabled(), true);
  await collection.locator("#player video").evaluate(video => { video.currentTime = video.duration - 0.15; });
  await play.getByText("自动连播", {exact:true}).waitFor();
  assert.equal(await collection.locator("#player video").evaluate(video => video.ended), true);
  assert.deepEqual(await playlistIds(), order);
  await play.click();
  await queueRow(recordedItem.item_id).locator(".queue-state", {hasText:"正在播放"}).waitFor();
  await collection.locator("#queue-next").click();
  await queueRow(nextId).locator(".queue-state", {hasText:"正在播放"}).waitFor();

  const favoritesTab = collection.locator("#tabs [data-view=all]");
  await bookmark(recordedItem.item_id);
  await collection.reload();
  await favoritesTab.click();
  assert.equal(await management.evaluate(panel => panel.open), false);
  assert.equal(await recording.evaluate(panel => panel.open), false);
  await card(recordedItem.item_id).locator(".item").click();
  await collection.evaluate(() => {
    document.addEventListener("playing", event => { window.testSingleStart = event.target.currentTime; }, {capture:true, once:true});
  });
  await collection.getByRole("button", {name:"播放本地完整版", exact:true}).click();
  await collection.waitForFunction(() => window.testSingleStart >= 2 && window.testSingleStart < 2.5);
  await collection.locator("#player video").evaluate(video => { video.currentTime = video.duration - 0.15; });
  await collection.getByText("播放结束。", {exact:true}).waitFor();
  assert.equal(await collection.locator("#player video").evaluate(video => video.ended), true);
  assert.equal(await collection.locator("#title").textContent(), recordedItem.title);
  await queueTab.click();

  // Queue removal on its own must preserve both the bookmark and its playable file.
  const removedId = recordedItem.item_id;
  const removed = playlistPost();
  await queueRow(removedId).locator(".queue-remove").click();
  assert.equal((await removed).status(), 200);
  await queueRow(removedId).waitFor({state:"detached"});
  const reduced = order.filter(id => id !== removedId);
  assert.deepEqual(await readOrder(), reduced);
  const media = await collection.request.get(desktop + "/api/media/" + recordedItem.media[0].media_id,
    {headers:{Range:"bytes=0-3"}});
  assert.equal(media.status(), 206);

  await favoritesTab.click();
  assert.deepEqual(await titles(), recent);
  const filter = collection.locator("#queue-filter");
  await filter.selectOption("outside");
  assert.deepEqual(await titles(), [recordedItem.title]);
  const add = playlistPost();
  await card(removedId).locator('.collection-queue[aria-pressed="false"]').click();
  assert.equal((await add).status(), 200);
  await card(removedId).waitFor({state:"detached"});
  assert.deepEqual(await playlistIds(), [...reduced, removedId]);
  await filter.selectOption("inside");
  assert.deepEqual(await titles(), recent);
  const drop = playlistPost();
  await card(removedId).locator('.collection-queue[aria-pressed="true"]').click();
  assert.equal((await drop).status(), 200);
  await card(removedId).waitFor({state:"detached"});
  assert.deepEqual(await playlistIds(), reduced);
  await filter.selectOption("");
  assert.deepEqual(await titles(), recent);
  console.log("PASS cover cards and source/queue filters, independent membership, preserved local video, ordered drag, pause/resume and continuous playback");
}

async function checkDeletion(collection, data, recordedItem) {
  const rows = collection.locator("#list .item");
  const remove = collection.getByRole("button", {name: "删除收藏", exact: true});
  const dialog = collection.locator("#delete-dialog");
  const mediaPath = path.join(data, "library", "media", recordedItem.media[0].relative_path);
  await fs.access(mediaPath);

  await rows.nth(3).waitFor();
  await collection.locator(`#list .item[data-item-id="${recordedItem.item_id}"]`).click();
  const details = collection.locator("#item-management");
  if (!await details.evaluate(panel => panel.open)) await details.locator(":scope > summary").click();
  const startingCount = await rows.count();
  assert.equal(startingCount, 4);
  await remove.click();
  assert.equal(await dialog.locator("#delete-title").innerText(), recordedItem.title);
  assert.equal(await collection.evaluate(() => document.activeElement.id), "cancel-delete");
  await dialog.getByRole("button", {name: "取消"}).click();
  assert.equal(await dialog.isVisible(), false);
  assert.equal(await rows.count(), startingCount);
  assert.equal(await collection.locator("#title").innerText(), recordedItem.title);
  await collection.getByRole("button", {name: "播放本地完整版", exact: true}).click();
  await collection.waitForFunction(() => {
    const video = document.querySelector("#player video");
    return video && !video.paused && video.currentTime > 0;
  });

  for (let remaining = startingCount; remaining > 0; remaining--) {
    const heading = await collection.locator("#title").innerText();
    const selectedRow = collection.locator('#list .item[aria-current="true"]');
    const selectedId = await selectedRow.getAttribute("data-item-id");
    const readIds = () => rows.evaluateAll(nodes => nodes.map(row => row.dataset.itemId));
    const idsBefore = await readIds();
    const position = idsBefore.indexOf(selectedId);
    assert.ok(position >= 0);
    if (!await details.evaluate(panel => panel.open)) await details.locator(":scope > summary").click();
    await remove.click();
    assert.equal(await dialog.locator("#delete-title").innerText(), heading);
    const response = collection.waitForResponse(r =>
      r.request().method() === "POST" && /^\/api\/items\/\d+\/delete$/.test(new URL(r.url()).pathname));
    await dialog.getByRole("button", {name: "确认删除"}).click();
    assert.equal((await response).status(), 200);
    await dialog.waitFor({state: "hidden"});
    assert.equal(await rows.count(), remaining - 1);
    assert.equal(await collection.locator("#player video").count(), 0);
    if (remaining > 1) {
      const remainingIds = await readIds();
      assert.deepEqual(remainingIds, idsBefore.filter(id => id !== selectedId));
      const nextId = remainingIds[Math.min(position, remainingIds.length - 1)];
      assert.equal(await selectedRow.getAttribute("data-item-id"), nextId);
      assert.equal(await collection.locator("#title").innerText(), await selectedRow.locator(".item-title").innerText());
    }
  }
  await collection.reload();
  const synced = collection.waitForResponse(r => new URL(r.url()).pathname === "/api/sync" && r.request().method() === "POST");
  await collection.locator("#sync").click();
  assert.equal((await synced).status(), 200);
  await collection.getByText("还没有收藏记录", {exact: true}).waitFor();
  assert.equal(await collection.locator("#detail").isVisible(), false);
  assert.deepEqual(await collection.evaluate(async () => (await (await fetch("/api/items")).json()).items), []);
  for (let second = 0; second < 10; second++) {
    const exists = await fs.access(mediaPath).then(() => true, error => {
      if (error.code !== "ENOENT") throw error;
      return false;
    });
    if (!exists) break;
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
  await assert.rejects(fs.access(mediaPath), {code:"ENOENT"});
  console.log("PASS cancel and confirm deletion → remaining selection, empty collection after reload and sync, saved video deleted");
}

async function workflow(browser, inbox, desktop, data) {
  const desktopContext = await browser.newContext({viewport: {width: 1280, height: 800}});
  const phoneContext = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
  const collection = await desktopContext.newPage();
  const recorder = await desktopContext.newPage();
  const phone = await phoneContext.newPage();
  await collection.goto(desktop);
  await recorder.goto(desktop + "/recorder/index.html");
  await recorder.getByText("手机收藏后自动录制", {exact: true}).click();
  await recorder.locator("#watch-origin").fill(desktop);
  await recorder.locator("#watch-consent").check();
  await recorder.locator("#watch-on").click();
  await recorder.waitForFunction(() => document.querySelector("#watch-status").textContent.includes("已监听"));

  await phone.goto(inbox + "/mobile/index.html");
  await phone.locator("#pair-toggle").click();
  const token = (await fs.readFile(path.join(data, "inbox", "submit.token"), "utf8")).trim();
  await phone.locator("#token").fill(token);
  await phone.locator("#pair-form button").click();
  const title = "手机收藏的自制四秒样片";
  const text = title + " " + desktop + "/recorder/sample.webm";
  await phone.locator("#share-text").fill(text);
  const submitted = phone.waitForResponse(r => r.url() === inbox + "/v1/submissions" && r.request().method() === "POST");
  await phone.locator("#submit").click();
  const response = await submitted;
  assert.equal(response.status(), 201);
  assert.equal((await response.json()).seq, 1);
  await collection.bringToFront();
  const synced = collection.waitForResponse(r => r.url() === desktop + "/api/sync" && r.request().method() === "POST");
  await collection.locator("#sync").click();
  assert.equal((await (await synced).json()).last_seq, 1);
  await collection.locator("#list .item").filter({hasText: title}).waitFor();

  // The workbench remains on another tab. The phone share should enqueue and import on its own.
  try {
    await recorder.waitForFunction(() => document.querySelector("#queue").textContent.includes("已保存到收藏"),
      null, {timeout: 60000});
  } catch (error) {
    throw new Error("Automatic recording did not finish: " + await recorder.locator("#queue").innerText()
      + " / " + await recorder.locator("#watch-status").innerText(), {cause: error});
  }
  const items = await collection.evaluate(async () => (await (await fetch("/api/items",
    {headers: {"X-Library-Request": "1"}})).json()).items);
  assert.equal(items.length, 1);
  assert.equal(items[0].raw_share_text, text);
  assert.equal(items[0].media.length, 1);
  const media = items[0].media[0];
  assert.equal(media.coverage, "full");
  assert.equal(media.available, true);
  await collection.reload();
  const played = await checkPlayback(collection, media);
  console.log(`PASS mobile POST → desktop sync → automatic recording → 206 Range and playback; ` +
    `${played.width}x${played.height}, ${played.duration.toFixed(2)} s, decoded audio RMS ${played.rms.toFixed(4)}`);
  // The remaining shares exercise catalog and queue behavior and have no external video fixture.
  await recorder.locator("#watch-off").click();
  const pauseRecording = await collection.request.post(desktop + "/api/recording",
    {headers:{"X-Library-Request":"1"}, data:{enabled:false}});
  assert.equal(pauseRecording.status(), 200);
  await checkChatBatch(phone, collection, inbox, desktop);
  await checkPlaylist(collection, desktop, items[0]);
  await checkDeletion(collection, data, items[0]);
}

async function main() {
  const parent = await fs.realpath(os.tmpdir());
  const data = await fs.mkdtemp(path.join(parent, "pvl-browser-workflow-"));
  const children = [];
  let browser;
  try {
    for (const name of ["TEMP", "TMP", "TMPDIR"]) process.env[name] = data;
    const {chromium} = require("playwright");
    const inboxData = path.join(data, "inbox");
    const inbox = await launchService("apps.inbox.service", ["--data-dir", inboxData, "--host", host, "--port", "0"],
      /Inbox listening on 127\.0\.0\.1:(\d+)/, children);
    // Give the synthetic social shares repeatable metadata without a remote platform dependency.
    const boot = [
      "from pathlib import Path",
      "from apps.desktop import service, video_metadata",
      "image = ('image/jpeg', Path('apps/desktop/static/library-cover.jpg').read_bytes())",
      "video_metadata.lookup = lambda platform, url, raw, **kw: ('样片作者', image)",
      "service.main()",
    ].join("\n");
    const desktop = await launchService("apps.desktop.service", ["--data-dir", path.join(data, "library"),
      "--port", "0", "--inbox-url", inbox, "--sync-token-file", path.join(inboxData, "sync.token")],
      /http:\/\/127\.0\.0\.1:(\d+)\//, children, boot);
    browser = await chromium.launch(process.env.CHROME_PATH
      ? {headless: true, executablePath: process.env.CHROME_PATH} : {headless: true, channel: "chrome"});
    await workflow(browser, inbox, desktop, data);
  } finally {
    try {
      if (browser) await browser.close();
    } finally {
      try {
        await Promise.all(children.map(stopService));
      } finally {
        const actual = await fs.realpath(data);
        assert.equal(path.dirname(actual), parent);
        assert.ok(path.basename(actual).startsWith("pvl-browser-workflow-") && !(await fs.lstat(data)).isSymbolicLink());
        await fs.rm(data, {recursive: true, maxRetries: 8, retryDelay: 250});
        await assert.rejects(fs.stat(data), {code: "ENOENT"});
      }
    }
  }
}

main().catch(error => { console.error(error.stack); process.exitCode = 1; });
