/* ATIOS front-end behaviour. Plain JS, no framework, no third-party scripts.
   Everything degrades: links and forms still work with JS off. */
(function () {
  "use strict";
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const csrf = () => ($('meta[name="csrf"]') || {}).content || "";
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
  };

  /* ---------------------------------------------------------------- toasts */
  const ICONS = {
    ok: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    info: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>',
    bad: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v5M12 16h.01"/></svg>',
  };
  function toast(text, kind) {
    kind = kind || "ok";
    let box = $(".toasts");
    if (!box) { box = document.createElement("div"); box.className = "toasts"; box.setAttribute("role", "status"); document.body.appendChild(box); }
    const el = document.createElement("div");
    el.className = "toast " + kind;
    el.innerHTML = '<span class="ico">' + (ICONS[kind] || ICONS.ok) + '</span><span class="grow">' + esc(text) + '</span><button type="button" aria-label="Dismiss">✕</button>';
    const close = () => { el.classList.add("out"); setTimeout(() => el.remove(), 220); };
    el.querySelector("button").addEventListener("click", close);
    box.appendChild(el);
    setTimeout(close, kind === "bad" ? 7000 : 4200);
  }
  window.atiosToast = toast;
  const flashes = $("#flashes");
  if (flashes) { try { JSON.parse(flashes.textContent).forEach((f) => toast(f.text, f.kind)); } catch (e) { /* ignore */ } }

  /* ---------------------------------------------------------------- theme */
  function applyTheme(t) {
    document.documentElement.dataset.theme = t;
    $$("[data-theme-label]").forEach((el) => { el.textContent = t === "dark" ? "Light mode" : "Dark mode"; });
  }
  applyTheme(document.documentElement.dataset.theme || "light");
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-toggle-theme]");
    if (!b) return;
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    store.set("atios-theme", next);
    applyTheme(next);
  });

  /* ---------------------------------------------------------------- popovers (menus, bell) */
  function closePops(except) { $$(".pop.open").forEach((p) => { if (p !== except) p.classList.remove("open"); }); }
  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-pop]");
    if (trigger) {
      const pop = trigger.closest(".pop");
      const opening = !pop.classList.contains("open");
      closePops(pop);
      pop.classList.toggle("open", opening);
      trigger.setAttribute("aria-expanded", String(opening));
      if (opening && pop.dataset.src) loadInto(pop.dataset.src, $(".menu-body", pop));
      return;
    }
    if (!e.target.closest(".menu")) closePops();
  });
  function loadInto(url, el) {
    if (!el) return;
    fetch(url, { headers: { Accept: "text/html" } }).then((r) => r.text()).then((html) => { el.innerHTML = html; }).catch(() => { el.innerHTML = '<div class="empty">Couldn\'t load.</div>'; });
  }

  /* mark-all-read from the bell without leaving the page */
  document.addEventListener("submit", (e) => {
    const f = e.target.closest("form[data-ajax]");
    if (!f) return;
    e.preventDefault();
    fetch(f.action, { method: "POST", body: new FormData(f), headers: { Accept: "application/json" } })
      .then((r) => { if (!r.ok) throw new Error(); return r.json(); })
      .then(() => {
        $$(".notif.unread").forEach((n) => n.classList.remove("unread"));
        const c = $(".tb-count"); if (c) c.remove();
        toast("All caught up");
      }).catch(() => toast("Couldn't update. Try again.", "bad"));
  });

  /* ---------------------------------------------------------------- dialogs */
  document.addEventListener("click", (e) => {
    const o = e.target.closest("[data-open-dialog]");
    if (o) { const d = document.getElementById(o.dataset.openDialog); if (d && d.showModal) { d.showModal(); const f = d.querySelector("input,select,textarea"); if (f) f.focus(); } }
    const c = e.target.closest("[data-close-dialog]");
    if (c) { const d = c.closest("dialog"); if (d) d.close(); }
  });

  /* ---------------------------------------------------------------- command palette (Ctrl+K) */
  const pal = $("#palette");
  if (pal) {
    const input = $("input", pal), list = $(".palette-list", pal);
    const pages = $$(".sidebar .nav a").map((a) => ({ type: "Go to", label: a.textContent.trim(), href: a.getAttribute("href"), sub: "Page", icon: "→" }));
    const actions = [];
    if ($("[data-new-request]")) actions.push({ type: "Actions", label: "New request", href: "/requests/new", sub: "Add a client request by hand", icon: "+" });
    actions.push({ type: "Actions", label: "Toggle dark mode", action: "theme", sub: "Switch light / dark", icon: "◐" });
    actions.push({ type: "Actions", label: "Notifications", href: "/notifications", sub: "Everything that needs you", icon: "•" });
    actions.push({ type: "Actions", label: "My profile", href: "/profile", sub: "Your work and hours", icon: "@" });
    let items = [], sel = 0, timer = null, seq = 0;
    const GLYPH = { Task: "✓", Request: "✉", Client: "▣", Person: "☺" };

    function draw() {
      if (!items.length) { list.innerHTML = '<div class="empty" style="padding:28px">No matches</div>'; return; }
      let html = "", group = null;
      items.forEach((it, i) => {
        if (it.type !== group) { group = it.type; html += '<div class="palette-group">' + esc(group) + "</div>"; }
        html += '<a class="palette-item' + (i === sel ? " sel" : "") + '" data-i="' + i + '" href="' + esc(it.href || "#") + '">' +
          '<span class="ico">' + esc(it.icon || GLYPH[it.type] || "•") + '</span><span class="ellipsis" style="flex:1"><span class="ellipsis" style="display:block;font-weight:500">' +
          esc(it.label) + '</span><span class="sub">' + esc(it.sub || "") + "</span></span></a>";
      });
      list.innerHTML = html;
      const s = $(".palette-item.sel", list); if (s) s.scrollIntoView({ block: "nearest" });
    }
    function local(q) {
      const ql = q.toLowerCase();
      return pages.concat(actions).filter((p) => !ql || p.label.toLowerCase().includes(ql));
    }
    function search(q) {
      items = local(q); sel = 0; draw();
      clearTimeout(timer);
      if (q.trim().length < 2) return;
      const mine = ++seq;
      timer = setTimeout(() => {
        fetch("/search?q=" + encodeURIComponent(q.trim()), { headers: { Accept: "application/json" } })
          .then((r) => r.json()).then((d) => { if (mine !== seq) return; items = d.results.concat(local(q)); sel = 0; draw(); })
          .catch(() => {});
      }, 140);
    }
    function open() { pal.classList.add("open"); input.value = ""; search(""); setTimeout(() => input.focus(), 10); }
    function close() { pal.classList.remove("open"); }
    function go(it) {
      if (!it) return;
      if (it.action === "theme") { const b = document.createElement("button"); b.dataset.toggleTheme = ""; document.body.appendChild(b); b.click(); b.remove(); close(); return; }
      window.location.href = it.href;
    }
    window.atiosPalette = open;
    document.addEventListener("keydown", (e) => {
      const typing = /INPUT|TEXTAREA|SELECT/.test((document.activeElement || {}).tagName || "");
      if ((e.key === "k" && (e.ctrlKey || e.metaKey)) || (e.key === "/" && !typing)) { e.preventDefault(); open(); return; }
      if (!pal.classList.contains("open")) return;
      if (e.key === "Escape") close();
      else if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); draw(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); draw(); }
      else if (e.key === "Enter") { e.preventDefault(); go(items[sel]); }
    });
    input.addEventListener("input", () => search(input.value));
    pal.addEventListener("click", (e) => {
      if (e.target === pal) { close(); return; }
      const a = e.target.closest(".palette-item");
      if (a) { e.preventDefault(); go(items[+a.dataset.i]); }
    });
    $$("[data-open-palette]").forEach((b) => b.addEventListener("click", open));
  }

  /* ---------------------------------------------------------------- board drag & drop */
  const board = $(".board[data-allowed]");
  if (board) {
    const allowed = JSON.parse(board.dataset.allowed);
    let dragged = null;
    board.addEventListener("dragstart", (e) => {
      const card = e.target.closest(".kcard[draggable=true]");
      if (!card) return;
      dragged = card; card.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", card.dataset.id);
      const ok = allowed[card.dataset.status] || [];
      $$(".board-col", board).forEach((c) => {
        if (c.dataset.status === card.dataset.status) return;
        c.classList.add(ok.includes(c.dataset.status) ? "drop-ok" : "drop-no");
      });
    });
    board.addEventListener("dragend", () => {
      if (dragged) dragged.classList.remove("dragging");
      $$(".board-col", board).forEach((c) => c.classList.remove("drop-ok", "drop-no"));
      dragged = null;
    });
    board.addEventListener("dragover", (e) => {
      const col = e.target.closest(".board-col.drop-ok");
      if (col) { e.preventDefault(); e.dataTransfer.dropEffect = "move"; }
    });
    board.addEventListener("drop", (e) => {
      const col = e.target.closest(".board-col");
      if (!col || !dragged) return;
      e.preventDefault();
      const card = dragged, from = card.closest(".board-col"), to = col.dataset.status;
      if (!col.classList.contains("drop-ok")) { toast("That move isn't allowed. Waiting work starts automatically when earlier steps finish.", "info"); return; }
      const fd = new FormData(); fd.append("csrf", csrf()); fd.append("to", to);
      const list = $(".board-list", col);
      list.prepend(card);
      fetch("/tasks/" + card.dataset.id + "/status", { method: "POST", body: fd, headers: { Accept: "application/json" } })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          if (!ok) throw new Error(d.detail || "Couldn't move it");
          card.dataset.status = d.status;
          const real = board.querySelector('.board-col[data-status="' + d.status + '"] .board-list');
          if (real && real !== card.parentElement) real.prepend(card);
          recount(); toast("Moved to " + d.label);
        })
        .catch((err) => { $(".board-list", from).prepend(card); recount(); toast(err.message, "bad"); });
    });
    function recount() {
      $$(".board-col", board).forEach((c) => {
        const n = $$(".kcard", c).length;
        $(".n", c).textContent = n;
        const empty = $(".board-empty", c);
        if (empty) empty.hidden = n > 0;
      });
    }
  }

  /* ---------------------------------------------------------------- auto-submit filters */
  $$("form[data-autosubmit]").forEach((f) => {
    f.addEventListener("change", (e) => { if (e.target.matches("select, input[type=date]")) f.submit(); });
  });

  /* ---------------------------------------------------------------- file drop zones */
  $$(".dropzone").forEach((z) => {
    const input = $("input[type=file]", z);
    if (!input) return;
    ["dragenter", "dragover"].forEach((ev) => z.addEventListener(ev, (e) => { e.preventDefault(); z.classList.add("over"); }));
    ["dragleave", "drop"].forEach((ev) => z.addEventListener(ev, () => z.classList.remove("over")));
    z.addEventListener("drop", (e) => {
      e.preventDefault();
      if (e.dataTransfer.files.length) { input.files = e.dataTransfer.files; const f = z.closest("form"); if (f) f.submit(); }
    });
  });

  /* ---------------------------------------------------------------- unread count refresh */
  const bell = $("[data-bell]");
  if (bell) {
    setInterval(() => {
      if (document.hidden) return;
      fetch("/notifications/count", { headers: { Accept: "application/json" } }).then((r) => r.json()).then((d) => {
        let c = $(".tb-count", bell);
        if (!d.unread) { if (c) c.remove(); return; }
        if (!c) { c = document.createElement("span"); c.className = "tb-count"; bell.appendChild(c); }
        c.textContent = d.unread > 99 ? "99+" : d.unread;
      }).catch(() => {});
    }, 45000);
  }
})();
