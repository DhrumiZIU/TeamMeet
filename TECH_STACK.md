# TaskMeet (Copy_app) — Technology & Architecture Stack

**100% Free, Open-Source & Local-First.** This workspace runs entirely on local hardware with zero paid APIs, zero external CDNs, and zero external issue-tracker dependencies (all project tracking, workflows, and sprint boards are native to TaskMeet).

---

## Stack at a Glance

| Layer | Technology (Verified in Workspace) |
|---|---|
| **Backend & API** | Python 3.11, FastAPI `0.115.0`, Uvicorn `0.30.6`, REST + WebSocket (`/live`), SlowAPI `0.1.10`, Pydantic `2.14.4` / Pydantic-Settings `2.16.3` |
| **Database & Migrations** | SQLite (`data/voicemanager.db`), SQLAlchemy Async `2.1.9`, aiosqlite `0.22.1`, Alembic `1.20.1` |
| **Authentication & Security** | Passlib `1.9.5` + Argon2id (`argon2-cffi 25.1.0`) + Bcrypt `4.0.1` (transparent rehash), `common_passwords.txt.gz` breach check, python-jose JWT `3.5.0`, MultiFernet key rotation, HMAC-SHA256 chained audit log, PyOTP `2.12.2`, progressive lockout & `/auth/step-up` |
| **Voice AI & ASR** | Faster-Whisper `1.2.1` (`Careful Listening` multi-pass + vocab prompting), SpeechBrain `1.1.2` (`ECAPA-TDNN` 192-d), PyTorch `2.15.0`, Torchaudio `2.11.1`, Silero VAD `6.3`, Live Mic Quality Coach |
| **Audio & Matching Pipeline** | NumPy `1.26.4`, SciPy `1.17.1`, Librosa `0.11.0`, SoundFile `0.14.0`, NoiseReduce `3.0.3`, ImageIO-FFmpeg `0.8.2`, ONNX Runtime `1.32.0`, AS-Norm cohort scoring, fast turn-isolated live `/live` conversational matching |
| **Frontend UI** | Vanilla HTML5, CSS3 (`theme.css` Obsidian/Terracotta Dark & Light theme + modular page CSS), Vanilla JS (`api.js`, `shell.js`, `profile_settings.js`), vendored `Chart.js 4.4.4` |
| **Browser Audio & UX APIs** | Web Audio `AudioContext` (live mic SNR/clipping coach + `/live` PCM stream via single-use `/live/ticket`), `MediaRecorder`, `WebSocket`, Web Speech `window.speechSynthesis`, Command Palette (`Cmd+K`/`Ctrl+K`), Per-Page Spotlight Tours |
| **Reports & Integrations** | OpenPyXL `3.1.5` (Timesheet + 6-sheet Excel), Pure-Python PDF meeting minutes generator, Microsoft Teams templates & SSRF-guarded webhooks (`outbound.py`), optional loopback-only Ollama LLM fallback |
| **Operations & Governance** | Security Center (`security.html`), feature flags, Fernet backup verify/download/restore-to-staging, consent policy versioning, DPDP data-subject export, company holiday calendar, session & lockout controls, CSV/JSON signed audit export |
| **Testing** | Pytest `9.2.0`, pytest-asyncio `1.5.0`, HTTPX `0.29.0` (comprehensive unit, security boundary & integration suites) |

---

## 1. Backend Framework & API Surface

- **FastAPI (`0.115.0`) + Uvicorn (`0.30.6`)**: Asynchronous REST endpoints and real-time duplex WebSocket (`/live` with single-use `/live/ticket`) server on `http://127.0.0.1:8000` via [run_local.sh](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/run_local.sh).
- **Modular Routers** under [app/api](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api):
  - Authentication, registration, sessions & step-up: [auth.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/auth.py), [enroll.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/enroll.py), [challenge.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/challenge.py)
  - Speaker identification & live meeting streaming: [identify.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/identify.py), [live.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/live.py)
  - Meetings history, diarized editable transcripts & human-in-the-loop review: [meetings.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/meetings.py)
  - Local Projects & Sprints (boards, backlog, sprints, timeline, agile charts, saved filters, workflows, automation rules, Teams templates): [workspace.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/workspace.py)
  - Self-service Focus, Timer, Timesheets, Leave Requests/Approvals & OKRs: [mywork.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/mywork.py)
  - Voice Lab (ASR config, custom vocabulary, EER/FAR/FRR calibration, drift health, Mic Quality Coach): [voice_admin.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/voice_admin.py)
  - Local sprint board, task workflow, daily summaries, Ask-AI, and report exports: [tasks.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/tasks.py)
  - Role-scoped user management (`PATCH`/`DELETE`), voice drift control, analytics & misidentification logs: [users.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/users.py), [analytics.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/analytics.py)
  - Security Center & Admin Ops (health diagnostics, feature flags, encrypted snapshots + restore-to-staging, company holidays, leave balances, active sessions/lockouts, RBAC matrix, breach incidents, consent versioning, CSV/JSON audit export, DPDP DSR export): [security_admin.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/security_admin.py), [admin_ops.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/admin_ops.py)
  - System health, thresholds, notifications, privacy DPDP export/withdrawal, Teams webhook config: [health.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/health.py), [settings.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/settings.py), [audit.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/audit.py), [notifications.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/notifications.py), [privacy.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/privacy.py), [integrations.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/integrations.py)
