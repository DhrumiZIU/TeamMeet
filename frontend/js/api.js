/* ==========================================================================
   frontend/js/api.js — TaskMeet API client, Logo SVG, Notifications & TTS
   ========================================================================== */

// Resolved by js/config.js (build-time injected on Vercel).
// Empty string = same origin, which is how local dev runs.
const API_BASE = (typeof window !== "undefined" && window.TM_API_BASE) || "";

// Custom TaskMeet acoustic wave emblem (Coral #EE7C53 -> Terracotta #A3492F gradient)
const TASKMEET_LOGO_SVG = `
<svg width="38" height="38" viewBox="0 0 40 40" fill="none" xmlns="http://www.w3.org/2000/svg" aria-label="TaskMeet Logo">
  <defs>
    <linearGradient id="tmGrad" x1="0" y1="0" x2="40" y2="40" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#EE7C53"/>
      <stop offset="100%" stop-color="#A3492F"/>
    </linearGradient>
  </defs>
  <rect width="40" height="40" rx="12" fill="url(#tmGrad)"/>
  <circle cx="20" cy="20" r="14" stroke="#FFFFFF" stroke-opacity="0.34" stroke-width="1.5"/>
  <rect x="11" y="16" width="2.8" height="8" rx="1.4" fill="#141416"/>
  <rect x="15.8" y="12" width="2.8" height="16" rx="1.4" fill="#141416"/>
  <rect x="20.6" y="9.5" width="2.8" height="21" rx="1.4" fill="#141416"/>
  <rect x="25.4" y="13.5" width="2.8" height="13" rx="1.4" fill="#141416"/>
</svg>`;

const TM_SUN_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>`;
const TM_MOON_ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z"/></svg>`;

/* Appearance
   Out of the box TaskMeet follows the operating system's light/dark setting.
   The only place to override it is Settings → UI Color Theme Mode, which stores
   "system", "dark" or "light"; "system" keeps tracking the OS as it changes. */

/** What the OS is currently asking for. */
function tmSystemTheme() {
  try {
    return (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) ? "light" : "dark";
  } catch (_) { return "dark"; }
}

/** The stored preference: "system" (the default), "dark" or "light". */
function tmGetThemeChoice() {
  try {
    const saved = localStorage.getItem("tm_theme");
    if (saved === "dark" || saved === "light" || saved === "system") return saved;
    const uname = localStorage.getItem("vm_username") || "default";
    const rawPrefs = localStorage.getItem(`vm_prefs_${uname}`);
    if (rawPrefs) {
      const p = JSON.parse(rawPrefs);
      if (p && (p.theme === "dark" || p.theme === "light" || p.theme === "system")) return p.theme;
    }
  } catch (_) {}
  return "system";
}

/** The theme actually painted right now: always "dark" or "light". */
function tmGetTheme() {
  const choice = tmGetThemeChoice();
  return choice === "system" ? tmSystemTheme() : choice;
}

function tmSyncThemeControls(mode) {
  const isDark = mode === "dark";
  document.querySelectorAll("[data-tm-theme-toggle]").forEach(btn => {
    btn.innerHTML = isDark ? TM_SUN_ICON : TM_MOON_ICON;
    btn.title = isDark ? "Switch to Light Mode (#FFFFFF + Terracotta)" : "Switch to Dark Mode (#141416 Obsidian)";
    btn.setAttribute("aria-label", btn.title);
  });
  const sel = document.getElementById("set-theme-mode");
  const choice = tmGetThemeChoice();
  if (sel && sel.value !== choice) sel.value = choice;
}

function tmApplyTheme(mode, persist = true) {
  const choice = (mode === "light" || mode === "dark") ? mode : "system";
  const next = choice === "system" ? tmSystemTheme() : choice;
  document.documentElement.setAttribute("data-theme", next);
  if (persist) {
    try { localStorage.setItem("tm_theme", choice); } catch (_) {}
    try { saveUserPrefs({ theme: choice }); } catch (_) {}
  }
  tmSyncThemeControls(next);
  try {
    window.dispatchEvent(new CustomEvent("tm-theme-change", { detail: { theme: next } }));
  } catch (_) {}
  return next;
}

