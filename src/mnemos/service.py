"""High-level Mnemos service facade shared by MCP tools and lifecycle hooks."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .config import load_config, save_config
from .distill import (
    DistillLLMClient,
    find_distill_candidates,
    read_distill_log,
    record_direct_memory_write,
    run_distill,
)
from .embeddings import EmbeddingClient, EmbeddingError
from .index_db import IndexDB
from .maintenance import atomic_merge, check_dream_gate, mark_dream_complete, run_sleep_cycle
from .markdown_store import MarkdownStore, content_fingerprint, parse_iso, utc_now
from .paths import (
    SCOPE_GLOBAL,
    derive_project_key,
    normalize_scope,
    resolve_memory_root,
    resolve_plugin_data,
    resolve_search_scopes,
)
from .sanitize import scan_risks
from .threads_archive import archive_transcript_incremental, grep_threads, list_recent_threads


class MnemosService:
    """Cohesive orchestrator over MarkdownStore, IndexDB, Embeddings, Archive, and Maintenance."""

    def __init__(self, data_dir: Optional[str | Path] = None) -> None:
        self.data_dir = resolve_plugin_data(data_dir)
        self.cfg = load_config(self.data_dir)
        self.memory_root = resolve_memory_root(self.data_dir, self.cfg.get("memory_dir"))
        self.store = MarkdownStore(
            data_dir=self.data_dir,
            memory_root=self.memory_root,
            max_index_lines=int(self.cfg["index_limits"]["max_lines"]),
            max_index_bytes=int(self.cfg["index_limits"]["max_bytes"]),
            temporary_ttl_days=int(self.cfg["retention"]["temporary_ttl_days"]),
            startup_min_importance=float(self.cfg["index_limits"]["startup_min_importance"]),
            max_summary_chars=int(self.cfg["index_limits"]["max_summary_chars"]),
        )
        self.index = IndexDB(self.data_dir / "index.sqlite")
        self.embeddings = EmbeddingClient(self.cfg["embedding"])

    def reload(self) -> None:
        self.cfg = load_config(self.data_dir)
        self.memory_root = resolve_memory_root(self.data_dir, self.cfg.get("memory_dir"))
        self.store = MarkdownStore(
            data_dir=self.data_dir,
            memory_root=self.memory_root,
            max_index_lines=int(self.cfg["index_limits"]["max_lines"]),
            max_index_bytes=int(self.cfg["index_limits"]["max_bytes"]),
            temporary_ttl_days=int(self.cfg["retention"]["temporary_ttl_days"]),
            startup_min_importance=float(self.cfg["index_limits"]["startup_min_importance"]),
            max_summary_chars=int(self.cfg["index_limits"]["max_summary_chars"]),
        )
        self.embeddings = EmbeddingClient(self.cfg["embedding"])

    def save_memory(
        self,
        *,
        title: str,
        content: str,
        mem_type: str = "project",
        scope: str = SCOPE_GLOBAL,
        workspace_path: Optional[str] = None,
        summary: Optional[str] = None,
        durability: str = "permanent",
        expires_at: Optional[str] = None,
        importance: float = 0.5,
        pinned: bool = False,
        tags: Optional[List[str]] = None,
        source: str = "manual",
        source_conversation: Optional[str] = None,
        source_timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        risks = scan_risks(f"{title}\n{summary or ''}\n{content}")
        if risks:
            raise ValueError(
                f"Blocked saving memory because sensitive or injection patterns were detected: {risks}"
            )

        concrete_scope = normalize_scope(scope, workspace_path)

        # Reject exact duplicates in the same scope cleanly
        new_fp = content_fingerprint(content)
        for existing in self.store.list_memories(concrete_scope):
            if content_fingerprint(existing.content) == new_fp:
                return {
                    "duplicate": True,
                    "message": "Identical memory already exists in this scope; no duplicate created.",
                    "memory": existing.to_public_dict(),
                    "index_status": self.store.get_index_status(concrete_scope).to_dict(),
                }

        record, idx_status = self.store.create_memory(
            scope=concrete_scope,
            mem_type=mem_type,
            title=title,
            content=content,
            summary=summary,
            durability=durability,
            expires_at=expires_at,
            importance=importance,
            pinned=pinned,
            tags=tags,
            source=source,
            source_conversation=source_conversation,
            source_timestamp=source_timestamp,
        )

        embedding_warning: Optional[str] = None
        vec_blob: Optional[bytes] = None
        model_key = ""
        if self.embeddings.is_enabled():
            embed_text = f"{record.title}\n{record.summary}\n{' '.join(record.tags)}\n{record.content}".strip()
            try:
                vec_blob = self.embeddings.embed_texts([embed_text], use_batch_timeout=True)[0]
                model_key = self.embeddings.model_key()
            except EmbeddingError as exc:
                embedding_warning = str(exc)

        self.index.upsert_memory(record, vector_blob=vec_blob, model_key=model_key)
        if source == "manual":
            record_direct_memory_write(self.data_dir, conversation_id=source_conversation)
        result: Dict[str, Any] = {
            "duplicate": False,
            "tier": "startup_index" if self.store.is_startup_indexed(record) else "on_demand",
            "memory": record.to_public_dict(),
            "index_status": idx_status.to_dict(),
        }
        if embedding_warning:
            result["embedding_warning"] = embedding_warning
        if idx_status.over_limit:
            result["index_warning"] = (
                f"MEMORY.md exceeded its startup read limit ({idx_status.lines}/{idx_status.max_lines} lines, "
                f"{idx_status.bytes}/{idx_status.max_bytes} bytes). Run /mnemos-dream to consolidate."
            )
        elif idx_status.near_limit:
            result["index_warning"] = (
                f"MEMORY.md is approaching its read limit ({idx_status.lines}/{idx_status.max_lines} lines, "
                f"{idx_status.bytes}/{idx_status.max_bytes} bytes)."
            )
        return result

    def update_memory(
        self,
        *,
        memory_id: str,
        title: Optional[str] = None,
        summary: Optional[str] = None,
        content: Optional[str] = None,
        mem_type: Optional[str] = None,
        durability: Optional[str] = None,
        expires_at: Optional[str] = None,
        clear_expires_at: bool = False,
        importance: Optional[float] = None,
        pinned: Optional[bool] = None,
        tags: Optional[List[str]] = None,
        source_timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        candidate_text = "\n".join(x for x in (title, summary, content) if x)
        risks = scan_risks(candidate_text)
        if risks:
            raise ValueError(f"Blocked updating memory due to detected risks: {risks}")

        record, idx_status = self.store.update_memory(
            memory_id,
            title=title,
            summary=summary,
            content=content,
            mem_type=mem_type,
            durability=durability,
            expires_at=expires_at,
            clear_expires_at=clear_expires_at,
            importance=importance,
            pinned=pinned,
            tags=tags,
            source_timestamp=source_timestamp,
        )

        embedding_warning: Optional[str] = None
        vec_blob: Optional[bytes] = None
        model_key = ""
        if self.embeddings.is_enabled():
            embed_text = f"{record.title}\n{record.summary}\n{' '.join(record.tags)}\n{record.content}".strip()
            try:
                vec_blob = self.embeddings.embed_texts([embed_text], use_batch_timeout=True)[0]
                model_key = self.embeddings.model_key()
            except EmbeddingError as exc:
                embedding_warning = str(exc)

        self.index.upsert_memory(record, vector_blob=vec_blob, model_key=model_key)
        record_direct_memory_write(self.data_dir, conversation_id=record.source_conversation)
        out: Dict[str, Any] = {
            "tier": "startup_index" if self.store.is_startup_indexed(record) else "on_demand",
            "memory": record.to_public_dict(),
            "index_status": idx_status.to_dict(),
        }
        if embedding_warning:
            out["embedding_warning"] = embedding_warning
        return out

    def forget_memory(self, memory_id: str, reason: str = "manual_forget") -> Dict[str, Any]:
        archived, idx_status = self.store.archive_memory(memory_id, reason=reason)
        self.index.delete_memory(memory_id)
        return {
            "archived_memory": archived.to_public_dict(include_content=False),
            "index_status": idx_status.to_dict(),
            "note": f"Moved to 30-day archive; restore anytime with memory_archive_manage(action='restore', memory_id='{memory_id}').",
        }

    def get_memory(
        self,
        *,
        memory_id: Optional[str] = None,
        filename: Optional[str] = None,
        scope: Optional[str] = None,
        workspace_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        rec = None
        if memory_id:
            rec = self.store.find_by_id(memory_id)
        elif filename:
            concrete_scope = normalize_scope(scope or SCOPE_GLOBAL, workspace_path)
            rec = self.store.find_by_filename(concrete_scope, filename)
        else:
            raise ValueError("Provide either memory_id or filename.")
        if rec is None:
            raise KeyError("Memory not found.")
        return {"memory": rec.to_public_dict(include_content=True)}

    def list_memories(
        self,
        *,
        scope: str = "auto",
        workspace_path: Optional[str] = None,
        mem_type: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        self.index.sync_from_markdown(self.store)
        scopes, _ = resolve_search_scopes(scope, workspace_path)
        target_scopes = scopes if scopes else self.store.list_scopes()
        items = []
        for sc in target_scopes:
            for rec in self.store.list_memories(sc):
                if mem_type and rec.type != mem_type:
                    continue
                items.append(rec.to_public_dict(include_content=False))
        items.sort(key=lambda r: (r["importance"], r["modified"]), reverse=True)
        return {
            "scopes": target_scopes,
            "total": len(items),
            "memories": items[:limit],
        }

    def search(
        self,
        *,
        query: str,
        scope: str = "auto",
        workspace_paths: Optional[Iterable[str] | str] = None,
        mem_type: Optional[str] = None,
        limit: Optional[int] = None,
        allow_vector: bool = True,
        increment_access: bool = True,
    ) -> Dict[str, Any]:
        scopes, active_project = resolve_search_scopes(scope, workspace_paths)
        ret_cfg = self.cfg["retrieval"]
        return self.index.hybrid_search(
            store=self.store,
            query=query,
            scopes=scopes,
            active_project_scope=active_project,
            mem_type=mem_type,
            limit=limit or int(ret_cfg["max_results"]),
            min_score=float(ret_cfg["min_score"]),
            min_vector_cosine=float(ret_cfg.get("min_vector_cosine", 0.38)),
            fts_weight=float(ret_cfg["fts_weight"]),
            vector_weight=float(ret_cfg["vector_weight"]),
            project_boost=float(ret_cfg["project_boost"]),
            embedding_client=self.embeddings,
            allow_vector=allow_vector,
            increment_access=increment_access,
        )

    def grep_threads(
        self,
        *,
        pattern: str,
        workspace_path: Optional[str] = None,
        project_only: bool = False,
        conversation_id: Optional[str] = None,
        regex: bool = False,
        case_sensitive: bool = False,
        limit: int = 20,
        context_lines: int = 1,
    ) -> Dict[str, Any]:
        pkey = derive_project_key(workspace_path) if project_only else None
        if project_only and not pkey:
            raise ValueError("Project-only thread search requires workspace_path.")
        return grep_threads(
            self.data_dir,
            pattern,
            project_key=pkey,
            conversation_id=conversation_id,
            regex=regex,
            case_sensitive=case_sensitive,
            limit=limit,
            context_lines=context_lines,
        )

    def archive_transcript(
        self,
        *,
        conversation_id: str,
        transcript_path: str | Path,
        workspace_paths: Optional[Iterable[str] | str] = None,
    ) -> Dict[str, Any]:
        pkey = derive_project_key(workspace_paths)
        return archive_transcript_incremental(
            self.data_dir,
            conversation_id=conversation_id,
            transcript_path=transcript_path,
            project_key=pkey,
        )

    def recent_threads(
        self,
        *,
        workspace_path: Optional[str] = None,
        project_only: bool = False,
        after_last_dream: bool = False,
        since_hours: Optional[float] = None,
        offset: int = 0,
        max_threads: int = 8,
        max_chars_per_thread: int = 4000,
    ) -> Dict[str, Any]:
        pkey = derive_project_key(workspace_path) if project_only else None
        if project_only and not pkey:
            raise ValueError("Project-only thread review requires workspace_path.")
        since_ts: Optional[float] = None
        if after_last_dream:
            lock_path = self.data_dir / ".dream-lock"
            if lock_path.is_file():
                try:
                    import json

                    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
                    dt = parse_iso(lock_data.get("last_completed_at"))
                    if dt is not None:
                        since_ts = dt.timestamp()
                except Exception:
                    pass
        elif since_hours is not None and since_hours > 0:
            since_ts = (utc_now() - timedelta(hours=float(since_hours))).timestamp()

        return list_recent_threads(
            self.data_dir,
            since_ts=since_ts,
            project_key=pkey,
            offset=max(0, offset),
            max_threads=max(1, min(20, int(max_threads))),
            max_chars_per_thread=max(500, min(16000, int(max_chars_per_thread))),
        )

    def distill(
        self,
        *,
        conversation_id: Optional[str] = None,
        dry_run: bool = True,
        force: bool = False,
        show_log: bool = False,
        log_limit: int = 20,
    ) -> Dict[str, Any]:
        if show_log:
            return {"log": read_distill_log(self.data_dir, limit=log_limit)}
        return run_distill(
            self,
            conversation_id=conversation_id,
            dry_run=dry_run,
            force=force,
        )

    def sleep_run(
        self,
        *,
        scope: str = "all",
        workspace_path: Optional[str] = None,
        dry_run: bool = True,
        include_vector: bool = True,
    ) -> Dict[str, Any]:
        scopes, _ = resolve_search_scopes(scope, workspace_path)
        return run_sleep_cycle(
            store=self.store,
            index=self.index,
            cfg=self.cfg,
            embedding_client=self.embeddings,
            scopes=scopes if scopes else None,
            dry_run=dry_run,
            include_vector=include_vector,
        )

    def merge_memories(
        self,
        *,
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
    ) -> Dict[str, Any]:
        return atomic_merge(
            store=self.store,
            index=self.index,
            source_ids=source_ids,
            title=title,
            content=content,
            mem_type=mem_type,
            summary=summary,
            durability=durability,
            expires_at=expires_at,
            importance=importance,
            pinned=pinned,
            tags=tags,
            embedding_client=self.embeddings,
        )

    def archive_manage(self, *, action: str, memory_id: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        if action == "list":
            items = [r.to_public_dict(include_content=False) for r in self.store.list_archive(limit=limit)]
            return {"count": len(items), "archived": items}
        if action == "restore":
            if not memory_id:
                raise ValueError("memory_id is required for restore.")
            restored, idx_status = self.store.restore_memory(memory_id)
            vec_blob = None
            model_key = ""
            if self.embeddings.is_enabled():
                embed_text = f"{restored.title}\n{restored.summary}\n{' '.join(restored.tags)}\n{restored.content}".strip()
                try:
                    vec_blob = self.embeddings.embed_texts([embed_text], use_batch_timeout=True)[0]
                    model_key = self.embeddings.model_key()
                except EmbeddingError:
                    pass
            self.index.upsert_memory(restored, vector_blob=vec_blob, model_key=model_key)
            return {
                "restored_memory": restored.to_public_dict(),
                "index_status": idx_status.to_dict(),
            }
        raise ValueError(f"Unsupported archive action: {action!r}. Expected 'list' or 'restore'.")

    def admin(
        self,
        *,
        action: str,
        workspace_path: Optional[str] = None,
        config_patch: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if action == "stats":
            sync_info = self.index.sync_from_markdown(self.store)
            scopes = [SCOPE_GLOBAL]
            pkey = derive_project_key(workspace_path)
            if pkey:
                scopes.append(f"project:{pkey}")
            indexes = {sc: self.store.get_index_status(sc).to_dict() for sc in scopes}
            threads_dir = self.data_dir / "threads"
            thread_count = len(list(threads_dir.glob("*.md"))) if threads_dir.is_dir() else 0
            dist_cfg = self.cfg["distill"]
            dist_client = DistillLLMClient(dist_cfg)
            ready_batches, _ = find_distill_candidates(self.data_dir, dist_cfg, force=False)
            return {
                "data_dir": str(self.data_dir),
                "memory_root": str(self.memory_root),
                "active_project_key": pkey,
                "counts_by_scope": self.index.count_by_scope(),
                "indexes": indexes,
                "archive_count": len(self.store.list_archive(limit=500)),
                "archived_threads_count": thread_count,
                "codex_archive_threads": self.cfg["codex"]["archive_threads"],
                "retrieval": self.cfg["retrieval"],
                "vector_status": self.index.vector_status(self.embeddings),
                "distill_status": {
                    "enabled": bool(dist_cfg.get("enabled", False)),
                    "configured": dist_client.is_configured(),
                    "provider": dist_client.provider,
                    "model": dist_client.model or None,
                    "eligible_conversations_now": len(ready_batches),
                },
                "dream_gate": check_dream_gate(self.data_dir, self.cfg["dream"], ignore_throttle=True),
                "sync": sync_info,
            }
        if action == "configure":
            if not isinstance(config_patch, dict):
                raise ValueError("config_patch object is required for action='configure'.")
            updated = save_config(self.data_dir, config_patch)
            self.reload()
            if "index_limits" in config_patch:
                for sc in self.store.list_scopes():
                    self.store.rebuild_scope_index(sc)
            return {
                "config": updated,
                "memory_root": str(self.memory_root),
                "vector_status": self.index.vector_status(self.embeddings),
            }
        if action == "rebuild_index":
            sync_info = self.index.sync_from_markdown(self.store, force_full=True)
            rebuilt_indexes = [self.store.rebuild_scope_index(sc).to_dict() for sc in self.store.list_scopes()]
            return {"sync": sync_info, "indexes": rebuilt_indexes}
        if action == "rebuild_embeddings":
            return self.index.rebuild_embeddings(self.store, self.embeddings)
        if action == "mark_dream_complete":
            return {"dream_lock": mark_dream_complete(self.data_dir)}
        raise ValueError(
            f"Unsupported admin action: {action!r}. Expected 'stats', 'configure', "
            "'rebuild_index', 'rebuild_embeddings', or 'mark_dream_complete'."
        )
