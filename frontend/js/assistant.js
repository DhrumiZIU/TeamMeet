/* ==========================================================================
   frontend/js/assistant.js — shared Ask-AI Assistant drawer
   One implementation for every role page. Injects a toggle into the topbar's
   .nav-actions (right side) and a dismissible right-side drawer.
   Backed by POST /analytics/ask-ai and /analytics/ask-ai-voice.
   ========================================================================== */
(function () {
  "use strict";

  const DEFAULT_CHIPS = [
    "Give me a team summary",
    "Who has the most pending tasks?",
    "Which tasks are due today?",
    "What is overdue?",
    "What is blocked?",
  ];
  const SOURCE_LABELS = { task: "Task", meeting_summary: "Report", user: "Person", spoof_event: "Alert" };

  let rec = null, micStream = null, chunks = [], lastFocus = null, mounted = false;

  const $ = (id) => document.getElementById(id);
  const esc = (s) => (typeof escapeHtml === "function" ? escapeHtml(s) : String(s == null ? "" : s));
  const toast = (m, bad) => { if (typeof showToast === "function") showToast(m, bad); };

  function render(d) {
    const box = $("tm-asst-answer");
    if (!box) return;
    box.hidden = false;
    $("tm-asst-answer-text").textContent =
      (d.transcribed_question ? `Heard: "${d.transcribed_question}"\n\n` : "") + (d.answer || "No answer.");
    $("tm-asst-sources").innerHTML = (d.sources || [])
      .filter((s) => s.title || s.employee || s.name)
      .map((s) => `<span class="badge badge-stone">${esc(SOURCE_LABELS[s.type] || s.type)}: ${esc(s.title || s.employee || s.name)}</span>`)
      .join("");
    box.scrollIntoView({ block: "nearest" });
  }

  async function ask() {
    const input = $("tm-asst-input");
    const q = (input.value || "").trim();
    if (!q) return toast("Type a question first", true);
    const btn = $("tm-asst-send");
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = "Thinking…";
    try {
      const r = await apiFetch("/analytics/ask-ai", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: q }),
      });
      const d = await r.json().catch(() => ({}));
      render(r.ok ? d : { answer: d.detail || "Sorry, I could not answer that right now. Please try again." });
    } catch (_) {
      render({ answer: "Could not reach the server. Please check your connection and try again." });
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  }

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
      const form = new FormData();
      form.append("file", new Blob(chunks, { type: "audio/webm" }), "ask.webm");
      const langEl = $("asr-lang");
      form.append("language_hint", langEl ? langEl.value : "auto");
      try {
        const r = await apiFetch("/analytics/ask-ai-voice", { method: "POST", body: form });
        const d = await r.json().catch(() => ({}));
        if (r.ok) { render(d); if (typeof speakPrompt === "function") speakPrompt(d.answer); }
        else render({ answer: d.detail || "Sorry, I could not understand the voice question. Please try again or type it." });
      } catch (_) {
        render({ answer: "Could not reach the server for the voice question." });
      }
    };
    rec.start(150);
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

  function toggle(force) {
    const panel = $("tm-asst-panel"), btn = $("tm-asst-toggle"), scrim = $("tm-asst-scrim");
    if (!panel) return;
    const open = typeof force === "boolean" ? force : !panel.classList.contains("open");
    panel.classList.toggle("open", open);
    panel.setAttribute("aria-hidden", String(!open));
    if (scrim) scrim.classList.toggle("show", open);
    if (btn) btn.setAttribute("aria-expanded", String(open));
    if (open) {
      lastFocus = document.activeElement;
      setTimeout(() => $("tm-asst-input")?.focus(), 40);
    } else {
      stopVoice();
      if (lastFocus && lastFocus.focus) lastFocus.focus();
    }
  }

  function mount(opts) {
    if (mounted) return;
    const o = opts || {};
    const chips = Array.isArray(o.quickAsks) && o.quickAsks.length ? o.quickAsks : DEFAULT_CHIPS;

    const host = document.querySelector(".shell-topbar .nav-actions");
    if (!host) return;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = "tm-asst-toggle";
    btn.className = "btn btn-dark btn-sm";
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-controls", "tm-asst-panel");
    btn.title = "Ask-AI Assistant";
    btn.innerHTML = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" aria-hidden="true"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg><span>Assistant</span>`;
    btn.onclick = () => toggle();
    host.appendChild(btn);

    const scrim = document.createElement("div");
    scrim.id = "tm-asst-scrim";
    scrim.onclick = () => toggle(false);
    document.body.appendChild(scrim);

    const panel = document.createElement("aside");
    panel.id = "tm-asst-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "Ask-AI Assistant");
    panel.setAttribute("aria-hidden", "true");
    panel.innerHTML = `
      <div class="tm-asst-head">
        <div>
          <strong>${esc(o.title || "Ask-AI Assistant")}</strong>
          <p>${esc(o.subtitle || "Ask about tasks, deadlines, blockers or a teammate — type or speak.")}</p>
        </div>
        <button type="button" class="tm-asst-close" id="tm-asst-close" aria-label="Close assistant">&#10005;</button>
      </div>
      <div class="tm-asst-body">
        <div id="tm-asst-answer" hidden>
          <pre id="tm-asst-answer-text"></pre>
          <div id="tm-asst-sources"></div>
        </div>
        <div class="tm-asst-chips" id="tm-asst-chips"></div>
      </div>
      <div class="tm-asst-foot">
        <input class="input" id="tm-asst-input" placeholder="Ask anything…" aria-label="Your question"/>
        <button class="btn btn-primary btn-sm" id="tm-asst-send">Ask</button>
        <button class="btn btn-orange btn-sm" id="tm-asst-voice" title="Speak your question">Speak</button>
        <button class="btn btn-amber btn-sm" id="tm-asst-voice-stop" hidden>Stop</button>
      </div>`;
    document.body.appendChild(panel);

    $("tm-asst-chips").innerHTML = chips
      .map((q) => `<button type="button" class="btn btn-ghost btn-sm" data-q="${esc(q)}">${esc(q)}</button>`).join("");
    $("tm-asst-chips").onclick = (e) => {
      const b = e.target.closest("button[data-q]");
      if (!b) return;
      $("tm-asst-input").value = b.dataset.q;
      ask();
    };

    $("tm-asst-close").onclick = () => toggle(false);
    $("tm-asst-send").onclick = ask;
    $("tm-asst-voice").onclick = startVoice;
    $("tm-asst-voice-stop").onclick = stopVoice;
    $("tm-asst-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); ask(); }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && panel.classList.contains("open")) toggle(false);
    });

    mounted = true;
  }

  window.tmMountAssistant = mount;
  window.tmToggleAssistant = toggle;
})();
