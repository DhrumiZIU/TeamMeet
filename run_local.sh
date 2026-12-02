#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "Generating local .env keys (stored on this machine only)..."
  SECRET=$(venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))")
  ENC_KEY=$(venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
  cat > .env <<EOF
VM_SECRET_KEY=$SECRET
VM_ENCRYPTION_KEY=$ENC_KEY
VM_ADMIN_USERNAME=admin
VM_ADMIN_PASSWORD=Admin@1234!
VM_ADMIN_EMAIL=admin@company.com
EOF
  chmod 600 .env
fi

set -a
source .env
set +a

echo "Starting TaskMeet at http://127.0.0.1:8000 ..."
exec venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
