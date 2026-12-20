/* Monstar — web UI. Vanilla JS + CodeMirror 6 (ES module), talks to server.py.
   No runtime build step. */

import {
  EditorView,
  basicSetup,
  Compartment,
  python,
  javascript,
  json,
  markdown,
  oneDark,
} from "./vendor/cm6/cm6.js";

(function () {
  "use strict";

  const root = document.documentElement;
  const app = document.getElementById("app");
  const $ = function (id) { return document.getElementById(id); };
  const THEME_KEY = "monstar-theme";
  const LAYOUT_KEY = "monstar-layout";
  const THINKING_KEY = "monstar-thinking";

  /* ======================================================================
     Theme
     ====================================================================== */
  const TERM_DARK = {
    background: "#121212", foreground: "rgba(255,255,255,0.86)", cursor: "#1a88ff",
    black: "#121212", red: "#ff6b6b", green: "#35d07f", yellow: "#ffd745",
    blue: "#1a88ff", magenta: "#c792ea", cyan: "#6cb3ff", white: "#e6e6e6",
    selectionBackground: "rgba(26,136,255,0.30)",
  };
  const TERM_LIGHT = {
    background: "#fbfbfa", foreground: "rgba(0,0,0,0.84)", cursor: "#1a88ff",
    black: "#1a1a1a", red: "#d93a3a", green: "#17a15c", yellow: "#b07800",
    blue: "#1a88ff", magenta: "#8250df", cyan: "#0068d6", white: "#f5f5f4",
    selectionBackground: "rgba(26,136,255,0.20)",
  };

  let cmView = null;
  let term = null;
  let termReady = null;
  let termExited = true;
  let termResizeTimer = null;
  let themeCompartment = null;
  let langCompartment = null;

  function applyTheme(theme) {
    root.setAttribute("data-theme", theme);
    localStorage.setItem(THEME_KEY, theme);
    const btn = $("themeToggle");
    if (btn) btn.textContent = theme === "dark" ? "🌙" : "☀️";
    const sel = $("themeSelect");
    if (sel) sel.value = theme;
    if (cmView && themeCompartment) {
      try {
        cmView.dispatch({ effects: themeCompartment.reconfigure(theme === "dark" ? oneDark : []) });
      } catch (e) { /* ignore */ }
    }
    if (term) term.options.theme = theme === "dark" ? TERM_DARK : TERM_LIGHT;
  }

  function initTheme() {
    const saved = localStorage.getItem(THEME_KEY);
    applyTheme(saved === "light" ? "light" : "dark");
    $("themeToggle").addEventListener("click", function () {
      applyTheme(root.getAttribute("data-theme") === "dark" ? "light" : "dark");
    });
    const sel = $("themeSelect");
    if (sel) sel.addEventListener("change", function () { applyTheme(sel.value); });
  }

  /* ======================================================================
     Layout toggles (sidebars + terminal) with shortcuts + persistence
     ====================================================================== */
  function isPanelVisible(name) { return !app.classList.contains("hide-" + name); }

  function saveLayout() {
    localStorage.setItem(LAYOUT_KEY, JSON.stringify({
      sidebar: isPanelVisible("sidebar"),
      inspector: isPanelVisible("inspector"),
      terminal: isPanelVisible("terminal"),
    }));
  }

  function setPanel(name, visible) {
    app.classList.toggle("hide-" + name, !visible);
    const btn = $("toggle" + name.charAt(0).toUpperCase() + name.slice(1));
    if (btn) btn.classList.toggle("on", visible);
    saveLayout();
    if (name !== "terminal" && cmView) cmView.requestMeasure();
    if (name === "terminal" && term && term._fitAddon) {
      try { term._fitAddon.fit(); } catch (e) { /* ignore */ }
    }
  }

  function initLayout() {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}"); } catch (e) { /* ignore */ }
    ["sidebar", "inspector", "terminal"].forEach(function (name) {
      const visible = saved[name] === undefined ? true : !!saved[name];
      app.classList.toggle("hide-" + name, !visible);
      const btn = $("toggle" + name.charAt(0).toUpperCase() + name.slice(1));
      if (btn) {
        btn.classList.toggle("on", visible);
        btn.addEventListener("click", function () { setPanel(name, !isPanelVisible(name)); });
      }
    });
    window.addEventListener("keydown", function (e) {
      if (!(e.metaKey || e.ctrlKey)) return;
      if (e.key === "b" && !e.shiftKey) { e.preventDefault(); setPanel("sidebar", !isPanelVisible("sidebar")); }
      else if (e.key === "b" && e.shiftKey) { e.preventDefault(); setPanel("inspector", !isPanelVisible("inspector")); }
      else if (e.key === "j") { e.preventDefault(); setPanel("terminal", !isPanelVisible("terminal")); }
    });
  }

  /* ======================================================================
     Thinking toggle (hides .thinking blocks)
     ====================================================================== */
  function setThinking(on) {
    app.classList.toggle("hide-thinking", !on);
    localStorage.setItem(THINKING_KEY, on ? "1" : "0");
    const t = $("thinkingToggle");
    if (t) t.checked = on;
  }

  function initThinking() {
    const saved = localStorage.getItem(THINKING_KEY);
    setThinking(saved === null ? true : saved !== "0");
    const t = $("thinkingToggle");
    if (t) t.addEventListener("change", function () { setThinking(t.checked); });
  }

  /* ======================================================================
     Terminal (real zsh PTY in the workspace, streamed over SSE)
     ====================================================================== */
  function termPost(path, body) {
    return apiJSON(path, { method: "POST", body: body }).catch(function () { return null; });
  }

  function fitTerminal(sendResize) {
    if (!term || !term._fitAddon) return;
    try { term._fitAddon.fit(); } catch (e) { return; }
    if (sendResize && !termExited && term.cols && term.rows) {
      termPost("/api/terminal/resize", { cols: term.cols, rows: term.rows });
    }
  }

  function connectTerminal() {
    if (termReady) return termReady;
    termExited = false;
    termReady = (async function () {
      try {
        const res = await apiFetch("/api/terminal/stream");
        if (!res.ok || !res.body) throw new Error("HTTP " + res.status);
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        (async function readLoop() {
          try {
            while (true) {
              const chunk = await reader.read();
              if (chunk.done) break;
              buf += dec.decode(chunk.value, { stream: true });
              let idx;
              while ((idx = buf.indexOf("\n\n")) !== -1) {
                const block = buf.slice(0, idx);
                buf = buf.slice(idx + 2);
                for (const line of block.split("\n")) {
                  if (line.indexOf("data:") !== 0) continue;
                  let ev;
                  try { ev = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
                  if (ev.type === "output" && ev.data) {
                    term.write(ev.data);
                  } else if (ev.type === "exit") {
                    termReady = null;
                    termExited = true;
                    term.write("\r\n\x1b[2m[shell exited — press Enter to start a new shell]\x1b[0m\r\n");
                  }
                }
              }
            }
          } catch (e) { /* aborted */ }
          if (termReady) { termReady = null; termExited = true; }
        })();
        return true;
      } catch (e) {
        termReady = null;
        termExited = true;
        term.write("\r\n\x1b[31mCould not connect to the terminal server.\x1b[0m\r\n");
        return false;
      }
    })();
    return termReady;
  }

  function initTerminal() {
    const host = $("terminal");
    if (!host || !window.Terminal) return;
    term = new window.Terminal({
      fontSize: 12,
      fontFamily: '"SF Mono", ui-monospace, Menlo, Consolas, monospace',
      cursorBlink: true,
      theme: root.getAttribute("data-theme") === "dark" ? TERM_DARK : TERM_LIGHT,
    });
    const fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term._fitAddon = fit;
    term.open(host);
    try { fit.fit(); } catch (e) { /* ignore */ }

    term.onData(function (data) {
      if (termExited || !termReady) {
        connectTerminal().then(function () {
          termPost("/api/terminal/input", { data: data });
        });
        return;
      }
      termPost("/api/terminal/input", { data: data });
    });

    term.onResize(function (size) {
      if (termExited) return;
      clearTimeout(termResizeTimer);
      termResizeTimer = setTimeout(function () {
        termPost("/api/terminal/resize", { cols: size.cols, rows: size.rows });
      }, 80);
    });

    connectTerminal().then(function () { fitTerminal(true); });
  }

  /* ======================================================================
     Resizers
     ====================================================================== */
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function initResizers() {
    document.querySelectorAll(".resizer").forEach(function (r) {
      r.addEventListener("pointerdown", function (e) {
        e.preventDefault();
        r.setPointerCapture(e.pointerId);
        r.classList.add("dragging");
        const kind = r.dataset.resize;
        const startX = e.clientX, startY = e.clientY;
        const cs = getComputedStyle(root);
        const startSidebar = parseInt(cs.getPropertyValue("--sidebar-w")) || 248;
        const startInspector = parseInt(cs.getPropertyValue("--inspector-w")) || 460;
        const startTerminal = parseInt(cs.getPropertyValue("--terminal-h")) || 190;

        function move(ev) {
          if (kind === "sidebar") root.style.setProperty("--sidebar-w", clamp(startSidebar + (ev.clientX - startX), 180, 380) + "px");
          else if (kind === "inspector") root.style.setProperty("--inspector-w", clamp(startInspector - (ev.clientX - startX), 300, 760) + "px");
          else if (kind === "terminal") root.style.setProperty("--terminal-h", clamp(startTerminal - (ev.clientY - startY), 100, 520) + "px");
        }
        function up() {
          r.classList.remove("dragging");
          window.removeEventListener("pointermove", move);
          if (cmView) cmView.requestMeasure();
          if (kind === "terminal" && term && term._fitAddon) {
            try { term._fitAddon.fit(); } catch (e) { /* ignore */ }
          }
        }
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", up, { once: true });
      });
    });
  }

  /* ======================================================================
     Inspector tabs
     ====================================================================== */
  function initTabs() {
    const tabs = document.querySelectorAll("#inspectorTabs .tab");
    const panels = document.querySelectorAll(".tab-panels .panel");
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        tabs.forEach(function (t) { t.classList.remove("active"); });
        panels.forEach(function (p) { p.classList.remove("active"); });
        tab.classList.add("active");
        const target = document.querySelector('.panel[data-panel="' + tab.dataset.tab + '"]');
        if (target) target.classList.add("active");
        if (tab.dataset.tab === "files" && cmView) cmView.requestMeasure();
        document.dispatchEvent(new CustomEvent("monstar:tab", { detail: tab.dataset.tab }));
      });
    });
  }

  /* ======================================================================
     In-app browser (with Off / Ask / On internet gate)
     ====================================================================== */
  const INTERNET_KEY = "monstar-browser-internet";
  const ALLOW_KEY = "monstar-browser-allow";
  const PROXY_PORT = (function () {
    const m = document.querySelector('meta[name="monstar-proxy-port"]');
    return m ? (parseInt(m.content, 10) || 0) : 0;
  })();
  const PROXY_KEY = (function () {
    const m = document.querySelector('meta[name="monstar-proxy-key"]');
    return m ? m.content.trim() : "";
  })();
  const PREVIEW_PORT = (function () {
    const m = document.querySelector('meta[name="monstar-preview-port"]');
    return m ? (parseInt(m.content, 10) || 0) : 0;
  })();
  const PREVIEW_KEY = (function () {
    const m = document.querySelector('meta[name="monstar-preview-key"]');
    return m ? m.content.trim() : "";
  })();

  function initBrowser() {
    const input = $("browserUrl");
    const go = $("browserGo");
    const frame = $("browserFrame");
    const notice = $("browserNotice");
    const openExt = $("browserOpenExt");
    const modeSelect = $("browserInternet");
    const allowRow = $("allowRow");
    const allowSub = $("allowSub");
    const clearAllow = $("clearAllow");
    if (!input || !frame) return;

    let lastLoaded = new URL("browser-home.html", location.href).href;
    let lastInput = "browser-home.html";
    let pendingResolved = null;

    function getMode() {
      const v = localStorage.getItem(INTERNET_KEY);
      return v === "ask" || v === "on" ? v : "off";
    }
    function getAllowlist() {
      try {
        const a = JSON.parse(localStorage.getItem(ALLOW_KEY) || "[]");
        return Array.isArray(a) ? a.filter(function (h) { return typeof h === "string"; }) : [];
      } catch (e) { return []; }
    }
    function saveAllowlist(list) {
      localStorage.setItem(ALLOW_KEY, JSON.stringify(list));
      renderAllowRow();
    }
    function renderAllowRow() {
      const list = getAllowlist();
      if (!allowRow) return;
      allowRow.hidden = list.length === 0;
      if (allowSub) allowSub.textContent = list.length + (list.length === 1 ? " site allowed: " : " sites allowed: ") + list.join(", ");
    }
    function isLocalHost(host) {
      return host === "localhost" || host === "127.0.0.1" || host === "0.0.0.0" ||
        host === "::1" || host === "[::1]" || host.endsWith(".localhost");
    }
    const tempAllow = new Set();

    function hostAllowed(host) {
      return isLocalHost(host) || tempAllow.has(host) || getAllowlist().indexOf(host) !== -1;
    }

    function proxiedUrl(url) {
      if (!PROXY_PORT) return url;
      return "http://127.0.0.1:" + PROXY_PORT + "/proxy?url=" + encodeURIComponent(url) + "&k=" + encodeURIComponent(PROXY_KEY);
    }

    function resolve(raw) {
      const v = (raw || "").trim();
      if (!v) return { ok: true, url: "browser-home.html", local: true, host: "", href: new URL("browser-home.html", location.href).href };

      if (/^(localhost|127\.0\.0\.1|0\.0\.0\.0)(:\d+)?(\/|$)/i.test(v)) {
        try {
          const u = new URL("http://" + v);
          return { ok: true, url: u.href, local: true, host: u.hostname, href: u.href };
        } catch (e) { return { ok: false, reason: "That URL isn't valid." }; }
      }

      const scheme = (/^([a-z][a-z0-9+.-]*):/i.exec(v) || [])[1];
      if (scheme) {
        const s = scheme.toLowerCase();
        if (s === "javascript" || s === "data" || s === "vbscript" || s === "blob") {
          return { ok: false, reason: "That link type is not allowed in the browser panel." };
        }
        if (s === "http" || s === "https") {
          try {
            const u = new URL(v);
            return { ok: true, url: u.href, local: isLocalHost(u.hostname), host: u.hostname, href: u.href };
          } catch (e) { return { ok: false, reason: "That URL isn't valid." }; }
        }
        if (s === "file") return { ok: true, url: v, local: true, host: "", href: v };
        if (s === "about") return { ok: true, url: "about:blank", local: true, host: "", href: "about:blank" };
        return { ok: false, reason: "Only http(s) links can be opened." };
      }

      if (/^(\.{0,2}\/)/.test(v) || /\.(html?|css|js|json|svg|png|jpe?g|gif|txt|md)(\?.*|#.*)?$/i.test(v)) {
        try {
          const u = new URL(v, location.href);
          if (u.origin !== location.origin) {
            // e.g. //example.com — that's an external site, not a local file.
            return { ok: true, url: u.href, local: isLocalHost(u.hostname), host: u.hostname, href: u.href };
          }
          return { ok: true, url: v, local: true, host: "", href: u.href };
        } catch (e) { return { ok: false, reason: "That URL isn't valid." }; }
      }

      if (/^[\w-]+(\.[\w-]+)*\.[a-z]{2,24}(:\d+)?(\/|\?|#|$)/i.test(v)) {
        try {
          const u = new URL("https://" + v);
          return { ok: true, url: u.href, local: isLocalHost(u.hostname), host: u.hostname, href: u.href };
        } catch (e) { return { ok: false, reason: "That URL isn't valid." }; }
      }

      // Not a URL — let the user search the web instead of loading a 404.
      const q = v.replace(/\s+/g, " ").slice(0, 140);
      return {
        ok: false,
        search: q,
        reason: '"' + q + '" isn\'t a web address. Type a site like example.com or a localhost address, or search the web instead.',
      };
    }

    function clearNotice() {
      if (!notice) return;
      notice.hidden = true;
      notice.className = "browser-notice";
      notice.innerHTML = "";
      pendingResolved = null;
    }
    function addButton(label, cls, onClick) {
      const b = document.createElement("button");
      b.className = "btn sm" + (cls ? " " + cls : "");
      b.textContent = label;
      b.addEventListener("click", onClick);
      return b;
    }
    function showNotice(kind, message, buttons) {
      if (!notice) return;
      notice.hidden = false;
      notice.className = "browser-notice " + kind;
      notice.innerHTML = "";
      const msg = document.createElement("span");
      msg.className = "notice-msg";
      msg.textContent = message;
      notice.appendChild(msg);
      (buttons || []).forEach(function (b) { notice.appendChild(b); });
    }
    function openSettings() {
      const tab = document.querySelector('#inspectorTabs .tab[data-tab="settings"]');
      if (tab) tab.click();
    }
    function load(resolved) {
      clearNotice();
      const href = resolved.href || resolved.url;
      const external = !resolved.local && /^https?:\/\//i.test(href);
      frame.src = external ? proxiedUrl(href) : resolved.url;
      lastLoaded = href;
      lastInput = resolved.url;
      input.value = resolved.url;
      if (external) {
        showNotice("hint", "Loaded " + resolved.host + " through Monstar's page reader. Some sites may look simplified — ↗ opens the real site.", [addButton("×", "ghost-sm", clearNotice)]);
      }
    }
    function showBlockedOff(resolved) {
      pendingResolved = resolved;
      showNotice("warn", "Internet access is off. Local files and localhost still work. Allow " + resolved.host + " for this visit, or change it in Settings.", [
        addButton("Allow once", "primary", function () { tempAllow.add(resolved.host); load(resolved); }),
        addButton("Open Settings", "", openSettings),
        addButton("Open externally ↗", "", function () { window.open(resolved.href, "_blank", "noopener"); }),
      ]);
    }
    function showAsk(resolved) {
      pendingResolved = resolved;
      showNotice("ask", "Allow the browser panel to visit " + resolved.host + "?", [
        addButton("Allow once", "primary", function () { tempAllow.add(resolved.host); load(resolved); }),
        addButton("Always allow " + resolved.host, "", function () {
          const list = getAllowlist();
          if (list.indexOf(resolved.host) === -1) { list.push(resolved.host); saveAllowlist(list); }
          load(resolved);
        }),
        addButton("Open externally ↗", "", function () { window.open(resolved.href, "_blank", "noopener"); }),
        addButton("Cancel", "", function () { clearNotice(); input.value = lastInput; }),
      ]);
    }
    function navigate(raw) {
      const r = resolve(raw);
      if (!r.ok) {
        const buttons = [];
        if (r.search) {
          buttons.push(addButton("Search the web ↗", "primary", function () {
            window.open("https://duckduckgo.com/?q=" + encodeURIComponent(r.search), "_blank", "noopener");
          }));
        }
        buttons.push(addButton("Dismiss", "", function () { clearNotice(); input.value = lastInput; }));
        showNotice("warn", r.reason, buttons);
        return;
      }
      if (r.local) { load(r); return; }
      const mode = getMode();
      if (!hostAllowed(r.host)) {
        if (mode === "off") { showBlockedOff(r); return; }
        if (mode === "ask") { showAsk(r); return; }
      }
      load(r);
    }

    go.addEventListener("click", function () { navigate(input.value); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); navigate(input.value); }
      if (e.key === "Escape") { clearNotice(); input.value = lastInput; input.blur(); }
    });
    openExt.addEventListener("click", function () {
      if (lastLoaded && lastLoaded !== "about:blank") window.open(lastLoaded, "_blank", "noopener");
    });
    if (modeSelect) {
      modeSelect.value = getMode();
      modeSelect.addEventListener("change", function () {
        localStorage.setItem(INTERNET_KEY, modeSelect.value);
        tempAllow.clear();
        clearNotice();
      });
    }
    if (clearAllow) clearAllow.addEventListener("click", function () { saveAllowlist([]); });
    window.addEventListener("message", function (e) {
      if (e.source !== frame.contentWindow) return;
      const data = e.data;
      if (data && data.type === "monstar-navigate" && typeof data.url === "string") {
        input.value = data.url;
        navigate(data.url);
      }
    });
    renderAllowRow();
  }

  /* ======================================================================
     Preview panel: local dev servers + workspace HTML / Markdown files
     ====================================================================== */
  function populatePreviewFiles() {
    const sel = $("previewFileSelect");
    if (!sel) return;
    const keep = sel.value;
    const files = state.tree.filter(function (n) {
      return n.type === "file" &&
        /\.(html?|md|markdown)$/i.test(n.name) &&
        n.path.indexOf(".monstar/") !== 0 &&
        n.path.indexOf("vendor/") === -1;
    }).map(function (n) { return n.path; });
    sel.innerHTML = "";
    const first = document.createElement("option");
    first.value = "";
    first.textContent = "Choose an HTML / Markdown file…";
    sel.appendChild(first);
    files.forEach(function (p) {
      const o = document.createElement("option");
      o.value = p;
      o.textContent = p;
      sel.appendChild(o);
    });
    if (keep && files.indexOf(keep) !== -1) sel.value = keep;
  }

  function initPreview() {
    const input = $("previewUrl");
    const go = $("previewGo");
    const reload = $("previewReload");
    const frame = $("previewFrame");
    const empty = $("previewEmpty");
    const detectedHost = $("previewDetected");
    const fileSel = $("previewFileSelect");
    const notice = $("previewNotice");
    if (!input || !go || !reload || !frame) return;

    let current = null;

    function setEmpty(show) {
      if (empty) empty.hidden = !show;
      frame.hidden = show;
    }

    function showPreviewNotice(msg) {
      if (!notice) return;
      if (!msg) {
        notice.hidden = true;
        notice.innerHTML = "";
        return;
      }
      notice.hidden = false;
      notice.className = "browser-notice warn";
      notice.innerHTML = "";
      const span = document.createElement("span");
      span.textContent = msg;
      const btn = document.createElement("button");
      btn.className = "btn";
      btn.textContent = "Dismiss";
      btn.addEventListener("click", function () { notice.hidden = true; });
      notice.appendChild(span);
      notice.appendChild(btn);
    }

    function normalize(raw) {
      const v = (raw || "").trim();
      if (!v) return null;
      if (/^\d{2,5}$/.test(v)) return "http://localhost:" + v + "/";
      if (/^(localhost|127\.0\.0\.1|0\.0\.0\.0)(:\d+)?(\/.*)?$/i.test(v)) {
        try { return new URL("http://" + v).href; } catch (e) { return null; }
      }
      if (/^https?:\/\//i.test(v)) {
        try { return new URL(v).href; } catch (e) { return null; }
      }
      if (/^[a-z0-9.-]+\.(local|test|internal)(:\d+)?(\/.*)?$/i.test(v)) {
        try { return new URL("http://" + v).href; } catch (e) { return null; }
      }
      return null;
    }

    function previewMarkdown(path) {
      const lower = path.toLowerCase();
      if (!(lower.endsWith(".md") || lower.endsWith(".markdown"))) return false;
      current = { kind: "md", path: path };
      input.value = path;
      if (fileSel) fileSel.value = path;
      setEmpty(false);
      apiJSON("/api/file?path=" + encodeURIComponent(path)).then(function (data) {
        const dark = root.getAttribute("data-theme") === "dark";
        const css = dark
          ? "body{margin:0;padding:22px 26px;background:#181817;color:#e8e8e6;font:14px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}a{color:#6cb3ff}code,pre{font-family:ui-monospace,Menlo,monospace;font-size:12.5px;background:#222220;border-radius:5px}pre{padding:10px 12px;overflow:auto}code{padding:1px 4px}pre code{padding:0;background:none}h1,h2,h3{line-height:1.3}blockquote{margin:0;padding-left:12px;border-left:3px solid #3a3a37;color:#a3a3a0}table{border-collapse:collapse}th,td{border:1px solid #3a3a37;padding:5px 9px}"
          : "body{margin:0;padding:22px 26px;background:#ffffff;color:#1f2023;font:14px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}a{color:#0068d6}code,pre{font-family:ui-monospace,Menlo,monospace;font-size:12.5px;background:#f2f2f0;border-radius:5px}pre{padding:10px 12px;overflow:auto}code{padding:1px 4px}pre code{padding:0;background:none}h1,h2,h3{line-height:1.3}blockquote{margin:0;padding-left:12px;border-left:3px solid #d8d8d4;color:#666}table{border-collapse:collapse}th,td{border:1px solid #d8d8d4;padding:5px 9px}";
        frame.removeAttribute("src");
        frame.srcdoc = "<!doctype html><html><head><meta charset='utf-8'><style>" + css +
          "</style></head><body>" + renderMarkdown(data.content || "") + "</body></html>";
      }).catch(function (e) {
        if (current && current.kind === "md" && current.path === path) current = null;
        showPreviewNotice("Could not preview " + path + ": " + (e.message || e));
      });
      return true;
    }

    function loadFile(path) {
      showPreviewNotice("");
      if (previewMarkdown(path)) return;
      if (!PREVIEW_PORT || !PREVIEW_KEY) {
        showPreviewNotice("File preview needs the local preview server. Restart server.py and reload this page.");
        return;
      }
      const encodedPath = path.split("/").map(encodeURIComponent).join("/");
      const url = "http://127.0.0.1:" + PREVIEW_PORT + "/preview/" +
        encodeURIComponent(PREVIEW_KEY) + "/" + encodedPath;
      current = { kind: "file", path: path };
      input.value = path;
      if (fileSel) fileSel.value = path;
      frame.removeAttribute("srcdoc");
      frame.src = url;
      setEmpty(false);
    }

    function loadUrl(url) {
      showPreviewNotice("");
      current = { kind: "url", url: url };
      input.value = url;
      frame.removeAttribute("srcdoc");
      frame.src = url;
      setEmpty(false);
    }

    function reloadPreview() {
      if (!current) { detect(true); return; }
      if (current.kind === "url") {
        const url = current.url;
        frame.src = "about:blank";
        setTimeout(function () {
          if (current && current.kind === "url") frame.src = url;
        }, 60);
      } else {
        loadFile(current.path);
      }
    }

    async function detect(auto) {
      let ports = [];
      try {
        const data = await apiJSON("/api/preview/detect");
        ports = data.ports || [];
        state.previewPorts = ports;
      } catch (e) { ports = []; }
      if (detectedHost) {
        detectedHost.innerHTML = "";
        ports.forEach(function (p) {
          const b = document.createElement("button");
          b.className = "btn";
          b.textContent = "localhost:" + p;
          b.addEventListener("click", function () { loadUrl("http://localhost:" + p + "/"); });
          detectedHost.appendChild(b);
        });
      }
      if (empty) {
        const titleEl = empty.querySelector(".preview-title");
        if (titleEl) titleEl.textContent = ports.length ? "Local dev server detected" : "No local dev server detected";
      }
      if (auto && !current && ports.length) {
        const panel = document.querySelector('.panel[data-panel="preview"]');
        if (panel && panel.classList.contains("active")) {
          loadUrl("http://localhost:" + ports[0] + "/");
        }
      }
    }

    go.addEventListener("click", function () {
      const v = input.value.trim();
      if (!v) return;
      if (/\.(html?|md|markdown)$/i.test(v) && !/^[a-z][a-z0-9+.-]*:/i.test(v)) {
        loadFile(v.replace(/^\.\//, ""));
        return;
      }
      const url = normalize(v);
      if (!url) {
        showPreviewNotice("Enter a localhost URL like localhost:3000, a port number, or a workspace .html/.md file.");
        return;
      }
      loadUrl(url);
    });
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); go.click(); }
    });
    reload.addEventListener("click", reloadPreview);
    if (fileSel) fileSel.addEventListener("change", function () {
      if (fileSel.value) loadFile(fileSel.value);
    });
    document.addEventListener("monstar:tab", function (e) {
      if (e.detail === "preview") detect(true);
    });

    populatePreviewFiles();
    detect(true);
  }

  /* ======================================================================
     API + state
     ====================================================================== */
  const TOKEN = (function () {
    const m = document.querySelector('meta[name="monstar-token"]');
    return m ? m.content.trim() : "";
  })();

  const state = {
    config: null,
    sessions: [],
    activeId: null,
    running: false,
    streamAbort: null,
    turn: null,
    pendingTools: [],
    approvals: {},
    tree: [],
    currentFile: null,
    attachments: [],
    previewPorts: [],
  };

  async function apiFetch(path, opts) {
    opts = opts || {};
    const headers = Object.assign({ "X-Monstar-Token": TOKEN }, opts.headers || {});
    let body = opts.body;
    if (body && typeof body === "object") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    return fetch(path, Object.assign({}, opts, { headers: headers, body: body }));
  }

  async function apiJSON(path, opts) {
    const res = await apiFetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch (e) { /* ignore */ }
    if (!res.ok) {
      const msg = (data && (data.error || data.message)) || ("HTTP " + res.status);
      throw new Error(msg);
    }
    return data;
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function sanitizeHtml(html) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    tpl.content.querySelectorAll("script,style,iframe,object,embed,link,meta,form,input,button,textarea,select").forEach(function (n) { n.remove(); });
    tpl.content.querySelectorAll("*").forEach(function (el) {
      Array.from(el.attributes).forEach(function (attr) {
        const n = attr.name.toLowerCase();
        const v = attr.value.trim().toLowerCase().replace(/\s+/g, "");
        if (n.startsWith("on")) el.removeAttribute(attr.name);
        else if ((n === "href" || n === "src" || n === "xlink:href") && (v.startsWith("javascript:") || v.startsWith("data:text/html"))) el.removeAttribute(attr.name);
        else if (n === "style" && /expression|javascript:/i.test(v)) el.removeAttribute(attr.name);
      });
    });
    return tpl.innerHTML;
  }

  function renderMarkdown(text) {
    const src = String(text == null ? "" : text);
    if (window.marked && typeof window.marked.parse === "function") {
      try { return sanitizeHtml(window.marked.parse(src)); } catch (e) { /* fall through */ }
    }
    return "<p>" + escapeHtml(src).replace(/\n/g, "<br>") + "</p>";
  }

  /* ======================================================================
     Context menus, dialogs, clipboard, toasts
     ====================================================================== */
  function toast(message, kind) {
    const host = $("toastHost");
    if (!host) return;
    const el = document.createElement("div");
    el.className = "toast" + (kind === "err" ? " err" : "");
    el.textContent = message;
    host.appendChild(el);
    setTimeout(function () {
      el.classList.add("leaving");
      setTimeout(function () { el.remove(); }, 200);
    }, 1700);
  }

  async function copyText(text, label) {
    const str = String(text == null ? "" : text);
    if (!str) { toast("Nothing to copy"); return; }
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(str);
        ok = true;
      }
    } catch (e) { ok = false; }
    if (!ok) {
      try {
        const ta = document.createElement("textarea");
        ta.value = str;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        ta.style.top = "0";
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, ta.value.length);
        ok = document.execCommand("copy");
        ta.remove();
      } catch (e) { ok = false; }
    }
    toast(ok ? ((label || "Text") + " copied") : "Could not copy to clipboard", ok ? "" : "err");
  }

  function showDialog(opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
      const overlay = document.createElement("div");
      overlay.className = "modal-overlay";
      const box = document.createElement("div");
      box.className = "modal";
      box.setAttribute("role", "dialog");
      box.setAttribute("aria-modal", "true");

      const title = document.createElement("div");
      title.className = "modal-title";
      title.textContent = opts.title || "";
      box.appendChild(title);

      if (opts.message) {
        const message = document.createElement("div");
        message.className = "modal-message";
        message.textContent = opts.message;
        box.appendChild(message);
      }

      let input = null;
      if (opts.input !== undefined && opts.input !== null) {
        input = document.createElement("input");
        input.type = "text";
        input.className = "modal-input";
        input.value = String(opts.input);
        input.maxLength = opts.maxLength || 120;
        input.spellcheck = false;
        input.autocomplete = "off";
        box.appendChild(input);
      }

      const actions = document.createElement("div");
      actions.className = "modal-actions";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "btn";
      cancel.textContent = opts.cancelLabel || "Cancel";
      const confirm = document.createElement("button");
      confirm.type = "button";
      confirm.className = "btn " + (opts.danger ? "danger" : "approve");
      confirm.textContent = opts.confirmLabel || "OK";
      actions.appendChild(cancel);
      actions.appendChild(confirm);
      box.appendChild(actions);
      overlay.appendChild(box);

      let done = false;
      function finish(value) {
        if (done) return;
        done = true;
        document.removeEventListener("keydown", onKey, true);
        overlay.remove();
        resolve(value);
      }
      function cancelValue() { finish(input ? null : false); }
      function submit() {
        if (input) {
          const v = input.value.trim();
          if (!v) { input.focus(); return; }
          finish(v);
        } else {
          finish(true);
        }
      }
      function onKey(e) {
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          cancelValue();
        } else if (e.key === "Enter" && input && e.target === input) {
          e.preventDefault();
          submit();
        }
      }
      cancel.addEventListener("click", cancelValue);
      confirm.addEventListener("click", submit);
      overlay.addEventListener("mousedown", function (e) {
        if (e.target === overlay) cancelValue();
      });
      document.addEventListener("keydown", onKey, true);
      document.body.appendChild(overlay);
      setTimeout(function () {
        if (input) { input.focus(); input.select(); }
        else if (opts.danger) cancel.focus();
        else confirm.focus();
      }, 0);
    });
  }

  function closeContextMenu() {
    const menu = $("contextMenu");
    if (menu && !menu.hidden) {
      menu.hidden = true;
      menu.innerHTML = "";
    }
  }

  function openContextMenu(ev, rawItems) {
    ev.preventDefault();
    ev.stopPropagation();
    hideMention();
    const am = $("attachMenu");
    if (am) {
      am.hidden = true;
      const ab = $("attachBtn");
      if (ab) ab.setAttribute("aria-expanded", "false");
    }
    const menu = $("contextMenu");
    if (!menu) return;
    const items = [];
    (rawItems || []).forEach(function (it) {
      if (!it) return;
      if (it === "-" || it.sep) {
        if (items.length && items[items.length - 1] !== "-") items.push("-");
        return;
      }
      if (it.hidden) return;
      items.push(it);
    });
    while (items.length && items[items.length - 1] === "-") items.pop();
    menu.innerHTML = "";
    items.forEach(function (it) {
      if (it === "-") {
        const sep = document.createElement("div");
        sep.className = "ctx-sep";
        menu.appendChild(sep);
        return;
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ctx-item" + (it.danger ? " danger" : "");
      btn.setAttribute("role", "menuitem");
      btn.textContent = it.label;
      btn.addEventListener("click", function (e) {
        e.stopPropagation();
        closeContextMenu();
        try {
          const r = it.action && it.action();
          if (r && typeof r.catch === "function") r.catch(function (err) { toast(err.message || String(err), "err"); });
        } catch (err) {
          toast(err.message || String(err), "err");
        }
      });
      menu.appendChild(btn);
    });
    if (!items.length) return;
    menu.hidden = false;
    const rect = menu.getBoundingClientRect();
    let x = ev.clientX;
    let y = ev.clientY;
    if (x + rect.width > window.innerWidth - 6) x = Math.max(6, window.innerWidth - rect.width - 6);
    if (y + rect.height > window.innerHeight - 6) y = Math.max(6, window.innerHeight - rect.height - 6);
    menu.style.left = Math.max(6, x) + "px";
    menu.style.top = Math.max(6, y) + "px";
    const first = menu.querySelector(".ctx-item");
    if (first) { try { first.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
  }

  function messagePlainText(msgEl, includeThinking) {
    const body = msgEl.querySelector(".msg-body");
    if (!body) return "";
    const parts = [];
    body.childNodes.forEach(function (node) {
      if (node.nodeType === 3) {
        const t = node.textContent.trim();
        if (t) parts.push(t);
        return;
      }
      if (node.nodeType !== 1) return;
      if (!includeThinking && node.classList.contains("thinking")) return;
      const t = (node.innerText || node.textContent || "").trim();
      if (t) parts.push(t);
    });
    return parts.join("\n\n").trim();
  }

  function messageMarkdownText(msgEl) {
    const body = msgEl.querySelector(".msg-body");
    if (!body) return "";
    const blocks = Array.from(body.querySelectorAll(".md"));
    if (!blocks.length) return messagePlainText(msgEl, false);
    return blocks.map(function (b) { return b.dataset.raw || (b.innerText || b.textContent || ""); })
      .join("\n\n").trim();
  }

  function toolOutputText(toolEl) {
    const body = toolEl.querySelector(".tool-body");
    if (!body) return "";
    const pres = Array.from(body.querySelectorAll("pre"));
    if (pres.length) return pres.map(function (p) { return p.textContent || ""; }).join("\n\n").trim();
    return (body.innerText || body.textContent || "").trim();
  }

  function openFileInFilesTab(path) {
    if (!isPanelVisible("inspector")) setPanel("inspector", true);
    const tab = document.querySelector('#inspectorTabs .tab[data-tab="files"]');
    if (tab) tab.click();
    return openFile(path);
  }

  function openInPreview(path) {
    if (!isPanelVisible("inspector")) setPanel("inspector", true);
    const tab = document.querySelector('#inspectorTabs .tab[data-tab="preview"]');
    if (tab) tab.click();
    const sel = $("previewFileSelect");
    if (sel) {
      let opt = Array.from(sel.options).find(function (o) { return o.value === path; });
      if (!opt) {
        opt = document.createElement("option");
        opt.value = path;
        opt.textContent = path;
        sel.appendChild(opt);
      }
      sel.value = path;
      sel.dispatchEvent(new Event("change", { bubbles: true }));
      return;
    }
    const inp = $("previewUrl");
    if (inp) inp.value = path;
    const go = $("previewGo");
    if (go) go.click();
  }

  function workspaceAbsPath(rel) {
    const ws = (state.config && state.config.workspace) || "";
    if (!ws) return rel;
    return ws.replace(/\/+$/, "") + "/" + String(rel || "").replace(/^\/+/, "");
  }

  function insertMentionIntoComposer(path) {
    const input = $("composerInput");
    if (!input) return;
    const start = input.selectionStart == null ? input.value.length : input.selectionStart;
    const end = input.selectionEnd == null ? start : input.selectionEnd;
    const before = input.value.slice(0, start);
    const after = input.value.slice(end);
    const needsSpace = before.length > 0 && !/\s$/.test(before);
    const insert = (needsSpace ? " " : "") + "@" + path + " ";
    input.value = before + insert + after;
    const pos = before.length + insert.length;
    try { input.setSelectionRange(pos, pos); } catch (e) { /* ignore */ }
    input.focus();
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }

  /* ======================================================================
     Transcript: history rendering + live turn rendering
     ====================================================================== */
  const transcript = $("transcript");

  function scrollToBottom() { transcript.scrollTop = transcript.scrollHeight; }

  function clearEmptyState() {
    const e = transcript.querySelector(".empty-state");
    if (e) e.remove();
  }

  function showEmptyState() {
    transcript.innerHTML =
      '<div class="empty-state">' +
        '<div class="big">What are we building?</div>' +
        '<div class="muted">Ask Monstar to write code, fix bugs, or explain a repo.<br>In <strong>ask</strong> mode, every write and shell command waits for your approval.</div>' +
      '</div>';
  }

  function createAssistantBubble() {
    clearEmptyState();
    const el = document.createElement("div");
    el.className = "msg assistant";
    el.innerHTML = '<div class="msg-avatar ai">◈</div><div class="msg-body"></div>';
    transcript.appendChild(el);
    return el.querySelector(".msg-body");
  }

  function ensureLiveAssistant() {
    if (!state.turn) state.turn = { userEl: null, aiBody: null };
    if (!state.turn.aiBody) state.turn.aiBody = createAssistantBubble();
    return state.turn.aiBody;
  }

  // Finish any live streaming text/reasoning blocks for the current turn:
  // render the accumulated Markdown once and let the thinking block settle.
  function finalizeStreaming() {
    const t = state.turn;
    if (!t) return;
    if (t.streamReasoning) {
      t.streamReasoning.el.classList.remove("streaming");
      t.streamReasoning.el.classList.add("done");
      t.streamReasoning = null;
    }
    if (t.streamText) {
      const block = t.streamText;
      t.streamText = null;
      block.el.classList.remove("streaming");
      if (block.raw && block.raw.trim()) {
        block.el.classList.add("done");
        block.el.dataset.raw = block.raw;
        block.el.innerHTML = renderMarkdown(block.raw);
      } else {
        block.el.remove();
      }
    }
  }

  function handleDelta(kind, text) {
    if (!text) return;
    const body = ensureLiveAssistant();
    const t = state.turn;
    if (kind === "reasoning") {
      if (!t.streamReasoning) {
        const div = document.createElement("div");
        div.className = "thinking streaming";
        div.innerHTML = '<div class="thinking-head"><span class="pulse"></span> Thinking</div><div class="thinking-body"></div>';
        body.appendChild(div);
        t.streamReasoning = { el: div, bodyEl: div.querySelector(".thinking-body"), raw: "" };
      }
      t.streamReasoning.raw += text;
      t.streamReasoning.bodyEl.textContent = t.streamReasoning.raw;
    } else {
      if (t.streamReasoning) {
        t.streamReasoning.el.classList.remove("streaming");
        t.streamReasoning.el.classList.add("done");
        t.streamReasoning = null;
      }
      if (!t.streamText) {
        const div = document.createElement("div");
        div.className = "md streaming";
        body.appendChild(div);
        t.streamText = { el: div, raw: "" };
      }
      t.streamText.raw += text;
      t.streamText.el.textContent = t.streamText.raw;
    }
    scrollToBottom();
  }

  function appendUserElement(text) {
    clearEmptyState();
    const el = document.createElement("div");
    el.className = "msg user";
    el.innerHTML = '<div class="msg-avatar">You</div><div class="msg-body"></div>';
    el.querySelector(".msg-body").textContent = text;
    transcript.appendChild(el);
    scrollToBottom();
    return el;
  }

  function appendTextToBody(body, text) {
    if (!text) return;
    const div = document.createElement("div");
    div.className = "md";
    div.dataset.raw = text;
    div.innerHTML = renderMarkdown(text);
    body.appendChild(div);
    scrollToBottom();
  }

  function appendReasoningToBody(body, text) {
    if (!text) return;
    const div = document.createElement("div");
    div.className = "thinking";
    div.innerHTML = '<div class="thinking-head"><span class="pulse"></span> Thinking</div><div class="thinking-body"></div>';
    div.querySelector(".thinking-body").textContent = text;
    body.appendChild(div);
    scrollToBottom();
  }

  /* ---- tool cards ---- */
  const TOOL_ICONS = { read_file: "📄", write_file: "📝", edit_file: "✏️", run_shell: "▶", list_files: "📁", search_files: "🔎" };

  function toolIcon(name) { return TOOL_ICONS[name] || "🔧"; }

  function toolSummary(name, args) {
    args = args || {};
    if (name === "run_shell") return String(args.command || "");
    if (name === "search_files") return String(args.pattern || "") + (args.path ? " · " + args.path : "");
    if (args.path) return String(args.path);
    return "";
  }

  function miniDiff(oldStr, newStr) {
    const wrap = document.createElement("div");
    wrap.className = "mini-diff";
    String(oldStr == null ? "" : oldStr).split("\n").forEach(function (line) {
      const d = document.createElement("div"); d.className = "dl del"; d.textContent = "- " + line; wrap.appendChild(d);
    });
    String(newStr == null ? "" : newStr).split("\n").forEach(function (line) {
      const d = document.createElement("div"); d.className = "dl add"; d.textContent = "+ " + line; wrap.appendChild(d);
    });
    return wrap;
  }

  function toolBodyContent(name, args, result) {
    args = args || {};
    const nodes = [];
    if (result === undefined || result === null) {
      if (name === "write_file") {
        const pre = document.createElement("pre"); pre.textContent = String(args.content || ""); nodes.push(pre); return nodes;
      }
      if (name === "edit_file") { nodes.push(miniDiff(args.old_string, args.new_string)); return nodes; }
      if (name === "run_shell") {
        const pre = document.createElement("pre"); pre.className = "term-out"; pre.textContent = "$ " + String(args.command || ""); nodes.push(pre); return nodes;
      }
      const pre = document.createElement("pre"); pre.textContent = "Running…"; nodes.push(pre); return nodes;
    }
    if (name === "edit_file") nodes.push(miniDiff(args.old_string, args.new_string));
    const pre = document.createElement("pre");
    if (name === "run_shell") pre.className = "term-out";
    pre.textContent = String(result);
    nodes.push(pre);
    return nodes;
  }

  function setToolCardResult(card, result, name, args) {
    const resStr = String(result == null ? "" : result);
    card._toolResult = resStr;
    if (args) card._toolArgs = args;
    const denied = /^DENIED/i.test(resStr);
    const failed = denied || /^ERROR/i.test(resStr) || /\(exit code: [1-9]\d*\)/.test(resStr);
    const status = card.querySelector(".tool-status");
    status.className = "tool-status " + (failed ? (denied ? "warn" : "err") : "ok");
    status.textContent = failed ? (denied ? "denied" : "failed") : "done";
    const body = card.querySelector(".tool-body");
    body.innerHTML = "";
    toolBodyContent(name, args, resStr).forEach(function (n) { body.appendChild(n); });
  }

  function createToolCard(name, args, result, statusOverride) {
    const card = document.createElement("div");
    card.className = "tool";
    card.dataset.open = "true";
    card._toolName = name;
    card._toolArgs = args || {};
    card._toolResult = result;
    card.innerHTML =
      '<button class="tool-head">' +
        '<span class="tool-icon">' + toolIcon(name) + '</span>' +
        '<span class="tool-name">' + escapeHtml(name) + '</span>' +
        '<span class="tool-arg">' + escapeHtml(toolSummary(name, args)) + '</span>' +
        '<span class="tool-status pending">running…</span>' +
        '<span class="chev">▾</span>' +
      '</button><div class="tool-body"></div>';
    const body = card.querySelector(".tool-body");
    if (result === undefined || result === null) {
      toolBodyContent(name, args, null).forEach(function (n) { body.appendChild(n); });
    } else {
      setToolCardResult(card, result, name, args);
      if (statusOverride && statusOverride !== "done") {
        const st = card.querySelector(".tool-status");
        st.className = "tool-status " + (statusOverride === "denied" ? "warn" : "err");
        st.textContent = statusOverride;
      }
    }
    return card;
  }

  /* ---- approvals ---- */
  function approvalDetail(name, args) {
    args = args || {};
    const wrap = document.createElement("div");
    if (name === "write_file") {
      const pre = document.createElement("pre"); pre.className = "approval-pre"; pre.textContent = String(args.content || ""); wrap.appendChild(pre);
    } else if (name === "edit_file") {
      wrap.appendChild(miniDiff(args.old_string, args.new_string));
    } else if (name === "run_shell") {
      const pre = document.createElement("pre"); pre.className = "approval-pre"; pre.textContent = String(args.command || ""); wrap.appendChild(pre);
    } else {
      const pre = document.createElement("pre"); pre.className = "approval-pre"; pre.textContent = JSON.stringify(args, null, 2); wrap.appendChild(pre);
    }
    return wrap;
  }

  function setApprovalResolved(card, allow, text) {
    const head = card.querySelector(".approval-head");
    const color = allow ? "var(--ok)" : "var(--err)";
    head.style.background = "var(--inset)";
    head.style.color = color;
    const dot = head.querySelector(".warn-dot");
    if (dot) dot.style.background = color;
    if (head.lastChild && head.lastChild.nodeType === 3) {
      head.lastChild.textContent = " " + (allow ? "Approved" : "Denied");
    }
    const actions = card.querySelector(".approval-actions");
    if (actions) {
      actions.innerHTML = '<span class="muted" style="font-size:12px">' +
        escapeHtml(text || (allow ? "Approved — continuing" : "Denied — the agent will try another approach")) + '</span>';
    }
  }

  function createApprovalCard(id, name, args) {
    const card = document.createElement("div");
    card.className = "approval";
    card.innerHTML =
      '<div class="approval-head"><span class="warn-dot"></span> Approval needed</div>' +
      '<div class="approval-body"><div class="approval-cmd">' + escapeHtml(name) +
        ' <span class="muted">' + escapeHtml(toolSummary(name, args)) + '</span></div></div>' +
      '<div class="approval-actions">' +
        '<button class="btn approve">Approve</button>' +
        '<button class="btn deny">Deny</button>' +
        '<label class="remember"><input type="checkbox"> Always allow ' + escapeHtml(name) + '</label>' +
      '</div>';
    card.querySelector(".approval-body").appendChild(approvalDetail(name, args));

    const approveBtn = card.querySelector(".approve");
    const denyBtn = card.querySelector(".deny");
    const rememberBox = card.querySelector(".remember input");

    async function decide(allow) {
      approveBtn.disabled = true; denyBtn.disabled = true; rememberBox.disabled = true;
      const sid = state.activeId;
      try {
        await apiJSON("/api/sessions/" + sid + "/approve", {
          method: "POST",
          body: { id: id, allow: allow, remember: rememberBox.checked },
        });
      } catch (e) {
        const actions = card.querySelector(".approval-actions");
        if (actions) {
          actions.innerHTML = '<span style="font-size:12px;color:var(--err)">Could not send decision: ' + escapeHtml(e.message) + '</span>';
        }
      }
    }
    approveBtn.addEventListener("click", function () { decide(true); });
    denyBtn.addEventListener("click", function () { decide(false); });
    return card;
  }

  function attachApprovalCard(ev) {
    const body = ensureLiveAssistant();
    const card = createApprovalCard(ev.id, ev.name, ev.args || {});
    state.approvals[ev.id] = card;
    body.appendChild(card);
    scrollToBottom();
  }

  /* ---- history rendering ---- */
  function renderTranscript(messages) {
    transcript.innerHTML = "";
    state.turn = null;
    state.approvals = {};
    state.pendingTools = [];

    if (!messages || !messages.length) {
      showEmptyState();
      updateMeter([]);
      return;
    }

    const toolResults = {};
    messages.forEach(function (m) {
      if (m.role === "tool" && m.tool_call_id) toolResults[m.tool_call_id] = m.content;
    });

    let currentBody = null;

    function looksLikeJsonToolCall(content) {
      const m = /```(?:json)?\s*(\{[\s\S]*?\})\s*```/.exec(content || "");
      if (!m) return false;
      try {
        const o = JSON.parse(m[1]);
        return !!(o && (o.tool || o.name));
      } catch (e) { return false; }
    }

    messages.forEach(function (m) {
      if (!m || m.role === "system") return;

      if (m.role === "user") {
        const text = String(m.content || "");
        const fb = /^Tool ([a-z_]+) result:\n/.exec(text);
        if (fb) {
          if (!currentBody) currentBody = createAssistantBubble();
          const name = fb[1];
          const rest = text.slice(fb[0].length).replace(/\n\nContinue the task\.?$/, "");
          currentBody.appendChild(createToolCard(name, {}, rest));
          return;
        }
        clearEmptyState();
        const el = document.createElement("div");
        el.className = "msg user";
        el.innerHTML = '<div class="msg-avatar">You</div><div class="msg-body"></div>';
        el.querySelector(".msg-body").textContent = text;
        transcript.appendChild(el);
        currentBody = null;
        return;
      }

      if (m.role === "assistant") {
        const hasText = String(m.content || "").trim().length > 0;
        const calls = Array.isArray(m.tool_calls) ? m.tool_calls : [];
        if (!hasText && !calls.length) return;
        if (!currentBody) currentBody = createAssistantBubble();
        if (hasText && !looksLikeJsonToolCall(m.content)) appendTextToBody(currentBody, m.content);
        calls.forEach(function (tc) {
          const fn = tc.function || {};
          let args = {};
          try { args = JSON.parse(fn.arguments || "{}"); } catch (e) { args = { _raw: fn.arguments || "" }; }
          const res = toolResults[tc.id];
          const card = createToolCard(fn.name || "tool", args, res === undefined ? "(no result recorded)" : res, res === undefined ? "no result" : "");
          currentBody.appendChild(card);
        });
      }
    });

    if (!transcript.children.length) showEmptyState();
    updateMeter(messages);
    scrollToBottom();
  }

  function updateMeter(messages) {
    const chars = (messages || []).filter(function (m) { return m.role !== "system"; })
      .reduce(function (n, m) { return n + String(m.content || "").length; }, 0);
    const pct = Math.min(100, Math.round((chars / 4) / 32000 * 100));
    const fill = $("meterFill"), label = $("meterLabel");
    if (fill) fill.style.width = pct + "%";
    if (label) label.textContent = pct + "%";
  }

  /* ======================================================================
     Live stream (SSE over fetch, POST start then GET stream)
     ====================================================================== */
  function abortStream() {
    if (state.streamAbort) {
      try { state.streamAbort.abort(); } catch (e) { /* ignore */ }
      state.streamAbort = null;
    }
  }

  async function consumeStream(sid, after) {
    abortStream();
    const ctrl = new AbortController();
    state.streamAbort = ctrl;
    let res;
    try {
      res = await apiFetch("/api/sessions/" + sid + "/stream?after=" + after, { signal: ctrl.signal });
      if (!res.ok || !res.body) throw new Error("stream HTTP " + res.status);
    } catch (e) {
      if (e && e.name === "AbortError") return;
      handleStreamEnded(sid);
      return;
    }

    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    try {
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buf += dec.decode(chunk.value, { stream: true });
        let idx;
        while ((idx = buf.indexOf("\n\n")) !== -1) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          const lines = block.split("\n");
          for (const line of lines) {
            if (line.indexOf("data:") !== 0) continue;
            const raw = line.slice(5).trim();
            if (!raw) continue;
            let ev;
            try { ev = JSON.parse(raw); } catch (e) { continue; }
            if (sid === state.activeId) handleEvent(ev);
          }
        }
      }
    } catch (e) {
      if (!(e && e.name === "AbortError")) console.warn("Monstar stream ended:", e);
    } finally {
      if (state.streamAbort === ctrl) state.streamAbort = null;
      if (sid === state.activeId && state.running && !ctrl.signal.aborted) handleStreamEnded(sid);
    }
  }

  function handleStreamEnded(sid) {
    if (sid !== state.activeId) return;
    if (!state.running) return;
    // Stream closed but UI thinks a turn is running — ask the server.
    apiJSON("/api/sessions/" + sid).then(function (data) {
      if (data.session && !data.session.running) finishTurn(false);
    }).catch(function () { finishTurn(false); });
  }

  function setRunningUI(on) {
    state.running = on;
    const btn = $("sendBtn");
    if (btn) {
      btn.textContent = on ? "■" : "↑";
      btn.classList.toggle("stop", on);
      btn.title = on ? "Stop the current turn" : "Send";
    }
    const dot = $("sessionDot");
    if (dot) dot.className = "dot " + (on ? "warn" : "ok");
    renderSessions();
  }

  function finishTurn(refresh) {
    setRunningUI(false);
    state.turn = null;
    state.pendingTools = [];
    state.approvals = {};
    if (refresh !== false) {
      loadSessions().catch(function () { /* ignore */ });
      refreshTree().catch(function () { /* ignore */ });
      refreshDiff().catch(function () { /* ignore */ });
    }
  }

  function handleCancelled() {
    const t = state.turn;
    if (t) {
      if (t.aiBody) {
        const bubble = t.aiBody.closest(".msg");
        if (bubble) bubble.remove();
      }
      if (t.userEl) t.userEl.remove();
    }
    if (!transcript.querySelector(".msg")) showEmptyState();
    const note = document.createElement("div");
    note.className = "run-note";
    note.textContent = "Turn cancelled — nothing was saved.";
    transcript.appendChild(note);
    scrollToBottom();
    finishTurn(false);
    loadSessions().catch(function () { /* ignore */ });
  }

  function handleEvent(ev) {
    const type = ev && ev.type;
    if (type === "reasoning_delta") {
      handleDelta("reasoning", ev.text || "");
      return;
    }
    if (type === "text_delta") {
      handleDelta("text", ev.text || "");
      return;
    }
    if (type === "reasoning") {
      finalizeStreaming();
      appendReasoningToBody(ensureLiveAssistant(), ev.text || "");
      return;
    }
    if (type === "text") {
      finalizeStreaming();
      appendTextToBody(ensureLiveAssistant(), ev.text || "");
      return;
    }
    if (type === "tool_call") {
      finalizeStreaming();
      const body = ensureLiveAssistant();
      const card = createToolCard(ev.name, ev.args || {});
      body.appendChild(card);
      state.pendingTools.push({ name: ev.name, args: ev.args || {}, card: card });
      scrollToBottom();
      return;
    }
    if (type === "tool_result") {
      let item = null;
      for (let i = state.pendingTools.length - 1; i >= 0; i--) {
        if (state.pendingTools[i].name === ev.name) { item = state.pendingTools.splice(i, 1)[0]; break; }
      }
      if (item) {
        setToolCardResult(item.card, ev.result, ev.name, item.args);
      } else {
        ensureLiveAssistant().appendChild(createToolCard(ev.name, {}, ev.result));
      }
      scrollToBottom();
      return;
    }
    if (type === "approval_needed") {
      finalizeStreaming();
      attachApprovalCard(ev);
      return;
    }
    if (type === "approval_resolved") {
      const card = state.approvals[ev.id];
      if (card) {
        setApprovalResolved(card, !!ev.allow);
        delete state.approvals[ev.id];
      }
      return;
    }
    if (type === "denied") {
      // the following tool_result carries the DENIED text and updates the card
      return;
    }
    if (type === "stopped") {
      const note = document.createElement("div");
      note.className = "run-note";
      note.textContent = "Stopped: " + (ev.reason || "unknown reason");
      ensureLiveAssistant().appendChild(note);
      scrollToBottom();
      return;
    }
    if (type === "error") {
      finalizeStreaming();
      const note = document.createElement("div");
      note.className = "run-note err";
      note.textContent = "Error: " + (ev.message || "unknown error");
      ensureLiveAssistant().appendChild(note);
      scrollToBottom();
      finishTurn(true);
      return;
    }
    if (type === "cancelled") {
      handleCancelled();
      return;
    }
    if (type === "done") {
      finalizeStreaming();
      finishTurn(true);
      return;
    }
  }

  /* ======================================================================
     Sessions
     ====================================================================== */
  function relativeTime(ts) {
    const s = Math.max(0, Math.floor(Date.now() / 1000 - (ts || 0)));
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " hr ago";
    const d = Math.floor(s / 86400);
    return d + " day" + (d > 1 ? "s" : "") + " ago";
  }

  async function loadSessions() {
    const data = await apiJSON("/api/sessions");
    state.sessions = data.sessions || [];
    renderSessions();
  }

  function renderSessions() {
    const list = $("sessionList");
    if (!list) return;
    list.innerHTML = "";
    state.sessions.forEach(function (s) {
      const li = document.createElement("li");
      li.dataset.id = s.id;
      if (s.id === state.activeId) li.classList.add("active");
      const running = !!s.running || (s.id === state.activeId && state.running);
      li.innerHTML = '<span class="s-dot ' + (running ? "ok" : "idle") + '"></span>' +
        '<div class="s-main"><div class="s-title"></div><div class="s-sub"></div></div>';
      li.querySelector(".s-title").textContent = s.title || "New session";
      li.querySelector(".s-sub").textContent = relativeTime(s.updated_at) + (running ? " · running" : " · idle");
      li.addEventListener("click", function () {
        if (s.id !== state.activeId) selectSession(s.id);
      });
      li.addEventListener("contextmenu", function (e) {
        openContextMenu(e, sessionContextItems(s));
      });
      list.appendChild(li);
    });
    if (state.activeId) {
      const active = state.sessions.find(function (s) { return s.id === state.activeId; });
      if (active) $("sessionTitle").textContent = active.title || "New session";
    }
  }

  function sessionContextItems(s) {
    const active = s.id === state.activeId;
    return [
      { label: "Open", hidden: active, action: function () { return selectSession(s.id); } },
      { label: "Rename…", action: function () { return renameSession(s); } },
      { label: "Copy title", action: function () { return copyText(s.title || "New session", "Title"); } },
      "-",
      { label: "Delete session…", danger: true, action: function () { return deleteSession(s); } },
    ];
  }

  async function renameSession(s) {
    const current = (state.sessions.find(function (x) { return x.id === s.id; }) || s).title || "";
    const next = await showDialog({
      title: "Rename session",
      message: "Give this conversation a new name.",
      input: current,
      confirmLabel: "Rename",
      maxLength: 120,
    });
    if (next == null) return;
    const title = String(next).trim().slice(0, 120);
    if (!title || title === current) return;
    try {
      await apiJSON("/api/sessions/" + s.id + "/rename", { method: "POST", body: { title: title } });
    } catch (e) {
      toast("Could not rename: " + (e.message || e), "err");
      return;
    }
    const item = state.sessions.find(function (x) { return x.id === s.id; });
    if (item) item.title = title;
    if (s.id === state.activeId) $("sessionTitle").textContent = title;
    renderSessions();
    toast("Session renamed");
  }

  async function deleteWithRetry(sid) {
    try {
      return await apiJSON("/api/sessions/" + sid, { method: "DELETE" });
    } catch (e) {
      if (!/running/i.test(e.message || "")) throw e;
      await apiJSON("/api/sessions/" + sid + "/cancel", { method: "POST", body: {} });
      for (let i = 0; i < 20; i++) {
        await new Promise(function (r) { setTimeout(r, 100); });
        try {
          return await apiJSON("/api/sessions/" + sid, { method: "DELETE" });
        } catch (e2) {
          if (!/running/i.test(e2.message || "")) throw e2;
        }
      }
      throw e;
    }
  }

  async function deleteSession(s) {
    const ok = await showDialog({
      title: "Delete session?",
      message: "“" + (s.title || "New session") + "” will be permanently deleted. This cannot be undone.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    const wasActive = s.id === state.activeId;
    if (wasActive && state.running) {
      try { await apiJSON("/api/sessions/" + s.id + "/cancel", { method: "POST", body: {} }); } catch (e) { /* ignore */ }
      abortStream();
      setRunningUI(false);
    }
    try {
      await deleteWithRetry(s.id);
    } catch (e) {
      toast("Could not delete: " + (e.message || e), "err");
      return;
    }
    if (wasActive) {
      state.activeId = null;
      abortStream();
      setRunningUI(false);
    }
    await loadSessions();
    if (wasActive) {
      if (state.sessions.length) {
        await selectSession(state.sessions[0].id);
      } else {
        const data = await apiJSON("/api/sessions", { method: "POST", body: {} });
        await loadSessions();
        await selectSession(data.session.id);
      }
    }
    toast("Session deleted");
  }

  async function createSession() {
    if (state.running) return;
    const data = await apiJSON("/api/sessions", { method: "POST", body: {} });
    await loadSessions();
    await selectSession(data.session.id);
    try { $("composerInput").focus(); } catch (e) { /* ignore */ }
  }

  async function selectSession(id) {
    if (state.activeId && state.activeId !== id && state.running) {
      try { await apiJSON("/api/sessions/" + state.activeId + "/cancel", { method: "POST", body: {} }); } catch (e) { /* ignore */ }
      abortStream();
      setRunningUI(false);
    }
    abortStream();
    state.activeId = id;
    state.turn = null;
    state.approvals = {};
    state.pendingTools = [];

    const data = await apiJSON("/api/sessions/" + id);
    const sess = data.session;
    $("sessionTitle").textContent = sess.title || "New session";
    $("sessionDot").className = "dot " + (sess.running ? "warn" : "ok");
    renderTranscript(sess.messages || []);
    renderSessions();

    if (sess.running) {
      state.running = true;
      setRunningUI(true);
      if (sess.pending_approval) {
        attachApprovalCard({ id: sess.pending_approval.id, name: sess.pending_approval.name, args: sess.pending_approval.args });
      }
      consumeStream(id, sess.event_count || 0);
    } else {
      setRunningUI(false);
    }
  }

  /* ======================================================================
     Composer: text + attachments + @ file mentions
     ====================================================================== */
  function renderAttachChips() {
    const host = $("attachChips");
    if (!host) return;
    host.innerHTML = "";
    state.attachments.forEach(function (a, idx) {
      const chip = document.createElement("div");
      chip.className = "attach-chip";
      const nameSpan = document.createElement("span");
      nameSpan.className = "name";
      nameSpan.textContent = a.name;
      nameSpan.title = a.path;
      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "rm";
      rm.title = "Remove";
      rm.textContent = "×";
      rm.addEventListener("click", function () {
        state.attachments.splice(idx, 1);
        renderAttachChips();
      });
      chip.addEventListener("contextmenu", function (e) {
        openContextMenu(e, [
          { label: "Copy file path", action: function () { return copyText(a.path, "Path"); } },
          { label: "Remove attachment", action: function () { state.attachments.splice(idx, 1); renderAttachChips(); } },
        ]);
      });
      chip.appendChild(nameSpan);
      chip.appendChild(rm);
      host.appendChild(chip);
    });
  }

  function composerError(msg) {
    const host = $("attachChips");
    if (!host) return;
    const err = document.createElement("div");
    err.className = "attach-chip";
    err.style.color = "var(--err)";
    err.textContent = msg;
    host.appendChild(err);
    setTimeout(function () { err.remove(); }, 4500);
  }

  function readFileBase64(file) {
    return new Promise(function (resolve, reject) {
      const fr = new FileReader();
      fr.onload = function () {
        const s = String(fr.result || "");
        const i = s.indexOf(",");
        resolve(i >= 0 ? s.slice(i + 1) : "");
      };
      fr.onerror = function () { reject(new Error("could not read " + file.name)); };
      fr.readAsDataURL(file);
    });
  }

  async function uploadAttachments(fileList) {
    const files = Array.from(fileList || []);
    for (const file of files) {
      if (file.size > 20 * 1024 * 1024) {
        composerError(file.name + " is too large (limit 20 MB)");
        continue;
      }
      try {
        const data = await readFileBase64(file);
        const res = await apiJSON("/api/upload", { method: "POST", body: { name: file.name, data: data } });
        state.attachments.push({ name: res.name, path: res.path, size: res.size });
        renderAttachChips();
      } catch (e) {
        composerError("Upload failed: " + (e.message || e));
      }
    }
  }

  const mention = { open: false, items: [], index: 0 };
  let mentionBlurTimer = null;

  function hideMention() {
    mention.open = false;
    mention.items = [];
    mention.index = 0;
    const popup = $("mentionPopup");
    if (popup) { popup.hidden = true; popup.innerHTML = ""; }
  }

  function mentionContext(input) {
    if (input.selectionStart !== input.selectionEnd) return null;
    const caret = input.selectionStart == null ? input.value.length : input.selectionStart;
    const before = input.value.slice(0, caret);
    const m = /(^|\s)@([^\s@]*)$/.exec(before);
    if (!m) return null;
    return { start: m.index + m[1].length, end: caret, query: m[2] || "" };
  }

  function renderMention() {
    const popup = $("mentionPopup");
    if (!popup || !mention.open) return;
    popup.hidden = false;
    popup.innerHTML = "";
    mention.items.forEach(function (path, i) {
      const row = document.createElement("div");
      row.className = "mention-item" + (i === mention.index ? " active" : "");
      row.textContent = path;
      row.title = path;
      row.addEventListener("mousedown", function (e) {
        e.preventDefault();
        applyMention(i);
      });
      popup.appendChild(row);
      if (i === mention.index) {
        try { row.scrollIntoView({ block: "nearest" }); } catch (e) { /* ignore */ }
      }
    });
  }

  function updateMention() {
    const input = $("composerInput");
    const popup = $("mentionPopup");
    if (!input || !popup) return;
    const ctx = mentionContext(input);
    if (!ctx) { hideMention(); return; }
    const q = ctx.query.toLowerCase();
    const files = state.tree.filter(function (n) {
      return n.type === "file" && n.path.indexOf(".monstar/") !== 0;
    });
    const scored = [];
    files.forEach(function (f) {
      const p = f.path.toLowerCase();
      const base = f.name.toLowerCase();
      let score = -1;
      if (!q) score = 10;
      else if (base === q) score = 0;
      else if (base.indexOf(q) === 0) score = 1;
      else if (p.indexOf(q) === 0) score = 2;
      else if (base.indexOf(q) !== -1) score = 3;
      else if (p.indexOf(q) !== -1) score = 4;
      if (score >= 0) scored.push({ path: f.path, score: score });
    });
    scored.sort(function (a, b) {
      return a.score - b.score || a.path.length - b.path.length ||
        (a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
    });
    mention.items = scored.slice(0, 12).map(function (s) { return s.path; });
    mention.index = 0;
    mention.open = true;
    if (!mention.items.length) {
      popup.hidden = false;
      popup.innerHTML = '<div class="mention-empty">No workspace files match "' + escapeHtml(ctx.query) + '"</div>';
      return;
    }
    renderMention();
  }

  function applyMention(i) {
    const input = $("composerInput");
    if (!input) return;
    const item = mention.items[i];
    if (item === undefined) { hideMention(); return; }
    const ctx = mentionContext(input);
    if (!ctx) { hideMention(); return; }
    const before = input.value.slice(0, ctx.start);
    const after = input.value.slice(ctx.end);
    const inserted = "@" + item + " ";
    input.value = before + inserted + after;
    const pos = before.length + inserted.length;
    try { input.setSelectionRange(pos, pos); } catch (e) { /* ignore */ }
    hideMention();
    input.focus();
    input.dispatchEvent(new Event("input"));
  }

  async function sendMessage() {
    if (state.running || !state.activeId) return;
    const input = $("composerInput");
    const raw = input.value.trim();
    const attachments = state.attachments.slice();
    if (!raw && !attachments.length) return;

    let text = raw || "See the attached file(s).";
    if (attachments.length) {
      text += "\n\nAttached files:\n" + attachments.map(function (a) { return "- " + a.path; }).join("\n");
    }

    input.value = "";
    input.style.height = "auto";
    hideMention();
    state.attachments = [];
    renderAttachChips();

    const userEl = appendUserElement(text);
    state.turn = { userEl: userEl, aiBody: null };
    state.approvals = {};
    state.pendingTools = [];
    setRunningUI(true);

    try {
      await apiJSON("/api/sessions/" + state.activeId + "/chat", { method: "POST", body: { text: text } });
      consumeStream(state.activeId, 0);
    } catch (e) {
      if (!input.value) input.value = raw;
      if (attachments.length) {
        state.attachments = attachments.concat(state.attachments);
        renderAttachChips();
      }
      const note = document.createElement("div");
      note.className = "run-note err";
      note.textContent = "Could not send: " + e.message;
      ensureLiveAssistant().appendChild(note);
      scrollToBottom();
      setRunningUI(false);
    }
  }

  async function cancelTurn() {
    if (!state.running || !state.activeId) return;
    try { await apiJSON("/api/sessions/" + state.activeId + "/cancel", { method: "POST", body: {} }); }
    catch (e) { /* ignore */ }
  }

  function initComposer() {
    const input = $("composerInput");
    const sendBtn = $("sendBtn");
    if (!input || !sendBtn) return;

    input.addEventListener("input", function () {
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
      updateMention();
    });
    input.addEventListener("blur", function () {
      clearTimeout(mentionBlurTimer);
      mentionBlurTimer = setTimeout(hideMention, 120);
    });
    input.addEventListener("focus", function () { clearTimeout(mentionBlurTimer); });
    input.addEventListener("click", function () { updateMention(); });
    input.addEventListener("keyup", function (e) {
      if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Home" || e.key === "End") updateMention();
    });

    input.addEventListener("keydown", function (e) {
      if (mention.open && mention.items.length) {
        if (e.key === "ArrowDown") {
          e.preventDefault();
          mention.index = (mention.index + 1) % mention.items.length;
          renderMention();
          return;
        }
        if (e.key === "ArrowUp") {
          e.preventDefault();
          mention.index = (mention.index - 1 + mention.items.length) % mention.items.length;
          renderMention();
          return;
        }
        if (e.key === "Enter" || e.key === "Tab") {
          e.preventDefault();
          applyMention(mention.index);
          return;
        }
        if (e.key === "Escape") {
          e.preventDefault();
          hideMention();
          return;
        }
      } else if (mention.open && e.key === "Escape") {
        e.preventDefault();
        hideMention();
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        if (!state.running) sendMessage();
      }
    });

    sendBtn.addEventListener("click", function () {
      if (state.running) cancelTurn();
      else sendMessage();
    });

    const attachBtn = $("attachBtn");
    const attachInput = $("attachInput");
    const attachMenu = $("attachMenu");
    function closeAttachMenu() {
      if (!attachMenu) return;
      attachMenu.hidden = true;
      if (attachBtn) attachBtn.setAttribute("aria-expanded", "false");
    }
    if (attachBtn && attachInput && attachMenu) {
      attachBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        hideMention();
        attachMenu.hidden = !attachMenu.hidden;
        attachBtn.setAttribute("aria-expanded", attachMenu.hidden ? "false" : "true");
      });
      attachMenu.addEventListener("click", function (e) {
        const opt = e.target.closest(".attach-option");
        if (!opt) return;
        const kind = opt.getAttribute("data-kind");
        attachInput.accept = kind === "image" ? "image/*" : "";
        attachInput.value = "";
        closeAttachMenu();
        attachInput.click();
      });
      attachInput.addEventListener("change", function () {
        if (attachInput.files && attachInput.files.length) uploadAttachments(attachInput.files);
      });
      document.addEventListener("click", function (e) {
        if (attachMenu.hidden) return;
        if (attachMenu.contains(e.target) || attachBtn.contains(e.target)) return;
        closeAttachMenu();
      });
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && !attachMenu.hidden) {
          closeAttachMenu();
          attachBtn.focus();
        }
      });
    }

    const mentionBtn = $("mentionBtn");
    if (mentionBtn) {
      mentionBtn.addEventListener("click", function () {
        const start = input.selectionStart == null ? input.value.length : input.selectionStart;
        const end = input.selectionEnd == null ? start : input.selectionEnd;
        const before = input.value.slice(0, start);
        const needsSpace = before.length > 0 && !/\s$/.test(before);
        const insert = (needsSpace ? " " : "") + "@";
        input.value = before + insert + input.value.slice(end);
        const pos = before.length + insert.length;
        input.focus();
        try { input.setSelectionRange(pos, pos); } catch (e) { /* ignore */ }
        input.dispatchEvent(new Event("input"));
        clearTimeout(mentionBlurTimer);
        updateMention();
      });
    }
    renderAttachChips();
  }

  /* ======================================================================
     Files + editor + diff
     ====================================================================== */
  function langFor(path) {
    if (path.endsWith(".py")) return python();
    if (path.endsWith(".js") || path.endsWith(".mjs")) return javascript();
    if (path.endsWith(".json")) return json();
    if (path.endsWith(".md")) return markdown();
    return [];
  }

  function initEditor() {
    const parent = $("editor");
    themeCompartment = new Compartment();
    langCompartment = new Compartment();
    cmView = new EditorView({
      parent: parent,
      doc: "# Monstar\n\nSelect a file on the left to view it.\n",
      extensions: [
        basicSetup,
        langCompartment.of([]),
        themeCompartment.of(root.getAttribute("data-theme") === "dark" ? oneDark : []),
        EditorView.theme({ "&": { height: "100%" }, ".cm-scroller": { overflow: "auto" } }),
      ],
    });
  }

  const collapsedDirs = new Set();
  let treeDefaultsApplied = false;

  function renderTree() {
    const host = $("fileTree");
    if (!host) return;
    host.innerHTML = "";
    if (!state.tree.length) {
      host.innerHTML = '<div class="muted" style="padding:8px 9px;font-size:12px">Workspace is empty</div>';
      return;
    }
    if (!treeDefaultsApplied) {
      treeDefaultsApplied = true;
      state.tree.forEach(function (n) {
        if (n.type === "dir" && n.depth >= 1) collapsedDirs.add(n.path);
      });
    }
    const stack = [];
    state.tree.forEach(function (node) {
      stack.length = node.depth;
      const hidden = stack.some(function (p) { return collapsedDirs.has(p); });
      if (node.type === "dir") stack[node.depth] = node.path;
      if (hidden) return;
      const isDir = node.type === "dir";
      const collapsed = isDir && collapsedDirs.has(node.path);
      const row = document.createElement("div");
      row.className = "ft-row" + (isDir ? " dir" : "") + (collapsed ? " collapsed" : "") + (state.currentFile === node.path ? " active" : "");
      if (node.depth) row.style.paddingLeft = (9 + node.depth * 14) + "px";
      row.innerHTML = '<span class="ic">' + (isDir ? (collapsed ? "▸" : "▾") : "•") + "</span>" + escapeHtml(node.name);
      if (isDir) {
        row.addEventListener("click", function () {
          if (collapsedDirs.has(node.path)) collapsedDirs.delete(node.path);
          else collapsedDirs.add(node.path);
          renderTree();
        });
      } else {
        row.addEventListener("click", function () { openFile(node.path); });
      }
      row.addEventListener("contextmenu", function (e) {
        const items = [];
        if (isDir) {
          const collapsedNow = collapsedDirs.has(node.path);
          items.push({
            label: collapsedNow ? "Expand folder" : "Collapse folder",
            action: function () {
              if (collapsedNow) collapsedDirs.delete(node.path);
              else collapsedDirs.add(node.path);
              renderTree();
            },
          });
          items.push("-");
        } else {
          const previewable = /\.(html?|md|markdown)$/i.test(node.name);
          items.push({ label: "Open", action: function () { return openFile(node.path); } });
          items.push({ label: "Preview", hidden: !previewable, action: function () { openInPreview(node.path); } });
          items.push({ label: "Mention in chat", action: function () { insertMentionIntoComposer(node.path); } });
          items.push("-");
        }
        items.push({ label: "Copy relative path", action: function () { return copyText(node.path, "Path"); } });
        items.push({ label: "Copy absolute path", action: function () { return copyText(workspaceAbsPath(node.path), "Path"); } });
        items.push({ label: "Reveal in Finder", action: function () { return apiJSON("/api/reveal", { method: "POST", body: { path: node.path } }); } });
        openContextMenu(e, items);
      });
      host.appendChild(row);
    });
  }

  async function refreshTree() {
    const data = await apiJSON("/api/tree");
    state.tree = data.entries || [];
    renderTree();
    populatePreviewFiles();
  }

  async function openFile(path) {
    try {
      const data = await apiJSON("/api/file?path=" + encodeURIComponent(path));
      state.currentFile = path;
      renderTree();
      if (cmView && langCompartment) {
        cmView.dispatch({
          changes: { from: 0, to: cmView.state.doc.length, insert: data.content },
          effects: langCompartment.reconfigure(langFor(path)),
        });
      }
    } catch (e) {
      if (cmView && langCompartment) {
        cmView.dispatch({
          changes: { from: 0, to: cmView.state.doc.length, insert: "Could not open " + path + "\n\n" + e.message + "\n" },
          effects: langCompartment.reconfigure([]),
        });
      }
    }
  }

  function renderDiffFiles(files) {
    const host = $("diffContainer");
    if (!host) return;
    host.innerHTML = "";
    if (!files || !files.length) {
      host.innerHTML =
        '<div class="empty-state">' +
          '<div class="big">No changes yet</div>' +
          '<div class="muted">Edits made by Monstar or by you will show up here as a live diff.</div>' +
        '</div>';
      return;
    }
    files.forEach(function (f) {
      const block = document.createElement("div");
      block.className = "diff-file-block";
      const head = document.createElement("div");
      head.className = "diff-head";
      head.innerHTML = '<span class="diff-file">' + escapeHtml(f.path) + '</span>' +
        '<span class="diff-stat"><span class="add">+' + (f.additions || 0) + '</span> <span class="del">−' + (f.deletions || 0) + '</span></span>';
      block.appendChild(head);
      const rows = document.createElement("div");
      (f.rows || []).forEach(function (r) {
        const el = document.createElement("div");
        el.className = "diff-row " + r.t;
        el.innerHTML = '<span class="diff-num">' + (r.n || "") + '</span><span class="diff-line">' +
          (r.t === "add" ? "+ " : r.t === "del" ? "- " : "  ") + escapeHtml(r.s) + '</span>';
        rows.appendChild(el);
      });
      block.appendChild(rows);
      host.appendChild(block);
    });
  }

  async function refreshDiff() {
    try {
      const data = await apiJSON("/api/diff");
      renderDiffFiles(data.files || []);
    } catch (e) { /* ignore */ }
  }

  /* ======================================================================
     Config + mode + model controls
     ====================================================================== */
  function setModeControls(mode) {
    const ms = $("modeSelect"), ms2 = $("modeSelect2"), pill = $("modePill");
    if (ms) ms.value = mode;
    if (ms2) ms2.value = mode;
    if (pill) pill.textContent = mode;
  }

  function applyConfig(data) {
    if (!data) return;
    state.config = data;
    const modelSelect = $("modelSelect");
    if (modelSelect) {
      modelSelect.innerHTML = "";
      const seen = new Set();
      [data.model].concat(data.models || []).forEach(function (m) {
        if (!m || seen.has(m)) return;
        seen.add(m);
        const o = document.createElement("option");
        o.value = m; o.textContent = m;
        modelSelect.appendChild(o);
      });
      modelSelect.value = data.model;
    }
    if (data.mode) setModeControls(data.mode);
    if (data.workspace_name) {
      const repo = $("repoLabel");
      if (repo) repo.innerHTML = '<span class="dot ok"></span>' + escapeHtml(data.workspace_name) + (data.git_branch ? ' · ' + escapeHtml(data.git_branch) : "");
    }
    if (data.workspace) {
      const sw = $("settingsWorkspace");
      if (sw) sw.textContent = data.workspace;
    }
  }

  async function loadConfig() {
    const data = await apiJSON("/api/config");
    applyConfig(data);
  }

  function initModeControls() {
    const ms = $("modeSelect"), ms2 = $("modeSelect2"), modelSel = $("modelSelect");

    async function changeMode(value) {
      setModeControls(value);
      try {
        const data = await apiJSON("/api/config", { method: "POST", body: { mode: value } });
        applyConfig(data);
      } catch (e) {
        if (state.config) setModeControls(state.config.mode);
      }
    }
    if (ms) ms.addEventListener("change", function () { changeMode(ms.value); });
    if (ms2) ms2.addEventListener("change", function () { changeMode(ms2.value); });
    if (modelSel) modelSel.addEventListener("change", async function () {
      const value = modelSel.value;
      try {
        const data = await apiJSON("/api/config", { method: "POST", body: { model: value } });
        applyConfig(data);
      } catch (e) {
        if (state.config) modelSel.value = state.config.model;
      }
    });
  }

  /* ======================================================================
     App-wide context menus (messages, tools, terminal, diffs, chips)
     ====================================================================== */
  function initContextMenuSystem() {
    document.addEventListener("contextmenu", closeContextMenu, true);
    document.addEventListener("click", function (e) {
      const menu = $("contextMenu");
      if (menu && !menu.hidden && !menu.contains(e.target)) closeContextMenu();
    });
    document.addEventListener("keydown", function (e) {
      const menu = $("contextMenu");
      if (!menu || menu.hidden) return;
      const btns = Array.from(menu.querySelectorAll(".ctx-item"));
      if (!btns.length) return;
      const idx = btns.indexOf(document.activeElement);
      if (e.key === "ArrowDown") { e.preventDefault(); btns[(idx + 1) % btns.length].focus(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); btns[(idx - 1 + btns.length) % btns.length].focus(); }
      else if (e.key === "Escape") { e.preventDefault(); closeContextMenu(); }
      else if (e.key === "Tab") { closeContextMenu(); }
    }, true);
    window.addEventListener("blur", closeContextMenu);
    window.addEventListener("resize", closeContextMenu);

    transcript.addEventListener("contextmenu", function (e) {
      if (e.target.closest("input, textarea, [contenteditable='true']")) return;
      const msg = e.target.closest(".msg");
      if (!msg) return;
      const pre = e.target.closest("pre");
      const tool = e.target.closest(".tool");
      const thinking = e.target.closest(".thinking");
      const isUser = msg.classList.contains("user");
      const items = [];

      if (thinking && !pre && !tool) {
        const tb = thinking.querySelector(".thinking-body");
        if (tb) items.push({ label: "Copy thinking", action: function () { return copyText(tb.innerText || tb.textContent, "Thinking"); } });
        items.push("-");
      }
      if (tool) {
        const name = tool._toolName || ((tool.querySelector(".tool-name") || {}).textContent || "tool");
        const args = tool._toolArgs || {};
        if (name === "run_shell" && args.command) {
          items.push({ label: "Copy command", action: function () { return copyText(String(args.command), "Command"); } });
        }
        if (name === "write_file" && args.content != null) {
          items.push({ label: "Copy file content", action: function () { return copyText(String(args.content), "File content"); } });
        }
        if (args.path) {
          items.push({ label: "Open file", action: function () { return openFileInFilesTab(String(args.path)); } });
          items.push({ label: "Copy path", action: function () { return copyText(String(args.path), "Path"); } });
        }
        const out = toolOutputText(tool);
        if (out) items.push({ label: "Copy output", action: function () { return copyText(out, "Output"); } });
        items.push("-");
      } else if (pre) {
        const codeEl = pre.querySelector("code") || pre;
        items.push({ label: "Copy code", action: function () { return copyText(pre.innerText || codeEl.textContent, "Code"); } });
        items.push("-");
      }

      if (!isUser) {
        const response = messagePlainText(msg, false);
        if (response) items.push({ label: "Copy response", action: function () { return copyText(response, "Response"); } });
        if (msg.querySelector(".md")) {
          const md = messageMarkdownText(msg);
          if (md) items.push({ label: "Copy as Markdown", action: function () { return copyText(md, "Markdown"); } });
        }
        if (msg.querySelector(".thinking")) {
          const withThinking = messagePlainText(msg, true);
          if (withThinking && withThinking !== response) {
            items.push({ label: "Copy response with thinking", action: function () { return copyText(withThinking, "Response"); } });
          }
        }
      } else {
        const text = messagePlainText(msg, true);
        if (text) items.push({ label: "Copy message", action: function () { return copyText(text, "Message"); } });
      }
      openContextMenu(e, items);
    });

    const termHost = $("terminal");
    if (termHost) {
      termHost.addEventListener("contextmenu", function (e) {
        const selection = term ? term.getSelection() : "";
        const items = [];
        if (selection) items.push({ label: "Copy selection", action: function () { return copyText(selection, "Selection"); } });
        items.push({ label: "Paste", action: async function () {
          let text = "";
          try {
            if (!navigator.clipboard || !navigator.clipboard.readText) throw new Error("Clipboard unavailable");
            text = await navigator.clipboard.readText();
          } catch (err) {
            toast("Use ⌘V in the terminal to paste", "err");
            if (term) term.focus();
            return;
          }
          if (!text) return;
          if (termExited || !termReady) await connectTerminal();
          await termPost("/api/terminal/input", { data: text });
          if (term) term.focus();
        } });
        items.push("-");
        items.push({ label: "Clear terminal", action: function () { if (term) { term.clear(); term.focus(); } } });
        openContextMenu(e, items);
      });
    }

    const diffHost = $("diffContainer");
    if (diffHost) {
      diffHost.addEventListener("contextmenu", function (e) {
        const block = e.target.closest(".diff-file-block");
        if (!block) return;
        const fileEl = block.querySelector(".diff-file");
        const path = fileEl ? fileEl.textContent : "";
        if (!path) return;
        openContextMenu(e, [
          { label: "Open file", action: function () { return openFileInFilesTab(path); } },
          { label: "Copy path", action: function () { return copyText(path, "Path"); } },
          "-",
          { label: "Copy diff", action: function () { return copyText(block.innerText || block.textContent, "Diff"); } },
        ]);
      });
    }
  }

  /* ======================================================================
     Boot
     ====================================================================== */
  function showOffline(err) {
    transcript.innerHTML = "";
    const div = document.createElement("div");
    div.className = "empty-state";
    div.innerHTML =
      '<div class="big">Cannot reach the Monstar server</div>' +
      '<div class="muted" style="margin-top:8px">Start it from the project folder with <code>python3 server.py</code>, then reload this page.</div>' +
      '<div class="muted" style="margin-top:8px;font-size:11px">' + escapeHtml(err && err.message ? err.message : "") + '</div>';
    transcript.appendChild(div);
    const btn = $("sendBtn");
    if (btn) btn.disabled = true;
  }

  async function startApp() {
    try {
      await loadConfig();
      await loadSessions();
      if (state.sessions.length) {
        await selectSession(state.sessions[0].id);
      } else {
        const data = await apiJSON("/api/sessions", { method: "POST", body: {} });
        await loadSessions();
        await selectSession(data.session.id);
      }
      await refreshTree();
      const files = state.tree.filter(function (n) { return n.type === "file" && n.path.indexOf("/vendor/") === -1; });
      const preferred =
        files.find(function (n) { return /^readme\.md$/i.test(n.name); }) ||
        files.find(function (n) { return n.path === "ui/app.js"; }) ||
        files.find(function (n) { return n.path === "ui/index.html"; }) ||
        files.find(function (n) { return n.path === "server.py"; }) ||
        files.find(function (n) { return n.path === "core.py"; }) ||
        files.find(function (n) { return /\.[a-z0-9]+$/i.test(n.name) && !/\.(lock|map|min\.js|min\.css)$/i.test(n.name); });
      if (preferred) await openFile(preferred.path);
      refreshDiff();
    } catch (e) {
      showOffline(e);
    }
  }

  function boot() {
    initLayout();
    initTheme();
    initThinking();
    initTerminal();
    initResizers();
    initTabs();
    initBrowser();
    initPreview();
    initEditor();
    initComposer();
    initModeControls();
    initContextMenuSystem();

    const sessionChip = document.querySelector(".session-chip");
    if (sessionChip) {
      sessionChip.title = "Right-click for rename / delete";
      sessionChip.addEventListener("contextmenu", function (e) {
        const s = state.sessions.find(function (x) { return x.id === state.activeId; });
        if (!s) return;
        openContextMenu(e, sessionContextItems(s));
      });
    }

    transcript.addEventListener("click", function (e) {
      const head = e.target.closest(".tool-head");
      if (!head) return;
      const card = head.closest(".tool");
      if (card) card.dataset.open = card.dataset.open === "false" ? "true" : "false";
    });

    document.addEventListener("monstar:tab", function (e) {
      if (e.detail === "changes") refreshDiff();
      if (e.detail === "files" && cmView) cmView.requestMeasure();
      if (e.detail === "files") refreshTree().catch(function () { /* ignore */ });
    });

    const newBtn = $("newSessionBtn");
    if (newBtn) newBtn.addEventListener("click", function () { createSession().catch(function (e) { console.warn(e); }); });

    window.addEventListener("resize", function () {
      if (cmView) cmView.requestMeasure();
      if (term && term._fitAddon) {
        try { term._fitAddon.fit(); } catch (e) { /* ignore */ }
      }
    });

    startApp();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
