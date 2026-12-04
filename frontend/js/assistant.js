/* ==========================================================================
   frontend/js/assistant.js — shared Ask-AI chatbot (every role, every page)
   A small toggle in the bottom-right corner opens a conversational panel.
   Self-mounts on any signed-in page; opt out with <body data-tm-no-assistant>.
   Backed by POST /analytics/ask-ai and /analytics/ask-ai-voice.
   ========================================================================== */
(function () {
  "use strict";

  const DEFAULT_CHIPS = [
    "What are my pending tasks?",
    "What is due today?",
    "Any blockers?",
    "What is overdue?",
  ];
  const DEFAULT_GREETING =
    "Hi! Ask me anything about your tasks, deadlines, blockers or completed work.";
  const SOURCE_LABELS = { task: "Task", meeting_summary: "Report", user: "Person", spoof_event: "Alert" };

  let rec = null, micStream = null, chunks = [], lastFocus = null, mounted = false, busy = false;

  const $ = (id) => document.getElementById(id);
  const esc = (s) => (typeof escapeHtml === "function" ? escapeHtml(s) : String(s == null ? "" : s));
  const toast = (m, bad) => { if (typeof showToast === "function") showToast(m, bad); };

  /* ── message bubbles ──────────────────────────────────────────────────── */
  function bubble(who, text) {
    const msgs = $("tm-asst-messages");
    if (!msgs) return null;
    const b = document.createElement("div");
    b.className = `tm-asst-msg ${who}`;
    b.textContent = text;
    msgs.appendChild(b);
    msgs.scrollTop = msgs.scrollHeight;
    return b;
  }

  function fillAnswer(el, d) {
    if (!el) return;
    el.textContent =
      (d.transcribed_question ? `Heard: "${d.transcribed_question}"\n\n` : "") +
      (d.answer || "No answer.");
    const srcs = (d.sources || []).filter((s) => s.title || s.employee || s.name);
    if (srcs.length) {
      const wrap = document.createElement("div");
      wrap.className = "tm-asst-srcs";
      wrap.innerHTML = srcs
        .map((s) => `<span class="badge badge-stone">${esc(SOURCE_LABELS[s.type] || s.type)}: ${esc(s.title || s.employee || s.name)}</span>`)
        .join("");
      el.appendChild(wrap);
    }
    const msgs = $("tm-asst-messages");
    if (msgs) msgs.scrollTop = msgs.scrollHeight;
  }

  /* ── typed questions ──────────────────────────────────────────────────── */
  async function send(preset) {
    if (busy) return;
    const input = $("tm-asst-input");
    const q = (preset || (input && input.value) || "").trim();
    if (!q) return toast("Type a question first", true);
    if (input) input.value = "";
    bubble("user", q);
    const pending = bubble("bot", "Thinking…");
    busy = true;
    const btn = $("tm-asst-send");
    if (btn) btn.disabled = true;
    try {
      const r = await apiFetch("/analytics/ask-ai", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: q }),
      });
      const d = await r.json().catch(() => ({}));
      fillAnswer(pending, r.ok ? d : { answer: d.detail || "Sorry, I could not answer that right now. Please try again." });
    } catch (_) {
      fillAnswer(pending, { answer: "Could not reach the server — please check your connection and try again." });
    } finally {
      busy = false;
      if (btn) btn.disabled = false;
    }
  }

  /* ── spoken questions ─────────────────────────────────────────────────── */
  async function startVoice() {
    try {
      micStream = typeof getPreferredMicStream === "function"
        ? await getPreferredMicStream()
        : await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (_) { return toast("Audio input access denied", true); }
    chunks = [];
    rec = new MediaRecorder(micStream);
    rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    rec.onstop = async () => {
      const pending = bubble("bot", "Transcribing…");
      const form = new FormData();
      form.append("file", new Blob(chunks, { type: "audio/webm" }), "ask.webm");
      const langEl = $("asr-lang");
      form.append("language_hint", langEl ? langEl.value : "auto");
      try {
        const r = await apiFetch("/analytics/ask-ai-voice", { method: "POST", body: form });
        const d = await r.json().catch(() => ({}));
        if (r.ok) {
          fillAnswer(pending, d);
          if (typeof speakPrompt === "function") speakPrompt(d.answer);
        } else {
          fillAnswer(pending, { answer: d.detail || "Sorry, I could not understand the voice question. Please try again or type it." });
        }
      } catch (_) {
        fillAnswer(pending, { answer: "Could not reach the server for the voice question." });
      }
    };
    rec.start(150);
    bubble("user", "🎙 Listening…");
    $("tm-asst-voice").hidden = true;
    $("tm-asst-voice-stop").hidden = false;
  }

  function stopVoice() {
    try { if (rec && rec.state !== "inactive") rec.stop(); } catch (_) {}
    try { if (micStream) micStream.getTracks().forEach((t) => t.stop()); } catch (_) {}
    rec = null; micStream = null;
    const v = $("tm-asst-voice"), vs = $("tm-asst-voice-stop");
    if (v) v.hidden = false;
    if (vs) vs.hidden = true;
  }

  /* ── open / close ─────────────────────────────────────────────────────── */
  function toggle(force) {
    const panel = $("tm-asst-panel"), btn = $("tm-asst-toggle");
    if (!panel) return;
    const open = typeof force === "boolean" ? force : !panel.classList.contains("open");
    panel.classList.toggle("open", open);
    panel.setAttribute("aria-hidden", String(!open));
    if (btn) {
      btn.setAttribute("aria-expanded", String(open));
      btn.setAttribute("aria-label", open ? "Close AI Assistant" : "Open AI Assistant");
      btn.classList.toggle("tm-asst-fab-open", open);
    }
    if (open) {
      lastFocus = document.activeElement;
      setTimeout(() => $("tm-asst-input")?.focus(), 40);
    } else {
      stopVoice();
      if (lastFocus && lastFocus.focus) lastFocus.focus();
    }
  }

  /* ── mount ────────────────────────────────────────────────────────────── */
  const ICON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" aria-hidden="true"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>`;

  function mount(opts) {
    if (mounted) return;
    const o = opts || {};
    const chips = Array.isArray(o.quickAsks) && o.quickAsks.length ? o.quickAsks : DEFAULT_CHIPS;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = "tm-asst-toggle";
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-controls", "tm-asst-panel");
    btn.setAttribute("aria-label", "Open AI Assistant");
    btn.title = o.title || "Ask-AI Assistant";
    btn.innerHTML = ICON;
    btn.onclick = () => toggle();
    document.body.appendChild(btn);

    const panel = document.createElement("aside");
    panel.id = "tm-asst-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", o.title || "Ask-AI Assistant");
    panel.setAttribute("aria-hidden", "true");
    panel.innerHTML = `
      <div class="tm-asst-head">
        <div class="tm-asst-title">${ICON}<span>${esc(o.title || "Ask-AI Assistant")}</span></div>
        <button type="button" class="tm-asst-close" id="tm-asst-close" aria-label="Close assistant">&#10005;</button>
      </div>
      <div class="tm-asst-messages" id="tm-asst-messages" role="log" aria-live="polite"></div>
      <div class="tm-asst-chips" id="tm-asst-chips"></div>
      <div class="tm-asst-foot">
        <input id="tm-asst-input" placeholder="Ask anything about your work…" aria-label="Your question"/>
        <button type="button" id="tm-asst-voice" title="Speak your question" aria-label="Speak your question">&#127908;</button>
        <button type="button" id="tm-asst-voice-stop" title="Stop recording" hidden>&#9632;</button>
        <button type="button" id="tm-asst-send">Send</button>
      </div>`;
    document.body.appendChild(panel);

    bubble("bot", o.greeting || DEFAULT_GREETING);

    $("tm-asst-chips").innerHTML = chips
      .map((q) => `<button type="button" data-q="${esc(q)}">${esc(q)}</button>`).join("");
    $("tm-asst-chips").onclick = (e) => {
      const b = e.target.closest("button[data-q]");
      if (b) send(b.dataset.q);
    };

    $("tm-asst-close").onclick = () => toggle(false);
    $("tm-asst-send").onclick = () => send();
    $("tm-asst-voice").onclick = startVoice;
    $("tm-asst-voice-stop").onclick = stopVoice;
    $("tm-asst-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); send(); }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && panel.classList.contains("open")) toggle(false);
    });

    mounted = true;
  }

  window.tmMountAssistant = mount;
  window.tmToggleAssistant = toggle;

  // Every signed-in page gets the chatbot. A page may pre-empt this by calling
  // tmMountAssistant() itself (to pass its own greeting/prompts), or opt out
  // entirely with <body data-tm-no-assistant>.
  function autoMount() {
    if (mounted || document.body.hasAttribute("data-tm-no-assistant")) return;
    if (typeof getToken === "function" && !getToken()) return;
    mount({});
  }
  function syncToastCollision() {
    const active = Boolean(document.querySelector(".toast.show"));
    document.body.classList.toggle("tm-asst-toast-active", active);
  }
  const toastObserver = new MutationObserver(syncToastCollision);
  const observeToasts = () => {
    toastObserver.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["class"],
    });
    syncToastCollision();
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      observeToasts();
      setTimeout(autoMount, 0);
    });
  } else {
    observeToasts();
    setTimeout(autoMount, 0);
  }
})();
