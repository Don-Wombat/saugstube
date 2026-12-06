// homelab-watchdog: Diagramm-Tooltips (Fadenkreuz).
(function () {
  "use strict";
  function initChart(svg) {
    if (svg.dataset.ready) return;
    svg.dataset.ready = "1";
    const pts = JSON.parse(svg.dataset.points || "[]");
    if (!pts.length) return;
    const box = svg.parentElement;
    const tip = document.createElement("div");
    tip.className = "tip"; tip.hidden = true; box.appendChild(tip);
    const cross = svg.querySelector(".cross"), marker = svg.querySelector(".marker");
    const vb = svg.viewBox.baseVal;
    function move(clientX) {
      const r = svg.getBoundingClientRect();
      const x = (clientX - r.left) * vb.width / r.width;
      let best = pts[0];
      for (const p of pts) if (Math.abs(p[0] - x) < Math.abs(best[0] - x)) best = p;
      cross.setAttribute("x1", best[0]); cross.setAttribute("x2", best[0]); cross.style.display = "";
      marker.setAttribute("cx", best[0]); marker.setAttribute("cy", best[1]); marker.style.display = "";
      tip.innerHTML = best[2] + " · <b>" + best[3] + "</b>";
      tip.style.left = (best[0] * r.width / vb.width) + "px";
      tip.style.top = (best[1] * r.height / vb.height) + "px";
      tip.hidden = false;
    }
    function hide() { tip.hidden = true; cross.style.display = "none"; marker.style.display = "none"; }
    svg.addEventListener("pointermove", (e) => move(e.clientX));
    svg.addEventListener("pointerleave", hide);
    hide();
  }
  function initAll() { document.querySelectorAll("svg.chart[data-points]").forEach(initChart); }
  document.addEventListener("DOMContentLoaded", initAll);
  document.addEventListener("htmx:afterSettle", initAll);
})();

// Stackliste: Knopf "Aktualisieren" misst CPU/RAM/Netzwerk neu und tauscht nur die Zahlen
// (aufgeklappte Stacks und offene Logs bleiben stehen).
(function () {
  "use strict";
  let busy = false;
  async function refresh(btn) {
    if (busy) return;
    busy = true; btn.disabled = true;
    const card = btn.closest(".stacks-card");
    try {
      const r = await fetch("/stacks/live" + (btn.dataset.host ? "?host=" + encodeURIComponent(btn.dataset.host) : ""), { headers: { "HX-Request": "true" }, credentials: "same-origin" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      card.querySelectorAll("[data-k]").forEach((el) => {
        const v = data[el.dataset.k];
        if (v !== undefined && el.textContent !== v) el.textContent = v;
      });
      if (window.sortStacks) window.sortStacks(card);      // Reihenfolge nach den neuen Werten (bei CPU/RAM/Netzwerk-Sortierung)
          } catch (e) {
      btn.title = ((window.SAUG_T || {})["Aktualisierung fehlgeschlagen: {0}"] || "Aktualisierung fehlgeschlagen: {0}").replace("{0}", e.message);
    } finally { busy = false; btn.disabled = false; }
  }
  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest(".stacks-refresh");
    if (btn) refresh(btn);
  });
})();


