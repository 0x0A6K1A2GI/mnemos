"""Rebuildable SQLite FTS5 (trigram + unicode61) and float32 BLOB vector index."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .embeddings import EmbeddingClient, EmbeddingError, cosine_normalized, unpack_vector
from .markdown_store import MarkdownStore, MemoryRecord, content_fingerprint, iso_utc, parse_markdown

SCHEMA_VERSION = "1"
RRF_K = 60.0
MIN_VECTOR_COSINE = 0.25

_CJK_CHUNK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_./+-]+")


def _escape_fts_phrase(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def build_trigram_query(query: str) -> Optional[str]:
    """Build a safe FTS5 trigram MATCH expression (requires terms >= 3 chars)."""
    terms: List[str] = []
    for chunk in _CJK_CHUNK_RE.findall(query):
        if len(chunk) >= 3:
            # Break long CJK phrases into overlapping 3-char grams if very long so partial matches score.
            if len(chunk) <= 6:
                terms.append(_escape_fts_phrase(chunk))
            else:
                # Include both 3-char windows and 4-char windows capped to keep query fast.
                seen = set()
                for i in range(0, min(len(chunk) - 2, 18), 2):
                    gram = chunk[i : i + 3]
                    if gram not in seen:
                        seen.add(gram)
                        terms.append(_escape_fts_phrase(gram))
    for tok in _ASCII_TOKEN_RE.findall(query):
        if len(tok) >= 3:
            terms.append(_escape_fts_phrase(tok))
    if not terms:
        return None
    # Deduplicate preserving order
    unique = list(dict.fromkeys(terms))[:16]
    return " OR ".join(unique)


def build_unicode_query(query: str) -> Optional[str]:
    """Build a safe FTS5 unicode61 MATCH expression for words and identifiers."""
    terms: List[str] = []
    for tok in _ASCII_TOKEN_RE.findall(query):
        clean = tok.strip("./+-")
        if len(clean) >= 2:
            terms.append(_escape_fts_phrase(clean))
    for chunk in _CJK_CHUNK_RE.findall(query):
        if len(chunk) >= 2:
            terms.append(_escape_fts_phrase(chunk))
    if not terms:
        return None
    unique = list(dict.fromkeys(terms))[:16]
    return " OR ".join(unique)


def extract_like_terms(query: str) -> List[str]:
    """Fallback exact substring terms for short queries (< 3 chars) or punctuation-heavy terms."""
    terms: List[str] = []
    for chunk in _CJK_CHUNK_RE.findall(query):
        if len(chunk) >= 1:
            if len(chunk) <= 4:
                terms.append(chunk)
            else:
                for i in range(0, min(len(chunk) - 1, 12), 2):
                    terms.append(chunk[i : i + 2])
    for tok in _ASCII_TOKEN_RE.findall(query):
        if len(tok) >= 2:
            terms.append(tok)
    if not terms and query.strip():
        terms.append(query.strip())
    return list(dict.fromkeys(terms))[:8]


class IndexDB:
    """SQLite WAL index storing metadata, dual FTS5 tables, and normalized vectors."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def _init_schema(self) -> None:
        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS memories_meta (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                type TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                content TEXT NOT NULL,
                durability TEXT NOT NULL,
                expires_at TEXT,
                importance REAL NOT NULL,
                tags_text TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                file_path TEXT NOT NULL UNIQUE,
                file_mtime REAL NOT NULL,
                content_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                modified TEXT NOT NULL,
                access_count INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories_meta(scope)",
            "CREATE INDEX IF NOT EXISTS idx_memories_scope_hash ON memories_meta(scope, content_hash)",
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts_trigram USING fts5(
                id UNINDEXED,
                scope UNINDEXED,
                title,
                summary,
                tags_text,
                content,
                tokenize='trigram'
            )
            """,
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts_unicode USING fts5(
                id UNINDEXED,
                scope UNINDEXED,
                title,
                summary,
                tags_text,
                content,
                tokenize='unicode61 remove_diacritics 2'
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS memory_vectors (
                memory_id TEXT PRIMARY KEY REFERENCES memories_meta(id) ON DELETE CASCADE,
                model_key TEXT NOT NULL,
                dim INTEGER NOT NULL,
                vec BLOB NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ]
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            for stmt in ddl_statements:
                con.execute(stmt)
            con.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def get_meta(self, key: str, default: str = "") -> str:
        con = self._connect()
        try:
            row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default
        finally:
            con.close()

    def set_meta(self, key: str, value: str) -> None:
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def _upsert_row_tx(self, con: sqlite3.Connection, rec: MemoryRecord, mtime: float) -> None:
        tags_text = " ".join(rec.tags)
        tags_json = json.dumps(rec.tags, ensure_ascii=False)
        chash = content_fingerprint(rec.content)
        fpath = str(rec.file_path.resolve()) if rec.file_path else ""

        # Keep existing access_count if DB value is higher than file value
        existing = con.execute("SELECT access_count FROM memories_meta WHERE id = ?", (rec.id,)).fetchone()
        access_count = max(int(rec.access_count), int(existing["access_count"]) if existing else 0)

        con.execute("DELETE FROM memories_fts_trigram WHERE id = ?", (rec.id,))
        con.execute("DELETE FROM memories_fts_unicode WHERE id = ?", (rec.id,))
        con.execute(
            """
            INSERT INTO memories_meta (
                id, scope, type, title, summary, content, durability, expires_at,
                importance, tags_text, tags_json, file_path, file_mtime, content_hash,
                created_at, modified, access_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                scope=excluded.scope,
                type=excluded.type,
                title=excluded.title,
                summary=excluded.summary,
                content=excluded.content,
                durability=excluded.durability,
                expires_at=excluded.expires_at,
                importance=excluded.importance,
                tags_text=excluded.tags_text,
                tags_json=excluded.tags_json,
                file_path=excluded.file_path,
                file_mtime=excluded.file_mtime,
                content_hash=excluded.content_hash,
                created_at=excluded.created_at,
                modified=excluded.modified,
                access_count=excluded.access_count
            """,
            (
                rec.id,
                rec.scope,
                rec.type,
                rec.title,
                rec.summary,
                rec.content,
                rec.durability,
                rec.expires_at,
                rec.importance,
                tags_text,
                tags_json,
                fpath,
                mtime,
                chash,
                rec.created_at,
                rec.modified,
                access_count,
            ),
        )
        con.execute(
            "INSERT INTO memories_fts_trigram(id, scope, title, summary, tags_text, content) VALUES (?, ?, ?, ?, ?, ?)",
            (rec.id, rec.scope, rec.title, rec.summary, tags_text, rec.content),
        )
        con.execute(
            "INSERT INTO memories_fts_unicode(id, scope, title, summary, tags_text, content) VALUES (?, ?, ?, ?, ?, ?)",
            (rec.id, rec.scope, rec.title, rec.summary, tags_text, rec.content),
        )

    def _delete_id_tx(self, con: sqlite3.Connection, memory_id: str) -> None:
        con.execute("DELETE FROM memories_fts_trigram WHERE id = ?", (memory_id,))
        con.execute("DELETE FROM memories_fts_unicode WHERE id = ?", (memory_id,))
        con.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (memory_id,))
        con.execute("DELETE FROM memories_meta WHERE id = ?", (memory_id,))

    def upsert_memory(
        self,
        rec: MemoryRecord,
        vector_blob: Optional[bytes] = None,
        model_key: str = "",
    ) -> None:
        mtime = rec.file_path.stat().st_mtime if rec.file_path and rec.file_path.exists() else 0.0
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            self._upsert_row_tx(con, rec, mtime)
            if vector_blob is not None and model_key:
                dim = len(vector_blob) // 4
                con.execute(
                    """
                    INSERT OR REPLACE INTO memory_vectors(memory_id, model_key, dim, vec, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (rec.id, model_key, dim, vector_blob, iso_utc()),
                )
                con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_model_key', ?)", (model_key,))
                con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_dim', ?)", (str(dim),))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def delete_memory(self, memory_id: str) -> None:
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            self._delete_id_tx(con, memory_id)
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def sync_from_markdown(self, store: MarkdownStore, force_full: bool = False) -> Dict[str, int]:
        """Incrementally sync Markdown files on disk into SQLite FTS5 index."""
        disk_files = store.iter_memory_files(None)
        disk_map: Dict[str, Tuple[str, Path, float]] = {}
        for sc, path in disk_files:
            try:
                st = path.stat()
            except OSError:
                continue
            disk_map[str(path.resolve())] = (sc, path, st.st_mtime)

        added_or_updated = 0
        removed = 0
        con = self._connect()
        try:
            existing_rows = con.execute("SELECT id, file_path, file_mtime FROM memories_meta").fetchall()
            db_by_path = {str(r["file_path"]): (str(r["id"]), float(r["file_mtime"])) for r in existing_rows}

            stale_ids = [mid for fpath, (mid, _) in db_by_path.items() if fpath not in disk_map]
            to_upsert: List[Tuple[MemoryRecord, float]] = []
            for fpath, (sc, path, mtime) in disk_map.items():
                prev = db_by_path.get(fpath)
                if not force_full and prev is not None and abs(prev[1] - mtime) < 1e-6:
                    continue
                try:
                    rec = parse_markdown(path.read_text(encoding="utf-8"), path, fallback_scope=sc)
                    rec.scope = sc
                    to_upsert.append((rec, mtime))
                except OSError:
                    continue

            if stale_ids or to_upsert or force_full:
                con.execute("BEGIN IMMEDIATE")
                if force_full:
                    con.execute("DELETE FROM memories_fts_trigram")
                    con.execute("DELETE FROM memories_fts_unicode")
                    con.execute("DELETE FROM memories_meta")
                else:
                    for mid in stale_ids:
                        self._delete_id_tx(con, mid)
                        removed += 1
                for rec, mtime in to_upsert:
                    self._upsert_row_tx(con, rec, mtime)
                    added_or_updated += 1
                con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_at', ?)", (iso_utc(),))
                con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()

        return {"updated": added_or_updated, "removed": removed, "total_disk": len(disk_map)}

    def rebuild_embeddings(self, store: MarkdownStore, client: EmbeddingClient, batch_size: int = 32) -> Dict[str, Any]:
        """Atomically compute and replace embeddings for all active memories."""
        if not client.is_enabled():
            raise EmbeddingError("Embedding provider is not configured (provider='none' or empty model).")

        self.sync_from_markdown(store)
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT id, title, summary, tags_text, content FROM memories_meta ORDER BY modified DESC"
            ).fetchall()
        finally:
            con.close()

        if not rows:
            con = self._connect()
            try:
                con.execute("BEGIN IMMEDIATE")
                con.execute("DELETE FROM memory_vectors")
                con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_model_key', ?)", (client.model_key(),))
                con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_dim', '0')")
                con.execute("COMMIT")
            finally:
                con.close()
            return {"embedded": 0, "model_key": client.model_key(), "dim": 0}

        # Compute all embeddings BEFORE mutating DB so partial failure leaves old vectors intact.
        computed: List[Tuple[str, bytes]] = []
        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            texts = [
                f"{r['title']}\n{r['summary']}\n{r['tags_text']}\n{r['content']}".strip()
                for r in batch
            ]
            blobs = client.embed_texts(texts, use_batch_timeout=True)
            for row, blob in zip(batch, blobs):
                computed.append((str(row["id"]), blob))

        dim = len(computed[0][1]) // 4
        now = iso_utc()
        model_key = client.model_key()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM memory_vectors")
            con.executemany(
                "INSERT INTO memory_vectors(memory_id, model_key, dim, vec, updated_at) VALUES (?, ?, ?, ?, ?)",
                [(mid, model_key, dim, blob, now) for mid, blob in computed],
            )
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_model_key', ?)", (model_key,))
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embedding_dim', ?)", (str(dim),))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

        return {"embedded": len(computed), "model_key": model_key, "dim": dim}

    def vector_status(self, client: EmbeddingClient) -> Dict[str, Any]:
        con = self._connect()
        try:
            total_mem = int(con.execute("SELECT COUNT(*) FROM memories_meta").fetchone()[0])
            total_vec = int(con.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0])
            stored_model = self.get_meta("embedding_model_key", "")
            stored_dim = int(self.get_meta("embedding_dim", "0") or 0)
            active_model = client.model_key()
            matching_vec = 0
            if active_model:
                matching_vec = int(
                    con.execute(
                        "SELECT COUNT(*) FROM memory_vectors WHERE model_key = ?",
                        (active_model,),
                    ).fetchone()[0]
                )
        finally:
            con.close()

        stale = bool(active_model and total_mem > 0 and matching_vec < total_mem)
        return {
            "enabled": client.is_enabled(),
            "active_model_key": active_model or None,
            "stored_model_key": stored_model or None,
            "stored_dim": stored_dim,
            "memories_count": total_mem,
            "vectors_count": total_vec,
            "matching_vectors": matching_vec,
            "needs_rebuild": stale,
        }

    def get_vectors_for_scope(self, scope: str, model_key: str) -> List[Tuple[str, bytes]]:
        con = self._connect()
        try:
            rows = con.execute(
                """
                SELECT v.memory_id, v.vec
                FROM memory_vectors v
                JOIN memories_meta m ON m.id = v.memory_id
                WHERE m.scope = ? AND v.model_key = ?
                """,
                (scope, model_key),
            ).fetchall()
            return [(str(r["memory_id"]), bytes(r["vec"])) for r in rows]
        finally:
            con.close()

    def hybrid_search(
        self,
        *,
        store: MarkdownStore,
        query: str,
        scopes: List[str],
        active_project_scope: Optional[str] = None,
        mem_type: Optional[str] = None,
        limit: int = 5,
        min_score: float = 0.005,
        min_vector_cosine: float = 0.38,
        fts_weight: float = 0.5,
        vector_weight: float = 0.5,
        project_boost: float = 1.15,
        embedding_client: Optional[EmbeddingClient] = None,
        allow_vector: bool = True,
        increment_access: bool = True,
    ) -> Dict[str, Any]:
        """Execute hybrid FTS5 + optional normalized-vector RRF retrieval."""
        self.sync_from_markdown(store)
        cleaned_query = query.strip()
        if not cleaned_query:
            return {"mode": "fts_only", "degraded_reason": "empty_query", "results": []}

        scope_clause = ""
        scope_params: List[Any] = []
        if scopes:
            placeholders = ",".join("?" for _ in scopes)
            scope_clause = f" AND m.scope IN ({placeholders})"
            scope_params.extend(scopes)

        type_clause = ""
        type_params: List[Any] = []
        if mem_type:
            type_clause = " AND m.type = ?"
            type_params.append(mem_type)

        con = self._connect()
        try:
            fts_scores: Dict[str, float] = {}
            fetch_k = max(limit * 6, 30)

            tri_q = build_trigram_query(cleaned_query)
            if tri_q:
                try:
                    rows = con.execute(
                        f"""
                        SELECT f.id, bm25(memories_fts_trigram) AS rank_score
                        FROM memories_fts_trigram f
                        JOIN memories_meta m ON m.id = f.id
                        WHERE memories_fts_trigram MATCH ?{scope_clause}{type_clause}
                        ORDER BY rank_score
                        LIMIT ?
                        """,
                        [tri_q, *scope_params, *type_params, fetch_k],
                    ).fetchall()
                    for idx, r in enumerate(rows, start=1):
                        mid = str(r["id"])
                        fts_scores[mid] = max(fts_scores.get(mid, 0.0), 1.0 / (RRF_K + idx))
                except sqlite3.OperationalError:
                    pass

            uni_q = build_unicode_query(cleaned_query)
            if uni_q:
                try:
                    rows = con.execute(
                        f"""
                        SELECT f.id, bm25(memories_fts_unicode) AS rank_score
                        FROM memories_fts_unicode f
                        JOIN memories_meta m ON m.id = f.id
                        WHERE memories_fts_unicode MATCH ?{scope_clause}{type_clause}
                        ORDER BY rank_score
                        LIMIT ?
                        """,
                        [uni_q, *scope_params, *type_params, fetch_k],
                    ).fetchall()
                    for idx, r in enumerate(rows, start=1):
                        mid = str(r["id"])
                        fts_scores[mid] = max(fts_scores.get(mid, 0.0), 1.0 / (RRF_K + idx))
                except sqlite3.OperationalError:
                    pass

            # Short-term / exact substring fallback (crucial for 1-2 char CJK or punctuation tokens).
            if len(fts_scores) < limit:
                like_terms = extract_like_terms(cleaned_query)
                if like_terms:
                    like_parts = []
                    like_params: List[Any] = []
                    for term in like_terms:
                        pat = f"%{term}%"
                        like_parts.append(
                            "(m.title LIKE ? OR m.summary LIKE ? OR m.tags_text LIKE ? OR m.content LIKE ?)"
                        )
                        like_params.extend([pat, pat, pat, pat])
                    sql = (
                        f"SELECT m.id FROM memories_meta m WHERE ({' OR '.join(like_parts)})"
                        f"{scope_clause}{type_clause} ORDER BY m.importance DESC, m.modified DESC LIMIT ?"
                    )
                    rows = con.execute(sql, [*like_params, *scope_params, *type_params, fetch_k]).fetchall()
                    for idx, r in enumerate(rows, start=1):
                        mid = str(r["id"])
                        # Slightly lower base score than direct FTS5 hits
                        fts_scores[mid] = max(fts_scores.get(mid, 0.0), 0.7 / (RRF_K + idx))

            # Optional vector channel with graceful degradation
            vec_scores: Dict[str, float] = {}
            vec_cosines: Dict[str, float] = {}
            mode = "fts_only"
            degraded_reason: Optional[str] = None

            if allow_vector and embedding_client and embedding_client.is_enabled():
                model_key = embedding_client.model_key()
                vec_rows = con.execute(
                    f"""
                    SELECT v.memory_id, v.vec
                    FROM memory_vectors v
                    JOIN memories_meta m ON m.id = v.memory_id
                    WHERE v.model_key = ?{scope_clause}{type_clause}
                    """,
                    [model_key, *scope_params, *type_params],
                ).fetchall()
                if not vec_rows:
                    degraded_reason = "no_matching_vectors"
                else:
                    q_vec, err = embedding_client.embed_query_best_effort(cleaned_query)
                    if q_vec is None:
                        degraded_reason = err or "embedding_unavailable"
                    else:
                        mode = "hybrid"
                        scored_pairs: List[Tuple[float, str]] = []
                        for vr in vec_rows:
                            v_arr = unpack_vector(bytes(vr["vec"]))
                            cos = cosine_normalized(q_vec, v_arr)
                            if cos >= min_vector_cosine:
                                scored_pairs.append((cos, str(vr["memory_id"])))
                        scored_pairs.sort(reverse=True)
                        for idx, (cos, mid) in enumerate(scored_pairs[:fetch_k], start=1):
                            vec_cosines[mid] = cos
                            vec_scores[mid] = 1.0 / (RRF_K + idx)

            candidate_ids = list(dict.fromkeys([*fts_scores.keys(), *vec_scores.keys()]))
            if not candidate_ids:
                return {"mode": mode, "degraded_reason": degraded_reason, "results": []}

            placeholders = ",".join("?" for _ in candidate_ids)
            meta_rows = con.execute(
                f"SELECT * FROM memories_meta WHERE id IN ({placeholders})",
                candidate_ids,
            ).fetchall()
            meta_by_id = {str(r["id"]): r for r in meta_rows}

            ranked: List[Dict[str, Any]] = []
            for mid in candidate_ids:
                row = meta_by_id.get(mid)
                if row is None:
                    continue
                if mode == "hybrid":
                    base = fts_weight * fts_scores.get(mid, 0.0) + vector_weight * vec_scores.get(mid, 0.0)
                else:
                    base = fts_scores.get(mid, 0.0)

                importance = float(row["importance"])
                boost = project_boost if (active_project_scope and row["scope"] == active_project_scope) else 1.0
                final_score = base * (1.0 + 0.15 * importance) * boost
                if final_score < min_score:
                    continue

                ranked.append(
                    {
                        "id": mid,
                        "scope": str(row["scope"]),
                        "type": str(row["type"]),
                        "title": str(row["title"]),
                        "summary": str(row["summary"]),
                        "content": str(row["content"]),
                        "durability": str(row["durability"]),
                        "expires_at": row["expires_at"],
                        "importance": importance,
                        "tags": json.loads(row["tags_json"]),
                        "file_path": str(row["file_path"]),
                        "filename": Path(str(row["file_path"])).name,
                        "created_at": str(row["created_at"]),
                        "modified": str(row["modified"]),
                        "access_count": int(row["access_count"]),
                        "score": round(final_score, 6),
                        "fts_hit": mid in fts_scores,
                        "vector_cosine": round(vec_cosines[mid], 4) if mid in vec_cosines else None,
                    }
                )

            ranked.sort(key=lambda item: (item["score"], item["importance"], item["modified"]), reverse=True)
            top = ranked[:limit]

            if increment_access and top:
                con.execute("BEGIN IMMEDIATE")
                con.executemany(
                    "UPDATE memories_meta SET access_count = access_count + 1 WHERE id = ?",
                    [(item["id"],) for item in top],
                )
                con.execute("COMMIT")
                for item in top:
                    item["access_count"] += 1

            return {"mode": mode, "degraded_reason": degraded_reason, "results": top}
        finally:
            con.close()

    def count_by_scope(self) -> Dict[str, int]:
        con = self._connect()
        try:
            rows = con.execute("SELECT scope, COUNT(*) AS cnt FROM memories_meta GROUP BY scope").fetchall()
            return {str(r["scope"]): int(r["cnt"]) for r in rows}
        finally:
            con.close()
