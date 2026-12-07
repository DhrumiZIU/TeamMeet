/* ==========================================================================
   frontend/js/profile_settings.js
   Shared Sidebar controls, Profile management, Security (2FA/PIN/Password),
   Audio Device & Language Settings, Privacy (DPDP), and Admin Threshold Policy.
   100% English UI · ZERO BLUE · Offline safe
   ========================================================================== */

function setupSidebarControls() {
  const logoHost = document.getElementById("tm-sidebar-logo");
  if (logoHost && typeof TASKMEET_LOGO_SVG !== "undefined") {
    logoHost.innerHTML = TASKMEET_LOGO_SVG;
  }
  const sb = document.getElementById("app-sidebar");
  const overlay = document.getElementById("sidebar-overlay");
  if (!sb) return;
  const prefs = getUserPrefs();
  if (prefs.compact_sidebar && window.innerWidth > 920) {
    sb.classList.add("compact");
  }
  // No theme button in the top bar — appearance is changed in Settings.
  // Quick Jump command palette removed from the top bar.
  if (window.TM_PROFILE_MENU) tmMountProfileMenu(window.TM_PROFILE_MENU);
  window.toggleMobileSidebar = function () {
    sb.classList.toggle("mobile-open");
    if (overlay) overlay.classList.toggle("open");
  };
  window.closeMobileSidebar = function () {
    sb.classList.remove("mobile-open");
    if (overlay) overlay.classList.remove("open");
  };
  window.toggleCompactSidebar = function () {
    const nextCompact = !sb.classList.contains("compact");
    sb.classList.toggle("compact", nextCompact);
    saveUserPrefs({ compact_sidebar: nextCompact });
  };
  window.toggleSidebar = function () {
    if (window.innerWidth <= 920) window.toggleMobileSidebar();
    else window.toggleCompactSidebar();
  };
  window.tmToggleNotifDrawer = function (btnEl) {
    const drawer = document.getElementById("notif-drawer");
    if (!drawer) return;
    // Reparent to body so topbar backdrop-filter never offsets position:fixed and never shifts layout horizontally
    if (drawer.parentElement !== document.body) {
      document.body.appendChild(drawer);
    }
    const isOpen = drawer.classList.contains("open");
    if (isOpen) {
      drawer.classList.remove("open");
      return;
    }
    drawer.classList.add("open");
    const trigger = btnEl || document.getElementById("notif-btn");
    const rect = trigger.getBoundingClientRect();
    const drawerW = Math.min(345, window.innerWidth - 24);
    const sbRect = sb.getBoundingClientRect();
    const minLeft = (window.innerWidth > 920 && sbRect.right < window.innerWidth - 200) ? Math.max(12, sbRect.right + 12) : 12;
    let leftPos = rect.right - drawerW;
    leftPos = Math.max(minLeft, Math.min(leftPos, window.innerWidth - drawerW - 12));
    const topPos = Math.max(12, Math.min(rect.bottom + 8, window.innerHeight - 160));
    drawer.style.position = "fixed";
    drawer.style.width = drawerW + "px";
    drawer.style.maxHeight = Math.max(180, window.innerHeight - topPos - 16) + "px";
    drawer.style.top = topPos + "px";
    drawer.style.left = leftPos + "px";
    drawer.style.right = "auto";
    if (window.scrollX) window.scrollTo(0, window.scrollY);
  };
  if (!window.__tmDocClickBound) {
    window.__tmDocClickBound = true;
    document.addEventListener("click", (ev) => {
      const wrap = document.querySelector(".notif-wrap");
      const drawer = document.getElementById("notif-drawer");
      if (drawer && drawer.classList.contains("open")) {
        const insideWrap = wrap && wrap.contains(ev.target);
        const insideDrawer = drawer.contains(ev.target);
        if (!insideWrap && !insideDrawer) drawer.classList.remove("open");
      }
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") document.getElementById("notif-drawer")?.classList.remove("open");
    });
    window.addEventListener("resize", () => {
      document.getElementById("notif-drawer")?.classList.remove("open");
    });
  }
}

/* ==========================================================================
   Top-bar Profile Menu
   The only account surface in the shell: avatar in the nav bar opens a menu
   holding My Profile, Settings, Add Member and Logout. Opens on hover (mouse)
   and on tap/click (touch & keyboard), so both input styles work.
   A page opts in by defining window.TM_PROFILE_MENU before setupSidebarControls().
   ========================================================================== */
function tmProfileInitials(name) {
  const parts = String(name || "U").trim().split(/\s+/);
  return ((parts[0]?.[0] || "U") + (parts[1]?.[0] || parts[0]?.[1] || "")).toUpperCase();
}

