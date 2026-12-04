/* ==========================================================================
   frontend/js/meetings.js — Meetings & Review (Phase 4)
   Search/history, new meeting (hosts), minutes, editable timestamped transcript
   and the human-in-the-loop review panel (accept / reject / edit / merge).
   CSP-strict: no inline handlers or styles; all user data escaped.
   ========================================================================== */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const esc = (s) => escapeHtml(s === null || s === undefined ? "" : String(s)).replace(/'/g, "&#39;");
  const PRIORITIES = ["High", "Medium", "Low"];
  const SVG = {
    high: '<path d="M12 3l2.6 5.6 6.1.7-4.5 4.2 1.2 6L12 16.6 6.6 19.5l1.2-6L3.3 9.3l6.1-.7z"/>',
    medium: '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 010 16z" fill="currentColor"/>',
    low: '<circle cx="12" cy="12" r="8"/><path d="M12 8v5M12 16h.01"/>',
    warn: '<path d="M12 3l10 18H2z"/><path d="M12 10v4M12 17h.01"/>',
    user: '<circle cx="12" cy="8" r="4"/><path d="M4 21v-1a6 6 0 0112 0v1"/>',
    voice: '<path d="M2 12h3l3-8 4 16 3-8h7"/>',
    edit: '<path d="M4 20h4L19 9l-4-4L4 16z"/>',
    share: '<path d="M4 12h12M12 6l6 6-6 6"/>',
  };
  const icon = (k, size = 14) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" aria-hidden="true">${SVG[k] || ""}</svg>`;

  let USER = null;
  let OPTIONS = null;
  let CUR = null;            // current meeting detail payload
  let ASSIGNABLE = [];
  let PAGE = 1;
  let ACTIVE_SEC = "history";

  /* ── helpers ───────────────────────────────────────────────────────────── */
  async function api(path, opts = {}) {
    const o = Object.assign({}, opts);
    if (o.json !== undefined) {
      o.headers = Object.assign({ "Content-Type": "application/json" }, o.headers || {});
      o.body = JSON.stringify(o.json);
      delete o.json;
    }
    let res;
    try { res = await apiFetch(path, o); } catch (e) { return { ok: false, status: 0, data: { detail: String(e.message || e) } }; }
    let data = null;
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) { try { data = await res.json(); } catch (_) { data = null; } }
    return { ok: res.ok, status: res.status, data, res };
  }
  function errText(r, fallback) {
    const d = r && r.data && r.data.detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d) && d.length && d[0].msg) return d.map(x => x.msg).join("; ");
    return fallback || `Request failed (${r ? r.status : "network"})`;
  }
  function setStatus(id, msg, isError) {
    const el = $(id);
    if (!el) return;
    el.textContent = msg || "";
    el.classList.toggle("is-error", Boolean(isError));
  }
  function fmtDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleString(undefined, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }
  function confBadge(label, score) {
    const key = String(label || "Low").toLowerCase();
    const pct = typeof score === "number" ? ` · ${Math.round(score * 100)}%` : "";
    return `<span class="mt-conf mt-conf-${esc(key)}">${icon(key === "high" ? "high" : key === "medium" ? "medium" : "low")}<span>${esc(label || "Low")} confidence${esc(pct)}</span></span>`;
  }
  function reviewStatePill(st) {
    const map = { proposed: ["Proposed", "todo"], accepted: ["Accepted", "done"], rejected: ["Rejected", "blocked"], merged: ["Merged", "progress"] };
    const [lbl, cat] = map[st] || [st, "todo"];
    return tmStatusPill(lbl, cat);
  }
  function meetingStatusPill(st) {
    return st === "finalized" ? tmStatusPill("Finalized", "done") : tmStatusPill("In review", "progress");
  }
  function highlight(text, terms) {
    let out = esc(text);
    (terms || []).forEach(t => {
      if (!/^[\w'-]+$/.test(t)) return;
      const safe = esc(t).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      out = out.replace(new RegExp(`(${safe})`, "gi"), "<mark>$1</mark>");
    });
    return out;
  }

  /* ── accessible confirm dialog with focus trap ─────────────────────────── */
  let _dlgResolve = null;
  let _dlgReturn = null;
  function dialog(title, bodyHtml, okLabel = "Confirm", onOk = null) {
    const bd = $("mt-dialog");
    $("mt-dialog-title").textContent = title;
    $("mt-dialog-body").innerHTML = bodyHtml;
    $("mt-dialog-ok").textContent = okLabel;
    _dlgReturn = document.activeElement;
    bd.hidden = false;
    const first = bd.querySelector("input, textarea, select") || $("mt-dialog-ok");
    setTimeout(() => first.focus(), 0);
    return new Promise(resolve => {
      _dlgResolve = (ok) => {
        let val = ok;
        if (ok && onOk) val = onOk();
        if (ok && val === false) return;   // validation failed — keep the dialog open
        bd.hidden = true;
        _dlgResolve = null;
        if (_dlgReturn && _dlgReturn.focus) _dlgReturn.focus();
        resolve(val);
      };
    });
  }
  function wireDialog() {
    const bd = $("mt-dialog");
    $("mt-dialog-ok").addEventListener("click", () => _dlgResolve && _dlgResolve(true));
    $("mt-dialog-cancel").addEventListener("click", () => _dlgResolve && _dlgResolve(false));
    bd.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); if (_dlgResolve) _dlgResolve(false); return; }
      if (e.key !== "Tab") return;
      const f = Array.from(bd.querySelectorAll("button, input, select, textarea, [tabindex]:not([tabindex='-1'])")).filter(x => !x.disabled);
      if (!f.length) return;
      const a = f[0], z = f[f.length - 1];
      if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); }
      else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
    });
    bd.addEventListener("click", (e) => { if (e.target === bd && _dlgResolve) _dlgResolve(false); });
  }

  /* ── section navigation & create (hosts) ────────────────────────────────── */
  function activateSection(sec, focusTab = false) {
    const canHost = Boolean(OPTIONS && OPTIONS.can_host);
    const next = (sec === "review" || (sec === "create" && canHost)) ? sec : "history";
    ACTIVE_SEC = next;
    const tabs = [$("mt-sec-history"), $("mt-sec-review"), $("mt-sec-create")].filter((el) => el && !el.hidden);
    tabs.forEach((tab) => {
      const on = tab.dataset.sec === next;
      tab.setAttribute("aria-selected", String(on));
      tab.tabIndex = on ? 0 : -1;
      if (focusTab && on) tab.focus();
    });
    if ($("mt-search-card")) $("mt-search-card").hidden = next !== "history";
    if ($("mt-create")) $("mt-create").hidden = !(next === "create" && canHost);
    if ($("mt-detail")) $("mt-detail").hidden = !(next === "review" && Boolean(CUR));
    if ($("mt-detail-empty")) $("mt-detail-empty").hidden = !(next === "review" && !CUR);
  }

  function wireSectionTabs() {
    const allTabs = [$("mt-sec-history"), $("mt-sec-review"), $("mt-sec-create")].filter(Boolean);
    allTabs.forEach((tab) => {
      tab.addEventListener("click", () => activateSection(tab.dataset.sec, false));
      tab.addEventListener("keydown", (e) => {
        if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
        e.preventDefault();
        const visible = allTabs.filter((x) => !x.hidden);
        const idx = visible.indexOf(tab);
        if (idx === -1 || !visible.length) return;
        const step = e.key === "ArrowRight" ? 1 : -1;
        const target = visible[(idx + step + visible.length) % visible.length];
        activateSection(target.dataset.sec, true);
      });
    });
    if ($("mt-jump-history")) {
      $("mt-jump-history").addEventListener("click", () => activateSection("history", true));
    }
  }

  function wireTabs() {
    const tabs = [$("mt-tab-paste"), $("mt-tab-upload")];
    const select = (t) => {
      tabs.forEach(x => {
        const on = x === t;
        x.setAttribute("aria-selected", String(on));
        x.tabIndex = on ? 0 : -1;
        $(x.getAttribute("aria-controls")).hidden = !on;
      });
      t.focus();
    };
    tabs.forEach((t, i) => {
      t.addEventListener("click", () => select(t));
      t.addEventListener("keydown", (e) => {
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") { e.preventDefault(); select(tabs[(i + 1) % tabs.length]); }
      });
    });
  }

  function fillOptions() {
    const lang = $("mt-up-lang");
    lang.innerHTML = (OPTIONS.languages || []).map(l => `<option value="${esc(l.code)}">${esc(l.label)}</option>`).join("");
    const model = $("mt-up-model");
    const def = OPTIONS.default_model || "base";
    model.innerHTML = `<option value="">Admin default (${esc(def)})</option>` + (OPTIONS.models || []).filter(m => m.allowed).map(m =>
      `<option value="${esc(m.size)}">${esc(m.size)}${m.installed ? " — installed" : " — not installed (uses default)"}</option>`).join("");
    $("mt-up-hint").textContent = `Up to ${OPTIONS.max_upload_mb} MB / ${Math.round((OPTIONS.max_audio_seconds || 3600) / 60)} min. Audio is transcribed on this computer and discarded — only the text is kept.`;
  }

  async function onPaste(e) {
    e.preventDefault();
    const transcript = $("mt-paste-text").value.trim();
    if (!transcript) { setStatus("mt-create-status", "Paste at least one transcript line.", true); $("mt-paste-text").focus(); return; }
    const btn = $("mt-paste-submit");
    btn.disabled = true;
    setStatus("mt-create-status", "Extracting action items…");
    const r = await api("/meetings", { method: "POST", json: {
      title: $("mt-paste-title").value.trim() || "Team meeting",
      meeting_date: $("mt-paste-date").value || null,
      transcript,
    } });
    btn.disabled = false;
    if (!r.ok) { setStatus("mt-create-status", errText(r, "Could not create the meeting."), true); return; }
    setStatus("mt-create-status", `Meeting created with ${r.data.review_items.length} proposal(s) to review.`);
    $("mt-paste-text").value = "";
    showDetail(r.data);
    search(1);
  }

  async function onUpload(e) {
    e.preventDefault();
    const f = $("mt-up-file").files && $("mt-up-file").files[0];
    if (!f) { setStatus("mt-create-status", "Choose a recording first.", true); $("mt-up-file").focus(); return; }
    const fd = new FormData();
    fd.append("file", f, f.name);
    fd.append("title", $("mt-up-title").value.trim() || "Team meeting");
    fd.append("language", $("mt-up-lang").value || "auto");
    fd.append("asr_model", $("mt-up-model").value || "");
    const btn = $("mt-up-submit");
    btn.disabled = true;
    setStatus("mt-create-status", "Transcribing on this computer… this can take a minute for long recordings.");
    const r = await api("/meetings/upload", { method: "POST", body: fd });
    btn.disabled = false;
    if (!r.ok) { setStatus("mt-create-status", errText(r, "Upload failed."), true); return; }
    const used = r.data.asr ? ` (model: ${r.data.asr.model_used})` : "";
    setStatus("mt-create-status", `Transcribed${used}: ${r.data.segments.length} turn(s), ${r.data.review_items.length} proposal(s).`);
    $("mt-up-file").value = "";
    showDetail(r.data);
    search(1);
  }

  /* ── search ────────────────────────────────────────────────────────────── */
  async function loadPeople() {
    const r = await api("/meetings/people");
    if (!r.ok || !Array.isArray(r.data)) return;
    $("mt-speaker").innerHTML = `<option value="">Anyone</option>` + r.data.map(u =>
      `<option value="${esc(u.id)}">${esc(u.full_name)}${u.department ? " (" + esc(u.department) + ")" : ""}</option>`).join("");
  }

  async function search(page) {
    PAGE = page || 1;
    const box = $("mt-results");
    box.innerHTML = tmSkeleton(4);
    const p = new URLSearchParams();
    const q = $("mt-q").value.trim();
    if (q) p.set("q", q);
    if ($("mt-from").value) p.set("date_from", $("mt-from").value);
    if ($("mt-to").value) p.set("date_to", $("mt-to").value);
    if ($("mt-speaker").value) p.set("speaker_id", $("mt-speaker").value);
    if ($("mt-status-filter").value) p.set("status", $("mt-status-filter").value);
    p.set("page", String(PAGE));
    p.set("page_size", "10");
    const r = await api("/meetings?" + p.toString());
    if (!r.ok) { box.innerHTML = tmErrorBox("Could not load meetings", errText(r)); $("mt-pager").innerHTML = ""; return; }
    const d = r.data;
    $("mt-result-count").textContent = `${d.total} meeting${d.total === 1 ? "" : "s"}`;
    if (!d.items.length) {
      box.innerHTML = tmEmpty(q ? "No meetings match your search" : "No meetings yet",
        q ? "Try fewer words or a wider date range." : (OPTIONS && OPTIONS.can_host ? "Paste a transcript or upload a recording above." : "Meetings you take part in will appear here."));
      $("mt-pager").innerHTML = "";
      return;
    }
    box.innerHTML = `<ul class="mt-result-list">` + d.items.map(m => {
      const c = m.counts || {};
      return `<li><button type="button" class="mt-result" data-open="${esc(m.id)}" aria-label="Open meeting ${esc(m.title)}">
        <span class="mt-result-top"><span class="mt-result-title">${esc(m.title)}</span>${meetingStatusPill(m.status)}</span>
        <span class="mt-result-meta">${esc(fmtDate(m.meeting_date))} · Host: ${esc(m.host_name)}${m.participants && m.participants.length ? " · " + esc(m.participants.slice(0, 4).join(", ")) : ""}</span>
        <span class="mt-result-snippet">${highlight(m.snippet || "", d.query_terms)}</span>
        <span class="mt-result-counts">${esc(c.proposed || 0)} to review · ${esc(c.accepted || 0)} accepted · ${esc(c.rejected || 0)} rejected</span>
      </button></li>`;
    }).join("") + `</ul>`;
    $("mt-pager").innerHTML = d.pages > 1 ? `
      <button type="button" class="btn btn-ghost btn-sm" data-page="${PAGE - 1}" ${PAGE <= 1 ? "disabled" : ""}>Previous</button>
      <span class="mt-muted">Page ${esc(d.page)} of ${esc(d.pages)}</span>
      <button type="button" class="btn btn-ghost btn-sm" data-page="${PAGE + 1}" ${PAGE >= d.pages ? "disabled" : ""}>Next</button>` : "";
  }

  /* ── detail ────────────────────────────────────────────────────────────── */
  async function openMeeting(id, focus = true) {
    const sec = $("mt-detail");
    sec.hidden = false;
    $("mt-review").innerHTML = tmSkeleton(5);
    $("mt-minutes").innerHTML = tmSkeleton(3);
    $("mt-transcript").innerHTML = tmSkeleton(4);
    const r = await api(`/meetings/${encodeURIComponent(id)}`);
    if (!r.ok) {
      $("mt-detail-title").textContent = "Meeting";
      $("mt-detail-sub").textContent = "";
      $("mt-detail-actions").innerHTML = "";
      $("mt-review-tools").innerHTML = "";
      $("mt-review").innerHTML = tmErrorBox(r.status === 404 ? "Meeting not found" : "Could not load the meeting", r.status === 404 ? "It may be outside your scope or deleted." : errText(r));
      $("mt-minutes").innerHTML = "";
      $("mt-transcript").innerHTML = "";
      return;
    }
    showDetail(r.data, focus);
  }

  async function showDetail(data, focus = true) {
    CUR = data;
    const m = data.meeting;
    const perm = data.permissions || {};
    if ($("mt-sec-review-badge")) $("mt-sec-review-badge").hidden = false;
    activateSection("review", false);
    try { history.replaceState(null, "", "#meeting=" + encodeURIComponent(m.id)); } catch (_) {}
    $("mt-detail-title").textContent = m.title;
    const bits = [fmtDate(m.meeting_date), "Host: " + (m.host_name || ""), m.status === "finalized" ? "Finalized" : "In review"];
    if (m.asr_model) bits.push("Model: " + m.asr_model);
    if (m.language) bits.push("Language: " + String(m.language).toUpperCase());
    $("mt-detail-sub").textContent = bits.filter(Boolean).join(" · ");
    const acts = [
      `<button type="button" class="btn btn-ghost btn-sm" data-act="back-history">← Back to history</button>`,
      `<button type="button" class="btn btn-ghost btn-sm" data-act="export" data-fmt="pdf">Export PDF</button>`,
      `<button type="button" class="btn btn-ghost btn-sm" data-act="export" data-fmt="xlsx">Export Excel</button>`,
    ];
    if (perm.can_manage) {
      acts.push(`<button type="button" class="btn btn-ghost btn-sm" data-act="regen">Regenerate minutes</button>`);
      if (!perm.is_finalized) {
        acts.push(`<button type="button" class="btn btn-ghost btn-sm" data-act="reextract">Re-extract actions</button>`);
        acts.push(`<button type="button" class="btn btn-primary btn-sm" data-act="finalize">Finalize</button>`);
      }
    }
    $("mt-detail-actions").innerHTML = acts.join("");
    $("mt-review-tools").innerHTML = perm.can_manage ? `<button type="button" class="btn btn-ghost btn-sm" id="mt-merge-btn" data-act="merge" disabled>Merge selected (0/2)</button>` : "";
    if (perm.can_manage) {
      const r = await api(`/meetings/${encodeURIComponent(m.id)}/assignable`);
      ASSIGNABLE = r.ok && Array.isArray(r.data) ? r.data : [];
    } else {
      ASSIGNABLE = [];
    }
    renderReview();
    renderMinutes();
    renderTranscript();
    if (focus) $("mt-detail").focus();
  }

  function canEditItem(it) {
    const perm = (CUR && CUR.permissions) || {};
    if (it.status !== "proposed") return false;
    if (perm.can_manage) return true;
    return Boolean(perm.can_decide_own && USER && it.owner_id === USER.id);
  }

  function renderReview() {
    const box = $("mt-review");
    const items = CUR.review_items || [];
    const perm = CUR.permissions || {};
    if (!items.length) {
      box.innerHTML = tmEmpty("No proposals", USER.role === "employee" ? "Nothing from this meeting is assigned to you." : "No action items were detected in the transcript.");
      return;
    }
    const order = { proposed: 0, accepted: 1, rejected: 2, merged: 3 };
    const sorted = items.slice().sort((a, b) => (order[a.status] - order[b.status]) || ((a.start_sec || 0) - (b.start_sec || 0)));
    box.innerHTML = `<ul class="mt-items">` + sorted.map(it => renderItem(it, perm)).join("") + `</ul>`;
    updateMergeBtn();
  }

  function renderItem(it, perm) {
    const id = esc(it.id);
    const editable = canEditItem(it);
    const ownerName = it.owner_name || (it.owner_spoken ? `“${it.owner_spoken}” (unmatched)` : "Unassigned");
    const head = `<div class="mt-item-head">
        ${confBadge(it.confidence_label, it.confidence)}
        <span class="mt-kind mt-kind-${it.kind === "delegation" ? "deleg" : "task"}">${icon(it.kind === "delegation" ? "share" : "user")}<span>${it.kind === "delegation" ? "Delegation" : "Task"}</span></span>
        ${reviewStatePill(it.status)}
        ${it.item_status === "Completed" ? tmStatusPill("Reported done", "done") : ""}
        ${perm.can_manage && it.status === "proposed" ? `<label class="mt-merge"><input type="checkbox" class="mt-merge-cb" data-merge="${id}"/> <span>Select to merge</span></label>` : ""}
      </div>`;
    let body;
    if (editable) {
      const ownerSel = perm.can_manage ? `
        <div class="mt-field">
          <label class="field-label" for="rv-owner-${id}">Owner</label>
          <select class="input" id="rv-owner-${id}" data-field="owner_id" aria-label="Owner">
            <option value="">${it.owner_id ? "" : "Pick an owner…"}</option>
            ${ASSIGNABLE.map(u => `<option value="${esc(u.id)}" ${u.id === it.owner_id ? "selected" : ""}>${esc(u.full_name)}${u.department ? " (" + esc(u.department) + ")" : ""}</option>`).join("")}
          </select>
        </div>` : `<div class="mt-field"><span class="field-label">Owner</span><span class="mt-owner-ro">${icon("user")} ${esc(ownerName)}</span></div>`;
      body = `
        <div class="mt-field">
          <label class="field-label" for="rv-title-${id}">Title</label>
          <input class="input" id="rv-title-${id}" data-field="title" type="text" maxlength="255" value="${esc(it.title)}" aria-label="Title"/>
        </div>
        <div class="mt-item-grid">
          ${ownerSel}
          <div class="mt-field">
            <label class="field-label" for="rv-due-${id}">Due date</label>
            <input class="input" id="rv-due-${id}" data-field="due_date" type="date" value="${esc(it.due_date || "")}" aria-label="Due date"/>
          </div>
          <div class="mt-field">
            <label class="field-label" for="rv-prio-${id}">Priority</label>
            <select class="input" id="rv-prio-${id}" data-field="priority" aria-label="Priority">
              ${PRIORITIES.map(p => `<option value="${p}" ${p === it.priority ? "selected" : ""}>${p}</option>`).join("")}
            </select>
          </div>
        </div>`;
    } else {
      body = `<p class="mt-item-title">${esc(it.title)}</p>
        <p class="mt-item-meta">${icon("user")} ${esc(ownerName)} · Due ${esc(it.due_date || "—")} · ${tmPriorityBadge(it.priority)}</p>`;
    }
    const dup = it.possible_duplicate ? `<p class="mt-dup" role="note">${icon("warn")}<span>${esc(it.possible_duplicate[0].toUpperCase() + it.possible_duplicate.slice(1))}${typeof it.duplicate_score === "number" ? ` (${Math.round(it.duplicate_score * 100)}% similar)` : ""} — check before accepting.</span></p>` : "";
    const deleg = it.requires_confirmation && it.status === "proposed" ? `
      <div class="mt-deleg" role="note">
        <p>${icon("share")}<span>Delegation${it.speaker_label ? ` by ${esc(it.speaker_label)}` : ""} to <strong>${esc(it.owner_name || it.owner_spoken || "an unmatched person")}</strong>. Confirm the new owner before accepting.</span></p>
        ${editable ? `<label class="mt-check"><input type="checkbox" id="rv-confirm-${id}" data-confirm="${id}"/> <span>I confirm this delegation</span></label>` : ""}
      </div>` : "";
    const reasons = (it.confidence_reasons || []).length ? `
      <details class="mt-why"><summary>Why ${esc(it.confidence_label)} confidence?</summary>
        <ul>${it.confidence_reasons.map(r => `<li>${esc(r)}</li>`).join("")}</ul></details>` : "";
    const source = it.source_text ? `<p class="mt-source"><span class="mt-ts">${esc(fmtTs(it.start_sec))}</span> ${it.speaker_label ? `<strong>${esc(it.speaker_label)}:</strong> ` : ""}“${esc(it.source_text)}”</p>` : "";
    let state = "";
    if (it.status === "accepted") state = `<p class="mt-state">${icon("high")} Accepted${it.decided_by_name ? " by " + esc(it.decided_by_name) : ""} — task <span class="mt-mono">${esc(String(it.created_task_id || "").slice(0, 8))}</span> created.</p>`;
    else if (it.status === "rejected") state = `<p class="mt-state">Rejected${it.decided_by_name ? " by " + esc(it.decided_by_name) : ""}${it.decision_note ? ": " + esc(it.decision_note) : "."}</p>`;
    else if (it.status === "merged") state = `<p class="mt-state">Merged into another proposal.</p>`;
    const actions = editable ? `<div class="mt-actions mt-item-actions">
        <button type="button" class="btn btn-ghost btn-sm" data-act="save" data-id="${id}">Save edits</button>
        <button type="button" class="btn btn-primary btn-sm" data-act="accept" data-id="${id}">Accept</button>
        ${perm.can_manage ? `<button type="button" class="btn btn-ghost btn-sm" data-act="accept-draft" data-id="${id}">Accept as draft</button>` : ""}
        <button type="button" class="btn btn-danger btn-sm" data-act="reject" data-id="${id}">Reject</button>
      </div>` : "";
    return `<li class="mt-item mt-item-${esc(it.status)}" data-item="${id}">${head}${body}${dup}${deleg}${source}${reasons}${state}${actions}</li>`;
  }

  function fmtTs(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
  }

  function collectEdits(it) {
    const li = document.querySelector(`.mt-item[data-item="${CSS.escape(it.id)}"]`);
    if (!li) return {};
    const ch = {};
    li.querySelectorAll("[data-field]").forEach(el => {
      const f = el.dataset.field;
      const v = el.value;
      if (f === "title" && v.trim() && v.trim() !== it.title) ch.title = v.trim();
      if (f === "priority" && v !== it.priority) ch.priority = v;
      if (f === "due_date" && (v || null) !== (it.due_date || null)) ch.due_date = v || null;
      if (f === "owner_id" && v && v !== it.owner_id) ch.owner_id = v;
    });
    return ch;
  }

  function itemById(id) { return (CUR.review_items || []).find(x => x.id === id); }

  async function saveEdits(it, quiet) {
    const ch = collectEdits(it);
    if (!Object.keys(ch).length) { if (!quiet) setStatus("mt-detail-status", "No changes to save."); return true; }
    const r = await api(`/meetings/${encodeURIComponent(CUR.meeting.id)}/review/${encodeURIComponent(it.id)}`, { method: "PATCH", json: ch });
    if (!r.ok) { setStatus("mt-detail-status", errText(r, "Could not save the edits."), true); return false; }
    if (!quiet) setStatus("mt-detail-status", "Edits saved.");
    return true;
  }

  async function refresh(focus = false) { await openMeeting(CUR.meeting.id, focus); }

  async function onAccept(it, asDraft) {
    const confirmEl = $("rv-confirm-" + it.id);
    const wasDelegation = it.requires_confirmation;
    if (!(await saveEdits(it, true))) return;
    // owner changes can turn a task into a delegation — re-read the item before accepting
    const fresh = await api(`/meetings/${encodeURIComponent(CUR.meeting.id)}/review`);
    const cur = fresh.ok ? (fresh.data.find(x => x.id === it.id) || it) : it;
    if (cur.requires_confirmation && !(confirmEl && confirmEl.checked)) {
      if (!wasDelegation) await refresh();
      setStatus("mt-detail-status", "This is a delegation — tick “I confirm this delegation” first.", true);
      const c = $("rv-confirm-" + it.id);
      if (c) c.focus();
      return;
    }
    const r = await api(`/meetings/${encodeURIComponent(CUR.meeting.id)}/review/${encodeURIComponent(it.id)}/accept`, {
      method: "POST", json: { confirm_delegation: Boolean(confirmEl && confirmEl.checked), as_draft: Boolean(asDraft) } });
    if (!r.ok) { setStatus("mt-detail-status", errText(r, "Could not accept the item."), true); return; }
    const t = r.data.task || {};
    let msg = `Task created for ${t.assignee_name || "the owner"} (${t.workflow_state || "Sent"}).`;
    if (t.requires_manager_approval && !t.manager_approved) msg += " It needs Main Manager approval (High priority).";
    showToast(msg);
    await refresh();
    setStatus("mt-detail-status", msg);
    search(PAGE);
  }

  async function onReject(it) {
    const mid = CUR.meeting.id;
    const r = await api(`/meetings/${encodeURIComponent(mid)}/review/${encodeURIComponent(it.id)}/reject`, { method: "POST", json: {} });
    if (!r.ok) { setStatus("mt-detail-status", errText(r, "Could not reject the item."), true); return; }
    await refresh();
    setStatus("mt-detail-status", `Rejected “${it.title}”.`);
    tmUndoToast("Proposal rejected", async () => {
      const u = await api(`/meetings/${encodeURIComponent(mid)}/review/${encodeURIComponent(it.id)}/reopen`, { method: "POST" });
      if (!u.ok) throw new Error(errText(u, "Undo failed"));
      if (CUR && CUR.meeting.id === mid) await refresh();
      showToast("Proposal restored");
    });
    search(PAGE);
  }

  function selectedForMerge() {
    return Array.from(document.querySelectorAll(".mt-merge-cb:checked")).map(x => x.dataset.merge);
  }
  function updateMergeBtn() {
    const b = $("mt-merge-btn");
    if (!b) return;
    const n = selectedForMerge().length;
    b.disabled = n !== 2;
    b.textContent = `Merge selected (${n}/2)`;
  }

  async function onMerge() {
    const ids = selectedForMerge();
    if (ids.length !== 2) return;
    const a = itemById(ids[0]);
    const b = itemById(ids[1]);
    const body = `<p class="mt-muted">“${esc(a.title)}” and “${esc(b.title)}” become one proposal (earliest due date, highest priority). The second is marked merged.</p>
      <label class="field-label" for="mt-merge-title">Merged title</label>
      <input class="input" id="mt-merge-title" type="text" maxlength="255" value="${esc(a.title)}"/>`;
    const title = await dialog("Merge two proposals", body, "Merge", () => {
      const v = $("mt-merge-title").value.trim();
      return v.length >= 3 ? v : false;
    });
    if (!title) return;
    const r = await api(`/meetings/${encodeURIComponent(CUR.meeting.id)}/review/merge`, { method: "POST",
      json: { primary_id: a.id, secondary_id: b.id, title } });
    if (!r.ok) { setStatus("mt-detail-status", errText(r, "Merge failed."), true); return; }
    await refresh();
    setStatus("mt-detail-status", "Proposals merged.");
  }

  /* ── minutes ───────────────────────────────────────────────────────────── */
  function renderMinutes() {
    const mn = CUR.minutes || {};
    const list = (arr, empty) => (arr && arr.length)
      ? `<ul class="mt-min-list">${arr.map(e => `<li>${e.speaker ? `<strong>${esc(e.speaker)}:</strong> ` : ""}${esc(e.text)}${e.start_sec !== null && e.start_sec !== undefined ? ` <span class="mt-ts">${esc(fmtTs(e.start_sec))}</span>` : ""}</li>`).join("")}</ul>`
      : `<p class="mt-muted">${esc(empty)}</p>`;
    const actions = (mn.action_items && mn.action_items.length)
      ? `<ul class="mt-min-list">${mn.action_items.map(a => `<li><strong>${esc(a.title)}</strong> — ${esc(a.owner || "Unassigned")}${a.due ? ", due " + esc(a.due) : ""} · ${esc(a.priority || "")} · ${esc(a.state === "accepted" ? "accepted" : "to review")}</li>`).join("")}</ul>`
      : `<p class="mt-muted">No action items.</p>`;
    const src = CUR.meeting.minutes_source === "ollama" ? "Polished by the local LLM" : (CUR.meeting.minutes_source === "edited" ? "Edited by a reviewer" : "Rule-based");
    $("mt-minutes").innerHTML = `
      <p class="mt-summary">${esc(mn.summary || "No summary yet.")}</p>
      <p class="mt-muted mt-src">${esc(src)}</p>
      <h4 class="mt-min-h">Decisions</h4>${list(mn.decisions, "No decisions recorded.")}
      <h4 class="mt-min-h">Action items</h4>${actions}
      <h4 class="mt-min-h">Blockers</h4>${list(mn.blockers, "No blockers recorded.")}
      <h4 class="mt-min-h">Risks</h4>${list(mn.risks, "No risks recorded.")}`;
  }

  /* ── transcript ────────────────────────────────────────────────────────── */
  function renderTranscript() {
    const segs = CUR.segments || [];
    const perm = CUR.permissions || {};
    if (!segs.length) { $("mt-transcript").innerHTML = tmEmpty("No transcript", "This meeting has no transcript turns."); return; }
    const editable = perm.can_manage && !perm.is_finalized;
    $("mt-transcript").innerHTML = `<ol class="mt-segs">` + segs.map(s => `
      <li class="mt-seg" data-seg="${esc(s.id)}">
        <div class="mt-seg-meta">
          <span class="mt-ts">${esc(s.ts_label)}</span>
          <strong class="mt-seg-spk">${esc(s.speaker_label)}</strong>
          <span class="badge badge-stone">${esc(String(s.source_language || "en").toUpperCase())}</span>
          ${s.identified ? `<span class="mt-tag">${icon("voice", 12)}<span>Voice ID</span></span>` : ""}
          ${s.low_confidence ? `<span class="mt-tag mt-tag-warn">${icon("warn", 12)}<span>Low confidence</span></span>` : ""}
          ${s.edited ? `<span class="mt-tag">${icon("edit", 12)}<span>Edited${s.edited_by_name ? " by " + esc(s.edited_by_name) : ""}</span></span>` : ""}
          ${editable ? `<button type="button" class="btn btn-ghost btn-sm mt-seg-edit" data-act="seg-edit" data-id="${esc(s.id)}" aria-label="Edit turn at ${esc(s.ts_label)}">Edit</button>` : ""}
        </div>
        <p class="mt-seg-text">${esc(s.text)}</p>
      </li>`).join("") + `</ol>`;
  }

  function startSegEdit(segId) {
    const li = document.querySelector(`.mt-seg[data-seg="${CSS.escape(segId)}"]`);
    const seg = (CUR.segments || []).find(s => s.id === segId);
    if (!li || !seg || li.querySelector("textarea")) return;
    const p = li.querySelector(".mt-seg-text");
    const wrap = document.createElement("div");
    wrap.className = "mt-seg-editor";
    wrap.innerHTML = `<label class="tm-sr-only" for="seg-ta-${esc(seg.id)}">Edit text at ${esc(seg.ts_label)}</label>
      <textarea class="input mt-textarea" id="seg-ta-${esc(seg.id)}" rows="3" maxlength="4000">${esc(seg.text)}</textarea>
      <div class="mt-actions">
        <button type="button" class="btn btn-primary btn-sm" data-act="seg-save" data-id="${esc(seg.id)}">Save</button>
        <button type="button" class="btn btn-ghost btn-sm" data-act="seg-cancel" data-id="${esc(seg.id)}">Cancel</button>
      </div>`;
    p.hidden = true;
    p.after(wrap);
    wrap.querySelector("textarea").focus();
  }

  async function saveSeg(segId) {
    const ta = $("seg-ta-" + segId);
    if (!ta) return;
    const text = ta.value.trim();
    if (!text) { setStatus("mt-detail-status", "Text cannot be empty.", true); return; }
    const r = await api(`/meetings/${encodeURIComponent(CUR.meeting.id)}/segments/${encodeURIComponent(segId)}`, { method: "PATCH", json: { text } });
    if (!r.ok) { setStatus("mt-detail-status", errText(r, "Could not save the transcript."), true); return; }
    await refresh();
    setStatus("mt-detail-status", "Transcript updated. Use “Re-extract actions” to refresh proposals from the edited text.");
  }

  /* ── header actions ────────────────────────────────────────────────────── */
  async function doExport(fmt) {
    setStatus("mt-detail-status", "Preparing export…");
    let res;
    try { res = await apiFetch(`/meetings/${encodeURIComponent(CUR.meeting.id)}/export?format=${fmt}`); }
    catch (e) { setStatus("mt-detail-status", "Export failed.", true); return; }
    if (!res.ok) {
      let msg = `Export failed (${res.status})`;
      try { const d = await res.json(); if (d && typeof d.detail === "string") msg = d.detail; } catch (_) {}
      setStatus("mt-detail-status", msg, true);
      return;
    }
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="?([^";]+)"?/);
    const name = m ? m[1] : `meeting.${fmt}`;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    a.className = "tm-sr-only";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    setStatus("mt-detail-status", `Downloaded ${name}.`);
  }

  async function doSimple(path, okMsg, confirmText) {
    if (confirmText) {
      const ok = await dialog("Please confirm", `<p>${esc(confirmText)}</p>`, "Continue");
      if (!ok) return;
    }
    const r = await api(`/meetings/${encodeURIComponent(CUR.meeting.id)}${path}`, { method: "POST" });
    if (!r.ok) { setStatus("mt-detail-status", errText(r), true); return; }
    await refresh();
    setStatus("mt-detail-status", okMsg);
    search(PAGE);
  }

  function wireDetail() {
    const sec = $("mt-detail");
    sec.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-act]");
      if (!b || b.disabled) return;
      const act = b.dataset.act;
      const it = b.dataset.id ? itemById(b.dataset.id) : null;
      if (act === "back-history") activateSection("history", true);
      else if (act === "export") doExport(b.dataset.fmt);
      else if (act === "regen") doSimple("/minutes/regenerate", "Minutes regenerated.");
      else if (act === "reextract") doSimple("/review/re-extract", "Proposals re-extracted from the transcript.", "Open proposals will be replaced by a fresh extraction. Accepted and rejected items are kept.");
      else if (act === "finalize") doSimple("/finalize", "Meeting finalized.", "Finalize this meeting? The transcript will be locked; remaining proposals can still be decided.");
      else if (act === "merge") onMerge();
      else if (act === "save" && it) saveEdits(it).then(ok => ok && refresh());
      else if (act === "accept" && it) onAccept(it, false);
      else if (act === "accept-draft" && it) onAccept(it, true);
      else if (act === "reject" && it) onReject(it);
      else if (act === "seg-edit") startSegEdit(b.dataset.id);
      else if (act === "seg-save") saveSeg(b.dataset.id);
      else if (act === "seg-cancel") renderTranscript();
    });
    sec.addEventListener("change", (e) => { if (e.target.classList.contains("mt-merge-cb")) updateMergeBtn(); });
  }

  /* ── boot ──────────────────────────────────────────────────────────────── */
  async function boot() {
    const user = await TMShell.ready;
    if (!user) return;
    USER = user;
    wireDialog();
    wireDetail();
    wireSectionTabs();
    $("mt-search-form").addEventListener("submit", (e) => { e.preventDefault(); search(1); });
    $("mt-pager").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-page]");
      if (b && !b.disabled) search(Number(b.dataset.page));
    });
    $("mt-results").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-open]");
      if (b) openMeeting(b.dataset.open);
    });
    if (user.role === "auditor" || user.role === "admin") {
      $("mt-ro-text").textContent = user.role === "auditor"
        ? "Auditor view — strictly read-only. You can browse, search and export meetings."
        : "Admin view — you can browse, search and export meetings. Admins never host meetings or make review decisions.";
      $("mt-ro-banner").hidden = false;
    }
    const o = await api("/meetings/options");
    OPTIONS = o.ok ? o.data : { can_host: false, languages: [], models: [] };
    if (OPTIONS.can_host) {
      if ($("mt-sec-create")) $("mt-sec-create").hidden = false;
      if ($("mt-live-host-link")) $("mt-live-host-link").hidden = false;
      fillOptions();
      wireTabs();
      $("mt-paste-date").value = new Date().toISOString().slice(0, 10);
      $("mt-paste-form").addEventListener("submit", onPaste);
      $("mt-upload-form").addEventListener("submit", onUpload);
    }
    loadPeople();
    search(1);
    // Opening the 7:00 PM meeting page alerts every active member (once per day per host).
    if (OPTIONS.can_host && typeof tmNotifyStandupOnMeetingTab === "function") {
      tmNotifyStandupOnMeetingTab();
    }
    // Meetings finished on the Voice Host page land here — refresh the list when this tab is shown again
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") search(PAGE);
    });
    window.addEventListener("hashchange", () => {
      const hm = (location.hash || "").match(/meeting=([\w-]{8,64})/);
      if (hm) { search(PAGE); openMeeting(hm[1], false); }
    });
    const m = (location.hash || "").match(/meeting=([\w-]{8,64})/);
    if (m) openMeeting(m[1], false);
    else if (location.hash === "#create" && OPTIONS.can_host) activateSection("create");
    else activateSection("history");
  }

  boot();
})();
