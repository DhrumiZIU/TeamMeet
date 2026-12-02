/* ==========================================================================
   frontend/js/quality-coach.js — Enrollment quality coach (Phase 4)

   Mounts into every [data-tm-quality-coach] element (or TMQualityCoach.mount(el)).
   • Live meter (WebAudio AnalyserNode): RMS dBFS, peak dBFS, clipping %, estimated
     noise floor → estimated SNR, with plain-language tips (aria-live).
   • Optional 5-second sample check → POST /voice-admin/quality-check (SNR, clipping,
     speech seconds, bandwidth, score + tips). The recording lives only in memory
     for that one request; nothing is stored client- or server-side.
   CSP-safe: no inline handlers/styles; injects /css/pages/enroll-coach.css once.
   Only global: window.TMQualityCoach.
   ========================================================================== */
(function () {
  "use strict";
  if (window.TMQualityCoach) return;

  const CSS_HREF = "/css/pages/enroll-coach.css";
  const CLIP = 0.98;
  const HISTORY = 60;          // ~6 s of 100 ms frames
  const esc = (s) => (typeof escapeHtml === "function" ? escapeHtml(s) : String(s)).replace(/'/g, "&#39;");
  const color = (name, fb) => (typeof tmColor === "function" ? tmColor(name, fb) : fb);
  const colorA = (name, a, fb) => (typeof tmColorA === "function" ? tmColorA(name, a) : fb);
  let seq = 0;

  function ensureCss() {
    if (document.querySelector("link[data-tm-qc-css]") || document.querySelector(`link[href^="${CSS_HREF}"]`)) return;
    const l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = CSS_HREF;
    l.setAttribute("data-tm-qc-css", "");
    document.head.appendChild(l);
  }

  const dB = (x) => 20 * Math.log10(Math.max(x, 1e-6));
  const clampPct = (v, lo, hi) => Math.max(0, Math.min(100, ((v - lo) / (hi - lo)) * 100));
  function percentile(arr, p) {
    if (!arr.length) return -100;
    const s = arr.slice().sort((a, b) => a - b);
    return s[Math.min(s.length - 1, Math.max(0, Math.round((p / 100) * (s.length - 1))))];
  }

  function meterRow(n, key, label) {
    return `<div class="tm-qc-row">
      <span class="tm-qc-label" id="tm-qc-${n}-${key}-l">${esc(label)}</span>
      <div class="tm-qc-meter" role="meter" aria-labelledby="tm-qc-${n}-${key}-l" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" aria-valuetext="No signal" data-meter="${key}">
        <span class="tm-qc-fill" data-w="0"></span>
      </div>
      <span class="tm-qc-val" data-val="${key}">—</span>
    </div>`;
  }

  function mount(root) {
    if (!root || root.__tmQc) return;
    root.__tmQc = true;
    ensureCss();
    const n = ++seq;
    root.classList.add("tm-qc");
    root.innerHTML = `
      <div class="tm-qc-head">
        <h3 class="tm-qc-title">Microphone check</h3>
        <p class="tm-qc-sub">Speak normally for a few seconds. Nothing is recorded or uploaded by the live meter.</p>
      </div>
      <div class="tm-qc-controls">
        <button type="button" class="btn btn-primary btn-sm" data-qc="start">Start mic check</button>
        <button type="button" class="btn btn-ghost btn-sm" data-qc="stop" disabled>Stop</button>
        <button type="button" class="btn btn-ghost btn-sm" data-qc="sample">Check a 5-second sample</button>
      </div>
      <canvas class="tm-qc-canvas" width="640" height="64" aria-hidden="true"></canvas>
      <div class="tm-qc-meters">
        ${meterRow(n, "level", "Speech level")}
        ${meterRow(n, "peak", "Peak")}
        ${meterRow(n, "clip", "Clipping")}
        ${meterRow(n, "snr", "Est. SNR")}
      </div>
      <p class="tm-qc-tip" role="status" aria-live="polite" data-qc-tip>Press “Start mic check” to see live levels.</p>
      <div class="tm-qc-result" aria-live="polite" data-qc-result></div>`;

    const q = (sel) => root.querySelector(sel);
    const btnStart = q('[data-qc="start"]');
    const btnStop = q('[data-qc="stop"]');
    const btnSample = q('[data-qc="sample"]');
    const canvas = q(".tm-qc-canvas");
    const tipEl = q("[data-qc-tip]");
    const resultEl = q("[data-qc-result]");
    const st = { stream: null, ctx: null, an: null, timer: null, buf: null, rms: [], peaks: [], clips: [], samples: [], lastTip: "", silentFrames: 0 };

    function setMeter(key, pct, text) {
      const m = q(`[data-meter="${key}"]`);
      if (!m) return;
      const v = Math.round(pct);
      m.setAttribute("aria-valuenow", String(v));
      m.setAttribute("aria-valuetext", text);
      const f = m.querySelector(".tm-qc-fill");
      if (f.getAttribute("data-w") !== String(v)) f.setAttribute("data-w", String(v));
      m.dataset.state = key === "clip" ? (pct > 20 ? "bad" : "ok") : "";
      const valEl = q(`[data-val="${key}"]`);
      if (valEl) valEl.textContent = text;
    }

    function setTip(kind, text) {
      if (kind === st.lastTip) return;   // announce changes only (aria-live)
      st.lastTip = kind;
      tipEl.textContent = text;
      tipEl.dataset.kind = kind;
    }

    function draw() {
      const g = canvas.getContext("2d");
      if (!g) return;
      const w = canvas.width, h = canvas.height;
      g.clearRect(0, 0, w, h);
      g.fillStyle = color("--tm-surface-2", "Canvas");
      g.fillRect(0, 0, w, h);
      // target band (-30 … -12 dBFS)
      const y = (db) => h - (clampPct(db, -70, 0) / 100) * h;
      g.fillStyle = colorA("--tm-success", 0.18, "transparent");
      g.fillRect(0, y(-12), w, y(-30) - y(-12));
      const bw = w / HISTORY;
      st.rms.forEach((v, i) => {
        g.fillStyle = st.clips[i] > 0 ? color("--tm-danger", "CanvasText") : color("--tm-primary", "CanvasText");
        const top = y(v);
        g.fillRect(i * bw + 1, top, Math.max(1, bw - 2), h - top);
      });
      g.strokeStyle = color("--tm-border-strong", "GrayText");
      g.lineWidth = 1;
      g.strokeRect(0.5, 0.5, w - 1, h - 1);
    }

    function analyse() {
      if (!st.an) return;
      st.an.getFloatTimeDomainData(st.buf);
      let sum = 0, peak = 0, clipped = 0;
      for (let i = 0; i < st.buf.length; i++) {
        const a = Math.abs(st.buf[i]);
        sum += st.buf[i] * st.buf[i];
        if (a > peak) peak = a;
        if (a >= CLIP) clipped++;
      }
      const rmsDb = dB(Math.sqrt(sum / st.buf.length));
      st.rms.push(rmsDb); st.peaks.push(dB(peak)); st.clips.push(clipped); st.samples.push(st.buf.length);
      if (st.rms.length > HISTORY) { st.rms.shift(); st.peaks.shift(); st.clips.shift(); st.samples.shift(); }
      const recent = st.rms.slice(-30);
      const speech = percentile(recent, 90);
      const floor = percentile(st.rms, 10);
      const snr = Math.max(0, speech - floor);
      const peakDb = Math.max(...st.peaks.slice(-10));
      const clipPct = (st.clips.slice(-30).reduce((a, b) => a + b, 0) / Math.max(1, st.samples.slice(-30).reduce((a, b) => a + b, 0))) * 100;
      setMeter("level", clampPct(speech, -70, 0), `${speech.toFixed(0)} dBFS`);
      setMeter("peak", clampPct(peakDb, -70, 0), `${peakDb.toFixed(1)} dBFS`);
      setMeter("clip", Math.min(100, clipPct * 20), `${clipPct.toFixed(2)} %`);
      setMeter("snr", clampPct(snr, 0, 40), `${snr.toFixed(0)} dB`);
      st.silentFrames = rmsDb < -62 ? st.silentFrames + 1 : 0;
      if (st.rms.length < 15) setTip("warm", "Listening… keep speaking normally.");
      else if (st.silentFrames > 20) setTip("silent", "We can’t hear anything — check that the right microphone is selected and not muted.");
      else if (clipPct > 0.3 || peakDb > -0.5) setTip("loud", "Too loud — the sound is clipping. Move back a little or lower the microphone level.");
      else if (speech < -40) setTip("quiet", "A bit quiet — move closer to the microphone or speak up slightly.");
      else if (snr < 15) setTip("noisy", "Background noise is high — close the door, switch off fans, or move somewhere quieter.");
      else setTip("good", "Sounds good — clear speech at a healthy level. You’re ready to record.");
      draw();
    }

    async function getStream() {
      if (typeof getPreferredMicStream === "function") return getPreferredMicStream();
      return navigator.mediaDevices.getUserMedia({ audio: true });
    }

    async function start() {
      if (st.stream) return true;
      if (!navigator.mediaDevices || !window.AudioContext) {
        setTip("unsupported", "This browser cannot access the microphone here. Use a recent Chrome, Edge or Firefox over localhost.");
        return false;
      }
      try {
        st.stream = await getStream();
      } catch (e) {
        setTip("denied", "Microphone access was blocked. Allow the microphone for this site and try again.");
        return false;
      }
      st.ctx = new AudioContext();
      const src = st.ctx.createMediaStreamSource(st.stream);
      st.an = st.ctx.createAnalyser();
      st.an.fftSize = 2048;
      st.buf = new Float32Array(st.an.fftSize);
      src.connect(st.an);
      st.rms = []; st.peaks = []; st.clips = []; st.samples = []; st.lastTip = ""; st.silentFrames = 0;
      st.timer = setInterval(analyse, 100);
      btnStart.disabled = true;
      btnStop.disabled = false;
      return true;
    }

    function stop() {
      clearInterval(st.timer);
      st.timer = null;
      if (st.stream) st.stream.getTracks().forEach(t => t.stop());
      if (st.ctx) st.ctx.close().catch(() => {});
      st.stream = null; st.ctx = null; st.an = null;
      btnStart.disabled = false;
      btnStop.disabled = true;
      setTip("stopped", "Mic check stopped.");
    }

    function pickMime() {
      const opts = [["audio/webm;codecs=opus", "webm"], ["audio/webm", "webm"], ["audio/ogg;codecs=opus", "ogg"], ["audio/ogg", "ogg"], ["audio/mp4", "m4a"]];
      if (typeof MediaRecorder === "undefined") return null;
      return opts.find(o => MediaRecorder.isTypeSupported(o[0])) || null;
    }

    function renderResult(d) {
      const verdict = { good: ["Good sample", "done"], fair: ["Usable, could be better", "progress"], poor: ["Please re-record", "blocked"] }[d.verdict] || ["Checked", "todo"];
      const pill = typeof tmStatusPill === "function" ? tmStatusPill(verdict[0], verdict[1]) : esc(verdict[0]);
      resultEl.innerHTML = `<div class="tm-qc-card">
        <div class="tm-qc-card-head"><strong>Sample check</strong> ${pill} <span class="tm-qc-score">Score ${esc(Math.round(d.score))}/100</span></div>
        <dl class="tm-qc-dl">
          <div><dt>SNR</dt><dd>${esc(Number(d.snr_db).toFixed(1))} dB <span class="tm-qc-target">(target ≥ ${esc(d.targets ? d.targets.min_snr_db : 8)})</span></dd></div>
          <div><dt>Clipping</dt><dd>${esc(Number(d.clipping_pct).toFixed(2))} %</dd></div>
          <div><dt>Speech</dt><dd>${esc(Number(d.speech_seconds).toFixed(1))} s of ${esc(Number(d.total_seconds).toFixed(1))} s</dd></div>
          <div><dt>Bandwidth</dt><dd>${esc(Math.round(d.bandwidth_hz))} Hz</dd></div>
        </dl>
        <ul class="tm-qc-tips">${(d.tips || []).map(t => `<li>${esc(t)}</li>`).join("")}</ul>
      </div>`;
    }

    async function sample() {
      const mime = pickMime();
      if (!mime) { resultEl.textContent = "This browser cannot record a sample. The live meter still works."; return; }
      const wasRunning = Boolean(st.stream);
      if (!(await start())) return;
      btnSample.disabled = true;
      const chunks = [];
      let rec;
      try { rec = new MediaRecorder(st.stream, { mimeType: mime[0] }); } catch (_) { rec = new MediaRecorder(st.stream); }
      rec.addEventListener("dataavailable", (e) => { if (e.data && e.data.size) chunks.push(e.data); });
      const done = new Promise(res => rec.addEventListener("stop", res, { once: true }));
      rec.start();
      for (let s = 5; s > 0; s--) {
        resultEl.textContent = `Recording… ${s}`;
        await new Promise(r => setTimeout(r, 1000));
      }
      rec.stop();
      await done;
      if (!wasRunning) stop();
      resultEl.textContent = "Checking the sample…";
      let blob = new Blob(chunks, { type: mime[0].split(";")[0] });
      const fd = new FormData();
      fd.append("file", blob, `sample.${mime[1]}`);
      blob = null;
      chunks.length = 0;
      try {
        const r = await apiFetch("/voice-admin/quality-check", { method: "POST", body: fd });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) resultEl.textContent = (d && typeof d.detail === "string") ? d.detail : `Check failed (${r.status}).`;
        else renderResult(d);
      } catch (e) {
        resultEl.textContent = "Could not check the sample right now.";
      } finally {
        btnSample.disabled = false;
      }
    }

    btnStart.addEventListener("click", start);
    btnStop.addEventListener("click", stop);
    btnSample.addEventListener("click", sample);
    window.addEventListener("tm:themechange", draw);
    window.addEventListener("pagehide", () => { if (st.stream) stop(); });
    draw();
  }

  function mountAll() { document.querySelectorAll("[data-tm-quality-coach]").forEach(mount); }
  window.TMQualityCoach = { mount, mountAll };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mountAll);
  else mountAll();
})();
