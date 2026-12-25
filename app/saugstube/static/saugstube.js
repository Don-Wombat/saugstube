// Saugstube: Ergaenzungen zu app.js (aus homelab-watchdog, unveraendert uebernommen).
// Rueckmeldung fuer jeden Knopf: waehrend einer HTMX-Anfrage ist der ausloesende Knopf gesperrt
// und zeigt einen Spinner; schlaegt die Anfrage fehl, bleibt der Knopf kurz rot markiert und nennt den Fehler im Tooltip.
// Die eigentliche Rueckmeldung (Hinweis, hervorgehobene Zeile) liefert der Server mit der Antwort.
// Texte in der Sprache der Seite (window.SAUG_T aus base.html, Deutsch ist der Quelltext); gilt fuer alle Bloecke dieser Datei
const T = (text, ...args) => ((window.SAUG_T || {})[text] || text).replace(/\{(\d+)\}/g, (m, i) => (args[i] !== undefined ? args[i] : m));
(function () {
  "use strict";
  // Knoepfe mit laufender Anfrage. Das automatische Nachladen (unten) laesst Bereiche, in denen einer davon steht, in Ruhe und
  // holt es nach Ende der Anfrage nach: sonst nahm der Morph Spinner und optimistischen Zustand weg, der Knopf wirkte wieder
  // frei und ein zweiter Klick schickte die Aktion doppelt (Review 2026-12-24).
  const busy = new Set();
  const idle = (b) => { if (busy.delete(b)) document.dispatchEvent(new CustomEvent("saug:idle")); };
  window.saugBusyIn = (el) => { for (const b of busy) { if (!b.isConnected) busy.delete(b); else if (el.contains(b)) return true; } return false; };
  function button(e) {
    const el = e.detail.elt;
    if (!el || !el.matches) return null;
    if (el.matches("form")) {
      const ev = e.detail.requestConfig && e.detail.requestConfig.triggeringEvent;
      if (ev && ev.type !== "submit") return null;   // Filter-Formulare (change/keyup): kein Knopf beteiligt
      return (ev && ev.submitter) || el.querySelector("button[type=submit], button:not([type])");
    }
    return el.matches("button, .btn") ? el : null;
  }
  document.addEventListener("htmx:beforeRequest", (e) => {
    const b = button(e);
    if (!b) return;
    b.classList.remove("failed");
    b.classList.add("busy");
    b.setAttribute("aria-busy", "true");
    e.detail.elt._saugBtn = b;
    busy.add(b);
  });
  // Sperre bei JEDEM Ende der Anfrage loesen (auch Abbruch, Zeitueberschreitung, Netzfehler), spaetestens nach 30 s:
  // eine haengende Sperre machte Knoepfe dauerhaft taub
  function release(e) {
    const b = e.detail && e.detail.elt && e.detail.elt._saugBtn;
    if (!b) return;
    e.detail.elt._saugBtn = null;
    clearTimeout(b._saugTimer);
    b.classList.remove("busy");
    b.removeAttribute("aria-busy");
    setTimeout(() => idle(b));   // nach dem Einsetzen der Antwort (afterRequest kommt vor dem Swap)
    // Netzfehler/Abbruch/Zeitueberschreitung: htmx 2 sendet erst afterRequest mit detail.error (ohne successful/failed)
    if (e.type !== "htmx:afterRequest" || e.detail.error || e.detail.failed || e.detail.successful === false) {
      const xhr = e.detail.xhr;
      if (b.isConnected) {
        b.classList.add("failed");
        b.title = xhr && xhr.status ? T("Fehlgeschlagen (HTTP {0})", xhr.status) : T("Fehlgeschlagen (keine Verbindung)");
        setTimeout(() => b.classList.remove("failed"), 4000);
      }
    }
  }
  for (const ev of ["htmx:afterRequest", "htmx:sendAbort", "htmx:sendError", "htmx:timeout", "htmx:responseError"]) document.addEventListener(ev, release);
  document.addEventListener("htmx:beforeSend", (e) => {
    const b = e.detail.elt && e.detail.elt._saugBtn;
    if (b) { clearTimeout(b._saugTimer); b._saugTimer = setTimeout(() => { b.classList.remove("busy"); b.removeAttribute("aria-busy"); idle(b); }, 30000); }
  });
  // Doppelklick waehrend der Anfrage ignorieren
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest(".btn.busy");
    if (b) { e.preventDefault(); e.stopPropagation(); }
  }, true);
})();

// Nur eine Hoerprobe gleichzeitig: startet eine, halten alle anderen an.
document.addEventListener("play", (e) => {
  if (!(e.target instanceof HTMLMediaElement)) return;
  document.querySelectorAll("audio, video").forEach((m) => { if (m !== e.target && !m.paused) m.pause(); });
}, true);   // capture: "play" blubbert nicht

