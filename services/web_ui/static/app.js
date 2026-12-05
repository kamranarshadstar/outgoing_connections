// Progressive enhancement only: every page works without JavaScript.
document.addEventListener("submit", (event) => {
  const message = event.target.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
});

// Show the match-value hint for the selected match type.
document.querySelectorAll("select[data-help-target]").forEach((select) => {
  const hint = document.getElementById(select.dataset.helpTarget);
  const value = select.form && select.form.elements.match_value;
  const update = () => {
    const option = select.selectedOptions[0];
    if (hint && option) hint.textContent = option.dataset.help || "";
    if (value) {
      value.readOnly = select.value === "default";
      if (select.value === "default") value.value = "*";
    }
  };
  select.addEventListener("change", update);
  update();
});

// Live updates: pages that show exported routes or rules (dashboard, rules,
// destinations) check every few seconds whether a new export or a rule change
// happened, and reload. If you are typing in a form, a banner asks instead,
// so nothing you entered is lost.
(() => {
  const initial = document.body.dataset.live;
  if (!initial) return;
  let dirty = false;
  let stopped = false;
  document.addEventListener("input", () => { dirty = true; });
  const banner = document.querySelector(".live-banner");
  const check = async () => {
    if (stopped || document.hidden) return;
    try {
      const res = await fetch("/api/live", { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) { stopped = res.status === 401; return; }
      const { token } = await res.json();
      if (token === initial) return;
      if (dirty) {
        if (banner) banner.hidden = false;
        stopped = true;
      } else {
        window.location.reload();
      }
    } catch (_) { /* network blip: try again next tick */ }
  };
  setInterval(check, 3000);
  document.addEventListener("visibilitychange", check);
})();
