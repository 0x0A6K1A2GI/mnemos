"""Transparent Markdown source-of-truth store, MEMORY.md index, and 30-day archive."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .paths import PROJECT_SCOPE_PREFIX, SCOPE_GLOBAL, scope_to_dir

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

VALID_TYPES = {"user", "feedback", "project", "reference"}
VALID_DURABILITIES = {"permanent", "temporary"}
VALID_SOURCES = {"manual", "dream", "hook", "import", "auto_distill"}

INDEX_FILENAME = "MEMORY.md"
_FM_DELIM = "---"
_SLUG_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime] = None) -> str:
    value = (dt or utc_now()).astimezone(timezone.utc).replace(microsecond=0)
    return value.isoformat().replace("+00:00", "Z")


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def generate_memory_id() -> str:
    ts = int(utc_now().timestamp())
    rand = secrets.token_hex(4)
    return f"mem_{ts:x}_{rand}"


def slugify(text: str, max_len: int = 40) -> str:
    lowered = text.strip().lower()
    slug = _SLUG_RE.sub("-", lowered).strip("-")
    if not slug:
        slug = "note"
    return slug[:max_len].rstrip("-") or "note"


def content_fingerprint(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text.strip().lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compact_summary(text: str, max_chars: int = 72) -> str:
    """Normalize whitespace and clamp a MEMORY.md summary to a concise single-line pointer."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 1:
        return cleaned[:max_chars]
    return cleaned[: max_chars - 1].rstrip(" ,;，；、。") + "…"


@dataclass
class MemoryRecord:
    id: str
    type: str
    scope: str
    title: str
    summary: str
    content: str
    durability: str = "permanent"
    expires_at: Optional[str] = None
    importance: float = 0.5
    pinned: bool = False
    tags: List[str] = field(default_factory=list)
    source: str = "manual"
    source_conversation: Optional[str] = None
    source_timestamp: Optional[str] = None
    created_at: str = field(default_factory=iso_utc)
    modified: str = field(default_factory=iso_utc)
    access_count: int = 0
    file_path: Optional[Path] = None
    # Archive-only metadata (populated when reading from archive/)
    archived_at: Optional[str] = None
    archived_reason: Optional[str] = None
    replaced_by: Optional[str] = None
    original_filename: Optional[str] = None

    def to_frontmatter_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "scope": self.scope,
            "title": self.title,
            "summary": self.summary,
            "durability": self.durability,
            "expires_at": self.expires_at,
            "importance": round(float(self.importance), 3),
            "pinned": bool(self.pinned),
            "tags": list(self.tags),
            "source": self.source,
            "source_conversation": self.source_conversation,
            "source_timestamp": self.source_timestamp,
            "created_at": self.created_at,
            "modified": self.modified,
            "access_count": int(self.access_count),
        }
        if self.archived_at is not None:
            data["archived_at"] = self.archived_at
        if self.archived_reason is not None:
            data["archived_reason"] = self.archived_reason
        if self.replaced_by is not None:
            data["replaced_by"] = self.replaced_by
        if self.original_filename is not None:
            data["original_filename"] = self.original_filename
        return data

    def to_public_dict(self, include_content: bool = True) -> Dict[str, Any]:
        out = self.to_frontmatter_dict()
        if self.file_path is not None:
            out["filename"] = self.file_path.name
            out["file_path"] = str(self.file_path)
        if include_content:
            out["content"] = self.content
        return out


@dataclass
class IndexStatus:
    scope: str
    path: str
    lines: int
    bytes: int
    max_lines: int
    max_bytes: int
    near_limit: bool
    over_limit: bool
    entry_count: int
    on_demand_count: int = 0
    total_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scope": self.scope,
            "path": self.path,
            "lines": self.lines,
            "bytes": self.bytes,
            "max_lines": self.max_lines,
            "max_bytes": self.max_bytes,
            "near_limit": self.near_limit,
            "over_limit": self.over_limit,
            "entry_count": self.entry_count,
            "on_demand_count": self.on_demand_count,
            "total_count": self.total_count,
        }


def _yaml_encode_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return json.dumps([str(x) for x in val], ensure_ascii=False)
    s = str(val).replace("\r", " ").replace("\n", " ")
    # Always JSON-quote strings with special characters or leading/trailing whitespace.
    if (
        not s
        or s != s.strip()
        or s.lower() in {"null", "true", "false", "yes", "no"}
        or any(ch in s for ch in (":", "#", "[", "]", "{", "}", ",", '"', "'", "|", ">", "&", "*", "!", "%", "@", "`"))
    ):
        return json.dumps(s, ensure_ascii=False)
    return s


