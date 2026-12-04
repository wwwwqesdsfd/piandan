"use strict";

function createCollectionCard(item, {selected, inPlaylist, onSelect, onToggleQueue}) {
  const card = element("div", undefined, "collection-card");
  card.dataset.itemId = item.item_id;
  const open = button("", () => {
    const list = card.parentElement;
    const restoreFocus = document.activeElement === open;
    onSelect();
    if (restoreFocus && document.activeElement === document.body) {
      list?.querySelector(`.collection-open[data-item-id="${CSS.escape(String(item.item_id))}"]`)?.focus({preventScroll:true});
    }
  }, "item collection-open");
  open.dataset.itemId = item.item_id;
  open.setAttribute("aria-current", String(selected));
  open.title = title(item);

  const platformName = sources[item.platform] || "其他来源";
  const badge = element("span", undefined, "item-platform");
  badge.dataset.platform = item.platform;
  badge.title = platformName;
  badge.append(icon(["douyin", "bilibili", "xiaohongshu"].includes(item.platform) ? item.platform : "link"));
  badge.append(element("span", platformName, "sr-only"));

  const frame = element("span", undefined, "collection-cover");
  frame.dataset.platform = item.platform;
  frame.append(icon(item.content_type === "image_text" ? "shelf" : "recorder"));
  const url = coverUrl(item);
  if (url) {
    const image = element("img", undefined, "item-cover");
    image.alt = ""; image.loading = "lazy"; image.decoding = "async";
    image.addEventListener("error", () => image.remove(), {once:true});
    image.src = url;
    frame.append(image);
  }
  const label = visualLabel(item);
  if (item.author) label.querySelector(".item-author").title = item.author;
  open.append(badge, frame, label);
  card.append(open);

  if (item.content_type === "image_text" && !inPlaylist) return card;
  card.classList.add("can-queue");
  const queue = button("", async () => {
    const list = card.parentElement;
    const restoreFocus = document.activeElement === queue;
    const neighbor = card.nextElementSibling?.dataset.itemId || card.previousElementSibling?.dataset.itemId;
    await onToggleQueue();
    if (!restoreFocus || document.activeElement !== document.body || !list?.classList.contains("collection-grid")) return;
    const findButton = id => list.querySelector(`.collection-card[data-item-id="${CSS.escape(String(id))}"] .collection-queue`);
    (findButton(item.item_id) || (neighbor && findButton(neighbor)) || list.querySelector(".list-empty button"))?.focus({preventScroll:true});
  }, "collection-queue");
  const action = inPlaylist ? "从播放列表移除" : "加入播放列表";
  queue.title = action;
  queue.setAttribute("aria-label", action + " · " + title(item));
  queue.setAttribute("aria-pressed", String(inPlaylist));
  queue.append(icon(inPlaylist ? "check" : "plus"), element("span", inPlaylist ? "已入队" : "加入队列"));
  card.append(queue);
  return card;
}