// Ruhige Seite: nichts darf sich unter dem Mauszeiger verschieben oder beim Scrollen zurueckspringen.
//  1. Nachladen nur, wenn der Nutzer gerade nicht scrollt, klickt, tippt oder touchiert (1,5 s) und keine Taste gedrueckt ist;
//     sonst wird es nachgeholt, nicht verworfen. Nach einer Aktion bleibt deren Rueckmeldung mindestens 2,5 s stehen.
//  2. Antwort gleich dem letzten Stand dieses Bereichs: gar nicht austauschen.
//  3. Sonst: das Element unter dem Mauszeiger bleibt an derselben Bildschirmstelle (Ausgleich per Scrollen; fehlt dafuer
//     oben oder unten Platz, haelt ein unsichtbarer Abstandhalter die Lage, bis der Nutzer selbst scrollt oder der Zeiger
//     die Seite verlaesst). Ohne Zeiger: die oberste sichtbare Kachel mit data-anchor. Browser-Ausgleich aus (saugstube.css).
//  4. Automatisches Nachladen, das das Element unter dem Zeiger trotzdem bewegen wuerde (seitlich, innerhalb der Kachel,
//     Element verschwindet): die Kachel darunter wird im selben Schritt auf den alten Stand zurueckgesetzt (der Browser
//     zeichnet dazwischen nicht) und nachgeholt, sobald der Zeiger sie verlaesst. Dasselbe fuer weiterzaehlende Zeiten.
//  Audit 2026-11-12: .audit/refresh-audit.js (Playwright) misst das je Seite fuer viele Zeigerpositionen.
window.Saug = (function () {
  "use strict";
  const HEADER = 64, QUIET_MS = 1500, POINTER_FRESH_MS = 5000, ACTION_HOLD_MS = 2500, PRESS_MAX_MS = 3000;
  let anchor = null, pointer = null, lastInput = 0, ownScroll = false, lastAction = 0, pressedAt = 0;
  const last = new Map();   // Ziel-ID -> zuletzt eingesetzte Antwort
  const mark = () => { lastInput = Date.now(); };
  // Geht das Loslassen verloren (Kontextmenue, Loslassen ausserhalb des Fensters), gilt der Druck nach 3 s als beendet
  const isPressed = () => pressedAt && Date.now() - pressedAt < PRESS_MAX_MS;
  const unpress = () => { pressedAt = 0; };
  const waitMs = () => Math.max(0, lastInput + QUIET_MS - Date.now(), lastAction + ACTION_HOLD_MS - Date.now(),
                                isPressed() ? pressedAt + PRESS_MAX_MS - Date.now() : 0);
  for (const ev of ["pointerup", "pointercancel", "contextmenu", "dragend"]) document.addEventListener(ev, unpress, { passive: true });
  window.addEventListener("blur", unpress);
  document.addEventListener("mouseleave", unpress);
  let moveQueued = false;
  document.addEventListener("pointermove", (e) => {
    pointer = { x: e.clientX, y: e.clientY, t: Date.now(), type: e.pointerType };
    if (!moveQueued) { moveQueued = true; requestAnimationFrame(() => { moveQueued = false; pointerMoved(); }); }
  }, { passive: true });
  document.addEventListener("pointerdown", (e) => { pointer = { x: e.clientX, y: e.clientY, t: Date.now(), type: e.pointerType }; pressedAt = Date.now(); mark(); }, { passive: true });
  // Zeiger verlaesst das Fenster: nichts liegt mehr darunter (Abstandhalter weg, Zurueckgehaltenes nachholen)
  document.documentElement.addEventListener("mouseleave", () => { if (pointer) pointer.out = true; pointerMoved(); });
  for (const ev of ["wheel", "touchstart", "touchmove", "keydown"]) document.addEventListener(ev, mark, { passive: true });
  window.addEventListener("scroll", () => { if (ownScroll) { ownScroll = false; return; } mark(); userScrolled(); }, { passive: true });

  // --- Nachladen nach Themen (data-topic="jobs downloads"): Ereignisse vom Server (/events), sonst Takt ----------------
  const pending = new Set();
  let flushTimer = null;
  function schedule(topic) {
    pending.add(topic);
    if (!flushTimer) flushTimer = setTimeout(flush, 30);
  }
  function flush() {
    flushTimer = null;
    const w = waitMs();
    if (w > 0) { flushTimer = setTimeout(flush, w + 50); return; }
    const topics = [...pending];
    pending.clear();
    const els = [...document.querySelectorAll("[data-topic]")].filter((el) =>
      el.getAttribute("data-topic").split(/\s+/).some((t) => topics.includes(t)));
    for (const el of els) {
      if (els.some((o) => o !== el && o.contains(el))) continue;   // der umgebende Bereich bringt diesen mit
      if (paused(el)) continue;                                      // Live-Haekchen aus (z. B. Logs)
      if (busyIn(el)) { afterBusy(el); continue; }                   // Klick-Anfrage darin laeuft: danach nachholen
      htmx.trigger(el, "saug:refresh");
    }
  }
  // Bereiche mit laufender Klick-Anfrage (window.saugBusyIn, oben): ihre Themen nach dem Ende der Anfrage neu einplanen
  const busyIn = (el) => !!window.saugBusyIn && window.saugBusyIn(el);
  const waitingTopics = new Set();
  const afterBusy = (el) => el.getAttribute("data-topic").split(/\s+/).forEach((x) => waitingTopics.add(x));
  document.addEventListener("saug:idle", () => {
    const topics = [...waitingTopics];
    waitingTopics.clear();
    topics.forEach(schedule);   // schedule/flush beachten weiter die Ruhezeit nach der Bedienung und pruefen erneut
  });
  // Live-Haekchen (data-live-for="<id>"): aus = der Bereich laedt sich nicht selbst nach; Wahl im Browser gemerkt
  const liveKey = (id) => "saug-live-" + location.pathname + "-" + id;
  function paused(el) {
    const box = el.id && document.querySelector('input[data-live-for="' + el.id + '"]');
    return !!box && !box.checked;
  }
  document.addEventListener("change", (e) => {
    const box = e.target.closest && e.target.closest("input[data-live-for]");
    if (!box) return;
    try { localStorage.setItem(liveKey(box.getAttribute("data-live-for")), box.checked ? "1" : "0"); } catch (_) { /* privat */ }
    const el = document.getElementById(box.getAttribute("data-live-for"));
    if (box.checked && el) { last.delete(el.id); htmx.trigger(el, "saug:refresh"); }
  });
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("input[data-live-for]").forEach((box) => {
      try { const v = localStorage.getItem(liveKey(box.getAttribute("data-live-for"))); if (v !== null) box.checked = v === "1"; } catch (_) { /* privat */ }
    });
  });
  const pageTopics = () => [...new Set([...document.querySelectorAll("[data-topic]")]
    .flatMap((el) => el.getAttribute("data-topic").split(/\s+/)).filter(Boolean))].sort();

  let es = null, esTopics = "", downSince = 0, pollTimer = null, reconnectTimer = null;
  const live = () => document.getElementById("live");
  function setLive(on) {
    const l = live();
    if (!l) return;
    l.classList.toggle("on", on);
    l.title = on ? T("Live: Änderungen kommen sofort") : T("Keine Live-Verbindung: lädt alle 5 s nach");
    const t = l.querySelector(".nav-text");
    if (t) t.textContent = on ? T("live") : T("takt");
  }
  function startPolling() {
    if (pollTimer) return;
    setLive(false);
    pollTimer = setInterval(() => pageTopics().forEach(schedule), 5000);
  }
  function stopPolling() { clearInterval(pollTimer); pollTimer = null; }
  function connect() {
    const topics = pageTopics().join(",");
    if (es && topics === esTopics) return;
    if (es) { es.close(); es = null; }
    esTopics = topics;
    const l = live();
    if (l) l.hidden = !topics;   // Seite ohne selbst nachladende Bereiche: keine Live-Anzeige
    if (!topics || document.hidden) { stopPolling(); return; }
    if (!window.EventSource) { startPolling(); return; }
    es = new EventSource("/events?t=" + encodeURIComponent(topics));
    if (!downSince) downSince = Date.now();   // beim Neuverbinden nach Ausfall nicht zuruecksetzen, sonst nie Takt-Nachladen
    es.addEventListener("open", () => {
      const wasDown = pollTimer || downSince && Date.now() - downSince > 4000;
      downSince = 0;
      stopPolling();
      setLive(true);
      if (wasDown) pageTopics().forEach(schedule);   // was waehrend der Pause geschah, einmal nachholen
    });
    es.addEventListener("refresh", (e) => schedule(e.data));
    es.addEventListener("error", () => {
      // EventSource verbindet selbst neu (retry 3 s); bleibt sie laenger weg, im Takt nachladen
      if (!downSince) downSince = Date.now();
      setTimeout(() => { if (downSince && Date.now() - downSince >= 8000) startPolling(); }, 8100);
      if (es && es.readyState === EventSource.CLOSED) { es = null; esTopics = ""; clearTimeout(reconnectTimer); reconnectTimer = setTimeout(connect, 5000); }
    });
  }
  function reconnectSoon() { clearTimeout(reconnectTimer); reconnectTimer = setTimeout(connect, 300); }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { if (es) { es.close(); es = null; esTopics = ""; } stopPolling(); }
    else { connect(); pageTopics().forEach(schedule); }
  });
  document.addEventListener("DOMContentLoaded", connect);
  window.addEventListener("pagehide", () => { if (es) es.close(); });

  // --- Fixpunkt und Austausch ----------------------------------------------------------------------------------------
  // Fixpunkt: das Element unter dem Zeiger selbst, dahinter seine Vorfahren mit id (Ersatz, wenn es beim Austausch ersetzt
  // wird). Touch: nur kurz nach der Beruehrung (der Finger ist danach weg).
  function pointerHit() {
    if (!pointer || pointer.out || pointer.y <= HEADER) return null;
    if (pointer.type === "touch" && Date.now() - pointer.t > POINTER_FRESH_MS) return null;
    const hit = document.elementFromPoint(pointer.x, pointer.y);
    return hit && hit !== document.documentElement && hit !== document.body ? hit : null;
  }
  function takeAnchor() {
    const hit = pointerHit(), chain = [];
    if (hit) {
      for (let e = hit; e && e !== document.body; e = e.parentElement) if (e === hit || e.id) chain.push(e);
    } else {
      for (const c of document.querySelectorAll("[data-anchor][id]")) {
        const r = c.getBoundingClientRect();
        if (r.bottom > HEADER && r.height > 0) { chain.push(c); break; }
      }
    }
    if (!chain.length) return null;
    return { hit, chain: chain.map((e) => { const r = e.getBoundingClientRect(); return { el: e, id: e.id, top: r.top, left: r.left }; }) };
  }
  function anchorNow(a) {
    for (const c of a.chain) {
      const el = c.el.isConnected ? c.el : (c.id && document.getElementById(c.id));
      if (el && el.getClientRects().length) return { el, c };
    }
    return null;
  }

  // Platzreserve: oben ein Abstandhalter am Anfang von <main>, unten eine Mindesthoehe von <main>
  const mainEl = () => document.querySelector("main");
  const slack = () => { const sp = document.getElementById("saug-slack"); return sp ? sp.offsetHeight : 0; };
  function setSlack(px) {
    let sp = document.getElementById("saug-slack");
    if (!(px > 0.5)) { if (sp) sp.remove(); return; }
    if (!sp) {
      const m = mainEl();
      if (!m) return;
      sp = document.createElement("div");
      sp.id = "saug-slack";
      sp.setAttribute("aria-hidden", "true");
      m.prepend(sp);
    }
    sp.style.height = px + "px";
  }
  function scrollTo(y) {
    const before = window.scrollY;
    window.scrollTo(0, y);
    if (window.scrollY !== before) ownScroll = true;
  }
  // el wieder auf die Bildschirmhoehe top bringen: Scrollen, sonst Platzreserve. Nachmessen statt rechnen: ein Abstandhalter
  // am Anfang von <main> hebt das Zusammenfallen der Raender auf und wirkt nicht linear (Audit: +8,6 px beim ersten Pixel).
  function holdAt(el, top) {
    for (let i = 0; i < 6; i++) {
      const r = el.getBoundingClientRect().top - top;   // > 0: liegt zu tief, Inhalt muss hoch
      if (Math.abs(r) < 1) return;
      const s = slack();
      if (r > 0) {
        if (s > 0) {   // erst Reserve abbauen; nie ganz auf 0, solange sie gebraucht wird (sonst springt der Rand zurueck)
          if (s - r >= 1) { setSlack(s - r); continue; }
          if (s > 1.5) { setSlack(1); continue; }
        }
        const max = document.documentElement.scrollHeight - innerHeight;
        if (window.scrollY + r > max) { const m = mainEl(); if (m) m.style.minHeight = (m.offsetHeight + window.scrollY + r - max + 1) + "px"; }
        scrollTo(window.scrollY + r);
      } else if (window.scrollY > 0) {
        scrollTo(Math.max(0, window.scrollY + r));
      } else {
        setSlack(s - r);
      }
    }
  }
  // Platzreserve wegnehmen, ohne dass sich etwas sichtbar bewegt (soweit nach oben gescrollt werden kann)
  function dropSlack() {
    const sp = document.getElementById("saug-slack");
    if (!sp) return;
    const ref = sp.nextElementSibling, t0 = ref && ref.getBoundingClientRect().top;
    sp.remove();
    if (ref) { const d = ref.getBoundingClientRect().top - t0; if (d < 0 && window.scrollY > 0) scrollTo(Math.max(0, window.scrollY + d)); }
  }
  function holdBottom() {   // vor einem Austausch: die Seite darf nicht kuerzer werden (sonst zieht der Browser die Scrollposition nach)
    const m = mainEl();
    if (m) m.style.minHeight = m.offsetHeight + "px";
  }
  function releaseBottom() {   // Mindesthoehe nur behalten, soweit die Scrollposition sie braucht
    const m = mainEl();
    if (!m || !m.style.minHeight) return;
    const y = window.scrollY;
    m.style.minHeight = "";
    const need = y + innerHeight - document.documentElement.scrollHeight;
    if (need > 0) m.style.minHeight = (m.offsetHeight + need) + "px";
    if (window.scrollY !== y) scrollTo(y);
  }
  function userScrolled() {
    if (slack()) dropSlack();
    releaseBottom();
  }
  // Fixpunkt halten. true = genau das Element unter dem Zeiger liegt noch an derselben Stelle.
  function keep(a) {
    if (!a) return true;
    const now = anchorNow(a);
    if (!now) return false;
    holdAt(now.el, now.c.top);
    releaseBottom();
    if (!a.hit) return true;
    const r = now.el.getBoundingClientRect();
    const at = pointerHit(), c0 = a.chain[0];
    // an derselben Stelle und noch unter dem Zeiger (schrumpft es, rueckt sonst das Naechste darunter)
    const still = now.c === c0 && Math.abs(r.top - now.c.top) < 1.5 && Math.abs(r.left - now.c.left) < 1.5;
    if (still) return !!at && (at === now.el || now.el.contains(at));
    // ersetzt, aber gleich aussehend an derselben Stelle (z. B. neu gezeichnetes Symbol)
    if (!at || at.tagName !== c0.el.tagName) return false;
    const r2 = at.getBoundingClientRect();
    return Math.abs(r2.top - c0.top) < 1.5 && Math.abs(r2.left - c0.left) < 1.5 && at.textContent === c0.el.textContent;
  }
  // Zurueckgehaltene Bereiche: nachladen, sobald der Zeiger die zurueckgesetzte Kachel verlassen hat
  const deferred = new Map();   // Bereichs-id -> Element, ueber dem der Zeiger beim Zuruecksetzen stand (Kachel oder Zeile)
  function pointerMoved() {
    if (pointer && (pointer.out || pointer.y <= HEADER) && slack()) dropSlack();   // Zeiger nicht ueber dem Inhalt
    if (!deferred.size) return;
    const hit = pointerHit();
    for (const [rid, watch] of [...deferred]) {
      const region = document.getElementById(rid);
      if (watch.isConnected && hit && watch.contains(hit)) continue;
      deferred.delete(rid);
      if (region && region.hasAttribute("data-topic")) region.getAttribute("data-topic").split(/\s+/).forEach(schedule);
    }
  }

  document.addEventListener("htmx:beforeSwap", (e) => {
    anchor = null;
    const target = e.detail.target, html = e.detail.serverResponse;
    const verb = (e.detail.requestConfig && e.detail.requestConfig.verb) || "get";
    if (verb !== "get") lastAction = Date.now();
    if (verb === "get" && isPressed() && target && target.hasAttribute && target.hasAttribute("data-topic")) {
      e.detail.shouldSwap = false;   // nicht verwerfen: nach dem Loslassen nachholen
      target.getAttribute("data-topic").split(/\s+/).forEach(schedule);
      return;
    }
    // Nachladen kam an, waehrend ein Knopf darin noch auf seine Antwort wartet (Anfrage lief schon vor dem Klick los)
    const trig = e.detail.requestConfig && e.detail.requestConfig.triggeringEvent;
    if (verb === "get" && trig && trig.type === "saug:refresh" && target && target.hasAttribute && target.hasAttribute("data-topic") && busyIn(target)) {
      e.detail.shouldSwap = false;
      afterBusy(target);
      return;
    }
    if (verb === "get" && target && target.id && typeof html === "string") {
      if (last.get(target.id) === html) { e.detail.shouldSwap = false; return; }
      last.set(target.id, html);
    } else if (target && target.id) last.delete(target.id);
    if (!e.detail.shouldSwap) return;
    anchor = takeAnchor();
    holdBottom();
  });
  document.addEventListener("htmx:afterSwap", () => { pinAll(); keep(anchor); });
  document.addEventListener("htmx:afterSettle", (e) => { pinAll(); keep(anchor); anchor = null; releaseBottom(); ticks(e.target); reconnectSoon(); });

  // --- Zeitangaben zaehlt der Browser selbst weiter (<time data-ts>), sie loesen kein Nachladen aus ------------------
  function agoText(iso, since) {
    let s = Math.round((Date.now() - Date.parse(iso)) / 1000);
    const future = s < 0;
    s = Math.abs(s);
    const t = s < 60 ? s + " s" : s < 3600 ? Math.floor(s / 60) + " min" : s < 86400 ? Math.floor(s / 3600) + " h" : Math.floor(s / 86400) + " d";
    return since ? t : T(future ? "in {0}" : "vor {0}", t);
  }
  // Andere Breite einer Zeitangabe ("vor 59 s" -> "vor 1 min") schiebt den Rest der Zeile: unter dem Zeiger nicht
  function ticks(root) {
    const hit = pointerHit(), r0 = hit && hit.getBoundingClientRect();
    const changed = [];
    (root && root.querySelectorAll ? root : document).querySelectorAll("time[data-ts]").forEach((t) => {
      const txt = agoText(t.getAttribute("data-ts"), t.hasAttribute("data-since"));
      if (t.textContent !== txt) { changed.push([t, t.textContent]); t.textContent = txt; }
    });
    if (!hit || !changed.length || !hit.isConnected) return;
    const moved = () => { const r = hit.getBoundingClientRect(); return Math.abs(r.top - r0.top) >= 1 || Math.abs(r.left - r0.left) >= 1; };
    if (!moved()) return;
    const box = hit.closest("[id]");
    for (const [t, old] of changed) if (box && box.contains(t)) t.textContent = old;
    if (moved()) for (const [t, old] of changed) t.textContent = old;
  }
  setInterval(() => ticks(document), 5000);

  // --- Neue Eintraege erst auf Klick (data-hold an der Liste), Entfernte ausgegraut stehen lassen ---------------------
  function holdOf(el) { return el && el.closest ? el.closest("[data-hold][id]") : null; }
  function hintFor(list) { return list && document.querySelector('.newhint[data-hint-for="' + list.id + '"]'); }
  function updateHint(list) {
    const h = hintFor(list);
    if (!h) return;
    const n = (list._saugHeld || new Set()).size, gone = list.querySelectorAll(":scope > .gone").length;
    const [one, many] = (list.getAttribute("data-hold") || T("Eintrag|Einträge")).split("|");
    h.innerHTML = "";
    if (n) {
      const b = document.createElement("button");
      b.className = "btn small";
      b.type = "button";
      b.textContent = n === 1 ? T("{0} neuer {1} – anzeigen", n, one) : T("{0} neue {1} – anzeigen", n, many || one);
      b.addEventListener("click", () => { list._saugAllowNew = true; const area = list.closest("[data-topic]"); if (area) { area._saugShow = true; last.delete(area.id); htmx.trigger(area, "saug:refresh"); } });
      h.appendChild(b);
    }
    if (gone) {
      const b = document.createElement("button");
      b.className = "btn small quiet";
      b.type = "button";
      b.textContent = gone === 1 ? T("1 erledigten wegräumen") : T("{0} erledigte wegräumen", gone);
      b.addEventListener("click", () => { list.querySelectorAll(":scope > .gone").forEach((x) => x.remove()); updateHint(list); });
      h.appendChild(b);
    }
    h.hidden = !(n || gone);
  }

  // --- Morphing fuer Bereiche, die sich selbst nachladen (data-morph) ------------------------------------------------
  // Statt den Bereich auszutauschen, aendert idiomorph nur, was sich geaendert hat. Player, Haekchen und Knoepfe bleiben
  // dieselben Elemente: Hoerproben laufen weiter, ein Klick zwischen Druecken und Loslassen geht nicht verloren.
  // Bewusst ohne die htmx-Erweiterung "morph": am <body> stoerte sie normale Klick-Antworten.
  document.addEventListener("htmx:beforeSwap", (e) => {
    const t = e.detail.target, cfg = e.detail.requestConfig || {};
    if (!e.detail.shouldSwap || !window.Idiomorph || !t || !t.hasAttribute || !t.hasAttribute("data-morph")) return;
    // Eigenes Nachladen des Bereichs und Klick-Antworten aus ihm heraus (z. B. Ablehnen in #up-body): beide gemorpht, damit
    // ausgegraute und zurueckgehaltene Eintraege bleiben. Knoepfe mit data-clears (Wegraeumen) duerfen Eintraege entfernen.
    const elt = e.detail.elt, verb = cfg.verb || "get";
    if (verb === "get" ? elt !== t : !(elt && t.contains(elt))) return;
    const clears = verb !== "get" && elt.hasAttribute && elt.hasAttribute("data-clears");
    let html = e.detail.serverResponse;
    const sel = t.getAttribute("hx-select");
    if (sel) {
      const doc = new DOMParser().parseFromString(html, "text/html");
      const picked = doc.querySelector(sel);
      if (!picked) return;
      html = picked.outerHTML;
    }
    e.detail.shouldSwap = false;
    // Automatisch = ausgeloest durch saug:refresh (Live-Ereignis, Nachholen). Am Ereignis der Anfrage selbst erkannt, nicht an
    // einem Merker am Element: laufen zwei Anfragen fuer denselben Bereich, verbrauchte sonst die erste den Merker und die
    // zweite Antwort kam ungeprueft herein. "anzeigen" (zurueckgehaltene Eintraege) ist gewollt.
    const auto = verb === "get" && !!cfg.triggeringEvent && cfg.triggeringEvent.type === "saug:refresh" && !t._saugShow;
    t._saugShow = false;
    const touched = new Set();
    // Fuer das Zuruecksetzen (Punkt 4 oben): Bereich und Kachel unter dem Zeiger wie vor dem Austausch
    const a = anchor, before = auto && a && a.hit ? t.outerHTML : null;
    let tile = null;
    if (before && t.contains(a.hit)) {
      tile = a.hit.closest("[data-anchor][id]") || a.hit.closest("[id]");
      if (tile === t || !t.contains(tile)) tile = null;
    }
    const tileBefore = tile ? tile.outerHTML : null, tileId = tile && tile.id;
    // In leeren Listen verschiebt ein neuer Eintrag nichts: dort sofort zeigen
    const emptyLists = new Set([...t.querySelectorAll("[data-hold][id]")].filter((l) => !l.querySelector(":scope > [data-anchor]")).map((l) => l.id));
    const keepState = {
      beforeAttributeUpdated: (attr, el) => {
        if (attr === "checked" && el.type === "checkbox" && el.id) return false;
        if (attr === "open" && el instanceof HTMLDetailsElement) return false;
        if (el instanceof HTMLMediaElement && !el.paused) return false;
        if (attr === "data-cols" && el.matches(".grid.pin")) return false;
        if (attr === "style" && el.parentElement && el.parentElement.matches(".grid.pin[data-cols]")) return false;
        return true;
      },
    };
    Idiomorph.morph(t, html.trim(), {
      morphStyle: "outerHTML",
      callbacks: {
        beforeNodeAdded: (node) => {
          if (!auto || !(node instanceof Element) || !node.id || !node.hasAttribute("data-anchor")) return true;
          const parent = node.parentElement, id = parent && parent.id;
          const list = id && parent.hasAttribute("data-hold") ? document.getElementById(id) : null;
          if (!list || list._saugAllowNew || emptyLists.has(id) || list.hasAttribute("data-hold-show-new")) return true;
          (list._saugHeld = list._saugHeld || new Set()).add(node.id);
          touched.add(list);
          return false;
        },
        beforeNodeRemoved: (node) => {
          if (node instanceof Element && node.classList.contains("newhint")) return false;
          if (!(node instanceof Element) || !node.id || !node.hasAttribute("data-anchor")) return true;
          const list = node.parentElement && node.parentElement.hasAttribute("data-hold") ? node.parentElement : null;
          if (!list || clears) return true;
          node.classList.add("gone");
          node.classList.remove("pending");
          node.querySelectorAll("audio, video").forEach((m) => { if (!m.paused) m.pause(); });
          touched.add(list);
          return false;
        },
        beforeNodeMorphed: (old) => !(old instanceof Element && old.classList.contains("newhint")),
        beforeAttributeUpdated: (attr, el) => {
          if (attr === "checked" && el.type === "checkbox" && el.id) return false;   // Auswahl des Nutzers behalten
          if (attr === "open" && el instanceof HTMLDetailsElement) return false;     // auf-/zugeklappt bleibt, wie der Nutzer es hat
          if (el instanceof HTMLMediaElement && !el.paused) return false;            // spielende Hoerprobe nicht anfassen
          // feste Spalten (.grid.pin): Spaltenzahl und Lage der Kacheln setzt pinLayout, nicht der Server
          if (attr === "data-cols" && el.matches(".grid.pin")) return false;
          if (attr === "style" && el.parentElement && el.parentElement.matches(".grid.pin[data-cols]")) return false;
          return true;
        },
      },
    });
    // Handy-Tabellen (Klasse "lst", data-label) gleich wieder herstellen: der Server liefert beides nicht, der Morph nimmt es
    // weg - keep(a) unten mass sonst das Desktop-Layout der Tabelle und setzte den Bereich zurueck. Synchrones Ereignis.
    document.dispatchEvent(new CustomEvent("saug:relabel"));
    const now = document.getElementById(t.id) || t;
    now.querySelectorAll("[data-hold][id]").forEach((list) => {
      if (list._saugAllowNew) { list._saugAllowNew = false; list._saugHeld = new Set(); }
      else if (list._saugHeld) {   // inzwischen selbst erschienene (z. B. nach Aktion) nicht mehr zaehlen
        for (const id of [...list._saugHeld]) if (document.getElementById(id)) list._saugHeld.delete(id);
      }
      touched.add(list);
    });
    touched.forEach(updateHint);
    // Zeilenbegrenzung (data-scroll-rows, app.js) setzt ein style, das der Morph entfernt; afterSettle kommt hier nicht
    if (window.fitScrollRows) [now, ...now.querySelectorAll("[data-scroll-rows]")].forEach((el) => { if (el.dataset.scrollRows) window.fitScrollRows(el); });
    pinAll();
    if (!keep(a) && before) {
      if (window.__saugAudit) window.__saugAudit("zuruecksetzen " + t.id + " tile=" + tileId);   // Messpunkt fuer .audit/refresh-audit.js
      // Das Element unter dem Zeiger hat sich doch bewegt: erst nur seine Kachel, sonst den ganzen Bereich zuruecksetzen
      let back = tileId && document.getElementById(tileId);
      if (back && tileBefore) { Idiomorph.morph(back, tileBefore, { morphStyle: "outerHTML", callbacks: keepState }); pinAll(); }
      if (!keep(a)) {
        const reg = document.getElementById(t.id) || t;
        Idiomorph.morph(reg, before, { morphStyle: "outerHTML", callbacks: keepState });
        pinAll();
        keep(a);
        back = null;
      }
      // nachholen, sobald der Zeiger dieses Element verlaesst (die Kachel im Bereich oder, liegt der Zeiger ausserhalb, seine Zeile)
      deferred.set(t.id, back || a.hit.closest("[data-anchor][id]") || a.hit.closest("[id]") || a.hit);
      last.delete(t.id);   // die zurueckgehaltene Antwort beim naechsten Mal nicht als "unveraendert" verwerfen
    }
    anchor = null;
    releaseBottom();
    htmx.process(document.getElementById(t.id) || now);   // neue hx-Attribute (Knoepfe neuer Kacheln, geaendertes Nachladen) aktivieren
    ticks(now);
    now.dispatchEvent(new CustomEvent("saug:morphed", { bubbles: true }));
    reconnectSoon();
  });   // nach den Handlern oben registriert: die pruefen zuerst (gedrueckt, unveraendert) und merken den Fixpunkt

  // --- Feste Spalten (.grid.pin) --------------------------------------------------------------------------------------
  // CSS-Spalten (.grid.pack aus app.js) verteilen die Kacheln bei jeder Hoehenaenderung neu: wird die Aufgaben-Karte beim
  // Nachladen hoeher (Fortschrittsbalken), rutschen die Karten dahinter in die naechste Spalte (Nutzer, 2026-11-12:
  // "Positionen der Kacheln aendern sich einfach so"). pinLayout waehlt Spaltenzahl und Spalte je Karte nur beim Laden und bei
  // anderer Breite (gleiche Regel wie packCols: dicht, wenig Verschnitt) und behaelt sie; Hoehenaenderungen verschieben eine
  // Karte nur noch in ihrer eigenen Spalte. Neue Karten kommen in die kuerzeste Spalte.
  const PIN_GAP = 14, PIN_MIN = 340;
  function pinGroups(hs, k) {   // kleinste maximale Spaltenhoehe bei k zusammenhaengenden Gruppen (Reihenfolge bleibt)
    const total = hs.reduce((x, y) => x + y, 0);
    const groups = (cap) => { let g = 1, cur = 0; for (const h of hs) { if (cur + h > cap) { g++; cur = h; } else cur += h; } return g; };
    let lo = Math.max(...hs), hi = total;
    while (lo < hi) { const mid = Math.floor((lo + hi) / 2); if (groups(mid) <= k) hi = mid; else lo = mid + 1; }
    return { cap: lo, waste: k * lo - total };
  }
  function pinCols(hs, fit) {
    const total = hs.reduce((x, y) => x + y, 0), limit = Math.max(0.18 * total, 120);
    let best = { k: 1, waste: Infinity };
    for (let k = Math.min(fit, hs.length); k >= 1; k--) {
      const { waste } = pinGroups(hs, k);
      if (waste <= limit) return k;
      if (waste < best.waste) best = { k, waste };
    }
    return best.k;
  }
  const pinCards = (g) => [...g.children].filter((c) => !c.hidden && c.getClientRects().length);
  function pinLayout(g, force) {
    const cards = pinCards(g);
    // Karten mit .span-all (Suche auf /add und /video) gehen ueber alle Spalten; sie zaehlen nicht fuer Spaltenzahl und Verteilung.
    // Frueher als Inline-Stil grid-column: 1 / -1, den diese Funktion ueberschrieb (Review 2026-12-24)
    const full = (c) => c.classList.contains("span-all");
    const flow = cards.filter((c) => !full(c));
    const fit = Math.max(1, Math.floor((g.clientWidth + PIN_GAP) / (PIN_MIN + PIN_GAP)));
    g._pinCol = g._pinCol || new WeakMap();
    const carried = !g._pinK && g.id && pinCarry.get(g.id);
    if (carried) {   // Nachfolger eines per outerHTML ersetzten Rasters: dessen Spalten uebernehmen statt neu verteilen
      pinCarry.delete(g.id);
      if (!force && carried.fit === fit) { g._pinFit = fit; g._pinK = carried.k; g._pinColId = carried.cols; g.setAttribute("data-cols", String(carried.k)); }
    }
    const known = (c) => g._pinCol.has(c) || (c.id && g._pinColId && g._pinColId.has(c.id));
    if (force || g._pinFit !== fit || (flow.length && !flow.some(known))) {
      // neu verteilen: Hoehen bei voller Spaltenzahl messen, Spaltenzahl waehlen, der Reihe nach auf Spalten aufteilen
      g._pinFit = fit;
      g.setAttribute("data-cols", String(Math.max(1, Math.min(fit, flow.length))));
      flow.forEach((c) => { c.style.gridColumn = "1"; c.style.gridRow = "1 / span 1"; });
      const k = flow.length < 2 ? 1 : pinCols(flow.map((c) => c.offsetHeight + PIN_GAP), fit);
      g.setAttribute("data-cols", String(k));
      const hs = flow.map((c) => c.offsetHeight + PIN_GAP);   // bei k Spalten (breiter) neu gemessen
      const cap = hs.length ? pinGroups(hs, k).cap : 0;
      let col = 0, cur = 0;
      g._pinCol = new WeakMap();
      g._pinColId = new Map();   // auch ueber die id: ein beim Morphen neu eingesetztes Element behaelt seine Spalte
      flow.forEach((c, i) => {
        if (cur > 0 && cur + hs[i] > cap && col < k - 1) { col++; cur = 0; }
        cur += hs[i];
        g._pinCol.set(c, col);
        if (c.id) g._pinColId.set(c.id, col);
      });
      g._pinK = k;
    }
    const k = g._pinK || 1, tops = new Array(k).fill(0);
    for (const c of cards) {
      if (full(c)) {   // unter allem, was davor steht, ueber alle Spalten; danach beginnen alle Spalten unter ihr
        const top = Math.max(...tops), h = Math.max(1, Math.ceil(c.offsetHeight));
        c.style.gridColumn = "1 / -1";
        c.style.gridRow = `${top + 1} / span ${h}`;
        tops.fill(top + h + PIN_GAP);
        if (pinRO && !c._pinObserved) { c._pinObserved = true; pinRO.observe(c); }
        continue;
      }
      let col = g._pinCol.get(c);
      if (col === undefined && c.id && g._pinColId) col = g._pinColId.get(c.id);
      if (col === undefined || col >= k) col = tops.indexOf(Math.min(...tops));   // neue Karte: kuerzeste Spalte
      g._pinCol.set(c, col);
      if (c.id && g._pinColId) g._pinColId.set(c.id, col);
      const h = Math.max(1, Math.ceil(c.offsetHeight));
      c.style.gridColumn = String(col + 1);
      c.style.gridRow = `${tops[col] + 1} / span ${h}`;
      tops[col] += h + PIN_GAP;
      if (pinRO && !c._pinObserved) { c._pinObserved = true; pinRO.observe(c); }
    }
  }
  // Hoehe einer Karte geaendert (Nachladen, Aufklappen, Bilder): nur die Lage in ihrer Spalte neu rechnen
  const pinRO = window.ResizeObserver ? new ResizeObserver((entries) => {
    const grids = new Set(entries.map((e) => e.target.parentElement).filter((g) => g && g.matches(".grid.pin[data-cols]")));
    if (!grids.size) return;
    const a = takeAnchor();   // noch die alte Lage (die Karten darunter sind noch nicht verschoben)
    grids.forEach((g) => pinLayout(g));
    keep(a);
  }) : null;
  // Ein Klick, dessen Antwort das ganze Raster ersetzt (hx-swap="outerHTML" auf .grid.pin, z. B. #pl-body), legte die
  // Spalten neu fest: auf der Playlist-Seite sprangen die Karten nach "Hinzufuegen" von zwei auf eine Spalte (Live-Test
  // 2026-12-07). Das alte Raster gibt Spaltenzahl und Spalte je Karten-id an seinen Nachfolger mit derselben id weiter.
  const pinCarry = new Map();
  document.addEventListener("htmx:beforeSwap", (e) => {
    const t = e.detail.target;
    if (!t || !t.querySelectorAll) return;
    [t, ...t.querySelectorAll(".grid.pin[id]")].forEach((g) => {
      if (g.matches(".grid.pin[id]") && g._pinK) pinCarry.set(g.id, { k: g._pinK, fit: g._pinFit, cols: new Map(g._pinColId || []) });
    });
  });
  const pinAll = () => document.querySelectorAll(".grid.pin").forEach((g) => pinLayout(g));
  document.addEventListener("DOMContentLoaded", pinAll);
  window.addEventListener("load", pinAll);
  document.addEventListener("htmx:afterSettle", pinAll);
  document.addEventListener("saug:morphed", pinAll);
  let pinResize = 0;
  window.addEventListener("resize", () => { cancelAnimationFrame(pinResize); pinResize = requestAnimationFrame(pinAll); });

  // --- Optimistische Bedienung (data-optimistic="wird ersetzt"): die Kachel zeigt sofort den Zielzustand -----------
  // data-optimistic-sel: gilt fuer alle ausgewaehlten Kacheln (Haekchen). Schlaegt die Anfrage fehl, kehrt alles zurueck.
  function optimistic(tile, text) {
    if (!tile || tile.classList.contains("pending")) return null;
    tile.classList.add("pending");
    const box = tile.querySelector(".up-actions, .actions") || tile;
    const note = document.createElement("span");
    note.className = "optimistic-note";
    note.innerHTML = '<svg class="ic spin" width="14" height="14" viewBox="0 0 24 24" aria-hidden="true"><use href="/static/icons.svg#i-wait"/></svg>';
    note.appendChild(document.createTextNode(text));
    box.appendChild(note);
    return () => { tile.classList.remove("pending"); note.remove(); };
  }
  document.addEventListener("htmx:beforeRequest", (e) => {
    const b = e.detail.elt;
    if (!b || !b.getAttribute) return;
    const one = b.getAttribute("data-optimistic"), sel = b.getAttribute("data-optimistic-sel");
    const undo = [];
    if (one) undo.push(optimistic(b.closest("[data-anchor]"), one));
    if (sel) document.querySelectorAll(b.getAttribute("data-sel-scope") || "input[name=ids]:checked").forEach((c) => {
      if (c.checked) undo.push(optimistic(c.closest("[data-anchor]"), sel));
    });
    b._saugUndo = undo.filter(Boolean);
  });
  function settle(e) {
    const b = e.detail && e.detail.elt;
    if (!b || !b._saugUndo) return;
    const failed = e.type !== "htmx:afterRequest" || e.detail.error || e.detail.failed || e.detail.successful === false;
    if (failed) b._saugUndo.forEach((f) => f());
    b._saugUndo = null;
  }
  for (const ev of ["htmx:afterRequest", "htmx:sendAbort", "htmx:sendError", "htmx:timeout", "htmx:responseError"]) document.addEventListener(ev, settle);

  // forget: gemerkte Antwort eines Bereichs verwerfen (sein Inhalt wurde von Hand ersetzt, z. B. Platzhalter "wird geladen")
  return { schedule, connect, pageTopics, forget: (id) => last.delete(id) };
})();

