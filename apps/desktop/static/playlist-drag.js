"use strict";

function createPlaylistDrag(list, onReorder, canStart = () => true) {
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let gesture = null;
  let settling = false;

  function animateFrom(row, delta) {
    if (reducedMotion.matches || Math.abs(delta) < 1) return;
    return row.animate(
      [{transform:`translateY(${delta}px)`}, {transform:"translateY(0)"}],
      {duration:155, easing:"cubic-bezier(.2,.7,.22,1)"}
    );
  }

  function lift(state) {
    const bounds = state.row.getBoundingClientRect();
    state.grabOffset = state.startY - bounds.top;
    state.height = bounds.height;
    const preview = state.row.cloneNode(true);
    preview.removeAttribute("data-item-id");
    preview.classList.add("playlist-drag-preview");
    preview.setAttribute("aria-hidden", "true");
    preview.inert = true;
    Object.assign(preview.style, {
      position:"fixed", top:"0", left:`${bounds.left}px`, width:`${bounds.width}px`,
      height:`${bounds.height}px`, margin:"0", zIndex:"100", pointerEvents:"none",
      boxSizing:"border-box", willChange:"transform"
    });
    state.preview = preview;
    state.row.classList.add("playlist-placeholder");
    list.classList.add("playlist-sorting");
    document.body.append(preview);
  }

  function moveRow(state, from, to) {
    const before = state.rows.slice(Math.min(from, to), Math.max(from, to) + 1)
      .filter(row => row !== state.row)
      .map(row => [row, row.getBoundingClientRect().top]);
    for (const [row] of before) {
      state.animations.get(row)?.cancel();
      state.animations.delete(row);
    }
    if (to < from) state.rows[to].before(state.row);
    else state.rows[to].after(state.row);
    state.rows.splice(from, 1);
    state.rows.splice(to, 0, state.row);
    state.position = to;
    for (const [row, top] of before) {
      const animation = animateFrom(row, top - row.getBoundingClientRect().top);
      if (animation) state.animations.set(row, animation);
    }
  }

  function paint(state) {
    const top = state.y - state.grabOffset;
    state.preview.style.transform = `translate3d(0,${top}px,0)`;
    const bounds = list.getBoundingClientRect();
    const center = top + state.height / 2 - bounds.top - list.clientTop + list.scrollTop;
    const origin = state.rows[0].offsetTop;
    const middle = row => row.offsetTop - origin + row.offsetHeight / 2;
    const from = state.position;
    let to = from;
    while (to > 0 && center < middle(state.rows[to - 1])) to--;
    while (to < state.rows.length - 1 && center > middle(state.rows[to + 1])) to++;
    if (to !== from) moveRow(state, from, to);
  }

  function frame(state, time) {
    if (gesture !== state) return;
    const {top, bottom, height} = list.getBoundingClientRect();
    const edge = Math.min(44, height / 4);
    const closest = Math.min(state.y - top, bottom - state.y);
    if (closest < edge) {
      const direction = state.y < top + edge ? -1 : 1;
      const strength = Math.min(1, (edge - closest) / edge);
      const elapsed = Math.min(34, time - (state.lastFrame ?? time - 16));
      list.scrollTop += direction * strength * 0.8 * elapsed;
    }
    state.lastFrame = time;
    paint(state);
    state.frame = requestAnimationFrame(next => frame(state, next));
  }

  function end(commit) {
    const state = gesture;
    if (!state) return;
    cancelAnimationFrame(state.frame);
    if (state.preview && commit) paint(state);
    gesture = null;
    if (list.hasPointerCapture(state.pointerId)) list.releasePointerCapture(state.pointerId);
    if (!state.preview) return;

    const moved = state.position !== state.originalPosition;
    if (!commit && moved) moveRow(state, state.position, state.originalPosition);
    const top = state.y - state.grabOffset;
    state.preview.remove();
    state.row.classList.remove("playlist-placeholder");
    list.classList.remove("playlist-sorting");
    const animation = animateFrom(state.row, top - state.row.getBoundingClientRect().top);
    if (commit && moved) {
      const ids = state.rows.map(row => Number(row.dataset.itemId));
      if (animation) {
        settling = true;
        const finish = () => {
          settling = false;
          onReorder(ids);
        };
        animation.finished.then(finish, finish);
      } else {
        onReorder(ids);
      }
    }
  }

  list.addEventListener("pointerdown", event => {
    if (gesture || settling || !canStart() || !event.isPrimary || event.button !== 0) return;
    const handle = event.target.closest(".playlist-handle[data-drag-enabled=true]");
    const row = handle?.closest(".playlist-row[data-item-id]");
    if (!row || row.parentElement !== list) return;
    const rows = [...list.querySelectorAll(":scope > .playlist-row[data-item-id]")];
    if (rows.length < 2) return;
    const position = rows.indexOf(row);
    gesture = {
      row, rows, position, originalPosition:position, pointerId:event.pointerId,
      startY:event.clientY, y:event.clientY, frame:0, preview:null, animations:new Map()
    };
    list.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  list.addEventListener("pointermove", event => {
    const state = gesture;
    if (!state || state.pointerId !== event.pointerId) return;
    state.y = event.clientY;
    if (!state.preview && Math.abs(state.y - state.startY) >= 4) {
      lift(state);
      frame(state, performance.now());
    }
  });
  list.addEventListener("pointerup", event => {
    if (gesture?.pointerId !== event.pointerId) return;
    gesture.y = event.clientY;
    end(true);
  });
  list.addEventListener("pointercancel", event => {
    if (gesture?.pointerId === event.pointerId) end(false);
  });
  list.addEventListener("lostpointercapture", event => {
    if (gesture?.pointerId === event.pointerId) end(false);
  });
  list.addEventListener("contextmenu", event => {
    if (gesture) event.preventDefault();
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !gesture) return;
    event.preventDefault();
    end(false);
  });
  window.addEventListener("blur", () => end(false));
  return {isActive:() => gesture !== null || settling};
}
