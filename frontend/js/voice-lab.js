/* ==========================================================================
   frontend/js/voice-lab.js — Voice Lab & Calibration (admin, Phase 4)
   ASR model/vocabulary/LLM flag, calibration wizard (EER / FAR / FRR / DET),
   threshold proposal applied ONLY via PATCH /settings after explicit confirmation,
   drift dashboard. CSP-strict; charts re-theme on tm:themechange.
   ========================================================================== */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const esc = (s) => escapeHtml(s === null || s === undefined ? "" : String(s)).replace(/'/g, "&#39;");
  const pct = (v, d = 2) => (typeof v === "number" && Number.isFinite(v)) ? `${(v * 100).toFixed(d)}%` : "—";
  const num = (v, d = 4) => (typeof v === "number" && Number.isFinite(v)) ? v.toFixed(d) : "—";
  const CHARTS = {};
  let SELECTED_DATASET = "";
  let CURRENT_RUN = null;
  let POLL = null;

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
    if ((res.headers.get("content-type") || "").includes("application/json")) { try { data = await res.json(); } catch (_) {} }
    return { ok: res.ok, status: res.status, data };
  }
  function errText(r, fb) {
    const d = r && r.data && r.data.detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d) && d.length && d[0].msg) return d.map(x => x.msg).join("; ");
    return fb || `Request failed (${r ? r.status : "network"})`;
  }
  function setStatus(id, msg, isErr) {
    const el = $(id);
    if (!el) return;
    el.textContent = msg || "";
    el.classList.toggle("is-error", Boolean(isErr));
  }
  const pill = (ok, okText, badText) => ok ? tmStatusPill(okText, "done") : tmStatusPill(badText, "blocked");
  const kpi = (label, val, sub, cls) => `<div class="vl-kpi${cls ? " " + cls : ""}"><span class="vl-kpi-label">${esc(label)}</span><span class="vl-kpi-val">${esc(val)}</span>${sub ? `<span class="vl-kpi-sub">${esc(sub)}</span>` : ""}</div>`;

  /* ── ASR settings ──────────────────────────────────────────────────────── */
  function renderAsr(d) {
    const st = d.status || {};
    $("vl-asr-effective").textContent = `Active: ${st.effective_model || "base"} · ${st.device || "cpu"} / ${st.compute_type || "int8"}` +
      (st.live_model ? ` · live stream: ${st.live_model}` : "");
    $("vl-asr-models").innerHTML = `<div class="vl-table-wrap" tabindex="0" role="region" aria-label="Installed speech models"><table class="vl-table">
      <caption>Speech models</caption>
      <thead><tr><th scope="col">Model</th><th scope="col">Installed</th><th scope="col">Loaded</th><th scope="col">Notes</th></tr></thead>
      <tbody>${(st.models || []).map(m => `<tr>
        <th scope="row">${esc(m.size)}${m.is_config_default ? " (config default)" : ""}</th>
        <td>${pill(m.installed, "Installed", "Not installed")}</td>
        <td>${m.loaded ? tmStatusPill("Loaded", "done") : tmStatusPill("Lazy", "todo")}</td>
        <td>${m.last_error ? esc("Stepped down to the next best model: " + m.last_error) : (m.installed ? (m.load_ms ? esc(`Loaded in ${Math.round(m.load_ms)} ms`) : "Loads on first use") : (st.allow_model_download ? "Downloads automatically on first use" : "Copy the model into data/models/whisper to enable (offline)"))}</td>
      </tr>`).join("")}</tbody></table></div>`;
    const sel = $("vl-asr-model");
    sel.innerHTML = `<option value="">Config default (${esc(st.config_default || "base")})</option>` +
      (st.models || []).filter(m => m.allowed).map(m => `<option value="${esc(m.size)}">${esc(m.size)}${m.installed ? "" : " — not installed"}</option>`).join("");
    sel.value = d.selected_model || "";
    $("vl-extra-terms").value = (d.extra_terms || []).join("\n");
    const llm = d.llm || {};
    $("vl-llm-enabled").checked = Boolean(llm.enabled);
    $("vl-llm-info").textContent = `${llm.url || ""} · model ${llm.model || ""}${llm.url_is_loopback ? "" : " · URL is NOT loopback — refused"}${llm.override === null || llm.override === undefined ? " · following config default (" + (llm.config_default ? "on" : "off") + ")" : ""}`;
    const t = d.auto_terms || {};
    const chips = (arr) => (arr && arr.length) ? arr.map(x => `<span class="vl-chip">${esc(x)}</span>`).join("") : `<span class="vl-muted">None</span>`;
    $("vl-vocab-preview").innerHTML = `
      <p class="vl-label">Team names (automatic)</p><div class="vl-chips">${chips(t.team_names)}</div>
      <p class="vl-label">Project keys &amp; names (automatic)</p><div class="vl-chips">${chips([].concat(t.project_keys || [], t.project_names || []))}</div>
      <p class="vl-label">Effective vocabulary (${esc((d.effective_vocabulary || []).length)} terms)</p><div class="vl-chips">${chips(d.effective_vocabulary)}</div>
      <p class="vl-label">initial_prompt preview</p><pre class="vl-pre">${esc(d.initial_prompt_preview || "")}</pre>`;
  }

  async function loadAsr() {
    $("vl-asr-models").innerHTML = tmSkeleton(3);
    const r = await api("/voice-admin/asr");
    if (!r.ok) { $("vl-asr-models").innerHTML = tmErrorBox("Could not load speech settings", errText(r)); return; }
    renderAsr(r.data);
  }

  async function saveAsr(e) {
    e.preventDefault();
    const btn = $("vl-asr-save");
    btn.disabled = true;
    setStatus("vl-asr-status", "Saving…");
    const terms = $("vl-extra-terms").value.split("\n").map(s => s.trim()).filter(Boolean);
    const r = await api("/voice-admin/asr", { method: "PUT", json: {
      asr_model: $("vl-asr-model").value, extra_terms: terms, llm_enabled: $("vl-llm-enabled").checked } });
    btn.disabled = false;
    if (!r.ok) { setStatus("vl-asr-status", errText(r, "Could not save."), true); return; }
    renderAsr(r.data);
    setStatus("vl-asr-status", "Speech settings saved.");
    showToast("Speech settings saved");
  }

  async function testLlm() {
    setStatus("vl-asr-status", "Contacting the local LLM…");
    const r = await api("/voice-admin/llm/test", { method: "POST" });
    if (!r.ok) { setStatus("vl-asr-status", errText(r), true); return; }
    const d = r.data;
    setStatus("vl-asr-status", d.reachable
      ? `Local LLM reachable. Models: ${(d.models || []).join(", ") || "none"}${d.model_available ? "" : " — the configured model is not pulled yet"}.`
      : (d.detail || "Not reachable — the rule-based path will be used."), !d.reachable);
  }

  /* ── datasets / runs ───────────────────────────────────────────────────── */
  async function loadDatasets() {
    const box = $("vl-datasets");
    box.innerHTML = tmSkeleton(2);
    const r = await api("/voice-admin/datasets");
    if (!r.ok) { box.innerHTML = tmErrorBox("Could not list datasets", errText(r)); return; }
    const ds = r.data.datasets || [];
    if (!ds.length) {
      box.innerHTML = tmEmpty("No calibration datasets found",
        `Create folders under ${r.data.root || "data/eval"} laid out as ${r.data.layout || "<dataset>/<speaker>/*.wav"}. Recordings stay on this machine.`);
      $("vl-run").disabled = true;
      return;
    }
    box.innerHTML = `<div class="vl-field"><label class="field-label" for="vl-dataset">Dataset</label>
      <select class="input" id="vl-dataset">${ds.map(d => `<option value="${esc(d.name)}" ${d.usable ? "" : "disabled"}>${esc(d.name)} — ${esc(d.speakers)} speakers, ${esc(d.files)} files${d.usable ? "" : " (needs 2+ speakers)"}</option>`).join("")}</select></div>`;
    const sel = $("vl-dataset");
    const firstUsable = ds.find(d => d.usable);
    sel.value = firstUsable ? firstUsable.name : "";
    SELECTED_DATASET = sel.value;
    $("vl-run").disabled = !SELECTED_DATASET;
    sel.addEventListener("change", () => { SELECTED_DATASET = sel.value; $("vl-run").disabled = !SELECTED_DATASET; });
  }

  async function startRun() {
    if (!SELECTED_DATASET) return;
    $("vl-run").disabled = true;
    setStatus("vl-run-status", "Starting…");
    const r = await api("/voice-admin/calibration/runs", { method: "POST", json: { dataset: SELECTED_DATASET, kind: $("vl-kind").value } });
    if (!r.ok) { $("vl-run").disabled = false; setStatus("vl-run-status", errText(r, "Could not start the run."), true); return; }
    pollRun(r.data.id);
    loadRuns();
  }

  function pollRun(id) {
    clearTimeout(POLL);
    const started = Date.now();
    const tick = async () => {
      const r = await api(`/voice-admin/calibration/runs/${encodeURIComponent(id)}`);
      if (!r.ok) { setStatus("vl-run-status", errText(r), true); $("vl-run").disabled = false; return; }
      if (r.data.status === "running") {
        setStatus("vl-run-status", `Running… ${Math.round((Date.now() - started) / 1000)} s (extracting embeddings for every file).`);
        POLL = setTimeout(tick, 2000);
        return;
      }
      $("vl-run").disabled = !SELECTED_DATASET;
      if (r.data.status === "failed") setStatus("vl-run-status", `Run failed: ${r.data.error || "unknown error"}`, true);
      else setStatus("vl-run-status", "Run finished.");
      showRun(r.data);
      loadRuns();
    };
    tick();
  }

  async function loadRuns() {
    const box = $("vl-runs");
    const r = await api("/voice-admin/calibration/runs");
    if (!r.ok) { box.innerHTML = tmErrorBox("Could not load past runs", errText(r)); return; }
    if (!r.data.length) { box.innerHTML = tmEmpty("No runs yet", "Results of each calibration run are kept here for comparison."); return; }
    box.innerHTML = `<div class="vl-table-wrap" tabindex="0" role="region" aria-label="Past calibration runs"><table class="vl-table">
      <caption>Calibration runs</caption>
      <thead><tr><th scope="col">Started</th><th scope="col">Dataset</th><th scope="col">Kind</th><th scope="col">Status</th><th scope="col">EER</th><th scope="col">Accuracy</th><th scope="col"><span class="tm-sr-only">Open</span></th></tr></thead>
      <tbody>${r.data.map(run => {
        const s = run.summary || {};
        const stPill = run.status === "done" ? tmStatusPill("Done", "done") : run.status === "failed" ? tmStatusPill("Failed", "blocked") : tmStatusPill("Running", "progress");
        return `<tr><td>${esc(run.started_at ? new Date(run.started_at).toLocaleString() : "")}</td><td>${esc(run.dataset)}</td><td>${esc(run.kind)}</td>
          <td>${stPill}</td><td>${esc(pct(s.eer))}</td><td>${esc(pct(s.accuracy, 1))}</td>
          <td>${run.status !== "running" ? `<button type="button" class="btn btn-ghost btn-sm" data-run="${esc(run.id)}">View</button>` : ""}</td></tr>`;
      }).join("")}</tbody></table></div>`;
  }

  async function openRun(id) {
    const r = await api(`/voice-admin/calibration/runs/${encodeURIComponent(id)}`);
    if (r.ok) showRun(r.data);
  }

  function showRun(run) {
    CURRENT_RUN = run;
    const res = run.result || {};
    const cal = res.calibration;
    const ev = res.evaluation;
    if (run.status !== "done") {
      $("vl-results").innerHTML = tmErrorBox("Run failed", run.error || "No result");
      $("vl-charts").hidden = true;
      $("vl-proposal").innerHTML = "";
      return;
    }
    const tiles = [];
    if (cal) {
      tiles.push(kpi("EER", pct(cal.eer), `at threshold ${num(cal.eer_threshold)}`));
      tiles.push(kpi("minDCF", num(cal.min_dcf), `at threshold ${num(cal.min_dcf_threshold)}`));
      tiles.push(kpi("FAR @ target", pct(cal.far_at_target), `threshold ${num(cal.threshold_at_target_far)}`));
      tiles.push(kpi("FRR @ target", pct(cal.frr_at_target), "false rejects at that threshold"));
    }
    if (ev) {
      tiles.push(kpi("Top-1 accuracy", pct(ev.accuracy, 1), "at the current threshold"));
      tiles.push(kpi("Current FAR / FRR", `${pct(ev.far, 1)} / ${pct(ev.frr, 1)}`, "operating point today"));
    }
    $("vl-results").innerHTML = `<p class="vl-muted">Dataset <strong>${esc(run.dataset)}</strong> · ${esc(run.kind)} · finished ${esc(run.finished_at ? new Date(run.finished_at).toLocaleString() : "")}</p><div class="vl-kpis">${tiles.join("")}</div>`;
    if (cal && cal.curve) { $("vl-charts").hidden = false; drawCurve(cal); drawDet(cal); } else { $("vl-charts").hidden = true; }
    renderProposal(run.proposal);
  }

  /* ── charts ────────────────────────────────────────────────────────────── */
  function erf(x) {
    const s = x < 0 ? -1 : 1;
    x = Math.abs(x);
    const t = 1 / (1 + 0.3275911 * x);
    const y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-x * x);
    return s * y;
  }
  const normCdf = (z) => 0.5 * (1 + erf(z / Math.SQRT2));
  // probit of common DET tick probabilities
  const DET_TICKS = [[0.001, -3.0902], [0.005, -2.5758], [0.01, -2.3263], [0.02, -2.0537], [0.05, -1.6449], [0.1, -1.2816], [0.2, -0.8416], [0.4, -0.2533], [0.6, 0.2533], [0.8, 0.8416]];
  const detLabel = (v) => { const p = normCdf(v) * 100; return p < 1 ? `${p.toFixed(1)}%` : `${Math.round(p)}%`; };

  function destroy(key) { if (CHARTS[key]) { CHARTS[key].destroy(); delete CHARTS[key]; } }

  function drawCurve(cal) {
    if (typeof Chart === "undefined") return;
    destroy("curve");
    const th = cal.curve.thresholds || [];
    const far = (cal.curve.far || []).map((v, i) => ({ x: th[i], y: v * 100 }));
    const frr = (cal.curve.frr || []).map((v, i) => ({ x: th[i], y: v * 100 }));
    CHARTS.curve = new Chart($("vl-chart-curve"), {
      type: "line",
      data: { datasets: [
        TMTheme.dataset({ label: "FAR (false accepts) %", data: far, pointRadius: 2, tension: 0.15 }, 0, "line"),
        TMTheme.dataset({ label: "FRR (false rejects) %", data: frr, pointRadius: 2, tension: 0.15 }, 1, "line"),
      ] },
      options: {
        responsive: true, maintainAspectRatio: false, parsing: false,
        scales: {
          x: { type: "linear", title: { display: true, text: "Similarity threshold" } },
          y: { min: 0, max: 100, title: { display: true, text: "Error rate %" } },
        },
        plugins: { legend: { position: "bottom" }, tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${c.parsed.y.toFixed(2)}% @ ${c.parsed.x.toFixed(3)}` } } },
      },
    });
  }

  function drawDet(cal) {
    if (typeof Chart === "undefined") return;
    destroy("det");
    const pts = (cal.det || []).filter(p => p.far > 0 && p.far < 1 && p.frr > 0 && p.frr < 1).map(p => ({ x: p.x, y: p.y }));
    const diag = [{ x: -3.1, y: -3.1 }, { x: 1.0, y: 1.0 }];
    const ticks = (axis) => { axis.ticks = DET_TICKS.map(t => ({ value: t[1] })); };
    CHARTS.det = new Chart($("vl-chart-det"), {
      type: "line",
      data: { datasets: [
        TMTheme.dataset({ label: "DET (this dataset)", data: pts, pointRadius: 3, showLine: true }, 2, "line"),
        TMTheme.dataset({ label: "EER line (FAR = FRR)", data: diag, pointRadius: 0, fill: false }, 3, "line"),
      ] },
      options: {
        responsive: true, maintainAspectRatio: false, parsing: false,
        scales: {
          x: { type: "linear", min: -3.2, max: 1.0, afterBuildTicks: ticks, ticks: { callback: detLabel }, title: { display: true, text: "False accept rate (probit scale)" } },
          y: { type: "linear", min: -3.2, max: 1.0, afterBuildTicks: ticks, ticks: { callback: detLabel }, title: { display: true, text: "False reject rate (probit scale)" } },
        },
        plugins: { legend: { position: "bottom" }, tooltip: { callbacks: { label: (c) => `FAR ${detLabel(c.parsed.x)} · FRR ${detLabel(c.parsed.y)}` } } },
      },
    });
  }

  function drawDrift(users) {
    if (typeof Chart === "undefined") return;
    destroy("drift");
    if (!users.length) { $("vl-drift-chart-box").hidden = true; return; }
    $("vl-drift-chart-box").hidden = false;
    CHARTS.drift = new Chart($("vl-chart-drift"), {
      type: "bar",
      data: { labels: users.map(u => u.full_name), datasets: [
        TMTheme.dataset({ label: "Recent reject ratio %", data: users.map(u => Math.round((u.recent_reject_ratio || 0) * 1000) / 10) }, 4, "bar"),
      ] },
      options: { responsive: true, maintainAspectRatio: false, scales: { y: { min: 0, max: 100, title: { display: true, text: "%" } } },
                 plugins: { legend: { position: "bottom" } } },
    });
  }

  window.addEventListener("tm:themechange", () => {
    Object.values(CHARTS).forEach(c => { try { c.update("none"); } catch (_) {} });
  });

  /* ── proposal + apply (explicit confirmation → PATCH /settings) ────────── */
  function renderProposal(p) {
    const box = $("vl-proposal");
    if (!p) { box.innerHTML = tmEmpty("No threshold proposal", "Run a calibration (not evaluate-only) to get a proposal."); return; }
    const cur = p.current || {};
    box.innerHTML = `<div class="vl-proposal">
      <h4 class="vl-proposal-title">Proposed thresholds</h4>
      <div class="vl-table-wrap" tabindex="0" role="region" aria-label="Proposed versus current thresholds"><table class="vl-table">
        <thead><tr><th scope="col">Setting</th><th scope="col">Current</th><th scope="col">Proposed</th></tr></thead>
        <tbody>
          <tr><th scope="row">Accept threshold (similarity_threshold)</th><td>${esc(num(cur.similarity_threshold))}</td><td><strong>${esc(num(p.similarity_threshold))}</strong></td></tr>
          <tr><th scope="row">Step-up threshold (step_up_threshold)</th><td>${esc(num(cur.step_up_threshold))}</td><td><strong>${esc(num(p.step_up_threshold))}</strong></td></tr>
        </tbody></table></div>
      <p class="vl-muted">Expected on this dataset: FAR ${esc(pct(p.expected_far))}, FRR ${esc(pct(p.expected_frr))} (target FAR ${esc(pct(p.target_far, 1))}).</p>
      <p class="vl-muted">${esc(p.rationale || "")}</p>
      <div class="vl-actions"><button type="button" class="btn btn-primary" id="vl-apply">Apply via Settings…</button></div>
      <div class="vl-status" id="vl-apply-status" role="status" aria-live="polite"></div>
    </div>`;
    $("vl-apply").addEventListener("click", () => confirmApply(p));
  }

  let _dlgResolve = null;
  let _dlgReturn = null;
  function openDialog(bodyHtml) {
    $("vl-dialog-body").innerHTML = bodyHtml;
    _dlgReturn = document.activeElement;
    $("vl-dialog").hidden = false;
    setTimeout(() => $("vl-dialog-cancel").focus(), 0);
    return new Promise(res => { _dlgResolve = (v) => { $("vl-dialog").hidden = true; _dlgResolve = null; if (_dlgReturn && _dlgReturn.focus) _dlgReturn.focus(); res(v); }; });
  }
  function wireDialog() {
    const bd = $("vl-dialog");
    $("vl-dialog-ok").addEventListener("click", () => _dlgResolve && _dlgResolve(true));
    $("vl-dialog-cancel").addEventListener("click", () => _dlgResolve && _dlgResolve(false));
    bd.addEventListener("click", (e) => { if (e.target === bd && _dlgResolve) _dlgResolve(false); });
    bd.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); if (_dlgResolve) _dlgResolve(false); return; }
      if (e.key !== "Tab") return;
      const f = Array.from(bd.querySelectorAll("button, input, select, textarea")).filter(x => !x.disabled);
      const a = f[0], z = f[f.length - 1];
      if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); }
      else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
    });
  }

  async function confirmApply(p) {
    const ok = await openDialog(`<p>This changes live speaker-recognition decisions for everyone:</p>
      <ul class="vl-list"><li>Accept threshold → <strong>${esc(num(p.similarity_threshold))}</strong></li>
      <li>Step-up threshold → <strong>${esc(num(p.step_up_threshold))}</strong></li></ul>
      <p class="vl-muted">You may be asked to re-verify with your PIN or password. The change is audited.</p>`);
    if (!ok) return;
    setStatus("vl-apply-status", "Applying…");
    const r = await api("/settings", { method: "PATCH", json: { similarity_threshold: p.similarity_threshold, step_up_threshold: p.step_up_threshold } });
    if (!r.ok) { setStatus("vl-apply-status", errText(r, "Settings were not changed."), true); return; }
    setStatus("vl-apply-status", "Thresholds applied through Settings.");
    showToast("Thresholds applied");
    if (CURRENT_RUN && CURRENT_RUN.proposal) {
      CURRENT_RUN.proposal.current = { similarity_threshold: p.similarity_threshold, step_up_threshold: p.step_up_threshold };
    }
  }

  /* ── drift ─────────────────────────────────────────────────────────────── */
  async function loadDrift() {
    const box = $("vl-drift");
    box.innerHTML = tmSkeleton(4);
    $("vl-drift-kpis").innerHTML = "";
    const r = await api("/voice-admin/drift");
    if (!r.ok) { box.innerHTML = tmErrorBox("Could not load drift data", errText(r)); return; }
    const d = r.data;
    const t = d.totals || {};
    $("vl-drift-kpis").innerHTML = [
      kpi("Enrolled users", t.enrolled ?? 0),
      kpi("Need re-enrollment", t.needs_re_enrollment ?? 0, "", t.needs_re_enrollment ? "is-warn" : "is-ok"),
      kpi("High reject alerts", t.high_frr ?? 0, "", t.high_frr ? "is-bad" : "is-ok"),
      kpi("Model mismatch", t.model_mismatch ?? 0, "", t.model_mismatch ? "is-warn" : "is-ok"),
      kpi("Frozen templates", t.frozen ?? 0),
      kpi("Adaptations (30 d)", t.adaptations_30d ?? 0, d.drift_config && d.drift_config.adaptation_enabled ? "EMA adaptation on" : "EMA adaptation off"),
    ].join("");
    const users = d.users || [];
    drawDrift(users);
    if (!users.length) { box.innerHTML = tmEmpty("No enrolled voices yet", "Drift appears here once employees complete voice enrollment."); return; }
    box.innerHTML = `<div class="vl-table-wrap" tabindex="0" role="region" aria-label="Drift per user"><table class="vl-table">
      <caption>Drift per user</caption>
      <thead><tr><th scope="col">User</th><th scope="col">Department</th><th scope="col">Template</th><th scope="col">Model</th><th scope="col">Age</th><th scope="col">Recent rejects</th><th scope="col">Adaptations (30 d)</th><th scope="col">Action</th></tr></thead>
      <tbody>${users.map(u => `<tr>
        <th scope="row">${esc(u.full_name)}${u.voice_frozen ? " " + tmStatusPill("Frozen", "todo") : ""}</th>
        <td>${esc(u.department || "—")}</td>
        <td>v${esc(u.current_version)}</td>
        <td>${pill(!u.model_mismatch, "Current", "Mismatch")}</td>
        <td>${pill(!u.overdue_re_enrollment, "OK", "Overdue")}</td>
        <td>${u.high_frr_alert ? tmStatusPill(pct(u.recent_reject_ratio, 0) + " high", "blocked") : esc(pct(u.recent_reject_ratio, 0))}</td>
        <td>${esc(u.adaptations_30d)}</td>
        <td>${u.needs_re_enrollment ? tmStatusPill("Re-enroll", "blocked") : tmStatusPill("Healthy", "done")}</td>
      </tr>`).join("")}</tbody></table></div>`;
  }

  /* ── boot ──────────────────────────────────────────────────────────────── */
  async function boot() {
    const user = await TMShell.ready;
    if (!user) return;
    wireDialog();
    $("vl-asr-form").addEventListener("submit", saveAsr);
    $("vl-llm-test").addEventListener("click", testLlm);
    $("vl-run").addEventListener("click", startRun);
    $("vl-drift-refresh").addEventListener("click", loadDrift);
    $("vl-runs").addEventListener("click", (e) => { const b = e.target.closest("button[data-run]"); if (b) openRun(b.dataset.run); });
    $("vl-results").innerHTML = tmEmpty("No results yet", "Pick a dataset and run the wizard to see EER, FAR/FRR and DET curves.");
    loadAsr();
    loadDatasets();
    loadRuns();
    loadDrift();
  }
  boot();
})();
