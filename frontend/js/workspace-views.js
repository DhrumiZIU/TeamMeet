/* ==========================================================================
   frontend/js/workspace-views.js — timeline (SVG roadmap with dependency
   arrows), calendar, reports (Chart.js via TMTheme.dataset → colour-blind
   markers/patterns, live re-theme) and search with saved filters.
   ========================================================================== */
(function () {
  "use strict";
  const WS = window.WS;
  const { $, esc, api, download, fmtDate, options, can, errMessage } = WS.util;
  const S = WS.state;

  // ── Timeline ─────────────────────────────────────────────────────────────────
  const SVG_NS = "http://www.w3.org/2000/svg";
  async function renderTimeline() {
    const host = $("#ws-timeline");
    host.innerHTML = tmSkeleton(4);
    try {
      const data = await api(`/workspace/timeline?project_id=${encodeURIComponent(S.project.id)}&limit=100`);
      if (!data.items.length) { host.innerHTML = tmEmpty("No epics yet", "Create an Epic with a start and due date to plan the roadmap."); return; }
      const items = data.items.map(i => Object.assign({}, i, { s: new Date(i.start).getTime(), e: new Date(i.end).getTime() }));
      const DAY = 86400000;
      const min = Math.min(...items.map(i => i.s), Date.now()) - 3 * DAY;
      const max = Math.max(...items.map(i => i.e), Date.now()) + 3 * DAY;
      const W = 1000, LABEL = 230, ROW = 34, TOP = 28, H = TOP + items.length * ROW + 10;
      const x = (t) => LABEL + ((t - min) / (max - min)) * (W - LABEL - 10);
      const parts = [];
      const cursor = new Date(min);
      cursor.setDate(1);
      while (cursor.getTime() <= max) {
        const cx = x(Math.max(cursor.getTime(), min));
        parts.push(`<line class="ws-tl-grid" x1="${cx}" y1="${TOP - 6}" x2="${cx}" y2="${H}"/>`);
        parts.push(`<text class="ws-tl-month" x="${cx + 4}" y="16">${esc(cursor.toLocaleDateString(undefined, { month: "short", year: "2-digit" }))}</text>`);
        cursor.setMonth(cursor.getMonth() + 1);
      }
      const pos = {};
      items.forEach((it, i) => {
        const y = TOP + i * ROW;
        const x1 = x(it.s), x2 = Math.max(x(it.e), x1 + 6);
        pos[it.id] = { x1, x2, y: y + ROW / 2 - 2 };
        const pct = it.progress.total ? it.progress.done / it.progress.total : (it.category === "done" ? 1 : 0);
        parts.push(`<text class="ws-tl-key" x="6" y="${y + 15}">${esc(it.key)}</text>`);
        parts.push(`<text class="ws-tl-label" x="6" y="${y + 28}">${esc(it.title.length > 30 ? it.title.slice(0, 29) + "…" : it.title)}</text>`);
        parts.push(`<rect class="ws-tl-bar ${esc(it.category || "todo")}" x="${x1}" y="${y + 6}" width="${x2 - x1}" height="${ROW - 14}" rx="4"><title>${esc(it.key)} ${esc(it.title)}: ${esc(fmtDate(it.start))} → ${esc(fmtDate(it.end))}</title></rect>`);
        if (pct > 0) parts.push(`<rect class="ws-tl-fill" x="${x1}" y="${y + ROW - 12}" width="${(x2 - x1) * pct}" height="4" rx="2"/>`);
      });
      const today = x(Date.now());
      parts.push(`<line class="ws-tl-today" x1="${today}" y1="${TOP - 6}" x2="${today}" y2="${H}"><title>Today</title></line>`);
      data.dependencies.forEach(d => {
        const a = pos[d.from], b = pos[d.to];
        if (!a || !b) return;
        const mid = Math.max(a.x2 + 12, (a.x2 + b.x1) / 2);
        parts.push(`<path class="ws-tl-dep" d="M${a.x2} ${a.y} H${mid} V${b.y} H${b.x1 - 6}" marker-end="url(#ws-arrow)"/>`);
      });
      const summary = `${items.length} epics; ${data.dependencies.length} blocking dependencies`;
      host.innerHTML = `<div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><svg class="ws-timeline-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(summary)}" xmlns="${SVG_NS}">
        <defs><marker id="ws-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path class="ws-tl-arrow" d="M0 0L10 5L0 10z"/></marker></defs>
        ${parts.join("")}</svg></div>
        <details><summary>Timeline as a table</summary><div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table"><caption class="tm-sr-only">Epics</caption>
        <thead><tr><th scope="col">Epic</th><th scope="col">Start</th><th scope="col">Due</th><th scope="col">Progress</th><th scope="col">Blocks</th></tr></thead><tbody>
        ${items.map(it => `<tr><td><button type="button" class="ws-link-btn" data-act="open-issue" data-id="${esc(it.id)}">${esc(it.key)}</button> ${esc(it.title)}</td>
          <td>${esc(fmtDate(it.start))}</td><td>${esc(fmtDate(it.end))}</td><td>${esc(it.progress.done)}/${esc(it.progress.total)}</td>
          <td>${esc(data.dependencies.filter(d => d.from === it.id).map(d => (items.find(x => x.id === d.to) || {}).key).join(", ") || "—")}</td></tr>`).join("")}
        </tbody></table></div></details>`;
    } catch (e) { host.innerHTML = tmErrorBox("Timeline unavailable", errMessage(e)); }
  }

  // ── Calendar ─────────────────────────────────────────────────────────────────
  let calMonth = new Date();
  calMonth.setDate(1);
  async function renderCalendar() {
    const host = $("#ws-calendar");
    const y = calMonth.getFullYear(), m = calMonth.getMonth();
    const label = calMonth.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    $("#ws-cal-title").textContent = `Calendar — ${label}`;
    host.innerHTML = tmSkeleton(4);
    try {
      const month = `${y}-${String(m + 1).padStart(2, "0")}`;
      const data = await api(`/workspace/calendar?project_id=${encodeURIComponent(S.project.id)}&month=${month}&limit=200`);
      const byDay = {};
      data.items.forEach(i => { const d = new Date(i.due).getDate(); (byDay[d] = byDay[d] || []).push(i); });
      const first = new Date(y, m, 1);
      const lead = (first.getDay() + 6) % 7;
      const days = new Date(y, m + 1, 0).getDate();
      const today = new Date();
      const cells = [];
      ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].forEach(d => cells.push(`<div class="ws-cal-dow" aria-hidden="true">${d}</div>`));
      for (let i = 0; i < lead; i++) cells.push(`<div class="ws-cal-day out empty-day" aria-hidden="true"></div>`);
      for (let d = 1; d <= days; d++) {
        const list = byDay[d] || [];
        const isToday = today.getFullYear() === y && today.getMonth() === m && today.getDate() === d;
        const dateLabel = new Date(y, m, d).toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric" });
        cells.push(`<div class="ws-cal-day${isToday ? " today" : ""}${list.length ? "" : " empty-day"}" role="group" aria-label="${esc(dateLabel)}: ${list.length} due">
          <span class="ws-cal-num">${d}</span>
          ${list.map(i => `<button type="button" class="ws-cal-chip${i.category === "done" ? " done" : ""}" data-act="open-issue" data-id="${esc(i.id)}" title="${esc(i.title)}">${esc(i.key)} ${esc(i.title)}</button>`).join("")}</div>`);
      }
      host.innerHTML = (data.items.length ? "" : tmEmpty("Nothing due this month", "Issues with a due date appear here.")) +
        `<div class="ws-cal-grid">${cells.join("")}</div>`;
    } catch (e) { host.innerHTML = tmErrorBox("Calendar unavailable", errMessage(e)); }
  }
  Object.assign(WS.actions, {
    "cal-prev": () => { calMonth.setMonth(calMonth.getMonth() - 1); renderCalendar(); },
    "cal-next": () => { calMonth.setMonth(calMonth.getMonth() + 1); renderCalendar(); },
    "cal-today": () => { calMonth = new Date(); calMonth.setDate(1); renderCalendar(); },
  });

  // ── Reports ──────────────────────────────────────────────────────────────────
  let chart = null;
  const SPRINT_REPORTS = ["burndown", "burnup", "sprint"];
  function drawChart(type, labels, datasets, opts = {}) {
    $("#ws-report-chart-box").hidden = false;
    if (chart) chart.destroy();
    if (typeof Chart === "undefined") return;
    const kind = type === "bar" ? "bar" : "line";
    chart = new Chart($("#ws-report-chart"), {
      type,
      data: { labels, datasets: datasets.map((d, i) => TMTheme.dataset(d, d.series ?? i, kind)) },
      options: Object.assign({ responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
        plugins: { legend: { position: "bottom" } }, scales: { y: { beginAtZero: true, stacked: Boolean(opts.stacked) }, x: { stacked: Boolean(opts.stacked) } } }, opts.extra || {}),
    });
    $("#ws-report-chart").setAttribute("aria-label", opts.label || "Report chart");
  }
  function hideChart() { if (chart) { chart.destroy(); chart = null; } $("#ws-report-chart-box").hidden = true; }
  function stats(items) {
    return `<div class="ws-stat-grid">${items.map(([k, v]) => `<div class="ws-stat"><b>${esc(v ?? "—")}</b><span>${esc(k)}</span></div>`).join("")}</div>`;
  }
  function issueTable(title, rows) {
    return `<h3 class="ws-h3">${esc(title)} (${rows.length})</h3>` + (rows.length ? `<div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table">
      <thead><tr><th scope="col">Key</th><th scope="col">Summary</th><th scope="col">Status</th><th scope="col">Points</th><th scope="col">Carried</th></tr></thead>
      <tbody>${rows.map(r => `<tr><td><button type="button" class="ws-link-btn ws-key" data-act="open-issue" data-id="${esc(r.id)}">${esc(r.key)}</button></td>
      <td>${esc(r.title)}</td><td>${tmStatusPill(r.status || "To Do", r.category)}</td><td>${esc(r.points ?? "—")}</td><td>${esc(r.carry_forward_count)}</td></tr>`).join("")}</tbody></table></div>` : `<p class="ws-muted">None</p>`);
  }

  async function loadSprintsForReports() {
    const res = await api(`/workspace/projects/${encodeURIComponent(S.project.id)}/sprints?limit=50`);
    const sel = $("#ws-report-sprint");
    const keep = sel.value;
    sel.innerHTML = res.items.length ? options(res.items, keep, s => `${s.name} (${s.state})`, s => s.id) : `<option value="">No sprints yet</option>`;
    if (!keep) { const active = res.items.find(s => s.state === "active"); if (active) sel.value = active.id; }
  }

  async function renderReports() {
    const kind = $("#ws-report-kind").value;
    const body = $("#ws-report-body");
    $("#ws-report-sprint-wrap").hidden = !SPRINT_REPORTS.includes(kind);
    body.innerHTML = tmSkeleton(3);
    const pid = encodeURIComponent(S.project.id);
    try {
      if (SPRINT_REPORTS.includes(kind)) {
        await loadSprintsForReports();
        const sid = $("#ws-report-sprint").value;
        if (!sid) { hideChart(); body.innerHTML = tmEmpty("No sprint to report on", "Create and start a sprint first."); return; }
        if (kind === "sprint") {
          hideChart();
          const r = await api(`/workspace/reports/sprint?sprint_id=${encodeURIComponent(sid)}`);
          body.innerHTML = stats([["Committed issues", r.summary.committed_issues], ["Completed issues", r.summary.completed_issues],
            ["Completed points", r.summary.completed_points], ["Carried to", r.carried_to || "—"]]) +
            issueTable("Completed", r.completed) + issueTable("Not completed", r.not_completed) +
            issueTable("Added during sprint", r.added_during_sprint) + issueTable("Removed from sprint", r.removed);
          return;
        }
        const r = await api(`/workspace/reports/${kind}?sprint_id=${encodeURIComponent(sid)}`);
        const unit = r.unit === "points" ? "story points" : "issues";
        if (kind === "burndown") {
          drawChart("line", r.labels, [{ label: "Ideal", data: r.ideal, series: 7 }, { label: `Remaining ${unit}`, data: r.remaining, series: 0 }],
            { label: `Burndown in ${unit}` });
        } else {
          drawChart("line", r.labels, [{ label: "Scope", data: r.scope, series: 7 }, { label: `Completed ${unit}`, data: r.completed, series: 3 }],
            { label: `Burnup in ${unit}` });
        }
        body.innerHTML = `<p class="ws-hint">Measured in ${esc(unit)}.</p>`;
      } else if (kind === "velocity") {
        const r = await api(`/workspace/reports/velocity?project_id=${pid}`);
        if (!r.sprints.length) { hideChart(); body.innerHTML = tmEmpty("No completed sprints yet", "Velocity appears after the first sprint is completed."); return; }
        drawChart("bar", r.sprints.map(s => s.name), [{ label: "Committed", data: r.sprints.map(s => s.committed), series: 0 },
          { label: "Completed", data: r.sprints.map(s => s.completed), series: 3 }], { label: "Velocity per sprint" });
        body.innerHTML = stats([["Average velocity", r.average_velocity], ["Sprints", r.sprints.length]]);
      } else if (kind === "cfd") {
        const r = await api(`/workspace/reports/cumulative-flow?project_id=${pid}&days=30`);
        const names = { done: "Done", blocked: "Blocked", progress: "In progress", todo: "To do" };
        drawChart("line", r.labels, ["done", "blocked", "progress", "todo"].map((c, i) => ({ label: names[c], data: r.series[c], fill: true, series: [3, 4, 0, 7][i] })),
          { stacked: true, label: "Cumulative flow by status category" });
        body.innerHTML = `<p class="ws-hint">Issues per status category at the end of each day (last 30 days).</p>`;
      } else if (kind === "cycle") {
        const r = await api(`/workspace/reports/cycle-time?project_id=${pid}&days=90`);
        drawChart("bar", r.cycle_time.histogram.map(b => b.bucket), [{ label: "Cycle time", data: r.cycle_time.histogram.map(b => b.count), series: 0 },
          { label: "Lead time", data: r.lead_time.histogram.map(b => b.count), series: 2 }], { label: "Cycle and lead time distribution" });
        body.innerHTML = stats([["Resolved (90d)", r.lead_time.count], ["Avg cycle (days)", r.cycle_time.average], ["Median cycle", r.cycle_time.median],
          ["85th pct cycle", r.cycle_time.p85], ["Avg lead (days)", r.lead_time.average], ["85th pct lead", r.lead_time.p85]]);
      } else if (kind === "created") {
        const r = await api(`/workspace/reports/created-vs-resolved?project_id=${pid}&days=30`);
        drawChart("line", r.labels, [{ label: "Created", data: r.created, series: 4 }, { label: "Resolved", data: r.resolved, series: 3 },
          { label: "Open delta (cumulative)", data: r.open_delta, series: 0 }], { label: "Created versus resolved issues" });
        body.innerHTML = stats([["Created (30d)", r.created.reduce((a, b) => a + b, 0)], ["Resolved (30d)", r.resolved.reduce((a, b) => a + b, 0)]]);
      } else if (kind === "capacity") {
        await renderCapacity(body);
      }
    } catch (e) { hideChart(); body.innerHTML = tmErrorBox("Report unavailable", errMessage(e)); }
  }

  let whatIf = new Set();
  async function renderCapacity(body) {
    const q = whatIf.size ? `&what_if_leave=${encodeURIComponent(Array.from(whatIf).join(","))}` : "";
    const r = await api(`/workspace/reports/capacity?project_id=${encodeURIComponent(S.project.id)}${q}`);
    if (!r.members.length) { hideChart(); body.innerHTML = tmEmpty("No team members with work here", "Assign sprint issues to see capacity."); return; }
    drawChart("bar", r.members.map(m => m.full_name), [{ label: "Capacity (h)", data: r.members.map(m => m.capacity_hours), series: 3 },
      { label: "Load (h)", data: r.members.map(m => m.load_hours), series: 4 }], { label: "Capacity versus load per person" });
    body.innerHTML = stats([["Working days", r.working_days], ["Team capacity (h)", r.totals.capacity_hours], ["Team load (h)", r.totals.load_hours]]) +
      `<fieldset class="ws-template"><legend>What-if leave</legend><div class="ws-inline">${r.members.map(m => `<label class="ws-check"><input type="checkbox" data-whatif="${esc(m.user_id)}"${whatIf.has(m.user_id) ? " checked" : ""}/> ${esc(m.full_name)}</label>`).join("")}</div></fieldset>
      <div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table"><thead><tr><th scope="col">Member</th><th scope="col">Leave days</th><th scope="col">Capacity</th><th scope="col">Load</th><th scope="col">Utilization</th><th scope="col">Fair score</th></tr></thead>
      <tbody>${r.members.map(m => `<tr><td>${esc(m.full_name)}${m.on_leave ? ' <span class="ws-badge-warn">on leave</span>' : ""}</td><td>${esc(m.leave_days)}</td>
        <td>${esc(m.capacity_hours)} h</td><td>${esc(m.load_hours)} h</td>
        <td class="${m.over_capacity ? "ws-badge-err" : "ws-badge-ok"}">${m.utilization == null ? "—" : esc(m.utilization) + "%"}${m.over_capacity ? " (over)" : ""}</td>
        <td>${esc(m.fair_score ?? "—")}</td></tr>`).join("")}</tbody></table></div>
      <h3 class="ws-h3">Reassignment suggestions</h3>
      ${r.suggestions.length ? `<ul class="ws-plan-list">${r.suggestions.map(s => `<li><span class="ws-key">${esc(s.issue_key)}</span> ${esc(s.title)} — ${esc(s.reason)}
        ${can.supervisor() && can.write() ? `<button type="button" class="btn btn-ghost btn-sm" data-act="reassign" data-id="${esc(s.issue_id)}" data-to="${esc(s.to_user_id)}">Reassign to ${esc(s.to_user)}</button>` : ""}</li>`).join("")}</ul>` : `<p class="ws-muted">No reassignment needed.</p>`}`;
  }
  Object.assign(WS.actions, {
    reassign: async (el) => {
      const before = await api(`/workspace/issues/${encodeURIComponent(el.dataset.id)}`);
      await api(`/workspace/issues/${encodeURIComponent(el.dataset.id)}`, { method: "PATCH", json: { assignee_id: el.dataset.to } });
      tmUndoToast(`${before.key} reassigned`, async () => {
        await api(`/workspace/issues/${encodeURIComponent(before.id)}`, { method: "PATCH", json: { assignee_id: before.assignee_id } });
        renderReports();
      });
      renderReports();
    },
  });
  document.addEventListener("change", (ev) => {
    if (ev.target.id === "ws-report-kind" || ev.target.id === "ws-report-sprint") renderReports();
    if (ev.target.dataset && ev.target.dataset.whatif) {
      if (ev.target.checked) whatIf.add(ev.target.dataset.whatif); else whatIf.delete(ev.target.dataset.whatif);
      renderReports();
    }
  });
  window.addEventListener("tm:themechange", () => { if (chart && window.TMTheme) TMTheme.retheme(); });

  // ── Search & saved filters ───────────────────────────────────────────────────
  let lastQuery = "";
  function showQueryError(err, q) {
    const out = $("#ws-query-error");
    if (!err) { out.textContent = ""; $("#ws-query").removeAttribute("aria-invalid"); return; }
    const pos = Math.min(err.position || 0, q.length);
    out.textContent = `${err.message}\n${q}\n${" ".repeat(pos)}^`;
    $("#ws-query").setAttribute("aria-invalid", "true");
  }
  async function runSearch(q) {
    const host = $("#ws-results");
    host.innerHTML = tmSkeleton(3);
    lastQuery = q;
    try {
      const pq = S.project ? `project_id=${encodeURIComponent(S.project.id)}&` : "";
      const res = await api(`/workspace/issues?${pq}limit=100&q=${encodeURIComponent(q)}`);
      showQueryError(null);
      host.innerHTML = res.items.length ? `<p class="ws-hint">${esc(res.total)} result(s)${res.total > res.items.length ? `, showing ${res.items.length}` : ""}</p>
        <div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table"><thead><tr><th scope="col">Key</th><th scope="col">Summary</th><th scope="col">Status</th><th scope="col">Priority</th><th scope="col">Assignee</th><th scope="col">Due</th></tr></thead>
        <tbody>${res.items.map(i => `<tr class="ws-selectable" data-issue-id="${esc(i.id)}" tabindex="0"><td><button type="button" class="ws-link-btn ws-key" data-act="open-issue" data-id="${esc(i.id)}">${esc(i.key)}</button></td>
        <td>${esc(i.title)}</td><td>${WS.util.statusPill(i)}</td><td>${tmPriorityBadge(i.priority)}</td><td>${esc(i.assignee_name || "Unassigned")}</td><td>${esc(fmtDate(i.due))}</td></tr>`).join("")}</tbody></table></div>`
        : tmEmpty("No matching issues", "Try widening the query.");
    } catch (e) {
      if (e.status === 422 && e.detail && typeof e.detail === "object") { showQueryError(e.detail, q); host.innerHTML = ""; }
      else host.innerHTML = tmErrorBox("Search failed", errMessage(e));
    }
  }
  let validateTimer = null;
  $("#ws-query").addEventListener("input", () => {
    clearTimeout(validateTimer);
    validateTimer = setTimeout(async () => {
      const q = $("#ws-query").value;
      try {
        const r = await api("/workspace/query/validate", { method: "POST", json: { q } });
        showQueryError(r.ok ? null : r.error, q);
      } catch (_) { /* validation is best-effort */ }
    }, 350);
  });
  $("#ws-search-form").addEventListener("submit", (ev) => { ev.preventDefault(); runSearch($("#ws-query").value); });

  async function renderFilters() {
    const host = $("#ws-filters");
    try {
      const res = await api("/workspace/filters?limit=100");
      host.innerHTML = res.items.length ? res.items.map(f => `<div class="ws-filter-item"><div>
        <button type="button" class="ws-link-btn" data-act="run-filter" data-q="${esc(f.query)}">${esc(f.name)}</button>${f.shared ? ' <span class="ws-chip">shared</span>' : ""}
        <br/><code>${esc(f.query)}</code></div>
        ${f.mine && can.write() ? `<button type="button" class="ws-icon-btn" data-act="delete-filter" data-id="${esc(f.id)}" aria-label="Delete filter ${esc(f.name)}">×</button>` : ""}</div>`).join("")
        : tmEmpty("No saved filters", "Run a query and save it here.");
    } catch (e) { host.innerHTML = tmErrorBox("Filters unavailable", errMessage(e)); }
  }
  Object.assign(WS.actions, {
    "run-filter": (el) => { $("#ws-query").value = el.dataset.q; runSearch(el.dataset.q); },
    "delete-filter": async (el) => { await api(`/workspace/filters/${encodeURIComponent(el.dataset.id)}`, { method: "DELETE" }); renderFilters(); },
    "save-filter": async () => {
      const name = $("#ws-filter-name").value.trim();
      const q = $("#ws-query").value.trim();
      if (!name || !q) { showToast("Enter a query and a filter name.", true); return; }
      try {
        await api("/workspace/filters", { method: "POST", json: { name, query: q, shared: $("#ws-filter-shared").checked } });
        $("#ws-filter-name").value = "";
        showToast("Filter saved");
        renderFilters();
      } catch (e) { if (e.detail && typeof e.detail === "object") showQueryError(e.detail, q); else showToast(errMessage(e), true); }
    },
    "export-csv": async () => {
      const q = $("#ws-query").value.trim() || lastQuery;
      const pq = S.project ? `project_id=${encodeURIComponent(S.project.id)}&` : "";
      try { await download(`/workspace/export.csv?${pq}q=${encodeURIComponent(q)}`, "workspace-issues.csv"); }
      catch (e) { showToast(errMessage(e), true); }
    },
  });

  async function renderSearch() {
    renderFilters();
    if (!$("#ws-results").innerHTML.trim()) runSearch($("#ws-query").value || "ORDER BY updated DESC");
  }

  Object.assign(WS.views, {
    timeline: { render: renderTimeline },
    calendar: { render: renderCalendar },
    reports: { render: renderReports },
    search: { render: renderSearch },
  });
})();