function tmToggleTheme() {
  return tmApplyTheme(tmGetTheme() === "dark" ? "light" : "dark", true);
}

tmApplyTheme(tmGetThemeChoice(), false);
document.addEventListener("DOMContentLoaded", () => tmSyncThemeControls(tmGetTheme()));

// While the preference is "system", repaint when the OS flips light/dark.
try {
  const _tmMq = window.matchMedia("(prefers-color-scheme: light)");
  const _tmOnSystemTheme = () => {
    if (tmGetThemeChoice() === "system") tmApplyTheme("system", false);
  };
  if (_tmMq.addEventListener) _tmMq.addEventListener("change", _tmOnSystemTheme);
  else if (_tmMq.addListener) _tmMq.addListener(_tmOnSystemTheme);
} catch (_) {}

function tmGetNavMeta() {
  try { return JSON.parse(localStorage.getItem("tm_nav_meta") || "{}"); } catch (_) { return {}; }
}

function tmSaveNavMeta(patch) {
  try {
    const next = Object.assign(tmGetNavMeta(), patch || {});
    localStorage.setItem("tm_nav_meta", JSON.stringify(next));
  } catch (_) {}
}

function getToken() { return localStorage.getItem("vm_access"); }
function getRefreshToken() { return localStorage.getItem("vm_refresh"); }

function saveAuth(data) {
  if (data.access_token) localStorage.setItem("vm_access", data.access_token);
  if (data.refresh_token) localStorage.setItem("vm_refresh", data.refresh_token);
  if (data.role) {
    localStorage.setItem("vm_role", data.role);
    tmSaveNavMeta({ role: data.role });
  }
}

function clearAuth() {
  localStorage.removeItem("vm_access");
  localStorage.removeItem("vm_refresh");
  localStorage.removeItem("vm_role");
  localStorage.removeItem("tm_nav_meta");
}