// Stacklisten: Sortieren per Klick auf die Spaltenköpfe (auf-/absteigend umschaltbar, Standard: Stack-Name A-Z).
// Stack-Zeilen (Kopfzeile oben) und die Tabellen der Container in jedem Stack. Zahlen werden aus dem angezeigten Text gelesen
// (%, B/KB/MB/GB/TB), so bleibt die Sortierung auch nach "Aktualisieren" richtig; leere Werte stehen immer am Ende.
(function () {
  "use strict";
  const UNITS = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3, TB: 1024 ** 4, PB: 1024 ** 5 };
  function num(t) {
    const re = /(\d+(?:[.,]\d+)?)\s*(%|PB|TB|GB|MB|KB|B)(?![A-Za-z])/g;
    let m, sum = 0, found = false;
    while ((m = re.exec(t))) { found = true; sum += parseFloat(m[1].replace(",", ".")) * (UNITS[m[2]] || 1); }
    return found ? sum : null;
  }
  const coll = new Intl.Collator("de", { numeric: true, sensitivity: "base" });
  function compare(a, b, dir) {            // null (leer) immer zuletzt, unabhängig von der Richtung
    if (a === null && b === null) return 0;
    if (a === null) return 1;
    if (b === null) return -1;
    const r = typeof a === "number" && typeof b === "number" ? a - b : coll.compare(String(a), String(b));
    return dir * r;
  }
  function mark(buttons, active, dir) {
    buttons.forEach((b) => {
      const on = b === active;
      b.setAttribute("aria-sort", on ? (dir > 0 ? "ascending" : "descending") : "none");
      b.closest("th, span[role=columnheader]")?.setAttribute("aria-sort", on ? (dir > 0 ? "ascending" : "descending") : "none");
    });
  }
  function readDefault(key) {
    try { const v = JSON.parse(sessionStorage.getItem(key) || "null"); if (v && v.col) return v; } catch (_) { /* privat */ }
    return { col: "name", dir: 1 };
  }

  // --- Stack-Zeilen ---
  function stackKey(el, col) {
    if (col === "name") return el.dataset.name || "";
    if (col === "state") return Number(el.dataset.rank);
    const cell = el.querySelector(`summary [data-col="${col}"]`);
    const t = cell ? cell.textContent.replace(/\s+/g, " ").trim() : "";
    if (col === "dir") return t && t !== "–" ? t.toLowerCase() : null;
    return num(t);
  }
  function sortStacks(card) {
    const st = card._sort || (card._sort = readDefault("stacks-sort:" + card.id));
    const stacks = [...card.querySelectorAll(":scope > details.stack")];
    stacks.sort((x, y) => {
      if (x.dataset.pin !== y.dataset.pin) return Number(x.dataset.pin) - Number(y.dataset.pin);   // "(ohne Stack)" bleibt unten
      return compare(stackKey(x, st.col), stackKey(y, st.col), st.dir) || coll.compare(x.dataset.name, y.dataset.name);
    });
    stacks.forEach((d) => card.appendChild(d));
    const btns = [...card.querySelectorAll(".stack-head button.sort")];
    mark(btns, btns.find((b) => b.dataset.sort === st.col), st.dir);
  }
  window.sortStacks = sortStacks;

  // --- Container-Tabellen innerhalb eines Stacks ---
  function cellKey(td, th) {
    if (!td) return null;
    const t = td.textContent.replace(/\s+/g, " ").trim();
    if (!t || t === "–") return null;
    if (th.classList.contains("num")) return num(t);
    if (th.dataset.kind === "state") return t.split(" ")[0].toLowerCase();
    return t.toLowerCase();
  }
  function sortTable(table, idx, dir) {
    const body = table.tBodies[0];
    const groups = [];                                   // je Container: Zeile + zugehörige Log-Zeile bleiben zusammen
    [...body.rows].forEach((r) => { if (r.classList.contains("log-row") && groups.length) groups[groups.length - 1].push(r); else groups.push([r]); });
    const th = table.tHead.rows[0].cells[idx];
    groups.sort((x, y) => compare(cellKey(x[0].cells[idx], th), cellKey(y[0].cells[idx], th), dir) || coll.compare(x[0].cells[0].textContent, y[0].cells[0].textContent));
    groups.forEach((g) => g.forEach((r) => body.appendChild(r)));
  }
  function enhanceTable(table) {
    if (table.dataset.sortable || !table.tHead) return;
    table.dataset.sortable = "1";
    const ths = [...table.tHead.rows[0].cells];
    const btns = [];
    ths.forEach((th, i) => {
      const label = th.textContent.trim();
      if (!label) return;                                // Spalte ohne Titel (Aktionen) nicht sortierbar
      if (label === "Zustand") th.dataset.kind = "state";
      const b = document.createElement("button");
      b.type = "button"; b.className = "sort"; b.textContent = label; b.title = ((window.SAUG_T || {})["{0} sortieren"] || "{0} sortieren").replace("{0}", label);
      th.textContent = ""; th.appendChild(b); btns.push(b);
      b.addEventListener("click", () => {
        const dir = b.getAttribute("aria-sort") === "ascending" ? -1 : 1;
        sortTable(table, i, dir);
        mark(btns, b, dir);
      });
    });
  }

  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest(".stack-head button.sort");
    if (!b) return;
    const card = b.closest(".stacks-card");
    const st = card._sort || (card._sort = readDefault("stacks-sort:" + card.id));
    if (st.col === b.dataset.sort) st.dir = -st.dir; else { st.col = b.dataset.sort; st.dir = 1; }
    try { sessionStorage.setItem("stacks-sort:" + card.id, JSON.stringify(st)); } catch (_) { /* privat */ }
    sortStacks(card);
  });
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll(".stacks-card").forEach((card) => { sortStacks(card); card.querySelectorAll("table.ctable").forEach(enhanceTable); });
  });
})();

