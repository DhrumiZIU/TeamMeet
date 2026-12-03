/* ==========================================================================
   frontend/js/shell.js — Obsidian shared shell for Copy_app v2 pages
   Renders the complete, role-matched .sidebar and .shell-topbar cleanly via
   data-tm-shell-nav / data-tm-shell-top so sidebar links stay consistent across every page.
   ========================================================================== */
(function () {
  "use strict";
  const ICON = {
    home: '<path d="M3 11l9-8 9 8v10a1 1 0 01-1 1h-5v-7H9v7H4a1 1 0 01-1-1z"/>',
    board: '<rect x="3" y="3" width="7" height="18" rx="1"/><rect x="14" y="3" width="7" height="11" rx="1"/>',
    tasks: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 01-2 2H5a2 2 0 01-2-2V5a2 2 0 012-2h11"/>',
    meet: '<path d="M4 6h16M4 12h10M4 18h14"/><circle cx="19" cy="12" r="2"/>',
    doc: '<path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/>',
    mic: '<path d="M12 1a3 3 0 00-3 3v8a3 3 0 006 0V4a3 3 0 00-3-3z"/><path d="M19 10v2a7 7 0 01-14 0v-2M12 19v4"/>',
    team: '<path d="M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 00-3-3.87"/><path d="M16 3.13a4 4 0 010 7.75"/>',
    chart: '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>',
    chat: '<path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/>',
    user: '<path d="M20 21v-2a4 4 0 00-4-4H8a4 4 0 00-4 4v2"/><circle cx="12" cy="7" r="4"/>',
    gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83-2.83l.06-.06a1.65 1.65 0 00.33-1.82 1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06a1.65 1.65 0 001.82.33H9a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06a1.65 1.65 0 00-.33 1.82V9a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z"/>',
    shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    wave: '<path d="M2 12h3l3-8 4 16 3-8h7"/>',
    health: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
    ops: '<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>',
    stack: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
    hub: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  };
  const svg = (k) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${ICON[k] || ICON.hub}</svg>`;

  const HOME = {
    employee: "/pages/dashboard.html",
    sub_manager: "/pages/manager.html",
    manager: "/pages/manager.html",
    admin: "/pages/admin.html",
    auditor: "/pages/admin.html",
  };
  const HOME_LABEL = {
    employee: "Employee Workspace",
    sub_manager: "Sub-Manager Hub",
    manager: "Manager Sprint Hub",
    admin: "Admin Control Center",
    auditor: "Governance Overview",
  };

  function v2Sections(role) {
    if (["manager", "sub_manager"].includes(role)) {
      return [
        {
          label: "Sprint & Operations",
          items: [
            { id: "overview", href: "/pages/manager.html#overview", label: "Dashboard", icon: "hub" },
            { id: "voice", href: "/pages/manager.html#voice", label: "Meetings & Operations", icon: "mic" },
            { id: "tasks", href: "/pages/manager.html#tasks", label: "Team & Tasks", icon: "tasks", badgeKey: "mgr_open_tasks" },
          ],
        },
        {
          label: "Reports & Intelligence",
          items: [
            { id: "analytics", href: "/pages/manager.html#analytics", label: "Analytics", icon: "chart" },
          ],
        },
        {
          label: "Account",
          items: [
            { id: "settings", href: "/pages/manager.html#settings", label: "Settings", icon: "gear" },
          ],
        },
      ];
    }

    if (["admin", "auditor"].includes(role)) {
      const consoles = [
        { id: "workspace", href: "/pages/workspace.html", label: "Projects & Sprints", icon: "board" },
        { id: "meetings", href: "/pages/meetings.html", label: "Meetings & Review", icon: "meet" },
        { id: "security", href: "/pages/security.html", label: "Security Center", icon: "shield" },
      ];
      if (role === "admin") {
        consoles.push({ id: "voice-lab", href: "/pages/voice-lab.html", label: "Voice Lab & Calibration", icon: "wave" });
      }
      return [
        {
          label: "Governance & Overview",
          items: [
            { id: "health", href: "/pages/admin.html#health", label: "Health & Overview", icon: "health" },
            { id: "users", href: "/pages/admin.html#users", label: "Managers & Users", icon: "team", badgeKey: "adm_user_count" },
            { id: "feedback", href: "/pages/admin.html#feedback", label: "Feedback Dashboard", icon: "chat", badgeKey: "adm_fb_count" },
            { id: "audit", href: "/pages/admin.html#audit", label: "Security & Audit Chain", icon: "shield" },
          ],
        },
        {
          label: "Operations & Policy",
          items: [
            { id: "ops", href: "/pages/admin.html#ops", label: "Backups & Snapshots", icon: "ops" },
            { id: "techstack", href: "/pages/admin.html#techstack", label: "Tech Stack & Engine", icon: "stack" },
            { id: "settings", href: "/pages/admin.html#settings", label: "System Policy & Thresholds", icon: "gear" },
            { id: "profile", href: "/pages/admin.html#profile", label: "My Profile", icon: "user" },
          ],
        },
        { label: "Sprint & Consoles", items: consoles },
      ];
    }

    return [
      {
        label: "Workspace",
        items: [
          { id: "overview", href: "/pages/dashboard.html#overview", label: "Overview & Stand-Up", icon: "hub" },
          { id: "tasks", href: "/pages/dashboard.html#tasks", label: "My Work Tasks", icon: "tasks", badgeKey: "emp_open_tasks" },
          { id: "summaries", href: "/pages/dashboard.html#summaries", label: "Daily Reports & Feedback", icon: "doc" },
          { id: "askai", href: "/pages/dashboard.html#askai", label: "Ask-AI Assistant", icon: "chat" },
        ],
      },
      {
        label: "Meetings",
        items: [
          { id: "meetings", href: "/pages/meetings.html", label: "Meetings & Review", icon: "meet" },
        ],
      },
      {
        label: "Account",
        items: [
          { id: "profile", href: "/pages/dashboard.html#profile", label: "My Profile & Review", icon: "user" },
          { id: "settings", href: "/pages/dashboard.html#settings", label: "Settings & Privacy", icon: "gear" },
        ],
      },
    ];
  }

  function v2Links(role) {
    return v2Sections(role).flatMap(g => g.items);
  }

  // Standalone pages folded into a merged sidebar entry still highlight that entry.
  const PAGE_ALIAS = {
    manager:     { meetings: "voice", summaries: "voice", team: "tasks", profile: "settings", askai: "settings" },
    sub_manager: { meetings: "voice", summaries: "voice", team: "tasks", profile: "settings", askai: "settings" },
  };
  function resolveActive(role, page, groups) {
    const ids = new Set(groups.flatMap(g => g.items.map(i => i.id)));
    if (ids.has(page)) return page;
    return (PAGE_ALIAS[role] || {})[page] || page;
  }

  function initials(name) {
    const p = String(name || "TM").trim().split(/\s+/);
    return ((p[0] || "T")[0] + ((p[1] || p[0] || "M")[p[1] ? 0 : 1] || "")).toUpperCase();
  }

  function linkHtml(l, active, meta) {
    let badgeHtml = "";
    if (l.badgeKey) {
      const bVal = (meta && meta[l.badgeKey] !== undefined) ? meta[l.badgeKey] : 0;
      badgeHtml = `<span class="sb-badge" data-tm-badge="${escapeHtml(l.badgeKey)}">${escapeHtml(String(bVal))}</span>`;
    }
    return `<a class="sb-link${active ? " active" : ""}" href="${l.href}"${active ? ' aria-current="page"' : ""} data-tm-v2-link="${l.id}">
      ${svg(l.icon)}<span class="sb-text">${escapeHtml(l.label)}</span>${badgeHtml}</a>`;
  }

  function renderNav(nav, user, page) {
    const role = user.role;
    const groups = v2Sections(role);
    const activeId = resolveActive(role, page, groups);
    const meta = typeof tmGetNavMeta === "function" ? tmGetNavMeta() : {};
    const profileHref = (HOME[role] || "/") + "#profile";
    const subLabel = meta.sub_label || HOME_LABEL[role] || "Workspace";
    nav.innerHTML = `
      <div class="sb-brand">
        <div id="tm-sidebar-logo">${typeof TASKMEET_LOGO_SVG !== "undefined" ? TASKMEET_LOGO_SVG : ""}</div>
        <div class="sb-text"><p class="sb-brand-title">TaskMeet</p><p class="sb-brand-sub">${escapeHtml(subLabel)}</p></div>
      </div>
      <nav class="sb-nav" aria-label="Primary">
        ${groups.map(g => `<div class="sb-section-label">${escapeHtml(g.label)}</div>${g.items.map(l => linkHtml(l, l.id === activeId, meta)).join("")}`).join("")}
        <div id="tm-page-nav"></div>
      </nav>
      <div class="sb-footer">
        <a class="sb-user-card" href="${profileHref}" style="text-decoration:none;color:inherit">
          <div class="sb-avatar">${escapeHtml(initials(user.full_name))}</div>
          <div class="sb-user-meta"><div class="sb-user-name">${escapeHtml(user.full_name)}</div>
          <div class="sb-user-role">${escapeHtml(meta.role_label || role.replace("_", " ").toUpperCase())}</div></div>
        </a>
        <button type="button" class="btn btn-danger btn-sm btn-block sb-logout-btn" onclick="logout()">
          <span class="sb-text">Logout</span></button>
      </div>`;
  }

  function renderTop(top) {
    const b = document.body;
    top.innerHTML = `
      <div class="shell-title-wrap">
        <button type="button" class="sidebar-toggle-btn" onclick="toggleSidebar()" aria-label="Collapse or expand sidebar">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/></svg>
        </button>
        <div><h1 class="shell-page-title">${escapeHtml(b.dataset.tmTitle || "TaskMeet")}</h1>
        <p class="shell-page-sub">${escapeHtml(b.dataset.tmSub || "")}</p></div>
      </div>
      <div class="nav-actions" data-tm-theme-host>
        <button type="button" class="tm-theme-btn" id="tm-theme-btn" data-tm-theme-toggle="1" onclick="tmToggleTheme()">Light</button>
      </div>`;
  }

  async function boot() {
    const b = document.body;
    const isShellPage = Boolean(document.querySelector("[data-tm-shell-nav]"));
    const roles = (b.dataset.tmRoles || "").split(",").map(s => s.trim()).filter(Boolean);
    if (isShellPage) {
      const top = document.querySelector("[data-tm-shell-top]");
      if (top) renderTop(top);
      const nav = document.querySelector("[data-tm-shell-nav]");
      const cachedRole = localStorage.getItem("vm_role");
      const meta = typeof tmGetNavMeta === "function" ? tmGetNavMeta() : {};
      if (nav && cachedRole) {
        renderNav(nav, { role: cachedRole, full_name: meta.full_name || HOME_LABEL[cachedRole] || "TaskMeet" }, b.dataset.tmPage || "");
        if (typeof setupSidebarControls === "function") setupSidebarControls();
      }
      const user = await requireAuthUser(roles.length ? roles : null);
      if (!user) return null;
      if (nav) renderNav(nav, user, b.dataset.tmPage || "");
      const ov = document.getElementById("sidebar-overlay");
      if (ov) ov.onclick = () => { if (typeof closeMobileSidebar === "function") closeMobileSidebar(); };
      if (typeof setupSidebarControls === "function") setupSidebarControls();
      tmSyncThemeControls(tmGetTheme());
      // Hydrate missing badge counts on v2 shell pages asynchronously without blocking first paint
      _syncShellBadges(user);
      return user;
    }
    return null;
  }

  async function _syncShellBadges(user) {
    if (!user || typeof apiFetch !== "function" || typeof tmSaveNavMeta !== "function") return;
    try {
      const patch = {};
      if (user.role === "employee") {
        const rt = await apiFetch("/tasks/my");
        if (rt.ok) patch.emp_open_tasks = (await rt.json()).filter(t => t.status !== "Completed").length;
      } else if (["manager", "sub_manager"].includes(user.role)) {
        const [rt, ru] = await Promise.all([apiFetch("/tasks/all"), apiFetch("/users")]);
        if (rt.ok) patch.mgr_open_tasks = (await rt.json()).filter(t => t.status !== "Completed").length;
        if (ru.ok) patch.mgr_team_count = (await ru.json()).filter(u => ["employee", "sub_manager"].includes(u.role)).length;
      } else if (["admin", "auditor"].includes(user.role)) {
        const [ru, rs, rm] = await Promise.all([
          apiFetch("/users?include_inactive=true"),
          apiFetch("/tasks/summaries"),
          apiFetch("/analytics/misidentifications"),
        ]);
        if (ru.ok) patch.adm_user_count = (await ru.json()).filter(u => u.is_active !== false).length;
        let fb = 0;
        if (rs.ok) fb += (await rs.json()).filter(s => s.manager_comment || s.manager_rating).length;
        if (rm.ok) fb += ((await rm.json()).items || []).length;
        patch.adm_fb_count = fb;
      }
      tmSaveNavMeta(patch);
      Object.entries(patch).forEach(([k, v]) => {
        const el = document.querySelector(`[data-tm-badge="${k}"]`);
        if (el) el.textContent = String(v);
      });
    } catch (_) {}
  }

  window.TMShell = { ready: null, v2Links, HOME };
  window.TMShell.ready = (document.readyState === "loading")
    ? new Promise(res => document.addEventListener("DOMContentLoaded", () => boot().then(res)))
    : boot();
})();
