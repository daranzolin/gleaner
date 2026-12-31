// Small progressive enhancements; every page works without JS.
(function () {
  // Cmd/Ctrl+Enter submits the form a textarea belongs to.
  document.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && e.target.tagName === "TEXTAREA") {
      e.preventDefault();
      e.target.form && e.target.form.requestSubmit();
    }
  });

  // Confirm destructive actions (whole forms, or single submit buttons).
  document.querySelectorAll("form[data-confirm]").forEach((f) =>
    f.addEventListener("submit", (e) => {
      if (!confirm(f.dataset.confirm)) e.preventDefault();
    })
  );
  document.querySelectorAll("button[data-confirm]").forEach((b) =>
    b.addEventListener("click", (e) => {
      if (!confirm(b.dataset.confirm)) e.preventDefault();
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

  // Settings: show only the selected backend's options.
  const sel = document.getElementById("agent_backend");
  if (sel) {
    const sync = () =>
      document.querySelectorAll(".backend-opts").forEach((fs) => {
        fs.hidden = fs.dataset.backend !== sel.value;
      });
    sel.addEventListener("change", sync);
    sync();
  }

  // ---- plan approval ------------------------------------------------------
  const decide = document.getElementById("decide");
  if (decide) {
    const btn = document.getElementById("approve-btn");
    const boxes = [...decide.querySelectorAll('input[name="approve"]')];
    const sync = () => {
      const n = boxes.filter((b) => b.checked).length;
      btn.textContent = n ? `Approve ${n} action${n === 1 ? "" : "s"}` : "Approve none";
      btn.title = n ? "" : "Declines every action; notes are marked as not actioned";
    };
    boxes.forEach((b) => b.addEventListener("change", sync));
    sync();

    // Show the decision at once, and stop a second click from resubmitting.
    decide.addEventListener("submit", (e) => {
      if (e.defaultPrevented) return; // e.g. the discard confirm was cancelled
      const clicked = e.submitter;
      decide.querySelectorAll("button").forEach((b) => (b.disabled = true));
      if (clicked) clicked.textContent = clicked === btn ? "Approving…" : "Discarding…";
    });

    // "Use the reviewer's version" fills the edit fields and opens them.
    decide.querySelectorAll(".use-suggestion").forEach((b) =>
      b.addEventListener("click", () => {
        const id = b.dataset.aid;
        const card = document.getElementById(`pa-${id}`);
        const title = decide.querySelector(`[name="title_${id}"]`);
        const body = decide.querySelector(`[name="body_${id}"]`);
        if (b.dataset.title && title) title.value = b.dataset.title;
        if (b.dataset.body && body) body.value = b.dataset.body;
        const box = card.querySelector('input[name="approve"]');
        if (box && !box.checked) { box.checked = true; sync(); }
        card.querySelector("details.pa-more").open = true;
        b.textContent = "Reviewer's version applied";
        b.disabled = true;
      })
    );
  }

  document.querySelectorAll('form[action$="/revise"]').forEach((f) =>
    f.addEventListener("submit", () => {
      const b = f.querySelector("button");
      if (b) { b.disabled = true; b.textContent = "Sending…"; }
    })
  );

  // "Revise…" opens the feedback box.
  document.querySelectorAll("[data-open]").forEach((a) =>
    a.addEventListener("click", (e) => {
      const target = document.getElementById(a.dataset.open);
      if (!target) return;
      e.preventDefault();
      target.open = true;
      target.scrollIntoView({ behavior: "smooth", block: "nearest" });
      const ta = target.querySelector("textarea");
      ta && ta.focus();
    })
  );

  // ---- cross-highlight: a plan action <-> the notes it came from ----------
  const noteEl = (id) => document.querySelector(`.note[data-note="${id}"]`);
  const clear = () => document.querySelectorAll(".hl").forEach((el) => el.classList.remove("hl"));
  document.querySelectorAll(".pa[data-notes]").forEach((card) => {
    const ids = card.dataset.notes.split(",").filter(Boolean);
    const on = () => { clear(); ids.forEach((id) => noteEl(id)?.classList.add("hl")); };
    card.addEventListener("mouseenter", on);
    card.addEventListener("focusin", on);
    card.addEventListener("mouseleave", clear);
  });
  document.querySelectorAll(".note[data-note]").forEach((note) => {
    const id = note.dataset.note;
    note.addEventListener("mouseenter", () => {
      clear();
      document.querySelectorAll(".pa[data-notes]").forEach((card) => {
        if (card.dataset.notes.split(",").includes(id)) card.classList.add("hl");
      });
    });
    note.addEventListener("mouseleave", clear);
  });
  document.querySelectorAll("[data-note-link]").forEach((a) =>
    a.addEventListener("click", () => {
      const n = noteEl(a.dataset.noteLink);
      if (n) { clear(); n.classList.add("hl"); }
    })
  );

  // ---- live updates while Gleaner works ------------------------------------
  // Reload when the stage changes (e.g. planning -> needs your decision),
  // but never while the user is typing.
  const state = document.getElementById("agent-state");
  const busy = ["planning", "reviewing", "executing"];
  if (state && busy.includes(state.dataset.stage)) {
    const start = state.dataset.stage;
    const poll = setInterval(async () => {
      try {
        const s = await (await fetch("/api/status")).json();
        const el = document.activeElement;
        const typing = el && ["TEXTAREA", "INPUT"].includes(el.tagName) && el.value;
        if (s.stage !== start && !typing) {
          clearInterval(poll);
          location.reload();
        }
      } catch (_) { /* server restarting */ }
    }, 3000);
  }
})();