// Nach oben (Pfeil am Seitenende) und Scroll-Position nach Formularen mit data-keep-scroll (z.B. "vergessen"): Das Formular
// lädt die Seite per Redirect neu, die Position wird vorher gemerkt und nur für dieselbe Seite und kurz danach wiederhergestellt.
(function () {
  "use strict";
  const KEY = "keep-scroll";
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest("a.to-top");
    if (!a) return;
    e.preventDefault();
    window.scrollTo({ top: 0, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    a.blur();
  });
  document.addEventListener("submit", (e) => {
    if (!e.target.matches || !e.target.matches("form[data-keep-scroll]")) return;
    try { sessionStorage.setItem(KEY, JSON.stringify({ path: location.pathname, y: window.scrollY, t: Date.now() })); } catch (_) { /* privat */ }
  });
  function restore() {
    let s = null;
    try { s = JSON.parse(sessionStorage.getItem(KEY) || "null"); sessionStorage.removeItem(KEY); } catch (_) { /* privat */ }
    if (!s || s.path !== location.pathname || Date.now() - s.t > 15000) return;
    window.scrollTo(0, s.y);
  }
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";
  document.addEventListener("DOMContentLoaded", restore);
})();

// Seite "Updates": Checkbox blendet Watchtower-Updates aus (Kacheln und Liste, standardmaessig an, Wahl wird im Browser gemerkt), Knöpfe klappen alle Kacheln ein/aus.
(function () {
  "use strict";
  function init() {
  const root = document.getElementById("upd-root"), box = document.getElementById("hide-auto");
  if (!root || !box) return;
  try { box.checked = localStorage.getItem("upd-hide-auto") !== "0"; } catch (_) { /* privat */ }   // Standard: Watchtower-Updates ausgeblendet
  const apply = () => root.classList.toggle("hide-auto", box.checked);
  box.addEventListener("change", () => { apply(); try { localStorage.setItem("upd-hide-auto", box.checked ? "1" : "0"); } catch (_) { /* privat */ } });
  apply();
  root.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-fold]");
    if (b) root.querySelectorAll("details.upd").forEach((d) => { if (window.wdUserToggle) window.wdUserToggle(d); d.open = b.dataset.fold === "open"; });
  });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();

  // Listen/Tabellen mit data-scroll-rows="n": hoechstens n Zeilen hoch, darueber scrollbar (Hoehe wird gemessen, Zeilen duerfen umbrechen)
  // Verborgen (zugeklappt, anderer Reiter) misst alles 0: dann nichts setzen, beim Aufklappen/Umschalten wird neu gemessen.
  window.fitScrollRows = (el) => {
    const n = Number(el.dataset.scrollRows);
    const rows = el.querySelectorAll("tbody > tr, :scope > li");
    el.style.maxHeight = "";
    if (!n || rows.length <= n || !el.getClientRects().length) return;
    const r = rows[n - 1];
    const base = r.tagName === "TR" ? (r.closest("table").offsetTop + r.offsetTop) : r.offsetTop;
    el.style.maxHeight = base + r.offsetHeight + 1 + "px";
  };
  const fitAll = () => document.querySelectorAll("[data-scroll-rows]").forEach(window.fitScrollRows);
  window.addEventListener("load", fitAll);
  document.addEventListener("htmx:afterSettle", fitAll);
  window.addEventListener("resize", fitAll);

  // Sortierbare Tabellen (table[data-sortable]): Klick auf die Spaltenueberschrift sortiert auf-/absteigend, ein dritter Klick stellt die Reihenfolge vom Server wieder her
  const collator = new Intl.Collator("de", { numeric: true, sensitivity: "base" });
  const cellKey = (tr, i) => { const c = tr.cells[i]; return c ? (c.dataset.sort || c.textContent).trim().replace(/^–$/, "") : ""; };
  function initSortable(table) {
    const body = table.tBodies[0], heads = table.tHead ? [...table.tHead.rows[0].cells] : [];
    if (!body || table.dataset.sortReady) return;
    table.dataset.sortReady = "1";
    [...body.rows].forEach((tr, i) => { tr.dataset.orig = i; });
    heads.forEach((th, i) => {
      if (!th.textContent.trim() || th.querySelector(".sr-only")) return;
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "th-sort";
      btn.append(...th.childNodes);
      th.append(btn);
      btn.addEventListener("click", () => {
        const dir = th.getAttribute("aria-sort") === "ascending" ? "descending" : th.getAttribute("aria-sort") === "descending" ? "none" : "ascending";
        heads.forEach((h) => h.removeAttribute("aria-sort"));
        if (dir !== "none") th.setAttribute("aria-sort", dir);
        const rows = [...body.rows].filter((r) => r.cells.length > 1);
        rows.sort((a, b) => dir === "none" ? a.dataset.orig - b.dataset.orig
          : (dir === "ascending" ? 1 : -1) * collator.compare(cellKey(a, i), cellKey(b, i)) || a.dataset.orig - b.dataset.orig);
        body.append(...rows);
      });
    });
  }
  const initAllSortable = () => document.querySelectorAll("table[data-sortable]").forEach(initSortable);
  window.addEventListener("load", initAllSortable);
  document.addEventListener("htmx:afterSettle", initAllSortable);

  // Packen (Konvention "dichtes Layout"): so viele Spalten wie moeglich, solange unter den Karten wenig Leerflaeche bleibt
  // (Karten der Reihe nach auf k Spalten verteilen, kleinste maximale Spaltenhoehe H; Verschnitt = k*H - Summe; erlaubt: 18 % der Summe, mindestens 120 px).
  // Passt keine Spaltenzahl, gewinnt die mit dem kleinsten Verschnitt.
  function bestColumns(hs, maxK) {
    const total = hs.reduce((x, y) => x + y, 0), limit = Math.max(0.18 * total, 120);
    let fallback = { k: 1, waste: Infinity };
    for (let k = Math.min(maxK, hs.length); k >= 1; k--) {
      let lo = Math.max(...hs), hi = total;
      while (lo < hi) {
        const mid = Math.floor((lo + hi) / 2); let groups = 1, cur = 0;
        for (const h of hs) { if (cur + h > mid) { groups++; cur = h; } else cur += h; }
        if (groups <= k) hi = mid; else lo = mid + 1;
      }
      const waste = k * lo - total;
      if (waste <= limit) return k;
      if (waste < fallback.waste) fallback = { k, waste };
    }
    return fallback.k;
  }
  const packCols = () => document.querySelectorAll(".grid.pack").forEach((e) => {
    const cards = [...e.children];
    if (cards.length < 2) { e.style.columnCount = "1"; return; }
    const gap = 14, fit = Math.max(1, Math.floor((e.clientWidth + gap) / (340 + gap)));
    e.style.columnCount = String(Math.min(fit, cards.length));          // erst auf voller Breite messen
    const hs = cards.map((c) => c.offsetHeight + gap);
    e.style.columnCount = String(bestColumns(hs, fit));
  });
  document.addEventListener("DOMContentLoaded", packCols);
  document.addEventListener("htmx:afterSettle", packCols);
  window.addEventListener("load", packCols);
  window.addEventListener("resize", packCols);
  // Auf-/Zuklappen aendert Hoehen: Scrollhoehen und Spalten neu messen (toggle blubbert nicht: Capture; ein Durchlauf je Frame)
  let relayout = 0;
  document.addEventListener("toggle", (e) => {
    if (relayout || !(e.target instanceof HTMLDetailsElement)) return;
    relayout = requestAnimationFrame(() => { relayout = 0; fitAll(); packCols(); });
  }, true);

  // Live-Uhr (Uebersicht): ein Intervall fuer alle [data-clock], ueberlebt den HTMX-Austausch von <main>
  const clocks = {};
  const tick = () => {
    document.querySelectorAll("[data-clock]").forEach((el) => {
      const tz = el.dataset.tz || undefined;
      // Versatz Serverzeit (NTP) gegen Browseruhr einmal beim Rendern festhalten; nach dem HTMX-Austausch gibt es ein neues Element
      if (el._off === undefined) el._off = el.dataset.now ? Number(el.dataset.now) - Date.now() : 0;
      try {
        const f = clocks[tz] || (clocks[tz] = new Intl.DateTimeFormat("de-DE", { timeZone: tz, weekday: "long", day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" }));
        const p = Object.fromEntries(f.formatToParts(new Date(Date.now() + el._off)).map((x) => [x.type, x.value]));
        const set = (k, v) => { const n = el.querySelector(`[data-c="${k}"]`); if (n && n.textContent !== v) n.textContent = v; };
        set("day", p.weekday); set("hm", `${p.hour}:${p.minute}`); set("s", `:${p.second}`); set("date", `${p.day}.${p.month}.${p.year}`);
      } catch (e) { /* Zeitzone unbekannt: Anzeige bleibt leer */ }
    });
  };
  setInterval(tick, 1000);
  tick();
  document.addEventListener("htmx:afterSettle", tick);
})();

// ⓘ-Tooltips (reines CSS-Blase, Klasse .tip-i): Blase linksbuendig am Symbol, aber nie ueber den Bildrand (Breite per Canvas geschaetzt, --tip-x verschiebt).
// In Summary-Zeilen klappt der Klick nichts auf, in einem <label> schaltet er das Kaestchen nicht um.
(function () {
  "use strict";
  let ctx;
  const place = (e) => {
    const el = e.target.closest && e.target.closest(".tip-i");
    if (!el) return;
    const r = el.getBoundingClientRect(), vw = document.documentElement.clientWidth, pad = 8;
    ctx = ctx || document.createElement("canvas").getContext("2d");
    ctx.font = "400 13px " + (getComputedStyle(el).getPropertyValue("--sans").trim() || "sans-serif");
    // wie im CSS: max-width min(320px, 72vw) fuer den Inhalt (content-box), dazu Innenabstand 2 x 10 px und Rahmen
    const w = Math.min(320, 0.72 * window.innerWidth, ctx.measureText(el.dataset.tip || "").width) + 22;
    const x = Math.max(pad, Math.min(r.left - pad, vw - pad - w));
    el.style.setProperty("--tip-x", Math.round(x - r.left) + "px");
  };
  document.addEventListener("pointerover", place);
  document.addEventListener("focusin", place);
  document.addEventListener("click", (e) => {
    const el = e.target.closest && e.target.closest(".tip-i");
    if (!el) return;
    if (el.closest("summary, label")) e.preventDefault();
    el.focus({ preventScroll: true });
  });
})();

// Auf-/Zuklappzustand aller <details> wird im Browser gemerkt (localStorage, je Seite).
// Schluessel: data-dk, sonst id, sonst Titel der Summary (nur wenn eindeutig). Gespeichert wird nur, was die Person selbst geaendert hat;
// der Standard kommt vom Server. Menues (.blk-menu) und data-nopersist bleiben aussen vor.
(function () {
  "use strict";
  const STORE = "wd-details", MAX = 300;
  const read = () => { try { return JSON.parse(localStorage.getItem(STORE) || "{}") || {}; } catch (_) { return {}; } };
  const write = (o) => { try { localStorage.setItem(STORE, JSON.stringify(o)); } catch (_) { /* privat */ } };
  function keyOf(d, counts) {
    if (d.matches(".blk-menu, [data-nopersist]")) return null;
    let k = d.dataset.dk || d.id;
    if (!k) {
      const s = d.querySelector(":scope > summary");
      k = s ? s.textContent.replace(/\s+/g, " ").trim().slice(0, 48) : "";
      if (!k || counts[k] > 1) return null;
    }
    return location.pathname + "|" + k;
  }
  function counts(root) {
    const c = {};
    root.querySelectorAll("details").forEach((d) => {
      if (d.dataset.dk || d.id) return;
      const s = d.querySelector(":scope > summary");
      const k = s ? s.textContent.replace(/\s+/g, " ").trim().slice(0, 48) : "";
      c[k] = (c[k] || 0) + 1;
    });
    return c;
  }
  function apply(root) {
    const saved = read(), c = counts(document);
    (root || document).querySelectorAll("details").forEach((d) => {
      const k = keyOf(d, c);
      if (k && k in saved) d.open = !!saved[k];
    });
  }
  // toggle kommt asynchron und auch fuer <details open> aus dem Server-HTML: gemerkt wird daher nur, was kurz vorher die Person ausgeloest hat
  // (Klick auf die eigene Summary, auch per Tastatur, oder window.wdUserToggle, z. B. "Alle ausklappen").
  const intent = new WeakMap();
  window.wdUserToggle = (d) => intent.set(d, Date.now());
  document.addEventListener("click", (e) => {
    const s = e.target.closest && e.target.closest("summary");
    const d = s && s.parentElement;
    if (d && d.matches("details") && d.querySelector(":scope > summary") === s) window.wdUserToggle(d);
  }, true);
  // Sammeln und einmal schreiben ("Alle ausklappen" = viele toggle); zuletzt Geaendertes steht hinten, ueber MAX faellt das Aelteste raus
  const queued = new Set();
  let timer = 0;
  function flush() {
    timer = 0;
    const c = counts(document), saved = read();
    queued.forEach((d) => { const k = keyOf(d, c); if (k) { delete saved[k]; saved[k] = d.open ? 1 : 0; } });
    queued.clear();
    const keys = Object.keys(saved);
    keys.slice(0, Math.max(0, keys.length - MAX)).forEach((k) => delete saved[k]);
    write(saved);
  }
  // toggle blubbert nicht: im Capture-Zweig abfangen
  document.addEventListener("toggle", (e) => {
    const d = e.target, t = intent.get(d);
    if (!t || !(d instanceof HTMLDetailsElement)) return;
    intent.delete(d);
    if (Date.now() - t > 1000) return;
    queued.add(d);
    if (!timer) timer = setTimeout(flush, 0);
  }, true);
  document.addEventListener("DOMContentLoaded", () => apply());
  document.addEventListener("htmx:afterSettle", () => apply());
})();

// Umschalter (.seg): Reiter wechseln Ansichten ([data-pane] am Knopf, [data-pane-id] am Bereich); letzte Wahl je data-seg-key gemerkt (data-seg-transient: nicht merken, es startet immer mit dem ersten Reiter).
// Wird der Reiter erst sichtbar, loest ein resize die Spaltenverteilung (.grid.pack) und die Scrollhoehen neu aus.
(function () {
  "use strict";
  const get = (k) => { try { return localStorage.getItem("wd-seg:" + location.pathname + ":" + k); } catch (_) { return null; } };
  const put = (k, v) => { try { localStorage.setItem("wd-seg:" + location.pathname + ":" + k, v); } catch (_) { /* privat */ } };
  // nur Elemente, die zu genau diesem Umschalter gehoeren (Umschalter duerfen ineinander stehen)
  const own = (seg, sel) => [...seg.querySelectorAll(sel)].filter((e) => e.closest("[data-seg-key]") === seg);
  function show(seg, id, save) {
    const btns = own(seg, "[data-pane]");
    const panes = own(seg, "[data-pane-id]");
    if (!panes.some((p) => p.dataset.paneId === id)) return;
    btns.forEach((b) => { const on = b.dataset.pane === id; b.setAttribute("aria-selected", on ? "true" : "false"); b.tabIndex = on ? 0 : -1; });
    panes.forEach((p) => {
      const was = p.hidden;
      p.hidden = p.dataset.paneId !== id;
      if (was && !p.hidden) p.dispatchEvent(new Event("wdshown"));   // Bereiche, die verborgen nicht abfragen, holen sich frische Daten
    });
    if (save && seg.dataset.segKey && !("segTransient" in seg.dataset)) put(seg.dataset.segKey, id);
    window.dispatchEvent(new Event("resize"));
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-pane]");
    const seg = b && b.closest("[data-seg-key]");
    if (seg) show(seg, b.dataset.pane, true);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const b = e.target.closest && e.target.closest("[data-pane]");
    const seg = b && b.closest("[data-seg-key]");
    if (!seg) return;
    const all = own(seg, "[role=tablist] [data-pane]");
    const n = all[(all.indexOf(b) + (e.key === "ArrowRight" ? 1 : -1) + all.length) % all.length];
    if (n) { show(seg, n.dataset.pane, true); n.focus(); e.preventDefault(); }
  });
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-seg-key]").forEach((seg) => { if ("segTransient" in seg.dataset) return; const id = get(seg.dataset.segKey); if (id) show(seg, id, false); });
  });
})();
