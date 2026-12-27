// The tax calculator on the Income Tax page: the same sums as yearlytax.estimate, worked out while they type.
(() => {
  const f = document.getElementById("it-form"), out = document.getElementById("it-answer");
  if (!f || !out) return;
  const num = (k, most) => Math.min(most, Math.max(0, Number(f.elements[k].value) || 0));
  const r2 = (v) => Math.round((v + Number.EPSILON) * 100) / 100;
  const show = (k, v) => { out.querySelector(`[data-k="${k}"]`).textContent = out.dataset.currency + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); };
  function work() {
    const weeks = Math.floor(num("weeks", 520)), gross = r2(num("earned", 1e9) + num("weekly", 1e8) * weeks);
    const own = r2(gross * num("own_pct", 100) / 100), tax = r2(Math.max(0, gross - own) * Number(out.dataset.rate) / 100);
    show("gross", gross); show("own", own); show("tax", tax); show("left", r2(gross - own - tax));
    show("aside", weeks ? r2(tax / weeks) : tax);
  }
  f.addEventListener("input", work);
  f.addEventListener("submit", (e) => { e.preventDefault(); work(); });
})();
