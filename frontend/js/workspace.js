/* ==========================================================================
   frontend/js/workspace.js — Phase 3 Local Project & Sprint Workspace: core state, API
   helper, project/sprint header, board (drag & drop + "Move to" menu),
   backlog (ranking, sprint planning, bulk edit with undo), issue drawer,
   create dialog, keyboard shortcuts and command-palette entries.
   Views live in workspace-views.js and workspace-admin.js (window.WS.views).
   CSP-strict: no inline handlers/styles; every user string goes through escapeHtml.
   ========================================================================== */
(function () {
  "use strict";

  const WS = (window.WS = window.WS || {});
  WS.views = WS.views || {};
  const S = (WS.state = {
    user: null, meta: null, projects: [], project: null, workflow: null, board: null, backlog: null,
    users: [], tab: "board", selectedIds: new Set(), selection: -1, issue: null, lastFocus: null,
  });

  // ── Utilities ────────────────────────────────────────────────────────────────
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const esc = (v) => escapeHtml(v);
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (_) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) { /* private mode */ } },
  };

  function initials(name) {
    const p = String(name || "?").trim().split(/\s+/);
    return ((p[0] || "?")[0] + (p[1] ? p[1][0] : "")).toUpperCase();
  }
  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? "—" : d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  }
  function dateInput(iso) { return iso ? String(iso).slice(0, 10) : ""; }
  function errMessage(e) { return (e && e.message) || String(e); }

  async function api(path, opts = {}) {
    const o = Object.assign({}, opts);
    if (o.json !== undefined) {
      o.body = JSON.stringify(o.json);
      o.headers = Object.assign({ "Content-Type": "application/json" }, o.headers || {});
      delete o.json;
    }
    const r = await apiFetch(path, o);
    const ct = r.headers.get("content-type") || "";
    const data = ct.includes("application/json") ? await r.json() : null;
    if (!r.ok) {
      const d = data && data.detail;
      const msg = typeof d === "string" ? d : (d && d.message) ? d.message : `Request failed (${r.status})`;
      const err = new Error(msg);
      err.status = r.status;
      err.detail = d;
      throw err;
    }
    return data;
  }

  async function download(path, fallbackName) {
    const r = await apiFetch(path);
    if (!r.ok) throw new Error(r.status === 401 ? "Re-verification is required to export." : `Download failed (${r.status})`);
    const blob = await r.blob();
    const cd = r.headers.get("content-disposition") || "";
    const m = /filename="([^"]+)"/.exec(cd);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = (m && m[1]) || fallbackName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  // ── Capabilities ─────────────────────────────────────────────────────────────
  const can = {
    write: () => S.user && S.user.role !== "auditor",
    supervisor: () => S.user && ["sub_manager", "manager", "admin"].includes(S.user.role),
    org: () => S.user && ["manager", "admin"].includes(S.user.role),
    manage: () => Boolean(S.project && S.project.can_manage),
    configure: () => Boolean(S.project && S.project.can_configure),
  };
  function applyCapabilities(root = document) {
    $$("[data-needs]", root).forEach(el => {
      const ok = el.dataset.needs.split(",").every(n => (can[n] ? can[n]() : true));
      el.hidden = !ok;
    });
    $$("[data-roles]", root).forEach(el => {
      const ok = el.dataset.roles.split(",").includes(S.user.role);
      if (el.tagName === "OPTION") el.disabled = !ok;
      el.hidden = !ok;
    });
    $("#ws-create-btn").hidden = !can.write();
    $("#ws-readonly-note").hidden = can.write();
  }

  // ── Small render helpers ─────────────────────────────────────────────────────
  const TYPE_ICON = {
    Epic: '<path d="M13 2L4 14h7l-1 8 9-12h-7z"/>',
    Story: '<path d="M6 3h12v18l-6-4-6 4z"/>',
    Task: '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M8 12l3 3 5-6"/>',
    "Sub-task": '<rect x="3" y="3" width="8" height="8" rx="1"/><rect x="13" y="13" width="8" height="8" rx="1"/><path d="M7 11v6h6"/>',
    Bug: '<circle cx="12" cy="13" r="6"/><path d="M12 7V4M6 13H3m18 0h-3M7 8L5 6m12 2l2-2"/>',
  };
  function typeBadge(type) {
    const t = TYPE_ICON[type] ? type : "Task";
    return `<span class="ws-type ws-type-${esc(t.toLowerCase().replace("-", ""))}"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${TYPE_ICON[t]}</svg>${esc(t)}</span>`;
  }
  function avatar(name) {
    return name ? `<span class="ws-avatar" title="${esc(name)}" aria-label="Assignee ${esc(name)}" role="img">${esc(initials(name))}</span>`
      : `<span class="ws-avatar empty" role="img" aria-label="Unassigned">?</span>`;
  }
  function statusPill(issue) { return tmStatusPill(issue.status || "To Do", issue.category || "todo"); }
  function options(list, selected, labelFn = (x) => x, valueFn = (x) => x) {
    return list.map(x => `<option value="${esc(valueFn(x))}"${String(valueFn(x)) === String(selected ?? "") ? " selected" : ""}>${esc(labelFn(x))}</option>`).join("");
  }
  function userOptions(selected, includeNone = true) {
    return (includeNone ? `<option value="">Unassigned</option>` : "") +
      options(S.users, selected, u => u.full_name + " (@" + u.username + ")", u => u.id);
  }
  function statusOptions(selected) {
    return options((S.workflow && S.workflow.statuses) || [], selected, s => s.name, s => s.name);
  }
  WS.util = { $, $$, esc, api, download, fmtDate, dateInput, typeBadge, avatar, statusPill, options, userOptions,
              statusOptions, can, store, errMessage };

  // ── Dialogs (focus trap + Escape) ────────────────────────────────────────────
  const openStack = [];
  function openDialog(id) {
    const ov = document.getElementById(id);
    if (!ov) return;
    S.lastFocus = document.activeElement;
    ov.hidden = false;
    openStack.push(ov);
    const first = ov.querySelector("input:not([type=hidden]):not([disabled]), textarea, select, button");
    setTimeout(() => (first || ov).focus(), 20);
  }
  function closeDialog() {
    const ov = openStack.pop();
    if (!ov) return;
    ov.hidden = true;
    if (ov.id === "ws-issue-overlay") S.issue = null;
    if (S.lastFocus && document.body.contains(S.lastFocus)) S.lastFocus.focus();
  }
  document.addEventListener("keydown", (ev) => {
    const ov = openStack[openStack.length - 1];
    if (!ov) return;
    if (ev.key === "Escape") { ev.preventDefault(); closeDialog(); return; }
    if (ev.key !== "Tab") return;
    const f = $$("a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])", ov)
      .filter(el => !el.closest("[hidden]"));
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
    else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
  });
  document.addEventListener("click", (ev) => {
    const ov = ev.target.classList && ev.target.classList.contains("ws-overlay") ? ev.target : null;
    if (ov && openStack[openStack.length - 1] === ov) closeDialog();
  });

  /** Generic form dialog → resolves with {name: value} or null when cancelled. */
  function formDialog({ title, fields, submitLabel = "Save", intro = "" }) {
    return new Promise((resolve) => {
      const form = $("#ws-prompt-form");
      $("#ws-prompt-title").textContent = title;
      form.innerHTML = (intro ? `<p class="ws-hint">${esc(intro)}</p>` : "") + `<div class="ws-form-grid">` + fields.map((f, i) => {
        const id = `ws-pf-${i}`;
        const req = f.required ? " required aria-required=\"true\"" : "";
        let control;
        if (f.type === "textarea") control = `<textarea id="${id}" name="${esc(f.name)}" class="input" rows="4"${req} aria-label="${esc(f.label)}">${esc(f.value || "")}</textarea>`;
        else if (f.type === "select") control = `<select id="${id}" name="${esc(f.name)}" class="input"${req} aria-label="${esc(f.label)}">${f.options.map(o => `<option value="${esc(o.value)}"${o.value === f.value ? " selected" : ""}>${esc(o.label)}</option>`).join("")}</select>`;
        else control = `<input id="${id}" name="${esc(f.name)}" class="input" type="${esc(f.type || "text")}" value="${esc(f.value || "")}"${req} aria-label="${esc(f.label)}"/>`;
        return `<div class="${f.type === "textarea" ? "ws-span" : ""}"><label for="${id}">${esc(f.label)}</label>${control}</div>`;
      }).join("") + `</div><p class="ws-query-error" role="alert" id="ws-pf-error"></p>
        <div class="ws-modal-actions"><button type="button" class="btn btn-ghost" data-act="close-dialog">Cancel</button>
        <button type="submit" class="btn btn-primary">${esc(submitLabel)}</button></div>`;
      let settled = false;
      const finish = (v) => { if (settled) return; settled = true; form.removeEventListener("submit", onSubmit); obs.disconnect(); resolve(v); };
      const onSubmit = (ev) => {
        ev.preventDefault();
        const out = {};
        for (const f of fields) {
          const el = form.elements[f.name];
          const v = (el.value || "").trim();
          if (f.required && !v) { $("#ws-pf-error").textContent = `${f.label} is required.`; el.focus(); return; }
          out[f.name] = v;
        }
        finish(out);
        closeDialog();
      };
      form.addEventListener("submit", onSubmit);
      const ov = $("#ws-prompt-overlay");
      const obs = new MutationObserver(() => { if (ov.hidden) finish(null); });
      obs.observe(ov, { attributes: true, attributeFilter: ["hidden"] });
      openDialog("ws-prompt-overlay");
    });
  }
  async function confirmDialog(title, intro, label = "Confirm") {
    return (await formDialog({ title, intro, fields: [], submitLabel: label })) !== null;
  }
  WS.dialog = { open: openDialog, close: closeDialog, form: formDialog, confirm: confirmDialog };

  // ── Projects & sprint header ─────────────────────────────────────────────────
  async function loadProjects() {
    const res = await api("/workspace/projects?limit=200");
    S.projects = res.items;
    const sel = $("#ws-project");
    sel.innerHTML = options(S.projects, "", p => `${p.key} — ${p.name}`, p => p.id);
    const saved = store.get("tm_ws_project");
    const pick = S.projects.find(p => p.id === saved) || S.projects[0];
    if (pick) sel.value = pick.id;
    return pick;
  }
  async function selectProject(id) {
    S.project = S.projects.find(p => p.id === id) || null;
    if (!S.project) return;
    store.set("tm_ws_project", id);
    S.selectedIds.clear();
    S.workflow = await api(`/workspace/projects/${encodeURIComponent(id)}/workflow`);
    applyCapabilities();
    await renderTab();
  }
  WS.reloadProjects = async () => { const keep = S.project && S.project.id; await loadProjects(); if (keep) $("#ws-project").value = keep; await selectProject($("#ws-project").value); };

  function renderSprintHeader(sprint) {
    const el = $("#ws-sprint-header");
    const isSup = can.supervisor();
    const quickNav = `
      <div class="ws-sprint-actions">
        ${isSup ? `<a class="btn btn-sm" href="/pages/manager.html#voice">Live Voice Host</a>` : ""}
        <a class="btn btn-sm" href="/pages/meetings.html">Meetings &amp; Review</a>
        ${sprint && can.manage() ? `<button type="button" class="btn btn-sm" data-act="complete-sprint" data-id="${esc(sprint.id)}">Complete sprint</button>` : `<button type="button" class="btn btn-sm" data-act="tab" data-tab="backlog">Open backlog</button>`}
      </div>`;
    if (!sprint) {
      el.innerHTML = `<div class="ws-sprint-meta"><h2>No active sprint</h2><p>${esc(S.project ? S.project.name : "")} — plan and start a sprint from the Backlog tab, or review recent meetings.</p></div>${quickNav}`;
      return;
    }
    const counts = sprint.counts || {};
    const totalIssues = sprint.issue_count || 0;
    const doneIssues = counts.done || 0;
    const progIssues = counts.progress || 0;
    const blockedIssues = counts.blocked || 0;
    const total = sprint.total_points || totalIssues || 0;
    const done = sprint.total_points ? (sprint.done_points || 0) : doneIssues;
    const pct = total ? Math.round((100 * done) / total) : 0;
    el.innerHTML = `<div class="ws-sprint-meta">
        <h2>${esc(sprint.name)}</h2>
        <p>${esc(fmtDate(sprint.start_date))} → ${esc(fmtDate(sprint.end_date))}${sprint.goal ? " · " + esc(sprint.goal) : ""}</p>
        <div class="ws-progress" role="progressbar" aria-label="Sprint progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><div class="ws-progress-fill" data-w="${pct}" style="width:${pct}%"></div></div>
        <p>${esc(done)} of ${esc(total)} ${sprint.total_points ? "points" : "issues"} done (${pct}%)</p>
      </div>
      <div class="ws-sprint-kpis">
        <div class="ws-sprint-kpi"><span>Progress</span><strong>${pct}%</strong></div>
        <div class="ws-sprint-kpi"><span>Done / Total</span><strong>${esc(doneIssues)} / ${esc(totalIssues)}</strong></div>
        <div class="ws-sprint-kpi"><span>In Progress</span><strong>${esc(progIssues)}</strong></div>
        <div class="ws-sprint-kpi"><span>Blocked</span><strong>${esc(blockedIssues)}</strong></div>
      </div>
      ${quickNav}`;
  }

  // ── Board ────────────────────────────────────────────────────────────────────
  function boardCard(issue) {
    const moves = S.workflow.statuses.filter(s => s.name !== issue.status);
    return `<li><article class="ws-card ws-selectable" draggable="${can.write()}" data-issue-id="${esc(issue.id)}" tabindex="0" aria-label="${esc(issue.key)} ${esc(issue.title)}">
      <div class="ws-card-top"><span class="ws-key">${esc(issue.key)}</span>${typeBadge(issue.type)}</div>
      <button type="button" class="ws-card-title" data-act="open-issue" data-id="${esc(issue.id)}">${esc(issue.title)}</button>
      ${issue.category === "blocked" && issue.blocker_note ? `<div class="ws-blocker">Blocked: ${esc(issue.blocker_note)}</div>` : ""}
      ${issue.labels.length ? `<div class="ws-inline">${issue.labels.map(l => `<span class="ws-chip">${esc(l)}</span>`).join("")}</div>` : ""}
      <div class="ws-card-meta">${tmPriorityBadge(issue.priority)}
        ${issue.story_points != null ? `<span class="ws-points" aria-label="${esc(issue.story_points)} story points">${esc(issue.story_points)}</span>` : ""}
        ${avatar(issue.assignee_name)}</div>
      ${can.write() ? `<label class="tm-sr-only" for="mv-${esc(issue.id)}">Move ${esc(issue.key)} to</label>
      <select class="input ws-move" id="mv-${esc(issue.id)}" data-act="move" data-id="${esc(issue.id)}" aria-label="Move ${esc(issue.key)} to">
        <option value="">Move to…</option>${moves.map(s => `<option value="${esc(s.name)}">${esc(s.name)}</option>`).join("")}</select>` : ""}
    </article></li>`;
  }

  async function renderBoard() {
    const host = $("#ws-board");
    host.innerHTML = tmSkeleton(4);
    try {
      const mine = $("#ws-board-mine").checked ? "&q=" + encodeURIComponent("assignee = me") : "";
      const data = await api(`/workspace/board?project_id=${encodeURIComponent(S.project.id)}${mine}`);
      S.board = data;
      renderSprintHeader(data.sprint);
      if (!data.issues.length) {
        host.innerHTML = tmEmpty(data.sprint ? "No issues in this sprint" : "No issues yet", "Create an issue with C, or plan work in the backlog.");
        return;
      }
      host.innerHTML = data.columns.map((c, i) => {
        const items = data.issues.filter(x => (x.status || "").toLowerCase() === c.status.toLowerCase());
        const wip = c.wip_limit ? `${c.count}/${c.wip_limit}` : String(items.length);
        return `<section class="ws-col${c.over_limit ? " over-limit" : ""}" data-status="${esc(c.status)}" aria-labelledby="col-h-${i}">
          <div class="ws-col-head"><h3 id="col-h-${i}">${tmStatusPill(c.status, c.category)}</h3>
          <span class="ws-wip${c.over_limit ? " over" : ""}" aria-label="${c.wip_limit ? `WIP ${c.count} of ${c.wip_limit}` : `${items.length} issues`}">${esc(wip)}${c.over_limit ? " — over WIP limit" : ""}</span></div>
          <ul class="ws-col-list">${items.map(boardCard).join("")}</ul></section>`;
      }).join("");
      S.selection = -1;
    } catch (e) {
      host.innerHTML = tmErrorBox("Could not load the board", errMessage(e));
    }
  }

  async function moveIssue(issueId, toStatus) {
    const st = S.workflow.statuses.find(s => s.name === toStatus);
    if (!st) return;
    const body = { status: toStatus };
    const issue = findIssue(issueId);
    if (st.category === "blocked") {
      const r = await formDialog({ title: "Blocker note", intro: "Moving to a Blocked status needs a short note.",
        fields: [{ name: "note", label: "What is blocking this issue?", type: "textarea", required: true }], submitLabel: "Block issue" });
      if (!r) return renderTab();
      body.blocker_note = r.note;
    }
    if (st.category === "done" && S.project.require_proof_for_done && !(issue && issue.proof_of_work)) {
      const r = await formDialog({ title: "Proof of work", intro: "This project requires proof of work before Done.",
        fields: [{ name: "proof", label: "Link or note proving the work", type: "textarea", required: true }], submitLabel: "Mark done" });
      if (!r) return renderTab();
      body.proof = r.proof;
    }
    try {
      const res = await api(`/workspace/issues/${encodeURIComponent(issueId)}/transition`, { method: "POST", json: body });
      if (res.warnings && res.warnings.length) showToast(res.warnings.join(" "), true);
      else showToast(`${res.key} → ${res.status}`);
      if (window.TMTheme) TMTheme.announce(`${res.key} moved to ${res.status}`);
    } catch (e) { showToast(errMessage(e), true); }
    await renderTab();
  }
  WS.moveIssue = moveIssue;

  function findIssue(id) {
    const pools = [];
    if (S.board) pools.push(S.board.issues);
    if (S.backlog) { pools.push(S.backlog.backlog.items); S.backlog.sprints.forEach(s => pools.push(s.issues)); }
    for (const p of pools) { const hit = p.find(x => x.id === id); if (hit) return hit; }
    return null;
  }

  // Drag & drop (board columns and backlog rows)
  document.addEventListener("dragstart", (ev) => {
    const card = ev.target.closest && ev.target.closest("[data-issue-id]");
    if (!card || card.getAttribute("draggable") !== "true") return;
    ev.dataTransfer.setData("text/plain", card.dataset.issueId);
    ev.dataTransfer.effectAllowed = "move";
    card.classList.add("dragging");
  });
  document.addEventListener("dragend", (ev) => {
    const card = ev.target.closest && ev.target.closest("[data-issue-id]");
    if (card) card.classList.remove("dragging");
    $$(".drag-over").forEach(x => x.classList.remove("drag-over"));
  });
  document.addEventListener("dragover", (ev) => {
    const zone = ev.target.closest && ev.target.closest(".ws-col, .ws-row, .ws-rows");
    if (!zone) return;
    ev.preventDefault();
    $$(".drag-over").forEach(x => x !== zone && x.classList.remove("drag-over"));
    zone.classList.add("drag-over");
  });
  document.addEventListener("drop", async (ev) => {
    const zone = ev.target.closest && ev.target.closest(".ws-col, .ws-row, .ws-rows");
    if (!zone) return;
    ev.preventDefault();
    zone.classList.remove("drag-over");
    const id = ev.dataTransfer.getData("text/plain");
    if (!id) return;
    if (zone.classList.contains("ws-col")) return moveIssue(id, zone.dataset.status);
    if (zone.classList.contains("ws-row") && zone.dataset.issueId !== id) {
      const sprintId = zone.closest("[data-sprint]").dataset.sprint;
      return rankAndPlace(id, { before_id: zone.dataset.issueId }, sprintId);
    }
    if (zone.classList.contains("ws-rows")) return placeIn(id, zone.closest("[data-sprint]").dataset.sprint);
  });

  // ── Backlog ──────────────────────────────────────────────────────────────────
  function backlogRow(issue, list, i, sprintOptions) {
    const checked = S.selectedIds.has(issue.id) ? " checked" : "";
    return `<li class="ws-row ws-selectable" data-issue-id="${esc(issue.id)}" draggable="${can.write()}" tabindex="0" aria-label="${esc(issue.key)} ${esc(issue.title)}">
      ${can.write() ? `<input type="checkbox" class="ws-bulk-check" data-id="${esc(issue.id)}" aria-label="Select ${esc(issue.key)}"${checked}/>` : "<span></span>"}
      <span class="ws-key">${esc(issue.key)}</span>
      <div class="ws-row-main">${typeBadge(issue.type)}<button type="button" class="ws-card-title" data-act="open-issue" data-id="${esc(issue.id)}">${esc(issue.title)}</button></div>
      <div class="ws-row-side">${statusPill(issue)} ${tmPriorityBadge(issue.priority)}
        ${issue.story_points != null ? `<span class="ws-points">${esc(issue.story_points)} pts</span>` : ""}
        ${avatar(issue.assignee_name)}
        ${can.write() ? `<button type="button" class="ws-icon-btn" data-act="rank-up" data-id="${esc(issue.id)}" aria-label="Move ${esc(issue.key)} up"${i === 0 ? " disabled" : ""}>↑</button>
        <button type="button" class="ws-icon-btn" data-act="rank-down" data-id="${esc(issue.id)}" aria-label="Move ${esc(issue.key)} down"${i === list.length - 1 ? " disabled" : ""}>↓</button>
        <label class="tm-sr-only" for="sp-${esc(issue.id)}">Sprint for ${esc(issue.key)}</label>
        <select class="input ws-move" id="sp-${esc(issue.id)}" data-act="set-sprint" data-id="${esc(issue.id)}" aria-label="Sprint for ${esc(issue.key)}">${sprintOptions(issue.sprint_id)}</select>` : ""}
      </div></li>`;
  }

  async function renderBacklog() {
    const host = $("#ws-backlog");
    host.innerHTML = tmSkeleton(5);
    try {
      const data = await api(`/workspace/backlog?project_id=${encodeURIComponent(S.project.id)}&limit=200`);
      S.backlog = data;
      const active = data.sprints.find(s => s.state === "active");
      renderSprintHeader(active || null);
      const sprintOptions = (sel) => `<option value=""${sel ? "" : " selected"}>Backlog</option>` +
        data.sprints.map(s => `<option value="${esc(s.id)}"${s.id === sel ? " selected" : ""}>${esc(s.name)}</option>`).join("");
      const block = (title, sprint, list, extra) => `<section class="ws-sprint-block" data-sprint="${esc(sprint ? sprint.id : "")}" aria-label="${esc(title)}">
        <div class="ws-sprint-block-head"><h3>${esc(title)}</h3><div class="ws-inline">${extra || ""}</div></div>
        ${list.length ? `<ul class="ws-rows">${list.map((x, i) => backlogRow(x, list, i, sprintOptions)).join("")}</ul>`
          : `<ul class="ws-rows"><li class="ws-row">${tmEmpty("Nothing here", sprint ? "Drag issues here or use the Sprint menu." : "All planned!")}</li></ul>`}</section>`;
      host.innerHTML = data.sprints.map(s => {
        const meta = `<span class="ws-muted">${esc(s.state)} · ${esc(s.issue_count)} issues · ${esc(s.total_points)} pts</span>`;
        const btn = !can.manage() ? "" : s.state === "planned"
          ? `<button type="button" class="btn btn-primary btn-sm" data-act="start-sprint" data-id="${esc(s.id)}"${active ? " disabled title=\"Complete the active sprint first\"" : ""}>Start sprint</button>`
          : `<button type="button" class="btn btn-ghost btn-sm" data-act="complete-sprint" data-id="${esc(s.id)}">Complete sprint</button>`;
        return block(s.name, s, s.issues, meta + btn);
      }).join("") + block(`Backlog (${data.backlog.total})`, null, data.backlog.items, "");
      renderBulkBar();
      S.selection = -1;
    } catch (e) {
      host.innerHTML = tmErrorBox("Could not load the backlog", errMessage(e));
    }
  }

  async function placeIn(issueId, sprintId) {
    try {
      await api(`/workspace/issues/${encodeURIComponent(issueId)}`, { method: "PATCH", json: { sprint_id: sprintId || null } });
    } catch (e) { showToast(errMessage(e), true); }
    await renderBacklog();
  }
  async function rankAndPlace(issueId, where, sprintId) {
    try {
      const issue = findIssue(issueId);
      if (issue && (issue.sprint_id || "") !== (sprintId || "")) {
        await api(`/workspace/issues/${encodeURIComponent(issueId)}`, { method: "PATCH", json: { sprint_id: sprintId || null } });
      }
      await api(`/workspace/issues/${encodeURIComponent(issueId)}/rank`, { method: "POST", json: where });
    } catch (e) { showToast(errMessage(e), true); }
    await renderBacklog();
    const row = $(`[data-issue-id="${CSS.escape(issueId)}"]`, $("#ws-backlog"));
    if (row) row.focus();
  }
  function rankNeighbour(issueId, dir) {
    const row = $(`#ws-backlog [data-issue-id="${CSS.escape(issueId)}"]`);
    const sib = dir < 0 ? row && row.previousElementSibling : row && row.nextElementSibling;
    if (!sib || !sib.dataset.issueId) return;
    rankAndPlace(issueId, dir < 0 ? { before_id: sib.dataset.issueId } : { after_id: sib.dataset.issueId },
      row.closest("[data-sprint]").dataset.sprint);
  }

  // Bulk edit bar
  function renderBulkBar() {
    const bar = $("#ws-bulk-bar");
    const n = S.selectedIds.size;
    bar.hidden = n === 0;
    if (!n) { bar.innerHTML = ""; return; }
    const sprints = (S.backlog ? S.backlog.sprints : []);
    bar.innerHTML = `<span class="ws-bulk-count" aria-live="polite">${n} selected</span>
      <div class="ws-field"><label for="bk-status">Status</label><select id="bk-status" class="input"><option value="">—</option>${statusOptions("")}</select></div>
      <div class="ws-field"><label for="bk-assignee">Assignee</label><select id="bk-assignee" class="input"><option value="">—</option><option value="__none">Unassigned</option>${options(S.users, "", u => u.full_name, u => u.id)}</select></div>
      <div class="ws-field"><label for="bk-priority">Priority</label><select id="bk-priority" class="input"><option value="">—</option>${options(S.meta.priorities, "")}</select></div>
      <div class="ws-field"><label for="bk-label">Add label</label><input id="bk-label" class="input" maxlength="40"/></div>
      <div class="ws-field"><label for="bk-sprint">Sprint</label><select id="bk-sprint" class="input"><option value="">—</option><option value="__backlog">Backlog</option>${sprints.map(s => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("")}</select></div>
      <button type="button" class="btn btn-primary btn-sm" data-act="bulk-apply">Apply</button>
      ${can.supervisor() ? `<button type="button" class="btn btn-danger btn-sm" data-act="bulk-delete">Delete</button>` : ""}
      <button type="button" class="btn btn-ghost btn-sm" data-act="bulk-clear">Clear selection</button>`;
  }

  async function bulkApply() {
    const set = {};
    const v = (id) => $(id).value;
    if (v("#bk-status")) set.status = v("#bk-status");
    if (v("#bk-assignee") === "__none") set.unassign = true; else if (v("#bk-assignee")) set.assignee_id = v("#bk-assignee");
    if (v("#bk-priority")) set.priority = v("#bk-priority");
    if (v("#bk-label").trim()) set.labels_add = [v("#bk-label").trim()];
    if (v("#bk-sprint") === "__backlog") set.to_backlog = true; else if (v("#bk-sprint")) set.sprint_id = v("#bk-sprint");
    if (!Object.keys(set).length) { showToast("Choose at least one change.", true); return; }
    const st = set.status && S.workflow.statuses.find(s => s.name === set.status);
    if (st && st.category === "blocked") {
      const r = await formDialog({ title: "Blocker note", fields: [{ name: "note", label: "What is blocking these issues?", type: "textarea", required: true }] });
      if (!r) return;
      set.blocker_note = r.note;
    }
    try {
      const res = await api("/workspace/issues/bulk", { method: "POST", json: { issue_ids: Array.from(S.selectedIds), set } });
      S.selectedIds.clear();
      await renderBacklog();
      const errs = res.errors.length ? ` (${res.errors.length} failed: ${res.errors[0].error})` : "";
      tmUndoToast(`Updated ${res.updated.length} issue(s)${errs}`, async () => {
        await api("/workspace/issues/restore-fields", { method: "POST", json: { items: res.undo } });
        showToast("Bulk edit undone");
        await renderTab();
      }, 8000);
    } catch (e) { showToast(errMessage(e), true); }
  }

  async function bulkDelete() {
    const ids = Array.from(S.selectedIds);
    if (!(await confirmDialog("Delete issues", `Delete ${ids.length} issue(s)? You can undo for a short while.`, "Delete"))) return;
    try {
      const res = await api("/workspace/issues/bulk-delete", { method: "POST", json: { issue_ids: ids } });
      S.selectedIds.clear();
      await renderBacklog();
      tmUndoToast(`Deleted ${res.deleted.length} issue(s)`, async () => {
        await api("/workspace/trash/restore", { method: "POST", json: { trash_ids: res.undo_ids } });
        showToast("Issues restored");
        await renderTab();
      }, 10000);
    } catch (e) { showToast(errMessage(e), true); }
  }

  // Sprints
  async function createSprint() {
    const r = await formDialog({ title: "Create sprint", fields: [
      { name: "name", label: "Name (optional)" }, { name: "start_date", label: "Start", type: "date" },
      { name: "end_date", label: "End", type: "date" }, { name: "goal", label: "Sprint goal", type: "textarea" }] });
    if (!r) return;
    const body = { name: r.name || null, goal: r.goal || null,
      start_date: r.start_date ? r.start_date + "T09:00:00Z" : null, end_date: r.end_date ? r.end_date + "T18:00:00Z" : null };
    try {
      const s = await api(`/workspace/projects/${encodeURIComponent(S.project.id)}/sprints`, { method: "POST", json: body });
      showToast(`${s.name} created`);
    } catch (e) { showToast(errMessage(e), true); }
    await renderBacklog();
  }
  async function startSprint(id) {
    try {
      const s = await api(`/workspace/sprints/${encodeURIComponent(id)}/start`, { method: "POST" });
      showToast(`${s.name} started`);
    } catch (e) { showToast(errMessage(e), true); }
    await renderTab();
  }
  async function completeSprint(id) {
    const planned = (S.backlog ? S.backlog.sprints : []).filter(s => s.state === "planned" && s.id !== id);
    const r = await formDialog({ title: "Complete sprint", intro: "Unfinished issues are carried forward (their carry-forward count increases).",
      submitLabel: "Complete sprint", fields: [{ name: "carry_to", label: "Move unfinished issues to", type: "select", value: "next",
        options: [{ value: "next", label: "Next planned sprint (created if none)" }, { value: "backlog", label: "Backlog" },
          ...planned.map(s => ({ value: s.id, label: s.name }))] }] });
    if (!r) return;
    try {
      const res = await api(`/workspace/sprints/${encodeURIComponent(id)}/complete`, { method: "POST", json: { carry_to: r.carry_to } });
      showToast(`Sprint completed: ${res.completed} done, ${res.carried} carried to ${res.target_name}`);
    } catch (e) { showToast(errMessage(e), true); }
    await renderTab();
  }

  // ── Issue drawer ─────────────────────────────────────────────────────────────
  function mentionize(text) {
    return esc(text).replace(/(^|[^\w@])@([A-Za-z0-9_][A-Za-z0-9_.-]{1,63})/g, '$1<span class="ws-mention">@$2</span>');
  }

  async function openIssue(id, edit = false) {
    const body = $("#ws-issue-body");
    body.innerHTML = tmSkeleton(6);
    if ($("#ws-issue-overlay").hidden) openDialog("ws-issue-overlay");
    try {
      const it = await api(`/workspace/issues/${encodeURIComponent(id)}`);
      S.issue = it;
      $("#ws-issue-title").innerHTML = `<span class="ws-key">${esc(it.key)}</span> ${esc(it.title)}`;
      renderIssue(it, edit);
      loadComments(it.id);
    } catch (e) {
      body.innerHTML = tmErrorBox("Could not open this issue", errMessage(e));
    }
  }
  WS.openIssue = openIssue;

  function renderIssue(it, edit) {
    const ro = !it.permissions.can_edit;
    const dis = ro ? " disabled" : "";
    const sprints = S.backlog ? S.backlog.sprints : (S.board && S.board.sprint ? [S.board.sprint] : []);
    const sprintOpts = `<option value="">Backlog</option>` + sprints.map(s => `<option value="${esc(s.id)}"${s.id === it.sprint_id ? " selected" : ""}>${esc(s.name)}</option>`).join("") +
      (it.sprint && !sprints.some(s => s.id === it.sprint.id) ? `<option value="${esc(it.sprint.id)}" selected>${esc(it.sprint.name)}</option>` : "");
    $("#ws-issue-body").innerHTML = `
      <section aria-label="Description and discussion">
        <form id="ws-edit-form" class="ws-form-grid" novalidate>
          <div class="ws-span"><label for="ed-title">Summary</label><input id="ed-title" name="title" class="input" maxlength="255" value="${esc(it.title)}"${dis}/></div>
          <div class="ws-span"><label for="ed-desc">Description</label><textarea id="ed-desc" name="description" class="input" rows="${edit ? 8 : 5}"${dis}>${esc(it.description)}</textarea></div>
          <div><label for="ed-labels">Labels (comma separated)</label><input id="ed-labels" name="labels" class="input" value="${esc(it.labels.join(", "))}"${dis}/></div>
          <div><label for="ed-components">Components</label><input id="ed-components" name="components" class="input" value="${esc(it.components.join(", "))}"${dis}/></div>
          ${ro ? "" : `<div class="ws-span ws-form-actions"><button type="submit" class="btn btn-primary btn-sm">Save changes</button></div>`}
        </form>
        ${it.blocker_note ? `<div class="ws-blocker">Blocked: ${esc(it.blocker_note)}</div>` : ""}
        ${it.parent ? `<p class="ws-hint">Parent: <button type="button" class="ws-link-btn" data-act="open-issue" data-id="${esc(it.parent.id)}">${esc(it.parent.key)} ${esc(it.parent.title)}</button></p>` : ""}
        ${it.children.length ? `<h3>Child issues</h3><ul class="ws-plan-list">${it.children.map(c => `<li><button type="button" class="ws-link-btn" data-act="open-issue" data-id="${esc(c.id)}">${esc(c.key)}</button> ${esc(c.title)} ${tmStatusPill(c.status || "To Do", c.category)}</li>`).join("")}</ul>` : ""}
        <h3>Links</h3>
        <ul class="ws-plan-list">${it.links.map(l => `<li>${esc(l.label)} <button type="button" class="ws-link-btn" data-act="open-issue" data-id="${esc(l.issue.id)}">${esc(l.issue.key)}</button> ${esc(l.issue.title)} ${ro ? "" : `<button type="button" class="ws-icon-btn" data-act="unlink" data-id="${esc(l.id)}" aria-label="Remove link to ${esc(l.issue.key)}">×</button>`}</li>`).join("") || `<li class="ws-muted">No linked issues</li>`}</ul>
        ${ro ? "" : `<form id="ws-link-form" class="ws-inline" novalidate>
          <label class="tm-sr-only" for="lk-type">Link type</label>
          <select id="lk-type" class="input ws-move">${options(S.meta.link_types, "blocks", t => t.replace(/_/g, " "))}</select>
          <label class="tm-sr-only" for="lk-target">Issue key</label><input id="lk-target" class="input ws-filter-name" placeholder="e.g. TM-12" maxlength="40"/>
          <button type="submit" class="btn btn-ghost btn-sm">Link</button></form>`}
        <h3>Attachments</h3>
        <ul class="ws-plan-list">${it.attachments.map(a => `<li><button type="button" class="ws-link-btn" data-act="download-att" data-id="${esc(a.id)}" data-name="${esc(a.name)}">${esc(a.name)}</button> <span class="ws-muted">${Math.max(1, Math.round(a.size / 1024))} KB</span></li>`).join("") || `<li class="ws-muted">No attachments</li>`}</ul>
        ${it.permissions.can_comment ? `<div><label for="att-file">Attach a file</label><input id="att-file" type="file" class="input" data-act="upload"/></div>` : ""}
        <h3>Comments</h3>
        <div id="ws-comments" aria-live="polite">${tmSkeleton(2)}</div>
        ${it.permissions.can_comment ? `<form id="ws-comment-form" novalidate><label for="cm-body">Add a comment (type @username to mention)</label>
          <textarea id="cm-body" class="input" rows="3" maxlength="10000"></textarea>
          <div class="ws-form-actions"><button type="submit" class="btn btn-primary btn-sm">Comment</button></div></form>` : ""}
        <h3>History</h3>
        <div id="ws-activity"></div>
        <button type="button" class="btn btn-ghost btn-sm" data-act="load-activity" data-offset="0">Show history</button>
      </section>
      <section aria-label="Details">
        <dl class="ws-kv"><dt>Status</dt><dd>${statusPill(it)}</dd><dt>Type</dt><dd>${typeBadge(it.type)}</dd>
          <dt>Reporter</dt><dd>${esc(it.reporter_name || "—")}</dd><dt>Created</dt><dd>${esc(fmtDate(it.created_at))}</dd>
          <dt>Carry-forwards</dt><dd>${esc(it.carry_forward_count)}</dd><dt>Remaining</dt><dd>${esc(it.remaining_hours)} h</dd>
        ${ro ? "" : `<div class="ws-field"><label for="ed-status">Transition</label><select id="ed-status" class="input" data-act="move" data-id="${esc(it.id)}">
          <option value="">${esc(it.status || "")} (current)</option>${it.transitions.map(t => `<option value="${esc(t.name)}">${esc(t.name)}</option>`).join("")}</select></div>`}
        <form id="ws-fields-form" class="ws-form-grid" novalidate>
          <div><label for="ed-assignee">Assignee</label><select id="ed-assignee" name="assignee_id" class="input"${dis || (!it.permissions.can_assign_others ? " disabled" : "")}>${userOptions(it.assignee_id)}${it.assignee_id && !S.users.some(u => u.id === it.assignee_id) ? `<option value="${esc(it.assignee_id)}" selected>${esc(it.assignee_name)}</option>` : ""}</select></div>
          <div><label for="ed-priority">Priority</label><select id="ed-priority" name="priority" class="input"${dis}>${options(S.meta.priorities, it.priority)}</select></div>
          <div><label for="ed-type">Type</label><select id="ed-type" name="issue_type" class="input"${dis}>${options(S.meta.issue_types, it.type)}</select></div>
          <div><label for="ed-points">Story points</label><input id="ed-points" name="story_points" type="number" min="0" max="1000" step="0.5" class="input" value="${esc(it.story_points ?? "")}"${dis}/></div>
          <div><label for="ed-est">Original estimate (h)</label><input id="ed-est" name="estimated_hours" type="number" min="0" step="0.5" class="input" value="${esc(it.estimate_hours)}"${dis}/></div>
          <div><label for="ed-rem">Remaining (h)</label><input id="ed-rem" name="remaining_hours" type="number" min="0" step="0.5" class="input" value="${esc(it.remaining_hours)}"${dis}/></div>
          <div><label for="ed-sprint">Sprint</label><select id="ed-sprint" name="sprint_id" class="input"${dis}>${sprintOpts}</select></div>
          <div><label for="ed-due">Due</label><input id="ed-due" name="deadline" type="date" class="input" value="${esc(dateInput(it.due))}"${dis}/></div>
          <div><label for="ed-start">Start</label><input id="ed-start" name="start_date" type="date" class="input" value="${esc(dateInput(it.start))}"${dis}/></div>
          ${ro ? "" : `<div class="ws-span ws-form-actions"><button type="submit" class="btn btn-primary btn-sm">Save details</button></div>`}
        </form>
        <h3>Watchers (${it.watchers.length})</h3>
        <p class="ws-hint">${it.watchers.map(w => esc(w.name)).join(", ") || "Nobody yet"}</p>
        ${it.permissions.can_comment ? `<button type="button" class="btn btn-ghost btn-sm" data-act="${it.is_watching ? "unwatch" : "watch"}">${it.is_watching ? "Stop watching" : "Watch"}</button>` : ""}
        <div class="ws-form-actions">
          ${can.write() ? `<button type="button" class="btn btn-ghost btn-sm" data-act="clone-issue">Clone</button>` : ""}
          ${it.permissions.can_delete ? `<button type="button" class="btn btn-danger btn-sm" data-act="delete-issue">Delete</button>` : ""}
        </div>
      </section>`;
    if (edit && !ro) setTimeout(() => $("#ed-title").focus(), 30);
  }

  function csv(v) { return String(v || "").split(",").map(x => x.trim()).filter(Boolean); }
  function numOrNull(v) { return v === "" ? null : Number(v); }
  function dateOrNull(v) { return v ? v + "T19:00:00Z" : null; }

  async function saveIssue(changes) {
    const it = S.issue;
    if (!it || !Object.keys(changes).length) { showToast("Nothing changed."); return; }
    try {
      await api(`/workspace/issues/${encodeURIComponent(it.id)}`, { method: "PATCH", json: changes });
      showToast(`${it.key} saved`);
      await openIssue(it.id);
      renderTab();
    } catch (e) { showToast(errMessage(e), true); }
  }
  function diffEdit() {
    const it = S.issue, f = $("#ws-edit-form").elements, out = {};
    if (f.title.value.trim() !== it.title) out.title = f.title.value.trim();
    if (f.description.value !== (it.description || "")) out.description = f.description.value;
    if (csv(f.labels.value).join(",") !== it.labels.join(",")) out.labels = csv(f.labels.value);
    if (csv(f.components.value).join(",") !== it.components.join(",")) out.components = csv(f.components.value);
    return out;
  }
  function diffFields() {
    const it = S.issue, f = $("#ws-fields-form").elements, out = {};
    if (!f.assignee_id.disabled && (f.assignee_id.value || null) !== (it.assignee_id || null)) out.assignee_id = f.assignee_id.value || null;
    if (f.priority.value !== it.priority) out.priority = f.priority.value;
    if (f.issue_type.value !== it.type) out.issue_type = f.issue_type.value;
    if (numOrNull(f.story_points.value) !== (it.story_points ?? null)) out.story_points = numOrNull(f.story_points.value);
    if (Number(f.estimated_hours.value) !== it.estimate_hours) out.estimated_hours = numOrNull(f.estimated_hours.value);
    if (Number(f.remaining_hours.value) !== it.remaining_hours) out.remaining_hours = numOrNull(f.remaining_hours.value);
    if ((f.sprint_id.value || null) !== (it.sprint_id || null)) out.sprint_id = f.sprint_id.value || null;
    if (f.deadline.value !== dateInput(it.due)) out.deadline = dateOrNull(f.deadline.value);
    if (f.start_date.value !== dateInput(it.start)) out.start_date = dateOrNull(f.start_date.value);
    return out;
  }

  async function loadComments(id) {
    const host = $("#ws-comments");
    if (!host) return;
    try {
      const res = await api(`/workspace/issues/${encodeURIComponent(id)}/comments?limit=100`);
      host.innerHTML = res.items.length ? res.items.map(c => `<article class="ws-comment"><strong>${esc(c.author_name)}</strong>
        <span class="ws-muted"> · ${esc(fmtDate(c.created_at))}</span>
        ${c.can_delete ? `<button type="button" class="ws-icon-btn" data-act="delete-comment" data-id="${esc(c.id)}" aria-label="Delete comment">×</button>` : ""}
        <p class="ws-comment-body">${mentionize(c.body)}</p></article>`).join("") : `<p class="ws-muted">No comments yet.</p>`;
    } catch (e) { host.innerHTML = tmErrorBox("Comments unavailable", errMessage(e)); }
  }
  async function loadActivity(offset) {
    const host = $("#ws-activity");
    try {
      const res = await api(`/workspace/issues/${encodeURIComponent(S.issue.id)}/activity?limit=25&offset=${offset}`);
      const html = res.items.map(a => `<div class="ws-activity-item"><strong>${esc(a.actor_name)}</strong>
        ${a.kind === "create" ? "created the issue" : `${esc(a.field || a.kind)}: ${esc(a.old ?? "—")} → ${esc(a.new ?? "—")}`}
        <span class="ws-muted"> · ${esc(fmtDate(a.created_at))}</span></div>`).join("");
      host.insertAdjacentHTML("beforeend", html || `<p class="ws-muted">No history.</p>`);
      const btn = $("[data-act='load-activity']");
      const next = offset + res.items.length;
      if (btn) { btn.dataset.offset = String(next); btn.textContent = "Show more history"; btn.hidden = next >= res.total; }
    } catch (e) { host.innerHTML = tmErrorBox("History unavailable", errMessage(e)); }
  }

  // ── Create issue ─────────────────────────────────────────────────────────────
  function openCreate() {
    if (!can.write() || !S.project) return;
    const sprints = S.backlog ? S.backlog.sprints : (S.board && S.board.sprint ? [S.board.sprint] : []);
    const selfOnly = S.user.role === "employee";
    $("#ws-create-form").innerHTML = `<div class="ws-form-grid">
      <div class="ws-span"><label for="cr-title">Summary</label><input id="cr-title" name="title" class="input" maxlength="255" required aria-required="true"/></div>
      <div><label for="cr-type">Type</label><select id="cr-type" name="issue_type" class="input">${options(S.meta.issue_types, "Task")}</select></div>
      <div><label for="cr-priority">Priority</label><select id="cr-priority" name="priority" class="input">${options(S.meta.priorities, "Medium")}</select></div>
      <div><label for="cr-assignee">Assignee</label><select id="cr-assignee" name="assignee_id" class="input">${selfOnly
        ? `<option value="">Unassigned</option><option value="${esc(S.user.id)}" selected>Me</option>` : userOptions("")}</select></div>
      <div><label for="cr-points">Story points</label><input id="cr-points" name="story_points" type="number" min="0" max="1000" step="0.5" class="input"/></div>
      <div><label for="cr-sprint">Sprint</label><select id="cr-sprint" name="sprint_id" class="input"><option value="">Backlog</option>${sprints.map(s => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("")}</select></div>
      <div><label for="cr-due">Due</label><input id="cr-due" name="due" type="date" class="input"/></div>
      <div><label for="cr-parent">Parent key (epic / parent issue)</label><input id="cr-parent" name="parent" class="input" placeholder="e.g. ${esc(S.project.key)}-1" maxlength="32"/></div>
      <div><label for="cr-labels">Labels</label><input id="cr-labels" name="labels" class="input" placeholder="api, ui"/></div>
      <div class="ws-span"><label for="cr-desc">Description</label><textarea id="cr-desc" name="description" class="input" rows="4"></textarea></div>
      </div><p class="ws-query-error" role="alert" id="cr-error"></p>
      <div class="ws-modal-actions"><button type="button" class="btn btn-ghost" data-act="close-dialog">Cancel</button>
      <button type="submit" class="btn btn-cta">Create</button></div>`;
    openDialog("ws-create-overlay");
  }
  async function submitCreate(form) {
    const f = form.elements;
    const err = $("#cr-error");
    if (!f.title.value.trim()) { err.textContent = "Summary is required."; f.title.focus(); return; }
    const body = { project_id: S.project.id, title: f.title.value.trim(), issue_type: f.issue_type.value, priority: f.priority.value,
      assignee_id: f.assignee_id.value || null, story_points: numOrNull(f.story_points.value), sprint_id: f.sprint_id.value || null,
      due: dateOrNull(f.due.value), labels: csv(f.labels.value), description: f.description.value || null };
    try {
      if (f.parent.value.trim()) body.parent_id = (await api(`/workspace/issues/${encodeURIComponent(f.parent.value.trim())}`)).id;
      const it = await api("/workspace/issues", { method: "POST", json: body });
      closeDialog();
      showToast(`${it.key} created`);
      await renderTab();
    } catch (e) { err.textContent = errMessage(e); }
  }

  // ── Tabs ─────────────────────────────────────────────────────────────────────
  async function renderTab() {
    if (!S.project) return;
    const t = S.tab;
    if (t === "board") return renderBoard();
    if (t === "backlog") return renderBacklog();
    if (WS.views[t] && WS.views[t].render) return WS.views[t].render();
  }
  WS.renderTab = renderTab;
  function activateTab(name, focus = false) {
    const tab = $(`#tab-${name}`);
    if (!tab || tab.hidden) return;
    S.tab = name;
    $$(".ws-tab").forEach(b => {
      const on = b === tab;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
      $(`#${b.getAttribute("aria-controls")}`).hidden = !on;
    });
    if (focus) tab.focus();
    store.set("tm_ws_tab", name);
    renderTab();
  }
  WS.activateTab = activateTab;
  $("#ws-tabs").addEventListener("keydown", (ev) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(ev.key)) return;
    const tabs = $$(".ws-tab").filter(t => !t.hidden);
    const i = tabs.indexOf(document.activeElement);
    const j = ev.key === "Home" ? 0 : ev.key === "End" ? tabs.length - 1 : (i + (ev.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    ev.preventDefault();
    activateTab(tabs[j].dataset.tab, true);
  });

  // ── Keyboard shortcuts (ignored while typing) ────────────────────────────────
  function typing(el) { return el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)); }
  function moveSelection(delta) {
    const panel = $(`#panel-${S.tab}`);
    const items = $$(".ws-selectable", panel);
    if (!items.length) return;
    S.selection = Math.max(0, Math.min(items.length - 1, S.selection + delta));
    items.forEach((el, i) => el.classList.toggle("selected", i === S.selection));
    items[S.selection].focus();
  }
  function selectedIssueId() {
    const el = document.activeElement && document.activeElement.closest && document.activeElement.closest("[data-issue-id]");
    if (el) return el.dataset.issueId;
    const sel = $(`#panel-${S.tab} .ws-selectable.selected`);
    return sel ? sel.dataset.issueId : null;
  }
  document.addEventListener("keydown", (ev) => {
    if (openStack.length || ev.ctrlKey || ev.metaKey || ev.altKey || typing(ev.target)) return;
    const k = ev.key;
    if (k === "c") { ev.preventDefault(); openCreate(); }
    else if (k === "/") { ev.preventDefault(); activateTab("search"); setTimeout(() => $("#ws-query").focus(), 30); }
    else if (k === "j") { ev.preventDefault(); moveSelection(1); }
    else if (k === "k") { ev.preventDefault(); moveSelection(-1); }
    else if (k === "?") { ev.preventDefault(); openDialog("ws-help-overlay"); }
    else if ((k === "e" || k === "Enter") && selectedIssueId() && !(k === "Enter" && ev.target.tagName === "BUTTON")) {
      ev.preventDefault();
      openIssue(selectedIssueId(), k === "e");
    }
  });

  // ── Delegated actions ────────────────────────────────────────────────────────
  const ACTIONS = {
    "close-dialog": () => closeDialog(),
    help: () => openDialog("ws-help-overlay"),
    create: () => openCreate(),
    tab: (el) => activateTab(el.dataset.tab),
    "open-issue": (el) => openIssue(el.dataset.id),
    "create-sprint": () => createSprint(),
    "start-sprint": (el) => startSprint(el.dataset.id),
    "complete-sprint": (el) => completeSprint(el.dataset.id),
    "rank-up": (el) => rankNeighbour(el.dataset.id, -1),
    "rank-down": (el) => rankNeighbour(el.dataset.id, 1),
    "bulk-apply": () => bulkApply(),
    "bulk-delete": () => bulkDelete(),
    "bulk-clear": () => { S.selectedIds.clear(); renderBacklog(); },
    "load-activity": (el) => loadActivity(Number(el.dataset.offset || 0)),
    watch: async () => { await api(`/workspace/issues/${encodeURIComponent(S.issue.id)}/watchers`, { method: "POST", json: {} }); openIssue(S.issue.id); },
    unwatch: async () => { await api(`/workspace/issues/${encodeURIComponent(S.issue.id)}/watchers/${encodeURIComponent(S.user.id)}`, { method: "DELETE" }); openIssue(S.issue.id); },
    unlink: async (el) => { await api(`/workspace/links/${encodeURIComponent(el.dataset.id)}`, { method: "DELETE" }); openIssue(S.issue.id); },
    "delete-comment": async (el) => { await api(`/workspace/comments/${encodeURIComponent(el.dataset.id)}`, { method: "DELETE" }); loadComments(S.issue.id); },
    "download-att": (el) => download(`/workspace/attachments/${encodeURIComponent(el.dataset.id)}`, el.dataset.name),
    "clone-issue": async () => {
      const c = await api(`/workspace/issues/${encodeURIComponent(S.issue.id)}/clone`, { method: "POST" });
      showToast(`Cloned as ${c.key}`);
      openIssue(c.id);
      renderTab();
    },
    "delete-issue": async () => {
      const it = S.issue;
      if (!(await confirmDialog("Delete issue", `Delete ${it.key}? You can undo for a short while.`, "Delete"))) return;
      const res = await api(`/workspace/issues/${encodeURIComponent(it.id)}`, { method: "DELETE" });
      closeDialog();
      await renderTab();
      tmUndoToast(`Deleted ${res.deleted}`, async () => {
        await api("/workspace/trash/restore", { method: "POST", json: { trash_ids: [res.undo_id] } });
        showToast(`${res.deleted} restored`);
        renderTab();
      }, 10000);
    },
  };
  WS.actions = ACTIONS;
  document.addEventListener("click", async (ev) => {
    const el = ev.target.closest && ev.target.closest("[data-act]");
    if (!el || el.tagName === "SELECT" || el.tagName === "INPUT" || el.disabled) return;
    const fn = ACTIONS[el.dataset.act];
    if (!fn) return;
    ev.preventDefault();
    try { await fn(el, ev); } catch (e) { showToast(errMessage(e), true); }
  });
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    try {
      if (el.id === "ws-project") return selectProject(el.value);
      if (el.id === "ws-board-mine") return renderBoard();
      if (el.classList.contains("ws-bulk-check")) {
        if (el.checked) S.selectedIds.add(el.dataset.id); else S.selectedIds.delete(el.dataset.id);
        return renderBulkBar();
      }
      if (el.dataset.act === "move" && el.value) return moveIssue(el.dataset.id, el.value);
      if (el.dataset.act === "set-sprint") return placeIn(el.dataset.id, el.value);
      if (el.dataset.act === "upload" && el.files && el.files[0]) {
        const fd = new FormData();
        fd.append("file", el.files[0]);
        const r = await apiFetch(`/workspace/issues/${encodeURIComponent(S.issue.id)}/attachments`, { method: "POST", body: fd });
        if (!r.ok) { const d = await r.json().catch(() => ({})); throw new Error(d.detail || `Upload failed (${r.status})`); }
        showToast("Attachment uploaded");
        return openIssue(S.issue.id);
      }
    } catch (e) { showToast(errMessage(e), true); }
  });
  document.addEventListener("submit", async (ev) => {
    const f = ev.target;
    const handlers = {
      "ws-create-form": () => submitCreate(f),
      "ws-edit-form": () => saveIssue(diffEdit()),
      "ws-fields-form": () => saveIssue(diffFields()),
      "ws-comment-form": async () => {
        const body = $("#cm-body").value.trim();
        if (!body) return;
        const res = await api(`/workspace/issues/${encodeURIComponent(S.issue.id)}/comments`, { method: "POST", json: { body } });
        $("#cm-body").value = "";
        showToast(res.mentioned_user_ids.length ? `Comment added · ${res.mentioned_user_ids.length} mentioned` : "Comment added");
        loadComments(S.issue.id);
      },
      "ws-link-form": async () => {
        const target = $("#lk-target").value.trim();
        if (!target) return;
        await api(`/workspace/issues/${encodeURIComponent(S.issue.id)}/links`, { method: "POST", json: { target, link_type: $("#lk-type").value } });
        openIssue(S.issue.id);
      },
    };
    if (!handlers[f.id]) return;
    ev.preventDefault();
    try { await handlers[f.id](); } catch (e) { showToast(errMessage(e), true); }
  });

  // ── Command palette entries ──────────────────────────────────────────────────
  window.TM_EXTRA_COMMANDS = (window.TM_EXTRA_COMMANDS || []).concat([
    { label: "Workspace: Create issue", hint: "Shortcut C", action: () => openCreate() },
    { label: "Workspace: Board", hint: "Projects & Sprints", action: () => activateTab("board") },
    { label: "Workspace: Backlog & sprints", hint: "Projects & Sprints", action: () => activateTab("backlog") },
    { label: "Workspace: Timeline", hint: "Projects & Sprints", action: () => activateTab("timeline") },
    { label: "Workspace: Calendar", hint: "Projects & Sprints", action: () => activateTab("calendar") },
    { label: "Workspace: Reports", hint: "Projects & Sprints", action: () => activateTab("reports") },
    { label: "Workspace: Search issues", hint: "Shortcut /", action: () => { activateTab("search"); setTimeout(() => $("#ws-query").focus(), 30); } },
    { label: "Workspace: Keyboard shortcuts", hint: "Shortcut ?", action: () => openDialog("ws-help-overlay") },
  ]);

  // ── Boot ─────────────────────────────────────────────────────────────────────
  async function boot() {
    const user = await TMShell.ready;
    if (!user) return;
    S.user = user;
    const main = $("#ws-board");
    main.innerHTML = tmSkeleton(4);
    try {
      const [meta, users] = await Promise.all([api("/workspace/meta"), api("/workspace/users?limit=200")]);
      S.meta = meta;
      S.users = users.items;
      const pick = await loadProjects();
      applyCapabilities();
      if (!pick) { main.innerHTML = tmEmpty("No projects available", "Ask a manager to create a project."); return; }
      await selectProject(pick.id);
      const savedTab = store.get("tm_ws_tab");
      if (savedTab && savedTab !== "board" && $(`#tab-${savedTab}`) && !$(`#tab-${savedTab}`).hidden) activateTab(savedTab);
    } catch (e) {
      main.innerHTML = tmErrorBox("Workspace unavailable", errMessage(e));
    }
  }
  $$(".ws-tab").forEach(b => b.addEventListener("click", () => activateTab(b.dataset.tab)));
  boot();
})();
