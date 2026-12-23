// Co-driver screen: polls /api/codriver once a second, keeps the screen awake, offers full screen.
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const grid = $("#cd-grid"), off = $("#cd-off"), status = $("#cd-status"), who = $("#cd-who"), next = $("#cd-next");

  function paint(d) {
    const live = d.online && d.tiles && Object.keys(d.tiles).length;
    grid.hidden = !live;
    off.hidden = !!live;
    status.textContent = live ? (d.on_job ? "On a job" : "Free roam") : "Offline";
    status.className = "cd-status " + (live ? "ok" : "");
    who.textContent = d.driver || "";
    if (!live) return;
    document.querySelectorAll("[data-k]").forEach((el) => {
      const t = d.tiles[el.dataset.k];
      const target = el.classList.contains("tile") ? el.querySelector(".val") : el;
      if (el.classList.contains("tile")) {
        el.hidden = !t && el.dataset.k === "hos.available";
        el.classList.remove("warn", "bad");
        if (t && t.state) el.classList.add(t.state);
      }
      if (!target) return;
      const text = t ? t.text : "—";
      const m = el.classList.contains("big") && /^(-?[\d,.]+)\s+(\S.*)$/.exec(text);
      if (m) {   // the big speed reading: the number large, its unit small under it
        const u = document.createElement("small");
        u.className = "unit";
        u.textContent = m[2];
        target.replaceChildren(document.createTextNode(m[1]), u);
      } else target.textContent = text;
    });
    grid.classList.toggle("over", !!d.over_limit);
    next.hidden = !!d.on_job;
    document.querySelectorAll(".job-only").forEach((el) => { el.hidden = !d.on_job; });
  }

  let busy = false;
  async function poll() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const r = await fetch("/api/codriver", { cache: "no-store", credentials: "same-origin" });
      if (r.status === 401 || r.redirected) { location.href = "/login?next=/codriver"; return; }
      const d = await r.json();
      paint(d);
      if (window.FMPVoice) window.FMPVoice.frame(d);
    } catch (e) {
      if (window.FMPVoice) window.FMPVoice.frame(null);
      status.textContent = "No connection";
      status.className = "cd-status bad";
    } finally { busy = false; }
  }
  poll();
  setInterval(poll, 1000);

  // Keep the screen on (needs https, which the tablet door has); ask again whenever the page comes back.
  let lock = null;
  async function awake() {
    try { if ("wakeLock" in navigator && !document.hidden) lock = await navigator.wakeLock.request("screen"); } catch (e) { lock = null; }
  }
  awake();
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { awake(); poll(); } });

  const full = $("#cd-full");
  if (!document.documentElement.requestFullscreen) full.hidden = true;
  full.addEventListener("click", () => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else document.documentElement.requestFullscreen().catch(() => {});
  });
  document.addEventListener("fullscreenchange", () => {
    full.textContent = document.fullscreenElement ? "Exit full screen" : "Full screen";
  });
})();
