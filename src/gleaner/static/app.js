// Small progressive enhancements; every page works without JS.
(function () {
  // Cmd/Ctrl+Enter submits the capture form (and any edit form).
  document.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && e.target.tagName === "TEXTAREA") {
      e.preventDefault();
      e.target.form && e.target.form.requestSubmit();
    }
  });

  // Confirm destructive actions.
  document.querySelectorAll("form[data-confirm]").forEach((f) =>
    f.addEventListener("submit", (e) => {
      if (!confirm(f.dataset.confirm)) e.preventDefault();
    })
  );

  // Relative timestamps.
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const units = [["day", 86400], ["hour", 3600], ["minute", 60]];
  function rel(el) {
    const t = Date.parse(el.getAttribute("datetime"));
    if (isNaN(t)) return;
    const diff = (t - Date.now()) / 1000;
    for (const [unit, secs] of units) {
      if (Math.abs(diff) >= secs || unit === "minute") {
        el.textContent = rtf.format(Math.round(diff / secs), unit);
        el.title = new Date(t).toLocaleString();
        return;
      }
    }
  }
  const tick = () => document.querySelectorAll("time.rel").forEach(rel);
  tick();
  setInterval(tick, 30000);

  // Show only the selected backend's options on the Settings page.
  const sel = document.getElementById("agent_backend");
  if (sel) {
    const sync = () =>
      document.querySelectorAll(".backend-opts").forEach((fs) => {
        fs.hidden = fs.dataset.backend !== sel.value;
      });
    sel.addEventListener("change", sync);
    sync();
  }

  // While the agent works, poll and reload when it finishes (unless typing).
  const state = document.getElementById("agent-state");
  if (state && state.dataset.running === "true") {
    const poll = setInterval(async () => {
      try {
        const r = await fetch("/api/status");
        const s = await r.json();
        const typing = document.activeElement && ["TEXTAREA", "INPUT"].includes(document.activeElement.tagName)
          && document.activeElement.value;
        if (!s.running && !typing) {
          clearInterval(poll);
          location.reload();
        }
      } catch (_) { /* server restarting */ }
    }, 4000);
  }
})();
