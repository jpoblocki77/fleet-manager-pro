// Ctrl+K (or /) search: the pages this member can open (read from the sidebar) plus /api/search results.
(function () {
  "use strict";
  const btn = document.getElementById("search-btn"), dlg = document.getElementById("search-dlg");
  if (!btn || !dlg || typeof dlg.showModal !== "function") { if (btn) btn.hidden = true; return; }
  const input = document.getElementById("search-q"), box = document.getElementById("search-res");
  let items = [], sel = 0, timer = null, seq = 0;

  const pages = () => Array.from(document.querySelectorAll(".nav a[href]"))
    .filter((a) => a.getAttribute("href").startsWith("/"))
    .map((a) => ({ group: "Pages", title: a.textContent.replace(/\s+/g, " ").trim(), url: a.getAttribute("href") }));

  function render(list, q) {
    items = list; sel = 0;
    box.replaceChildren();
    if (!list.length) {
      const d = document.createElement("div");
      d.className = "none";
      d.textContent = q.length < 2 ? "Type at least 2 letters." : "Nothing found for “" + q + "”.";
      box.append(d);
      return;
    }
    let grp = null;
    list.forEach((it, i) => {
      if (it.group !== grp) {
        grp = it.group;
        const h = document.createElement("div");
        h.className = "grp"; h.textContent = grp;
        box.append(h);
      }
      const a = document.createElement("a");
      a.href = it.url; a.setAttribute("role", "option"); a.dataset.i = i;
      a.textContent = it.title;
      if (it.sub) { const s = document.createElement("span"); s.className = "sub"; s.textContent = it.sub; a.append(s); }
      a.addEventListener("mousemove", () => mark(i));
      box.append(a);
    });
    mark(0);
  }
  function mark(i) {
    sel = Math.max(0, Math.min(items.length - 1, i));
    box.querySelectorAll("a").forEach((a) => {
      const on = +a.dataset.i === sel;
      a.classList.toggle("sel", on); a.setAttribute("aria-selected", on ? "true" : "false");
      if (on) a.scrollIntoView({ block: "nearest" });
    });
  }
  function run() {
    const q = input.value.trim(), n = ++seq;
    const lq = q.toLowerCase();
    const pg = q.length >= 2 ? pages().filter((p) => p.title.toLowerCase().includes(lq)).slice(0, 6) : [];
    if (q.length < 2) { render([], q); return; }
    render(pg, q);
    fetch("/api/search?q=" + encodeURIComponent(q), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then((r) => r.ok ? r.json() : { results: [] })
      .then((d) => { if (n === seq) render(pg.concat(d.results || []), q); })
      .catch(() => {});
  }
  function open() {
    if (dlg.open) return;
    dlg.showModal();
    input.value = ""; render([], "");
    input.focus();
  }
  btn.addEventListener("click", open);
  input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, 150); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); mark(sel + 1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); mark(sel - 1); }
    else if (e.key === "Enter") { e.preventDefault(); if (items[sel]) location.href = items[sel].url; }
  });
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
  document.addEventListener("keydown", (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable;
    if ((e.key === "k" || e.key === "K") && (e.ctrlKey || e.metaKey)) { e.preventDefault(); open(); }
    else if (e.key === "/" && !typing && !dlg.open) { e.preventDefault(); open(); }
  });
})();
