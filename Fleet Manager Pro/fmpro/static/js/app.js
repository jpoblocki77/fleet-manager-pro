/* Fleet Manager Pro — shared front-end helpers (no external libraries) */
(function () {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const FMP = (window.FMP = { $, $$, esc });

  // ---------- theme ----------
  const root = document.documentElement;
  try { const t = localStorage.getItem("fmp-theme"); if (t) root.dataset.theme = t; } catch (e) {}
  FMP.fill = (text, ...vals) => text.replace(/\{(\d)\}/g, (_, i) => vals[i]);   // whole sentences, so they can be translated
  FMP.toggleTheme = () => {
    root.dataset.theme = root.dataset.theme === "light" ? "dark" : "light";
    try { localStorage.setItem("fmp-theme", root.dataset.theme); } catch (e) {}
  };

  // ---------- units / formatting ----------
  FMP.units = document.body?.dataset.units || "imperial";
  FMP.cur = document.body?.dataset.currency || "$";
  FMP.imp = () => FMP.units === "imperial";
  // one set of conversion numbers, the same as fmpro/units.py (the page passes them in data-unitk)
  FMP.K = Object.assign({ KM_PER_MI: 1.609344, L_PER_GAL: 3.785411784, LB_PER_KG: 2.2046226218, L100_MPG: 235.214583 },
    (() => { try { return JSON.parse(document.body?.dataset.unitk || "{}"); } catch (e) { return {}; } })());
  FMP.distVal = (km) => (FMP.imp() ? km / FMP.K.KM_PER_MI : Number(km));
  FMP.rateVal = (perKm) => (FMP.imp() ? perKm * FMP.K.KM_PER_MI : Number(perKm));       // money per km -> per mi/km
  FMP.priceVal = (perL) => (FMP.imp() ? perL * FMP.K.L_PER_GAL : Number(perL));          // money per litre -> per gal/L
  FMP.econ = (l100, d = 1) => (!(l100 > 0) ? "—" : FMP.imp() ? (FMP.K.L100_MPG / l100).toFixed(d) + " mpg" : Number(l100).toFixed(d) + " L/100 km");
  FMP.speed = (kmh) => (FMP.imp() ? kmh / FMP.K.KM_PER_MI : kmh);
  FMP.speedU = () => (FMP.imp() ? "mph" : "km/h");
  FMP.speedTxt = (kmh) => Math.round(FMP.speed(kmh)) + " " + FMP.speedU();
  FMP.dist = (km, d = 0) => FMP.distVal(km).toFixed(d) + (FMP.imp() ? " mi" : " km");
  FMP.mass = (kg) => (FMP.imp() ? Math.round(kg * FMP.K.LB_PER_KG).toLocaleString() + " lb" : (kg / 1000).toFixed(1) + " t");
  FMP.liq = (l, d = 0) => (FMP.imp() ? (l / FMP.K.L_PER_GAL).toFixed(d) + " gal" : Number(l).toFixed(d) + " L");
  FMP.money = (v) => (v < 0 ? "-" : "") + FMP.cur + Math.abs(Math.round(v)).toLocaleString();
  FMP.pres = (psi) => (FMP.imp() ? Math.round(psi) + " psi" : (psi * 0.0689476).toFixed(1) + " bar");
  FMP.temp = (c) => (FMP.imp() ? Math.round(c * 9 / 5 + 32) + "°F" : Math.round(c) + "°C");
  FMP.mins = (m) => { m = Math.round(m); if (m < 0) return "late " + FMP.mins(-m); const h = Math.floor(m / 60); return (h ? h + "h " : "") + (m % 60) + "m"; };

  // ---------- fetch with CSRF ----------
  FMP.csrf = document.querySelector('meta[name="csrf"]')?.content || "";
  FMP.get = (url) => fetch(url, { credentials: "same-origin" }).then((r) => (r.ok ? r.json() : Promise.reject(r.status)));

  // ---------- sidebar, dialogs, dropdowns ----------
  document.addEventListener("click", (e) => {
    const t = e.target.closest("[data-open]");
    if (t) { e.preventDefault(); const d = document.getElementById(t.dataset.open); if (d) { d.showModal(); } }
    const c = e.target.closest("[data-close]");
    if (c) { e.preventDefault(); c.closest("dialog")?.close(); }
    const m = e.target.closest(".menu-btn");
    if (m) $(".side")?.classList.toggle("open");
    if (e.target.closest(".side-scrim")) $(".side")?.classList.remove("open");
    const bell = e.target.closest("#bell");
    const dd = $("#notif-dd");
    if (bell && dd) { dd.classList.toggle("open"); }
    else if (dd && !e.target.closest("#notif-dd")) dd.classList.remove("open");
    const row = e.target.closest("tr[data-href]");
    if (row && !e.target.closest("a,button,form,input")) location.href = row.dataset.href;
    const conf = e.target.closest("[data-confirm]");
    if (conf && !confirm(conf.dataset.confirm)) { e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);

  // A dialog's ✕ / Cancel must never be the form's default button: Enter in a field would "click" it and close the
  // dialog without saving (seen on Expenses and Finance > Entry).
  document.querySelectorAll("button[data-close]:not([type])").forEach((b) => { b.type = "button"; });
  // Menu groups remember which ones you opened or folded; the group of the page you're on stays open.
  (() => {
    let st = {};
    try { st = JSON.parse(localStorage.getItem("fmp-nav") || "{}") || {}; } catch (e) {}
    document.querySelectorAll(".nav-grp").forEach((d) => {
      const k = d.dataset.grp;
      if (st[k] === true) d.open = true;
      else if (st[k] === false && !d.dataset.here) d.open = false;
      d.querySelector("summary").addEventListener("click", () => setTimeout(() => {
        st[k] = d.open;
        try { localStorage.setItem("fmp-nav", JSON.stringify(st)); } catch (e) {}
      }, 0));
    });
  })();
  // The menu keeps its scroll place from page to page (every click loads a new page, which put it back at the top).
  // With no saved place (a new tab), the page you're on is scrolled into view.
  (() => {
    const side = document.querySelector(".side");
    if (!side) return;
    let y = null;
    try { y = sessionStorage.getItem("fmp-side-y"); } catch (e) {}
    if (y !== null) side.scrollTop = +y || 0;
    else {
      const on = side.querySelector(".nav a.active");
      if (on) on.scrollIntoView({ block: "nearest" });
    }
    const save = () => { try { sessionStorage.setItem("fmp-side-y", String(side.scrollTop)); } catch (e) {} };
    window.addEventListener("pagehide", save);
    side.addEventListener("click", (e) => { if (e.target.closest("a")) save(); });
  })();

  // ---------- one send per click ----------
  // A double click (or an impatient second click while the page loads) must not buy, pay or end something twice.
  // Forms handled by their own script (they cancel the normal send) are left alone.
  document.addEventListener("submit", (e) => {
    const f = e.target;
    if (e.defaultPrevented || (f.getAttribute("method") || "").toLowerCase() !== "post") return;
    if (f.dataset.sending) { e.preventDefault(); return; }
    f.dataset.sending = "1";
    setTimeout(() => { delete f.dataset.sending; }, 4000);   // a download keeps the page: allow another try later
  });

  // ---------- game picker (sets the units everywhere) ----------
  document.addEventListener("change", (e) => {
    if (e.target.id !== "game-pick") return;
    const fd = new FormData();
    fd.append("csrf", FMP.csrf);
    fd.append("game", e.target.value);
    fetch("/account/game", { method: "POST", body: fd, credentials: "same-origin", headers: { "X-CSRF": FMP.csrf } })
      .then((r) => (r.ok ? location.reload() : alert("Couldn't save your game choice - reload the page and try again.")));
  });

  // ---------- notifications + telemetry chip ----------
  // the new-application banner (managers): also appears on a page that was already open
  function showApps(a) {
    const b = $("#app-banner"), pill = $("#nav-app-pill");
    if (pill) { pill.textContent = a ? a.n : 0; pill.style.display = a ? "" : "none"; }
    if (!b || b.dataset.off) return;
    b.hidden = !a;
    if (!a) return;
    $("#app-banner-hide input[name=upto]").value = a.upto;
    $("#app-banner-text").innerHTML = a.n === 1 ? FMP.fill("<b>{0}</b> has applied to drive for you.", esc(a.name))
      : FMP.fill("<b>{0} drivers</b> have applied to drive for you. Newest: {1}.", Number(a.n), esc(a.name));
  }
  const hideApps = $("#app-banner-hide");
  if (hideApps) hideApps.addEventListener("submit", (e) => {
    e.preventDefault();
    fetch(hideApps.action, { method: "POST", body: new FormData(hideApps), credentials: "same-origin", headers: { "X-CSRF": FMP.csrf } })
      .then((r) => { if (r.ok) showApps(null); else alert("Couldn't hide that - reload the page and try again."); })
      .catch(() => alert("Couldn't hide that - reload the page and try again."));
  });
  // hired / fired / left: a toast in the corner of whatever page is open (each pops up once, in one tab)
  function showToasts(d) {
    let seen = null;
    try { seen = localStorage.getItem("fmp-toast-time"); } catch (e) {}
    try { localStorage.setItem("fmp-toast-time", String(Number(d.toast_upto) || 0)); localStorage.removeItem("fmp-toast-id"); } catch (e) {}
    let box = $("#fmp-toasts");
    (d.toasts || []).forEach((t) => {
      if (seen !== null && Number(seen) <= Number(d.toast_upto) && Number(t.created_at) <= Number(seen)) return;   // another tab showed it
      if (!box) { box = document.createElement("div"); box.id = "fmp-toasts"; box.setAttribute("aria-live", "polite"); document.body.appendChild(box); }
      const el = document.createElement("a");
      el.className = `fmp-toast ${t.kind === "warning" ? "warn" : t.kind === "success" ? "good" : "info"}`;
      el.href = t.link || "/drivers";
      el.textContent = t.text;
      box.appendChild(el);
      setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 400); }, 9000);
    });
  }
  // you were fired: the account is gone, so this toast stays up and leads to the sign-in page
  let fired = false;
  function showFired(text) {
    fired = true;
    let box = $("#fmp-toasts");
    if (!box) { box = document.createElement("div"); box.id = "fmp-toasts"; document.body.appendChild(box); }
    const el = document.createElement("a");
    el.className = "fmp-toast warn";
    el.setAttribute("role", "alert");
    el.href = "/login";
    el.textContent = text;
    box.appendChild(el);
  }
  // A message from the makers of the program: a popup, once per member. It waits while another window is open or
  // somebody is typing; the next look for notifications tries again.
  let smBusy = false;
  function showServerMsg(newest) {
    const a = document.activeElement;
    if (!newest || smBusy || document.querySelector("dialog[open]") || (a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) && a.value)) return;
    smBusy = true;
    fetch("/server-message/popup", { credentials: "same-origin" }).then((r) => (r.status === 200 ? r.text() : "")).then((h) => {
      if (!h || document.querySelector("dialog[open]")) { smBusy = false; return; }
      document.body.insertAdjacentHTML("beforeend", h);
      const d = $("#dlg-server-msg"), f = d.querySelector("form");
      f.addEventListener("submit", (e) => { e.preventDefault(); d.close(); });
      d.addEventListener("close", () => {          // OK, the cross or Esc: all count as read
        fetch(f.action, { method: "POST", body: new FormData(f), credentials: "same-origin", keepalive: true, headers: { "X-CSRF": FMP.csrf } })
          .catch(() => {}).finally(() => { d.remove(); smBusy = false; });
      });
      d.showModal();
    }).catch(() => { smBusy = false; });
  }
  function pollNotifs() {
    if (fired || !$("#bell")) return;
    let since = null;
    try { since = localStorage.getItem("fmp-toast-time"); } catch (e) {}
    FMP.get("/api/notifications" + (since !== null ? `?toast_after=${Number(since) || 0}` : "")).then((d) => {
      if (d.fired) return showFired(d.fired);
      showToasts(d);
      const p = $("#bell .pill");
      if (p) { p.textContent = d.unread; p.style.display = d.unread ? "" : "none"; }
      const mp = $("#nav-msg-pill");
      if (mp) { mp.textContent = d.messages; mp.style.display = d.messages ? "" : "none"; }
      showApps(d.applications);
      showServerMsg(d.server_msg);
      const list = $("#notif-list");
      if (list) list.innerHTML = d.items.length ? d.items.map((n) =>
        `<div class="item notif ${n.read ? "" : "unread"}"><a href="${esc(n.link || "#")}">${esc(n.text)}<div class="small faint">${new Date(n.created_at * 1000).toLocaleString()}</div></a>` +
        `<button type="button" class="notif-del" data-notif-del="${Number(n.id)}" title="Delete this notification" aria-label="Delete this notification">&times;</button></div>`).join("")
        : '<div class="item muted">No notifications.</div>';
      const clr = $("#notif-clear");
      if (clr) clr.style.display = d.items.length ? "" : "none";
    }).catch(() => {});
  }
  FMP.pollNotifs = pollNotifs;
  // delete one notification without leaving the page (the dropdown stays open)
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-notif-del]");
    if (!b) return;
    e.preventDefault();
    b.disabled = true;
    fetch(`/notifications/${Number(b.dataset.notifDel)}/delete`, { method: "POST", credentials: "same-origin", headers: { "X-CSRF": FMP.csrf } })
      .then((r) => { if (!r.ok) throw r.status; b.closest(".item")?.remove(); pollNotifs(); })
      .catch(() => { b.disabled = false; alert("Couldn't delete that notification - reload the page and try again."); });
  });
  function pollChip() {
    const chip = $("#tele-chip");
    if (!chip) return;
    FMP.get("/api/live").then((d) => {
      const dot = $(".dot", chip), txt = $(".txt", chip);
      const demo = /DEMO/.test(d.status);
      dot.className = "dot" + (d.online ? (demo ? " demo" : " on") : "");
      if (d.online) {
        const v = d.values;
        txt.textContent = `${Math.round(FMP.speed(v.speed_kmh))} ${FMP.speedU()} · ${v.truck_brand} ${v.truck_name}` +
          (v.on_job ? ` · ${v.cargo} → ${v.destination_city}` : " · free roam") + (demo ? " · DEMO" : "");
      } else txt.textContent = d.status_text || d.status;
    }).catch(() => {});
  }
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("details.howto").forEach((d) => {
      const k = "fmp-howto-" + d.dataset.howto;
      try { if (localStorage.getItem(k) === "hide") d.open = false; } catch (e) {}
      d.addEventListener("toggle", () => { try { d.open ? localStorage.removeItem(k) : localStorage.setItem(k, "hide"); } catch (e) {} });
    });
    if (document.body.classList.contains("ov")) return;     // the stream overlay has no top bar or bell
    if ($("#copy-bar")) return;                              // an offline copy: there is nobody to ask
    pollNotifs(); pollChip();
    setInterval(pollNotifs, 20000); setInterval(pollChip, 2000);
  });

  // ---------- phone app (installable, offline pages, notifications on the phone) ----------
  // Only on a page a phone trusts (https or this PC itself). With the phone app turned off there's no manifest link:
  // a worker left from before is removed.
  const pwaOn = !!document.querySelector('link[rel="manifest"]');
  // iPadOS Safari says it's a Mac; a Mac has no touch screen
  const isIOS = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
  let swFailed = false;
  if ("serviceWorker" in navigator && window.isSecureContext && !document.body.classList.contains("ov")) {
    // a refused worker on https almost always means the certificate was only clicked past, not trusted
    if (pwaOn) navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {
      swFailed = true; document.dispatchEvent(new Event("fmp-sw-failed"));
    });
    else navigator.serviceWorker.getRegistrations().then((rs) => rs.forEach((r) => r.unregister())).catch(() => {});
  }
  // Signing out forgets the pages kept for offline use, so the next person on this phone can't read them.
  document.addEventListener("submit", (e) => {
    if (!/\/logout$/.test(e.target.getAttribute("action") || "")) return;
    try { navigator.serviceWorker?.controller?.postMessage("fmp-forget"); } catch (x) {}
    try { window.caches?.delete("fmp-pages"); } catch (x) {}
  });
  // a thin bar while there's no connection, or the program is closed (pages shown then are the copies kept from before)
  const NO_NET = "No connection - showing the copy kept on this device. Changes can't be saved until you're back online.",
    NO_APP = "Fleet Manager Pro isn't running or can't be reached. This page is a saved copy: start the program, then reload.";
  let gone = false;
  function askApp(first) {
    if ((document.hidden && first !== true) || document.body.classList.contains("ov")) return;
    fetch("/manifest.webmanifest", { cache: "no-store" }).then(() => { gone = false; }, () => { gone = true; }).then(netBar);
  }
  function netBar() {
    let b = $("#offline-bar");
    if (navigator.onLine && !gone) { if (b) b.hidden = true; return; }
    if (!b) {
      b = document.createElement("div");
      b.id = "offline-bar"; b.className = "offline-bar"; b.setAttribute("role", "status");
      document.body.prepend(b);
    }
    b.textContent = navigator.onLine ? NO_APP : NO_NET;
    b.hidden = false;
  }
  addEventListener("online", netBar); addEventListener("offline", netBar);
  document.addEventListener("DOMContentLoaded", () => { netBar(); if (!$("#copy-bar")) { askApp(true); setInterval(askApp, 20000); document.addEventListener("visibilitychange", askApp); } });

  // ---------- keep a tablet's screen on ----------
  // On by default on tablets (an Android browser that doesn't call itself Mobile, or a touch screen of tablet size:
  // some tablets report a small screen), off on phones and PCs; each device can change it on the
  // Phone App page. The browser drops the lock when the page is hidden, so it's asked for again on the way back.
  const isTablet = (/Android/i.test(navigator.userAgent) && !/Mobile/i.test(navigator.userAgent))
    || (matchMedia("(pointer: coarse)").matches && Math.min(screen.width, screen.height) >= 550);
  let lock = null, asking = false;
  const awakeWanted = () => { let v = null; try { v = localStorage.getItem("fmp-awake"); } catch (e) {} return v ? v === "1" : isTablet; };
  const awakeSay = (refused) => {                       // the Phone App page says what is really happening
    const on = $("#awake-now"), no = $("#awake-refused");
    if (on) on.hidden = !lock;
    if (no) no.hidden = !!lock || !refused || !awakeWanted();
  };
  async function awake() {
    if (!("wakeLock" in navigator) || asking || document.hidden) return;
    if (!awakeWanted()) { const l = lock; lock = null; l?.release().catch(() => {}); awakeSay(); return; }
    if (lock) return;
    asking = true;
    try { const l = lock = await navigator.wakeLock.request("screen"); l.addEventListener("release", () => { if (lock === l) lock = null; awakeSay(); }); awakeSay(); }
    catch (e) { lock = null; awakeSay(true); }              // battery saver, or a browser that wants a tap first: tried again below
    asking = false;
    if (!awakeWanted()) awake();            // switched off while the browser was still answering
  }
  awake();
  document.addEventListener("visibilitychange", awake);
  document.addEventListener("click", awake);
  setInterval(awake, 30000);
  document.addEventListener("DOMContentLoaded", () => {
    const box = $("#awake-on");
    if (!box) return;
    if (!("wakeLock" in navigator)) { box.disabled = true; $("#awake-no").hidden = false; return; }
    box.checked = awakeWanted();
    awakeSay(); awake();
    box.addEventListener("change", () => { try { localStorage.setItem("fmp-awake", box.checked ? "1" : "0"); } catch (e) {} awake(); });
  });

  let installEvt = null;
  addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault(); installEvt = e;
    const r = $("#pwa-ready"); if (r) r.hidden = false;
    const cb = $("#pwa-chrome-box"); if (cb) cb.hidden = true;
  });
  addEventListener("appinstalled", () => { installEvt = null; const r = $("#pwa-ready"); if (r) r.hidden = true; });

  const b64u = (s) => { const p = "=".repeat((4 - (s.length % 4)) % 4); const raw = atob((s + p).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0)); };
  const postJSON = (url, obj) => fetch(url, { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF": FMP.csrf }, body: JSON.stringify(obj) })
    .then((r) => r.json().catch(() => ({})).then((d) => (r.ok ? d : Promise.reject(d.error || "Error " + r.status))));

  document.addEventListener("DOMContentLoaded", () => {
    const mode = $("#pwa-mode");
    if (mode) {
      const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
      mode.textContent = standalone ? "installed" : (window.isSecureContext ? "in the browser" : "can't install here");
      mode.className = "right badge " + (standalone ? "ok" : (window.isSecureContext ? "info" : "warn"));
      const untrusted = () => {
        if (standalone) return;
        mode.textContent = "certificate not trusted"; mode.className = "right badge warn";
        const u = $("#pwa-untrusted"); if (u) u.hidden = false;
        const st = $("#push-state"), msg = $("#push-msg");
        if (st) { st.textContent = "not here"; st.className = "right badge warn"; }
        if (msg) msg.textContent = "This device doesn't trust the connection yet. Install the phone certificate below, then open this page again.";
      };
      if (swFailed) untrusted(); else document.addEventListener("fmp-sw-failed", untrusted);
    }
    // Android: a page opened from a QR scan lives in the camera's mini browser (no Install option there).
    // If Chrome hasn't offered to install after a moment, offer to reopen this page in Chrome, signed in.
    const cbox = $("#pwa-chrome-box");
    if (cbox && /Android/i.test(navigator.userAgent) && window.isSecureContext &&
        !(matchMedia("(display-mode: standalone)").matches || navigator.standalone === true)) {
      setTimeout(() => { if (!installEvt) cbox.hidden = false; }, 2500);
      const cbtn = $("#pwa-chrome"), cmsg = $("#pwa-chrome-msg");
      cbtn.addEventListener("click", () => {
        cbtn.disabled = true; cmsg.textContent = "Opening Chrome…";
        postJSON("/tablet/handoff", {}).then((d) => {
          const back = encodeURIComponent(location.origin + "/app");
          location.href = "intent://" + location.host + d.path +
            "#Intent;scheme=https;package=com.android.chrome;S.browser_fallback_url=" + back + ";end";
          setTimeout(() => { cbtn.disabled = false; cmsg.textContent = "If Chrome didn't open, open Chrome yourself and go to " + location.origin + "/app"; }, 4000);
        }).catch((e) => { cbtn.disabled = false; cmsg.textContent = String(e); });
      });
    }
    const inst = $("#pwa-install");
    if (inst) inst.addEventListener("click", () => {
      if (!installEvt) return;
      installEvt.prompt();
      installEvt.userChoice.finally(() => { installEvt = null; const r = $("#pwa-ready"); if (r) r.hidden = true; });
    });

    const on = $("#push-on"), off = $("#push-off"), st = $("#push-state"), msg = $("#push-msg");
    if (!on) return;
    const say = (badge, cls, text) => { if (st) { st.textContent = badge; st.className = "right badge " + cls; } if (text && msg) msg.textContent = text; };
    if (!window.isSecureContext || !("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
      say("not here", "warn", isIOS && window.isSecureContext && !navigator.standalone
        ? "On iPhone and iPad, notifications only work from the home-screen icon: add it to the home screen first (Share → Add to Home Screen), then open it from there."
        : "This browser or connection can't get notifications. Open this page over a trusted connection (see the phone certificate below), in Chrome, Edge, Firefox or Safari.");
      return;
    }
    if (Notification.permission === "denied") {
      say("blocked", "bad", "Notifications are blocked for this site. Allow them in the browser's site settings, then reload this page.");
      return;
    }
    let reg = null;
    const show = (sub) => {
      on.hidden = !!sub; off.hidden = !sub; on.disabled = false;
      say(sub ? "on" : "off", sub ? "ok" : "", null);
    };
    navigator.serviceWorker.ready.then((r) => { reg = r; return r.pushManager.getSubscription(); })
      .then((sub) => {
        show(sub);
        // the company's key changed (or this device was removed here): sign this device up again quietly
        if (sub) postJSON("/api/push/subscribe", sub.toJSON()).catch(() => {});
      })
      .catch(() => say("not ready", "warn", "The app's background worker didn't start. Reload the page and try again."));
    on.addEventListener("click", async () => {
      on.disabled = true;
      try {
        if (!reg) reg = await navigator.serviceWorker.ready;
        const perm = await Notification.requestPermission();
        if (perm !== "granted") { say("blocked", "bad", "Notifications weren't allowed. You can allow them in the browser's site settings."); on.disabled = false; return; }
        const k = await FMP.get("/api/push/key");
        let sub = await reg.pushManager.getSubscription();
        if (sub) {
          const cur = sub.options && sub.options.applicationServerKey;
          const same = cur && btoa(String.fromCharCode(...new Uint8Array(cur))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "") === k.key;
          if (!same) { await sub.unsubscribe(); sub = null; }
        }
        if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64u(k.key) });
        await postJSON("/api/push/subscribe", sub.toJSON());
        say("on", "ok", "Notifications are on for this device. Use \"Send a test\" to check one arrives.");
        setTimeout(() => location.reload(), 900);
      } catch (err) {
        on.disabled = false;
        say("off", "", "Couldn't turn notifications on: " + (typeof err === "string" ? err : (err && err.message) || "unknown error") + ".");
      }
    });
    off.addEventListener("click", async () => {
      off.disabled = true;
      try {
        const sub = reg && await reg.pushManager.getSubscription();
        if (sub) { await postJSON("/api/push/unsubscribe", { endpoint: sub.endpoint }).catch(() => {}); await sub.unsubscribe(); }
        location.reload();
      } catch (err) { off.disabled = false; say("on", "ok", "Couldn't turn them off - reload the page and try again."); }
    });
  });

  // ---------- SVG charts ----------
  const NS = "http://www.w3.org/2000/svg";
  const el = (tag, attrs, parent) => { const n = document.createElementNS(NS, tag); for (const k in attrs) n.setAttribute(k, attrs[k]); parent && parent.appendChild(n); return n; };
  const nice = (v) => { if (v <= 0) return 1; const p = Math.pow(10, Math.floor(Math.log10(v))); const f = v / p; return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p; };
  const short = (v) => Math.abs(v) >= 1e6 ? (v / 1e6).toFixed(1) + "M" : Math.abs(v) >= 1e3 ? (v / 1e3).toFixed(v >= 1e4 ? 0 : 1) + "k" : String(Math.round(v));

  /** FMP.chart(container, {labels, series:[{name, color, values, type:'bar'|'line'}], prefix, dec}) - dec: decimals
   *  for small values such as pay per mile; inset: px kept free at both ends, so the first and last bars fit */
  FMP.chart = function (box, opt) {
    box.innerHTML = "";
    const num = (v) => opt.dec ? Number(v).toFixed(opt.dec) : Math.round(v).toLocaleString();
    const W = box.clientWidth || 600, H = box.clientHeight || 220, L = 48, R = 10, T = 10, B = 26;
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", preserveAspectRatio: "none" }, box);
    const labels = opt.labels || [];
    const all = opt.series.flatMap((s) => s.values);
    if (!labels.length) { const t = el("text", { x: W / 2, y: H / 2, "text-anchor": "middle" }, svg); t.textContent = "No data yet"; return; }
    const max = nice(Math.max(1, ...all) * 1.05), n = labels.length;
    const lo = Math.min(0, ...all), min = lo < 0 ? -nice(-lo * 1.05) : 0;    // below zero too (a balance that dips)
    const pad = opt.inset || 0;
    const x = (i) => L + (n === 1 ? (W - L - R) / 2 : pad + (i * (W - L - R - 2 * pad)) / (n - 1));
    const y = (v) => T + (H - T - B) * (1 - (v - min) / (max - min));
    for (let k = 0; k <= 4; k++) {
      const v = min + ((max - min) * k) / 4, yy = y(v);
      el("line", { x1: L, x2: W - R, y1: yy, y2: yy, class: "grid-line" }, svg);
      const t = el("text", { x: L - 6, y: yy + 4, "text-anchor": "end" }, svg); t.textContent = (opt.prefix || "") + (opt.dec && max < 100 ? Number(v).toFixed(max < 10 ? opt.dec : 0) : short(v));
    }
    if (min < 0) el("line", { x1: L, x2: W - R, y1: y(0), y2: y(0), class: "grid-line", style: "stroke-width:1.5;opacity:.9" }, svg);
    const step = Math.ceil(n / Math.max(1, Math.floor((W - L) / 70)));
    labels.forEach((lb, i) => { if (i % step) return; const t = el("text", { x: x(i), y: H - 8, "text-anchor": "middle" }, svg); t.textContent = lb; });
    const bars = opt.series.filter((s) => s.type !== "line");
    const bw = Math.max(3, Math.min(28, ((W - L - R) / n) * 0.7 / Math.max(1, bars.length)));
    bars.forEach((s, si) => s.values.forEach((v, i) => {
      const xx = x(i) - (bw * bars.length) / 2 + si * bw;
      const r = el("rect", { x: xx, y: Math.min(y(v), y(0)), width: bw - 1, height: Math.abs(y(0) - y(v)), rx: 2, fill: s.color }, svg);
      el("title", {}, r).textContent = `${labels[i]} · ${s.name}: ${(opt.prefix || "") + num(v)}`;
    }));
    opt.series.filter((s) => s.type === "line").forEach((s) => {
      const d = s.values.map((v, i) => (i ? "L" : "M") + x(i) + " " + y(v)).join(" ");
      el("path", { d, fill: "none", stroke: s.color, "stroke-width": 2.5, "stroke-linejoin": "round" }, svg);
      s.values.forEach((v, i) => { const c = el("circle", { cx: x(i), cy: y(v), r: 3, fill: s.color }, svg); el("title", {}, c).textContent = `${labels[i]} · ${s.name}: ${(opt.prefix || "") + num(v)}`; });
    });
  };

  /** Donut: FMP.donut(container, [{label, value, color}]) */
  FMP.donut = function (box, items) {
    box.innerHTML = "";
    const total = items.reduce((a, b) => a + b.value, 0);
    const svg = el("svg", { viewBox: "0 0 120 120", width: 150, height: 150 }, box);
    if (!total) { const t = el("text", { x: 60, y: 64, "text-anchor": "middle" }, svg); t.textContent = "—"; return; }
    let a0 = -Math.PI / 2;
    items.forEach((it) => {
      const a1 = a0 + (it.value / total) * Math.PI * 2;
      const large = a1 - a0 > Math.PI ? 1 : 0, r = 52, ri = 34;
      const p = (a, rr) => `${60 + rr * Math.cos(a)} ${60 + rr * Math.sin(a)}`;
      const d = it.value === total ? `M ${p(0, r)} A ${r} ${r} 0 1 1 ${p(Math.PI * 1.999, r)} L ${p(Math.PI * 1.999, ri)} A ${ri} ${ri} 0 1 0 ${p(0, ri)} Z`
        : `M ${p(a0, r)} A ${r} ${r} 0 ${large} 1 ${p(a1, r)} L ${p(a1, ri)} A ${ri} ${ri} 0 ${large} 0 ${p(a0, ri)} Z`;
      const path = el("path", { d, fill: it.color }, svg);
      el("title", {}, path).textContent = `${it.label}: ${Math.round(it.value).toLocaleString()}`;
      a0 = a1;
    });
  };

  // ---------- world map canvas (pan/zoom, trails, markers) ----------
  FMP.WorldMap = function (canvas) {
    const ctx = canvas.getContext("2d");
    const st = { cx: 0, cz: 0, scale: 0.004, trails: [], markers: [], follow: null, userMoved: false, bg: null };
    let drag = null;
    const resize = () => { const r = canvas.getBoundingClientRect(); canvas.width = r.width * devicePixelRatio; canvas.height = r.height * devicePixelRatio; draw(); };
    const toScreen = (x, z) => [(x - st.cx) * st.scale * devicePixelRatio + canvas.width / 2, (z - st.cz) * st.scale * devicePixelRatio + canvas.height / 2];
    function grid() {
      const step = Math.pow(10, Math.ceil(Math.log10(80 / st.scale)));
      ctx.strokeStyle = "rgba(143,168,204,.08)"; ctx.lineWidth = 1;
      const w = canvas.width / devicePixelRatio / st.scale, h = canvas.height / devicePixelRatio / st.scale;
      for (let gx = Math.floor((st.cx - w) / step) * step; gx < st.cx + w; gx += step) { const [sx] = toScreen(gx, 0); ctx.beginPath(); ctx.moveTo(sx, 0); ctx.lineTo(sx, canvas.height); ctx.stroke(); }
      for (let gz = Math.floor((st.cz - h) / step) * step; gz < st.cz + h; gz += step) { const [, sy] = toScreen(0, gz); ctx.beginPath(); ctx.moveTo(0, sy); ctx.lineTo(canvas.width, sy); ctx.stroke(); }
    }
    // real-geography background: borders, region names, cities; plus roads and places learned from driving
    function background() {
      const b = st.bg;
      if (!b) return;
      const dpr = devicePixelRatio, W = canvas.width, H = canvas.height;
      const path = (ln) => { for (let i = 0; i < ln.length; i += 2) { const [sx, sy] = toScreen(ln[i], ln[i + 1]); i ? ctx.lineTo(sx, sy) : ctx.moveTo(sx, sy); } };
      ctx.lineJoin = "round"; ctx.lineCap = "round";
      ctx.strokeStyle = "rgba(143,168,204,.42)"; ctx.lineWidth = dpr;
      ctx.beginPath(); (b.lines || []).forEach(path); ctx.stroke();
      ctx.textAlign = "center"; ctx.fillStyle = "rgba(143,168,204,.28)";
      ctx.font = `700 ${Math.max(9, Math.min(26, st.scale * 3600)) * dpr}px Segoe UI, sans-serif`;
      if (st.scale > 0.0016) (b.regions || []).forEach((r) => {
        const [sx, sy] = toScreen(r.p[0], r.p[1]);
        if (sx > 0 && sy > 0 && sx < W && sy < H) ctx.fillText(r.n.toUpperCase(), sx, sy);
      });
      (b.areas || []).forEach((a) => {                       // world events: a colored circle over each area
        const [sx, sy] = toScreen(a.x, a.z), r = Math.max(14, a.r * st.scale) * dpr;
        if (sx < -r || sy < -r || sx > W + r || sy > H + r) return;
        ctx.fillStyle = `rgba(${a.color},.2)`; ctx.strokeStyle = `rgba(${a.color},.85)`; ctx.lineWidth = 1.5 * dpr;
        ctx.beginPath(); ctx.arc(sx, sy, r, 0, 7); ctx.fill(); ctx.stroke();
      });
      if (b.fuel && Object.keys(b.fuel).length) {           // diesel price layer: a price tag per state / country
        const vals = Object.values(b.fuel), lo = Math.min(...vals), hi = Math.max(...vals);
        ctx.font = `700 ${10.5 * dpr}px Segoe UI, sans-serif`; ctx.textAlign = "center";
        (b.regions || []).forEach((r) => {
          const p = b.fuel[r.n];
          if (p == null) return;
          const [sx, sy0] = toScreen(r.p[0], r.p[1]), sy = sy0 + 16 * dpr;
          if (sx < -40 || sy < -20 || sx > W + 40 || sy > H + 20) return;
          const f = hi > lo ? (p - lo) / (hi - lo) : 0.5;
          const txt = FMP.cur + FMP.priceVal(p).toFixed(2);
          const w = ctx.measureText(txt).width + 10 * dpr, h = 16 * dpr;
          ctx.fillStyle = `hsl(${Math.round(125 * (1 - f))},62%,36%)`;
          ctx.beginPath(); ctx.roundRect ? ctx.roundRect(sx - w / 2, sy - h / 2, w, h, 8 * dpr) : ctx.rect(sx - w / 2, sy - h / 2, w, h); ctx.fill();
          ctx.fillStyle = "#fff"; ctx.fillText(txt, sx, sy + 3.5 * dpr);
        });
      }
      ctx.strokeStyle = "#e0a23a"; ctx.lineWidth = Math.max(1.5, Math.min(6, st.scale * 500)) * dpr; ctx.globalAlpha = 0.9;
      ctx.beginPath(); (b.roads || []).forEach(path); ctx.stroke(); ctx.globalAlpha = 1;
      ctx.textAlign = "left";
      const learned = new Set((b.places || []).map((p) => p.n.toLowerCase()));
      const fs = 11 * dpr;
      (b.cities || []).forEach((c) => {
        if (learned.has(c.n.toLowerCase())) return;
        if (!(c.s === 1 || (c.s === 2 && st.scale > 0.006) || (c.s === 3 && st.scale > 0.012))) return;
        const [sx, sy] = toScreen(c.p[0], c.p[1]);
        if (sx < -20 || sy < -20 || sx > W + 20 || sy > H + 20) return;
        ctx.strokeStyle = "rgba(200,214,236,.75)"; ctx.lineWidth = 1.5 * dpr;
        ctx.beginPath(); ctx.arc(sx, sy, 3 * dpr, 0, 7); ctx.stroke();
        ctx.font = `${c.s === 1 ? 600 : 400} ${fs}px Segoe UI, sans-serif`; ctx.fillStyle = "rgba(200,214,236,.8)";
        ctx.fillText(c.n, sx + 7 * dpr, sy + 4 * dpr);
      });
      (b.places || []).forEach((p) => {
        if (st.scale < 0.0022 && p.visits < 3) return;
        const [sx, sy] = toScreen(p.x, p.z);
        if (sx < -20 || sy < -20 || sx > W + 20 || sy > H + 20) return;
        ctx.fillStyle = "#e23552"; ctx.strokeStyle = "#fff"; ctx.lineWidth = 1.5 * dpr;
        ctx.beginPath(); ctx.arc(sx, sy, 4.5 * dpr, 0, 7); ctx.fill(); ctx.stroke();
        ctx.font = `700 ${fs}px Segoe UI, sans-serif`; ctx.fillStyle = "#fff";
        ctx.fillText(p.n, sx + 8 * dpr, sy + 4 * dpr);
      });
      ctx.textAlign = "center"; ctx.font = `700 ${13 * dpr}px Segoe UI, sans-serif`;
      (b.areas || []).forEach((a) => {                       // their names, over the cities'
        const [sx, sy] = toScreen(a.x, a.z), y = sy - Math.max(14, a.r * st.scale) * dpr - 5 * dpr;
        ctx.strokeStyle = "rgba(6,12,28,.9)"; ctx.lineWidth = 4 * dpr; ctx.strokeText(a.text, sx, y);
        ctx.fillStyle = "#fff"; ctx.fillText(a.text, sx, y);
      });
      ctx.textAlign = "left";
    }
    function draw() {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      grid();
      background();
      st.trails.forEach((t) => {
        const labels = () => (t.labels || []).forEach((l) => {
          const [lx, ly] = toScreen(l.x, l.z);
          ctx.fillStyle = l.color || "#fff"; ctx.beginPath(); ctx.arc(lx, ly, (l.r || 4) * devicePixelRatio, 0, 7); ctx.fill();
          ctx.font = `${600} ${12 * devicePixelRatio}px Segoe UI, sans-serif`;
          ctx.fillText(l.text || "", lx + 8 * devicePixelRatio, ly - 6 * devicePixelRatio);
        });
        if (t.points.length < 2) { labels(); return; }
        ctx.strokeStyle = t.color || "#e23552"; ctx.lineWidth = 3 * devicePixelRatio; ctx.lineJoin = "round"; ctx.globalAlpha = 0.85;
        if (t.dash) ctx.setLineDash([8 * devicePixelRatio, 6 * devicePixelRatio]);
        ctx.beginPath(); t.points.forEach((p, i) => { const [sx, sy] = toScreen(p.x, p.z); i ? ctx.lineTo(sx, sy) : ctx.moveTo(sx, sy); }); ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        labels();
        const [s0x, s0y] = toScreen(t.points[0].x, t.points[0].z);
        ctx.fillStyle = "#2fb67c"; ctx.beginPath(); ctx.arc(s0x, s0y, 5 * devicePixelRatio, 0, 7); ctx.fill();
      });
      st.markers.forEach((m) => {
        const [sx, sy] = toScreen(m.x, m.z);
        const ang = -(m.heading || 0) * Math.PI * 2;
        ctx.save(); ctx.translate(sx, sy); ctx.rotate(ang);
        ctx.fillStyle = m.color || "#c8102e"; ctx.strokeStyle = "#fff"; ctx.lineWidth = 2 * devicePixelRatio;
        const s = 9 * devicePixelRatio;
        ctx.beginPath(); ctx.moveTo(0, -s * 1.4); ctx.lineTo(s, s); ctx.lineTo(0, s * 0.45); ctx.lineTo(-s, s); ctx.closePath(); ctx.fill(); ctx.stroke();
        ctx.restore();
        ctx.font = `${600} ${12 * devicePixelRatio}px Segoe UI, sans-serif`; ctx.fillStyle = "#fff";
        ctx.fillText(m.label || "", sx + 14 * devicePixelRatio, sy + 4 * devicePixelRatio);
      });
    }
    // what to show when nobody is driving: the roads driven so far, or else the whole region
    function bgPoints() {
      const b = st.bg || {}, out = [];
      (b.roads || []).forEach((ln) => { for (let i = 0; i < ln.length; i += 2) out.push({ x: ln[i], z: ln[i + 1] }); });
      (b.places || []).forEach((p) => out.push({ x: p.x, z: p.z }));
      if (out.length > 1) return out;
      return (b.cities || []).map((c) => ({ x: c.p[0], z: c.p[1] }));
    }
    function fit(points) {
      if (!points.length) return;
      const xs = points.map((p) => p.x), zs = points.map((p) => p.z);
      const minx = Math.min(...xs), maxx = Math.max(...xs), minz = Math.min(...zs), maxz = Math.max(...zs);
      st.cx = (minx + maxx) / 2; st.cz = (minz + maxz) / 2;
      const r = canvas.getBoundingClientRect();
      st.scale = Math.min(0.05, 0.8 * Math.min(r.width / Math.max(500, maxx - minx), r.height / Math.max(500, maxz - minz)));
      draw();
    }
    canvas.addEventListener("wheel", (e) => { e.preventDefault(); st.userMoved = true; st.scale *= e.deltaY < 0 ? 1.2 : 1 / 1.2; st.scale = Math.max(1e-5, Math.min(2, st.scale)); draw(); }, { passive: false });
    canvas.addEventListener("pointerdown", (e) => { drag = { x: e.clientX, y: e.clientY, cx: st.cx, cz: st.cz }; st.follow = null; st.userMoved = true; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener("pointermove", (e) => { if (!drag) return; st.cx = drag.cx - (e.clientX - drag.x) / st.scale; st.cz = drag.cz - (e.clientY - drag.y) / st.scale; draw(); });
    canvas.addEventListener("pointerup", () => (drag = null));
    window.addEventListener("resize", resize);
    resize();
    return {
      st, draw, fit,
      set(trails, markers) {
        st.trails = trails; st.markers = markers;
        if (!st.userMoved && !st.follow) {
          let pts = trails.flatMap((t) => t.points).concat(markers);
          if (!pts.length && st.bg) pts = bgPoints();
          if (pts.length) fit(pts);
        }
        if (st.follow) { const m = markers.find((k) => k.id === st.follow); if (m) { st.cx = m.x; st.cz = m.z; } }
        draw();
      },
      focus(id) { st.follow = id; const m = st.markers.find((k) => k.id === id); if (m) { st.cx = m.x; st.cz = m.z; st.scale = Math.max(st.scale, 0.02); draw(); } },
      background(b) { st.bg = b; if (!st.userMoved && !st.follow && !st.markers.length) { const p = bgPoints(); if (p.length) fit(p); } draw(); },
      centre(x, z) { st.userMoved = true; st.follow = null; st.cx = x; st.cz = z; st.scale = Math.max(st.scale, 0.01); draw(); },
      overview() { st.userMoved = true; st.follow = null; const p = (st.bg && st.bg.cities || []).map((c) => ({ x: c.p[0], z: c.p[1] })); if (p.length) fit(p); },
      refit() { st.userMoved = false; st.follow = null; if (!st.markers.length && !st.trails.length && st.bg) return fit(bgPoints()); fit(st.trails.flatMap((t) => t.points).concat(st.markers)); },
    };
  };
})();
