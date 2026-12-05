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

// GeoIP update: show progress inline in the dashboard card while geoip-updater
// works (requested -> checking -> downloading NN% -> verifying -> installed),
// then reload once so the table shows the new versions.
(() => {
  const panel = document.getElementById("geoip-live");
  if (!panel) return;
  const busy = (state) => state === "requested" || state === "running";
  if (!busy(panel.dataset.state)) return;
  const button = document.getElementById("geoip-button");
  const msg = panel.querySelector(".msg");
  const list = panel.querySelector(".geoip-steps");
  const draw = (data) => {
    panel.className = "geoip-live " + data.state;
    msg.textContent = data.message || "";
    list.replaceChildren(...(data.sources || []).map((s) => {
      const li = document.createElement("li");
      li.className = "st-" + s.status.replace(/ /g, "-");
      const name = document.createElement("span");
      name.className = "step-name";
      name.textContent = s.name;
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = s.status;
      li.append(name, badge);
      if (s.detail) {
        const detail = document.createElement("span");
        detail.className = "muted small step-detail";
        detail.textContent = s.detail;
        li.append(" ", detail);
      }
      return li;
    }));
  };
  const tick = async () => {
    try {
      const res = await fetch("/api/geoip-status", { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) return;
      const data = await res.json();
      if (busy(data.state)) {
        draw(data);
        setTimeout(tick, 1000);
      } else {
        if (button) button.textContent = "Done";
        // finished: reload without ?geoip=requested to show the new versions
        window.location.replace("/#geoip");
      }
    } catch (_) {
      setTimeout(tick, 3000);
    }
  };
  setTimeout(tick, 1000);
})();