- **Middleware**: `TrustedHostMiddleware`, `biometric_middleware` (probing rate limit + non-admin score minimization), security headers, SlowAPI rate limiting, and WebSocket frame/rate guards configured in [config/config.json](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/config/config.json).

---

## 2. Database & Persistence

- **SQLite (`data/voicemanager.db`) + SQLAlchemy Async (`2.1.9`) + aiosqlite (`0.22.1`)**: Defined across [app/db/models.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/models.py), [app/db/models_people.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/models_people.py), [app/db/models_meetings.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/models_meetings.py), [app/db/models_workspace.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/models_workspace.py), [app/db/models_security.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/models_security.py), and [app/db/session.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/session.py).
- **Alembic (`1.20.1`)**: Schema migrations in [app/db/migrations](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/db/migrations).
- **Stores**: Users, RBAC roles, encrypted 192-d speaker embeddings & versioned template history, projects/sprints/workflows/filters/automation rules, meetings/segments/review proposals, time entries/leave requests/OKRs/holidays, consent policies, login events, breach incidents, scheduled jobs, and HMAC-SHA256 hash-chained audit logs.
- **Biometric Privacy**: Raw enrollment and meeting audio is processed strictly in memory and never persisted permanently.

---

## 3. Speech Recognition, Speaker ID & Multilingual AI

- **SpeechBrain ECAPA-TDNN (`speechbrain/spkrec-ecapa-voxceleb`) + PyTorch / Torchaudio**: Extracts 192-dimensional voiceprint embeddings ([app/core/embedding](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/embedding)) with `split_consistency` temporal stability checks.
- **Fast Live Conversational Turn Matching & Diarization** ([app/core/live](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/live), [app/core/matching](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/matching)):
  - Live WebSocket `/live` evaluates audio in ~1.15s with pause-boundary turn isolation (`_extract_latest_turn_audio`), AS-Norm cohort normalization (`top_k=15`), high-confidence instant lock in `SlidingWindowVoter`, and phrase-level fallback attribution.
  - Strictly preserves gated 1:1 / security thresholds in `decide_identification` / `decide_verification`, while `decide_conversational_speaker` prevents legitimate live speakers from dropping into Unknown Speaker under laptop/headset mic acoustics.
  - Agglomerative clustering diarization (`diarization.py`) labels multi-speaker recordings without external HuggingFace gated models.
- **Faster-Whisper `1.2.1` ("Careful Listening")** ([app/services/whisper_service.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/services/whisper_service.py)):
  - Offline CPU `int8` transcription and translation for **English (`en`), Hindi (`hi`), and Gujarati (`gu`) → English**, with custom domain vocabulary.
  - Models, worst → best accuracy: `tiny` · `base` · `small` · `medium` · `distil-large-v3` (English only) · **`large-v3-turbo` (default)** · `large-v3`. All are free CTranslate2 conversions of OpenAI Whisper's MIT weights, fetched through faster-whisper's own registry; a model that is missing or fails to load steps DOWN the ladder rather than dropping straight to the default.
  - Measured on synthesised stand-up speech (`say` → 16 kHz mono, 84 reference words): `base` **91.7 %** word accuracy, `small` **95.2 %**, `large-v3-turbo` **97.6 %**. With the team-name vocabulary applied, employee names and project terms transcribe exactly ("PREA" → "Priya", "argon 2" → "Argon2"), which is what makes auto-assignment land on the right person.
  - The low-latency `/live` stream uses the lighter `asr.live_model` (`small` by default) so a ~0.35 s cadence keeps up on CPU; the final meeting pass uses the accurate default. Hindi/Gujarati never run on an English-only model.
