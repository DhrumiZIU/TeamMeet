"""
scripts/rotate_key.py
Re-encrypts every Fernet-encrypted value with a new key (SECURITY item 7).

Covers: voice embeddings, template history (rollback centroids), TOTP secrets,
and sealed integration secrets in config.json (Teams webhook URL).

Usage (v2, MultiFernet — recommended):
    VM_ENCRYPTION_KEY=<NEW_KEY> VM_ENCRYPTION_KEYS_OLD=<OLD_KEY> python scripts/rotate_key.py
    # afterwards keep only VM_ENCRYPTION_KEY=<NEW_KEY> in .env (or the OS keyring)

Usage (v1, still supported):
    VM_ENCRYPTION_KEY=<old_key> VM_NEW_KEY=<new_key> python scripts/rotate_key.py
"""
import asyncio
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select  # noqa: E402


async def rotate() -> None:
    if os.environ.get("VM_NEW_KEY"):
        # v1 compatibility: translate to MultiFernet env vars (new key first, old key for decryption)
        old = os.environ["VM_ENCRYPTION_KEY"]
        os.environ["VM_ENCRYPTION_KEY"] = os.environ["VM_NEW_KEY"]
        os.environ["VM_ENCRYPTION_KEYS_OLD"] = ",".join(filter(None, [old, os.environ.get("VM_ENCRYPTION_KEYS_OLD", "")]))

    from app.config.settings import get_config, save_config
    from app.core.security.crypto import ENC_PREFIX, rotate_token
    from app.db.models import Embedding, TemplateHistory, User
    from app.db.session import AsyncSessionLocal, init_db

    await init_db()
    counts = {"embeddings": 0, "template_history": 0, "totp_secrets": 0, "integration_secrets": 0, "failed": 0}
    async with AsyncSessionLocal() as db:
        for emb in (await db.execute(select(Embedding))).scalars().all():
            try:
                emb.embedding_blob = rotate_token(emb.embedding_blob)
                counts["embeddings"] += 1
            except Exception as e:  # pragma: no cover
                counts["failed"] += 1
                print(f"  WARN: embedding {emb.id}: {e}")
        for th in (await db.execute(select(TemplateHistory))).scalars().all():
            try:
                th.centroid_blob = rotate_token(th.centroid_blob)
                counts["template_history"] += 1
            except Exception as e:  # pragma: no cover
                counts["failed"] += 1
                print(f"  WARN: template history {th.id}: {e}")
        for u in (await db.execute(select(User).where(User.totp_secret.isnot(None)))).scalars().all():
            try:
                u.totp_secret = rotate_token(u.totp_secret.encode()).decode()
                counts["totp_secrets"] += 1
            except Exception as e:  # pragma: no cover
                counts["failed"] += 1
                print(f"  WARN: totp secret for user {u.id}: {e}")
        await db.commit()

    cfg = copy.deepcopy(get_config())
    integ = cfg.get("integrations", {})
    for key in ("teams_webhook_url",):
        val = integ.get(key) or ""
        if val.startswith(ENC_PREFIX):
            integ[key] = ENC_PREFIX + rotate_token(val[len(ENC_PREFIX):].encode()).decode()
            counts["integration_secrets"] += 1
    if counts["integration_secrets"]:
        save_config(cfg)
    print("Key rotation complete:", counts)
    print("Now keep only the NEW key in VM_ENCRYPTION_KEY (remove VM_ENCRYPTION_KEYS_OLD / VM_NEW_KEY).")


if __name__ == "__main__":
    asyncio.run(rotate())
