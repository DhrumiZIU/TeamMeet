# TaskMeet — Complete User, Team Onboarding & Operations Guide

> **100% Free · 100% Local · Voice-Only AI Team Manager**  
> All voice processing, translation, speaker recognition, encrypted storage, and report exports stay on your local machine.

---

## 1. How to Run the Application

### Option A — One-Command Local Start (Recommended — macOS, Linux & Windows)
From the project folder:

```bash
# Windows (CMD / PowerShell) or macOS / Linux:
python run_local.py

# Windows double-click / CMD / PowerShell:
run_local.bat
powershell -ExecutionPolicy Bypass -File .\run_local.ps1

# macOS / Linux bash:
./run_local.sh
```

What the launcher does automatically:
1. Creates a local `.env` file on first launch (with freshly generated `VM_SECRET_KEY`, `VM_ENCRYPTION_KEY`, and default admin credentials).
2. Configures UTF-8 console output and Windows HuggingFace file-copy mode (`HF_HUB_DISABLE_SYMLINKS=1`) so no Windows Administrator privilege is needed.
3. Loads `.env`, picks `venv/`, and starts FastAPI + Uvicorn at **http://127.0.0.1:8000**.

### Option B — Manual Virtualenv Start
```bash
# macOS / Linux:
source venv/bin/activate
set -a && source .env && set +a
uvicorn app.main:app --host 127.0.0.1 --port 8000

# Windows PowerShell:
venv\Scripts\Activate.ps1
python run_local.py
```

### Default URLs & First-Time Admin Login
- **App Login Page:** `http://127.0.0.1:8000/`
- **Interactive API Docs:** `http://127.0.0.1:8000/docs`
- **Health Check:** `http://127.0.0.1:8000/health`
- **Default Admin Account:** `admin` / `Admin@1234!` *(Change password immediately after signing in via Sidebar → **My Profile** → **Change Password**.)*

> **First-Run Offline Note:** SpeechBrain `ecapa-voxceleb`, Silero VAD, and Faster-Whisper `base` load locally from `data/models/`. Once downloaded, no internet access or external API keys are required.

---

## 2. Creating Employees, Sub-Managers & Managers

1. Sign in as **Admin** (`admin`) or **Manager** at `http://127.0.0.1:8000/`.
2. Open either:
   - Topbar → **+ Add Member** button, or
   - Sidebar → **Team & Voice Drift** → **+ Add Employee / Manager**
3. Enter **Full Name**, **Username**, **Email**, **Department**, **Role**, and a temporary **Password** (minimum 8 chars, with uppercase, digit, and symbol):
   - **Admin** can create: `employee`, `sub_manager`, `manager`, `admin`, `auditor`.
   - **Manager** can create: `employee` and `sub_manager` (department-scoped supervisor).
   - **Sub-Manager** & **Employee** cannot create new user accounts (`403`).
4. Click **Create Member**. An onboarding banner displays their `@username` and login URL.

---

## 3. First-Time Login & How Voice Storage Works

When any newly created Employee, Sub-Manager, or Manager signs in for the first time:
1. TaskMeet automatically redirects them to `/pages/enroll.html` (`Voice Enrollment` is required before accessing dashboards).
2. **DPDP Consent:** Read the privacy notice and check **"I consent…"** to enable recording.
3. **Record or Upload 6 Voice Samples:**
   - **Samples 1–5:** Read each displayed sentence clearly (`≥ 5.0s` speech each in a quiet room) or upload clean `.wav` / `.webm` / `.mp3` clips.
   - **Sample 6 (Liveness Challenge):** Speak the displayed challenge phrase (`≥ 2.5s` accepted).
   - Each clip runs locally through **Silero VAD + Quality Gate** (silence, clipping, SNR, bandwidth, consistency check) and **SpeechBrain ECAPA-TDNN** (`192-D` L2-normalized embedding).
4. **How Voice Data Is Stored:**
   - **No raw voice recordings are ever saved** on disk — raw audio bytes are wiped immediately after feature extraction.
   - Only mathematical voiceprint vectors (individual samples + encrypted L2 centroid) encrypted at rest with **Fernet (AES-128-CBC + HMAC-SHA256)** are stored in SQLite (`data/voicemanager.db`).
5. **Non-Voice Fallback Option:** Users who prefer not to enroll by voice can select **"Or use non-voice verification (PIN / TOTP)"** on the enrollment page and configure a 6–12 digit PIN or TOTP Authenticator app.
6. After completing Sample 6, the user is redirected straight to their role dashboard and shown the interactive **First-Time Login & Voice Storage Guide** (accessible anytime via topbar **? Guide**).

---

## 4. Employee Dashboard Workflow (`/pages/dashboard.html`)

### Navigation & Layout
- Use the **top-left sidebar toggle icon** (`sidebar-toggle-btn`) to collapse/expand the sidebar cleanly on desktop or open the drawer on smaller screens.
- Use **Inbox** in the topbar to read and dismiss notifications (e.g., 7:00 PM stand-up alerts, task assignments, supervisor feedback).

### Daily 7:00 PM Voice Stand-Up
1. Open **Overview & 7 PM Stand-Up** (or **Update History**).
2. Choose speech language hint (`Auto-Detect (EN / HI / GU)`, `English`, `Hindi`, or `Gujarati`).
3. Click **Start Stand-Up Recording** (runs a visible **02:00 AI Host countdown timer**) or **Upload Stand-Up Audio**.
4. **Multilingual Processing:** Hindi or Gujarati speech is automatically translated locally into **English** before generating your structured summary (**Completed**, **Pending**, **Blockers**, **Tomorrow’s Plan**).
5. **Voice Commands:** Speaking commands like *"Add a task: fix payment bug, high priority, due tomorrow"* automatically extracts tasks with priority and due dates.
6. **AI Follow-Up & Approval Gate:** If completed items, tomorrow’s plan, or blocker details are missing, TaskMeet asks targeted follow-up questions. Edit the English summary if needed and click **Approve & Share Report** to send it to your manager/sub-manager.
7. **Unknown Speaker Safety Prompt:** If someone else’s voice is not recognized, TaskMeet prompts verbally (*"Sorry for interrupting — I could not recognize your voice…"*) and asks them to speak or select/type their name before attributing the report.