def _yaml_decode_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text or text == "null" or text == "~":
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            inner = text[1:-1].strip()
            if not inner:
                return []
            return [item.strip().strip("\"'") for item in inner.split(",") if item.strip()]
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        if text.startswith('"'):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text[1:-1]
        return text[1:-1]
    try:
        if "." in text:
            return float(text)
        return int(text)
    except ValueError:
        return text


def render_markdown(record: MemoryRecord) -> str:
    """Serialize a MemoryRecord to YAML frontmatter + Markdown body."""
    fm = record.to_frontmatter_dict()
    lines = [_FM_DELIM]
    for key, val in fm.items():
        lines.append(f"{key}: {_yaml_encode_scalar(val)}")
    lines.append(_FM_DELIM)
    lines.append("")
    body = record.content.strip()
    if body:
        lines.append(body)
        lines.append("")
    return "\n".join(lines)


def parse_markdown(text: str, path: Path, fallback_scope: str = SCOPE_GLOBAL) -> MemoryRecord:
    """Parse a Markdown memory file tolerantly, handling human-edited files."""
    fm: Dict[str, Any] = {}
    body = text
    lines = text.splitlines()
    if lines and lines[0].strip() == _FM_DELIM:
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == _FM_DELIM:
                end_idx = idx
                break
        if end_idx is not None:
            fm_lines = lines[1:end_idx]
            body = "\n".join(lines[end_idx + 1 :]).strip()
            current_list_key: Optional[str] = None
            for line in fm_lines:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("- ") and current_list_key is not None:
                    val = _yaml_decode_scalar(stripped[2:])
                    if val is not None:
                        fm.setdefault(current_list_key, []).append(str(val))
                    continue
                current_list_key = None
                if ":" in line:
                    k, v = line.split(":", 1)
                    key = k.strip()
                    val_raw = v.strip()
                    if val_raw == "":
                        fm[key] = []
                        current_list_key = key
                    else:
                        fm[key] = _yaml_decode_scalar(val_raw)

    body = body.strip()
    stat_mtime = iso_utc(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)) if path.exists() else iso_utc()

    mem_type = str(fm.get("type") or "project").strip().lower()
    if mem_type not in VALID_TYPES:
        mem_type = "project"

    durability = str(fm.get("durability") or "permanent").strip().lower()
    if durability not in VALID_DURABILITIES:
        durability = "permanent"

    source = str(fm.get("source") or "manual").strip().lower()
    if source not in VALID_SOURCES:
        source = "manual"

    scope = str(fm.get("scope") or fallback_scope).strip() or fallback_scope
    title = str(fm.get("title") or path.stem).strip() or path.stem
    summary = str(fm.get("summary") or "").strip()
    if not summary:
        first_line = next((ln.strip().lstrip("#- ") for ln in body.splitlines() if ln.strip()), title)
        summary = compact_summary(first_line, 72)

    raw_pinned = fm.get("pinned", False)
    if isinstance(raw_pinned, bool):
        pinned = raw_pinned
    else:
        pinned = str(raw_pinned).strip().lower() in {"true", "1", "yes"}

    raw_tags = fm.get("tags")
    if isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    else:
        tags = []

    try:
        importance = max(0.0, min(1.0, float(fm.get("importance", 0.5))))
    except (TypeError, ValueError):
        importance = 0.5

    try:
        access_count = max(0, int(fm.get("access_count", 0)))
    except (TypeError, ValueError):
        access_count = 0

    mem_id = str(fm.get("id") or "").strip()
    if not mem_id:
        mem_id = "mem_" + hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:12]

    return MemoryRecord(
        id=mem_id,
        type=mem_type,
        scope=scope,
        title=title,
        summary=summary,
        content=body,
        durability=durability,
        expires_at=str(fm["expires_at"]) if fm.get("expires_at") else None,
        importance=importance,
        pinned=pinned,
        tags=tags,
        source=source,
        source_conversation=str(fm["source_conversation"]) if fm.get("source_conversation") else None,
        source_timestamp=str(fm["source_timestamp"]) if fm.get("source_timestamp") else None,
        created_at=str(fm.get("created_at") or stat_mtime),
        modified=str(fm.get("modified") or stat_mtime),
        access_count=access_count,
        file_path=path,
        archived_at=str(fm["archived_at"]) if fm.get("archived_at") else None,
        archived_reason=str(fm["archived_reason"]) if fm.get("archived_reason") else None,
        replaced_by=str(fm["replaced_by"]) if fm.get("replaced_by") else None,
        original_filename=str(fm["original_filename"]) if fm.get("original_filename") else None,
    )


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically to path via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".mnemos_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Advisory cross-process file lock for store mutations."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class MarkdownStore:
    """Manages Markdown memory files, MEMORY.md indexes, and 30-day archive."""

    def __init__(
        self,
        data_dir: Path,
        memory_root: Path,
        max_index_lines: int = 200,
        max_index_bytes: int = 25600,
        temporary_ttl_days: int = 30,
        startup_min_importance: float = 0.7,
        max_summary_chars: int = 72,
    ) -> None:
        self.data_dir = data_dir
        self.memory_root = memory_root
        self.archive_root = data_dir / "archive"
        self.max_index_lines = max_index_lines
        self.max_index_bytes = max_index_bytes
        self.temporary_ttl_days = temporary_ttl_days
        self.startup_min_importance = max(0.0, min(1.0, float(startup_min_importance)))
        self.max_summary_chars = max(24, min(240, int(max_summary_chars)))
        self._lock_file = data_dir / ".store.lock"
        self.memory_root.mkdir(parents=True, exist_ok=True)
        self.archive_root.mkdir(parents=True, exist_ok=True)

    def is_startup_indexed(self, record: MemoryRecord) -> bool:
        """Return True if record belongs in L1 startup MEMORY.md (vs L2 on-demand recall)."""
        return bool(record.pinned or float(record.importance) >= self.startup_min_importance)

    def _infer_scope_from_dir(self, directory: Path) -> str:
        rel = directory.resolve().relative_to(self.memory_root.resolve())
        parts = rel.parts
        if parts == ("global",):
            return SCOPE_GLOBAL
        if len(parts) == 2 and parts[0] == "projects":
            return f"{PROJECT_SCOPE_PREFIX}{parts[1]}"
        return SCOPE_GLOBAL

    def list_scopes(self) -> List[str]:
        scopes: List[str] = []
        global_dir = self.memory_root / "global"
        if global_dir.is_dir():
            scopes.append(SCOPE_GLOBAL)
        projects_dir = self.memory_root / "projects"
        if projects_dir.is_dir():
            for child in sorted(projects_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    scopes.append(f"{PROJECT_SCOPE_PREFIX}{child.name}")
        return scopes

    def iter_memory_files(self, scope: Optional[str] = None) -> List[Tuple[str, Path]]:
        """List all active Markdown memory files (excluding MEMORY.md)."""
        targets = [scope] if scope else self.list_scopes()
        results: List[Tuple[str, Path]] = []
        for sc in targets:
            sdir = scope_to_dir(self.memory_root, sc)
            if not sdir.is_dir():
                continue
            for path in sorted(sdir.glob("*.md")):
                if path.name == INDEX_FILENAME or path.name.startswith("."):
                    continue
                results.append((sc, path))
        return results

    def list_memories(self, scope: Optional[str] = None) -> List[MemoryRecord]:
        records: List[MemoryRecord] = []
        for sc, path in self.iter_memory_files(scope):
            try:
                rec = parse_markdown(path.read_text(encoding="utf-8"), path, fallback_scope=sc)
                rec.scope = sc
                records.append(rec)
            except OSError:
                continue
        records.sort(key=lambda r: (r.pinned, r.importance, r.modified), reverse=True)
        return records

    def find_by_id(self, memory_id: str) -> Optional[MemoryRecord]:
        for sc, path in self.iter_memory_files(None):
            try:
                rec = parse_markdown(path.read_text(encoding="utf-8"), path, fallback_scope=sc)
            except OSError:
                continue
            if rec.id == memory_id:
                rec.scope = sc
                return rec
        return None

    def find_by_filename(self, scope: str, filename: str) -> Optional[MemoryRecord]:
        safe_name = Path(filename).name
        if not safe_name.endswith(".md") or safe_name == INDEX_FILENAME:
            return None
        path = scope_to_dir(self.memory_root, scope) / safe_name
        if not path.is_file():
            return None
        rec = parse_markdown(path.read_text(encoding="utf-8"), path, fallback_scope=scope)
        rec.scope = scope
        return rec

    def _choose_filename(self, scope_dir: Path, mem_type: str, title: str, mem_id: str) -> Path:
        base = f"{mem_type}_{slugify(title)}"
        candidate = scope_dir / f"{base}.md"
        if not candidate.exists():
            return candidate
        suffix = mem_id.split("_")[-1][:6]
        candidate = scope_dir / f"{base}_{suffix}.md"
        counter = 1
        while candidate.exists():
            candidate = scope_dir / f"{base}_{suffix}_{counter}.md"
            counter += 1
        return candidate

    def create_memory(
        self,
        *,
        scope: str,
        mem_type: str,
        title: str,
        content: str,
        summary: Optional[str] = None,
        durability: str = "permanent",
        expires_at: Optional[str] = None,
        importance: float = 0.5,
        pinned: bool = False,
        tags: Optional[List[str]] = None,
        source: str = "manual",
        source_conversation: Optional[str] = None,
        source_timestamp: Optional[str] = None,
        mem_id: Optional[str] = None,
    ) -> Tuple[MemoryRecord, IndexStatus]:
        if mem_type not in VALID_TYPES:
            raise ValueError(f"Invalid type {mem_type!r}. Allowed: {sorted(VALID_TYPES)}")
        if durability not in VALID_DURABILITIES:
            raise ValueError(f"Invalid durability {durability!r}. Allowed: {sorted(VALID_DURABILITIES)}")
        if source not in VALID_SOURCES:
            raise ValueError(f"Invalid source {source!r}. Allowed: {sorted(VALID_SOURCES)}")
        if not title.strip() or not content.strip():
            raise ValueError("Both title and content must be non-empty.")

        now_iso = iso_utc()
        if durability == "temporary" and not expires_at:
            expires_at = iso_utc(utc_now() + timedelta(days=self.temporary_ttl_days))

        clean_summary = (summary or "").strip()
        if not clean_summary:
            first_line = next((ln.strip().lstrip("#- ") for ln in content.splitlines() if ln.strip()), title)
            clean_summary = first_line
        clean_summary = compact_summary(clean_summary, self.max_summary_chars)

        rec_id = mem_id or generate_memory_id()
        with file_lock(self._lock_file):
            scope_dir = scope_to_dir(self.memory_root, scope)
            path = self._choose_filename(scope_dir, mem_type, title, rec_id)
            record = MemoryRecord(
                id=rec_id,
                type=mem_type,
                scope=scope,
                title=re.sub(r"\s+", " ", title.strip()),
                summary=clean_summary,
                content=content.strip(),
                durability=durability,
                expires_at=expires_at,
                importance=max(0.0, min(1.0, float(importance))),
                pinned=bool(pinned),
                tags=[t.strip() for t in (tags or []) if t and t.strip()],
                source=source,
                source_conversation=source_conversation,
                source_timestamp=source_timestamp or now_iso,
                created_at=now_iso,
                modified=now_iso,
                access_count=0,
                file_path=path,
            )
            atomic_write_text(path, render_markdown(record))
            idx_status = self.rebuild_scope_index(scope)
        return record, idx_status

    def update_memory(
        self,
        memory_id: str,
        *,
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
    ) -> Tuple[MemoryRecord, IndexStatus]:
        with file_lock(self._lock_file):
            record = self.find_by_id(memory_id)
            if record is None or record.file_path is None:
                raise KeyError(f"Memory not found: {memory_id}")
            if title is not None and title.strip():
                record.title = re.sub(r"\s+", " ", title.strip())
            if content is not None and content.strip():
                record.content = content.strip()
            if summary is not None and summary.strip():
                record.summary = compact_summary(summary, self.max_summary_chars)
            elif content is not None and not summary:
                first_line = next((ln.strip().lstrip("#- ") for ln in record.content.splitlines() if ln.strip()), record.title)
                record.summary = compact_summary(first_line, self.max_summary_chars)
            if mem_type is not None:
                if mem_type not in VALID_TYPES:
                    raise ValueError(f"Invalid type {mem_type!r}")
                record.type = mem_type
            if durability is not None:
                if durability not in VALID_DURABILITIES:
                    raise ValueError(f"Invalid durability {durability!r}")
                record.durability = durability
            if clear_expires_at:
                record.expires_at = None
            elif expires_at is not None:
                record.expires_at = expires_at
            if importance is not None:
                record.importance = max(0.0, min(1.0, float(importance)))
            if pinned is not None:
                record.pinned = bool(pinned)
            if tags is not None:
                record.tags = [t.strip() for t in tags if t and t.strip()]
            if source_timestamp is not None:
                record.source_timestamp = source_timestamp
            record.modified = iso_utc()
            atomic_write_text(record.file_path, render_markdown(record))
            idx_status = self.rebuild_scope_index(record.scope)
        return record, idx_status

    def archive_memory(
        self,
        memory_id: str,
        *,
        reason: str = "manual_forget",
        replaced_by: Optional[str] = None,
    ) -> Tuple[MemoryRecord, IndexStatus]:
        """Move an active memory to the 30-day recoverable archive directory."""
        with file_lock(self._lock_file):
            record = self.find_by_id(memory_id)
            if record is None or record.file_path is None:
                raise KeyError(f"Memory not found: {memory_id}")
            now = utc_now()
            month_dir = self.archive_root / now.strftime("%Y-%m")
            month_dir.mkdir(parents=True, exist_ok=True)
            orig_path = record.file_path
            record.archived_at = iso_utc(now)
            record.archived_reason = reason
            record.replaced_by = replaced_by
            record.original_filename = orig_path.name

            dest = month_dir / f"{record.id}__{orig_path.name}"
            if dest.exists():
                dest = month_dir / f"{record.id}__{int(now.timestamp())}__{orig_path.name}"
            atomic_write_text(dest, render_markdown(record))
            orig_path.unlink()
            record.file_path = dest
            idx_status = self.rebuild_scope_index(record.scope)
        return record, idx_status

    def list_archive(self, limit: int = 50) -> List[MemoryRecord]:
        items: List[MemoryRecord] = []
        if not self.archive_root.is_dir():
            return items
        for path in sorted(self.archive_root.rglob("*.md"), reverse=True):
            try:
                rec = parse_markdown(path.read_text(encoding="utf-8"), path)
                items.append(rec)
            except OSError:
                continue
        items.sort(key=lambda r: r.archived_at or r.modified, reverse=True)
        return items[:limit]

    def restore_memory(self, memory_id: str) -> Tuple[MemoryRecord, IndexStatus]:
        """Restore a memory from archive back to its original scope, preserving ID."""
        with file_lock(self._lock_file):
            target_path: Optional[Path] = None
            record: Optional[MemoryRecord] = None
            for path in self.archive_root.rglob("*.md"):
                try:
                    rec = parse_markdown(path.read_text(encoding="utf-8"), path)
                except OSError:
                    continue
                if rec.id == memory_id:
                    target_path = path
                    record = rec
                    break
            if record is None or target_path is None:
                raise KeyError(f"Archived memory not found: {memory_id}")
            if self.find_by_id(record.id) is not None:
                raise ValueError(f"An active memory with id {record.id!r} already exists.")

            now = utc_now()
            scope_dir = scope_to_dir(self.memory_root, record.scope)
            orig_name = record.original_filename
            if orig_name:
                dest = scope_dir / Path(orig_name).name
                if dest.exists():
                    dest = self._choose_filename(scope_dir, record.type, record.title, record.id)
            else:
                dest = self._choose_filename(scope_dir, record.type, record.title, record.id)

            # Prevent immediate re-archiving of restored temporary entries (Alma PM-603).
            if record.durability == "temporary":
                exp_dt = parse_iso(record.expires_at)
                if exp_dt is None or exp_dt <= now:
                    record.expires_at = iso_utc(now + timedelta(days=self.temporary_ttl_days))

            record.archived_at = None
            record.archived_reason = None
            record.replaced_by = None
            record.original_filename = None
            record.modified = iso_utc(now)
            record.file_path = dest

            atomic_write_text(dest, render_markdown(record))
            target_path.unlink()
            idx_status = self.rebuild_scope_index(record.scope)
        return record, idx_status

    def purge_expired_archive(self, retention_days: int = 30) -> int:
        """Permanently delete archived memories older than retention_days."""
        cutoff = utc_now() - timedelta(days=retention_days)
        removed = 0
        with file_lock(self._lock_file):
            if not self.archive_root.is_dir():
                return 0
            for path in list(self.archive_root.rglob("*.md")):
                try:
                    rec = parse_markdown(path.read_text(encoding="utf-8"), path)
                except OSError:
                    continue
                archived_dt = parse_iso(rec.archived_at) or datetime.fromtimestamp(
                    path.stat().st_mtime, tz=timezone.utc
                )
                if archived_dt < cutoff:
                    with contextlib.suppress(OSError):
                        path.unlink()
                        removed += 1
            # Remove empty month directories
            for sub in list(self.archive_root.iterdir()):
                if sub.is_dir() and not any(sub.iterdir()):
                    with contextlib.suppress(OSError):
                        shutil.rmtree(sub)
        return removed

    def rebuild_scope_index(self, scope: str) -> IndexStatus:
        """Rebuild <scope_dir>/MEMORY.md with L1 startup entries only (pinned or importance >= threshold)."""
        scope_dir = scope_to_dir(self.memory_root, scope)
        records = self.list_memories(scope)
        l1_records = [r for r in records if self.is_startup_indexed(r)]
        on_demand_count = len(records) - len(l1_records)

        header = f"# Mnemos Memory Index ({scope})"
        lines = [header, ""]
        for rec in l1_records:
            fname = rec.file_path.name if rec.file_path else f"{rec.id}.md"
            safe_title = rec.title.replace("[", "(").replace("]", ")")
            safe_summary = compact_summary(rec.summary, self.max_summary_chars)
            pin_badge = " [pinned]" if rec.pinned else ""
            lines.append(f"- [{safe_title}]({fname}) — {rec.type}{pin_badge} | {safe_summary}")
        if l1_records and on_demand_count > 0:
            lines.append("")
            lines.append(f"_Plus {on_demand_count} on-demand memories available via memory_search._")
        text = "\n".join(lines).rstrip() + "\n"
        index_path = scope_dir / INDEX_FILENAME
        atomic_write_text(index_path, text)

        line_count = len(lines)
        byte_count = len(text.encode("utf-8"))
        over_limit = line_count > self.max_index_lines or byte_count > self.max_index_bytes
        near_limit = (
            not over_limit
            and (line_count >= int(self.max_index_lines * 0.8) or byte_count >= int(self.max_index_bytes * 0.8))
        )
        return IndexStatus(
            scope=scope,
            path=str(index_path),
            lines=line_count,
            bytes=byte_count,
            max_lines=self.max_index_lines,
            max_bytes=self.max_index_bytes,
            near_limit=near_limit,
            over_limit=over_limit,
            entry_count=len(l1_records),
            on_demand_count=on_demand_count,
            total_count=len(records),
        )

    def get_index_status(self, scope: str) -> IndexStatus:
        scope_dir = scope_to_dir(self.memory_root, scope)
        index_path = scope_dir / INDEX_FILENAME
        if not index_path.is_file():
            return self.rebuild_scope_index(scope)
        text = index_path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        line_count = len(lines)
        byte_count = len(text.encode("utf-8"))
        entry_count = sum(1 for ln in lines if ln.startswith("- ["))
        total_count = len(self.iter_memory_files(scope))
        on_demand_count = max(0, total_count - entry_count)
        over_limit = line_count > self.max_index_lines or byte_count > self.max_index_bytes
        near_limit = (
            not over_limit
            and (line_count >= int(self.max_index_lines * 0.8) or byte_count >= int(self.max_index_bytes * 0.8))
        )
        return IndexStatus(
            scope=scope,
            path=str(index_path),
            lines=line_count,
            bytes=byte_count,
            max_lines=self.max_index_lines,
            max_bytes=self.max_index_bytes,
            near_limit=near_limit,
            over_limit=over_limit,
            entry_count=entry_count,
            on_demand_count=on_demand_count,
            total_count=total_count,
        )

    def read_capped_index(self, scope: str) -> Tuple[str, bool]:
        """Read MEMORY.md capped strictly to max_lines OR max_bytes (whichever hits first)."""
        scope_dir = scope_to_dir(self.memory_root, scope)
        index_path = scope_dir / INDEX_FILENAME
        if not index_path.is_file():
            if not self.iter_memory_files(scope):
                return "", False
            self.rebuild_scope_index(scope)
        raw = index_path.read_text(encoding="utf-8", errors="replace")
        all_lines = raw.splitlines()
        if not any(ln.startswith("- [") for ln in all_lines):
            return "", False

        kept: List[str] = []
        used_bytes = 0
        truncated = False
        for line in all_lines:
            if len(kept) >= self.max_index_lines:
                truncated = True
                break
            line_bytes = len((line + "\n").encode("utf-8"))
            if used_bytes + line_bytes > self.max_index_bytes:
                truncated = True
                break
            kept.append(line)
            used_bytes += line_bytes
        return "\n".join(kept).strip(), truncated