// Ersetzen bedeutet, dass die Hoerproben dieser Kachel gleich verschwinden: vorher anhalten
document.addEventListener("click", (e) => {
  const b = e.target.closest && e.target.closest("[data-optimistic], [data-optimistic-sel]");
  if (b) { const t = b.closest("[data-anchor]"); if (t) t.querySelectorAll("audio").forEach((a) => a.pause()); }
}, true);

// Scrollposition beim Neuladen (F5) und Zurueck/Vor behalten. app.js (Watchdog, unveraendert) schaltet die Wiederherstellung
// des Browsers ab (scrollRestoration = manual); darum hier je Adresse merken und nach dem Aufklappen der <details> (app.js,
// DOMContentLoaded) wieder anfahren. Neue Navigation (Link, Reiter) beginnt weiter oben.
(function () {
  "use strict";
  const KEY = "saug-scroll:" + location.pathname + location.search;
  const save = () => { try { sessionStorage.setItem(KEY, String(Math.round(window.scrollY))); } catch (_) { /* privat */ } };
  window.addEventListener("pagehide", save);
  document.addEventListener("visibilitychange", () => { if (document.hidden) save(); });
  document.addEventListener("DOMContentLoaded", () => {
    const nav = performance.getEntriesByType && performance.getEntriesByType("navigation")[0];
    if (!nav || (nav.type !== "reload" && nav.type !== "back_forward")) return;
    let y = null;
    try { y = sessionStorage.getItem(KEY); } catch (_) { /* privat */ }
    if (y === null) return;
    let moved = false;
    for (const ev of ["wheel", "touchstart", "keydown"]) window.addEventListener(ev, () => { moved = true; }, { once: true, passive: true });
    const go = () => { if (!moved) window.scrollTo(0, +y); };
    go();
    requestAnimationFrame(go);           // nach dem Aufklappen gemerkter <details> und dem Verteilen der Spalten
    setTimeout(go, 300);                 // nachtraeglich geladene Karten (z. B. Jellyfin), solange niemand selbst scrollt
  });
})();