- **Multilingual Intent Filtering & Formal Work Summarizer** ([app/services/task_intent.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/services/task_intent.py), [app/services/work_summarizer.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/services/work_summarizer.py), [app/services/ask_ai.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/services/ask_ai.py)):
  - Filters casual greetings, farewells, thanks, laughter (`hi`, `bye`, `thank you`, `ha ha`, `lol`, `namaste`, `dhanyavaad`, `shukriya`, `kem cho`, `avjo`, `aabhar`), and filler so only genuine actionable work becomes tasks.
  - Sensitive detection across English, Hindi (Devanagari + Hinglish), and Gujarati (Gujarati script + Gujlish), rewriting task titles and summaries into crisp professional business English.
  - Optional **Ollama** (`llama3.2:1b`) enhancement restricted strictly to loopback endpoints (`127.0.0.1` / `::1` / `localhost`).

---

## 4. Security, Privacy & Governance

- **Password & Auth Security**: Argon2id + Bcrypt transparent rehash, `common_passwords.txt.gz` breach blocking, progressive exponential lockout, `/auth/step-up`, per-device `/auth/sessions` revoke, and offline TOTP 2FA / PIN fallback ([app/core/security/auth.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/security/auth.py)).
- **Encryption & Key Rotation**: MultiFernet encryption at rest ([crypto.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/security/crypto.py)) with zero-downtime key rotation via [scripts/rotate_key.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/scripts/rotate_key.py), outbound Teams SSRF allowlist ([outbound.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/security/outbound.py)), and safe DB merge tooling ([scripts/merge_db.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/scripts/merge_db.py)).
- **Audit Chain, Governance & Backups**: HMAC-SHA256 hash-chained audit verification + CSV/JSON exports ([audit.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/core/security/audit.py)), background scheduled integrity/retention jobs ([scheduled_jobs.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/services/scheduled_jobs.py)), DPDP data export/withdrawal ([privacy.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/privacy.py), [admin_ops.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/app/api/admin_ops.py)), and Fernet-encrypted backups with verify & restore-to-staging ([scripts/backup.py](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/scripts/backup.py)).

---

## 5. Frontend Design System & Workspaces

All UI pages share [theme.css](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/css/theme.css), [api.js](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/js/api.js), [shell.js](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/js/shell.js), [profile_settings.js](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/js/profile_settings.js), and vendored [Chart.js 4.4.4](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/vendor/chart.umd.min.js) with **zero Node build step** and **zero external CDNs**.

- **Copy_app 5-Swatch Visual Palette**:
  - Obsidian Matte Black `#141416` · Pure White `#FFFFFF` · Plum Charcoal Slate `#533F4D` · Burnt Terracotta `#A3492F` · Warm Tangerine Coral `#EE7C53`
  - Synchronized **Dark & Light Themes** (`Shift+T` / topbar pill), `Quick Jump` command palette (`Cmd+K`/`Ctrl+K`), and responsive per-page modules:
- **Pages**:
  - **Login & Landing**: [frontend/index.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/index.html)
  - **First-Login Enrollment + Mic Coach**: [frontend/pages/enroll.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/enroll.html) + [quality-coach.js](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/js/quality-coach.js)
  - **Employee Workspace**: [frontend/pages/dashboard.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/dashboard.html)
  - **Manager / Sub-Manager Hub**: [frontend/pages/manager.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/manager.html)
  - **Admin Control Center**: [frontend/pages/admin.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/admin.html)
  - **My Work, Timer, Leave & OKRs**: [frontend/pages/mywork.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/mywork.html)
  - **Local Projects & Sprints Workspace**: [frontend/pages/workspace.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/workspace.html)
  - **Meetings & Review**: [frontend/pages/meetings.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/meetings.html)
  - **Voice Lab & Calibration**: [frontend/pages/voice-lab.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/voice-lab.html)
  - **Security Center**: [frontend/pages/security.html](file:///Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy/frontend/pages/security.html)

---

## 6. Running & Verification

```bash
cd /Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet_copy
./run_local.sh   # http://127.0.0.1:8000
```

Run tests sequentially per integration file (each sets its own `VM_DATABASE_URL`):

```bash
venv/bin/python -m pytest tests/unit/ -q
for f in tests/integration/test_*.py; do venv/bin/python -m pytest "$f" -q; done
```
