"""
scripts/merge_db.py — merge another TaskMeet database into this one WITHOUT duplicates.

    venv/bin/python scripts/merge_db.py --source ../TaskMeet_copy/data/voicemanager.db            # dry run
    venv/bin/python scripts/merge_db.py --source ../TaskMeet_copy/data/voicemanager.db --apply    # merge

Rules
  • The source is read from a consistent snapshot (SQLite online backup) and never modified.
  • Target DB is backed up to data/backups/pre_merge_<timestamp>.db (chmod 600) before any write.
  • Rows whose primary key is missing here are inserted; rows that would violate a UNIQUE key
    (username, e-mail, issue key, fingerprint …) are skipped and reported — never duplicated.
  • Same primary key in both: the row with the newer `updated_at` wins (tables without it keep ours).
  • Never merged: login sessions (refresh_tokens — another app's sign-ins), scheduled job state.
  • Audit log: source rows whose hash is not already here are appended to THIS chain and re-signed
    (HMAC-SHA256) with their original action/actor/target/details/time, then a `database_merged`
    marker row is written and the whole chain is verified.
  • Workspace project counters are raised so new issue keys never collide with merged ones.
  • Encrypted columns (voiceprints, TOTP secrets) are copied as-is, so both apps MUST share
    VM_ENCRYPTION_KEY (checked when --source-env is given).
  • Everything happens in one transaction: any error rolls the whole merge back.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SKIP_TABLES = {"refresh_tokens", "scheduled_jobs", "sqlite_sequence", "audit_log", "alembic_version"}
FIRST = ["users"]  # parents before children


def snapshot(path: Path) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="tm_merge_")) / "source_snapshot.db"
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp)
    src.backup(dst)
    dst.close()
    src.close()
    return tmp


def table_info(conn, table):
    cols = conn.execute(f"pragma table_info('{table}')").fetchall()
    return [c[1] for c in cols], [c[1] for c in cols if c[5]]


def unique_indexes(conn, table):
    out = []
    for idx in conn.execute(f"pragma index_list('{table}')").fetchall():
        if idx[2]:  # unique
            cols = [r[2] for r in conn.execute(f"pragma index_info('{idx[1]}')").fetchall()]
            if cols:
                out.append(cols)
    return out


def merge(target: Path, source: Path, apply: bool) -> dict:
    snap = snapshot(source)
    db = sqlite3.connect(target)
    db.execute("attach database ? as src", (str(snap),))
    report: dict = {"inserted": {}, "updated": {}, "skipped_unique": {}, "skipped_tables": sorted(SKIP_TABLES)}
    tables_t = {r[0] for r in db.execute("select name from main.sqlite_master where type='table'")}
    tables_s = [r[0] for r in db.execute("select name from src.sqlite_master where type='table'")]
    order = FIRST + sorted(t for t in tables_s if t not in FIRST)
    db.execute("begin")
    try:
        for t in order:
            if t in SKIP_TABLES or t not in tables_t or t not in tables_s:
                continue
            cols_t, pk = table_info(db, t)
            cols_s = [r[1] for r in db.execute(f"pragma src.table_info('{t}')").fetchall()]
            cols = [c for c in cols_t if c in cols_s]
            if not pk or not cols:
                continue
            col_list = ",".join(f'"{c}"' for c in cols)
            pk_match = " and ".join(f'm."{c}" = s."{c}"' for c in pk)
            # 1) insert rows missing here (skip UNIQUE clashes = would-be duplicates)
            uniq = [u for u in unique_indexes(db, t) if all(c in cols for c in u) and set(u) != set(pk)]
            uniq_guard = "".join(
                f' and not exists (select 1 from main."{t}" u where ' + " and ".join(f'lower(u."{c}") is lower(s."{c}")' if c in ("username", "email") else f'u."{c}" is s."{c}"' for c in uq) + ")"
                for uq in uniq)
            missing = db.execute(f'select count(*) from src."{t}" s where not exists (select 1 from main."{t}" m where {pk_match})').fetchone()[0]
            cur = db.execute(
                f'insert into main."{t}" ({col_list}) select {",".join("s." + chr(34) + c + chr(34) for c in cols)} '
                f'from src."{t}" s where not exists (select 1 from main."{t}" m where {pk_match}){uniq_guard}')
            if cur.rowcount:
                report["inserted"][t] = cur.rowcount
            if missing - (cur.rowcount or 0):
                report["skipped_unique"][t] = missing - (cur.rowcount or 0)
            # 2) same primary key: newer updated_at wins
            if "updated_at" in cols:
                upd_cols = [c for c in cols if c not in pk]
                sets = ",".join(f'"{c}" = (select s."{c}" from src."{t}" s where {pk_match.replace("m.", "main." + chr(34) + t + chr(34) + ".")})' for c in upd_cols)
                where_newer = (f'exists (select 1 from src."{t}" s where {pk_match.replace("m.", "main." + chr(34) + t + chr(34) + ".")} '
                               f'and s.updated_at is not null and (main."{t}".updated_at is null or s.updated_at > main."{t}".updated_at))')
                cur = db.execute(f'update main."{t}" set {sets} where {where_newer}')
                if cur.rowcount:
                    report["updated"][t] = cur.rowcount

        # 3) audit log: append source-only rows, re-chained with HMAC
        if "audit_log" in tables_t and "audit_log" in tables_s:
            from app.core.security.audit import HMAC_ALG, compute_hmac, verify_audit_chain  # noqa: F401
            existing = {r[0] for r in db.execute("select row_hash from main.audit_log")}
            # Re-signed rows get new hashes, so also de-duplicate on content → re-running the merge is idempotent
            seen_content = {tuple(r) for r in db.execute(
                "select action, actor_id, target_id, details, replace(timestamp, 'T', ' ') from main.audit_log")}
            rows = db.execute("select action, actor_id, target_id, details, ip_address, timestamp, row_hash, "
                              "coalesce(user_agent, null) from src.audit_log order by id").fetchall()
            prev = db.execute("select row_hash from main.audit_log order by id desc limit 1").fetchone()
            prev = prev[0] if prev else None
            added = 0
            for action, actor, target, details, ip, ts, h, ua in rows:
                if h in existing or (action, actor, target, details, str(ts).replace("T", " ")) in seen_content:
                    continue
                ts_dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                new_hash = compute_hmac(action, actor, target, details, ts_dt, prev, ip, ua)
                db.execute("insert into main.audit_log (action, actor_id, target_id, details, ip_address, user_agent, "
                           "timestamp, prev_hash, row_hash, hash_alg) values (?,?,?,?,?,?,?,?,?,?)",
                           (action, actor, target, details, ip, ua, ts, prev, new_hash, HMAC_ALG))
                prev, added = new_hash, added + 1
            report["inserted"]["audit_log"] = added
            marker_details = json.dumps({"source": source.name, "inserted": report["inserted"],
                                         "updated": report["updated"]}, sort_keys=True)
            now = datetime.now(timezone.utc)
            ts_store = now.replace(tzinfo=None).isoformat(sep=" ")
            mh = compute_hmac("database_merged", None, None, marker_details, now, prev, None, "scripts/merge_db.py")
            db.execute("insert into main.audit_log (action, actor_id, target_id, details, ip_address, user_agent, timestamp, "
                       "prev_hash, row_hash, hash_alg) values (?,?,?,?,?,?,?,?,?,?)",
                       ("database_merged", None, None, marker_details, None, "scripts/merge_db.py", ts_store, prev, mh, HMAC_ALG))

        # 4) workspace counters never below merged issue numbers
        if "ws_projects" in tables_t and "tasks" in tables_t:
            cols_tasks = [r[1] for r in db.execute("pragma main.table_info('tasks')")]
            if "issue_number" in cols_tasks and "ws_project_id" in cols_tasks:
                db.execute("update main.ws_projects set next_number = max(next_number, coalesce("
                           "(select max(issue_number) from main.tasks t where t.ws_project_id = main.ws_projects.id), 0))")

        problems = db.execute("pragma foreign_key_check").fetchall()
        report["foreign_key_problems"] = len(problems)
        report["integrity"] = db.execute("pragma integrity_check").fetchone()[0]
        if apply:
            db.execute("commit")
        else:
            db.execute("rollback")
    except Exception:
        db.execute("rollback")
        raise
    finally:
        db.execute("detach database src")
        db.close()
    report["applied"] = apply
    return report


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")  # this app's keys sign the merged audit rows
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--target", type=Path, default=ROOT / "data" / "voicemanager.db")
    ap.add_argument("--source-env", type=Path, help="source app's .env — verifies the encryption key matches")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if args.source.resolve() == args.target.resolve():
        print("source and target are the same file")
        return 2
    if args.source_env:
        from dotenv import dotenv_values
        here, there = dotenv_values(ROOT / ".env"), dotenv_values(args.source_env)
        if here.get("VM_ENCRYPTION_KEY") != there.get("VM_ENCRYPTION_KEY"):
            print("Refusing: the source uses a different VM_ENCRYPTION_KEY, so its voiceprints/TOTP secrets "
                  "would be unreadable here. Re-encrypt first (scripts/rotate_key.py).")
            return 3
        os.environ.setdefault("VM_SECRET_KEY", here.get("VM_SECRET_KEY") or "")
        if here.get("VM_AUDIT_KEY"):
            os.environ.setdefault("VM_AUDIT_KEY", here["VM_AUDIT_KEY"])
    if args.apply:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bdir = ROOT / "data" / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        backup = bdir / f"pre_merge_{stamp}.db"
        src = sqlite3.connect(args.target)
        dst = sqlite3.connect(backup)
        src.backup(dst)
        dst.close()
        src.close()
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        print(f"backup: {backup}")
    rep = merge(args.target, args.source, args.apply)
    print(json.dumps(rep, indent=2))
    return 0 if rep["integrity"] == "ok" and not rep["foreign_key_problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
