# Deploying TaskMeet

TaskMeet ships as two halves. The frontend goes on **Vercel**. The FastAPI +
voice-ML backend goes on a **container host** (Render blueprint included),
because it cannot run on Vercel.

```
  Browser
     │
     ├──────────────►  Vercel          frontend/  (static, global CDN, HTTPS)
     │                                 reads TM_API_BASE at build time
     │
     └──────────────►  Render          app/  (FastAPI, torch, WebSocket /live,
          REST + wss://               schedulers, SQLite on persistent disk)
```

## Why the backend is not on Vercel

This is not a preference; three limits make it impossible:

| Limit | TaskMeet needs |
|---|---|
| Vercel functions cap at **250 MB** unzipped | `torch` alone is **635 MB**; with `scipy` (99 MB), `llvmlite` (125 MB) and `sklearn` (48 MB) the install is **1.3 GB**. No Vercel plan raises this cap. |
| Vercel functions **do not support WebSockets** | `app/api/live.py` serves `/live`, a continuous audio stream for live speaker ID. |
| Vercel has **no persistent filesystem** and no always-on process | SQLite at `data/voicemanager.db`, cached ECAPA/Silero/Whisper weights, and the `standup_scheduler_loop` + `security_jobs_loop` started in `app/main.py`'s lifespan. |

Vercel hosts the frontend extremely well, which is the half it is built for.

---

## Step 1 — Deploy the backend first

You need the backend URL before the frontend build, so do this half first.

### 1a. Generate the two secrets

```bash
# JWT signing key
python -c "import secrets; print(secrets.token_urlsafe(48))"

# Fernet key for encrypting voice embeddings
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

> **Keep `VM_ENCRYPTION_KEY` safe.** It decrypts every enrolled voice profile.
> Change or lose it and all existing enrollments become unreadable, with no
> recovery short of re-enrolling every user.

### 1b. Create the service

In the Render dashboard: **New → Blueprint → select this repo.** It reads
[`render.yaml`](render.yaml) and creates `taskmeet-api` with a 10 GB disk
mounted at `/app/data`.

Then set the variables marked `sync: false`:

| Variable | Value |
|---|---|
| `VM_ENCRYPTION_KEY` | the Fernet key from 1a |
| `VM_ADMIN_EMAIL` | your admin email |
| `VM_ADMIN_PASSWORD` | a strong password — this is the first login |
| `VM_CORS_ORIGINS` | *leave empty for now; filled in Step 3* |

`VM_SECRET_KEY` and `VM_ALLOWED_HOSTS` are handled automatically by the blueprint.

### 1c. Expect a slow first build and boot

The image installs CPU-only torch (~2 GB build, 10–20 min). On first boot the
app downloads Silero VAD + ECAPA-TDNN weights to the persistent disk, so the
first `/health` can take a few minutes. It is cached from then on.

Verify:

```bash
curl https://taskmeet-api.onrender.com/health
```

You want `"status":"ok"` and a populated `models` object.

### On instance size

`render.yaml` specifies **`standard` (2 GB RAM)**. The free tier will not work
here: it caps at 512 MB — not enough for torch, ECAPA and Whisper loaded
together — supports no persistent disk, and sleeps on idle, which stops the 7 PM
standup scheduler. Pick the size from observed memory use, not from this file.

---

## Step 2 — Deploy the frontend to Vercel

No CLI or Node needed; the frontend has no bundler.

1. **vercel.com → Add New → Project →** import this repo.
2. Leave every build setting at its default. [`vercel.json`](vercel.json)
   already sets the build command, output directory and security headers, and
   [`.vercelignore`](.vercelignore) hides `app/` and `requirements.txt` so
   Vercel does not try to pip-install the backend.
3. Add one environment variable, for **all** environments:

   | Name | Value |
   |---|---|
   | `TM_API_BASE` | `https://taskmeet-api.onrender.com` (no trailing slash) |

4. **Deploy.**

`scripts/vercel-build.sh` bakes that URL into `frontend/js/config.js`. If you
forget it the build still succeeds but prints a loud warning, and login fails
with a network error — the frontend would be calling the Vercel domain, where no
API exists.

---

## Step 3 — Close the loop (required)

The backend rejects unknown origins, so it will refuse the Vercel frontend until
you tell it the domain. Back in Render, set:

```
VM_CORS_ORIGINS = https://your-project.vercel.app
```

Comma-separate to add more, e.g. a custom domain or a preview URL:

```
VM_CORS_ORIGINS = https://taskmeet.vercel.app,https://app.yourcompany.com
```

Scheme included, no trailing slash. Render redeploys automatically.

This single variable authorises **both** REST and the `/live` WebSocket:
`app/config/settings.py` overlays it onto `app.cors_origins`, which is read by
the CORS middleware in `app/main.py` *and* by `_ws_origin_allowed` in
`app/api/live.py`.

> Vercel gives each preview deployment a new URL. Either add the ones you use,
> or attach a stable custom domain and list only that.

---

## Step 4 — Verify

1. Open the Vercel URL. The login page should render.
2. Sign in with `VM_ADMIN_USERNAME` / `VM_ADMIN_PASSWORD`.
3. **Change the admin password immediately** (Settings → Profile).
4. Open DevTools → Network and confirm calls go to the Render host, not Vercel.
5. Enroll a voice profile — exercises upload, ECAPA embedding and Fernet encryption.
6. Start a live standup in Manager — exercises the `wss://` WebSocket.

Microphone capture needs a secure context; both hosts are HTTPS, and
`vercel.json` sends `Permissions-Policy: microphone=(self)`.

---

## Local development is unchanged

```bash
python run_local.py      # http://127.0.0.1:8000
```

`TM_API_BASE` is empty in the committed `config.js`, so the frontend uses
same-origin relative paths exactly as before and FastAPI serves it at `/`.

To point a local frontend at a remote API without rebuilding, append
`?api=https://taskmeet-api.onrender.com` once — it is remembered in
`localStorage`. Clear it with `localStorage.removeItem('tm_api_base')`.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Login fails, console shows a CORS error | `VM_CORS_ORIGINS` missing or mismatched | Step 3. Match the scheme exactly, drop any trailing slash. |
| Requests go to `your-app.vercel.app/auth/login` | `TM_API_BASE` was not set at build time | Add it in Vercel, then **redeploy** — it is baked in at build, not read at runtime. |
| `Invalid host header` | Backend hostname not trusted | `VM_ALLOWED_HOSTS` must include the API hostname; add custom domains too. |
| Live standup never connects | WebSocket origin rejected, or a proxy blocking `wss://` | Confirm the Vercel origin is in `VM_CORS_ORIGINS`; check for `wss://` in DevTools. |
| Backend OOM / restart loop | 512 MB instance | Use `standard` (2 GB) or larger. |
| Voice profiles unreadable after redeploy | `VM_ENCRYPTION_KEY` changed | Restore the original key. There is no other recovery. |
| Enrollments vanish after redeploy | Disk not mounted at `/app/data` | Check the disk in the Render dashboard. |

## Alternative: one host, no split

If the Vercel split is not worth the wiring, the included `Dockerfile` serves
the frontend *and* the API from a single container — `app/main.py` already
mounts `frontend/` at `/`. Deploy just that one service to Render, Railway or
Fly, skip Steps 2 and 3 entirely, and no CORS configuration is needed.
