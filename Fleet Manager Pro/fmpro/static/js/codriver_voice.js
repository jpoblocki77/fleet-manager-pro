// Co-driver spoken alerts: the speed limit when it changes, low fuel (20%, 10%), a rest break coming up (30 and
// 10 minutes) and cargo damage going up by 1% or more. Off until the driver taps "Voice on" (browsers only let a page
// speak after a tap). Each alert is said once per crossing, at least 10 seconds apart, and never while offline.
(function () {
  "use strict";
  const GAP_MS = 10000, STALE_MS = 30000;
  const synth = window.speechSynthesis;
  const btn = document.getElementById("cd-voice"), vol = document.getElementById("cd-vol");
  let on = false, volume = 1;
  try { on = localStorage.getItem("fmp-voice") === "1"; volume = parseFloat(localStorage.getItem("fmp-voice-vol") || "1"); } catch (e) {}
  if (!(volume >= 0 && volume <= 1)) volume = 1;

  const st = { limit: undefined, fuel: { 20: true, 10: true }, rest: { 30: true, 10: true }, dmg: null };
  let queue = [], last = 0;
  const spoken = [];                         // what was said, newest last (for checking in the browser)
  const now = () => (window.FMPVoice && window.FMPVoice._now ? window.FMPVoice._now() : Date.now());

  function pickVoice() {
    const want = (document.documentElement.lang || navigator.language || "en").toLowerCase().slice(0, 2);
    const vs = synth ? synth.getVoices() : [];
    return vs.find((v) => v.lang.toLowerCase().startsWith(want) && v.localService) || vs.find((v) => v.lang.toLowerCase().startsWith(want))
      || vs.find((v) => v.lang.toLowerCase().startsWith("en")) || null;
  }
  function speak(text) {
    spoken.push(text);
    if (spoken.length > 50) spoken.shift();
    if (!synth) return;
    const u = new SpeechSynthesisUtterance(text);
    const v = pickVoice();
    if (v) { u.voice = v; u.lang = v.lang; }
    u.volume = volume;
    synth.speak(u);
  }
  function add(key, text) {                  // a newer line of the same kind replaces a waiting one
    queue = queue.filter((q) => q.key !== key);
    queue.push({ key, text, t: now() });
  }
  function flush() {
    const t = now();
    queue = queue.filter((q) => t - q.t < STALE_MS);
    if (!queue.length || t - last < GAP_MS) return;
    last = t;
    speak(queue.shift().text);
  }
  // below a threshold: say it once (only the lowest one crossed), and again only after going back above it
  function thresholds(arm, value, rearm, line) {
    if (value == null) return;
    const ts = Object.keys(arm).map(Number).sort((a, b) => a - b);
    let said = false;
    ts.forEach((t) => {
      if (value < t && arm[t]) {
        arm[t] = false;
        if (!said) { said = true; line(t); }
      } else if (value >= t + rearm) arm[t] = true;
    });
  }

  function frame(d) {
    if (!d || !d.online || !d.say) { queue = []; return; }
    const s = d.say;
    if (s.limit != null) {
      if (st.limit !== undefined && s.limit !== st.limit) add("limit", "Speed limit " + s.limit);
      st.limit = s.limit;
    }
    thresholds(st.fuel, s.fuel_pct, 2, () => add("fuel", "Fuel at " + Math.round(s.fuel_pct) + " percent"));
    thresholds(st.rest, s.rest_due_min, 5, (t) => add("rest", s.rest_due_min <= 0 ? "Rest break due now"
      : "Rest break due in " + s.rest_due_min + (s.rest_due_min === 1 ? " minute" : " minutes")));
    if (s.damage_pct == null) st.dmg = null;
    else if (st.dmg == null) st.dmg = s.damage_pct;
    else if (s.damage_pct >= st.dmg + 1) {
      st.dmg = s.damage_pct;
      add("damage", "Cargo damage " + Math.round(s.damage_pct) + " percent");
    }
    if (on) flush(); else queue = [];
  }

  function show() {
    if (!btn) return;
    btn.textContent = on ? "Voice on" : "Voice off";
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.classList.toggle("on", on);
    if (vol) { vol.hidden = !on; vol.value = String(volume); }
  }
  if (btn) {
    if (!synth) { btn.hidden = true; on = false; }
    btn.addEventListener("click", () => {
      on = !on;
      try { localStorage.setItem("fmp-voice", on ? "1" : "0"); } catch (e) {}
      show();
      if (on) { last = now(); speak("Voice on"); } else if (synth) synth.cancel();
    });
  }
  if (vol) vol.addEventListener("input", () => {
    volume = parseFloat(vol.value);
    try { localStorage.setItem("fmp-voice-vol", String(volume)); } catch (e) {}
  });
  show();
  if (on && synth) {   // switched on last time: the browser still wants one tap on the page before it speaks
    const unlock = () => { synth.speak(new SpeechSynthesisUtterance("")); document.removeEventListener("pointerdown", unlock); };
    document.addEventListener("pointerdown", unlock);
  }
  window.FMPVoice = { frame, spoken, _now: null, _state: st,
    _set(v) { on = !!v; show(); }, _reset() { queue = []; last = 0; spoken.length = 0; st.limit = undefined; st.dmg = null;
      st.fuel = { 20: true, 10: true }; st.rest = { 30: true, 10: true }; } };
})();