// === Handy: Menue "Mehr" und Tabellen als Listenzeilen (mobile.css, wie im homelab-watchdog) ===========================
(() => {
  "use strict";
  // Spaltenname je Zelle (data-label) aus dem <thead>, damit mobile.css Tabellen als Zeilen "Spalte Wert" zeigen kann.
  // Nur sichtbarer Kopftext: Spaltenkoepfe mit sr-only (z. B. "Aktion") ergeben keine Beschriftung.
  // Tabellen mit eigenem Zeilen-Layout (saugstube.css "Mobil": Songs, Filme & Serien, Logs) bleiben aussen vor; alle anderen
  // bekommen die Klasse "lst" (allgemeine Listenzeilen in mobile.css)
  const own = (t) => t.matches(".video, .logtab") || (t.matches(".songs") && !t.matches(".stack"));
  const label = () => document.querySelectorAll("main table:not([data-keep-table])").forEach((t) => {
    if (own(t)) return;
    t.classList.add("lst");
    const heads = [...t.querySelectorAll("thead th")].map((th) => {
      const c = th.cloneNode(true); c.querySelectorAll(".sr-only").forEach((x) => x.remove());
      return (c.textContent || "").replace(/\s+/g, " ").trim();
    });
    if (!heads.length) return;
    t.querySelectorAll("tbody > tr").forEach((tr) => {
      let i = 0;
      [...tr.children].forEach((td) => {
        if (!td.hasAttribute("data-label") && heads[i]) td.setAttribute("data-label", heads[i]);
        i += Number(td.getAttribute("colspan") || 1);
      });
    });
  });
  const menu = () => document.getElementById("mmenu");
  const setOpen = (open) => {
    const m = menu(); if (!m) return;
    m.hidden = !open;
    document.body.classList.toggle("mmenu-open", open);
    document.querySelectorAll("[data-mmenu-toggle][aria-controls]").forEach((b) => b.setAttribute("aria-expanded", String(open)));
    if (open) { const f = m.querySelector(".mmenu-close"); if (f) f.focus(); }
  };
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest && ev.target.closest("[data-mmenu-toggle]");
    if (t) {
      const m = menu();
      if (t.getAttribute("href") === "#top") { setOpen(false); return; }   // "Nach oben": Menue zu, Sprung normal
      ev.preventDefault(); setOpen(!!m && m.hidden); return;
    }
    if (ev.target.closest && ev.target.closest(".mmenu a")) setOpen(false);
  });
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && menu() && !menu().hidden) setOpen(false); });
  window.addEventListener("pageshow", () => setOpen(false));
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", label); else label();
  document.addEventListener("htmx:afterSwap", label);
  document.addEventListener("saug:morphed", label);
  document.addEventListener("saug:relabel", label);   // direkt nach dem Morph, vor dem Halten des Fixpunkts
})();

