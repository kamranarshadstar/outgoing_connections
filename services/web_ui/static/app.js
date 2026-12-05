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