async function apiFetch(path, options = {}, retry = true) {
  const headers = Object.assign({}, options.headers || {});
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const res = await fetch(`${API_BASE}${path}`, Object.assign({ cache: "no-store" }, options, { headers }));
  if (res.status === 401 && retry) {
    if (getRefreshToken()) {
      const ref = await fetch(`${API_BASE}/auth/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: getRefreshToken() }),
      });
      if (ref.ok) {
        const data = await ref.json();
        saveAuth(data);
        return apiFetch(path, options, false);
      }
    }
    const isAuthCheck = path.startsWith("/auth/login") || path.startsWith("/auth/step-up")
      || path.startsWith("/auth/change-password") || path.startsWith("/auth/pin/")
      || path.startsWith("/auth/totp/");
    if (!isAuthCheck) {
      clearAuth();
      if (typeof showToast === "function") showToast("Session expired — please sign in again", true);
      setTimeout(() => { window.location.href = "/"; }, 600);
      throw new Error("Session expired");
    }
  }
  return res;
}

function tmFormatApiError(detail, fallback = "Request failed") {
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length) {
    return detail.map(x => (x && typeof x === "object" ? (x.msg || JSON.stringify(x)) : String(x))).join(" · ");
  }
  if (detail && typeof detail === "object") return detail.msg || detail.message || fallback;
  return fallback;
}

async function requireAuthUser(allowedRoles = null) {
  if (!getToken()) {
    window.location.href = "/";
    return null;
  }
  const r = await apiFetch("/auth/me");
  if (!r.ok) {
    clearAuth();
    window.location.href = "/";
    return null;
  }
  const u = await r.json();
  if (u && u.username) localStorage.setItem("vm_username", u.username);
  if (u && u.role) {
    localStorage.setItem("vm_role", u.role);
    tmSaveNavMeta({ role: u.role, full_name: u.full_name || "" });
  }
  if (!u.voice_registered && !u.non_voice_method) {
    window.location.href = "/pages/enroll.html";
    return null;
  }
  if (allowedRoles && !allowedRoles.includes(u.role)) {
    if (u.role === "admin" || u.role === "auditor") window.location.href = "/pages/admin.html";
    else if (u.role === "sub_manager" || u.role === "manager") window.location.href = "/pages/manager.html";
    else window.location.href = "/pages/dashboard.html";
    return null;
  }
  return u;
}

async function logout() {
  const rt = getRefreshToken();
  try {
    if (rt) {
      await apiFetch("/auth/logout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: rt }),
      });
    }
  } catch (_) {}
  clearAuth();
  window.location.href = "/";
}

/**
 * Fire the 7:00 PM stand-up notification to every active member when a supervisor
 * opens the 7 PM meeting tab. Guarded to once per host per calendar day so that
 * flipping between tabs does not spam the whole team; the manual
 * "Notify 7 PM Stand-Up" button still re-sends on demand.
 */
async function tmNotifyStandupOnMeetingTab(opts = {}) {
  const role = (localStorage.getItem("vm_role") || "").toLowerCase();
  if (!["admin", "manager", "sub_manager"].includes(role)) return null;
  const uname = localStorage.getItem("vm_username") || "default";
  const key = `tm_standup_notified_${uname}_${new Date().toISOString().slice(0, 10)}`;
  if (!opts.force) {
    try { if (localStorage.getItem(key)) return null; } catch (_) {}
  }
  try {
    const r = await apiFetch("/notifications/trigger-standup", { method: "POST" });
    if (!r.ok) return null;
    const d = await r.json();
    try { localStorage.setItem(key, String(Date.now())); } catch (_) {}
    const n = d.standup_reminders_sent || 0;
    if (n > 0 && typeof showToast === "function") {
      showToast(`7:00 PM stand-up notified to ${n} active member(s)`);
    }
    if (typeof refreshNotificationsWidget === "function") {
      try { await refreshNotificationsWidget(); } catch (_) {}
    }
    return d;
  } catch (_) { return null; }
}

/**
 * Pop-up toasts are switched off across the whole app — nothing slides in over
 * the UI any more. The function is kept (every call site still calls it) and the
 * message goes to the console, so behaviour is unchanged apart from the popup.
 * To bring them back, set TM_TOASTS_ENABLED to true.
 */
const TM_TOASTS_ENABLED = false;

function showToast(msg, isError = false) {
  if (!TM_TOASTS_ENABLED) {
    try { (isError ? console.warn : console.info)("[TaskMeet]", msg); } catch (_) {}
    return;
  }
  let el = document.getElementById("vm-toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "vm-toast";
    el.className = "toast";
    document.body.appendChild(el);
  }
  const icon = isError
    ? `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#FB7185" stroke-width="2.5"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`
    : `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#4ADE80" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>`;
  el.innerHTML = `<span style="display:inline-flex;flex-shrink:0">${icon}</span><span>${escapeHtml(msg)}</span>`;
  el.className = "toast show" + (isError ? " err" : "");
  clearTimeout(window.__vmToastTimer);
  window.__vmToastTimer = setTimeout(() => { el.className = "toast"; }, 4200);
}

async function tmDownloadTaskAttachment(attachmentId, fileName) {
  try {
    const response = await apiFetch(`/tasks/attachments/${encodeURIComponent(attachmentId)}`);
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      showToast(tmFormatApiError(data.detail, "Could not download attachment"), true);
      return;
    }
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName || "task-attachment";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    showToast(error.message || "Could not download attachment", true);
  }
}

function tmTaskAttachmentLinksHtml(task) {
  const attachments = Array.isArray(task?.attachments) ? task.attachments : [];
  if (!attachments.length) return "";
  return `<div class="tm-task-attachments" aria-label="Task documents">
    ${attachments.map(file => `<button type="button" class="btn btn-ghost btn-sm" data-tm-task-attachment="${escapeHtml(file.id)}" data-tm-task-file="${escapeHtml(file.name)}" title="Download ${escapeHtml(file.name)}">📎 ${escapeHtml(file.name)}</button>`).join("")}
  </div>`;
}

document.addEventListener("click", event => {
  const button = event.target.closest("[data-tm-task-attachment]");
  if (button) tmDownloadTaskAttachment(button.dataset.tmTaskAttachment, button.dataset.tmTaskFile);
});

let __tmCachedFemaleVoice = null;
function _pickSoftFemaleVoice() {
  try {
    const voices = window.speechSynthesis.getVoices() || [];
    if (!voices.length) return __tmCachedFemaleVoice;
    const preferred = [
      "flo", "fola", "shelley", "samantha", "ava", "allison", "google uk english female",
      "victoria", "karen", "tessa", "serena", "veena", "moira", "zira", "female", "woman"
    ];
    for (const key of preferred) {
      const match = voices.find(v => (v.name || "").toLowerCase().includes(key) && (v.lang || "").toLowerCase().startsWith("en"));
      if (match) { __tmCachedFemaleVoice = match; return match; }
    }
    const anyEn = voices.find(v => (v.lang || "").toLowerCase().startsWith("en"));
    if (anyEn) __tmCachedFemaleVoice = anyEn;
  } catch (_) {}
  return __tmCachedFemaleVoice;
}
if ("speechSynthesis" in window) {
  try {
    _pickSoftFemaleVoice();
    window.speechSynthesis.onvoiceschanged = () => { _pickSoftFemaleVoice(); };
  } catch (_) {}
}

// Browser speechSynthesis — always available, used when no local neural voice is installed.
function _speakPromptBrowser(text, onEnd = null) {
  try {
    if ("speechSynthesis" in window && text) {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      const voice = _pickSoftFemaleVoice();
      if (voice) u.voice = voice;
      u.lang = "en-US";
      u.rate = 0.86;
      u.pitch = 1.08;
      u.volume = 0.82;
      if (onEnd) { u.onend = onEnd; u.onerror = onEnd; }
      window.speechSynthesis.speak(u);
      return;
    }
  } catch (_) {}
  if (onEnd) onEnd();
}

// Is a free local neural voice (Kokoro-82M / Piper) installed on the server? Probed once per page;
// `null` while unknown, so the very first prompt is never delayed waiting for the answer.
let __tmLocalTts = null;
let __tmLocalTtsProbe = null;
let __tmHostAudio = null;

function _probeLocalTts() {
  if (__tmLocalTtsProbe) return __tmLocalTtsProbe;
  // Signed out (e.g. the login page) — there is nothing to probe, and asking would 401.
  if (!getToken()) { __tmLocalTts = false; return Promise.resolve(false); }
  __tmLocalTtsProbe = (async () => {
    try {
      // Deliberately a plain fetch, NOT apiFetch: this is an optional capability check, and a 401
      // here must never be treated as a dead session. apiFetch reacts to 401 by clearing auth and
      // redirecting to the login page, which would sign the user out over a missing TTS voice.
      const r = await fetch(`${API_BASE}/live/tts-status`, {
        cache: "no-store",
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!r.ok) { __tmLocalTts = false; return false; }
      const d = await r.json();
      const any = d && d.enabled && d.providers &&
        Object.values(d.providers).some(p => p && p.installed);
      __tmLocalTts = Boolean(any);
    } catch (_) {
      __tmLocalTts = false;
    }
    return __tmLocalTts;
  })();
  return __tmLocalTtsProbe;
}

function stopSpokenPrompt() {
  try { window.speechSynthesis?.cancel(); } catch (_) {}
  if (__tmHostAudio) {
    try { __tmHostAudio.pause(); } catch (_) {}
    __tmHostAudio = null;
  }
}

/**
 * Speak `text` as the AI meeting host.
 *
 * Prefers a free local neural voice on the server (Kokoro-82M for English, Piper for Hindi /
 * Gujarati — both free for commercial use, both CPU-only), and falls back to the browser's
 * speechSynthesis when none is installed, so there is always a voice.
 */
function speakPrompt(text, onEnd = null, language = "en") {
  try {
    const prefs = getUserPrefs();
    if (prefs.tts_enabled === false) { if (onEnd) onEnd(); return; }
    if (!text) { if (onEnd) onEnd(); return; }
    stopSpokenPrompt();

    // Unknown or absent local voice → speak immediately in the browser, and probe for next time.
    if (__tmLocalTts !== true) {
      _probeLocalTts();
      _speakPromptBrowser(text, onEnd);
      return;
    }

    (async () => {
      try {
        // Plain fetch again: a failure to speak must degrade to the browser voice, never log out.
        const r = await fetch(
          `${API_BASE}/live/speak?text=${encodeURIComponent(text)}&language=${encodeURIComponent(language || "en")}`,
          { cache: "no-store", headers: { Authorization: `Bearer ${getToken()}` } }
        );
        if (r.status !== 200) {           // 204 = no local provider after all
          __tmLocalTts = false;
          return _speakPromptBrowser(text, onEnd);
        }
        const blobUrl = URL.createObjectURL(await r.blob());
        const audio = new Audio(blobUrl);
        __tmHostAudio = audio;
        audio.volume = 0.86;
        audio.onended = () => { URL.revokeObjectURL(blobUrl); __tmHostAudio = null; if (onEnd) onEnd(); };
        audio.onerror = () => {
          URL.revokeObjectURL(blobUrl);
          __tmHostAudio = null;
          _speakPromptBrowser(text, onEnd);
        };
        await audio.play();
      } catch (_) {
        _speakPromptBrowser(text, onEnd);
      }
    })();
    return;
  } catch (_) {}
  if (onEnd) onEnd();
}

// NOTE: deliberately no page-load timer here. An earlier version warmed this probe on every page
// — including the signed-out login page — and the resulting 401 went through apiFetch, which
// clears auth and redirects to "/". That logged users straight back out ("session ended") in a
// loop. The probe is now lazy: speakPrompt kicks it off the first time it actually speaks.

async function playSoftFemaleAlert(promptType = "interrupt", fallbackText = "Excuse me, please do not disturb and keep background noise low.", onDone = null) {
  try {
    const prefs = getUserPrefs();
    if (prefs.tts_enabled === false) { if (onDone) onDone(); return; }
    const r = await apiFetch(`/live/voice-prompt?prompt_type=${encodeURIComponent(promptType)}`);
    if (r.status === 200) {
      const blobUrl = URL.createObjectURL(await r.blob());
      const audio = new Audio(blobUrl);
      audio.volume = 0.82;
      audio.onended = () => { URL.revokeObjectURL(blobUrl); if (onDone) onDone(); };
      audio.onerror = () => { URL.revokeObjectURL(blobUrl); speakPrompt(fallbackText, onDone); };
      await audio.play();
      return;
    }
  } catch (_) {}
  speakPrompt(fallbackText, onDone);
}

function getPrefsKey() {
  const uname = localStorage.getItem("vm_username") || "default";
  return `vm_prefs_${uname}`;
}

function getUserPrefs() {
  try {
    const raw = localStorage.getItem(getPrefsKey());
    return Object.assign({
      default_language: "auto",
      tts_enabled: true,
      compact_sidebar: false,
      preferred_mic_id: "",
      theme: tmGetTheme(),
    }, raw ? JSON.parse(raw) : {});
  } catch (_) {
    return { default_language: "auto", tts_enabled: true, compact_sidebar: false, preferred_mic_id: "", theme: "dark" };
  }
}

function saveUserPrefs(patch) {
  const next = Object.assign(getUserPrefs(), patch || {});
  localStorage.setItem(getPrefsKey(), JSON.stringify(next));
  return next;
}

async function getPreferredMicStream() {
  const prefs = getUserPrefs();
  if (prefs.preferred_mic_id) {
    try {
      return await navigator.mediaDevices.getUserMedia({ audio: { deviceId: { exact: prefs.preferred_mic_id } } });
    } catch (_) {}
  }
  return await navigator.mediaDevices.getUserMedia({ audio: true });
}

/* ==========================================================================
   Role display labels.
   The stored role values (admin / manager / sub_manager / employee / auditor)
   and every permission check are unchanged — this only decides the words shown
   on screen. "admin" reads as Manager; "manager" and "sub_manager" both read
   as Sub Manager.
   ========================================================================== */
const TM_ROLE_LABELS = {
  admin: "Manager",
  manager: "Sub Manager",
  sub_manager: "Sub Manager",
  employee: "Employee",
  auditor: "Auditor",
};

/** Display name for a stored role value, e.g. tmRoleLabel("admin") -> "Manager". */
function tmRoleLabel(role) {
  const key = String(role || "").toLowerCase();
  return TM_ROLE_LABELS[key] || String(role || "").replace(/_/g, " ");
}

/** Upper-case display name, for badges and chips. */
function tmRoleLabelUpper(role) {
  return tmRoleLabel(role).toUpperCase();
}

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function tmHasSession() {
  return Boolean(getToken() || getRefreshToken());
}

function tmColor(name, fallback = "") {
  try {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  } catch (_) {
    return fallback;
  }
}

function tmColorA(name, alpha, fallback = "") {
  const c = tmColor(name, fallback);
  const m = /^#([0-9a-f]{6})$/i.exec(c);
  if (m) {
    const n = parseInt(m[1], 16);
    return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
  }
  return c || fallback;
}

window.tmColor = tmColor;
window.tmColorA = tmColorA;

window.TMTheme = (function () {
  const POINT_STYLES = ["circle", "rectRot", "triangle", "rect", "star", "crossRot", "rectRounded", "cross"];
  const DASHES = [[], [6, 4], [2, 3], [10, 3, 2, 3], [4, 4], [1, 2], [8, 2], [3, 6]];

  function chartPalette() {
    return [1, 2, 3, 4, 5, 6, 7, 8].map(i => tmColor(`--tm-chart-${i}`, "#EE7C53"));
  }

  function series(i, kind) {
    const pal = chartPalette();
    const color = pal[i % pal.length];
    return {
      color,
      pointStyle: POINT_STYLES[i % POINT_STYLES.length],
      borderDash: DASHES[i % DASHES.length],
      fill: kind === "line" ? tmColorA(`--tm-chart-${(i % 8) + 1}`, 0.16, color) : color,
    };
  }

  function applyChartDefaults() {
    if (typeof window.Chart === "undefined") return;
    const C = window.Chart;
    C.defaults.color = tmColor("--tm-text-2", "#CDC2C9");
    C.defaults.borderColor = tmColor("--tm-chart-grid", "#533F4D");
    if (C.defaults.plugins && C.defaults.plugins.legend && C.defaults.plugins.legend.labels) {
      C.defaults.plugins.legend.labels.usePointStyle = true;
    }
  }

  function retheme() {
    applyChartDefaults();
    if (typeof window.Chart === "undefined") return;
    Object.values(window.Chart.instances || {}).forEach(ch => {
      try {
        const o = ch.options || {};
        Object.values(o.scales || {}).forEach(sc => {
          if (sc.ticks) sc.ticks.color = tmColor("--tm-text-2");
          if (sc.grid) sc.grid.color = tmColor("--tm-chart-grid");
          if (sc.title) sc.title.color = tmColor("--tm-text-2");
        });
        if (o.plugins && o.plugins.legend && o.plugins.legend.labels) {
          o.plugins.legend.labels.color = tmColor("--tm-text-2");
        }
        (ch.data.datasets || []).forEach(ds => {
          if (ds._tmSeries === undefined) return;
          const s = series(ds._tmSeries, ch.config.type);
          if (ch.config.type === "line") {
            ds.borderColor = s.color; ds.backgroundColor = s.fill; ds.pointBackgroundColor = s.color;
          } else if (Array.isArray(ds._tmSeriesList)) {
            ds.backgroundColor = ds._tmSeriesList.map(j => series(j, "bar").fill);
            ds.borderColor = tmColor("--tm-surface");
          } else {
            ds.backgroundColor = s.fill; ds.borderColor = s.color;
          }
        });
        ch.update("none");
      } catch (_) {}
    });
  }

  window.addEventListener("tm-theme-change", ev => {
    retheme();
    window.dispatchEvent(new CustomEvent("tm:themechange", { detail: ev.detail || { theme: tmGetTheme() } }));
  });

  function dataset(base, seriesIndex, kind) {
    const s = series(seriesIndex, kind);
    const ds = Object.assign({}, base, { _tmSeries: seriesIndex });
    if (kind === "line") {
      Object.assign(ds, {
        borderColor: s.color,
        backgroundColor: s.fill,
        pointBackgroundColor: s.color,
        pointStyle: s.pointStyle,
        borderDash: s.borderDash,
        pointRadius: base.pointRadius ?? 3,
      });
    } else {
      Object.assign(ds, { backgroundColor: s.fill, borderColor: s.color, borderWidth: base.borderWidth ?? 1 });
    }
    return ds;
  }

  function sliceDataset(base, seriesIndexes) {
    return Object.assign({}, base, {
      _tmSeries: seriesIndexes[0] || 0,
      _tmSeriesList: seriesIndexes,
      backgroundColor: seriesIndexes.map(i => series(i, "bar").fill),
      borderColor: tmColor("--tm-surface", "#1B191D"),
      borderWidth: 2,
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", applyChartDefaults);
  else applyChartDefaults();

  return {
    get: tmGetTheme,
    resolved: tmGetTheme,
    set: tmApplyTheme,
    cycle: tmToggleTheme,
    mountToggles: () => tmSyncThemeControls(tmGetTheme()),
    chartPalette,
    series,
    dataset,
    sliceDataset,
    applyChartDefaults,
    retheme,
  };
})();

function tmSkeleton(lines = 3) {
  return Array.from({ length: lines }, (_, i) => `<span class="tm-skeleton" style="width:${Math.max(35, 92 - i * 14)}%" aria-hidden="true"></span>`).join("");
}

function tmEmpty(title, body = "") {
  return `<div class="tm-empty" role="status"><strong>${escapeHtml(title)}</strong>${body ? `<span>${escapeHtml(body)}</span>` : ""}</div>`;
}

function tmErrorBox(title, body = "") {
  return `<div class="tm-error" role="alert"><strong>${escapeHtml(title)}</strong>${body ? `<span>${escapeHtml(body)}</span>` : ""}</div>`;
}

function tmUndoToast(message, undo, ms = 5000) {
  let el = document.getElementById("vm-toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "vm-toast";
    el.className = "toast";
    document.body.appendChild(el);
  }
  el.innerHTML = `<span>${escapeHtml(message)}</span>`;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "tm-toast-action";
  btn.textContent = "Undo";
  let done = false;
  btn.addEventListener("click", async () => {
    if (done) return;
    done = true;
    el.className = "toast";
    try { await undo(); } catch (e) { showToast(String(e.message || e), true); }
  });
  el.appendChild(btn);
  el.className = "toast show";
  clearTimeout(window.__vmToastTimer);
  window.__vmToastTimer = setTimeout(() => { el.className = "toast"; }, ms);
}

function tmPriorityBadge(p) {
  const key = String(p || "Medium").toLowerCase();
  const arrows = {
    highest: "M12 4l7 7M12 4L5 11M12 10l7 7M12 10l-7 7",
    high: "M12 6l7 7M12 6l-7 7",
    medium: "M5 9h14M5 15h14",
    low: "M12 18l7-7M12 18l-7-7",
    lowest: "M12 20l7-7M12 20l-7-7M12 14l7-7M12 14l-7-7",
  };
  return `<span class="tm-prio tm-prio-${escapeHtml(key)}"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><path d="${arrows[key] || arrows.medium}"/></svg>${escapeHtml(p || "Medium")}</span>`;
}

function tmStatusPill(label, category) {
  const cat = category || (/done|complete|closed|resolved/i.test(label) ? "done" : /block|issue|overdue|reject/i.test(label) ? "blocked" : /progress|review|doing/i.test(label) ? "progress" : "todo");
  const icon = {
    todo: '<circle cx="12" cy="12" r="8"/>',
    progress: '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 010 16z" fill="currentColor"/>',
    blocked: '<circle cx="12" cy="12" r="8"/><path d="M8 12h8"/>',
    done: '<circle cx="12" cy="12" r="8"/><path d="M8 12l3 3 5-6"/>',
  }[cat];
  return `<span class="tm-status tm-status-${cat}"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true">${icon}</svg>${escapeHtml(label)}</span>`;
}

function tmRoleBadge(role) {
  return `<span class="tm-role tm-role-${escapeHtml(role)}">${escapeHtml(String(role || "").replace("_", "-"))}</span>`;
}

function tmTogglePwEye(btn) {
  const wrap = btn && btn.closest ? btn.closest(".tm-pw-wrap") : null;
  const input = wrap ? wrap.querySelector("input") : null;
  if (!input) return;
  const show = input.type === "password";
  input.type = show ? "text" : "password";
  btn.setAttribute("aria-pressed", show ? "true" : "false");
  btn.title = show ? "Hide Password" : "Show Password";
  btn.innerHTML = show
    ? '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>'
    : '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
}
