# TaskMeet

**Production-grade, 100% free, voice-only speaker identification and verification system for employee management.**

> **All Core Phases Complete (Phases 1–6)** — Auth & RBAC, Audio Pipeline, ECAPA-TDNN + AS-Norm, Challenge-Response Liveness, Replay & Anti-Spoofing (acoustic + optional local AASIST ONNX), Live WebSocket Streaming & Agglomerative Multi-Speaker Diarization, Voice Drift EMA/Rollback, Attendance Check-In/Out & Overrides, Offline Chart.js Analytics, Ask-AI (Text & Voice), DPDP Retention & Encrypted Local Backups, Pure English Zero-Blue Employee & Manager Dashboards.

---

## Table of Contents
1. [Quick Start](#quick-start)
2. [Architecture](#architecture)
3. [Running Locally](#running-locally)
4. [First Login & Enrollment](#first-login--enrollment)
5. [API Reference](#api-reference)
6. [Security](#security)
7. [Privacy & DPDP Compliance](#privacy--dpdp-compliance)
8. [Licenses](#licenses)
9. [Known Limitations & Honest Accuracy Note](#known-limitations--honest-accuracy-note)

---

## Quick Start

### 1. Prerequisites
- Python 3.10–3.12 (recommended: Python 3.11)
- ffmpeg (`brew install ffmpeg` optional; `imageio-ffmpeg` bundles a static ffmpeg automatically)
- No paid APIs. No GPU required (runs on laptop CPU; GPU optional).

### 2. Set Up Environment
```bash
cd TaskMeet
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Set Environment Variables
```bash
# Generate a Fernet encryption key (run once, save securely):
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

export VM_SECRET_KEY="your-jwt-secret-min-32-chars"
export VM_ENCRYPTION_KEY="your-fernet-key-from-above"
export VM_ADMIN_USERNAME="admin"
export VM_ADMIN_PASSWORD="Admin@1234!"   # CHANGE THIS
export VM_ADMIN_EMAIL="admin@company.local"
```

### 4. Start the Server (macOS, Linux & Windows)
```bash
# One-click Cross-Platform (Windows / macOS / Linux):
python run_local.py

# Windows CMD or PowerShell:
run_local.bat
# or: powershell -ExecutionPolicy Bypass -File .\run_local.ps1

# macOS / Linux bash:
./run_local.sh
```
> **Windows Notes:** `run_local.bat`, `run_local.ps1`, and `run_local.py` automatically configure UTF-8 console output, bundle/locate `ffmpeg`, use local file copy (`HF_HUB_DISABLE_SYMLINKS=1` + SpeechBrain `LocalStrategy.COPY`) so no Windows Administrator or Developer Mode privileges are required for model weights, and synthesize soft voice prompts via built-in Windows `System.Speech`.

Open `http://127.0.0.1:8000` in your browser.
API docs: `http://127.0.0.1:8000/docs`

### 5. Run Tests
```bash
pytest tests/unit/ -v
pytest tests/integration/ -v
```

---

## Architecture

```
TaskMeet/
├── app/
│   ├── api/              # FastAPI routers (auth, enroll, users, health, privacy, audit)
│   ├── core/
│   │   ├── audio/        # Phase 2: decode, VAD, quality gate, noise reduction
│   │   ├── embedding/    # Phase 2: ECAPA-TDNN model, embedder, template manager
│   │   ├── matching/     # Phase 2: cosine scoring, AS-norm, decision engine
│   │   ├── security/     # auth (JWT/bcrypt/TOTP), crypto (Fernet), audit chain
│   │   └── live/         # Phase 4: sliding window, diarization, voting
│   ├── db/               # SQLAlchemy models, Alembic migrations
│   └── services/         # enrollment, attendance, drift, retention
├── config/
│   ├── config.json       # All runtime thresholds — never hardcoded in source
│   ├── device_profiles.json
│   └── strings/          # UI strings: en.json, hi.json, gu.json
├── frontend/             # Plain HTML/CSS/JS (no framework — works offline)
├── scripts/              # calibrate, evaluate, rotate_key, backup, seed_admin
├── tests/                # unit, integration, spoof, security
└── data/                 # SQLite DB, temp files, backups (never committed)
```

---

## Running Locally

The app runs **100% locally** — no internet connection required after initial model download (Phase 2).

| Component | Technology | Notes |
|---|---|---|
| Web API | FastAPI + Uvicorn | Async, type-safe |
| Database | SQLite (async) | File: `data/voicemanager.db` |
| Encryption | Fernet (AES-128) | Key from env var / OS keyring |
| Auth | bcrypt + JWT + TOTP | No external auth service |
| Voice model | SpeechBrain ECAPA-TDNN | Downloaded once to `~/.cache/speechbrain` |
| Transcription | Faster-Whisper (local) | Runs on CPU; tiny/base model |
| Anti-spoof | AASIST (Phase 3) | Free checkpoint |

---

## First Login & Enrollment

1. Admin logs in with the seeded credentials.
2. Admin creates employee/manager accounts via `POST /auth/register`.
3. Each user logs in → **immediately redirected to enrollment** (blocked from all other pages).
4. User reads and **accepts the consent notice** (DPDP v1.0).
5. User records **5 normal voice samples + 1 challenge phrase** (≈ 40–60 s total).
6. Each sample passes a **quality gate** (speech duration, SNR, clipping, bandwidth).
7. ECAPA-TDNN embeddings are computed, encrypted, and stored (Phase 2).
8. Centroid embedding is computed; `voice_registered = true`.
9. User is redirected to the appropriate dashboard.

**Non-voice alternative**: Users who decline voice may use a 6-digit PIN or TOTP. Voice is never the only way.

---

## API Reference

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/health` | None | System health check |
| POST | `/auth/login` | None | Username + password → tokens |
| POST | `/auth/refresh` | Refresh token | Rotate refresh token |
| POST | `/auth/logout` | Bearer | Revoke refresh token |
| GET | `/auth/me` | Bearer | Current user info |
| POST | `/auth/register` | Admin | Create a new user |
| POST | `/enroll/consent` | Bearer | Record DPDP consent |
| POST | `/enroll/sample` | Bearer | Upload one voice sample |
| POST | `/enroll/complete` | Bearer | Finalise enrollment |
| POST | `/enroll/non-voice` | Bearer | Set PIN/TOTP alternative |
| POST | `/me/re-record` | Bearer | Wipe and restart enrollment |
| POST | `/me/add-samples` | Bearer | Add extra samples |
| GET | `/users` | Admin | List all users |
| POST | `/users/{id}/reset-voice` | Admin | Force re-enrollment |
| DELETE | `/users/{id}/voice` | Admin | GDPR/DPDP erasure |
| POST | `/privacy/withdraw-consent` | Bearer | Delete own voice data |
| GET | `/privacy/export` | Bearer | Export own personal data |
| POST | `/identify` | Enrolled | 1:N speaker identification with AS-Norm |
| POST | `/verify` | Enrolled | 1:1 speaker verification |
| POST | `/voice/process-update` | Enrolled | EN/HI/GU voice -> English summary + auto-tasks (prompts name if unknown) |
| POST | `/voice/clarify-speaker` | Enrolled | Resolve unknown speaker by spoken name/selection -> assign tasks |
| GET | `/tasks/my` | Enrolled | Employee's own assigned tasks |
| GET | `/tasks/my-summaries` | Enrolled | Employee's own English voice summaries |
| PATCH | `/tasks/{id}/status` | Enrolled | Update task status |
| POST | `/tasks/{id}/accept` | Enrolled | Acknowledge assigned task |
| GET | `/tasks/all` | Manager/Admin | View all team tasks |
| GET | `/tasks/summaries` | Manager/Admin | View all employees' English voice summaries |
| POST / PATCH / DELETE | `/tasks` | Manager/Admin | Create, edit, or delete team tasks |
| POST | `/tasks/broadcast` | Manager/Admin | Broadcast checked tasks to team |
| GET | `/tasks/export-excel` | Manager/Admin | Download `.xlsx` workbook (Team Overview + Summaries + per-employee sheets) |
| POST | `/challenge` | Bearer | Issue 30s single-use liveness challenge (`en`/`hi`/`gu`) |
| POST | `/live/diarize-meeting` | Enrolled | Multi-speaker VAD + ECAPA + Agglomerative clustering + EN summaries & auto-tasks |
| WS | `/live?token=...` | Enrolled | Real-time PCM stream with 4s sliding window + majority voting |
| POST | `/attendance/checkin` \| `/checkout` | Enrolled | Voice + liveness or PIN/TOTP check-in/out |
| POST | `/attendance/override` | Manager/Admin | Audited manager attendance override with mandatory reason |
| GET | `/attendance` \| `/attendance/export-csv` | Enrolled / Manager | Attendance records, missing list, CSV download |
| GET | `/analytics/overview` | Manager/Admin/Auditor | Scores, outcomes, spoof alerts, re-enrollment queue, device health |
| GET | `/analytics/smart-assign` | Manager/Admin | AI Smart-Assign workload & fit ranking |
| POST | `/analytics/ask-ai` \| `/ask-ai-voice` | Enrolled | Role-scoped natural-language & voice query over local DB |
| GET / POST | `/users/{id}/drift-health` \| `/freeze-voice` \| `/rollback-voice/{ver}` | Manager/Admin | Voice drift inspection, freeze, and version rollback |
| POST | `/privacy/run-retention` | Manager/Admin | Purge expired fingerprints and enforce retention days |
| GET | `/audit-log` \| `/audit-log/verify` | Manager/Admin/Auditor | Paginated log & SHA-256 hash chain verification |

### Calibration, Cohort, Robustness & Encrypted Backup Scripts
```bash
python scripts/build_cohort.py --audio-dir data/cohort/wavs
python scripts/calibrate.py --dataset data/eval --save
python scripts/evaluate.py --dataset data/eval --out logs/eval_report.html
python scripts/robustness_test.py --dataset data/eval
VM_ENCRYPTION_KEY=... python scripts/backup.py
```

---

## Security

- **Embeddings at rest**: Fernet-encrypted (AES-128-CBC + HMAC-SHA256). Key from `VM_ENCRYPTION_KEY` env var or OS keyring.
- **Audit log**: Hash-chained (each row's SHA-256 includes previous row's hash). Tamper-evident.
- **Key rotation**: `python scripts/rotate_key.py` re-encrypts all blobs with a new key.
- **Rate limiting**: SlowAPI on login/enroll endpoints.
- **Account lockout**: After 5 failed logins → 15-minute lockout (configurable in `config.json`).
- **JWT**: Short-lived access tokens (15 min) + rotating refresh tokens (7 days).
- **CORS**: Restricted to `cors_origins` in `config.json`.
- **Security headers**: X-Frame-Options, X-Content-Type-Options, CSP, Referrer-Policy.
- **No raw SQL**: ORM only (SQLAlchemy).
- **No raw audio stored**: Only mathematical embeddings are persisted. Temp files are deleted after processing.

---

## Privacy & DPDP Compliance

This system is designed with India's **Digital Personal Data Protection Act 2023** in mind:

| Requirement | Implementation |
|---|---|
| Explicit consent | Versioned consent notice; checkbox required; stored with timestamp |
| Purpose limitation | Stated purpose: identity verification + attendance |
| Data minimization | Only embeddings stored; no raw audio |
| Right to withdraw | `POST /privacy/withdraw-consent` → immediate deletion |
| Right to access | `GET /privacy/export` → JSON data export |
| Right to erasure | `DELETE /users/{id}/voice` (admin) |
| Retention limits | Configurable (default 3 years); auto-delete on deactivation |
| Audit trail | All admin actions on voice data are logged |
| Security | Encryption at rest, secure headers, rate limiting |

> **⚠️ Legal Note**: This README does not constitute legal advice. Organisations deploying this system should seek independent legal review of their data processing policies and ensure compliance with applicable laws including the DPDP Act 2023 and any sector-specific regulations.

---

## Licenses

| Component | License | Commercial Use |
|---|---|---|
| FastAPI | MIT | ✅ Yes |
| SQLAlchemy | MIT | ✅ Yes |
| Alembic | MIT | ✅ Yes |
| passlib | BSD | ✅ Yes |
| python-jose | MIT | ✅ Yes |
| cryptography | Apache 2.0 / BSD | ✅ Yes |
| pyotp | MIT | ✅ Yes |
| slowapi | MIT | ✅ Yes |
| SpeechBrain (Phase 2) | Apache 2.0 | ✅ Yes |
| ECAPA-TDNN checkpoint | Apache 2.0 (VoxCeleb) | ✅ Yes |
| Faster-Whisper (Phase 2) | MIT | ✅ Yes |
| Silero VAD (Phase 2) | MIT | ✅ Yes |
| AASIST anti-spoof (Phase 3) | MIT | ✅ Yes (verify checkpoint) |
| PyTorch / Torchaudio | BSD | ✅ Yes |
| librosa / soundfile | ISC / BSD-3 | ✅ Yes |
| noisereduce | MIT | ✅ Yes |
| imageio-ffmpeg (LGPL/GPL ffmpeg binary) | BSD wrapper (LGPL/GPL ffmpeg bin — check static codec compliance for commercial distribution) | ⚠️ Verify LGPL/GPL |
| openpyxl | MIT | ✅ Yes |
| Chart.js (vendored locally in `frontend/vendor/`) | MIT | ✅ Yes |
| numpy / scipy / scikit-learn | BSD | ✅ Yes |

> Always verify licenses before production deployment, as model weights may carry separate terms.

---

## Known Limitations & Honest Accuracy Note

> **100% accuracy is impossible. This system does not claim perfect identification.**

| Metric | Description |
|---|---|
| **FAR** (False Accept Rate) | Probability an impostor is accepted. Target: ≤ 1% at calibrated threshold. |
| **FRR** (False Reject Rate) | Probability a genuine user is rejected. Increases in noisy/sick-voice conditions. |
| **EER** (Equal Error Rate) | FAR = FRR operating point. Reported by `scripts/evaluate.py`. |
| **minDCF** | Minimum detection cost. Reported by `scripts/evaluate.py`. |

**Known weaknesses:**
- AI-cloned and deepfake voices can defeat speaker verification. Anti-spoofing (Phase 3) reduces but does not eliminate this risk.
- Illness, aging, background noise, and different microphones degrade accuracy.
- Voice alone is **not sufficient for high-risk actions** (financial transactions, physical access). Always combine with a second factor for high-stakes decisions.
- The system must be calibrated on representative local audio before production use (`scripts/calibrate.py`).

**Mitigation in this system:**
- Quality gate rejects low-SNR audio.
- Liveness challenge (Phase 3) detects replay attacks.
- Step-up authentication (TOTP/PIN) for uncertain decisions.
- All decisions logged with reason codes for explainability.

---

*TaskMeet is an open-source, local-first system. No data ever leaves your machine.*
