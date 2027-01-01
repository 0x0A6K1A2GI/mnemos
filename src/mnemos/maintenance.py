"""Sleep cleanup (Layer 1 & 2), atomic merge (PM-508 safe), and Auto Dream gates."""

from __future__ import annotations

import contextlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .embeddings import EmbeddingClient, EmbeddingError, cosine_normalized, unpack_vector
from .index_db import IndexDB
from .markdown_store import (
    IndexStatus,
    MarkdownStore,
    MemoryRecord,
    atomic_write_text,
    content_fingerprint,
    iso_utc,
    parse_iso,
    utc_now,
)
from .sanitize import scan_risks

MAX_VECTOR_CLUSTER_ITEMS = 500


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock_data(lock_path: Path) -> Dict[str, Any]:
    if not lock_path.is_file():
        return {}
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def check_dream_gate(
    data_dir: Path,
    dream_cfg: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
    ignore_throttle: bool = False,
) -> Dict[str, Any]:
    """Evaluate Claude Code-style four-gate consolidation trigger (cheapest first)."""
    current = now or utc_now()
    lock_path = data_dir / ".dream-lock"
    data = _read_lock_data(lock_path)

    min_hours = float(dream_cfg.get("min_hours", 24))
    min_sessions = int(dream_cfg.get("min_sessions", 5))
    throttle_min = float(dream_cfg.get("scan_throttle_minutes", 10))
    lock_ttl_s = float(dream_cfg.get("lock_ttl_seconds", 3600))

    last_completed = parse_iso(data.get("last_completed_at"))
    hours_since = (
        (current - last_completed).total_seconds() / 3600.0
        if last_completed is not None
        else None
    )

    # Gate 1: Time gate (cheapest)
    if hours_since is not None and hours_since < min_hours:
        return {
            "ready": False,
            "reason": "time_gate",
            "hours_since_last_dream": round(hours_since, 2),
            "min_hours": min_hours,
            "min_sessions": min_sessions,
        }

    # Gate 2: Scan throttle
    last_scan = parse_iso(data.get("last_scan_at"))
    if not ignore_throttle and last_scan is not None:
        if (current - last_scan).total_seconds() < throttle_min * 60.0:
            return {
                "ready": False,
                "reason": "scan_throttled",
                "hours_since_last_dream": round(hours_since, 2) if hours_since is not None else None,
            }

    # Gate 3: Session count gate
    threads_dir = data_dir / "threads"
    new_sessions = 0
    if threads_dir.is_dir():
        cutoff_ts = last_completed.timestamp() if last_completed is not None else 0.0
        for p in threads_dir.glob("*.md"):
            try:
                if p.stat().st_mtime > cutoff_ts:
                    new_sessions += 1
            except OSError:
                continue

    if not ignore_throttle:
        data["last_scan_at"] = iso_utc(current)
        with contextlib.suppress(OSError):
            atomic_write_text(lock_path, json.dumps(data, indent=2) + "\n")

    if new_sessions < min_sessions:
        return {
            "ready": False,
            "reason": "session_gate",
            "hours_since_last_dream": round(hours_since, 2) if hours_since is not None else None,
            "new_sessions_since_last_dream": new_sessions,
            "min_sessions": min_sessions,
        }

    # Gate 4: Active lock check (with 1h TTL stale-holder reclaim)
    holder_pid = int(data.get("holder_pid") or 0)
    acquired_at = parse_iso(data.get("acquired_at"))
    if holder_pid and acquired_at is not None:
        age_s = (current - acquired_at).total_seconds()
        if age_s < lock_ttl_s and _pid_alive(holder_pid):
            return {
                "ready": False,
                "reason": "lock_held",
                "holder_pid": holder_pid,
                "new_sessions_since_last_dream": new_sessions,
            }

    return {
        "ready": True,
        "reason": "all_gates_passed",
        "hours_since_last_dream": round(hours_since, 2) if hours_since is not None else None,
        "new_sessions_since_last_dream": new_sessions,
        "min_hours": min_hours,
        "min_sessions": min_sessions,
    }