function tmMountProfileMenu(cfg) {
  const navActs = document.querySelector(".shell-topbar .nav-actions");
  if (!navActs || document.getElementById("tm-profile-wrap")) return;
  cfg = cfg || {};

  const items = [];
  if (cfg.onProfile) items.push({ key: "profile", label: "My Profile", icon: '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.6-6.5 8-6.5s8 2.5 8 6.5"/>', fn: cfg.onProfile });
  if (cfg.onSettings) items.push({ key: "settings", label: "Settings", icon: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 11-2.83 2.83l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 11-2.83-2.83l.06-.06A1.65 1.65 0 004.6 15a1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 112.83-2.83l.06.06A1.65 1.65 0 009 4.6a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 112.83 2.83l-.06.06a1.65 1.65 0 00-.33 1.82V10a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z"/>', fn: cfg.onSettings });
  if (cfg.onAddMember) items.push({ key: "add", label: cfg.addMemberLabel || "Add Member", icon: '<circle cx="9" cy="8" r="4"/><path d="M2 21c0-3.7 3.2-6 7-6"/><line x1="18" y1="11" x2="18" y2="19"/><line x1="14" y1="15" x2="22" y2="15"/>', fn: cfg.onAddMember });

  const wrap = document.createElement("div");
  wrap.className = "tm-profile-wrap";
  wrap.id = "tm-profile-wrap";
  wrap.innerHTML = `
    <button type="button" class="tm-profile-btn" id="tm-profile-btn" aria-haspopup="menu" aria-expanded="false" title="Account">
      <span class="tm-profile-avatar" id="tm-profile-avatar">${tmProfileInitials(cfg.full_name)}</span>
    </button>
    <div class="tm-profile-menu" id="tm-profile-menu" role="menu" aria-labelledby="tm-profile-btn">
      <div class="tm-profile-head">
        <span class="tm-profile-avatar lg" id="tm-profile-avatar-lg">${tmProfileInitials(cfg.full_name)}</span>
        <div style="min-width:0">
          <div class="tm-profile-name" id="tm-profile-name">${escapeHtml(cfg.full_name || "Account")}</div>
          <div class="tm-profile-role" id="tm-profile-role">${escapeHtml(cfg.role_label || "")}</div>
        </div>
      </div>
      <div class="tm-profile-items" id="tm-profile-items"></div>
      <div class="tm-profile-sep"></div>
      <button type="button" class="tm-profile-item danger" role="menuitem" id="tm-profile-logout">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
        <span>Logout</span>
      </button>
    </div>`;
  navActs.appendChild(wrap);

  const menu = wrap.querySelector("#tm-profile-menu");
  const btn = wrap.querySelector("#tm-profile-btn");
  const host = wrap.querySelector("#tm-profile-items");

  items.forEach(it => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "tm-profile-item";
    b.setAttribute("role", "menuitem");
    b.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${it.icon}</svg><span>${escapeHtml(it.label)}</span>`;
    b.onclick = () => { closeMenu(); try { it.fn(); } catch (_) {} };
    host.appendChild(b);
  });

  let hoverTimer = null;
  // "Pinned" means the menu was opened by a click/tap, so drifting the mouse
  // away must not close it. A hover-opened menu is unpinned and closes on exit.
  let pinned = false;
  function openMenu(pin) {
    clearTimeout(hoverTimer);
    if (pin) pinned = true;
    wrap.classList.add("open");
    btn.setAttribute("aria-expanded", "true");
  }
  function closeMenu() {
    clearTimeout(hoverTimer);
    pinned = false;
    wrap.classList.remove("open");
    btn.setAttribute("aria-expanded", "false");
  }
  window.tmCloseProfileMenu = closeMenu;

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (pinned) closeMenu(); else openMenu(true);
  });
  wrap.querySelector("#tm-profile-logout").onclick = () => {
    closeMenu();
    if (typeof logout === "function") logout();
  };

  // Mouse users get hover-to-open; touch users are untouched by this.
  if (window.matchMedia && window.matchMedia("(hover: hover) and (pointer: fine)").matches) {
    wrap.addEventListener("mouseenter", () => openMenu(false));
    wrap.addEventListener("mouseleave", () => {
      clearTimeout(hoverTimer);
      hoverTimer = setTimeout(() => { if (!pinned) closeMenu(); }, 260);
    });
    menu.addEventListener("mouseenter", () => openMenu(false));
  }
  document.addEventListener("click", (ev) => {
    if (wrap.classList.contains("open") && !wrap.contains(ev.target)) closeMenu();
  });
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeMenu(); });
}

/** Refresh the name, role label and initials shown by the top-bar profile menu. */
function tmSetProfileMenuUser(info) {
  const initials = tmProfileInitials(info?.full_name);
  const av = document.getElementById("tm-profile-avatar");
  const avL = document.getElementById("tm-profile-avatar-lg");
  const nm = document.getElementById("tm-profile-name");
  const rl = document.getElementById("tm-profile-role");
  if (av) av.textContent = initials;
  if (avL) avL.textContent = initials;
  if (nm) nm.textContent = info?.full_name || "Account";
  if (rl) rl.textContent = info?.role_label || String(info?.role || "").toUpperCase();
}

function tmOpenGuideModal() {
  let m = document.getElementById("tm-guide-modal");
  if (!m) {
    m = document.createElement("div");
    m.id = "tm-guide-modal";
    m.className = "modal-backdrop";
    m.innerHTML = `
      <div class="modal-card" style="max-width:740px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.5rem">
          <h3 style="margin:0">TaskMeet First-Time Login &amp; Voice Storage Guide</h3>
          <button class="btn btn-ghost btn-sm" onclick="tmDismissGuide(true)">Close</button>
        </div>
        <p style="margin:0 0 0.9rem;font-size:0.86rem;color:var(--ink-muted)">
          Everything runs 100% locally on your device. Here is how new users set up their voice and use TaskMeet every day:
        </p>
        <div class="guide-grid">
          <div class="guide-step">
            <strong>1. Create Employee / Manager Account</strong>
            Admin or Manager opens <b>Team &amp; Voice Drift → + Add Employee / Manager</b>, enters Name, Username, Dept, Role, and initial password.
          </div>
          <div class="guide-step">
            <strong>2. First-Time Sign-In &amp; Voice Storage</strong>
            On first login, the user goes automatically to <b>Voice Enrollment</b>, checks DPDP privacy consent, and records <b>5 short English sentences + 1 liveness phrase</b> (or uploads audio clips). Raw audio is deleted immediately — only encrypted math vectors are saved.
          </div>
          <div class="guide-step">
            <strong>3. Daily 7:00 PM Stand-Up Update</strong>
            Click <b>Record / Start Stand-Up</b> and speak in <b>English, Hindi, or Gujarati</b> (2-min host timer). AI recognizes your voice (or asks your name if unknown), translates to English, and prepares tasks &amp; daily summary.
          </div>
          <div class="guide-step">
            <strong>4. Review, Approve, Send All &amp; Export</strong>
            Employees review/approve reports, accept tasks &amp; attach proof. Sub Managers tick drafts <b>Checked</b>, click <b>Send All</b>, listen to the <b>60s Digest</b>, and download <b>6-Sheet Excel &amp; PDFs</b>.
          </div>
        </div>
        <div style="margin-top:1.1rem;padding-top:0.85rem;border-top:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:0.6rem">
          <span style="font-size:0.79rem;color:var(--ink-muted)">Tip: Re-record voice or add extra mic samples anytime from <b>My Profile</b>.</span>
          <button class="btn btn-primary btn-sm" onclick="tmDismissGuide(true)">Got It, Start Using TaskMeet</button>
        </div>
      </div>
    `;
    document.body.appendChild(m);
  }
  m.classList.add("open");
}

function _tmGuideSeenKey() {
  return `tm_guide_seen_${localStorage.getItem("vm_username") || "default"}`;
}

/* The header "? Guide" button is onboarding only: it is shown until the user
   has been through the guide or a page tour once, then it disappears for good.
   Settings keeps an "Open TaskMeet Guide" button so it can always be revisited. */
function tmGuideSeen() {
  try { return localStorage.getItem(_tmGuideSeenKey()) === "1"; } catch (_) { return false; }
}

function tmMarkGuideSeen() {
  try { localStorage.setItem(_tmGuideSeenKey(), "1"); } catch (_) { /* storage blocked */ }
  tmSyncGuideButton();
}

function tmSyncGuideButton() {
  const seen = tmGuideSeen();
  document.querySelectorAll("[data-tm-guide-btn]").forEach(btn => {
    btn.style.display = seen ? "none" : "";
  });
}

function tmDismissGuide(remember = true) {
  document.getElementById("tm-guide-modal")?.classList.remove("open");
  if (remember) tmMarkGuideSeen();
}

function tmMaybeShowFirstTimeGuide(pageKey) {
  tmSyncGuideButton();
  let fallbackKey = "emp_overview";
  if (location.pathname.includes("admin.html")) fallbackKey = "admin_health";
  else if (location.pathname.includes("manager.html")) fallbackKey = "mgr_overview";
  const key = pageKey || fallbackKey;
  setTimeout(() => tmStartPageTour(key, false), 420);
}

async function refreshNotificationsWidget(onNavigateSection) {
  const countEl = document.getElementById("notif-unread-count");
  const listEl = document.getElementById("notif-list");
  if (!countEl || !listEl) return;
  const r = await apiFetch("/notifications");
  if (!r.ok) return;
  const d = await r.json();
  countEl.textContent = d.unread_count || 0;
  countEl.style.display = d.unread_count > 0 ? "inline-flex" : "none";
  if (!d.items.length) {
    listEl.innerHTML = `<div class="empty-state" style="padding:1rem">No notifications yet.</div>`;
    return;
  }
  listEl.innerHTML = d.items.map(n => `
    <div class="notif-item ${n.is_read ? "" : "unread"}" data-notif-id="${n.id}" onclick="if (!event.target.closest('.tm-notif-del')) tmClickNotif('${n.id}', '${escapeHtml(n.link_section || "")}')">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:0.4rem">
        <strong style="font-size:0.82rem;flex:1;min-width:0">${escapeHtml(n.title)}</strong>
        <div style="display:flex;align-items:center;gap:0.25rem;flex-shrink:0">
          <span style="font-size:0.7rem;color:var(--ink-light)">${escapeHtml((n.created_at || "").slice(11, 16))}</span>
          <button class="tm-notif-del" title="Delete notification" onclick="event.stopPropagation();tmDeleteNotif('${n.id}')"
            style="background:none;border:none;cursor:pointer;padding:2px 3px;color:var(--ink-muted);border-radius:4px;line-height:1;opacity:0.55"
            onmouseover="this.style.opacity='1';this.style.color='var(--red,#e53e3e)'"
            onmouseout="this.style.opacity='0.55';this.style.color='var(--ink-muted)'">
            <svg viewBox="0 0 16 16" fill="currentColor" width="13" height="13" aria-hidden="true"><path d="M5.5 1.5A.5.5 0 0 1 6 1h4a.5.5 0 0 1 .5.5V2h2.5a.5.5 0 0 1 0 1H13v9.5A1.5 1.5 0 0 1 11.5 14h-7A1.5 1.5 0 0 1 3 12.5V3H.5a.5.5 0 0 1 0-1H3v-.5zM4 3v9.5a.5.5 0 0 0 .5.5h7a.5.5 0 0 0 .5-.5V3H4zm2.5 2a.5.5 0 0 1 .5.5v5a.5.5 0 0 1-1 0v-5a.5.5 0 0 1 .5-.5zm3 0a.5.5 0 0 1 .5.5v5a.5.5 0 0 1-1 0v-5a.5.5 0 0 1 .5-.5z"/></svg>
          </button>
        </div>
      </div>
      <div style="font-size:0.78rem;color:var(--ink-muted);margin-top:0.2rem">${escapeHtml(n.message)}</div>
    </div>
  `).join("");
  window.tmClickNotif = async function (id, sec) {
    await apiFetch(`/notifications/${id}/read`, { method: "POST" });
    document.getElementById("notif-drawer")?.classList.remove("open");
    if (sec && onNavigateSection) onNavigateSection(sec);
    await refreshNotificationsWidget(onNavigateSection);
  };
  window.tmDeleteNotif = async function (id) {
    const itemEl = document.querySelector(`[data-notif-id="${id}"]`);
    if (itemEl) {
      itemEl.style.transition = "transform 0.18s ease, opacity 0.18s ease";
      itemEl.style.transform = "translateX(20px)";
      itemEl.style.opacity = "0";
      await new Promise(res => setTimeout(res, 180));
    }
    await apiFetch(`/notifications/${id}`, { method: "DELETE" });
    await refreshNotificationsWidget(onNavigateSection);
  };
  window.tmMarkAllNotificationsRead = async function () {
    await apiFetch("/notifications/read-all", { method: "POST" });
    await refreshNotificationsWidget(onNavigateSection);
  };
}

function _initials(fullName) {
  const parts = String(fullName || "U").trim().split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  return (parts[0] || "U").slice(0, 2).toUpperCase();
}

function _privacyCardHtml(priv = {}, { isEmp = false, fullWidth = false, hideData = false } = {}) {
  const retentionDays = priv.retention_days || 1095;
  // hideData keeps the retention box and the export button in the DOM but off the
  // screen; employees still see them, staff settings do not.
  const dataHidden = hideData ? ' hidden style="display:none"' : "";
  return `
      <section class="card" id="privacy-data-card" style="margin-bottom:0${fullWidth ? ";grid-column:1 / -1" : ""}">
        <div class="card-header">
          <h3 class="card-title">Privacy &amp; Your Data</h3>
          <span class="badge badge-stone">Stored Only On Company Systems</span>
        </div>
        <p style="margin:0 0 0.85rem;font-size:0.86rem;color:var(--ink-muted);line-height:1.55">
          Voice recognition and speech-to-text run on your company's own systems — nothing is sent to outside services.
          Recordings are deleted right after processing; only an encrypted voice profile is kept so the app can recognise you.
        </p>
        <div${dataHidden} style="background:var(--bg);border:1px solid var(--border);border-radius:10px;padding:0.75rem 0.9rem;font-size:0.82rem;margin-bottom:1rem${hideData ? ";display:none" : ""}">
          <div><b>Data kept for:</b> ${retentionDays} days, then deleted automatically</div>
          <div style="margin-top:0.3rem;color:var(--ink-muted)">${isEmp ? "You can enroll your voice profile anytime while pending; once enrolled, changes or removal are managed by an administrator." : "Your enrolled voice profile can only be changed or removed by an administrator."}</div>
        </div>
        <div${dataHidden} style="display:flex;gap:0.55rem;flex-wrap:wrap${hideData ? ";display:none" : ""}">
          <button class="btn btn-primary btn-sm" onclick="vmExportPrivacyJson()">Download My Data</button>
        </div>
      </section>`;
}

function renderProfileView(containerId, user, driftHealth, callbacks = {}) {
  const el = document.getElementById(containerId);
  if (!el || !user) return;
  const dh = driftHealth || {};
  const isEmp = user.role === "employee";
  const roAttr = isEmp ? "disabled readonly" : "";
  const versionsHtml = (dh.versions || []).length
    ? dh.versions.map(v => `<span class="badge badge-stone">v${v.version} (${escapeHtml(v.reason || "enroll")})</span>`).join(" ")
    : `<span class="badge badge-stone">No version history yet</span>`;

  const createdStr = user.created_at ? user.created_at.slice(0, 10) : "—";
  const lastLoginStr = user.last_login_at ? user.last_login_at.slice(0, 16).replace("T", " ") : "Current Session";

  const empHeaderAction = !user.voice_registered
    ? `<div style="display:flex;gap:0.45rem;flex-wrap:wrap;align-items:center">
         <span class="badge badge-stone">View-Only Profile</span>
         <a class="btn btn-primary btn-sm" id="prof-enroll-voice-btn" href="/pages/enroll.html">Enroll / Register Voice →</a>
       </div>`
    : "";

  el.innerHTML = `
    <section class="profile-hero">
      <div style="display:flex;align-items:center;gap:1.1rem;flex-wrap:wrap">
        <div class="profile-avatar-lg">${escapeHtml(_initials(user.full_name))}</div>
        <div>
          <div style="display:flex;gap:0.45rem;flex-wrap:wrap;align-items:center;margin-bottom:0.25rem">
            <h2 style="margin:0;font-size:1.3rem">${escapeHtml(user.full_name)}</h2>
            <span class="badge badge-emerald">${escapeHtml(tmRoleLabelUpper(user.role))}</span>
            ${user.voice_registered
              ? `<span class="badge badge-amber">Voice Enrolled v${dh.current_version || 1}</span>`
              : `<span class="badge badge-crimson">${user.non_voice_method === "deferred" ? "Voice Skipped · Pending" : "Enrollment Pending"}</span>`}
          </div>
          <p style="margin:0;font-size:0.86rem;color:#D1FAE5">
            @${escapeHtml(user.username)} · ${escapeHtml(user.email)} · Department: ${escapeHtml(user.department || "General")}
          </p>
          <p style="margin:0.25rem 0 0;font-size:0.78rem;color:#A7F3D0">
            Member since ${escapeHtml(createdStr)} · Last login: ${escapeHtml(lastLoginStr)}
          </p>
        </div>
      </div>
      ${!isEmp ? `
      <div style="display:flex;gap:0.5rem;flex-wrap:wrap;align-items:center">
        ${!user.voice_registered ? `<a class="btn btn-primary btn-sm" id="prof-enroll-voice-btn" href="/pages/enroll.html">Enroll / Register Voice →</a>` : ""}
        <button class="btn btn-dark btn-sm" onclick="vmProfileAddSample()">+ Add Extra Mic Sample</button>
        <button class="btn btn-amber btn-sm" onclick="vmProfileOpenReRecord()">Re-record Voice</button>
      </div>` : empHeaderAction}
    </section>

    <div class="profile-grid">
      <!-- Row 1 · Left: Personal Information -->
      <section class="card">
        <div class="card-header">
          <h3 class="card-title">Personal Account Details</h3>
          <span class="badge badge-stone">${isEmp ? "Read Only · @" : "Username: @"}${escapeHtml(user.username)}</span>
        </div>
        <div class="profile-meta-grid">
          <div>
            <label class="field-label">Full Name</label>
            <input class="input" id="prof-fullname" value="${escapeHtml(user.full_name)}" ${roAttr}/>
          </div>
          <div>
            <label class="field-label">Work Email</label>
            <input class="input" id="prof-email" type="email" value="${escapeHtml(user.email)}" ${roAttr}/>
          </div>
          <div>
            <label class="field-label">Department / Team</label>
            <input class="input" id="prof-dept" value="${escapeHtml(user.department || "")}" placeholder="e.g. Engineering, Operations" ${roAttr}/>
          </div>
          <div>
            <label class="field-label">Microsoft Teams ID / Email</label>
            <input class="input" id="prof-teams-id" type="email" value="${escapeHtml(user.teams_id || "")}" placeholder="e.g. rahul@company.com" ${roAttr}/>
          </div>
        </div>
        <div style="display:${isEmp ? "none" : "flex"};gap:1rem;flex-wrap:wrap;font-size:0.84rem;font-weight:600">
          <label style="display:flex;align-items:center;gap:0.4rem">
            <input type="checkbox" id="prof-on-leave" ${user.on_leave?"checked":""} ${isEmp ? "disabled" : ""} style="accent-color:var(--seagreen)"/>
            Mark Me On Leave (skipped in the 7 PM stand-up)
          </label>
          <label style="display:flex;align-items:center;gap:0.4rem">
            <input type="checkbox" id="prof-streak-opt" ${user.streak_opt_in!==false?"checked":""} ${isEmp ? "disabled" : ""} style="accent-color:var(--seagreen)"/>
            Show Stand-Up Streak (${user.streak_count || 0}d)
          </label>
        </div>
        <div class="profile-card-foot">
          ${!isEmp ? `<button class="btn btn-primary" onclick="vmSaveProfile()">Save Profile Details</button>` : ""}
        </div>
      </section>

      <!-- Row 1 · Right: Change Password -->
      <section class="card">
        <div class="card-header">
          <h3 class="card-title">Change Password</h3>
        </div>
        <div class="profile-meta-grid">
          <div style="grid-column:1 / -1">
            <label class="field-label">Current Password</label>
            <div class="tm-pw-wrap">
              <input class="input" type="password" id="prof-cur-pw" placeholder="Enter current password"/>
              <button type="button" class="tm-eye-btn" onclick="tmTogglePwEye(this)" title="Show Password" aria-label="Show or hide current password" aria-pressed="false">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              </button>
            </div>
          </div>
          <div>
            <label class="field-label">New Password</label>
            <div class="tm-pw-wrap">
              <input class="input" type="password" id="prof-new-pw" placeholder="Strong new password"/>
              <button type="button" class="tm-eye-btn" onclick="tmTogglePwEye(this)" title="Show Password" aria-label="Show or hide new password" aria-pressed="false">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              </button>
            </div>
          </div>
          <div>
            <label class="field-label">Confirm New Password</label>
            <div class="tm-pw-wrap">
              <input class="input" type="password" id="prof-confirm-pw" placeholder="Re-enter new password"/>
              <button type="button" class="tm-eye-btn" onclick="tmTogglePwEye(this)" title="Show Password" aria-label="Show or hide confirm password" aria-pressed="false">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              </button>
            </div>
          </div>
        </div>
        <div class="profile-card-foot">
          <button class="btn btn-dark" onclick="vmChangePassword()">Update Password</button>
        </div>
      </section>

      <!-- Row 2 · Left: Voice Profile -->
      <section class="card"${isEmp ? ' hidden style="display:none"' : ""}>
        <div class="card-header">
          <h3 class="card-title">Voice Profile</h3>
          <span class="badge ${user.voice_frozen ? "badge-terra" : "badge-emerald"}">
            ${user.voice_frozen ? "Updates Paused" : "Auto-Updating"}
          </span>
        </div>
        <div class="setting-row">
          <div>
            <b>Voice Enrollment Status</b>
            <div style="font-size:0.8rem;color:var(--ink-muted)">Samples recorded: ${user.enrollment_step}/6 · Version ${dh.current_version || 1}</div>
          </div>
          <span class="badge ${user.voice_registered ? "badge-emerald" : "badge-amber"}">
            ${user.voice_registered ? "Verified Active" : (user.non_voice_method === "deferred" ? "Skipped · Pending" : "Incomplete")}
          </span>
        </div>
        <div class="setting-row">
          <div>
            <b>Recognition Health</b>
            <div style="font-size:0.8rem;color:var(--ink-muted)">Recent unrecognized attempts: ${Math.round((dh.recent_reject_ratio || 0) * 100)}%</div>
          </div>
          <span class="badge ${dh.needs_re_enrollment ? "badge-crimson" : "badge-emerald"}">
            ${dh.needs_re_enrollment ? "Re-recording Advised" : "Healthy"}
          </span>
        </div>
        <div style="margin-top:0.75rem">
          <div style="font-size:0.75rem;font-weight:700;text-transform:uppercase;color:var(--ink-muted);margin-bottom:0.35rem">
            Voice Profile Versions
          </div>
          <div style="display:flex;gap:0.35rem;flex-wrap:wrap">${versionsHtml}</div>
        </div>
        ${!isEmp ? `<div class="profile-card-foot">
          <label class="field-label">Add Extra Voice Sample (6–12s audio file)</label>
          <div style="display:flex;gap:0.5rem;flex-wrap:wrap">
            <input class="input" type="file" id="prof-extra-sample" accept="audio/*" style="flex:1;min-width:190px;padding:0.42rem"/>
            <button class="btn btn-primary btn-sm" onclick="vmProfileAddSample()">Upload Sample</button>
          </div>
        </div>` : (!user.voice_registered ? `<div class="profile-card-foot">
          <a class="btn btn-primary btn-sm btn-block" id="voice-card-enroll-btn" href="/pages/enroll.html">Enroll / Register Your Voice →</a>
        </div>` : "")}
      </section>

      <!-- Row 2 · Right: Weekly Self-Review -->
      <section class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">Weekly Self-Review &amp; 1:1 Notes</h3>
          </div>
        </div>
        <textarea class="input profile-fill" id="prof-weekly-review" rows="5" placeholder="Wins this week, skills learned, or areas where you need support…">${escapeHtml(user.weekly_self_review || "")}</textarea>
        <div class="profile-card-foot" style="display:flex;justify-content:flex-end">
          <button class="btn btn-orange btn-sm" onclick="vmSaveWeeklyReview()">Save Weekly Self-Review</button>
        </div>
      </section>
    </div>
  `;

  window.vmSaveProfile = async function () {
    const r = await apiFetch("/auth/me", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        full_name: document.getElementById("prof-fullname").value.trim(),
        email: document.getElementById("prof-email").value.trim(),
        department: document.getElementById("prof-dept").value.trim(),
        teams_id: (document.getElementById("prof-teams-id")?.value || "").trim(),
        on_leave: document.getElementById("prof-on-leave").checked,
        streak_opt_in: document.getElementById("prof-streak-opt").checked,
      }),
    });
    const d = await r.json();
    if (!r.ok) return showToast(d.detail || "Could not update profile", true);
    showToast("Profile updated successfully");
    if (callbacks.onUserUpdated) await callbacks.onUserUpdated(d);
  };

  window.vmSaveWeeklyReview = async function () {
    const r = await apiFetch("/auth/me", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        weekly_self_review: document.getElementById("prof-weekly-review").value.trim(),
      }),
    });
    if (!r.ok) return showToast("Could not save weekly self-review", true);
    showToast("Weekly self-review saved");
    if (callbacks.onUserUpdated) await callbacks.onUserUpdated();
  };

  window.vmChangePassword = async function () {
    const cur = document.getElementById("prof-cur-pw").value;
    const nw  = document.getElementById("prof-new-pw").value;
    const cf  = document.getElementById("prof-confirm-pw").value;
    if (!cur || !nw) return showToast("Fill in current and new passwords", true);
    if (nw !== cf) return showToast("New passwords do not match", true);
    const r = await apiFetch("/auth/change-password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ current_password: cur, new_password: nw }),
    });
    const d = await r.json();
    if (!r.ok) return showToast(Array.isArray(d.detail) ? d.detail.join(" ") : (d.detail || "Failed"), true);
    document.getElementById("prof-cur-pw").value = "";
    document.getElementById("prof-new-pw").value = "";
    document.getElementById("prof-confirm-pw").value = "";
    showToast("Password changed cleanly");
  };

  window.vmProfileAddSample = async function () {
    const inp = document.getElementById("prof-extra-sample");
    const f = inp && inp.files[0];
    if (!f) {
      if (callbacks.onOpenAddSample) return callbacks.onOpenAddSample();
      return showToast("Choose an audio clip first", true);
    }
    const form = new FormData();
    form.append("file", f, f.name);
    const r = await apiFetch("/me/add-samples", { method: "POST", body: form });
    const d = await r.json();
    if (!r.ok) return showToast(d.detail || "Sample rejected by quality gate", true);
    inp.value = "";
    showToast(`Extra mic sample accepted (Quality ${d.quality_score}/100)`);
    if (callbacks.onUserUpdated) await callbacks.onUserUpdated();
  };

  window.vmProfileOpenReRecord = function () {
    if (callbacks.onOpenReRecord) return callbacks.onOpenReRecord();
    openModal("rerecord-modal");
  };
}

async function renderSettingsView(containerId, user, sysSettings, callbacks = {}) {
  const el = document.getElementById(containerId);
  if (!el || !user) return;
  const prefs = getUserPrefs();
  const s = sysSettings || {};
  const m = s.matching || {};
  const anti = s.antispoof || {};
  const liv = s.liveness || {};
  const dr = s.drift || {};
  const priv = s.privacy || {};
  const asr = s.asr || {};
  const emb = s.embedding || {};
  const canEdit = Boolean(s.can_edit);
  const canManageStaff = user && ["admin", "manager"].includes(user.role);
  let staffList = Array.isArray(callbacks.team) ? callbacks.team : [];
  if (canManageStaff && !Array.isArray(callbacks.team)) {
    try {
      const rU = await apiFetch("/users");
      if (rU.ok) staffList = await rU.json();
    } catch (_) {}
  }

  if (user.role === "employee") {
    el.innerHTML = `
      <section class="card">
        <div class="card-header"><h3 class="card-title">Help &amp; Guide</h3></div>
        <button class="btn btn-primary btn-sm" onclick="tmOpenGuideModal()">Open TaskMeet Guide</button>
      </section>
      ${_privacyCardHtml(priv, { isEmp: true, fullWidth: false })}`;
    return;
  }
  // Employees returned above. Manager/Sub-Manager hide personal audio prefs
  // and the admin live-voice toggles; admin keeps both.
  const isMgrSettings = ["manager", "sub_manager"].includes(user.role);
  el.innerHTML = `
    <section class="card">
      <div class="card-header"><h3 class="card-title">Help &amp; Guide</h3></div>
      <button class="btn btn-primary btn-sm" onclick="tmOpenGuideModal()">Open TaskMeet Guide</button>
    </section>
    <div class="${isMgrSettings ? "" : "grid-2"}" style="margin-bottom:1.25rem">
      <!-- Personal Audio & Workspace Preferences -->
      <section class="card" style="margin-bottom:0;${isMgrSettings ? "display:none" : ""}">
        <div class="card-header">
          <h3 class="card-title">Personal Workspace &amp; Audio Preferences</h3>
          <span class="badge badge-emerald">Saved Per User</span>
        </div>

        <div class="setting-row">
          <div style="flex:1;min-width:210px">
            <b>Preferred Microphone Device</b>
            <div style="font-size:0.79rem;color:var(--ink-muted)">Choose which local audio input is used for live recordings.</div>
          </div>
          <div style="display:flex;gap:0.4rem;align-items:center">
            <select class="input" id="set-mic-select" style="max-width:220px"></select>
            <button class="btn btn-ghost btn-sm" onclick="vmRefreshMics()">Scan</button>
          </div>
        </div>

        <div class="setting-row">
          <div>
            <b>Default Voice Recognition Language</b>
            <div style="font-size:0.79rem;color:var(--ink-muted)">Spoken English, Hindi, or Gujarati auto-translates to crisp English output.</div>
          </div>
          <select class="input" id="set-default-lang" style="width:auto;min-width:190px" onchange="vmUpdatePrefs()">
            <option value="auto" ${prefs.default_language==="auto"?"selected":""}>Auto Detect (EN / HI / GU)</option>
            <option value="en" ${prefs.default_language==="en"?"selected":""}>English Only</option>
            <option value="hi" ${prefs.default_language==="hi"?"selected":""}>Hindi → English</option>
            <option value="gu" ${prefs.default_language==="gu"?"selected":""}>Gujarati → English</option>
          </select>
        </div>

        <div class="setting-row" id="set-row-theme">
          <div>
            <b>UI Color Theme Mode</b>
            <div style="font-size:0.79rem;color:var(--ink-muted)">Follows your device setting by default. Pick Dark or Light to override it.</div>
          </div>
          <select class="input" id="set-theme-mode" style="width:auto;min-width:210px" onchange="if(typeof tmApplyTheme==='function'){tmApplyTheme(this.value,true);}">
            ${["system", "dark", "light"].map(v => {
              const label = v === "system" ? "Use Device Setting" : (v === "dark" ? "Dark" : "Light");
              const cur = (typeof tmGetThemeChoice === "function") ? tmGetThemeChoice() : "system";
              return `<option value="${v}" ${cur === v ? "selected" : ""}>${label}</option>`;
            }).join("")}
          </select>
        </div>

        <div class="setting-row" id="set-row-tts" hidden style="display:none">
          <div>
            <b>Spoken Voice Alerts</b>
            <div style="font-size:0.79rem;color:var(--ink-muted)">Speak aloud "Sorry for disturbing…" prompts if an unknown speaker talks.</div>
          </div>
          <label style="display:flex;align-items:center;gap:0.45rem;cursor:pointer;font-weight:700;font-size:0.85rem">
            <input type="checkbox" id="set-tts-toggle" ${prefs.tts_enabled!==false?"checked":""} onchange="vmUpdatePrefs()" style="width:18px;height:18px;accent-color:var(--seagreen)"/>
            Enabled
          </label>
        </div>

        <div class="setting-row" id="set-row-compact" hidden style="display:none">
          <div>
            <b>Compact Sidebar Rail (Desktop)</b>
            <div style="font-size:0.79rem;color:var(--ink-muted)">Collapse sidebar labels to icons for maximum workspace room.</div>
          </div>
          <label style="display:flex;align-items:center;gap:0.45rem;cursor:pointer;font-weight:700;font-size:0.85rem">
            <input type="checkbox" id="set-compact-toggle" ${prefs.compact_sidebar?"checked":""} onchange="vmUpdateCompactPref()" style="width:18px;height:18px;accent-color:var(--seagreen)"/>
            Compact
          </label>
        </div>
      </section>

      <!-- Privacy Controls -->
      ${_privacyCardHtml(priv, { isEmp: false, fullWidth: isMgrSettings, hideData: true })}
    </div>

    <!-- System Matching & Security Policy (Admin only).
         Hidden from the UI on purpose: the feature stays wired up (the inputs below
         are still read by vmSaveSystemSettings), it is just not shown on screen. -->
    ${canEdit ? `<section class="card" id="settings-biometric-policy" hidden style="display:none">
      <div class="card-header">
        <div>
          <h3 class="card-title">Biometric Verification, Anti-Spoof &amp; System Policy</h3>
          <p style="margin:0.2rem 0 0;font-size:0.82rem;color:var(--ink-muted)">
            Honest Accuracy Notice: 100% accuracy is impossible and no anti-spoof check is infallible. Calibration measures FAR, FRR, EER &amp; minDCF via <code>scripts/calibrate.py</code>.
          </p>
        </div>
        <span class="badge ${canEdit ? "badge-emerald" : "badge-stone"}">
          ${canEdit ? "Admin Editable" : "Read-Only Governance View"}
        </span>
      </div>

      <div class="grid-2">
        <div>
          <label class="field-label">Accept Similarity Threshold (0.25 – 0.95)</label>
          <input class="input" type="number" step="0.01" id="sys-sim-th" value="${m.similarity_threshold ?? 0.48}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div>
          <label class="field-label">Step-Up Margin Threshold (0.15 – 0.90)</label>
          <input class="input" type="number" step="0.01" id="sys-step-th" value="${m.step_up_threshold ?? 0.40}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div>
          <label class="field-label">Min Margin vs 2nd-Best Speaker</label>
          <input class="input" type="number" step="0.01" id="sys-margin" value="${m.min_margin_vs_second_best ?? 0.05}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div>
          <label class="field-label">High Spoof Risk Cutoff (0.35 – 0.98)</label>
          <input class="input" type="number" step="0.01" id="sys-spoof-th" value="${anti.high_risk_threshold ?? 0.72}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div>
          <label class="field-label">Liveness Challenge Expiry (Seconds)</label>
          <input class="input" type="number" step="1" id="sys-chal-sec" value="${liv.challenge_expire_seconds ?? 30}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div>
          <label class="field-label">Voice Drift EMA Alpha (0.01 – 0.25)</label>
          <input class="input" type="number" step="0.01" id="sys-ema-alpha" value="${dr.ema_alpha ?? 0.05}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div>
          <label class="field-label">DPDP Data Retention (Days)</label>
          <input class="input" type="number" step="1" id="sys-ret-days" value="${priv.retention_days ?? 1095}" ${canEdit ? "" : "disabled"}/>
        </div>
        <div style="display:flex;align-items:flex-end;gap:1rem;padding-bottom:0.35rem;flex-wrap:wrap">
          <label style="display:flex;align-items:center;gap:0.4rem;font-size:0.84rem;font-weight:700">
            <input type="checkbox" id="sys-asnorm" ${m.asnorm_enabled?"checked":""} ${canEdit ? "" : "disabled"} style="accent-color:var(--coral)"/>
            AS-Norm
          </label>
          <label style="display:flex;align-items:center;gap:0.4rem;font-size:0.84rem;font-weight:700">
            <input type="checkbox" id="sys-drift" ${dr.adaptation_enabled?"checked":""} ${canEdit ? "" : "disabled"} style="accent-color:var(--coral)"/>
            Adaptive Drift
          </label>
          <label style="display:flex;align-items:center;gap:0.4rem;font-size:0.84rem;font-weight:700">
            <input type="checkbox" id="sys-translate" ${asr.translate_non_english_to_english!==false?"checked":""} ${canEdit ? "" : "disabled"} style="accent-color:var(--coral)"/>
            Translate HI/GU → EN
          </label>
        </div>
      </div>

      ${canEdit ? `
        <div style="margin-top:1.1rem;display:flex;justify-content:flex-end;gap:0.6rem">
          <button class="btn btn-primary" onclick="vmSaveSystemSettings()">Save Biometric &amp; System Policy</button>
        </div>
      ` : ""}
    </section>` : ""}

    <!-- Admin-Controlled Live Meeting Voice Features (Applies when Manager starts a meeting) -->
    <section class="card" id="settings-live-voice-controls" style="margin-top:1.25rem;border-top:4px solid var(--coral);${isMgrSettings ? 'display:none' : ''}">
      <div class="card-header">
        <div>
          <h3 class="card-title">Live Meeting Voice Automation (Admin Toggle → Applies to Manager)</h3>
          <p style="margin:0.15rem 0 0;font-size:0.82rem;color:var(--ink-muted)">
            Admin controls when these voice features activate on the Manager's 7 PM Live Stream Meeting dashboard.
          </p>
        </div>
        <span class="badge ${canEdit ? "badge-emerald" : "badge-stone"}">
          ${canEdit ? "Admin Toggle Control" : "Managed by Admin"}
        </span>
      </div>

      <div class="setting-row">
        <div style="flex:1;min-width:240px">
          <b>Don't Disturb Interruption Voice Alert (Soft Female Voice — Flo)</b>
          <div style="font-size:0.79rem;color:var(--ink-muted)">
            When ON, plays a calm, soft <b>Flo</b> female voice reminder if an unrecognized voice or side noise interrupts the live meeting.
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:0.6rem;flex-wrap:wrap">
          <button type="button" class="btn btn-ghost btn-sm" onclick="playSoftFemaleAlert('interrupt')">Test Flo Voice</button>
          <label style="display:flex;align-items:center;gap:0.45rem;cursor:${canEdit ? "pointer" : "default"};font-weight:700;font-size:0.85rem">
            <input type="checkbox" id="sys-interrupt-alert" ${(s.live && s.live.interrupt_alert_enabled) ? "checked" : ""} ${canEdit ? "" : "disabled"} onchange="vmSaveLiveAutomationToggles()" style="width:18px;height:18px;accent-color:var(--coral)"/>
            ${(s.live && s.live.interrupt_alert_enabled) ? "ON" : "OFF"}
          </label>
        </div>
      </div>

      <div class="setting-row">
        <div style="flex:1;min-width:240px">
          <b>"OK TaskMeet" Hands-Free Voice Start Meeting</b>
          <div style="font-size:0.79rem;color:var(--ink-muted)">
            When ON, Managers can say <b>"OK TaskMeet"</b> while on the Manager dashboard to automatically start the Live Stream Meeting.
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:0.6rem;flex-wrap:wrap">
          <button type="button" class="btn btn-ghost btn-sm" onclick="playSoftFemaleAlert('wake_ack')">Test Wake Reply</button>
          <label style="display:flex;align-items:center;gap:0.45rem;cursor:${canEdit ? "pointer" : "default"};font-weight:700;font-size:0.85rem">
            <input type="checkbox" id="sys-ok-wake" ${(s.live && s.live.ok_taskmeet_wake_enabled) ? "checked" : ""} ${canEdit ? "" : "disabled"} onchange="vmSaveLiveAutomationToggles()" style="width:18px;height:18px;accent-color:var(--coral)"/>
            ${(s.live && s.live.ok_taskmeet_wake_enabled) ? "ON" : "OFF"}
          </label>
        </div>
      </div>
    </section>

    ${["admin", "manager", "sub_manager"].includes(user.role) ? `
      <section class="card" style="margin-top:1.25rem;border-top:4px solid var(--coral)">
        <div class="card-header">
          <div>
            <h3 class="card-title">Team Channel Notifications (Microsoft Teams)</h3>
            <p style="margin:0.15rem 0 0;font-size:0.82rem;color:var(--ink-muted)">
              Post daily stand-up summaries and task updates to your team's Microsoft Teams channel.
            </p>
          </div>
          <span class="badge ${(s.integrations && s.integrations.teams_configured) ? "badge-emerald" : "badge-stone"}">
            ${(s.integrations && s.integrations.teams_configured) ? "Channel Connected" : "Not Connected"}
          </span>
        </div>
        <div style="background:var(--bg-subtle);border:1px solid var(--border);border-radius:10px;padding:0.75rem 0.9rem;margin-bottom:0.85rem;font-size:0.81rem;color:var(--ink-muted)">
          <b>How to get your channel link:</b> In Microsoft Teams, open your channel → click <b>⋯ (More options)</b> → <b>Workflows</b> → choose the <b>post to a channel</b> workflow → copy the link it gives you &amp; paste it below.
        </div>
        <div style="display:flex;gap:0.6rem;flex-wrap:wrap;align-items:center;margin-bottom:0.75rem">
          <input class="input" id="set-teams-webhook" type="url" placeholder="Paste your Teams channel link" style="flex:1;min-width:260px"/>
          <label style="display:flex;align-items:center;gap:0.4rem;font-size:0.83rem;font-weight:700">
            <input type="checkbox" id="set-teams-auto" ${(s.integrations && s.integrations.teams_auto_broadcast) ? "checked" : ""} style="accent-color:var(--coral)"/>
            Post automatically when tasks are sent
          </label>
        </div>
        <div style="display:flex;gap:0.55rem;flex-wrap:wrap">
          ${["admin", "manager"].includes(user.role) ? `<button class="btn btn-primary btn-sm" onclick="vmSaveTeamsWebhook()">Save Channel Link</button>` : ""}
          <button class="btn btn-dark btn-sm" onclick="vmTestTeamsWebhook()">Send Test Message</button>
        </div>
      </section>
    ` : ""}

    ${canManageStaff ? `
      <section class="card" id="settings-team-mgmt" style="margin-top:1.25rem;border-top:4px solid #E11D48">
        <div class="card-header">
          <div>
            <h3 class="card-title">Team Member Lifecycle (Add Member / Remove Left Office)</h3>
          </div>
          <span class="badge badge-crimson">Manager &amp; Admin Control</span>
        </div>

        <div class="grid-2" style="gap:1.15rem;align-items:start">
          <!-- Add Member directly under Settings -->
          <div style="background:var(--bg);border:1px solid var(--border);border-radius:12px;padding:1rem">
            <h4 style="margin:0 0 0.7rem;font-size:0.9rem">${user.role === "manager" ? "Add New Employee" : "Add Sub Manager / Employee"}</h4>
            <div class="grid-2" style="gap:0.55rem;margin-bottom:0.55rem">
              <div>
                <label class="field-label">Full Name</label>
                <input class="input" id="set-add-name" placeholder="e.g. Rahul Sharma"/>
              </div>
              <div>
                <label class="field-label">Username</label>
                <input class="input" id="set-add-user" placeholder="e.g. rahul"/>
              </div>
              <div>
                <label class="field-label">Email</label>
                <input class="input" id="set-add-email" type="email" placeholder="rahul@company.com"/>
              </div>
              <div>
                <label class="field-label">Microsoft Teams ID (Optional)</label>
                <input class="input" id="set-add-teams" type="email" placeholder="rahul@teams.company.com"/>
              </div>
              <div>
                <label class="field-label">Department</label>
                <input class="input" id="set-add-dept" value="Engineering"/>
              </div>
              <div>
                <label class="field-label">Role</label>
                <select class="input" id="set-add-role">
                  ${user.role === "admin"
                    ? `<option value="manager">Sub Manager</option><option value="employee">Employee</option>`
                    : `<option value="employee">Employee</option>`}
                </select>
              </div>
            </div>
            <label class="field-label">Initial Password</label>
            <div class="tm-pw-wrap" style="margin-bottom:0.75rem">
              <input class="input" id="set-add-pw" type="password" value="User@1234!" autocomplete="new-password"/>
              <button type="button" class="tm-eye-btn" onclick="tmTogglePwEye(this)" title="Show Password" aria-label="Show or hide initial password" aria-pressed="false">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              </button>
            </div>
            <button class="btn btn-primary btn-sm" id="btn-set-add-member" onclick="vmSettingsAddMember()">
              ${user.role === "manager" ? "+ Add Employee" : "+ Add Team Member"}
            </button>
          </div>

          <!-- Remove Employee (Left Office) under Settings -->
          <div style="background:var(--bg);border:1px solid var(--border);border-radius:12px;padding:1rem">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;margin-bottom:0.65rem;flex-wrap:wrap">
              <h4 style="margin:0;font-size:0.9rem">Remove Employee (Left Office)</h4>
              <input class="input" id="set-rem-search" oninput="vmRenderRemovableList()" placeholder="Search member…" style="width:auto;min-width:160px;padding:0.28rem 0.55rem;font-size:0.8rem"/>
            </div>
            <div id="set-rem-list" style="max-height:285px;overflow-y:auto"></div>
          </div>
        </div>
      </section>
    ` : ""}
  `;

  window.vmRenderRemovableList = function () {
    const listBox = document.getElementById("set-rem-list");
    if (!listBox) return;
    const q = (document.getElementById("set-rem-search")?.value || "").trim().toLowerCase();
    const removable = (staffList || []).filter(u => {
      if (!u || u.is_active === false || u.id === user.id) return false;
      if (u.role === "admin") return false;
      if (user.role === "manager" && !["employee", "sub_manager"].includes(u.role)) return false;
      if (!q) return true;
      return (u.full_name || "").toLowerCase().includes(q) ||
             (u.username || "").toLowerCase().includes(q) ||
             (u.department || "").toLowerCase().includes(q);
    });
    listBox.innerHTML = removable.length ? removable.map(u => `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:0.55rem;padding:0.55rem 0;border-bottom:1px solid var(--border);flex-wrap:wrap">
        <div>
          <strong style="font-size:0.86rem">${escapeHtml(u.full_name)}</strong>
          <span style="font-size:0.76rem;color:var(--ink-muted)">@${escapeHtml(u.username)}</span>
          <div style="display:flex;gap:0.35rem;flex-wrap:wrap;margin-top:0.2rem">
            <span class="badge badge-stone">${escapeHtml(tmRoleLabelUpper(u.role))}</span>
            <span class="badge badge-stone">${escapeHtml(u.department || "General")}</span>
            <span class="badge ${u.voice_registered ? "badge-emerald" : "badge-amber"}">${u.voice_registered ? "Voice Enrolled" : (u.non_voice_method === "deferred" ? "Voice Skipped" : "Pending Voice")}</span>
          </div>
        </div>
        <div style="display:flex;gap:0.4rem;flex-wrap:wrap">
          <button class="btn btn-primary btn-sm" onclick="vmOpenEditMember('${u.id}')">Edit</button>
          <button class="btn btn-danger btn-sm" onclick="vmSettingsRemoveMember('${u.id}', '${escapeHtml(u.full_name).replace(/'/g, "&#39;")}')">
            Remove (Left Office)
          </button>
        </div>
      </div>
    `).join("") : `<div style="font-size:0.82rem;color:var(--ink-light);padding:0.8rem 0">No removable active members found.</div>`;
  };
  window.vmOpenEditMember = function (uid) {
    if (typeof window.openEditUserModal === "function") {
      window.openEditUserModal(uid);
      return;
    }
    showToast("Open Managers & Users or Team Directory to edit member details", true);
  };
  if (canManageStaff) window.vmRenderRemovableList();

  window.vmSettingsAddMember = async function () {
    const fullName = (document.getElementById("set-add-name")?.value || "").trim();
    const uname = (document.getElementById("set-add-user")?.value || "").trim().toLowerCase();
    const email = (document.getElementById("set-add-email")?.value || "").trim().toLowerCase();
    const teamsId = (document.getElementById("set-add-teams")?.value || "").trim() || null;
    const dept = (document.getElementById("set-add-dept")?.value || "").trim() || "Engineering";
    const roleVal = document.getElementById("set-add-role")?.value || "employee";
    const pw = document.getElementById("set-add-pw")?.value || "";
    if (!fullName || uname.length < 3 || !email.includes("@") || !pw) {
      return showToast("Fill Name, Username (3+ chars), valid Email & Password", true);
    }

    const btn = document.getElementById("btn-set-add-member");
    if (btn) btn.disabled = true;
    try {
      const r = await apiFetch("/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          full_name: fullName,
          username: uname,
          email,
          teams_id: teamsId,
          department: dept,
          role: roleVal,
          password: pw,
        }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) {
        const msg = typeof tmFormatApiError === "function"
          ? tmFormatApiError(d.detail, "Could not create member")
          : (d.detail || "Could not create member");
        return showToast(msg, true);
      }
      showToast(`Added @${d.username} (${roleVal})! Ask them to log in to enroll voice.`);
      ["set-add-name", "set-add-user", "set-add-email", "set-add-teams"].forEach(id => {
        const f = document.getElementById(id); if (f) f.value = "";
      });
      try { const rU = await apiFetch("/users"); if (rU.ok) { staffList = await rU.json(); window.vmRenderRemovableList(); } } catch (_) {}
      if (callbacks.onUserUpdated) await callbacks.onUserUpdated();
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  window.vmSettingsRemoveMember = async function (uid, name) {
    if (!confirm(`Remove '${name}' (Left Office)?\nTheir login will be removed, voiceprint erased, and open tasks unassigned.`)) return;
    const r = await apiFetch(`/users/${uid}?reason=left_office`, { method: "DELETE" });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      const msg = typeof tmFormatApiError === "function"
        ? tmFormatApiError(d.detail, "Could not remove member")
        : (d.detail || "Could not remove member");
      return showToast(msg, true);
    }
    showToast(d.detail || `Removed ${name}`);
    staffList = staffList.filter(u => u.id !== uid);
    window.vmRenderRemovableList();
    if (callbacks.onUserUpdated) await callbacks.onUserUpdated();
  };

  window.vmSaveTeamsWebhook = async function () {
    const webhook_url = (document.getElementById("set-teams-webhook")?.value || "").trim();
    const auto_broadcast = Boolean(document.getElementById("set-teams-auto")?.checked);
    const r = await apiFetch("/integrations/teams/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ webhook_url, auto_broadcast }),
    });
    const d = await r.json();
    if (!r.ok) return showToast(d.detail || "Could not save the Teams channel link", true);
    showToast(d.configured ? "Teams channel connected" : "Teams channel disconnected");
    if (callbacks.onSettingsUpdated) await callbacks.onSettingsUpdated();
  };

  window.vmTestTeamsWebhook = async function () {
    const r = await apiFetch("/integrations/teams/test", { method: "POST" });
    const d = await r.json();
    if (!r.ok) return showToast(d.detail || "Teams test failed", true);
    showToast(d.detail || "Test message sent to Microsoft Teams!");
  };

  window.vmRefreshMics = async function () {
    const sel = document.getElementById("set-mic-select");
    if (!sel) return;
    try {
      const devs = await navigator.mediaDevices.enumerateDevices();
      const mics = devs.filter(d => d.kind === "audioinput");
      const cur = getUserPrefs().preferred_mic_id || "";
      sel.innerHTML = `<option value="">System Default Microphone</option>` +
        mics.map((m, idx) => `<option value="${escapeHtml(m.deviceId)}" ${m.deviceId===cur?"selected":""}>${escapeHtml(m.label || `Microphone ${idx+1}`)}</option>`).join("");
      sel.onchange = () => {
        saveUserPrefs({ preferred_mic_id: sel.value });
        showToast("Microphone preference saved");
      };
    } catch (_) {
      sel.innerHTML = `<option value="">Default Browser Microphone</option>`;
    }
  };
  await window.vmRefreshMics();

  window.vmUpdatePrefs = function () {
    const lang = document.getElementById("set-default-lang").value;
    const tts  = document.getElementById("set-tts-toggle").checked;
    saveUserPrefs({ default_language: lang, tts_enabled: tts });
    const asrEl = document.getElementById("asr-lang");
    if (asrEl) asrEl.value = lang;
    showToast("Workspace preferences saved");
  };

  window.vmUpdateCompactPref = function () {
    const compact = document.getElementById("set-compact-toggle").checked;
    saveUserPrefs({ compact_sidebar: compact });
    const sb = document.getElementById("app-sidebar");
    if (sb && window.innerWidth > 920) sb.classList.toggle("compact", compact);
    showToast("Sidebar layout updated");
  };

  window.vmExportPrivacyJson = async function () {
    const r = await apiFetch("/privacy/export");
    if (!r.ok) return showToast("Export failed", true);
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await r.blob());
    a.download = "my_voicemanager_data.json";
    a.click();
  };

  window.vmSaveLiveAutomationToggles = async function () {
    const body = {
      interrupt_alert_enabled: Boolean(document.getElementById("sys-interrupt-alert")?.checked),
      ok_taskmeet_wake_enabled: Boolean(document.getElementById("sys-ok-wake")?.checked),
    };
    const r = await apiFetch("/settings", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!r.ok) return showToast(d.detail || "Only Admin can change live voice toggles", true);
    showToast(`Live voice controls saved (Don't Disturb: ${d.live?.interrupt_alert_enabled ? "ON" : "OFF"} · OK TaskMeet: ${d.live?.ok_taskmeet_wake_enabled ? "ON" : "OFF"})`);
    if (callbacks.onSettingsUpdated) await callbacks.onSettingsUpdated(d);
  };

  window.vmSaveSystemSettings = async function () {
    const body = {
      similarity_threshold: parseFloat(document.getElementById("sys-sim-th").value),
      step_up_threshold: parseFloat(document.getElementById("sys-step-th").value),
      min_margin_vs_second_best: parseFloat(document.getElementById("sys-margin").value),
      high_risk_threshold: parseFloat(document.getElementById("sys-spoof-th").value),
      challenge_expire_seconds: parseInt(document.getElementById("sys-chal-sec").value, 10),
      ema_alpha: parseFloat(document.getElementById("sys-ema-alpha").value),
      retention_days: parseInt(document.getElementById("sys-ret-days").value, 10),
      asnorm_enabled: document.getElementById("sys-asnorm").checked,
      adaptation_enabled: document.getElementById("sys-drift").checked,
      translate_non_english_to_english: document.getElementById("sys-translate").checked,
      interrupt_alert_enabled: Boolean(document.getElementById("sys-interrupt-alert")?.checked),
      ok_taskmeet_wake_enabled: Boolean(document.getElementById("sys-ok-wake")?.checked),
    };
    const r = await apiFetch("/settings", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!r.ok) return showToast(d.detail || "Failed to save settings", true);
    showToast("System policy updated & reloaded cleanly");
    if (callbacks.onSettingsUpdated) await callbacks.onSettingsUpdated(d);
  };
}

// ── Interactive Per-Dashboard & Per-Page Spotlight Tour Engine ──────────────
const TM_PAGE_TOURS = {
  emp_overview: [
    { selector: ".sidebar-toggle-btn", title: "Sidebar Toggle", body: "Click here anytime to collapse or expand the left navigation sidebar." },
    { selector: "#notif-btn", title: "Notifications", body: "View task assignments, manager feedback, and 7:00 PM stand-up alerts here." },
    { selector: ".kpi-grid", title: "Task KPI Summary", body: "Track Today's Due, Pending Tasks, In Progress, and Completed counts at a glance." },
    { selector: ".voice-hub", title: "7:00 PM Team Stand-Up", body: "Your Manager starts and hosts the 7:00 PM meeting. Once processed, your AI Daily Report appears below for review & approval." },
    { selector: "#overview-tasks-preview", title: "Today's Priority Focus", body: "Quickly accept tasks, change status, attach Proof of Work, or raise an issue." },
  ],
  emp_tasks: [
    { selector: "#section-tasks .tabs", title: "Task Filter Tabs", body: "Switch between Today, Tomorrow's Plan, All Pending, Completed, and Supervisor Changes." },
    { selector: "#btn-emp-cleanup-7d", title: "7-Day Completed Cleanup", body: "Delete completed tasks older than 7 days to keep your workspace clean." },
    { selector: "#tasks-container", title: "Task Actions & Proof", body: "Tap Accept on new tasks, update status, attach Proof of Work links, or Raise an Issue." },
  ],
  emp_summaries: [
    { selector: "#summaries-container", title: "Daily Reports & Feedback", body: "Review English-translated summaries from your stand-ups along with supervisor ratings and comments." },
  ],
  emp_profile: [
    { selector: ".profile-hero", title: "My Profile, Self-Review & Privacy", body: "View your account details, enroll your voice if pending, change password, submit your weekly self-review, and export Privacy & Your Data." },
    { selector: "#prof-cur-pw", title: "Change Password", body: "Enter your current password and a strong new password to update your login." },
    { selector: "#privacy-data-card", title: "Privacy & Your Data", body: "Review local company data storage policy and download a copy of your data anytime." },
  ],
  mgr_overview: [
    { selector: ".sidebar-toggle-btn", title: "Sidebar Toggle", body: "Collapse or expand the Manager navigation sidebar anytime." },
    { selector: "button[onclick='triggerStandupAlert()']", title: "Notify 7 PM Stand-Up", body: "Send an instant 7:00 PM stand-up reminder notification to all active team members." },
    { selector: ".kpi-grid", title: "Team KPIs", body: "Team size, enrolled voices, open & completed tasks and security alerts — click any card to jump to details." },
    { selector: "#mgr-workload-card", title: "Team Workload", body: "Open tasks and estimated hours per teammate. Click a person to open their tasks on the Team Task Board." },
    { selector: "#need-attention-list", title: "Needs Attention", body: "Overdue tasks, raised issues and escalations that need your action." },
  ],
  mgr_voice: [
    { selector: ".voice-hub", title: "7 PM AI Meeting Host (5-Min Capacity)", body: "Listen live as teammates speak — names are matched instantaneously, interleaved turns are merged per speaker, and tasks are staged for approval." },
    { selector: "#btn-rec-meeting", title: "Start Live Stream Meeting", body: "Listen live with real-time per-speaker tracking & speech feed, then check, edit & notify everyone on Teams." },
  ],
  mgr_summaries: [
    { selector: "#mgr-feedback-composer", title: "Give Feedback", body: "Pick a team member, write feedback and a rating — with or without a daily report — and send it straight to them." },
    { selector: "#mgr-reports-list", title: "Daily Reports", body: "Review employee daily reports, send star ratings & comments on a report, or escalate critical blockers." },
  ],
  mgr_tasks: [
    { selector: "#view-tasks", title: "Team Task Board", body: "Drag-and-drop tasks across columns, filter by teammate, inspect details, broadcast updates, and export Excel & PDF reports." },
  ],
  mgr_analytics: [
    { selector: "#analytics-reports-center", title: "Reports & Exports", body: "Download Excel workbooks and Daily / Weekly / Monthly PDF reports." },
    { selector: "#view-analytics .grid-2", title: "Analytics Charts", body: "Voice recognition outcomes, score distribution and reject-rate trends." },
  ],
  mgr_profile: [
    { selector: ".profile-hero", title: "Manager Voice Profile & Teams ID", body: "Update your enrolled voice or Microsoft Teams ID from here." },
  ],
  mgr_settings: [
    { selector: "#set-teams-webhook", title: "Team Notifications", body: "Set where stand-up summaries and task updates are posted in Microsoft Teams." },
    { selector: "#settings-team-mgmt", title: "Add / Remove Left Office Members", body: "Add new employees or cleanly remove employees who have left the office directly inside Settings." },
  ],
  admin_health: [
    { selector: ".sidebar-toggle-btn", title: "Sidebar Toggle", body: "Collapse or expand the Admin navigation sidebar anytime." },
    { selector: ".kpi-grid", title: "Platform Health KPIs", body: "Monitor registered users, enrolled voices and open security alerts at a glance." },
    { selector: "#health-details-grid", title: "Runtime Health", body: "Check that the server, audio decoder, voice recognition and speech-to-text engines are running." },
    { selector: "#org-coverage-box", title: "Organization Coverage", body: "Role breakdown, active sessions and backups at a glance." },
  ],
  admin_feedback: [
    { selector: "#view-feedback .kpi-grid", title: "Feedback KPIs", body: "Count of report feedbacks, average supervisor rating and total daily reports." },
    { selector: "#adm-report-feedback-list", title: "Supervisor Feedback", body: "All supervisor comments & ratings on daily reports. Filter by employee, or delete a feedback entry or report." },
  ],
  admin_ops: [
    { selector: "#ops-backups-list", title: "Encrypted Backups", body: "Create, verify and download encrypted backups of the database and configuration. Backups never leave this machine." },
  ],
  admin_audit: [
    { selector: "#view-audit-body", title: "Security & Activity Trail", body: "Inspect spoof/replay alerts, review active sessions, and run the data-retention cleanup." },
  ],
  admin_users: [
    { selector: "#users-list", title: "User Governance & Teams IDs", body: "Create Sub Managers and Employees; verify Microsoft Teams IDs; freeze drift or rollback voice templates." },
  ],
  admin_settings: [
    { selector: "#sys-sim-th", title: "System & Biometric Policy", body: "Tune recognition similarity thresholds, anti-spoof cutoffs, liveness expiry, and retention days." },
    { selector: "#settings-team-mgmt", title: "Add / Remove Left Office Members", body: "Add managers or employees and remove any member who has left the office directly from Settings." },
  ],
  admin_profile: [
    { selector: ".profile-hero", title: "Manager Profile & Security", body: "Manage your account details, password, and voice fallback settings." },
  ],
};

let _tmTourState = null;

function tmCloseTour(saveSeen = true) {
  if (_tmTourState && saveSeen) {
    const uname = localStorage.getItem("vm_username") || "default";
    localStorage.setItem(`tm_tour_${uname}_${_tmTourState.pageKey}`, "1");
    if (typeof tmMarkGuideSeen === "function") tmMarkGuideSeen();
  }
  _tmTourState = null;
  document.getElementById("tm-tour-backdrop")?.remove();
  document.getElementById("tm-tour-spotlight")?.remove();
  document.getElementById("tm-tour-card")?.remove();
}

function _tmRenderTourStep() {
  if (!_tmTourState) return;
  const { steps, index, pageKey } = _tmTourState;
  const step = steps[index];
  if (!step || !step.el) return tmCloseTour(true);

  step.el.scrollIntoView({ behavior: "auto", block: "nearest", inline: "nearest" });
  const r = step.el.getBoundingClientRect();
  const pad = 6;
  const spot = document.getElementById("tm-tour-spotlight");
  const card = document.getElementById("tm-tour-card");
  if (!spot || !card) return;

  spot.style.top = Math.max(4, r.top - pad) + "px";
  spot.style.left = Math.max(4, r.left - pad) + "px";
  spot.style.width = Math.min(window.innerWidth - 8, r.width + pad * 2) + "px";
  spot.style.height = Math.min(window.innerHeight - 8, r.height + pad * 2) + "px";

  card.innerHTML = `
    <span class="tm-tour-step-badge">Page Guide · Step ${index + 1} of ${steps.length}</span>
    <h4 style="margin:0 0 0.35rem;font-size:1rem">${escapeHtml(step.title)}</h4>
    <p style="margin:0 0 0.85rem;font-size:0.84rem;color:var(--ink-muted);line-height:1.45">${escapeHtml(step.body)}</p>
    <div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;flex-wrap:wrap">
      <div style="display:flex;gap:0.35rem">
        <button class="btn btn-ghost btn-sm" onclick="tmCloseTour(true)">Skip</button>
        <button class="btn btn-ghost btn-sm" onclick="tmCloseTour(false);tmOpenGuideModal()">Full Guide</button>
      </div>
      <div style="display:flex;gap:0.35rem">
        ${index > 0 ? `<button class="btn btn-ghost btn-sm" onclick="_tmStepTour(-1)">Back</button>` : ""}
        ${index < steps.length - 1
          ? `<button class="btn btn-primary btn-sm" onclick="_tmStepTour(1)">Next →</button>`
          : `<button class="btn btn-orange btn-sm" onclick="tmCloseTour(true)">Done</button>`}
      </div>
    </div>
  `;

  const cardW = Math.min(360, window.innerWidth - 24);
  const cardH = card.offsetHeight || 190;
  let top = r.bottom + 14;
  if (top + cardH > window.innerHeight - 12) {
    top = Math.max(12, r.top - cardH - 14);
  }
  let left = Math.max(12, Math.min(r.left, window.innerWidth - cardW - 12));
  card.style.top = top + "px";
  card.style.left = left + "px";
}

window._tmStepTour = function (delta) {
  if (!_tmTourState) return;
  const next = _tmTourState.index + delta;
  if (next < 0 || next >= _tmTourState.steps.length) return tmCloseTour(true);
  _tmTourState.index = next;
  _tmRenderTourStep();
};

function _tmFindVisible(selector) {
  // First *visible* match — hidden views (display:none) share class names like .kpi-grid.
  for (const el of document.querySelectorAll(selector)) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return el;
  }
  return null;
}

function tmStartPageTour(pageKey, force = false) {
  const uname = localStorage.getItem("vm_username") || "default";
  if (!force && localStorage.getItem(`tm_tour_${uname}_${pageKey}`)) return;

  const rawSteps = TM_PAGE_TOURS[pageKey] || [];
  const activeSteps = rawSteps
    .map(s => ({ ...s, el: _tmFindVisible(s.selector) }))
    .filter(s => s.el);
  if (!activeSteps.length) {
    // Explicit "? Guide" click on a page without a spotlight tour → open the full guide instead of doing nothing.
    if (force) tmOpenGuideModal();
    return;
  }

  tmCloseTour(false);
  const backdrop = document.createElement("div");
  backdrop.id = "tm-tour-backdrop";
  backdrop.className = "tm-tour-backdrop";
  backdrop.onclick = () => tmCloseTour(true);
  if (!window.__tmTourDismissBound) {
    window.__tmTourDismissBound = true;
    document.addEventListener("click", (ev) => {
      if (_tmTourState && !ev.target.closest("#tm-tour-card")) {
        tmCloseTour(true);
      }
    }, true);
  }

  const spot = document.createElement("div");
  spot.id = "tm-tour-spotlight";
  spot.className = "tm-tour-spotlight";

  const card = document.createElement("div");
  card.id = "tm-tour-card";
  card.className = "tm-tour-card";

  document.body.append(backdrop, spot, card);
  _tmTourState = { pageKey, steps: activeSteps, index: 0 };
  _tmRenderTourStep();
}

window.tmOpenCommandPalette = function () {
  let ov = document.getElementById("tm-cmd-overlay");
  if (!ov) {
    ov = document.createElement("div");
    ov.id = "tm-cmd-overlay";
    ov.className = "tm-cmd-overlay";
    ov.onclick = e => { if (e.target === ov) ov.classList.remove("open"); };
    ov.innerHTML = `
      <div class="tm-cmd-dialog">
        <input class="tm-cmd-input" id="tm-cmd-input" placeholder="Type to jump to any workspace, Sprint board, reports, or Settings…"/>
        <div class="tm-cmd-list" id="tm-cmd-list"></div>
      </div>`;
    document.body.appendChild(ov);
  }
  const items = [];
  if (typeof tmToggleTheme === "function") {
    items.push({ label: "Toggle Dark / Light Theme", hint: "Appearance", action: () => tmToggleTheme() });
  }
  document.querySelectorAll(".sb-nav .sb-link").forEach(btn => {
    const labelEl = btn.querySelector(".sb-text");
    const label = (labelEl ? labelEl.textContent : btn.textContent || "").trim();
    if (label) items.push({ label, hint: "Navigate", action: () => btn.click() });
  });
  document.querySelectorAll(".shell-topbar .nav-actions button").forEach(btn => {
    if (btn.id === "tm-cmd-btn" || btn.id === "notif-btn" || btn.id === "tm-theme-btn") return;
    if (btn.closest(".tm-profile-wrap")) return;
    const label = (btn.textContent || "").trim();
    if (label) items.push({ label, hint: "Quick Action", action: () => btn.click() });
  });
  if (typeof openModal === "function" && document.getElementById("add-task-modal")) {
    items.push({ label: "New Task (+ Add Task)", hint: "Modal", action: () => openModal("add-task-modal") });
  }
  if (typeof downloadExcel === "function") {
    items.push({ label: "Download Client-Ready Excel", hint: "Export", action: () => downloadExcel(true) });
  }
  if (typeof window.tmToggleAssistant === "function") {
    items.push({ label: "Ask-AI Assistant", hint: "Assistant", action: () => window.tmToggleAssistant(true) });
  }

  let selIdx = 0;
  let filtered = items;
  const inp = document.getElementById("tm-cmd-input");
  const list = document.getElementById("tm-cmd-list");
  const renderList = () => {
    const q = (inp.value || "").trim().toLowerCase();
    filtered = q ? items.filter(it => it.label.toLowerCase().includes(q) || it.hint.toLowerCase().includes(q)) : items;
    if (selIdx >= filtered.length) selIdx = 0;
    list.innerHTML = filtered.length ? filtered.map((it, i) => `
      <button type="button" class="tm-cmd-item ${i === selIdx ? "selected" : ""}" data-idx="${i}">
        <span>${escapeHtml(it.label)}</span>
        <span class="badge badge-stone">${escapeHtml(it.hint)}</span>
      </button>
    `).join("") : `<div style="padding:1rem;text-align:center;color:var(--ink-light);font-size:0.84rem">No matching command.</div>`;
    list.querySelectorAll(".tm-cmd-item").forEach(b => {
      b.onclick = () => {
        const it = filtered[parseInt(b.dataset.idx, 10)];
        ov.classList.remove("open");
        if (it) it.action();
      };
    });
  };
  inp.value = "";
  inp.oninput = () => { selIdx = 0; renderList(); };
  inp.onkeydown = e => {
    if (e.key === "ArrowDown") { e.preventDefault(); selIdx = (selIdx + 1) % Math.max(1, filtered.length); renderList(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); selIdx = (selIdx - 1 + Math.max(1, filtered.length)) % Math.max(1, filtered.length); renderList(); }
    else if (e.key === "Enter" && filtered[selIdx]) { e.preventDefault(); ov.classList.remove("open"); filtered[selIdx].action(); }
  };
  renderList();
  ov.classList.add("open");
  setTimeout(() => inp.focus(), 20);
};
