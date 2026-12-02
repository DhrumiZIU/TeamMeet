"""
app/core/embedding/template_manager.py
Encrypted storage and retrieval of speaker sample embeddings, centroids,
and TemplateHistory versions using Fernet encryption.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.embedding.embedder import compute_centroid, l2_normalize
from app.core.security.crypto import decrypt_bytes, encrypt_bytes
from app.db.models import Embedding, TemplateHistory, User


@dataclass
class UserTemplate:
    user_id: str
    username: str
    full_name: str
    role: str
    department: Optional[str]
    centroid: np.ndarray
    samples: List[np.ndarray] = field(default_factory=list)
    model_version: str = "ecapa-voxceleb-v1"
    voice_frozen: bool = False


def vec_to_encrypted_blob(vec: np.ndarray) -> bytes:
    """Serialize float32 vector to bytes and encrypt with Fernet."""
    arr = l2_normalize(vec).astype(np.float32)
    return encrypt_bytes(arr.tobytes())


def encrypted_blob_to_vec(blob: bytes) -> Optional[np.ndarray]:
    """Decrypt Fernet blob to L2-normalized float32 vector; returns None if legacy placeholder."""
    try:
        raw = decrypt_bytes(blob)
    except ValueError:
        return None
    arr = np.frombuffer(raw, dtype=np.float32).copy()
    if len(arr) == 0 or float(np.linalg.norm(arr)) < 1e-8:
        return None
    return l2_normalize(arr)


async def get_user_sample_vectors(
    db: AsyncSession,
    user_id: str,
    model_version: Optional[str] = None,
) -> List[np.ndarray]:
    """Load and decrypt all non-centroid sample vectors for one user."""
    query = select(Embedding).where(
        Embedding.user_id == user_id,
        Embedding.is_centroid == False,
    )
    if model_version:
        query = query.where(Embedding.model_version == model_version)
    rows = (await db.execute(query)).scalars().all()
    vecs: List[np.ndarray] = []
    for row in rows:
        vec = encrypted_blob_to_vec(row.embedding_blob)
        if vec is not None:
            vecs.append(vec)
    return vecs


async def save_sample_embedding(
    db: AsyncSession,
    user_id: str,
    vector: np.ndarray,
    sample_index: Optional[int],
    quality_score: float,
    model_version: str,
    device_profile: Optional[str] = None,
    version: int = 1,
) -> Embedding:
    """Encrypt and save one voice sample embedding row."""
    blob = vec_to_encrypted_blob(vector)
    emb = Embedding(
        user_id=user_id,
        embedding_blob=blob,
        model_version=model_version,
        device_profile=device_profile,
        sample_index=sample_index,
        is_centroid=False,
        version=version,
        quality_score=quality_score,
    )
    db.add(emb)
    return emb


async def recompute_and_save_centroid(
    db: AsyncSession,
    user_id: str,
    model_version: Optional[str] = None,
    reason: str = "enrollment",
) -> Optional[np.ndarray]:
    """
    Compute centroid from decrypted sample vectors, save encrypted centroid,
    and append a rollback-safe snapshot to TemplateHistory.
    """
    mver = model_version or get_config()["embedding"]["model_version"]
    samples = await get_user_sample_vectors(db, user_id, model_version=mver)
    if not samples:
        return None

    centroid = compute_centroid(samples)
    blob = vec_to_encrypted_blob(centroid)

    # Determine next template version and remove active centroid(s)
    existing = (
        await db.execute(
            select(Embedding).where(Embedding.user_id == user_id, Embedding.is_centroid == True)
        )
    ).scalars().all()
    next_version = max((e.version for e in existing), default=0) + 1
    for old in existing:
        await db.delete(old)

    centroid_row = Embedding(
        user_id=user_id,
        embedding_blob=blob,
        model_version=mver,
        is_centroid=True,
        version=next_version,
    )
    db.add(centroid_row)

    db.add(
        TemplateHistory(
            user_id=user_id,
            version=next_version,
            centroid_blob=blob,
            model_version=mver,
            reason=reason,
        )
    )
    return centroid


async def load_enrolled_templates(
    db: AsyncSession,
    expected_model_version: Optional[str] = None,
) -> List[UserTemplate]:
    """
    Load all active enrolled users' centroids and sample vectors for 1:N / 1:1 matching.
    Users whose model_version differs from expected_model_version are flagged and skipped.
    """
    mver = expected_model_version or get_config()["embedding"]["model_version"]

    users_res = await db.execute(
        select(User).where(User.is_active == True, User.voice_registered == True)
    )
    users = {u.id: u for u in users_res.scalars().all()}
    if not users:
        return []

    emb_res = await db.execute(
        select(Embedding).where(
            Embedding.user_id.in_(list(users.keys())),
            Embedding.model_version == mver,
        )
    )

    by_user: Dict[str, dict] = {}
    for row in emb_res.scalars().all():
        vec = encrypted_blob_to_vec(row.embedding_blob)
        if vec is None:
            continue
        bucket = by_user.setdefault(row.user_id, {"centroid": None, "samples": []})
        if row.is_centroid:
            bucket["centroid"] = vec
        else:
            bucket["samples"].append(vec)

    templates: List[UserTemplate] = []
    for uid, data in by_user.items():
        u = users[uid]
        centroid = data["centroid"]
        samples = data["samples"]
        if centroid is None and samples:
            centroid = compute_centroid(samples)
        if centroid is None:
            continue
        templates.append(
            UserTemplate(
                user_id=u.id,
                username=u.username,
                full_name=u.full_name,
                role=u.role.value,
                department=u.department,
                centroid=centroid,
                samples=samples if samples else [centroid],
                model_version=mver,
                voice_frozen=u.voice_frozen,
            )
        )
    return templates
