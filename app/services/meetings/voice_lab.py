"""
Voice Lab: calibration wizard orchestration + cross-user drift dashboard (admin only).

Calibration/evaluation runs execute app/services/meetings/voice_lab_runner.py in a subprocess built
from an ARGUMENT LIST with a hard timeout (never shell=True). Results are stored in
voice_calibration_runs; thresholds are only PROPOSED — the admin applies them through the existing
PATCH /settings (admin + step-up). Datasets are directories under voice_lab.dataset_root (default
data/eval) laid out as <dataset>/<speaker>/*.wav|*.webm; names are validated (no traversal).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import List, Optional

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import BASE_DIR, get_config, resolve_path
from app.core.security.audit import write_audit
from app.core.security.auth import utcnow
from app.db.models import RoleEnum, TemplateHistory, User
from app.db.models_meetings import VoiceCalibrationRun
from app.services.drift import get_user_drift_health

logger = logging.getLogger("taskmeet.voice_lab")
_DATASET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_AUDIO_EXT = (".wav", ".webm")
_JOBS: set = set()


def lab_cfg() -> dict:
    return get_config().get("voice_lab", {}) or {}


def dataset_root() -> Path:
    return Path(resolve_path(lab_cfg().get("dataset_root", "data/eval"))).resolve()


def resolve_dataset(name: str) -> Path:
    if not name or not _DATASET_RE.match(name) or name in (".", ".."):
        raise HTTPException(status_code=422, detail="Invalid dataset name")
    root = dataset_root()
    p = (root / name).resolve()
    if p.parent != root or not p.is_dir():
        raise HTTPException(status_code=404, detail="Dataset not found")
    return p


def _describe(p: Path) -> dict:
    speakers, files = 0, 0
    for spk in sorted(p.iterdir()):
        if spk.is_dir():
            n = sum(1 for f in spk.iterdir() if f.suffix.lower() in _AUDIO_EXT and f.is_file())
            if n:
                speakers += 1
                files += n
    return {"name": p.name, "speakers": speakers, "files": files, "usable": speakers >= 2 and files >= 4}


def list_datasets() -> List[dict]:
    root = dataset_root()
    if not root.is_dir():
        return []
    return [_describe(p) for p in sorted(root.iterdir()) if p.is_dir() and _DATASET_RE.match(p.name)]


def build_proposal(result: dict) -> Optional[dict]:
    cal = result.get("calibration")
    if not cal:
        return None
    m = get_config()["matching"]
    thr = float(cal["threshold_at_target_far"])
    sim = round(min(0.95, max(0.25, thr)), 4)
    step = round(min(0.90, max(0.15, sim - 0.08)), 4)
    if step >= sim:
        step = round(max(0.15, sim - 0.05), 4)
    return {
        "similarity_threshold": sim,
        "step_up_threshold": step,
        "target_far": float(m.get("target_far", 0.01)),
        "expected_far": cal["far_at_target"],
        "expected_frr": cal["frr_at_target"],
        "eer": cal["eer"],
        "current": {"similarity_threshold": m.get("similarity_threshold"), "step_up_threshold": m.get("step_up_threshold")},
        "rationale": (f"Lowest-FRR threshold with FAR <= {float(m.get('target_far', 0.01)) * 100:.1f}% on this dataset "
                      f"(FAR {cal['far_at_target'] * 100:.2f}%, FRR {cal['frr_at_target'] * 100:.2f}%). "
                      "Step-up band sits 0.08 below. Review before applying — never applied automatically."),
        "apply_via": "PATCH /settings (admin + step-up)",
    }


def _run_subprocess(dataset_dir: Path, kind: str, timeout: float) -> dict:
    tmp = Path(resolve_path(get_config().get("app", {}).get("temp_dir", "data/temp")))
    tmp.mkdir(parents=True, exist_ok=True)
    out_json = tmp / f"voice_lab_{secrets.token_hex(8)}.json"
    cmd = [sys.executable, "-m", "app.services.meetings.voice_lab_runner",
           "--dataset", str(dataset_dir), "--kind", kind, "--out", str(out_json)]
    try:
        proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=timeout, shell=False)
        if not out_json.exists():
            raise RuntimeError((proc.stderr or "runner produced no output").strip()[-400:])
        data = json.loads(out_json.read_text(encoding="utf-8"))
    finally:
        out_json.unlink(missing_ok=True)
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


async def execute_run(run_id: str, dataset_dir: Path, kind: str, actor_id: str, session_factory) -> None:
    timeout = float(lab_cfg().get("calibration_timeout_seconds", 900))
    result, error = None, None
    try:
        result = await asyncio.to_thread(_run_subprocess, dataset_dir, kind, timeout)
    except subprocess.TimeoutExpired:
        error = f"Timed out after {int(timeout)} s"
    except Exception as exc:
        error = str(exc)[:500] or type(exc).__name__
    async with session_factory() as db:
        run = await db.get(VoiceCalibrationRun, run_id)
        if run is None:
            return
        run.finished_at = utcnow()
        if error:
            run.status, run.error = "failed", error
            await write_audit(db, "voice_calibration_failed", actor_id=actor_id, target_id=run_id,
                              details={"dataset": run.dataset, "kind": kind})
        else:
            proposal = build_proposal(result)
            run.status = "done"
            run.result_json = json.dumps(result)
            run.proposal_json = json.dumps(proposal) if proposal else None
            await write_audit(db, "voice_calibration_completed", actor_id=actor_id, target_id=run_id,
                              details={"dataset": run.dataset, "kind": kind,
                                       "eer": (result.get("calibration") or {}).get("eer")})
            if proposal:
                await write_audit(db, "voice_threshold_proposed", actor_id=actor_id, target_id=run_id,
                                  details={"similarity_threshold": proposal["similarity_threshold"],
                                           "step_up_threshold": proposal["step_up_threshold"]})
        await db.commit()


def start_run_task(run_id: str, dataset_dir: Path, kind: str, actor_id: str, session_factory) -> asyncio.Task:
    task = asyncio.create_task(execute_run(run_id, dataset_dir, kind, actor_id, session_factory))
    _JOBS.add(task)
    task.add_done_callback(_JOBS.discard)
    return task


def run_to_dict(run: VoiceCalibrationRun, full: bool = True) -> dict:
    d = {"id": run.id, "kind": run.kind, "dataset": run.dataset, "status": run.status,
         "started_at": run.started_at.isoformat() if run.started_at else None,
         "finished_at": run.finished_at.isoformat() if run.finished_at else None, "error": run.error}
    res = json.loads(run.result_json) if run.result_json else None
    d["proposal"] = json.loads(run.proposal_json) if run.proposal_json else None
    if res:
        cal = res.get("calibration") or {}
        d["summary"] = {k: cal.get(k) for k in ("eer", "min_dcf", "threshold_at_target_far", "far_at_target",
                                                "frr_at_target")} | {"accuracy": (res.get("evaluation") or {}).get("accuracy")}
        if full:
            d["result"] = res
    return d


async def drift_overview(db: AsyncSession) -> dict:
    users = list((await db.execute(select(User).where(User.is_active == True, User.voice_registered == True,  # noqa: E712
                                                      User.role != RoleEnum.admin).order_by(User.full_name))).scalars().all())
    since = utcnow() - timedelta(days=30)
    adapt_rows = (await db.execute(select(TemplateHistory.user_id, func.count()).where(
        TemplateHistory.reason == "drift_ema", TemplateHistory.created_at >= since).group_by(TemplateHistory.user_id))).all()
    adapt = {uid: int(n) for uid, n in adapt_rows}
    rows = []
    for u in users:
        h = await get_user_drift_health(db, u)
        rows.append({
            "user_id": u.id, "full_name": u.full_name, "username": u.username, "department": u.department,
            "voice_frozen": bool(u.voice_frozen), "current_version": h["current_version"],
            "model_version": h["model_version"], "model_mismatch": h["model_mismatch"],
            "overdue_re_enrollment": h["overdue_re_enrollment"], "recent_reject_ratio": h["recent_reject_ratio"],
            "high_frr_alert": h["high_frr_alert"], "needs_re_enrollment": h["needs_re_enrollment"],
            "adaptations_30d": adapt.get(u.id, 0),
            "last_re_enroll_at": u.last_re_enroll_at.isoformat() if u.last_re_enroll_at else None,
            "re_enroll_due_at": u.re_enroll_due_at.isoformat() if u.re_enroll_due_at else None,
        })
    return {
        "users": rows,
        "totals": {
            "enrolled": len(rows),
            "needs_re_enrollment": sum(1 for r in rows if r["needs_re_enrollment"]),
            "high_frr": sum(1 for r in rows if r["high_frr_alert"]),
            "model_mismatch": sum(1 for r in rows if r["model_mismatch"]),
            "frozen": sum(1 for r in rows if r["voice_frozen"]),
            "adaptations_30d": sum(r["adaptations_30d"] for r in rows),
        },
        "drift_config": {k: get_config().get("drift", {}).get(k) for k in
                         ("adaptation_enabled", "ema_alpha", "max_updates_per_week", "min_score_for_adapt")},
    }
