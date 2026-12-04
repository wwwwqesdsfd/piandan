function operateShare(code, filename, folder) {
  if (location.protocol !== "https:" || location.hostname !== "web.ugreen.cloud") return;
  // Read the download link produced by the official button, without fetching the movie.
  if (!window.__piandanWatchDownload) {
    window.__piandanWatchDownload = true;
    const accept = href => {
      try {
        const url = new URL(href, location.href);
        if (url.protocol === "https:" && /^s\d+\.ugreen\.cloud$/.test(url.hostname) &&
            !url.port && !url.username && !url.password) {
          window.__piandanMedia = url.href;
          return true;
        }
      } catch {}
      return false;
    };
    const clickAnchor = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (!accept(this.href)) clickAnchor.call(this);
    };
    const openWindow = window.open;
    window.open = function (url, ...options) {
      return accept(url) ? null : openWindow.call(window, url, ...options);
    };
  }
  if (window.__piandanMedia) return {url:window.__piandanMedia};
  const visible = element => element.getBoundingClientRect().width > 0 &&
    element.getBoundingClientRect().height > 0 && !element.disabled;
  const page = document.body?.innerText || "";
  if (/分享(?:链接)?(?:已|已经)(?:失效|取消|过期|结束)|该分享不存在|分享(?:链接)?不存在/.test(page)) return "expired";
  if (/(?:访问|下载|提取)(?:次数|数)(?:已[经达]*)?(?:用完|用尽|超限|上限)|(?:超过|达到|已达).{0,8}(?:访问|下载|提取)次数(?:上限|限制)|(?:提取码|访问码)(?:错误|有误|不正确)/.test(page)) return "rejected";
  const buttons = [...document.querySelectorAll("button,[role=button],a,div,span")].filter(visible);
  const words = element => element.textContent.trim().replace(/\s/g, "") ||
    element.getAttribute("aria-label") || element.title || "";
  const click = (element, key, delay) => {
    if (!element || Date.now() - (window[key] || 0) < delay) return;
    window[key] = Date.now();
    element.click();
  };
  const input = [...document.querySelectorAll("input")].find(element => visible(element) &&
    ["password","text","tel","number"].includes(element.type));
  if (input && /提取码|访问码/.test(page + input.placeholder)) {
    if (input.value !== code) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, code);
      input.dispatchEvent(new Event("input", {bubbles:true}));
      input.dispatchEvent(new Event("change", {bubbles:true}));
    }
    const extract = buttons.filter(element => /^(提取(文件|分享)?|查看(文件|分享)?|确定|确认|访问(文件|分享)?|打开分享)$/.test(words(element)));
    const submit = extract.find(element => element.matches("button,[role=button],a")) || extract.pop();
    click(submit, "__piandanExtractAt", 6000);
    return;
  }
  const count = /共\s*(\d+)\s*项内容/.exec(page);
  if (!count) return;
  if (page.includes("正在连接服务")) return;
  if (folder) {
    const rows = [...document.querySelectorAll(".share-file-item")].filter(visible);
    const exactRow = name => rows.filter(row => {
      const label = row.querySelector(".name");
      return label && (label.title || label.textContent.trim()) === name;
    });
    const crumbs = [...document.querySelectorAll(".share-breadcrumb .name")].filter(visible);
    if (!crumbs.some(label => label.textContent.trim() === folder)) {
      if (count[1] !== "1") return "wrong-folder";
      const found = exactRow(folder);
      if (!found.length) return rows.length ? "wrong-folder" : null;
      if (found.length !== 1) return "ambiguous";
      if (Date.now() - (window.__piandanOpenFolder || 0) > 4500) {
        window.__piandanOpenFolder = Date.now();
        const label = found[0].querySelector(".name");
        label.click();
        label.dispatchEvent(new MouseEvent("dblclick", {bubbles:true, cancelable:true, view:window}));
      }
      return;
    }
    if (filename === null) return "folder-verified";
    const found = exactRow(filename);
    if (found.length > 1) return "ambiguous";
    if (found.length === 1) {
      const actions = [...found[0].querySelectorAll("button[title='下载'],button[aria-label='下载']")].filter(visible);
      if (actions.length === 1) click(actions[0], "__piandanDownloadAt", 6500);
      return;
    }
    // UGREEN virtualizes the file list. Walk its viewport without clicking another row.
    const now = Date.now();
    if (rows.length) {
      let scroll = rows[0].parentElement;
      while (scroll && scroll !== document.body) {
        if (scroll.clientHeight && scroll.scrollHeight > scroll.clientHeight + 2 &&
            ["scroll","auto","overlay"].includes(getComputedStyle(scroll).overflowY)) {
          if (scroll.scrollTop + scroll.clientHeight < scroll.scrollHeight - 2) {
            scroll.scrollTop += Math.max(1, Math.floor(scroll.clientHeight * 0.8));
            window.__piandanListEnd = 0;
            return;
          }
          break;
        }
        scroll = scroll.parentElement;
      }
    }
    if (rows.length || page.includes("暂无文件")) {
      if (!window.__piandanListEnd) window.__piandanListEnd = now;
      if (now - window.__piandanListEnd > 2200) return "pending";
    }
    return;
  }
  if (count[1] !== "1") return "ambiguous";
  if (!page.includes(filename) && ![...document.querySelectorAll("[title]")].some(el => el.title === filename)) return;
  const candidates = buttons.filter(element => /^(下载|下载文件)$/.test(words(element)));
  const actions = candidates.filter(element => !candidates.some(child => child !== element && element.contains(child)));
  if (actions.length) click(actions[0], "__piandanDownloadAt", 10000);
}