### Task Execution, Proof of Work & Personal Insights
- **Accept Tasks:** Newly broadcast tasks show an **Accept** button (`Broadcast / Sent` → accepted).
- **Status Updates:** Update tasks (`Pending` → `In Progress` → `Completed`).
- **Attach Proof of Work:** Click **Attach Proof** to enter a PR/commit URL or completion note + minutes logged; offline verification checks URL/keyword relevance against the task title.
- **Raise Issue:** Escalate blockers directly to supervisors (`POST /tasks/{id}/raise-issue`).
- **Hero Insights, Mood & Leave:** Log one-tap daily mood, track on-time stand-up streaks, or set **On Leave** status so the 7 PM AI host automatically skips you in the speaker queue.

---

## 5. Manager & Sub-Manager Control Hub (`/pages/manager.html`)

### Overview, Verification Stepper & 7 PM Stand-Up Host
- **Verification Stepper & Need Attention Card:** Track progress from Stand-Up Audio → Employee Review → Manager Check Gate → Sent & Accepted, plus overdue items, unchecked drafts, employee issues, and supervisor escalations.
- **Stand-Up Host Queue & Multi-Speaker Diarization:** Displays active vs on-leave members, supports **Single-Speaker Update**, **Full Multi-Speaker Meeting Recording** (Silero VAD + ECAPA + Agglomerative clustering without gated models), and **Live WebSocket Streaming** (`/live`).
- **60-Second Executive Digest:** Click **Play 60s Digest** to listen to an automated stand-up briefing via Web Speech synthesis.

### Module 7 Task Review, Approval & Broadcast Gate
1. Tasks extracted from voice stand-ups or templates (`+ Add Template`: `QA Cycle`, `Weekly Report`, `Security Audit`) start hidden in **Drafts** (`Draft` / `Edited`) so employees never receive unreviewed tasks.
2. High-priority tasks created by a **Sub-Manager** display a **Manager Approval Required** badge until approved by a **Main Manager** (`Approve`).
3. Supervisors review/edit tasks, check the **Checked** box on each item (or click **Check All Visible**), preview per-employee bundles (**Preview Bundles**), and click **Send All** (or **Send Later** with a scheduled timestamp) to broadcast checked tasks cleanly.
4. Click **Carry Forward Overdue** to automatically move unresolved past-due items forward (`+1` carry count).

### Reports, Analytics & Exports
- **Analytics & Fair Scores:** Offline Chart.js charts (Verification Outcomes, Similarity Distribution, Daily FRR Trend), 28-day stand-up heatmap, **Explainable Fair Scores** (excluding documented blockers), and **What-If Leave** reassignment suggestions.
- **Ask-AI Assistant:** Ask natural-language questions by text or voice (`/analytics/ask-ai` & `/analytics/ask-ai-voice`) about pending work, blockers, and team progress.
- **Excel & PDF Exports:**
  - **6-Sheet Excel:** Exports `Team Overview`, `Voice Summaries (EN)`, `Daily Report`, `Task Tracker`, `Performance`, `Attendance`, `Weekly Report`, `Monthly Report`, plus per-employee tabs. Toggle **Client-Ready** to omit internal notes and drift diagnostics.
  - **PDF Reports:** Daily, Weekly, Monthly, or Client-Ready vector PDF downloads (`%PDF-1.4`, zero paid dependencies).

### Security, Voice Drift & Privacy Controls
- **Team & Voice Drift:** Freeze/unfreeze automatic EMA voice drift adaptation, inspect template health, rollback to an earlier template version (Admin), log misidentifications, or reset a user’s voice to force clean re-enrollment.
- **Audit Chain:** View immutable logs and click **Verify Hash Chain** (`GET /audit-log/verify`) to confirm cryptographic integrity.
- **Profile, Settings & Privacy (Shared Sidebar Views):**
  - Change password, enable/disable **TOTP 2FA**, configure **Backup Step-Up PIN**, select preferred microphone, default ASR language (`EN`/`HI`/`GU`), toggle TTS voice prompts, or compact sidebar preference.
  - Admins can tune biometric similarity threshold, step-up band, margin, anti-spoof threshold, challenge timeout, EMA alpha, and retention days live under **Settings & Policy**.
  - Users can download all personal data (`GET /privacy/export`) or permanently delete stored voice embeddings (`POST /privacy/withdraw-consent`) under DPDP compliance.

---

## 6. Running Tests & Calibration Scripts
- Full automated test suite:
  ```bash
  cd /Users/harshmarodia/.gemini/antigravity/scratch/TaskMeet
  venv/bin/pytest -v
  ```
- Offline biometric calibration & evaluation (reports **FAR**, **FRR**, **EER**, and **minDCF**):
  ```bash
  venv/bin/python scripts/evaluate.py --help
  venv/bin/python scripts/calibrate.py --help
  ```

> **Biometric Accuracy Reminder:** No speaker verification or anti-spoofing system is 100% accurate. Background noise, illness, deepfakes, or low-quality microphones impact error rates. Always enforce TOTP/PIN step-up verification for sensitive administrative operations.
