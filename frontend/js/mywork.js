/* ==========================================================================
   frontend/js/mywork.js — "My Work" (/pages/mywork.html)
   Focus top-3, Kanban/List/Calendar of my tasks, timer + timesheets, leave,
   goals/OKRs, notification center + preferences, insights/Ask-AI and
   self-service security (sessions, TOTP prompt, re-consent).
   CSP-strict: event delegation via data-act / data-change / data-form only.
   ========================================================================== */
(function () {
  "use strict";

  let ME = null, SUMMARY = null, TASKS = [], chart = null, timerTick = null;
  const loaded = new Set();
  const st = { view: "kanban", month: null, week: null, quarter: null, notifCat: "" };

  const $ = (s, r) => (r || document).querySelector(s);
  const esc = (s) => escapeHtml(s).replace(/'/g, "&#39;");
  const pad = (n) => String(n).padStart(2, "0");
  const isoDay = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const fmtDate = (iso, opts) => {
    if (!iso) return "—";
    const d = new Date(iso.length === 10 ? iso + "T00:00:00" : iso);
    return isNaN(d) ? esc(iso) : esc(d.toLocaleString(undefined, opts || { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" }));
  };
  const fmtDay = (iso) => fmtDate(iso, { weekday: "short", month: "short", day: "2-digit" });
  const fmtMin = (m) => { m = Math.round(Number(m) || 0); const h = Math.floor(m / 60); return h ? `${h}h ${pad(m % 60)}m` : `${m}m`; };
  const STATUS_CAT = { "Pending": "todo", "In Progress": "progress", "Completed": "done" };
  const canWrite = () => ME && ME.role !== "auditor";
  const tableWrap = (label, inner) => `<div class="mw-table-wrap" role="region" aria-label="${esc(label)}" tabindex="0">${inner}</div>`;
  const jsonOpts = (method, body) => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

  function detailText(d) {
    if (!d) return "";
    if (typeof d.detail === "string") return d.detail;
    if (Array.isArray(d.detail)) return d.detail.map(x => (x && (x.msg || x)) || "").join(" ");
    return "";
  }
  /** apiFetch + step-up fallback (re-verify, retry once) + JSON/error normalisation. */
  async function api(path, opts = {}, raw = false) {
    let res = await apiFetch(path, opts);
    if (res.status === 401 && res.headers.get("X-TM-Step-Up") === "required") {
      if (!(await stepUp())) throw new Error("Re-verification cancelled.");
      res = await apiFetch(path, opts);
    }
    if (raw) {
      if (!res.ok) { const d = await res.json().catch(() => ({})); throw new Error(detailText(d) || `Request failed (${res.status})`); }
      return res;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(detailText(data) || `Request failed (${res.status})`);
    return data;
  }
  async function download(path, fallback) {
    const res = await api(path, {}, true);
    const m = /filename="?([^";]+)"?/i.exec(res.headers.get("Content-Disposition") || "");
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = url; a.download = (m && m[1]) || fallback;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  // ── dialog ─────────────────────────────────────────────────────────────
  let dlgResolve = null, dlgReturn = null;
  function openDialog(html, onSubmit) {
    const wrap = $("#mw-dialog"), card = $("#mw-dialog-card");
    card.innerHTML = html;
    dlgReturn = document.activeElement;
    wrap.hidden = false; wrap.classList.add("open");
    const f = card.querySelector("input, select, textarea, button");
    if (f) f.focus();
    return new Promise(resolve => {
      dlgResolve = resolve;
      const form = card.querySelector("form");
      if (form) form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const btn = form.querySelector("[type=submit]");
        if (btn) btn.disabled = true;
        try { const v = onSubmit ? await onSubmit(form) : true; if (v !== false) closeDialog(v === undefined ? true : v); }
        catch (err) { const box = card.querySelector("[data-dialog-error]"); if (box) box.innerHTML = tmErrorBox("Not saved", err.message); }
        finally { if (btn) btn.disabled = false; }
      });
    });
  }
  function closeDialog(v) {
    const wrap = $("#mw-dialog");
    wrap.classList.remove("open"); wrap.hidden = true; $("#mw-dialog-card").innerHTML = "";
    if (dlgResolve) { const r = dlgResolve; dlgResolve = null; r(v); }
    if (dlgReturn && dlgReturn.focus) dlgReturn.focus();
  }
  document.addEventListener("keydown", (e) => {
    const wrap = $("#mw-dialog");
    if (!wrap || wrap.hidden) return;
    if (e.key === "Escape") { e.preventDefault(); closeDialog(null); return; }
    if (e.key === "Tab") {
      const f = Array.from(wrap.querySelectorAll("button, input, select, textarea, a[href]")).filter(x => !x.disabled);
      if (!f.length) return;
      if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
    }
  });
  const dlgButtons = (ok, danger) => `<div data-dialog-error></div><div class="mw-dialog-actions">
    <button type="button" class="btn btn-ghost btn-sm" data-act="dialog-cancel">Cancel</button>
    <button type="submit" class="btn ${danger ? "btn-danger" : "btn-primary"} btn-sm">${esc(ok)}</button></div>`;
  const confirmDialog = (title, body, ok = "Confirm", danger = false) =>
    openDialog(`<form><h2 id="mw-dialog-title">${esc(title)}</h2><p>${esc(body)}</p>${dlgButtons(ok, danger)}</form>`);
  function textDialog(title, label, ok, opts = {}) {
    return openDialog(`<form><h2 id="mw-dialog-title">${esc(title)}</h2>${opts.intro ? `<p>${esc(opts.intro)}</p>` : ""}
      <div class="mw-form"><div class="mw-field mw-wide"><label for="dlg-text">${esc(label)}</label>
      <textarea id="dlg-text" class="input" name="text" maxlength="2000"${opts.required === false ? "" : " required"}>${esc(opts.value || "")}</textarea></div>
      ${opts.minutes ? `<div class="mw-field"><label for="dlg-min">Minutes spent (optional)</label><input id="dlg-min" class="input" type="number" min="0" max="720" name="minutes"/></div>` : ""}
      </div>${dlgButtons(ok)}</form>`, (f) => ({ text: f.text.value.trim(), minutes: f.minutes ? f.minutes.value : "" }));
  }
  async function stepUp() {
    const m = [];
    if (ME && ME.has_pin) m.push(["pin", "PIN"]);
    if (!m.length) m.push(["password", "Account password"]);
    const v = await openDialog(`<form><h2 id="mw-dialog-title">Confirm it's you</h2><p>This action needs a fresh verification.</p>
      <div class="mw-form"><div class="mw-field"><label for="su-m">Method</label><select id="su-m" class="input" name="method">
      ${m.map(x => `<option value="${x[0]}">${esc(x[1])}</option>`).join("")}</select></div>
      <div class="mw-field"><label for="su-c">PIN or password</label><input id="su-c" class="input" type="password" name="code" autocomplete="off" required/></div></div>
      ${dlgButtons("Verify")}</form>`, async (f) => {
      const r = await apiFetch("/auth/step-up", jsonOpts("POST", { method: f.method.value, code: f.code.value }));
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(detailText(d) || "Verification failed.");
      saveAuth({ access_token: d.access_token });
      return true;
    });
    return Boolean(v);
  }

  // ── header: banners + stats + timer ────────────────────────────────────
  async function loadBanners() {
    const host = $("#mw-banners");
    const out = [];
    try {
      const c = await api("/privacy/consent/status");
      if (c.needs_reconsent) out.push(`<div class="tm-banner tm-banner-warn mw-banner" role="status"><span>The consent text was updated to version ${esc(c.current_version)} (you accepted ${esc(c.accepted_version)}). Please review it.</span>
        <button type="button" class="btn btn-primary btn-sm" data-act="reconsent">Review &amp; accept</button></div>`);
      host._consent = c;
    } catch (_) { /* optional */ }
    host.innerHTML = out.join("");
  }

  async function loadSummary() {
    SUMMARY = await api("/mywork/summary");
    renderStats();
  }
  function renderStats() {
    const s = SUMMARY, u = s.user;
    const t = s.timer;
    const openTasks = TASKS.filter(x => x.status !== "Completed");
    $("#mw-stats").innerHTML = `
      <div class="mw-stat ${t ? "is-running" : ""}" id="mw-timer-card"><span class="mw-stat-label">Timer</span>
        ${t ? `<span class="mw-timer-val" id="mw-timer-val" data-start="${esc(t.started_at)}" role="timer" aria-live="off">${fmtMin(t.minutes)}</span>
          <span class="mw-stat-sub">${esc(t.task_title || "General work")}</span>
          <div class="mw-timer-row"><button type="button" class="btn btn-danger btn-sm" data-act="timer-stop">Stop timer</button></div>`
        : s.flags.mywork_timer ? `<span class="mw-stat-sub">Today ${fmtMin(s.today_minutes)} · week ${fmtMin(s.week_minutes)}</span>
          <div class="mw-timer-row"><label class="tm-sr-only" for="mw-timer-task">Task for the timer</label>
          <select id="mw-timer-task" class="input"><option value="">General work (no task)</option>
          ${openTasks.map(x => `<option value="${esc(x.id)}">${esc(x.title)}</option>`).join("")}</select>
          <button type="button" class="btn btn-primary btn-sm" data-act="timer-start">Start</button></div>`
        : `<span class="mw-stat-sub">The timer is turned off by your administrator.</span>`}
      </div>
      <div class="mw-stat"><span class="mw-stat-label">Stand-up streak</span>
        <span class="mw-stat-val">${u.streak_opt_in ? `${esc(u.streak_count)} day${u.streak_count === 1 ? "" : "s"}` : "Off"}</span>
        <span class="mw-stat-sub">${u.streak_opt_in ? `Longest ${esc(u.longest_streak)}` : "Streaks are opted out"}</span>
        <label class="mw-check"><input type="checkbox" data-change="streak-opt"${u.streak_opt_in ? " checked" : ""}/>Show my streak</label></div>
      <div class="mw-stat"><span class="mw-stat-label">Open tasks</span>
        <span class="mw-stat-val">${openTasks.length}</span>
        <span class="mw-stat-sub">${TASKS.filter(t => t.status === "Completed").length} completed overall</span></div>
      <div class="mw-stat"><span class="mw-stat-label">Inbox</span><span class="mw-stat-val">${esc(s.unread_notifications)}</span>
        <span class="mw-stat-sub">unread notification(s)</span></div>`;
    startTick();
  }
  function startTick() {
    clearInterval(timerTick);
    const el = $("#mw-timer-val");
    if (!el) return;
    const start = new Date(el.dataset.start).getTime();
    const tick = () => {
      const s = Math.max(0, Math.floor((Date.now() - start) / 1000));
      el.textContent = `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
    };
    tick();
    timerTick = setInterval(tick, 1000);
  }

  async function loadTasks() { TASKS = await api("/tasks/my"); }

  // ── tabs ───────────────────────────────────────────────────────────────
  const LOADERS = { focus: loadFocus, tasks: loadTaskViews, time: loadTime, goals: loadGoals,
    notifications: loadNotifications, insights: loadInsights, security: loadSecurity };
  const tabs = () => Array.from(document.querySelectorAll("#mw-tablist [role=tab]"));
  function activate(name, focus) {
    tabs().forEach(t => {
      const on = t.id === "tab-" + name;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      const p = document.getElementById(t.getAttribute("aria-controls"));
      if (p) p.hidden = !on;
      if (on && focus) t.focus();
    });
    try { localStorage.setItem("tm_mywork_tab", name); } catch (_) {}
    if (history.replaceState) history.replaceState(null, "", "#" + name);
    if (!loaded.has(name)) { loaded.add(name); reload(name); }
  }
  function reload(name) {
    const p = document.getElementById("panel-" + name);
    if (!p) return Promise.resolve();
    if (!p.innerHTML.trim()) p.innerHTML = `<div class="card">${tmSkeleton(4)}</div>`;
    return LOADERS[name](p).catch(err => { p.innerHTML = tmErrorBox("Could not load this section", err.message); });
  }
  function bindTabs() {
    const list = $("#mw-tablist");
    list.addEventListener("click", (e) => { const t = e.target.closest("[role=tab]"); if (t) activate(t.id.replace("tab-", ""), false); });
    list.addEventListener("keydown", (e) => {
      const all = tabs(), i = all.indexOf(document.activeElement);
      if (i < 0) return;
      let j = null;
      if (e.key === "ArrowRight") j = (i + 1) % all.length;
      else if (e.key === "ArrowLeft") j = (i - 1 + all.length) % all.length;
      else if (e.key === "Home") j = 0;
      else if (e.key === "End") j = all.length - 1;
      if (j !== null) { e.preventDefault(); activate(all[j].id.replace("tab-", ""), true); }
    });
  }

  // ── Focus ──────────────────────────────────────────────────────────────
  async function loadFocus(p) {
    const f = await api("/mywork/focus");
    p._focus = f;
    const card = (t, i) => `<li class="mw-focus-card ${t.pinned ? "is-pinned" : ""}">
      <span class="mw-rank">#${i + 1}${t.pinned ? " · pinned" : " · suggested"}</span>
      <h3 class="mw-card-title">${esc(t.title)}</h3>
      <div class="mw-task-meta">${tmPriorityBadge(t.priority)} ${tmStatusPill(t.status, STATUS_CAT[t.status])}
        ${t.deadline ? `<span>Due ${fmtDay(t.deadline)}</span>` : ""}${t.is_overdue ? '<span class="mw-flag">Overdue</span>' : ""}</div>
      <ul class="mw-reasons" aria-label="Why it is suggested">${t.reasons.map(r => `<li>${esc(r)}</li>`).join("")}</ul>
      <div class="mw-task-actions">
        ${SUMMARY && SUMMARY.flags.mywork_timer ? `<button type="button" class="btn btn-primary btn-sm" data-act="timer-start-task" data-id="${esc(t.id)}" aria-label="Start timer for ${esc(t.title)}">Start timer</button>` : ""}
        <button type="button" class="btn btn-ghost btn-sm" data-act="focus-move" data-id="${esc(t.id)}" data-dir="-1"${i === 0 ? " disabled" : ""} aria-label="Move ${esc(t.title)} up">Move up</button>
        <button type="button" class="btn btn-ghost btn-sm" data-act="focus-move" data-id="${esc(t.id)}" data-dir="1"${i === f.items.length - 1 ? " disabled" : ""} aria-label="Move ${esc(t.title)} down">Move down</button>
        ${t.pinned ? `<button type="button" class="btn btn-ghost btn-sm" data-act="focus-unpin" data-id="${esc(t.id)}" aria-label="Unpin ${esc(t.title)}">Unpin</button>` : ""}
      </div></li>`;
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Today's top 3</h2>
        <div class="mw-row"><span class="mw-muted">Auto-suggested from priority, due date and carry-forward. Pin or reorder to make it yours.</span>
        <button type="button" class="btn btn-ghost btn-sm" data-act="focus-reset">Reset to suggestions</button></div></div>
        ${f.items.length ? `<ol class="mw-focus">${f.items.map(card).join("")}</ol>` : tmEmpty("Nothing open", "You have no open tasks — enjoy the calm.")}</div>
      ${f.others.length ? `<div class="card"><div class="card-header"><h2 class="card-title">Other open tasks</h2></div>
        ${tableWrap("Other open tasks", `<table class="mw-table"><caption>Pin a task to bring it into today's focus</caption>
        <thead><tr><th scope="col">Task</th><th scope="col">Priority</th><th scope="col">Due</th><th scope="col">Why</th><th scope="col">Action</th></tr></thead>
        <tbody>${f.others.map(t => `<tr><th scope="row">${esc(t.title)}</th><td>${tmPriorityBadge(t.priority)}</td><td>${t.deadline ? fmtDay(t.deadline) : "—"}</td>
        <td>${esc(t.reasons.join(", "))}</td><td><button type="button" class="btn btn-ghost btn-sm" data-act="focus-pin" data-id="${esc(t.id)}" aria-label="Pin ${esc(t.title)}">Pin to focus</button></td></tr>`).join("")}</tbody></table>`)}</div>` : ""}`;
  }
  async function saveFocus(ids) {
    await api("/mywork/focus", jsonOpts("PUT", { task_ids: ids.slice(0, 3) }));
    await reload("focus");
  }

  // ── Tasks (Kanban / List / Calendar) ───────────────────────────────────
  function taskActions(t) {
    const a = [];
    if (!t.accepted && t.workflow_state === "Sent")
      a.push(`<button type="button" class="btn btn-primary btn-sm" data-act="task-accept" data-id="${esc(t.id)}" aria-label="Accept ${esc(t.title)}">Accept</button>`);
    if (t.status !== "Pending") a.push(`<button type="button" class="btn btn-ghost btn-sm" data-act="task-move" data-id="${esc(t.id)}" data-to="${t.status === "Completed" ? "In Progress" : "Pending"}" aria-label="Move ${esc(t.title)} back">← ${t.status === "Completed" ? "In progress" : "To do"}</button>`);
    if (t.status !== "Completed") a.push(`<button type="button" class="btn btn-ghost btn-sm" data-act="task-move" data-id="${esc(t.id)}" data-to="${t.status === "Pending" ? "In Progress" : "Completed"}" aria-label="Move ${esc(t.title)} forward">${t.status === "Pending" ? "Start" : "Done"} →</button>`);
    a.push(`<button type="button" class="btn btn-ghost btn-sm" data-act="task-proof" data-id="${esc(t.id)}" aria-label="Proof of work for ${esc(t.title)}">Proof</button>`);
    if (t.status !== "Completed") a.push(`<button type="button" class="btn btn-ghost btn-sm" data-act="task-issue" data-id="${esc(t.id)}" aria-label="Raise issue on ${esc(t.title)}">Raise issue</button>`);
    if (t.status === "Completed") a.push(`<button type="button" class="btn btn-danger btn-sm" data-act="task-delete" data-id="${esc(t.id)}" aria-label="Delete ${esc(t.title)}">Delete</button>`);
    return a.join("");
  }
  function taskCard(t) {
    return `<li class="mw-task ${t.is_overdue ? "is-overdue" : ""}"><span class="mw-card-title">${esc(t.title)}</span>
      <span class="mw-task-meta">${tmPriorityBadge(t.priority)} <span>${esc(t.project)}</span> <span>Due ${fmtDay(t.deadline)}</span>
      ${t.is_overdue ? '<span class="mw-flag">Overdue</span>' : ""}${t.workflow_state === "Issue Raised" ? tmStatusPill("Issue raised", "blocked") : ""}
      ${t.proof_of_work ? '<span>Proof attached</span>' : ""}${t.logged_minutes ? `<span>${fmtMin(t.logged_minutes)} logged</span>` : ""}</span>
      <span class="mw-task-actions">${taskActions(t)}</span></li>`;
  }
  async function loadTaskViews(p) {
    await loadTasks();
    const seg = ["kanban", "list", "calendar"].map(v => `<button type="button" data-act="task-view" data-view="${v}" aria-pressed="${st.view === v}">${v[0].toUpperCase() + v.slice(1)}</button>`).join("");
    let body = "";
    if (st.view === "kanban") {
      body = `<div class="mw-board">${["Pending", "In Progress", "Completed"].map(s => {
        const items = TASKS.filter(t => t.status === s);
        return `<section class="mw-col" aria-label="${esc(s)}"><h3><span>${tmStatusPill(s === "Pending" ? "To do" : s, STATUS_CAT[s])}</span><span>${items.length}</span></h3>
          ${items.length ? `<ul>${items.map(taskCard).join("")}</ul>` : tmEmpty("Empty")}</section>`;
      }).join("")}</div>`;
    } else if (st.view === "list") {
      body = TASKS.length ? tableWrap("My tasks", `<table class="mw-table"><caption>${TASKS.length} task(s) assigned to me</caption>
        <thead><tr><th scope="col">Task</th><th scope="col">Status</th><th scope="col">Priority</th><th scope="col">Due</th><th scope="col" class="num">Logged</th><th scope="col">Actions</th></tr></thead>
        <tbody>${TASKS.map(t => `<tr><th scope="row">${esc(t.title)}${t.is_overdue ? ' <span class="mw-flag">Overdue</span>' : ""}</th><td>${tmStatusPill(t.status, STATUS_CAT[t.status])}</td>
          <td>${tmPriorityBadge(t.priority)}</td><td>${fmtDay(t.deadline)}</td><td class="num">${fmtMin(t.logged_minutes)}</td><td><span class="mw-task-actions">${taskActions(t)}</span></td></tr>`).join("")}</tbody></table>`)
        : tmEmpty("No tasks yet", "Tasks sent to you by your supervisor appear here.");
    } else {
      body = await calendarHtml();
    }
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">My tasks</h2>
      <div class="mw-seg" role="group" aria-label="Task view">${seg}</div></div>${body}</div>`;
  }
  async function calendarHtml() {
    const now = new Date();
    st.month = st.month || `${now.getFullYear()}-${pad(now.getMonth() + 1)}`;
    const c = await api(`/mywork/calendar?month=${st.month}`);
    const [y, m] = st.month.split("-").map(Number);
    const first = new Date(y, m - 1, 1);
    const startOff = (first.getDay() + 6) % 7;
    const gridStart = new Date(y, m - 1, 1 - startOff);
    const todayKey = isoDay(now);
    const byDay = {};
    c.tasks.forEach(t => { (byDay[t.deadline] = byDay[t.deadline] || []).push(`<span class="mw-cal-item mw-cal-task ${t.is_overdue ? "is-overdue" : ""}" title="${esc(t.title)}">${esc(t.title)}</span>`); });
    let rows = "";
    for (let w = 0; w < 6; w++) {
      let cells = "";
      for (let i = 0; i < 7; i++) {
        const d = new Date(gridStart); d.setDate(gridStart.getDate() + w * 7 + i);
        const k = isoDay(d), out = d.getMonth() !== m - 1;
        const mins = c.minutes_per_day[k];
        cells += `<td class="${out ? "is-out" : ""} ${k === todayKey ? "is-today" : ""}"${k === todayKey ? ' aria-current="date"' : ""}>
          <span class="mw-day-num"><span>${d.getDate()}</span>${mins ? `<span>${fmtMin(mins)}</span>` : ""}</span>${(byDay[k] || []).slice(0, 3).join("")}
          ${(byDay[k] || []).length > 3 ? `<span class="mw-cal-item">+${byDay[k].length - 3} more</span>` : ""}</td>`;
      }
      rows += `<tr>${cells}</tr>`;
      if (new Date(gridStart.getTime() + (w + 1) * 7 * 864e5).getMonth() !== m - 1 && w >= 3) break;
    }
    const label = first.toLocaleString(undefined, { month: "long", year: "numeric" });
    return `<div class="mw-between"><div class="mw-row"><button type="button" class="btn btn-ghost btn-sm" data-act="cal-nav" data-dir="-1">Previous month</button>
      <button type="button" class="btn btn-ghost btn-sm" data-act="cal-nav" data-dir="1">Next month</button></div></div>
      ${tableWrap("Task calendar", `<table class="mw-cal"><caption>${esc(label)} — deadlines and time logged</caption>
      <thead><tr>${["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map(d => `<th scope="col">${d}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table>`)}
      <div class="mw-legend"><span class="mw-cal-item mw-cal-task">Task deadline</span></div>`;
  }

  // ── Time & timesheet ───────────────────────────────────────────────────
  async function loadTime(p) {
    if (!TASKS.length) await loadTasks();
    const ts = await api("/mywork/timesheet" + (st.week ? `?week=${st.week}` : ""));
    st.week = ts.week_start;
    const days = ts.days;
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Weekly timesheet</h2>
      <div class="mw-row"><button type="button" class="btn btn-ghost btn-sm" data-act="week-nav" data-dir="-7">Previous week</button>
      <span class="mw-muted">Week of ${fmtDay(ts.week_start)}</span>
      <button type="button" class="btn btn-ghost btn-sm" data-act="week-nav" data-dir="7">Next week</button>
      <button type="button" class="btn btn-primary btn-sm" data-act="timesheet-export">Export Excel</button></div></div>
      ${ts.rows.length ? tableWrap("Timesheet", `<table class="mw-table"><caption>Total ${fmtMin(ts.total_minutes)} this week</caption>
        <thead><tr><th scope="col">Task</th>${days.map(d => `<th scope="col" class="num">${fmtDate(d, { weekday: "short", day: "2-digit" })}</th>`).join("")}<th scope="col" class="num">Total</th></tr></thead>
        <tbody>${ts.rows.map(r => `<tr><th scope="row">${esc(r.task_title)}</th>${r.minutes.map(m => `<td class="num">${m ? fmtMin(m) : "—"}</td>`).join("")}<td class="num">${fmtMin(r.total)}</td></tr>`).join("")}</tbody>
        <tfoot><tr><th scope="row">Total</th>${ts.day_totals.map(m => `<td class="num">${m ? fmtMin(m) : "—"}</td>`).join("")}<td class="num">${fmtMin(ts.total_minutes)}</td></tr></tfoot></table>`)
        : tmEmpty("No time logged this week", "Start the timer from the header or add time manually below.")}
      <div class="mw-chart-box"><canvas id="mw-week-chart" role="img" aria-label="Minutes logged per day this week"></canvas></div></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Add time manually</h2></div>
      <form data-form="time-entry" class="mw-form">
        <div class="mw-field"><label for="te-task">Task</label><select id="te-task" class="input" name="task"><option value="">General work (no task)</option>
          ${TASKS.filter(t => t.status !== "Completed").map(t => `<option value="${esc(t.id)}">${esc(t.title)}</option>`).join("")}</select></div>
        <div class="mw-field"><label for="te-date">Date</label><input id="te-date" class="input" type="date" name="date" value="${isoDay(new Date())}" required/></div>
        <div class="mw-field"><label for="te-min">Minutes</label><input id="te-min" class="input" type="number" name="minutes" min="1" max="720" required/></div>
        <div class="mw-field"><label for="te-note">Note</label><input id="te-note" class="input" name="note" maxlength="500"/></div>
        <div class="mw-field"><span class="mw-label">Save</span><button type="submit" class="btn btn-primary btn-sm">Add entry</button></div></form></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Entries this week</h2></div>
      ${ts.entries.length ? tableWrap("Time entries", `<table class="mw-table"><caption>${ts.entries.length} entr${ts.entries.length === 1 ? "y" : "ies"}</caption>
        <thead><tr><th scope="col">Date</th><th scope="col">Task</th><th scope="col" class="num">Minutes</th><th scope="col">Source</th><th scope="col">Note</th><th scope="col">Action</th></tr></thead>
        <tbody>${ts.entries.map(e => `<tr><td>${fmtDay(e.started_at.slice(0, 10))}</td><th scope="row">${esc(e.task_title || "General work")}</th><td class="num">${fmtMin(e.minutes)}</td>
          <td>${esc(e.source)}</td><td>${esc(e.note)}</td><td><button type="button" class="btn btn-ghost btn-sm" data-act="entry-delete" data-id="${esc(e.id)}" aria-label="Delete entry of ${esc(fmtMin(e.minutes))}">Delete</button></td></tr>`).join("")}</tbody></table>`)
        : tmEmpty("No entries")}</div>`;
    drawChart(ts);
  }
  function drawChart(ts) {
    const cv = $("#mw-week-chart");
    if (!cv || typeof Chart === "undefined" || !window.TMTheme) return;
    if (chart) { chart.destroy(); chart = null; }
    chart = new Chart(cv, {
      type: "bar",
      data: { labels: ts.days.map(d => new Date(d + "T00:00:00").toLocaleDateString(undefined, { weekday: "short" })),
              datasets: [TMTheme.dataset({ label: "Hours logged", data: ts.day_totals.map(m => Math.round(m / 6) / 10) }, 0, "bar")] },
      options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } },
                 scales: { y: { beginAtZero: true, title: { display: true, text: "Hours" } } } },
    });
  }

  // ── Goals ──────────────────────────────────────────────────────────────
  async function loadGoals(p) {
    const d = await api("/mywork/goals" + (st.quarter ? `?quarter=${encodeURIComponent(st.quarter)}` : ""));
    const statuses = [["on_track", "On track", "progress"], ["at_risk", "At risk", "blocked"], ["off_track", "Off track", "blocked"], ["done", "Done", "done"]];
    const goal = (g) => {
      const pct = Math.round(g.progress * 100);
      return `<li class="mw-goal"><div class="mw-between"><h3>${esc(g.title)}</h3><span class="mw-row"><span class="mw-pct">${pct}%</span>
        ${tmStatusPill((statuses.find(s => s[0] === g.status) || statuses[0])[1], (statuses.find(s => s[0] === g.status) || statuses[0])[2])}<span class="mw-muted">${esc(g.quarter)}</span></span></div>
        <span class="mw-meter" role="img" aria-label="Goal ${pct}% complete"><span data-w="${pct}"></span></span>
        ${g.description ? `<p class="mw-muted">${esc(g.description)}</p>` : ""}
        <ul class="mw-krs">${g.key_results.map(k => {
          const kp = Math.round(k.progress * 100);
          return `<li class="mw-kr"><span>${esc(k.title)} <span class="mw-muted">(${esc(k.start_value)} → ${esc(k.target_value)} ${esc(k.unit)})</span></span>
            <form class="mw-kr-edit" data-form="kr" data-id="${esc(k.id)}"><label class="tm-sr-only" for="kr-${esc(k.id)}">Current value for ${esc(k.title)}</label>
            <input id="kr-${esc(k.id)}" class="input" type="number" step="any" name="current" value="${esc(k.current_value)}" aria-label="Value"/>
            <button type="submit" class="btn btn-ghost btn-sm">Update</button>
            <button type="button" class="btn btn-ghost btn-sm" data-act="kr-delete" data-id="${esc(k.id)}" aria-label="Delete key result ${esc(k.title)}">Remove</button></form>
            <span class="mw-meter" role="img" aria-label="${esc(k.title)} ${kp}%"><span data-w="${kp}"></span></span></li>`;
        }).join("")}</ul>
        <div class="mw-row">
          <label class="tm-sr-only" for="gs-${esc(g.id)}">Status of ${esc(g.title)}</label>
          <select id="gs-${esc(g.id)}" class="input" data-change="goal-status" data-id="${esc(g.id)}" aria-label="Choose an option">${statuses.map(s => `<option value="${s[0]}"${s[0] === g.status ? " selected" : ""}>${s[1]}</option>`).join("")}</select>
          <button type="button" class="btn btn-ghost btn-sm" data-act="kr-add" data-id="${esc(g.id)}" aria-label="Add key result to ${esc(g.title)}">Add key result</button>
          <button type="button" class="btn btn-danger btn-sm" data-act="goal-delete" data-id="${esc(g.id)}" aria-label="Delete goal ${esc(g.title)}">Delete goal</button></div></li>`;
    };
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Goals &amp; OKRs</h2>
      <div class="mw-field"><label for="gq">Quarter</label><select id="gq" class="input" data-change="goal-quarter"><option value="">All quarters</option>
      ${d.quarters.map(q => `<option${q === st.quarter ? " selected" : ""}>${esc(q)}</option>`).join("")}</select></div></div>
      ${d.items.length ? `<ul class="mw-goals">${d.items.map(goal).join("")}</ul>` : tmEmpty("No goals yet", "Add an objective with 1–3 measurable key results.")}</div>
      <div class="card"><div class="card-header"><h2 class="card-title">New objective</h2></div>
      <form data-form="goal" class="mw-form">
        <div class="mw-field mw-wide"><label for="g-title">Objective</label><input id="g-title" class="input" name="title" minlength="3" maxlength="200" required/></div>
        <div class="mw-field"><label for="g-q">Quarter</label><input id="g-q" class="input" name="quarter" value="${esc(d.current_quarter)}" pattern="\\d{4}-Q[1-4]" required/></div>
        <div class="mw-field"><label for="g-kr">First key result</label><input id="g-kr" class="input" name="kr" maxlength="200" placeholder="e.g. Reduce p95 latency"/></div>
        <div class="mw-field"><label for="g-start">Start value</label><input id="g-start" class="input" type="number" step="any" name="start" value="0"/></div>
        <div class="mw-field"><label for="g-target">Target value</label><input id="g-target" class="input" type="number" step="any" name="target" value="100"/></div>
        <div class="mw-field"><label for="g-unit">Unit</label><input id="g-unit" class="input" name="unit" maxlength="24" placeholder="%"/></div>
        <div class="mw-field mw-wide"><label for="g-desc">Description</label><textarea id="g-desc" class="input" name="description" maxlength="4000"></textarea></div>
        <div class="mw-field"><span class="mw-label">Save</span><button type="submit" class="btn btn-primary btn-sm">Add objective</button></div></form></div>`;
  }

  // ── Notifications ──────────────────────────────────────────────────────
  async function loadNotifications(p) {
    const [n, prefs] = await Promise.all([api("/mywork/notifications" + (st.notifCat ? `?category=${encodeURIComponent(st.notifCat)}` : "")), api("/mywork/notification-prefs")]);
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Notification center</h2>
      <div class="mw-row"><label class="tm-sr-only" for="nf-cat">Filter by category</label><select id="nf-cat" class="input" data-change="notif-cat">
        <option value="">All categories</option>${Object.entries(n.categories).map(([k, v]) => `<option value="${esc(k)}"${k === st.notifCat ? " selected" : ""}>${esc(v)}</option>`).join("")}</select>
      <button type="button" class="btn btn-ghost btn-sm" data-act="notif-read-all"${n.unread_count ? "" : " disabled"}>Mark all read</button></div></div>
      ${n.deferred_count ? `<p class="mw-muted">${esc(n.deferred_count)} notification(s) held back during your quiet hours.</p>` : ""}
      ${n.items.length ? `<ul class="mw-notifs">${n.items.map(x => `<li class="mw-notif ${x.is_read ? "" : "is-unread"}"><div><strong>${esc(x.title)}</strong>
        <p>${esc(x.message)}</p><p><span class="mw-cat">${esc(n.categories[x.category] || x.category)}</span> · ${fmtDate(x.created_at)}${x.is_read ? "" : " · unread"}</p></div>
        ${x.is_read ? "" : `<button type="button" class="btn btn-ghost btn-sm" data-act="notif-read" data-id="${esc(x.id)}" aria-label="Mark ${esc(x.title)} as read">Mark read</button>`}</li>`).join("")}</ul>`
        : tmEmpty("You're all caught up")}</div>
      <div class="card"><div class="card-header"><h2 class="card-title">Preferences</h2></div>
      <form data-form="prefs">
        <fieldset class="mw-field"><legend class="mw-label">In-app notifications by category</legend>
        <div class="mw-form">${prefs.categories.map(c => `<label class="mw-check"><input type="checkbox" name="cat" value="${esc(c.key)}"${c.enabled ? " checked" : ""}${c.mandatory ? " disabled" : ""}/>
          <span>${esc(c.label)}<br/><span class="mw-muted">${esc(c.description)}</span></span></label>`).join("")}</div></fieldset>
        <fieldset class="mw-field"><legend class="mw-label">Quiet hours (notifications are held and delivered afterwards; security alerts always arrive)</legend>
        <div class="mw-form"><label class="mw-check"><input type="checkbox" name="quiet"${prefs.quiet_enabled ? " checked" : ""}/>Enable quiet hours</label>
          <div class="mw-field"><label for="q-start">From</label><input id="q-start" class="input" type="time" name="start" value="${esc(prefs.quiet_start)}"/></div>
          <div class="mw-field"><label for="q-end">Until</label><input id="q-end" class="input" type="time" name="end" value="${esc(prefs.quiet_end)}"/></div></div></fieldset>
        <div class="mw-dialog-actions"><button type="submit" class="btn btn-primary btn-sm">Save preferences</button></div></form></div>`;
    p._prefs = prefs;
  }

  // ── Insights & Ask-AI ──────────────────────────────────────────────────
  let recorder = null, chunks = [];
  async function loadInsights(p) {
    const i = await api("/analytics/personal-insights");
    const max = Math.max(1, ...i.heatmap.map(c => c.count));
    p.innerHTML = `<div class="mw-stats">
        <div class="mw-stat"><span class="mw-stat-label">Completion rate</span><span class="mw-stat-val">${esc(i.completion_rate_pct)}%</span><span class="mw-stat-sub">${esc(i.insight_headline)}</span></div>
        <div class="mw-stat"><span class="mw-stat-label">Stand-up today</span><span class="mw-stat-val">${esc(i.meeting_status)}</span><span class="mw-stat-sub">Peak day: ${esc(i.peak_weekday || "—")}</span></div>
        <div class="mw-stat"><span class="mw-stat-label">Carried forward</span><span class="mw-stat-val">${esc(i.carry_forward_total)}</span><span class="mw-stat-sub">Task carry-overs in total</span></div></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Activity (last 4 weeks)</h2></div>
        <div class="mw-heat" role="img" aria-label="Activity heatmap: ${i.heatmap.filter(c => c.count).length} active days in the last 28 days">
        ${i.heatmap.map(c => `<span class="${c.count === 0 ? "" : c.count >= max / 2 ? "lv2" : "lv1"}" title="${esc(c.date)}: ${esc(c.count)}"></span>`).join("")}</div></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Ask-AI (offline)</h2></div>
        <form data-form="ask" class="mw-form"><div class="mw-field mw-wide"><label for="ask-q">Ask about your work</label>
          <input id="ask-q" class="input" name="q" maxlength="500" placeholder="What is blocked today?" required/></div>
          <div class="mw-field"><span class="mw-label">Ask</span><div class="mw-row"><button type="submit" class="btn btn-primary btn-sm">Ask</button>
          <button type="button" class="btn btn-ghost btn-sm" data-act="ask-voice" id="ask-voice-btn" aria-pressed="false">Ask by voice</button></div></div></form>
        <div id="ask-answer" aria-live="polite"></div></div>`;
  }
  async function askVoice(btn) {
    if (recorder && recorder.state === "recording") { recorder.stop(); return; }
    let stream;
    try { stream = typeof getPreferredMicStream === "function" ? await getPreferredMicStream() : await navigator.mediaDevices.getUserMedia({ audio: true }); }
    catch (_) { showToast("Microphone permission is needed for voice questions", true); return; }
    chunks = [];
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    recorder.onstop = async () => {
      stream.getTracks().forEach(t => t.stop());
      btn.textContent = "Ask by voice"; btn.setAttribute("aria-pressed", "false");
      const fd = new FormData();
      fd.append("file", new Blob(chunks, { type: "audio/webm" }), "question.webm");
      fd.append("language_hint", "auto");
      $("#ask-answer").innerHTML = tmSkeleton(2);
      try {
        const r = await api("/analytics/ask-ai-voice", { method: "POST", body: fd });
        $("#ask-answer").innerHTML = `<p class="mw-muted">You asked: “${esc(r.transcribed_question)}”</p><div class="mw-answer">${esc(r.answer)}</div>`;
      } catch (e) { $("#ask-answer").innerHTML = tmErrorBox("No answer", e.message); }
    };
    recorder.start();
    btn.textContent = "Stop & ask"; btn.setAttribute("aria-pressed", "true");
    setTimeout(() => { if (recorder && recorder.state === "recording") recorder.stop(); }, 12000);
  }

  // ── My security ────────────────────────────────────────────────────────
  async function loadSecurity(p) {
    const [s, consent] = await Promise.all([api("/auth/sessions"), api("/privacy/consent/status")]);
    const others = s.items.filter(x => !x.current).length;
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">My active sessions</h2>
        <button type="button" class="btn btn-danger btn-sm" data-act="revoke-others"${others ? "" : " disabled"}>Sign out other sessions</button></div>
        ${tableWrap("My sessions", `<table class="mw-table"><caption>${s.items.length} active session(s)</caption>
        <thead><tr><th scope="col">Device</th><th scope="col">IP</th><th scope="col">Signed in</th><th scope="col">Last used</th><th scope="col">Action</th></tr></thead>
        <tbody>${s.items.map(x => `<tr><th scope="row">${x.current ? tmStatusPill("This device", "done") + " " : ""}${esc((x.user_agent || x.client || "Unknown").slice(0, 90))}</th>
          <td class="mw-mono">${esc(x.ip_address || "—")}</td><td>${fmtDate(x.created_at)}</td><td>${fmtDate(x.last_used_at)}</td>
          <td>${x.current ? "" : `<button type="button" class="btn btn-ghost btn-sm" data-act="revoke-one" data-id="${esc(x.session_id)}" aria-label="Sign out session from ${esc(x.ip_address || "unknown IP")}">Sign out</button>`}</td></tr>`).join("")}</tbody></table>`)}</div>
      <div class="card"><div class="card-header"><h2 class="card-title">Consent</h2></div>
        <p>Current version <strong>${esc(consent.current_version)}</strong>; you accepted <strong>${esc(consent.accepted_version || "none")}</strong>.
        ${consent.needs_reconsent ? ` <button type="button" class="btn btn-primary btn-sm" data-act="reconsent">Review &amp; accept</button>` : ""}</p></div>`;
  }

  // ── actions ────────────────────────────────────────────────────────────
  const taskById = (id) => TASKS.find(t => t.id === id);
  async function refreshAfterTaskChange() {
    await loadTasks();
    await Promise.all([loadSummary(), loaded.has("tasks") ? reload("tasks") : null, loaded.has("focus") ? reload("focus") : null]);
  }
  async function act(name, el) {
    const id = el.dataset.id;
    switch (name) {
      case "dialog-cancel": return closeDialog(null);
      case "goto-security": return activate("security", true);
      case "reconsent": {
        const c = await api("/privacy/consent/status");
        const ok = await openDialog(`<form><h2 id="mw-dialog-title">${esc(c.current_title)} (v${esc(c.current_version)})</h2>
          <div class="mw-pre mw-consent-body" tabindex="0">${esc(c.current_body || "Voice biometric identification for stand-ups and work verification. Only encrypted voice embeddings are stored; raw audio is never kept. Only an administrator can change or remove an enrolled voice profile.")}</div>
          ${dlgButtons("I agree")}</form>`);
        if (!ok) return;
        await api("/privacy/consent/accept", { method: "POST" });
        showToast("Thanks — consent recorded");
        await loadBanners();
        return loaded.has("security") ? reload("security") : null;
      }
      case "timer-start":
      case "timer-start-task": {
        const taskId = name === "timer-start" ? ($("#mw-timer-task") || {}).value : id;
        const body = { task_id: taskId || null };
        try { await api("/mywork/timer/start", jsonOpts("POST", body)); }
        catch (e) {
          if (!/already running/i.test(e.message)) throw e;
          if (!(await confirmDialog("Switch timer?", "A timer is already running. Stop it and start this one?", "Switch"))) return;
          await api("/mywork/timer/start", jsonOpts("POST", Object.assign(body, { switch: true })));
        }
        showToast("Timer started");
        await loadSummary();
        return loaded.has("time") ? reload("time") : null;
      }
      case "timer-stop": {
        const r = await api("/mywork/timer/stop", { method: "POST" });
        showToast(`Logged ${fmtMin(r.entry.minutes)}`);
        await Promise.all([loadSummary(), loaded.has("time") ? reload("time") : null]);
        return;
      }
      case "focus-pin": {
        const cur = ($("#panel-focus")._focus.items || []).filter(t => t.pinned).map(t => t.id);
        if (cur.length >= 3) return showToast("Unpin a task first — focus holds 3 tasks", true);
        return saveFocus(cur.concat(id));
      }
      case "focus-unpin": return saveFocus(($("#panel-focus")._focus.items || []).filter(t => t.pinned && t.id !== id).map(t => t.id));
      case "focus-move": {
        const ids = ($("#panel-focus")._focus.items || []).map(t => t.id);
        const i = ids.indexOf(id), j = i + Number(el.dataset.dir);
        if (i < 0 || j < 0 || j >= ids.length) return;
        [ids[i], ids[j]] = [ids[j], ids[i]];
        return saveFocus(ids);
      }
      case "focus-reset": await api("/mywork/focus", { method: "DELETE" }); return reload("focus");
      case "task-view": st.view = el.dataset.view; return reload("tasks");
      case "cal-nav": {
        const [y, m] = st.month.split("-").map(Number);
        const d = new Date(y, m - 1 + Number(el.dataset.dir), 1);
        st.month = `${d.getFullYear()}-${pad(d.getMonth() + 1)}`;
        return reload("tasks");
      }
      case "task-accept": await api(`/tasks/${encodeURIComponent(id)}/accept`, { method: "POST" }); showToast("Task accepted"); return refreshAfterTaskChange();
      case "task-move":
        await api(`/tasks/${encodeURIComponent(id)}/status`, jsonOpts("PATCH", { status: el.dataset.to }));
        showToast(`Moved to ${el.dataset.to}`); return refreshAfterTaskChange();
      case "task-issue": {
        const v = await textDialog("Raise an issue", "What is blocking you?", "Raise issue", { intro: (taskById(id) || {}).title });
        if (!v || !v.text) return;
        await api(`/tasks/${encodeURIComponent(id)}/raise-issue`, jsonOpts("POST", { issue_note: v.text }));
        showToast("Issue raised — your supervisor was notified"); return refreshAfterTaskChange();
      }
      case "task-proof": {
        const t = taskById(id) || {};
        const v = await textDialog("Proof of work", "Link, commit, document or short description", "Save proof", { intro: t.title, value: t.proof_of_work, minutes: true });
        if (!v || !v.text) return;
        const body = { proof_of_work: v.text };
        if (v.minutes !== "") body.logged_minutes = Number(v.minutes);
        const r = await api(`/tasks/${encodeURIComponent(id)}/proof`, jsonOpts("PATCH", body));
        showToast(r.proof_verified_note || "Proof saved"); return refreshAfterTaskChange();
      }
      case "task-delete": {
        if (!(await confirmDialog("Delete completed task?", "It is removed from your list permanently.", "Delete", true))) return;
        await api(`/tasks/my/${encodeURIComponent(id)}`, { method: "DELETE" });
        showToast("Task deleted"); return refreshAfterTaskChange();
      }
      case "week-nav": {
        const d = new Date(st.week + "T00:00:00"); d.setDate(d.getDate() + Number(el.dataset.dir));
        st.week = isoDay(d); return reload("time");
      }
      case "timesheet-export": await download(`/mywork/timesheet/export?week=${st.week}`, `timesheet_${st.week}.xlsx`); return showToast("Timesheet exported");
      case "entry-delete": {
        if (!(await confirmDialog("Delete time entry?", "The minutes are also removed from the task's logged time.", "Delete", true))) return;
        await api(`/mywork/time-entries/${encodeURIComponent(id)}`, { method: "DELETE" });
        showToast("Entry deleted"); await loadSummary(); return reload("time");
      }
      case "kr-add": {
        const v = await openDialog(`<form><h2 id="mw-dialog-title">Add key result</h2><div class="mw-form">
          <div class="mw-field mw-wide"><label for="kr-t">Key result</label><input id="kr-t" class="input" name="title" minlength="2" maxlength="200" required/></div>
          <div class="mw-field"><label for="kr-s">Start</label><input id="kr-s" class="input" type="number" step="any" name="start" value="0"/></div>
          <div class="mw-field"><label for="kr-g">Target</label><input id="kr-g" class="input" type="number" step="any" name="target" value="100"/></div>
          <div class="mw-field"><label for="kr-u">Unit</label><input id="kr-u" class="input" name="unit" maxlength="24"/></div></div>${dlgButtons("Add")}</form>`, async (f) => {
          await api(`/mywork/goals/${encodeURIComponent(id)}/key-results`, jsonOpts("POST", { title: f.title.value.trim(),
            start_value: Number(f.start.value || 0), target_value: Number(f.target.value || 100), current_value: Number(f.start.value || 0), unit: f.unit.value || null }));
          return true;
        });
        return v ? reload("goals") : null;
      }
      case "kr-delete": await api(`/mywork/key-results/${encodeURIComponent(id)}`, { method: "DELETE" }); return reload("goals");
      case "goal-delete": {
        if (!(await confirmDialog("Delete objective?", "Its key results are deleted too.", "Delete", true))) return;
        await api(`/mywork/goals/${encodeURIComponent(id)}`, { method: "DELETE" });
        showToast("Goal deleted"); return reload("goals");
      }
      case "notif-read": await api(`/notifications/${encodeURIComponent(id)}/read`, { method: "POST" }); await loadSummary(); return reload("notifications");
      case "notif-read-all": await api("/notifications/read-all", { method: "POST" }); await loadSummary(); return reload("notifications");
      case "ask-voice": return askVoice(el);
      case "revoke-others": {
        if (!(await confirmDialog("Sign out other sessions?", "Every other browser or device is signed out; this one stays.", "Sign out others", true))) return;
        const r = await api("/auth/sessions/revoke-others", { method: "POST" });
        showToast(r.detail || "Signed out"); return reload("security");
      }
      case "revoke-one": await api(`/auth/sessions/${encodeURIComponent(id)}`, { method: "DELETE" }); showToast("Session signed out"); return reload("security");
      default: return undefined;
    }
  }

  async function onChange(name, el) {
    switch (name) {
      case "mood": await api("/auth/me", jsonOpts("PATCH", { current_mood: el.value })); showToast("Mood saved"); return loadSummary();
      case "mood-opt": await api("/auth/me", jsonOpts("PATCH", { mood_opt_in: el.checked })); return loadSummary();
      case "streak-opt": await api("/auth/me", jsonOpts("PATCH", { streak_opt_in: el.checked })); return loadSummary();
      case "goal-quarter": st.quarter = el.value || null; return reload("goals");
      case "goal-status": await api(`/mywork/goals/${encodeURIComponent(el.dataset.id)}`, jsonOpts("PATCH", { status: el.value })); return reload("goals");
      case "notif-cat": st.notifCat = el.value; return reload("notifications");
      default: return undefined;
    }
  }

  async function onSubmit(name, form) {
    switch (name) {
      case "time-entry":
        await api("/mywork/time-entries", jsonOpts("POST", { task_id: form.task.value || null, date: form.date.value, minutes: Number(form.minutes.value), note: form.note.value || null }));
        showToast("Time added"); await loadSummary(); return reload("time");
      case "goal": {
        const body = { title: form.title.value.trim(), quarter: form.quarter.value.trim(), description: form.description.value || null, key_results: [] };
        if (form.kr.value.trim()) body.key_results.push({ title: form.kr.value.trim(), start_value: Number(form.start.value || 0), target_value: Number(form.target.value || 100), current_value: Number(form.start.value || 0), unit: form.unit.value || null });
        await api("/mywork/goals", jsonOpts("POST", body));
        showToast("Objective added"); return reload("goals");
      }
      case "kr":
        await api(`/mywork/key-results/${encodeURIComponent(form.dataset.id)}`, jsonOpts("PATCH", { current_value: Number(form.current.value) }));
        showToast("Progress updated"); return reload("goals");
      case "prefs": {
        const cats = {};
        form.querySelectorAll("input[name=cat]").forEach(i => { if (!i.disabled) cats[i.value] = i.checked; });
        await api("/mywork/notification-prefs", jsonOpts("PUT", { categories: cats, quiet_enabled: form.quiet.checked, quiet_start: form.start.value, quiet_end: form.end.value, tz_offset_minutes: -new Date().getTimezoneOffset() }));
        return showToast("Preferences saved");
      }
      case "ask": {
        const box = $("#ask-answer");
        box.innerHTML = tmSkeleton(2);
        try { const r = await api("/analytics/ask-ai", jsonOpts("POST", { question: form.q.value.trim() })); box.innerHTML = `<div class="mw-answer">${esc(r.answer)}</div>`; }
        catch (e) { box.innerHTML = tmErrorBox("No answer", e.message); }
        return;
      }
      default: return undefined;
    }
  }

  function bindDelegation() {
    document.addEventListener("click", (e) => {
      const el = e.target.closest("[data-act]");
      if (!el || el.disabled || !$("#tm-main").contains(el) && !$("#mw-dialog").contains(el)) return;
      Promise.resolve(act(el.dataset.act, el)).catch(err => showToast(err.message || String(err), true));
    });
    document.addEventListener("change", (e) => {
      const el = e.target.closest("[data-change]");
      if (!el) return;
      Promise.resolve(onChange(el.dataset.change, el)).catch(err => showToast(err.message || String(err), true));
    });
    document.addEventListener("submit", (e) => {
      const form = e.target.closest("form[data-form]");
      if (!form) return;
      e.preventDefault();
      const btn = form.querySelector("[type=submit]");
      if (btn) btn.disabled = true;
      Promise.resolve(onSubmit(form.dataset.form, form)).catch(err => showToast(err.message || String(err), true))
        .finally(() => { if (btn && btn.isConnected) btn.disabled = false; });
    });
    const ov = document.getElementById("sidebar-overlay");
    if (ov) ov.addEventListener("click", () => { if (window.closeMobileSidebar) window.closeMobileSidebar(); });
    $("#mw-dialog").addEventListener("click", (e) => { if (e.target.id === "mw-dialog") closeDialog(null); });
    window.addEventListener("tm:themechange", () => { if (chart) chart.update("none"); });
  }

  async function init() {
    const user = await TMShell.ready;
    if (!user) return;
    ME = user;
    if (typeof setupSidebarControls === "function") setupSidebarControls();
    bindDelegation();
    bindTabs();
    $("#mw-stats").innerHTML = `<div class="mw-stat">${tmSkeleton(3)}</div><div class="mw-stat">${tmSkeleton(3)}</div>`;
    try { await loadTasks(); await loadSummary(); }
    catch (e) { $("#mw-stats").innerHTML = tmErrorBox("Could not load your day", e.message); }
    loadBanners();
    let start = (location.hash || "").replace("#", "");
    if (!LOADERS[start]) { try { start = localStorage.getItem("tm_mywork_tab") || "focus"; } catch (_) { start = "focus"; } }
    if (!LOADERS[start]) start = "focus";
    activate(start, false);
    window.TM_EXTRA_COMMANDS = Object.keys(LOADERS).map(k => ({ label: `My Work: ${document.getElementById("tab-" + k).textContent}`, hint: "Open tab", action: () => activate(k, true) }));
  }

  init();
})();