// --- Entdecken (0.16.0): Detail-Leiste, Regale blaettern, Anbieter-Filter, Staffeln, Status nach "Hinzufuegen" ----------
// Die Leiste liegt fest ueber der Seite (verschiebt nichts). Status und "Ausblenden" kommen als Ereignis vom Server
// (HX-Trigger saug:disc-status / saug:disc-hide) und aendern nur Marke bzw. Deckkraft der Kacheln: gleiche Groesse, kein Nachladen.
(function () {
  "use strict";
  const panel = () => document.getElementById("disc-panel");
  let opener = null;
  function closePanel() {
    const p = panel();
    if (!p || p.hidden) return;
    p.querySelectorAll("audio").forEach((a) => a.pause());
    p.hidden = true;
    if (opener && opener.isConnected) opener.focus({ preventScroll: true });
    opener = null;
  }
  document.addEventListener("htmx:beforeRequest", (e) => {
    const t = e.detail.target;
    if (!t || t.id !== "disc-detail") return;
    const p = panel();
    if (!p) return;
    opener = e.detail.elt;
    p.querySelectorAll("audio").forEach((a) => a.pause());
    t.innerHTML = '<div class="dd"><div class="dd-head"><h2>' + T("Details") + '</h2></div><p class="muted small">' + T("wird geladen …") + '</p></div>';
    window.Saug.forget("disc-detail");   // sonst verwirft beforeSwap die gleiche Antwort (zweites Oeffnen derselben Kachel) und der Platzhalter bliebe
    p.hidden = false;
  });
  document.addEventListener("htmx:afterSwap", (e) => {
    if (e.detail.target && e.detail.target.id === "disc-detail") {
      const c = e.detail.target.querySelector("[data-disc-close]");
      if (c) c.focus({ preventScroll: true });
    }
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closePanel(); });
  document.addEventListener("click", (e) => {
    const t = e.target;
    if (!t.closest) return;
    if (t.closest("[data-disc-close]")) { closePanel(); return; }
    const sc = t.closest("[data-shelf-scroll]");
    if (sc) {
      const row = sc.closest(".dshelf").querySelector(".drow");
      row.scrollBy({ left: Number(sc.dataset.shelfScroll) * row.clientWidth * 0.8, behavior: "smooth" });
      return;
    }
    const chip = t.closest(".dchip");
    if (chip) {
      const shelf = chip.closest(".dshelf");
      shelf.querySelectorAll(".dchip").forEach((c) => c.setAttribute("aria-pressed", String(c === chip)));
      const want = chip.dataset.prov;
      shelf.querySelectorAll(".dcard").forEach((c) => { c.hidden = !!want && !(c.dataset.prov || "").split("|").includes(want); });
      shelf.querySelector(".drow").scrollTo({ left: 0 });
      return;
    }
    const sall = t.closest("[data-seasons]");
    if (sall) {
      sall.closest("fieldset").querySelectorAll('input[name="season"]').forEach((i) => { i.checked = sall.dataset.seasons === "all"; });
      return;
    }
    // Klick neben die Leiste schliesst sie (ausser auf eine andere Kachel: die laedt ihre Details hinein)
    const p = panel();
    if (p && !p.hidden && !p.contains(t) && !t.closest(".dcard, .dspot, .mnav, header.top")) closePanel();
  });
  document.addEventListener("saug:disc-status", (e) => {
    const d = e.detail || {};
    document.querySelectorAll('.dcard[data-key="' + CSS.escape(d.key || "") + '"] .dbadge').forEach((b) => {
      b.textContent = d.label;
      b.className = "dbadge " + d.cls;
      b.hidden = false;
    });
  });
  document.addEventListener("saug:disc-hide", (e) => {
    const d = e.detail || {};
    document.querySelectorAll('.dcard[data-key="' + CSS.escape(d.key || "") + '"]').forEach((c) => c.classList.toggle("gone", !!d.on));
  });
})();

// Demo mode: changes answer 409 with X-Saug-Demo; a short note at the bottom says why nothing happened (fixed, moves nothing)
(function () {
  "use strict";
  let box = null, timer = null;
  document.addEventListener("htmx:responseError", (e) => {
    const xhr = e.detail && e.detail.xhr;
    if (!xhr || !xhr.getResponseHeader("X-Saug-Demo")) return;
    if (!box) { box = document.createElement("div"); box.className = "demo-toast"; box.setAttribute("role", "status"); document.body.appendChild(box); }
    box.textContent = T("Demo: Änderungen sind abgeschaltet.");
    box.classList.add("on");
    clearTimeout(timer);
    timer = setTimeout(() => box.classList.remove("on"), 3500);
  });
})();
