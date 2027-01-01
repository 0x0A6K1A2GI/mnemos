"""Incremental conversation transcript archiver and exact thread grep."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .markdown_store import atomic_write_text, file_lock, iso_utc
from .sanitize import extract_user_text

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_HEADER_RE = re.compile(r"^###\s+(User|Assistant)\s+\(([^)]+)\)\s+\[step\s+(\d+)\]")


def thread_filename(conversation_id: str) -> str:
    """Use the same filename when recording a thread and scheduling its distillation."""
    cleaned = _SAFE_ID_RE.sub("_", conversation_id.strip()).strip("._") or "session"
    return f"{cleaned[:96]}.md"


def _parse_thread_header(text: str) -> tuple[Dict[str, str], str]:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                meta: Dict[str, str] = {}
                for ln in lines[1:i]:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        meta[k.strip()] = v.strip().strip('"')
                body = "\n".join(lines[i + 1 :]).lstrip("\n")
                return meta, body
    return {}, text


def _render_thread_file(meta: Dict[str, Any], body: str) -> str:
    lines = ["---"]
    for key, val in meta.items():
        if val is None:
            lines.append(f"{key}: null")
        elif isinstance(val, int):
            lines.append(f"{key}: {val}")
        else:
            lines.append(f"{key}: {json.dumps(str(val), ensure_ascii=False)}")
    lines.append("---")
    lines.append("")
    if body.strip():
        lines.append(body.strip())
        lines.append("")
    return "\n".join(lines)


def archive_codex_message(
    data_dir: Path, conversation_id: str, project_key: Optional[str], turn_id: str, role: str, text: str
) -> bool:
    """Return true only when this event appended a new message to the archive."""
    path = data_dir / "threads" / thread_filename(conversation_id)
    with file_lock(data_dir / ".codex_threads.lock"):
        meta, body = _parse_thread_header(path.read_text(encoding="utf-8")) if path.exists() else ({}, "")
        same_turn = meta.get("last_turn_id") == turn_id
        # Ignore duplicate events and orphan replies (e.g. archiving enabled mid-turn).
        if role == "User" and same_turn:
            return False
        if role == "Assistant" and (not same_turn or meta.get("last_role") != "User"):
            return False

        now = iso_utc()
        step = int(meta.get("message_count", "0"))
        block = f"### {role} ({now}) [step {step}]\n\n{text}"
        header = {
            "conversation_id": conversation_id,
            "project_key": project_key,
            "created_at": meta.get("created_at", now),
            "updated_at": now,
            "last_step_index": step,
            "message_count": step + 1,
            "last_turn_id": turn_id,
            "last_role": role,
        }
        atomic_write_text(path, _render_thread_file(header, f"{body.rstrip()}\n\n{block}"))
        return True


def archive_transcript_incremental(
    data_dir: Path,
    conversation_id: str,
    transcript_path: str | Path,
    project_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Incrementally extract cleaned user requests and final assistant replies into threads/."""
    tpath = Path(transcript_path)
    if not tpath.is_file():
        return {"archived_messages": 0, "skipped": "transcript_missing"}

    threads_dir = data_dir / "threads"
    threads_dir.mkdir(parents=True, exist_ok=True)
    out_path = threads_dir / thread_filename(conversation_id)

    prev_meta: Dict[str, str] = {}
    prev_body = ""
    if out_path.is_file():
        prev_meta, prev_body = _parse_thread_header(out_path.read_text(encoding="utf-8", errors="replace"))

    try:
        last_step = int(prev_meta.get("last_step_index", "-1"))
    except ValueError:
        last_step = -1
    try:
        prev_count = int(prev_meta.get("message_count", "0"))
    except ValueError:
        prev_count = 0

    new_blocks: List[str] = []
    max_step = last_step
    first_ts = prev_meta.get("created_at") or ""
    last_ts = prev_meta.get("updated_at") or ""

    with open(tpath, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            step_idx = entry.get("step_index")
            if not isinstance(step_idx, int) or step_idx <= last_step:
                continue
            max_step = max(max_step, step_idx)

            source = str(entry.get("source") or "")
            step_type = str(entry.get("type") or "")
            created_at = str(entry.get("created_at") or iso_utc())
            raw_content = entry.get("content")
            if not isinstance(raw_content, str) or not raw_content.strip():
                continue

            role: Optional[str] = None
            cleaned = ""
            if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
                cleaned = extract_user_text(raw_content)
                if cleaned:
                    role = "User"
            elif step_type == "PLANNER_RESPONSE":
                # Final assistant text only (thinking and tool_calls are separate JSON fields)
                cleaned = raw_content.strip()
                if cleaned:
                    role = "Assistant"

            if role and cleaned:
                if not first_ts:
                    first_ts = created_at
                last_ts = created_at
                new_blocks.append(f"### {role} ({created_at}) [step {step_idx}]\n\n{cleaned}")

    if not new_blocks and out_path.is_file():
        return {"archived_messages": 0, "path": str(out_path), "last_step_index": max_step}
    if not new_blocks:
        return {"archived_messages": 0, "skipped": "no_messages"}

    combined_body = (prev_body.rstrip() + "\n\n" + "\n\n".join(new_blocks)).strip() if prev_body.strip() else "\n\n".join(new_blocks)
    now = iso_utc()
    meta = {
        "conversation_id": conversation_id,
        "project_key": project_key or (prev_meta.get("project_key") if prev_meta.get("project_key") not in ("", "null") else None),
        "created_at": first_ts or now,
        "updated_at": last_ts or now,
        "last_step_index": max_step,
        "message_count": prev_count + len(new_blocks),
    }
    atomic_write_text(out_path, _render_thread_file(meta, combined_body))
    return {
        "archived_messages": len(new_blocks),
        "path": str(out_path),
        "last_step_index": max_step,
        "total_messages": meta["message_count"],
    }


def grep_threads(
    data_dir: Path,
    pattern: str,
    *,
    project_key: Optional[str] = None,
    conversation_id: Optional[str] = None,
    regex: bool = False,
    case_sensitive: bool = False,
    limit: int = 20,
    context_lines: int = 1,
) -> Dict[str, Any]:
    """Search archived conversation threads with exact keyword or regex matching."""
    threads_dir = data_dir / "threads"
    if not threads_dir.is_dir() or not pattern.strip():
        return {"matches": [], "searched_threads": 0}

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        matcher = re.compile(pattern if regex else re.escape(pattern), flags)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc

    files = sorted(threads_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    matches: List[Dict[str, Any]] = []
    searched = 0
    ctx_n = max(0, min(5, int(context_lines)))

    for path in files:
        if conversation_id and path.name != thread_filename(conversation_id):
            continue
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta, body = _parse_thread_header(raw)
        file_proj = meta.get("project_key")
        if file_proj in ("", "null"):
            file_proj = None
        if project_key and file_proj != project_key:
            continue

        searched += 1
        lines = body.splitlines()
        current_role = ""
        current_ts = ""
        for idx, line in enumerate(lines):
            hm = _HEADER_RE.match(line)
            if hm:
                current_role = hm.group(1)
                current_ts = hm.group(2)
                continue
            if matcher.search(line):
                lo = max(0, idx - ctx_n)
                hi = min(len(lines), idx + ctx_n + 1)
                snippet = "\n".join(lines[lo:hi]).strip()
                matches.append(
                    {
                        "conversation_id": meta.get("conversation_id") or path.stem,
                        "project_key": file_proj,
                        "role": current_role or "Unknown",
                        "timestamp": current_ts or meta.get("updated_at") or "",
                        "line_no": idx + 1,
                        "snippet": snippet[:600],
                        "file_path": str(path),
                    }
                )
                if len(matches) >= limit:
                    return {"matches": matches, "searched_threads": searched, "truncated": True}

    return {"matches": matches, "searched_threads": searched, "truncated": False}


def parse_thread_messages(body: str, *, after_step_index: int = -1) -> List[Dict[str, Any]]:
    """Parse archived thread Markdown body into structured message blocks after a step cursor."""
    messages: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    buf: List[str] = []

    def _flush() -> None:
        if cur is not None:
            text = "\n".join(buf).strip()
            if text and cur["step_index"] > after_step_index:
                cur["content"] = text
                messages.append(cur)

    for line in body.splitlines():
        hm = _HEADER_RE.match(line)
        if hm:
            _flush()
            cur = {
                "role": hm.group(1),
                "timestamp": hm.group(2),
                "step_index": int(hm.group(3)),
            }
            buf = []
        elif cur is not None:
            buf.append(line)
    _flush()
    return messages


def read_thread_record(path: Path, *, after_step_index: int = -1) -> Optional[Dict[str, Any]]:
    """Read one archived thread's metadata and message blocks after after_step_index."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta, body = _parse_thread_header(raw)
    proj = meta.get("project_key")
    if proj in ("", "null"):
        proj = None
    try:
        last_step = int(meta.get("last_step_index", "-1"))
    except ValueError:
        last_step = -1
    try:
        msg_count = int(meta.get("message_count", "0"))
    except ValueError:
        msg_count = 0

    msgs = parse_thread_messages(body, after_step_index=after_step_index)
    return {
        "conversation_id": meta.get("conversation_id") or path.stem,
        "project_key": proj,
        "created_at": meta.get("created_at") or "",
        "updated_at": meta.get("updated_at") or "",
        "last_step_index": last_step,
        "message_count": msg_count,
        "file_path": str(path),
        "file_mtime": path.stat().st_mtime,
        "messages": msgs,
    }


def list_recent_threads(
    data_dir: Path,
    *,
    since_ts: Optional[float] = None,
    project_key: Optional[str] = None,
    offset: int = 0,
    max_threads: int = 8,
    max_chars_per_thread: int = 4000,
) -> Dict[str, Any]:
    """Return recent cleaned archived threads for memory-dreamer or batch distillation."""
    threads_dir = data_dir / "threads"
    if not threads_dir.is_dir():
        return {"threads": [], "total_available": 0}

    # Break timestamp ties consistently when a Dream review spans multiple pages.
    files = sorted(threads_dir.glob("*.md"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    out: List[Dict[str, Any]] = []
    matched_total = 0

    for path in files:
        try:
            st_mtime = path.stat().st_mtime
        except OSError:
            continue
        if since_ts is not None and st_mtime <= since_ts:
            continue
        rec = read_thread_record(path)
        if rec is None:
            continue
        if project_key and rec["project_key"] != project_key:
            continue
        matched_total += 1
        if matched_total <= offset or len(out) >= max_threads:
            continue

        # Build bounded transcript excerpt keeping most recent messages within char cap
        rendered_blocks: List[str] = []
        used = 0
        for msg in reversed(rec["messages"]):
            block = f"[{msg['role']} @ {msg['timestamp']}]\n{msg['content']}"
            if used + len(block) > max_chars_per_thread and rendered_blocks:
                break
            rendered_blocks.append(block)
            used += len(block) + 2
        rendered_blocks.reverse()
        excerpt = "\n\n".join(rendered_blocks)
        if len(excerpt) > max_chars_per_thread:
            excerpt = excerpt[-max_chars_per_thread:]

        out.append(
            {
                "conversation_id": rec["conversation_id"],
                "project_key": rec["project_key"],
                "created_at": rec["created_at"],
                "updated_at": rec["updated_at"],
                "last_step_index": rec["last_step_index"],
                "message_count": rec["message_count"],
                "excerpt": excerpt,
            }
        )

    return {"threads": out, "total_available": matched_total}
