/* ==========================================================================
   frontend/js/security.js — Security Center (/pages/security.html)
   Admin: full control · Auditor: strictly read-only (write controls are not
   rendered; the server refuses them anyway). CSP-strict: no inline handlers,
   event delegation via data-act / data-change attributes only.
   ========================================================================== */
(function () {
  "use strict";

  let ME = null;
  let RO = true;
  let USERS = [];
  const loaded = new Set();
  const state = {
    logins: { offset: 0, limit: 25 },
    audit: { offset: 0, limit: 25 },
    rbac: null,
  };

  // ── helpers ─────────────────────────────────────────────────────────────
  const $ = (sel, root) => (root || document).querySelector(sel);
  const esc = (s) => escapeHtml(s).replace(/'/g, "&#39;");
  const fmtDate = (iso) => {
    if (!iso) return "—";
    const d = new Date(iso);
    return isNaN(d) ? esc(iso) : esc(d.toLocaleString(undefined, { year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" }));
  };
  const fmtBytes = (n) => {
    if (n === null || n === undefined) return "—";
    const u = ["B", "KB", "MB", "GB", "TB"];
    let i = 0, v = Number(n);
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(i ? 1 : 0)} ${u[i]}`;
  };
  const fmtDur = (s) => {
    s = Math.max(0, Math.round(Number(s) || 0));
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  };
  const ICON_OK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" aria-hidden="true"><path d="M5 12l5 5 9-10"/></svg>';
  const ICON_NO = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" aria-hidden="true"><path d="M6 12h12"/></svg>';
  const ICON_WARN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" aria-hidden="true"><path d="M12 7v6M12 17h.01"/></svg>';
  const yes = (t = "Yes") => `<span class="sc-yes">${ICON_OK}${esc(t)}</span>`;
  const no = (t = "No") => `<span class="sc-no">${ICON_NO}${esc(t)}</span>`;
  const warn = (t) => `<span class="sc-warn">${ICON_WARN}${esc(t)}</span>`;
  const yn = (v, a = "Yes", b = "No") => (v ? yes(a) : no(b));
  const userName = (id) => { const u = USERS.find(x => x.id === id); return u ? u.username : (id ? id.slice(0, 8) + "…" : "—"); };

  /** Write button — never rendered for the auditor. */
  function wbtn(label, act, attrs = "", cls = "btn btn-ghost btn-sm") {
    if (RO) return "";
    return `<button type="button" class="${cls}" data-write="1" data-act="${esc(act)}" ${attrs}>${esc(label)}</button>`;
  }
  function tableWrap(label, inner) {
    return `<div class="sc-table-wrap" role="region" aria-label="${esc(label)}" tabindex="0">${inner}</div>`;
  }
  function userOptions(selected, allLabel = "All users") {
    return `<option value="">${esc(allLabel)}</option>` + USERS.map(u =>
      `<option value="${esc(u.id)}"${u.id === selected ? " selected" : ""}>${esc(u.username)} (${esc(u.role)})</option>`).join("");
  }

  /** apiFetch + step-up fallback (re-verify, then retry once) + JSON/error normalisation. */
  async function api(path, opts = {}, raw = false) {
    let res = await apiFetch(path, opts);
    if (res.status === 401 && res.headers.get("X-TM-Step-Up") === "required") {
      const ok = await stepUp();
      if (!ok) throw new Error("Re-verification cancelled.");
      res = await apiFetch(path, opts);
    }
    if (raw) {
      if (!res.ok) throw new Error(await errText(res));
      return res;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(detailText(data) || `Request failed (${res.status})`);
    return data;
  }
  async function errText(res) { try { return detailText(await res.json()) || `Request failed (${res.status})`; } catch (_) { return `Request failed (${res.status})`; } }
  function detailText(d) {
    if (!d) return "";
    if (typeof d.detail === "string") return d.detail;
    if (Array.isArray(d.detail)) return d.detail.map(x => (x && (x.msg || x)) || "").join(" ");
    return "";
  }
  const jsonOpts = (method, body) => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

  async function download(path, fallbackName) {
    const res = await api(path, {}, true);
    const cd = res.headers.get("Content-Disposition") || "";
    const m = /filename="?([^";]+)"?/i.exec(cd);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = (m && m[1]) || fallbackName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  // ── dialog (focus-trapped) ─────────────────────────────────────────────
  let dialogResolve = null, dialogReturn = null;
  function openDialog(html, onSubmit) {
    const wrap = $("#sc-dialog"), card = $("#sc-dialog-card");
    card.innerHTML = html;
    dialogReturn = document.activeElement;
    wrap.hidden = false;
    wrap.classList.add("open");
    const f = card.querySelector("input, select, textarea, button");
    if (f) f.focus();
    return new Promise(resolve => {
      dialogResolve = resolve;
      const form = card.querySelector("form");
      if (form) form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const btn = form.querySelector("[type=submit]");
        if (btn) btn.disabled = true;
        try {
          const v = onSubmit ? await onSubmit(form) : true;
          if (v !== false) closeDialog(v === undefined ? true : v);
        } catch (err) {
          const box = card.querySelector("[data-dialog-error]");
          if (box) box.innerHTML = tmErrorBox("Not saved", err.message);
        } finally { if (btn) btn.disabled = false; }
      });
    });
  }
  function closeDialog(value) {
    const wrap = $("#sc-dialog");
    wrap.classList.remove("open");
    wrap.hidden = true;
    $("#sc-dialog-card").innerHTML = "";
    if (dialogResolve) { const r = dialogResolve; dialogResolve = null; r(value); }
    if (dialogReturn && dialogReturn.focus) dialogReturn.focus();
  }
  document.addEventListener("keydown", (e) => {
    const wrap = $("#sc-dialog");
    if (!wrap || wrap.hidden) return;
    if (e.key === "Escape") { e.preventDefault(); closeDialog(null); return; }
    if (e.key === "Tab") {
      const f = Array.from(wrap.querySelectorAll("button, input, select, textarea, a[href], [tabindex]:not([tabindex='-1'])")).filter(x => !x.disabled);
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  });
  function confirmDialog(title, body, okLabel = "Confirm", danger = false) {
    return openDialog(`<form><h2 id="sc-dialog-title">${esc(title)}</h2><p>${esc(body)}</p>
      <div data-dialog-error></div>
      <div class="sc-dialog-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="dialog-cancel">Cancel</button>
      <button type="submit" class="btn ${danger ? "btn-danger" : "btn-primary"} btn-sm">${esc(okLabel)}</button></div></form>`);
  }
  async function stepUp() {
    const methods = [];
    if (ME && ME.has_pin) methods.push(["pin", "Backup PIN"]);
    if (!methods.length) methods.push(["password", "Account password"]);
    const v = await openDialog(`<form><h2 id="sc-dialog-title">Confirm it's you</h2>
      <p>This action needs a fresh verification (valid for a few minutes).</p>
      <div class="sc-form"><div class="sc-field"><label for="su-method">Method</label>
      <select id="su-method" class="input" name="method">${methods.map(m => `<option value="${m[0]}">${esc(m[1])}</option>`).join("")}</select></div>
      <div class="sc-field"><label for="su-code">Code or password</label>
      <input id="su-code" class="input" name="code" type="password" autocomplete="one-time-code" required/></div></div>
      <div data-dialog-error></div>
      <div class="sc-dialog-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="dialog-cancel">Cancel</button>
      <button type="submit" class="btn btn-primary btn-sm">Verify</button></div></form>`, async (form) => {
      const r = await apiFetch("/auth/step-up", jsonOpts("POST", { method: form.method.value, code: form.code.value }));
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(detailText(d) || "Verification failed.");
      saveAuth({ access_token: d.access_token });
      return true;
    });
    return Boolean(v);
  }

  // ── tabs ───────────────────────────────────────────────────────────────
  const LOADERS = {
    overview: loadOverview, sessions: loadSessions, logins: loadLogins, lockouts: loadLockouts,
    audit: loadAudit, health: loadHealth, rbac: loadRbac, flags: loadFlags,
    backups: loadBackups, privacy: loadPrivacy,
  };
  function tabs() { return Array.from(document.querySelectorAll("#sc-tablist [role=tab]")); }
  function activate(name, focus) {
    tabs().forEach(t => {
      const on = t.id === "tab-" + name;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      const p = document.getElementById(t.getAttribute("aria-controls"));
      if (p) p.hidden = !on;
      if (on && focus) t.focus();
    });
    try { localStorage.setItem("tm_sec_tab", name); } catch (_) {}
    if (history.replaceState) history.replaceState(null, "", "#" + name);
    if (!loaded.has(name)) { loaded.add(name); reload(name); }
  }
  function reload(name) {
    const p = document.getElementById("panel-" + name);
    if (!p) return;
    if (!p.innerHTML.trim()) p.innerHTML = `<div class="card">${tmSkeleton(4)}</div>`;
    LOADERS[name](p).catch(err => { p.innerHTML = tmErrorBox("Could not load this section", err.message); });
  }
  function bindTabs() {
    const list = $("#sc-tablist");
    list.addEventListener("click", (e) => {
      const t = e.target.closest("[role=tab]");
      if (t) activate(t.id.replace("tab-", ""), false);
    });
    list.addEventListener("keydown", (e) => {
      const all = tabs();
      const i = all.indexOf(document.activeElement);
      if (i < 0) return;
      let j = null;
      if (e.key === "ArrowRight") j = (i + 1) % all.length;
      else if (e.key === "ArrowLeft") j = (i - 1 + all.length) % all.length;
      else if (e.key === "Home") j = 0;
      else if (e.key === "End") j = all.length - 1;
      if (j !== null) { e.preventDefault(); activate(all[j].id.replace("tab-", ""), true); }
    });
  }

  // ── Overview ───────────────────────────────────────────────────────────
  async function loadOverview(p) {
    const [o, jobs] = await Promise.all([api("/admin/security/overview"), api("/admin/security/jobs")]);
    const chain = o.audit_chain_last_verified || {};
    const kpi = (label, val, sub, cls = "") => `<div class="sc-kpi ${cls}"><span class="sc-kpi-label">${esc(label)}</span>
      <span class="sc-kpi-val">${esc(val)}</span>${sub ? `<span class="sc-kpi-sub">${sub}</span>` : ""}</div>`;
    p.innerHTML = `
      <h2 class="tm-sr-only">Overview</h2>
      <div class="sc-kpis">
        ${kpi("Active sessions", o.active_sessions, "Signed-in devices")}
        ${kpi("Locked accounts", o.locked_accounts, o.locked_accounts ? "Review the Lockouts tab" : "None locked", o.locked_accounts ? "is-warn" : "is-ok")}
        ${kpi("Must change password", o.must_change_password, "Pending forced changes")}
        ${kpi("Failed sign-ins (24h)", o.failed_logins_24h, `${esc(o.successful_logins_24h)} successful`, o.failed_logins_24h > 20 ? "is-bad" : "")}
        ${kpi("Open incidents", o.open_incidents, "DPDP breach register", o.open_incidents ? "is-bad" : "is-ok")}
        ${kpi("Audit chain", chain.status ? chain.status.toUpperCase() : "Not run", chain.at ? "Verified " + fmtDate(chain.at) : "Run it from the Audit log tab", chain.status === "ok" ? "is-ok" : chain.status ? "is-bad" : "is-warn")}
        ${kpi("Network mode", o.lan_mode ? "LAN" : "Local only", o.lan_mode ? "Reachable on the local network" : "127.0.0.1 only")}
      </div>
      <div class="card"><div class="card-header"><h2 class="card-title" id="ov-jobs-title">Scheduled jobs</h2>
        <button type="button" class="btn btn-ghost btn-sm" data-act="reload" data-tab="overview">Refresh</button></div>
        ${jobs.items.length ? tableWrap("Scheduled jobs", `<table class="sc-table"><caption>Background jobs and their last result</caption>
          <thead><tr><th scope="col">Job</th><th scope="col">Last run</th><th scope="col">Status</th></tr></thead><tbody>
          ${jobs.items.map(j => `<tr><th scope="row">${esc(j.name)}</th><td>${fmtDate(j.last_run_at)}</td>
            <td>${j.last_status === "ok" ? yes("OK") : warn(j.last_status || "unknown")}</td></tr>`).join("")}</tbody></table>`)
          : tmEmpty("No job has run yet", "Jobs run every 15 minutes while the server is up.")}
      </div>`;
  }

  // ── Sessions ───────────────────────────────────────────────────────────
  async function loadSessions(p) {
    const uid = p.dataset.user || "";
    const d = await api("/admin/security/sessions" + (uid ? `?user_id=${encodeURIComponent(uid)}` : ""));
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Active sessions</h2>
      <div class="sc-inline"><div class="sc-field"><label for="ses-user">Filter by user</label>
      <select id="ses-user" class="input" data-change="ses-user">${userOptions(uid)}</select></div>
      ${uid ? wbtn("Force logout this user", "force-logout", `data-user="${esc(uid)}"`, "btn btn-danger btn-sm") : ""}</div></div>
      ${d.items.length ? tableWrap("Active sessions", `<table class="sc-table"><caption>${esc(d.total)} active session(s)</caption>
      <thead><tr><th scope="col">User</th><th scope="col">Client</th><th scope="col">IP</th><th scope="col">Device</th>
      <th scope="col">Signed in</th><th scope="col">Last used</th><th scope="col">Expires</th><th scope="col">Auth</th>${RO ? "" : '<th scope="col">Actions</th>'}</tr></thead>
      <tbody>${d.items.map(s => `<tr><th scope="row">${esc(s.username)} ${tmRoleBadge(s.role)}</th><td>${esc(s.client)}</td>
        <td class="sc-mono">${esc(s.ip_address || "—")}</td><td class="sc-ua">${esc((s.user_agent || "—").slice(0, 120))}</td>
        <td>${fmtDate(s.created_at)}</td><td>${fmtDate(s.last_used_at)}</td><td>${fmtDate(s.absolute_expires_at || s.expires_at)}</td>
        <td>Password</td>
        ${RO ? "" : `<td class="sc-actions">${wbtn("Revoke", "revoke-session", `data-sid="${esc(s.session_id)}" aria-label="Revoke session of ${esc(s.username)}"`)}
          ${wbtn("Force logout", "force-logout", `data-user="${esc(s.user_id)}" aria-label="Force logout ${esc(s.username)}"`, "btn btn-danger btn-sm")}</td>`}</tr>`).join("")}
      </tbody></table>`) : tmEmpty("No active sessions", uid ? "This user is not signed in anywhere." : "")}</div>`;
  }

  // ── Login history ──────────────────────────────────────────────────────
  async function loadLogins(p) {
    const st = state.logins;
    const q = new URLSearchParams({ limit: st.limit, offset: st.offset });
    if (st.user) q.set("user_id", st.user);
    if (st.success) q.set("success", st.success);
    if (st.since) q.set("since", st.since + "T00:00:00Z");
    const d = await api("/admin/security/login-history?" + q);
    const from = d.total ? st.offset + 1 : 0, to = Math.min(st.offset + st.limit, d.total);
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Login history</h2></div>
      <form class="sc-toolbar" data-form="logins">
        <div class="sc-field"><label for="lh-user">User</label><select id="lh-user" class="input" name="user">${userOptions(st.user || "")}</select></div>
        <div class="sc-field"><label for="lh-success">Result</label><select id="lh-success" class="input" name="success">
          <option value="">All</option><option value="true"${st.success === "true" ? " selected" : ""}>Successful</option>
          <option value="false"${st.success === "false" ? " selected" : ""}>Failed</option></select></div>
        <div class="sc-field"><label for="lh-since">Since</label><input id="lh-since" class="input" type="date" name="since" value="${esc(st.since || "")}"/></div>
        <button type="submit" class="btn btn-primary btn-sm">Apply filters</button>
      </form>
      ${d.items.length ? tableWrap("Login history", `<table class="sc-table"><caption>Sign-in attempts ${from}–${to} of ${esc(d.total)}</caption>
        <thead><tr><th scope="col">When</th><th scope="col">User</th><th scope="col">Result</th><th scope="col">Reason</th><th scope="col">IP</th><th scope="col">Device</th></tr></thead>
        <tbody>${d.items.map(r => `<tr><td>${fmtDate(r.at)}</td><th scope="row">${esc(r.username || "unknown user")}</th>
        <td>${r.success ? yes("Success") : warn("Failed")}</td><td>${esc(r.reason || "—")}</td><td class="sc-mono">${esc(r.ip_address || "—")}</td>
        <td class="sc-ua">${esc((r.user_agent || "—").slice(0, 100))}</td></tr>`).join("")}</tbody></table>`) : tmEmpty("No sign-in attempts match")}
      <div class="sc-pager"><span class="sc-muted">Showing ${from}–${to} of ${esc(d.total)}</span>
        <span class="sc-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="page" data-key="logins" data-dir="-1"${st.offset <= 0 ? " disabled" : ""}>Previous</button>
        <button type="button" class="btn btn-ghost btn-sm" data-act="page" data-key="logins" data-dir="1"${to >= d.total ? " disabled" : ""}>Next</button></span></div></div>`;
  }

  // ── Lockouts ───────────────────────────────────────────────────────────
  async function loadLockouts(p) {
    const d = await api("/admin/security/lockouts");
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Lockouts &amp; failed attempts</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-act="reload" data-tab="lockouts">Refresh</button></div>
      ${d.items.length ? tableWrap("Lockouts", `<table class="sc-table"><caption>Accounts that are locked or have recent failed sign-ins</caption>
      <thead><tr><th scope="col">User</th><th scope="col">Status</th><th scope="col">Locked until</th><th scope="col" class="num">Failed</th>
      <th scope="col" class="num">Lockouts</th><th scope="col">Last failure</th>${RO ? "" : '<th scope="col">Actions</th>'}</tr></thead>
      <tbody>${d.items.map(u => `<tr><th scope="row">${esc(u.username)} ${tmRoleBadge(u.role)}</th>
        <td>${u.locked ? warn("Locked") : no("Not locked")}</td><td>${fmtDate(u.locked_until)}</td>
        <td class="num">${esc(u.failed_login_count)}</td><td class="num">${esc(u.lockout_count)}</td><td>${fmtDate(u.last_failed_login_at)}</td>
        ${RO ? "" : `<td>${wbtn("Unlock", "unlock", `data-user="${esc(u.user_id)}" aria-label="Unlock ${esc(u.username)}"`, "btn btn-primary btn-sm")}</td>`}</tr>`).join("")}
      </tbody></table>`) : tmEmpty("No locked accounts", "Accounts lock after repeated failed sign-ins (progressive back-off).")}</div>`;
  }

  // ── Audit log ──────────────────────────────────────────────────────────
  function auditQuery(withPaging) {
    const st = state.audit;
    const q = new URLSearchParams();
    ["action", "actor_id", "target_id", "q"].forEach(k => { if (st[k]) q.set(k, st[k]); });
    if (st.since) q.set("since", st.since + "T00:00:00Z");
    if (st.until) q.set("until", st.until + "T23:59:59Z");
    if (withPaging) { q.set("limit", st.limit); q.set("offset", st.offset); }
    return q;
  }
  async function loadAudit(p) {
    const st = state.audit;
    const [d, jobs] = await Promise.all([api("/admin/security/audit?" + auditQuery(true)), api("/admin/security/jobs")]);
    const job = (jobs.items || []).find(j => j.name === "audit_chain_verify");
    const from = d.total ? st.offset + 1 : 0, to = Math.min(st.offset + st.limit, d.total);
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Audit chain integrity</h2>
        <div class="sc-actions"><button type="button" class="btn btn-primary btn-sm" data-act="verify-chain">Verify chain now</button></div></div>
        <p class="sc-muted" id="audit-chain-status">Scheduled verification: ${job ? `${job.last_status === "ok" ? yes("OK") : warn(job.last_status || "unknown")} · last run ${fmtDate(job.last_run_at)}` : no("Not run yet")}</p>
        <div id="audit-verify-result" aria-live="polite"></div></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Audit log</h2>
        <div class="sc-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="audit-export" data-format="json">Export signed JSON</button>
        <button type="button" class="btn btn-ghost btn-sm" data-act="audit-export" data-format="csv">Export signed CSV</button></div></div>
      <form class="sc-toolbar" data-form="audit">
        <div class="sc-field"><label for="au-action">Action</label><select id="au-action" class="input" name="action"><option value="">All actions</option>
          ${(d.actions || []).map(a => `<option value="${esc(a)}"${a === st.action ? " selected" : ""}>${esc(a)}</option>`).join("")}</select></div>
        <div class="sc-field"><label for="au-actor">Actor</label><select id="au-actor" class="input" name="actor_id">${userOptions(st.actor_id || "", "Any actor")}</select></div>
        <div class="sc-field"><label for="au-target">Target id</label><input id="au-target" class="input" name="target_id" value="${esc(st.target_id || "")}" maxlength="64"/></div>
        <div class="sc-field"><label for="au-since">From</label><input id="au-since" class="input" type="date" name="since" value="${esc(st.since || "")}"/></div>
        <div class="sc-field"><label for="au-until">To</label><input id="au-until" class="input" type="date" name="until" value="${esc(st.until || "")}"/></div>
        <div class="sc-field sc-field-grow"><label for="au-q">Search text</label><input id="au-q" class="input" type="search" name="q" value="${esc(st.q || "")}" maxlength="100"/></div>
        <button type="submit" class="btn btn-primary btn-sm">Apply filters</button>
      </form>
      ${d.items.length ? tableWrap("Audit entries", `<table class="sc-table"><caption>Entries ${from}–${to} of ${esc(d.total)} (newest first)</caption>
        <thead><tr><th scope="col" class="num">#</th><th scope="col">When</th><th scope="col">Action</th><th scope="col">Actor</th><th scope="col">Target</th><th scope="col">IP</th><th scope="col">Details</th></tr></thead>
        <tbody>${d.items.map(r => `<tr><td class="num">${esc(r.id)}</td><td>${fmtDate(r.timestamp)}</td><th scope="row" class="sc-mono">${esc(r.action)}</th>
          <td>${esc(userName(r.actor_id))}</td><td class="sc-mono">${esc(r.target_id ? r.target_id.slice(0, 12) : "—")}</td><td class="sc-mono">${esc(r.ip_address || "—")}</td>
          <td>${r.details ? `<details><summary>View</summary><pre class="sc-pre">${esc(r.details)}</pre></details>` : "—"}</td></tr>`).join("")}</tbody></table>`)
        : tmEmpty("No audit entries match these filters")}
      <div class="sc-pager"><span class="sc-muted">Showing ${from}–${to} of ${esc(d.total)}</span>
        <span class="sc-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="page" data-key="audit" data-dir="-1"${st.offset <= 0 ? " disabled" : ""}>Previous</button>
        <button type="button" class="btn btn-ghost btn-sm" data-act="page" data-key="audit" data-dir="1"${to >= d.total ? " disabled" : ""}>Next</button></span></div></div>`;
  }

  // ── Health ─────────────────────────────────────────────────────────────
  async function loadHealth(p) {
    const h = await api("/admin/ops/health");
    const m = h.models || {};
    const model = (title, x) => `<div class="sc-tile"><h3>${esc(title)}</h3><dl>
      <dt>Files</dt><dd>${x.present ? yes(`Present (${esc(x.files ?? "")})`) : warn("Missing")}</dd>
      <dt>Loaded</dt><dd>${yn(x.loaded, "In memory", "Not loaded yet")}</dd>
      <dt>Model</dt><dd>${esc(x.model || "—")}</dd><dt>Size</dt><dd>${fmtBytes(x.size_bytes)}</dd>
      ${x.load_ms ? `<dt>Load time</dt><dd>${esc(x.load_ms)} ms</dd>` : ""}</dl></div>`;
    const disk = h.disk || {}, db = h.database || {}, co = h.cohort || {}, ac = h.audit_chain || {};
    const usedPct = disk.total_bytes ? Math.round((1 - disk.free_bytes / disk.total_bytes) * 100) : 0;
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">System health</h2>
      <div class="sc-inline"><span class="sc-muted">Checked ${fmtDate(h.checked_at)}</span>
      <button type="button" class="btn btn-ghost btn-sm" data-act="reload" data-tab="health">Refresh</button></div></div>
      <div class="sc-kpis">
        <div class="sc-kpi"><span class="sc-kpi-label">Uptime</span><span class="sc-kpi-val">${esc(fmtDur(h.uptime_seconds))}</span><span class="sc-kpi-sub">Python ${esc(h.python)}</span></div>
        <div class="sc-kpi"><span class="sc-kpi-label">Database</span><span class="sc-kpi-val">${fmtBytes(db.size_bytes)}</span><span class="sc-kpi-sub">${esc(db.path || db.engine)}${db.wal_bytes ? " · WAL " + fmtBytes(db.wal_bytes) : ""}</span></div>
        <div class="sc-kpi ${disk.free_pct !== null && disk.free_pct < 10 ? "is-bad" : "is-ok"}"><span class="sc-kpi-label">Disk free</span><span class="sc-kpi-val">${fmtBytes(disk.free_bytes)}</span>
          <span class="sc-kpi-sub">${esc(disk.free_pct ?? "—")}% free of ${fmtBytes(disk.total_bytes)}</span>
          <span class="sc-meter" role="img" aria-label="Disk ${usedPct}% used"><span data-w="${usedPct}"></span></span></div>
        <div class="sc-kpi ${co.present ? "is-ok" : "is-warn"}"><span class="sc-kpi-label">AS-Norm cohort</span><span class="sc-kpi-val">${esc(co.size || 0)}</span><span class="sc-kpi-sub">${co.present ? `speakers · dim ${esc(co.dim ?? "—")}` : "cohort.npz missing"}</span></div>
        <div class="sc-kpi ${ac.last_status === "ok" ? "is-ok" : "is-warn"}"><span class="sc-kpi-label">Audit chain</span><span class="sc-kpi-val">${esc((ac.last_status || "not run").toUpperCase())}</span><span class="sc-kpi-sub">${esc(ac.rows)} rows · ${fmtDate(ac.last_verified_at)}</span></div>
        <div class="sc-kpi"><span class="sc-kpi-label">Backups</span><span class="sc-kpi-val">${esc((h.backups || {}).count || 0)}</span><span class="sc-kpi-sub">Latest ${fmtDate((h.backups || {}).latest)}</span></div>
      </div>
      <h3 class="card-title">Offline models</h3>
      <div class="sc-health-grid">${model("SpeechBrain ECAPA", m.speechbrain || {})}${model("Whisper (faster-whisper)", m.whisper || {})}${model("Silero VAD", m.silero || {})}
        <div class="sc-tile"><h3>AASIST anti-spoof (optional)</h3><dl><dt>Weights</dt><dd>${(m.aasist || {}).present ? yes("Present") : no("Not installed")}</dd>
        <dt>Flag</dt><dd>${yn((m.aasist || {}).flag_enabled, "Enabled", "Disabled")}</dd><dt>Path</dt><dd class="sc-mono">${esc((m.aasist || {}).path || "")}</dd></dl></div></div>
      ${tableWrap("Package versions", `<table class="sc-table"><caption>Installed package versions</caption><thead><tr><th scope="col">Package</th><th scope="col">Version</th></tr></thead>
        <tbody>${Object.entries(h.packages || {}).map(([k, v]) => `<tr><th scope="row">${esc(k)}</th><td class="sc-mono">${v ? esc(v) : no("Not installed")}</td></tr>`).join("")}</tbody></table>`)}
      </div>`;
  }

  // ── Role access (condensed RBAC: one row per area, not per route) ─────
  const ROLE_LABELS = { admin: "Manager", manager: "Sub Manager", sub_manager: "Sub Manager", employee: "Employee", auditor: "Auditor" };
  function areaLabel(tag) {
    return String(tag || "misc").replace(/[-_]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
  }
  async function loadRbac(p) {
    if (!state.rbac) state.rbac = await api("/admin/security/rbac-matrix");
    const m = state.rbac;
    const areas = {};
    m.items.forEach(i => {
      const a = areas[i.tag] || (areas[i.tag] = { total: 0, allowed: {} });
      a.total += 1;
      m.roles.forEach(r => { if (i.roles[r]) a.allowed[r] = (a.allowed[r] || 0) + 1; });
    });
    const cell = (n, total) => !n ? `<span class="sc-no">${ICON_NO}None</span>`
      : n === total ? `<span class="sc-yes">${ICON_OK}Full</span>` : warn("Partial");
    const rows = Object.keys(areas).sort();
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Role access by area</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-act="reload" data-tab="rbac">Refresh</button></div>
      <p class="sc-muted">What each role can do in each part of the app. <b>Full</b> = every action, <b>Partial</b> = some actions (for example view but not change), <b>None</b> = no access. Department and ownership limits apply on top.</p>
      ${tableWrap("Role access", `<table class="sc-table sc-rbac"><caption>${esc(rows.length)} areas</caption>
        <thead><tr><th scope="col">Area</th>${m.roles.map(r => `<th scope="col">${esc(ROLE_LABELS[r] || r)}</th>`).join("")}</tr></thead>
        <tbody>${rows.map(tag => `<tr><th scope="row">${esc(areaLabel(tag))}</th>
          ${m.roles.map(r => `<td class="cell">${cell(areas[tag].allowed[r] || 0, areas[tag].total)}</td>`).join("")}</tr>`).join("")}</tbody></table>`)}</div>`;
  }

  // ── Feature flags ──────────────────────────────────────────────────────
  async function loadFlags(p) {
    const d = await api("/admin/ops/flags");
    const dis = RO ? " disabled" : "";
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Feature flags</h2></div>
      ${tableWrap("Feature flags", `<table class="sc-table"><caption>Stored in the feature_flags table · use <code>is_enabled(flag, default)</code> in code</caption>
      <thead><tr><th scope="col">Flag</th><th scope="col">State</th><th scope="col">Description</th><th scope="col">Source</th><th scope="col">Updated</th></tr></thead>
      <tbody>${d.items.map(f => `<tr><th scope="row" class="sc-mono">${esc(f.key)}</th>
        <td><label class="sc-switch"><input type="checkbox" role="switch" data-change="flag" data-key="${esc(f.key)}"${f.enabled ? " checked" : ""}${dis}${RO ? "" : ' data-write="1"'} aria-label="${esc(f.key)}"/>${f.enabled ? "On" : "Off"}</label></td>
        <td>${esc(f.description)}</td><td>${esc(f.source)}${f.source !== "default" ? "" : ` (default ${f.default ? "on" : "off"})`}</td><td>${fmtDate(f.updated_at)}</td></tr>`).join("")}</tbody></table>`)}
      </div>
      <div class="card"><div class="card-header"><h2 class="card-title">Live voice toggles</h2></div>
      <p class="sc-muted">These stay in the system settings and are changed through the existing settings endpoint.</p>
      ${tableWrap("Live voice toggles", `<table class="sc-table"><caption>Read-through of the live voice settings</caption>
      <thead><tr><th scope="col">Setting</th><th scope="col">State</th><th scope="col">Managed by</th></tr></thead>
      <tbody>${d.live_settings.map(f => `<tr><th scope="row">${esc(f.label)}</th>
        <td><label class="sc-switch"><input type="checkbox" role="switch" data-change="live-setting" data-key="${esc(f.key)}"${f.enabled ? " checked" : ""}${dis}${RO ? "" : ' data-write="1"'} aria-label="${esc(f.label)}"/>${f.enabled ? "On" : "Off"}</label></td>
        <td class="sc-mono">${esc(f.managed_by)}</td></tr>`).join("")}</tbody></table>`)}</div>`;
  }

  // ── Backups ────────────────────────────────────────────────────────────
  async function loadBackups(p) {
    const [b, r] = await Promise.all([api("/admin/ops/backups"), api("/admin/ops/restores")]);
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">Encrypted backups</h2>
      ${wbtn("Create encrypted backup", "backup-create", "", "btn btn-primary btn-sm")}</div>
      <p class="sc-muted">${esc(b.encryption)} · stored in <span class="sc-mono">${esc(b.directory)}</span> · never leaves this machine.</p>
      <div id="backup-result" aria-live="polite"></div>
      ${b.items.length ? tableWrap("Backups", `<table class="sc-table"><caption>${esc(b.items.length)} backup(s), newest first</caption>
        <thead><tr><th scope="col">File</th><th scope="col">Created</th><th scope="col" class="num">Size</th><th scope="col">SHA-256</th>${RO ? "" : '<th scope="col">Actions</th>'}</tr></thead>
        <tbody>${b.items.map(x => `<tr><th scope="row" class="sc-mono">${esc(x.name)}</th><td>${fmtDate(x.created_at)}</td><td class="num">${fmtBytes(x.size_bytes)}</td>
          <td class="sc-mono" title="${esc(x.sha256)}">${esc(x.sha256.slice(0, 16))}…</td>
          ${RO ? "" : `<td class="sc-actions">${wbtn("Verify", "backup-verify", `data-name="${esc(x.name)}" aria-label="Verify ${esc(x.name)}"`)}
          ${wbtn("Download", "backup-download", `data-name="${esc(x.name)}" aria-label="Download ${esc(x.name)}"`)}
          ${wbtn("Restore to staging", "backup-restore", `data-name="${esc(x.name)}" aria-label="Restore ${esc(x.name)} to staging"`, "btn btn-danger btn-sm")}</td>`}</tr>`).join("")}</tbody></table>`)
        : tmEmpty("No backups yet", RO ? "" : "Create one now — it includes the database and config/.")}</div>
      <div class="card"><div class="card-header"><h2 class="card-title">Staged restores</h2></div>
      <p class="sc-muted">A restore never overwrites the live database. Files are extracted to <span class="sc-mono">data/restore_staging/&lt;timestamp&gt;/</span> with a RESTORE_INSTRUCTIONS.txt for the manual swap (server stopped).</p>
      ${r.items.length ? tableWrap("Staged restores", `<table class="sc-table"><caption>Staging folders</caption><thead><tr><th scope="col">Folder</th><th scope="col">Created</th><th scope="col">Instructions</th></tr></thead>
        <tbody>${r.items.map(x => `<tr><th scope="row" class="sc-mono">${esc(x.path)}</th><td>${fmtDate(x.created_at)}</td><td>${yn(x.has_instructions, "Present", "Missing")}</td></tr>`).join("")}</tbody></table>`)
        : tmEmpty("Nothing staged")}</div>`;
  }

  // ── Retention & DPDP ───────────────────────────────────────────────────
  async function loadPrivacy(p) {
    const [settings, cp, inc] = await Promise.all([api("/settings"), api("/admin/security/consent-policies"), api("/admin/security/incidents")]);
    const dis = RO ? " disabled" : "";
    const sevSel = (v, id) => `<select class="input" id="${id}" name="severity"${dis} aria-label="Choose an option">${["low", "medium", "high", "critical"].map(s => `<option${s === v ? " selected" : ""}>${s}</option>`).join("")}</select>`;
    p.innerHTML = `<div class="card"><div class="card-header"><h2 class="card-title">What is this page?</h2></div>
      <p><b>DPDP</b> is India's <b>Digital Personal Data Protection Act, 2023</b> — the law on how companies collect, store and delete people's personal data. Voice recordings and voice profiles are personal data, so TaskMeet follows it.</p>
      <p><b>Retention</b> is how long personal data (such as voice profiles) is kept. When the period below ends, the data is deleted automatically. "Run retention now" does that clean-up immediately.</p>
      <p class="sc-muted" style="margin-bottom:0">Also on this page: exporting or erasing one person's data when they ask (data-subject requests), the consent text people agree to, and a register of data-breach incidents (the law requires these to be recorded and reported).</p></div>
      <div class="sc-grid-2">
      <div class="card"><div class="card-header"><h2 class="card-title">Retention</h2>${wbtn("Run retention now", "run-retention", "", "btn btn-primary btn-sm")}</div>
        <form data-form="retention" class="sc-form"><div class="sc-field"><label for="ret-days">Keep voice data for (days)</label>
          <input id="ret-days" class="input" type="number" name="days" min="30" max="3650" value="${esc(settings.privacy.retention_days)}"${dis}/>
          <span class="sc-hint">30–3650 days · auto-delete on deactivation: ${settings.privacy.auto_delete_on_deactivate ? "on" : "off"}</span></div>
          ${RO ? "" : '<div class="sc-field"><span class="sc-label">Apply</span><button type="submit" class="btn btn-ghost btn-sm" data-write="1">Save retention</button></div>'}</form>
        <div id="retention-result" aria-live="polite"></div></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Data-subject requests</h2></div>
        ${RO ? `<p class="sc-muted">Data-subject exports and erasure are performed by an administrator.</p>` : `
        <form data-form="dsr" class="sc-form"><div class="sc-field sc-field-grow"><label for="dsr-user">Data subject</label>
          <select id="dsr-user" class="input" name="user" required>${userOptions("", "Choose a person…")}</select></div></form>
        <div class="sc-actions">${wbtn("Export personal data (JSON)", "dsr-export")}${wbtn("Erase voice data", "dsr-erase", "", "btn btn-danger btn-sm")}</div>
        <p class="sc-hint">Use when a person asks for a copy of their data or for their voice data to be erased. Users cannot remove their own voice — only an administrator can, here. Both actions are recorded in the audit log.</p>`}
      </div></div>
      <div class="card"><div class="card-header"><h2 class="card-title">Consent versions</h2></div>
        <p class="sc-muted">Active version in config: <strong>${esc(cp.config_version)}</strong>. Activating a new version asks everyone to re-consent.</p>
        ${cp.items.length ? tableWrap("Consent versions", `<table class="sc-table"><caption>Consent texts</caption><thead><tr><th scope="col">Version</th><th scope="col">Title</th><th scope="col">Status</th><th scope="col">Effective</th>${RO ? "" : '<th scope="col">Actions</th>'}</tr></thead>
          <tbody>${cp.items.map(c => `<tr><th scope="row">${esc(c.version)}</th><td>${esc(c.title)}</td><td>${yn(c.is_active, "Active", "Inactive")}</td><td>${fmtDate(c.effective_at)}</td>
          ${RO ? "" : `<td>${c.is_active ? "" : wbtn("Activate", "consent-activate", `data-version="${esc(c.version)}" aria-label="Activate consent ${esc(c.version)}"`)}</td>`}</tr>`).join("")}</tbody></table>`) : tmEmpty("No versioned consent texts yet")}
        ${RO ? "" : `<form data-form="consent" class="sc-form"><div class="sc-field"><label for="cp-ver">Version (e.g. 1.1)</label><input id="cp-ver" class="input" name="version" pattern="\\d+\\.\\d+" required/></div>
          <div class="sc-field"><label for="cp-title">Title</label><input id="cp-title" class="input" name="title" minlength="3" maxlength="200" required/></div>
          <div class="sc-field sc-field-grow"><label for="cp-body">Consent text</label><textarea id="cp-body" class="input" name="body" minlength="20" maxlength="20000" required></textarea></div>
          <div class="sc-field"><span class="sc-label">Save</span><button type="submit" class="btn btn-primary btn-sm" data-write="1">Add consent version</button></div></form>`}
      </div>
      <div class="card"><div class="card-header"><h2 class="card-title">Breach-incident register</h2></div>
        ${inc.items.length ? tableWrap("Breach incidents", `<table class="sc-table"><caption>DPDP breach incidents</caption><thead><tr><th scope="col">Detected</th><th scope="col">Title</th><th scope="col">Severity</th><th scope="col">Status</th><th scope="col" class="num">Affected</th><th scope="col">Board notified</th><th scope="col">Users notified</th>${RO ? "" : '<th scope="col">Actions</th>'}</tr></thead>
          <tbody>${inc.items.map(i => `<tr><td>${fmtDate(i.detected_at)}</td><th scope="row">${esc(i.title)}</th><td>${tmPriorityBadge({ low: "Low", medium: "Medium", high: "High", critical: "Highest" }[i.severity] || "Medium").replace(/>(Low|Medium|High|Highest)</, ">" + esc(i.severity) + "<")}</td>
          <td>${tmStatusPill(i.status, i.status === "closed" ? "done" : i.status === "open" ? "blocked" : "progress")}</td><td class="num">${esc(i.affected_users ?? "—")}</td>
          <td>${i.board_notified_at ? yes(new Date(i.board_notified_at).toLocaleDateString()) : no("Not yet")}</td><td>${i.users_notified_at ? yes(new Date(i.users_notified_at).toLocaleDateString()) : no("Not yet")}</td>
          ${RO ? "" : `<td>${wbtn("Update", "incident-edit", `data-id="${esc(i.id)}" aria-label="Update incident ${esc(i.title)}"`)}</td>`}</tr>`).join("")}</tbody></table>`) : tmEmpty("No incidents recorded")}
        ${RO ? "" : `<form data-form="incident" class="sc-form"><div class="sc-field"><label for="in-title">Title</label><input id="in-title" class="input" name="title" minlength="3" maxlength="200" required/></div>
          <div class="sc-field"><label for="in-sev">Severity</label>${sevSel("medium", "in-sev")}</div>
          <div class="sc-field"><label for="in-aff">Affected users</label><input id="in-aff" class="input" type="number" min="0" name="affected"/></div>
          <div class="sc-field"><label for="in-cats">Data categories (comma separated)</label><input id="in-cats" class="input" name="cats"/></div>
          <div class="sc-field sc-field-grow"><label for="in-desc">Description</label><textarea id="in-desc" class="input" name="description" minlength="3" maxlength="5000" required></textarea></div>
          <div class="sc-field"><span class="sc-label">Save</span><button type="submit" class="btn btn-primary btn-sm" data-write="1">Record incident</button></div></form>`}
      </div>`;
    p._incidents = inc.items;
  }

  // ── actions ────────────────────────────────────────────────────────────
  async function act(name, el) {
    switch (name) {
      case "dialog-cancel": return closeDialog(null);
      case "reload": if (el.dataset.tab === "rbac") state.rbac = null; return reload(el.dataset.tab);
      case "page": {
        const st = state[el.dataset.key];
        st.offset = Math.max(0, st.offset + Number(el.dataset.dir) * st.limit);
        return reload(el.dataset.key);
      }
      case "revoke-session":
        if (!(await confirmDialog("Revoke session?", "That device is signed out immediately.", "Revoke", true))) return;
        await api(`/admin/security/sessions/${encodeURIComponent(el.dataset.sid)}`, { method: "DELETE" });
        showToast("Session revoked"); return reload("sessions");
      case "force-logout":
        if (!(await confirmDialog("Force logout?", "Every session and token of this user ends now.", "Force logout", true))) return;
        await api(`/admin/security/users/${encodeURIComponent(el.dataset.user)}/force-logout`, { method: "POST" });
        showToast("All sessions ended"); return reload("sessions");
      case "unlock":
        await api(`/admin/security/users/${encodeURIComponent(el.dataset.user)}/unlock`, { method: "POST" });
        showToast("Account unlocked"); return reload("lockouts");
      case "verify-chain": {
        el.disabled = true;
        try {
          const r = await api("/admin/security/audit/verify", { method: "POST" });
          const v = r.result || r;
          $("#audit-verify-result").innerHTML = v.valid ? `<p>${yes("Chain intact")} ${esc(v.total_rows)} rows verified (${esc(v.hmac_rows)} HMAC, ${esc(v.legacy_rows)} legacy).</p>`
            : tmErrorBox("Chain broken", `First bad row #${v.broken_at_id}: ${v.reason}`);
        } finally { el.disabled = false; }
        return;
      }
      case "audit-export":
        await download(`/admin/security/audit/export?format=${el.dataset.format}&` + auditQuery(false), `audit.${el.dataset.format}`);
        return showToast("Signed export downloaded");
      case "backup-create": {
        el.disabled = true;
        try {
          const b = await api("/admin/ops/backups", { method: "POST" });
          showToast("Encrypted backup created");
          await loadBackups($("#panel-backups"));
          $("#backup-result").innerHTML = `<p>${yes("Created")} <span class="sc-mono">${esc(b.name)}</span> · SHA-256 <span class="sc-mono">${esc(b.sha256)}</span></p>`;
        } finally { el.disabled = false; }
        return;
      }
      case "backup-verify": {
        const v = await api(`/admin/ops/backups/${encodeURIComponent(el.dataset.name)}/verify`, { method: "POST" });
        $("#backup-result").innerHTML = v.ok ? `<p>${yes("Integrity OK")} ${esc(el.dataset.name)} — decrypts, ${esc(v.files.length)} files, SQLite integrity_check = ${esc(v.db_integrity || "n/a")}.</p>`
          : tmErrorBox("Integrity check failed", v.error || "The archive did not verify.");
        return;
      }
      case "backup-download":
        await download(`/admin/ops/backups/${encodeURIComponent(el.dataset.name)}/download`, el.dataset.name);
        return showToast("Download started");
      case "backup-restore": {
        if (!(await confirmDialog("Restore to staging?", "The backup is decrypted, checked and extracted to data/restore_staging/. The live database is NOT changed; you swap files manually with the server stopped.", "Restore to staging", true))) return;
        const r = await api(`/admin/ops/backups/${encodeURIComponent(el.dataset.name)}/restore`, { method: "POST" });
        await loadBackups($("#panel-backups"));
        $("#backup-result").innerHTML = `<p>${yes("Staged")} <span class="sc-mono">${esc(r.staging_dir)}</span> · integrity ${esc(r.db_integrity || "n/a")}</p><pre class="sc-pre">${esc(r.instructions)}</pre>`;
        return;
      }
      case "run-retention": {
        const r = await api("/privacy/run-retention", { method: "POST" });
        $("#retention-result").innerHTML = `<p>${yes("Done")} ${esc(r.expired_fingerprints_deleted)} fingerprints, ${esc(r.expired_embeddings_deleted)} expired embeddings, ${esc(r.deactivated_users_wiped)} deactivated users cleaned.</p>`;
        return;
      }
      case "dsr-export": {
        const uid = $("#dsr-user").value;
        if (!uid) return showToast("Choose a person first", true);
        await download(`/admin/ops/dsr/${encodeURIComponent(uid)}/export`, "dsr.json");
        return showToast("Personal-data export downloaded");
      }
      case "dsr-erase": {
        const uid = $("#dsr-user").value;
        if (!uid) return showToast("Choose a person first", true);
        if (!(await confirmDialog("Erase voice data?", `All voice embeddings of ${userName(uid)} are deleted permanently. They can re-enrol or use a PIN.`, "Erase", true))) return;
        await api(`/users/${encodeURIComponent(uid)}/voice`, { method: "DELETE" });
        return showToast("Voice data erased");
      }
      case "consent-activate":
        if (!(await confirmDialog("Activate consent version?", "Everyone who accepted an older version is asked to re-consent.", "Activate"))) return;
        await api(`/admin/security/consent-policies/${encodeURIComponent(el.dataset.version)}/activate`, { method: "POST" });
        showToast("Consent version activated"); return reload("privacy");
      case "incident-edit": {
        const inc = ($("#panel-privacy")._incidents || []).find(i => i.id === el.dataset.id);
        if (!inc) return;
        const saved = await openDialog(`<form><h2 id="sc-dialog-title">Update incident</h2><p>${esc(inc.title)}</p>
          <div class="sc-form"><div class="sc-field"><label for="ie-status">Status</label><select id="ie-status" class="input" name="status">
            ${["open", "contained", "notified", "closed"].map(s => `<option${s === inc.status ? " selected" : ""}>${s}</option>`).join("")}</select></div>
          <div class="sc-field"><label for="ie-sev">Severity</label><select id="ie-sev" class="input" name="severity">${["low", "medium", "high", "critical"].map(s => `<option${s === inc.severity ? " selected" : ""}>${s}</option>`).join("")}</select></div>
          <label class="sc-field sc-check"><input type="checkbox" name="board"${inc.board_notified_at ? " checked disabled" : ""}/>Data Protection Board notified</label>
          <label class="sc-field sc-check"><input type="checkbox" name="users"${inc.users_notified_at ? " checked disabled" : ""}/>Affected users notified</label>
          <div class="sc-field sc-field-grow"><label for="ie-rem">Remediation</label><textarea id="ie-rem" class="input" name="remediation" maxlength="5000">${esc(inc.remediation || "")}</textarea></div></div>
          <div data-dialog-error></div><div class="sc-dialog-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="dialog-cancel">Cancel</button>
          <button type="submit" class="btn btn-primary btn-sm">Save</button></div></form>`, async (f) => {
          await api(`/admin/security/incidents/${encodeURIComponent(inc.id)}`, jsonOpts("PATCH", {
            status: f.status.value, severity: f.severity.value, remediation: f.remediation.value,
            board_notified: f.board.checked || undefined, users_notified: f.users.checked || undefined }));
          return true;
        });
        if (saved) { showToast("Incident updated"); reload("privacy"); }
        return;
      }
      default: return undefined;
    }
  }

  async function onChange(name, el) {
    switch (name) {
      case "ses-user": $("#panel-sessions").dataset.user = el.value; return reload("sessions");
      case "flag": {
        const want = el.checked;
        el.disabled = true;
        try {
          await api(`/admin/ops/flags/${encodeURIComponent(el.dataset.key)}`, jsonOpts("PATCH", { enabled: want }));
          showToast(`${el.dataset.key} ${want ? "enabled" : "disabled"}`);
        } catch (e) { el.checked = !want; throw e; } finally { el.disabled = false; }
        return reload("flags");
      }
      case "live-setting": {
        const want = el.checked;
        el.disabled = true;
        try {
          await api("/settings", jsonOpts("PATCH", { [el.dataset.key]: want }));
          showToast("Setting saved");
        } catch (e) { el.checked = !want; throw e; } finally { el.disabled = false; }
        return reload("flags");
      }
      default: return undefined;
    }
  }

  async function onSubmit(name, form) {
    switch (name) {
      case "logins": {
        Object.assign(state.logins, { user: form.user.value, success: form.success.value, since: form.since.value, offset: 0 });
        return reload("logins");
      }
      case "audit": {
        Object.assign(state.audit, { action: form.action.value, actor_id: form.actor_id.value, target_id: form.target_id.value.trim(),
          since: form.since.value, until: form.until.value, q: form.q.value.trim(), offset: 0 });
        return reload("audit");
      }
      case "retention":
        await api("/settings", jsonOpts("PATCH", { retention_days: Number(form.days.value) }));
        return showToast("Retention period saved");
      case "consent":
        await api("/admin/security/consent-policies", jsonOpts("POST", { version: form.version.value.trim(), title: form.title.value.trim(), body: form.body.value.trim() }));
        showToast("Consent version added (inactive)"); return reload("privacy");
      case "incident":
        await api("/admin/security/incidents", jsonOpts("POST", {
          title: form.title.value.trim(), description: form.description.value.trim(), severity: form.severity.value,
          affected_users: form.affected.value === "" ? null : Number(form.affected.value),
          data_categories: form.cats.value.split(",").map(s => s.trim()).filter(Boolean) }));
        showToast("Incident recorded"); return reload("privacy");
      default: return undefined;
    }
  }

  function bindDelegation() {
    document.addEventListener("click", (e) => {
      const el = e.target.closest("[data-act]");
      if (!el || el.disabled) return;
      if (el.dataset.write && RO) return;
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
      Promise.resolve(onSubmit(form.dataset.form, form))
        .catch(err => showToast(err.message || String(err), true))
        .finally(() => { if (btn && btn.isConnected) btn.disabled = false; });
    });
    const ov = document.getElementById("sidebar-overlay");
    if (ov) ov.addEventListener("click", () => { if (window.closeMobileSidebar) window.closeMobileSidebar(); });
    $("#sc-dialog").addEventListener("click", (e) => { if (e.target.id === "sc-dialog") closeDialog(null); });
  }

  async function init() {
    const user = await TMShell.ready;
    if (!user) return;
    ME = user;
    RO = user.role !== "admin";
    if (typeof setupSidebarControls === "function") setupSidebarControls();
    $("#sc-ro-banner").hidden = !RO;
    try { USERS = await api("/users?include_inactive=true"); } catch (_) { USERS = []; }
    bindDelegation();
    bindTabs();
    let start = (location.hash || "").replace("#", "");
    if (!LOADERS[start]) { try { start = localStorage.getItem("tm_sec_tab") || "overview"; } catch (_) { start = "overview"; } }
    if (!LOADERS[start]) start = "overview";
    activate(start, false);
    window.addEventListener("tm:themechange", () => { /* charts-free page: tokens re-theme via CSS */ });
    window.TM_EXTRA_COMMANDS = Object.keys(LOADERS).map(k => ({ label: `Security Center: ${document.getElementById("tab-" + k).textContent}`, hint: "Open tab", action: () => activate(k, true) }));
  }

  init();
})();
