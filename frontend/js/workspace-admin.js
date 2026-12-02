/* ==========================================================================
   frontend/js/workspace-admin.js — automation rules (builder + execution
   log), project settings, workflow editor (statuses, categories, legacy
   mapping, WIP limits, transition matrix, policies) and Microsoft Teams
   notification templates.
   Auditors see everything read-only (controls disabled).
   ========================================================================== */
(function () {
  "use strict";
  const WS = window.WS;
  const { $, $$, esc, api, options, can, errMessage, fmtDate } = WS.util;
  const S = WS.state;
  const ro = () => !can.write();
  const disabledIf = (cond) => (cond ? " disabled" : "");

  // ── Automation ───────────────────────────────────────────────────────────────
  const ACTION_LABEL = { set_field: "Set field", assign: "Assign", add_label: "Add label", add_comment: "Add comment",
                         notify: "Notify", transition: "Transition", add_watcher: "Add watcher" };
  function describeAction(a) {
    switch (a.type) {
      case "set_field": return `set ${a.field} = ${a.value}`;
      case "assign": return `assign to ${a.user || "unassigned"}`;
      case "add_label": return `add label ${a.label}`;
      case "add_comment": return `comment “${a.body}”`;
      case "notify": return `notify ${a.to}`;
      case "transition": return `move to ${a.status}`;
      case "add_watcher": return `add watcher ${a.user || "lead"}`;
      default: return a.type;
    }
  }

  async function renderRules() {
    const host = $("#ws-rules");
    host.innerHTML = tmSkeleton(3);
    try {
      const res = await api(`/workspace/automation/rules?project_id=${encodeURIComponent(S.project.id)}&limit=100`);
      const editable = can.configure() && !ro();
      host.innerHTML = res.items.length ? `<div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table"><thead><tr><th scope="col">On</th><th scope="col">Rule</th><th scope="col">When → then</th><th scope="col">Runs</th><th scope="col"><span class="tm-sr-only">Actions</span></th></tr></thead><tbody>
        ${res.items.map(r => `<tr><td><input type="checkbox" data-rule-toggle="${esc(r.id)}" aria-label="Enable rule ${esc(r.name)}"${r.enabled ? " checked" : ""}${disabledIf(!editable)}/></td>
          <td><strong>${esc(r.name)}</strong>${r.project_id ? "" : ' <span class="ws-chip">all projects</span>'}</td>
          <td><span class="ws-chip">${esc(r.trigger)}${r.trigger_config.to_status ? " → " + esc(r.trigger_config.to_status) : ""}${r.trigger_config.field ? " " + esc(r.trigger_config.field) + (r.trigger_config.to ? " = " + esc(r.trigger_config.to) : "") : ""}</span>
            ${r.condition ? `<br/><code class="ws-mono">if ${esc(r.condition)}</code>` : ""}<br/>${esc(r.actions.map(describeAction).join("; "))}</td>
          <td>${esc(r.run_count)}</td>
          <td>${editable ? `<button type="button" class="ws-icon-btn" data-act="delete-rule" data-id="${esc(r.id)}" aria-label="Delete rule ${esc(r.name)}">×</button>` : ""}</td></tr>`).join("")}
        </tbody></table></div>` : tmEmpty("No rules yet", "Automate repetitive work: e.g. when a Bug is Done, comment and notify the reporter.");
    } catch (e) { host.innerHTML = tmErrorBox("Rules unavailable", errMessage(e)); }
  }

  function actionRow(i) {
    const statuses = (S.workflow ? S.workflow.statuses : []).map(s => s.name);
    return `<div class="ws-action-row" data-action-row="${i}">
      <div class="ws-field"><label for="ra-type-${i}">Action ${i + 1}</label><select id="ra-type-${i}" class="input" data-field="type" aria-label="Action ${i + 1}">${options(Object.keys(ACTION_LABEL), "add_comment", k => ACTION_LABEL[k])}</select></div>
      <div class="ws-field"><label for="ra-field-${i}">Field / target</label><select id="ra-field-${i}" class="input" data-field="target" aria-label="Field / target">
        <optgroup label="Field (set field)">${options(S.meta.automation_set_fields, "")}</optgroup>
        <optgroup label="People">${options(["reporter", "assignee", "watchers", "lead", "managers", "unassigned"], "reporter")}</optgroup>
        <optgroup label="Status (transition)">${options(statuses, "")}</optgroup></select></div>
      <div class="ws-field"><label for="ra-value-${i}">Value / text</label><input id="ra-value-${i}" class="input" data-field="value" placeholder="e.g. Fixed {key}, thanks {assignee}!"/></div>
    </div>`;
  }
  let actionCount = 1;
  function renderRuleForm() {
    const form = $("#ws-rule-form");
    if (!can.configure() || ro()) { form.innerHTML = `<p class="ws-muted">You can view rules but not change them.</p>`; return; }
    actionCount = 1;
    const statuses = S.workflow.statuses.map(s => s.name);
    form.innerHTML = `<div class="ws-form-grid">
      <div class="ws-span"><label for="rf-name">Name</label><input id="rf-name" class="input" maxlength="120" required aria-required="true"/></div>
      <div><label for="rf-trigger">When</label><select id="rf-trigger" class="input">${options(S.meta.automation_triggers, "transitioned", t => t.replace(/_/g, " "))}</select></div>
      <div><label for="rf-to-status">To status (transitioned)</label><select id="rf-to-status" class="input"><option value="">Any</option>${options(statuses, "")}</select></div>
      <div><label for="rf-field">Field (field changed)</label><select id="rf-field" class="input"><option value="">Any</option>${options(["priority", "labels", "story_points", "issue_type", "deadline", "sprint_id", "assignee_id"], "")}</select></div>
      <div><label for="rf-to">Changed to (optional)</label><input id="rf-to" class="input" placeholder="e.g. Highest"/></div>
      <div class="ws-span"><label for="rf-cond">Only if (query condition, optional)</label><input id="rf-cond" class="input ws-mono" placeholder="type = Bug AND priority >= High" aria-describedby="rf-cond-err"/>
        <p class="ws-query-error" id="rf-cond-err" role="alert"></p></div>
      ${can.org() ? `<div class="ws-span"><label class="ws-check"><input type="checkbox" id="rf-global"/> Apply to every project</label></div>` : ""}
      </div><div id="rf-actions">${actionRow(0)}</div>
      <p class="ws-hint">Text placeholders: {key} {title} {status} {priority} {assignee} {reporter} {project}. Notify targets and watchers use the “People” options; Transition uses a status.</p>
      <div class="ws-form-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="add-action">Add action</button>
      <button type="submit" class="btn btn-primary btn-sm">Create rule</button></div>`;
  }
  function collectActions() {
    return $$("[data-action-row]").map(row => {
      const type = $("[data-field=type]", row).value;
      const target = $("[data-field=target]", row).value;
      const value = $("[data-field=value]", row).value.trim();
      switch (type) {
        case "set_field": return { type, field: target, value };
        case "assign": return { type, user: target };
        case "add_label": return { type, label: value };
        case "add_comment": return { type, body: value };
        case "notify": return { type, to: target, message: value || undefined };
        case "transition": return { type, status: target };
        default: return { type, user: target };
      }
    });
  }
  async function submitRule() {
    const trigger_config = {};
    if ($("#rf-to-status").value) trigger_config.to_status = $("#rf-to-status").value;
    if ($("#rf-field").value) trigger_config.field = $("#rf-field").value;
    if ($("#rf-to").value.trim()) trigger_config.to = $("#rf-to").value.trim();
    const body = { name: $("#rf-name").value.trim(), trigger: $("#rf-trigger").value, trigger_config,
      condition: $("#rf-cond").value.trim() || null, actions: collectActions(),
      project_id: $("#rf-global") && $("#rf-global").checked ? null : S.project.id };
    $("#rf-cond-err").textContent = "";
    try {
      await api("/workspace/automation/rules", { method: "POST", json: body });
      showToast("Rule created");
      renderRuleForm();
      renderRules();
    } catch (e) {
      if (e.detail && typeof e.detail === "object") $("#rf-cond-err").textContent = `${e.detail.message} (position ${e.detail.position})`;
      else showToast(errMessage(e), true);
    }
  }

  async function renderLog(offset = 0) {
    const host = $("#ws-auto-log");
    try {
      const res = await api(`/workspace/automation/log?limit=25&offset=${offset}`);
      host.innerHTML = res.items.length ? `<div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table"><thead><tr><th scope="col">When</th><th scope="col">Rule</th><th scope="col">Issue</th><th scope="col">Trigger</th><th scope="col">Result</th><th scope="col">Detail</th></tr></thead><tbody>
        ${res.items.map(l => `<tr><td>${esc(fmtDate(l.created_at))}</td><td>${esc(l.rule_name)}</td><td class="ws-key">${esc(l.issue_key || "—")}</td><td>${esc(l.trigger)}</td>
          <td class="${l.status === "ok" ? "ws-badge-ok" : l.status === "error" ? "ws-badge-err" : "ws-badge-warn"}">${esc(l.status.replace("_", " "))}</td><td>${esc(l.detail)}</td></tr>`).join("")}
        </tbody></table></div>
        <div class="ws-inline">${offset > 0 ? `<button type="button" class="btn btn-ghost btn-sm" data-act="log-page" data-offset="${Math.max(0, offset - 25)}">Newer</button>` : ""}
        ${offset + res.items.length < res.total ? `<button type="button" class="btn btn-ghost btn-sm" data-act="log-page" data-offset="${offset + 25}">Older</button>` : ""}</div>`
        : tmEmpty("No executions yet", "Rule runs, skips, loop blocks and errors appear here.");
    } catch (e) { host.innerHTML = tmErrorBox("Log unavailable", errMessage(e)); }
  }

  // ── Project settings ─────────────────────────────────────────────────────────
  function renderProjectForm() {
    const p = S.project;
    const dis = disabledIf(!p.can_configure);
    $("#ws-project-form").innerHTML = `<div class="ws-form-grid">
      <div><label for="pf-key">Key</label><input id="pf-key" class="input ws-mono" value="${esc(p.key)}" disabled/></div>
      <div><label for="pf-name">Name</label><input id="pf-name" class="input" maxlength="120" value="${esc(p.name)}"${dis}/></div>
      <div class="ws-span"><label for="pf-desc">Description</label><textarea id="pf-desc" class="input" rows="2"${dis}>${esc(p.description || "")}</textarea></div>
      <div><label for="pf-lead">Lead</label><select id="pf-lead" class="input"${dis}><option value="">None</option>${options(S.users, p.lead_id, u => u.full_name, u => u.id)}</select></div>
      <div><label for="pf-dept">Department</label><input id="pf-dept" class="input" value="${esc(p.department || "All")}" disabled/></div>
      </div>${p.can_configure ? `<div class="ws-form-actions"><button type="submit" class="btn btn-primary btn-sm">Save project</button></div>` : ""}`;
    $("#ws-new-project-form").innerHTML = `<div class="ws-form-grid">
      <div><label for="np-key">Key (e.g. APP)</label><input id="np-key" class="input ws-mono" maxlength="10" pattern="[A-Za-z][A-Za-z0-9]{1,9}" required aria-required="true"/></div>
      <div><label for="np-name">Name</label><input id="np-name" class="input" maxlength="120" required aria-required="true"/></div>
      ${can.org() ? `<div class="ws-span"><label for="np-dept">Department (empty = organisation-wide)</label><input id="np-dept" class="input" maxlength="128"/></div>` : ""}
      </div><div class="ws-form-actions"><button type="submit" class="btn btn-primary btn-sm">Create project</button></div>`;
  }

  // Workflow editor
  let wfDraft = null;
  function renderWorkflow() {
    const form = $("#ws-workflow-form");
    const editable = can.configure() && !ro();
    const dis = disabledIf(!editable);
    if (!wfDraft) wfDraft = JSON.parse(JSON.stringify(S.workflow));
    const st = wfDraft.statuses;
    const allowAll = !wfDraft.transitions.length;
    const allowed = (from, to) => wfDraft.transitions.some(t => t.to_status === to && (t.from_status === from || t.from_status === null));
    form.innerHTML = `<div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table"><caption class="tm-sr-only">Statuses</caption>
      <thead><tr><th scope="col">Status</th><th scope="col">Category</th><th scope="col">Legacy status</th><th scope="col">WIP limit</th><th scope="col"><span class="tm-sr-only">Order</span></th></tr></thead><tbody>
      ${st.map((s, i) => `<tr><td><label class="tm-sr-only" for="wf-n-${i}">Status name ${i + 1}</label><input id="wf-n-${i}" class="input" data-wf="name" data-i="${i}" value="${esc(s.name)}" maxlength="64"${dis} aria-label="Status name ${i + 1}"/></td>
        <td><label class="tm-sr-only" for="wf-c-${i}">Category for ${esc(s.name)}</label><select id="wf-c-${i}" class="input" data-wf="category" data-i="${i}"${dis} aria-label="Category for ${esc(s.name)}">${options(S.meta.categories, s.category)}</select></td>
        <td><label class="tm-sr-only" for="wf-l-${i}">Legacy status for ${esc(s.name)}</label><select id="wf-l-${i}" class="input" data-wf="legacy_status" data-i="${i}"${dis} aria-label="Legacy status for ${esc(s.name)}">${options(["Pending", "In Progress", "Completed"], s.legacy_status)}</select></td>
        <td><label class="tm-sr-only" for="wf-w-${i}">WIP limit for ${esc(s.name)}</label><input id="wf-w-${i}" type="number" min="1" max="999" class="input" data-wf="wip_limit" data-i="${i}" value="${esc(s.wip_limit ?? "")}"${dis} aria-label="WIP limit for ${esc(s.name)}"/></td>
        <td>${editable ? `<button type="button" class="ws-icon-btn" data-act="wf-up" data-i="${i}" aria-label="Move ${esc(s.name)} up"${i ? "" : " disabled"}>↑</button>
          <button type="button" class="ws-icon-btn" data-act="wf-remove" data-i="${i}" aria-label="Remove ${esc(s.name)}">×</button>` : ""}</td></tr>`).join("")}
      </tbody></table></div>
      ${editable ? `<button type="button" class="btn btn-ghost btn-sm" data-act="wf-add">Add status</button>` : ""}
      <div class="ws-form-grid">
        <div><label for="wf-wip-mode">When a WIP limit is reached</label><select id="wf-wip-mode" class="input"${dis}>${options(["warn", "reject"], S.project.wip_mode, m => m === "warn" ? "Warn but allow" : "Reject the move")}</select></div>
        <div><label class="ws-check"><input type="checkbox" id="wf-proof"${S.project.require_proof_for_done ? " checked" : ""}${dis}/> Done requires proof of work</label>
          <label class="ws-check"><input type="checkbox" id="wf-allow-all"${allowAll ? " checked" : ""}${dis}/> Allow every transition</label></div>
      </div>
      <div id="wf-matrix"${allowAll ? " hidden" : ""}><h4 class="ws-h3">Allowed transitions (from row → to column)</h4><div class="ws-table-wrap" tabindex="0" role="region" aria-label="Scrollable table"><table class="ws-table ws-matrix"><caption class="tm-sr-only">Transition matrix</caption>
        <thead><tr><th scope="col">From \\ To</th>${st.map(s => `<th scope="col">${esc(s.name)}</th>`).join("")}</tr></thead><tbody>
        ${st.map(f => `<tr><th scope="row">${esc(f.name)}</th>${st.map(t => f.name === t.name ? "<td>—</td>" : `<td><input type="checkbox" data-tr-from="${esc(f.name)}" data-tr-to="${esc(t.name)}" aria-label="Allow ${esc(f.name)} to ${esc(t.name)}"${allowed(f.name, t.name) ? " checked" : ""}${dis}/></td>`).join("")}</tr>`).join("")}
        </tbody></table></div></div>
      ${editable ? `<div class="ws-form-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="wf-reset">Discard changes</button><button type="submit" class="btn btn-primary btn-sm">Save workflow</button></div>` : ""}`;
  }
  function syncDraftFromInputs() {
    $$("[data-wf]").forEach(el => {
      const s = wfDraft.statuses[Number(el.dataset.i)];
      if (!s) return;
      const k = el.dataset.wf;
      s[k] = k === "wip_limit" ? (el.value ? Number(el.value) : null) : el.value;
    });
    if ($("#wf-allow-all").checked) wfDraft.transitions = [];
    else wfDraft.transitions = $$("[data-tr-from]").filter(c => c.checked).map(c => ({ from_status: c.dataset.trFrom, to_status: c.dataset.trTo }));
  }
  async function saveWorkflow() {
    syncDraftFromInputs();
    try {
      const wf = await api(`/workspace/projects/${encodeURIComponent(S.project.id)}/workflow`, { method: "PUT", json: {
        statuses: wfDraft.statuses.map(s => ({ id: s.id || null, name: s.name.trim(), category: s.category, legacy_status: s.legacy_status, wip_limit: s.wip_limit || null })),
        transitions: wfDraft.transitions, wip_mode: $("#wf-wip-mode").value, require_proof_for_done: $("#wf-proof").checked } });
      S.workflow = wf;
      S.project.wip_mode = wf.wip_mode;
      S.project.require_proof_for_done = wf.require_proof_for_done;
      wfDraft = null;
      showToast("Workflow saved");
      renderWorkflow();
    } catch (e) { showToast(errMessage(e), true); }
  }

  // Teams templates
  async function renderTeams() {
    const host = $("#ws-teams");
    try {
      const res = await api("/workspace/teams-templates");
      const editable = can.org() && !ro();
      const dis = disabledIf(!editable);
      host.innerHTML = `${res.webhook_configured ? "" : `<p class="ws-badge-warn">No Teams channel connected — templates are saved but nothing is sent.</p>`}
        <p class="ws-hint">Placeholders: ${res.placeholders.map(p => `{${esc(p)}}`).join(" ")}</p>
        ${res.items.map(t => `<form class="ws-template" data-template="${esc(t.event)}" novalidate>
          <label class="ws-check"><input type="checkbox" name="enabled"${t.enabled ? " checked" : ""}${dis}/> <strong>${esc(t.event.replace(/_/g, " "))}</strong></label>
          <label for="tt-${esc(t.event)}-title">Title</label><input id="tt-${esc(t.event)}-title" name="title" class="input" maxlength="160" value="${esc(t.title)}"${dis} aria-label="Title"/>
          <label for="tt-${esc(t.event)}-body">Message</label><textarea id="tt-${esc(t.event)}-body" name="body" class="input" maxlength="1500"${dis} aria-label="Message">${esc(t.body)}</textarea>
          <div class="ws-preview" aria-live="polite"></div>
          <div class="ws-inline"><button type="button" class="btn btn-ghost btn-sm" data-act="preview-template">Preview</button>
          ${editable ? `<button type="submit" class="btn btn-primary btn-sm">Save</button>` : ""}</div></form>`).join("")}`;
    } catch (e) { host.innerHTML = tmErrorBox("Templates unavailable", errMessage(e)); }
  }

  // ── Actions & events ─────────────────────────────────────────────────────────
  Object.assign(WS.actions, {
    "add-action": () => { if (actionCount < 10) $("#rf-actions").insertAdjacentHTML("beforeend", actionRow(actionCount++)); },
    "delete-rule": async (el) => {
      if (!(await WS.dialog.confirm("Delete rule", "Delete this automation rule?", "Delete"))) return;
      await api(`/workspace/automation/rules/${encodeURIComponent(el.dataset.id)}`, { method: "DELETE" });
      showToast("Rule deleted");
      renderRules();
    },
    "log-page": (el) => renderLog(Number(el.dataset.offset)),
    "scan-due": async () => { const r = await api("/workspace/automation/scan-due", { method: "POST" }); showToast(`${r.due_soon_events} due-soon event(s) fired`); renderLog(); },
    "wf-add": () => { syncDraftFromInputs(); wfDraft.statuses.push({ id: null, name: "New status", category: "progress", legacy_status: "In Progress", wip_limit: null }); renderWorkflow(); },
    "wf-remove": (el) => { syncDraftFromInputs(); wfDraft.statuses.splice(Number(el.dataset.i), 1); renderWorkflow(); },
    "wf-up": (el) => { syncDraftFromInputs(); const i = Number(el.dataset.i); const s = wfDraft.statuses; [s[i - 1], s[i]] = [s[i], s[i - 1]]; renderWorkflow(); },
    "wf-reset": () => { wfDraft = null; renderWorkflow(); },
    "preview-template": async (el) => {
      const form = el.closest("form");
      const issueId = S.board && S.board.issues[0] ? S.board.issues[0].id : null;
      const r = await api("/workspace/teams-templates/preview", { method: "POST", json: { title: form.elements.title.value, body: form.elements.body.value, issue_id: issueId } });
      $(".ws-preview", form).textContent = `${r.title}\n${r.body}`;
    },
  });
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    if (el.dataset && el.dataset.ruleToggle) {
      try { await api(`/workspace/automation/rules/${encodeURIComponent(el.dataset.ruleToggle)}`, { method: "PATCH", json: { enabled: el.checked } }); showToast(el.checked ? "Rule enabled" : "Rule disabled"); }
      catch (e) { el.checked = !el.checked; showToast(errMessage(e), true); }
    }
    if (el.id === "wf-allow-all") { syncDraftFromInputs(); $("#wf-matrix").hidden = el.checked; if (!el.checked) renderWorkflow(); }
  });
  document.addEventListener("submit", async (ev) => {
    const f = ev.target;
    const handlers = {
      "ws-rule-form": submitRule,
      "ws-workflow-form": saveWorkflow,
      "ws-project-form": async () => {
        await api(`/workspace/projects/${encodeURIComponent(S.project.id)}`, { method: "PATCH", json: {
          name: $("#pf-name").value.trim(), description: $("#pf-desc").value, lead_id: $("#pf-lead").value || null } });
        showToast("Project saved");
        await WS.reloadProjects();
      },
      "ws-new-project-form": async () => {
        const p = await api("/workspace/projects", { method: "POST", json: { key: $("#np-key").value.trim().toUpperCase(),
          name: $("#np-name").value.trim(), department: $("#np-dept") ? ($("#np-dept").value.trim() || null) : null } });
        showToast(`Project ${p.key} created`);
        await WS.reloadProjects();
        $("#ws-project").value = p.id;
        $("#ws-project").dispatchEvent(new Event("change", { bubbles: true }));
      },
    };
    const tpl = f.dataset && f.dataset.template;
    if (!handlers[f.id] && !tpl) return;
    ev.preventDefault();
    try {
      if (tpl) {
        await api(`/workspace/teams-templates/${encodeURIComponent(tpl)}`, { method: "PUT", json: {
          title: f.elements.title.value, body: f.elements.body.value, enabled: f.elements.enabled.checked } });
        showToast("Template saved");
      } else await handlers[f.id]();
    } catch (e) { showToast(errMessage(e), true); }
  });

  Object.assign(WS.views, {
    automation: { render: () => { renderRules(); renderRuleForm(); renderLog(); } },
    settings: { render: () => { wfDraft = null; renderProjectForm(); renderWorkflow(); renderTeams(); } },
  });
})();