def mark_dream_complete(data_dir: Path, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Record a completed consolidation cycle in .dream-lock and clear any holder PID."""
    current = now or utc_now()
    lock_path = data_dir / ".dream-lock"
    data = _read_lock_data(lock_path)
    data["last_completed_at"] = iso_utc(current)
    data["last_scan_at"] = iso_utc(current)
    data["holder_pid"] = None
    data["acquired_at"] = None
    atomic_write_text(lock_path, json.dumps(data, indent=2) + "\n")
    return data


def _survivor_rank(rec: MemoryRecord) -> Tuple[float, int, str]:
    return (float(rec.importance), int(rec.access_count), rec.modified)


class _UnionFind:
    def __init__(self, items: List[str]) -> None:
        self.parent = {x: x for x in items}

    def find(self, x: str) -> str:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def run_sleep_cycle(
    *,
    store: MarkdownStore,
    index: IndexDB,
    cfg: Dict[str, Any],
    embedding_client: Optional[EmbeddingClient] = None,
    scopes: Optional[List[str]] = None,
    dry_run: bool = True,
    include_vector: bool = True,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Run Layer 1 (exact dedup + TTL) and Layer 2 (same-scope vector clustering)."""
    current = now or utc_now()
    index.sync_from_markdown(store)

    target_scopes = scopes if scopes else store.list_scopes()
    temp_ttl = int(cfg["retention"]["temporary_ttl_days"])
    archive_ttl = int(cfg["retention"]["archive_retention_days"])
    dup_thresh = float(cfg["dream"]["similarity_duplicate_threshold"])
    cand_low = float(cfg["dream"]["similarity_candidate_low"])

    to_archive: List[Dict[str, Any]] = []
    merge_candidates: List[Dict[str, Any]] = []

    for scope in target_scopes:
        records = store.list_memories(scope)
        if not records:
            continue

        archived_ids_in_scope: set[str] = set()

        # Layer 1A: Expired temporary memories (strictly within this scope)
        for rec in records:
            if rec.durability != "temporary":
                continue
            exp_dt = parse_iso(rec.expires_at)
            if exp_dt is None:
                created_dt = parse_iso(rec.created_at)
                if created_dt is not None:
                    exp_dt = created_dt + timedelta(days=temp_ttl)
            if exp_dt is not None and exp_dt <= current:
                archived_ids_in_scope.add(rec.id)
                to_archive.append(
                    {
                        "id": rec.id,
                        "scope": scope,
                        "title": rec.title,
                        "reason": "layer1_temporary_expired",
                        "replaced_by": None,
                    }
                )

        # Layer 1B: Exact-content deduplication strictly inside the same scope (PM-603 safe)
        by_hash: Dict[str, List[MemoryRecord]] = {}
        for rec in records:
            if rec.id in archived_ids_in_scope:
                continue
            by_hash.setdefault(content_fingerprint(rec.content), []).append(rec)

        for group in by_hash.values():
            if len(group) < 2:
                continue
            group.sort(key=_survivor_rank, reverse=True)
            survivor = group[0]
            for dup in group[1:]:
                archived_ids_in_scope.add(dup.id)
                to_archive.append(
                    {
                        "id": dup.id,
                        "scope": scope,
                        "title": dup.title,
                        "reason": "layer1_exact_duplicate",
                        "replaced_by": survivor.id,
                    }
                )

        # Layer 2: Same-scope vector clustering (no LLM)
        if include_vector and embedding_client and embedding_client.is_enabled():
            remaining = [r for r in records if r.id not in archived_ids_in_scope]
            by_id = {r.id: r for r in remaining}
            vec_pairs = [
                (mid, unpack_vector(blob))
                for mid, blob in index.get_vectors_for_scope(scope, embedding_client.model_key())
                if mid in by_id
            ][:MAX_VECTOR_CLUSTER_ITEMS]

            if len(vec_pairs) >= 2:
                ids = [mid for mid, _ in vec_pairs]
                uf_dup = _UnionFind(ids)
                uf_cand = _UnionFind(ids)
                pair_max_cos: Dict[str, float] = {}

                for i in range(len(vec_pairs)):
                    id_a, va = vec_pairs[i]
                    for j in range(i + 1, len(vec_pairs)):
                        id_b, vb = vec_pairs[j]
                        cos = cosine_normalized(va, vb)
                        if cos >= dup_thresh:
                            uf_dup.union(id_a, id_b)
                        if cos >= cand_low:
                            uf_cand.union(id_a, id_b)
                            pair_max_cos[id_a] = max(pair_max_cos.get(id_a, 0.0), cos)
                            pair_max_cos[id_b] = max(pair_max_cos.get(id_b, 0.0), cos)

                # Near-duplicates (>= dup_thresh): keep highest-ranked survivor, archive rest
                dup_clusters: Dict[str, List[MemoryRecord]] = {}
                for mid in ids:
                    dup_clusters.setdefault(uf_dup.find(mid), []).append(by_id[mid])
                for cluster in dup_clusters.values():
                    if len(cluster) < 2:
                        continue
                    cluster.sort(key=_survivor_rank, reverse=True)
                    survivor = cluster[0]
                    for dup in cluster[1:]:
                        if dup.id in archived_ids_in_scope:
                            continue
                        archived_ids_in_scope.add(dup.id)
                        to_archive.append(
                            {
                                "id": dup.id,
                                "scope": scope,
                                "title": dup.title,
                                "reason": "layer2_vector_near_duplicate",
                                "replaced_by": survivor.id,
                                "max_cosine": round(pair_max_cos.get(dup.id, dup_thresh), 4),
                            }
                        )

                # Semantic merge candidates ([cand_low, dup_thresh)) for memory-dreamer subagent
                cand_clusters: Dict[str, List[MemoryRecord]] = {}
                for mid in ids:
                    if mid in archived_ids_in_scope:
                        continue
                    cand_clusters.setdefault(uf_cand.find(mid), []).append(by_id[mid])
                for cluster in cand_clusters.values():
                    if len(cluster) < 2:
                        continue
                    cluster.sort(key=_survivor_rank, reverse=True)
                    merge_candidates.append(
                        {
                            "scope": scope,
                            "max_cosine": round(max(pair_max_cos.get(r.id, cand_low) for r in cluster), 4),
                            "entries": [
                                {
                                    "id": r.id,
                                    "type": r.type,
                                    "title": r.title,
                                    "summary": r.summary,
                                    "modified": r.modified,
                                }
                                for r in cluster
                            ],
                        }
                    )

    applied_archived: List[Dict[str, Any]] = []
    purged_archive_count = 0
    if not dry_run:
        for item in to_archive:
            try:
                store.archive_memory(
                    item["id"],
                    reason=item["reason"],
                    replaced_by=item.get("replaced_by"),
                )
                index.delete_memory(item["id"])
                applied_archived.append(item)
            except KeyError:
                continue
        purged_archive_count = store.purge_expired_archive(retention_days=archive_ttl)

    return {
        "dry_run": dry_run,
        "scopes_scanned": target_scopes,
        "archive_candidates": to_archive if dry_run else applied_archived,
        "archived_count": 0 if dry_run else len(applied_archived),
        "purged_old_archive_count": purged_archive_count,
        "merge_candidates": merge_candidates,
    }


def atomic_merge(
    *,
    store: MarkdownStore,
    index: IndexDB,
    source_ids: List[str],
    title: str,
    content: str,
    mem_type: str,
    summary: Optional[str] = None,
    durability: str = "permanent",
    expires_at: Optional[str] = None,
    importance: Optional[float] = None,
    pinned: Optional[bool] = None,
    tags: Optional[List[str]] = None,
    embedding_client: Optional[EmbeddingClient] = None,
) -> Dict[str, Any]:
    """Synthesize multiple same-scope memories into one atomically (Alma PM-508 safe).

    Guarantees: if embedding, file creation, or SQLite indexing fails, no source
    memories are archived and any partial new artifacts are rolled back.
    """
    unique_ids = list(dict.fromkeys(mid.strip() for mid in source_ids if mid and mid.strip()))
    if not unique_ids:
        raise ValueError("source_ids must contain at least one memory ID.")

    risks = scan_risks(f"{title}\n{summary or ''}\n{content}")
    if risks:
        raise ValueError(f"Refused to save synthesized memory due to detected risks: {risks}")

    sources: List[MemoryRecord] = []
    for mid in unique_ids:
        rec = store.find_by_id(mid)
        if rec is None:
            raise KeyError(f"Source memory not found: {mid}")
        sources.append(rec)

    scopes = {r.scope for r in sources}
    if len(scopes) != 1:
        raise ValueError(
            f"Refused cross-scope merge across {sorted(scopes)}. All source_ids must share the same scope."
        )
    target_scope = next(iter(scopes))

    merged_importance = (
        max(0.0, min(1.0, float(importance)))
        if importance is not None
        else max(r.importance for r in sources)
    )
    merged_pinned = bool(pinned) if pinned is not None else any(r.pinned for r in sources)
    if tags is None:
        merged_tags = list(dict.fromkeys(t for r in sources for t in r.tags))
    else:
        merged_tags = tags

    # Step 1: Compute new vector BEFORE mutating anything on disk (prevents PM-508 data loss)
    vec_blob: Optional[bytes] = None
    model_key = ""
    if embedding_client and embedding_client.is_enabled():
        embed_text = f"{title}\n{summary or ''}\n{' '.join(merged_tags)}\n{content}".strip()
        try:
            vec_blob = embedding_client.embed_texts([embed_text], use_batch_timeout=True)[0]
            model_key = embedding_client.model_key()
        except EmbeddingError as exc:
            raise RuntimeError(f"Merge aborted before archiving sources: embedding failed ({exc})") from exc

    # Step 2: Create synthesized Markdown record & update SQLite index; rollback on any failure
    new_record: Optional[MemoryRecord] = None
    idx_status: Optional[IndexStatus] = None
    try:
        new_record, idx_status = store.create_memory(
            scope=target_scope,
            mem_type=mem_type,
            title=title,
            content=content,
            summary=summary,
            durability=durability,
            expires_at=expires_at,
            importance=merged_importance,
            pinned=merged_pinned,
            tags=merged_tags,
            source="dream",
            source_timestamp=max((r.source_timestamp or r.created_at) for r in sources),
        )
        # Verify the newly created file is readable before proceeding
        if new_record.file_path is None or not new_record.file_path.is_file():
            raise OSError("Synthesized memory file verification failed.")
        index.upsert_memory(new_record, vector_blob=vec_blob, model_key=model_key)
    except Exception:
        if new_record is not None:
            if new_record.file_path and new_record.file_path.exists():
                with contextlib.suppress(OSError):
                    new_record.file_path.unlink()
            with contextlib.suppress(Exception):
                index.delete_memory(new_record.id)
            with contextlib.suppress(Exception):
                store.rebuild_scope_index(target_scope)
        raise

    # Step 3: Only after new record is durable and indexed, archive the source memories
    archived_ids: List[str] = []
    for rec in sources:
        store.archive_memory(rec.id, reason="dream_merge", replaced_by=new_record.id)
        index.delete_memory(rec.id)
        archived_ids.append(rec.id)
    idx_status = store.rebuild_scope_index(target_scope)

    return {
        "merged_memory": new_record.to_public_dict(),
        "archived_source_ids": archived_ids,
        "index_status": idx_status.to_dict(),
    }
