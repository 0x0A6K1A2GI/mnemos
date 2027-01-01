"""Session-batch async memory distillation using optional cheap external LLM APIs.

Designed explicitly to avoid per-turn garbage extraction:
1. Message count gate (default >= 4 new messages / ~2 turns per thread).
2. Per-conversation cooldown window (default 15 minutes).
3. Direct-write mutual exclusion (skips shortly after main agent called memory_save/update).
4. Strict conservative prompt fed existing MEMORY.md indexes so most ordinary coding
   chats return [] and only durable cross-session facts are proposed.
5. Full audit log ($PLUGIN_DATA/distill.log) + dry_run preview + 30-day archive safety.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from .markdown_store import (
    VALID_DURABILITIES,
    VALID_TYPES,
    atomic_write_text,
    iso_utc,
    parse_iso,
    utc_now,
)
from .paths import SCOPE_GLOBAL
from .sanitize import scan_risks
from .threads_archive import read_thread_record, thread_filename

if TYPE_CHECKING:
    from .service import MnemosService

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)

DISTILL_SYSTEM_PROMPT = """You are a hyper-selective long-term memory distiller for an AI coding assistant.
Your job is to inspect a batch of cleaned conversation messages and decide if ANY durable, cross-session facts were missed and are genuinely worth saving.

## Core Restraint Rule (CRITICAL)
- Most normal coding, debugging, Q&A, or one-off exploration chats produce ZERO long-term memories. Return `{"memories": []}` freely!
- NEVER record facts derivable from code or git history (file layouts, function signatures, library APIs, routine bug fixes, temporary build logs).
- NEVER record secrets, tokens, passwords, or private keys.
- NEVER duplicate facts already present in the provided existing MEMORY.md indexes.
- NEVER confuse a hypothetical plan or proposal with a completed action.
- Preserve the user's ORIGINAL language (e.g., write Chinese memories in Chinese; never translate proper nouns, error codes, or file paths).
- Convert relative dates ("tomorrow", "last Friday", "昨天") into absolute ISO dates (YYYY-MM-DD) anchored strictly to each message's timestamp header.

## Allowed `type` Values
- `user`: durable user identity, role, preferences, habits, toolchain, machine setup.
- `feedback`: explicit corrections or recurring workflow rules the user wants remembered.
- `project`: ongoing project decisions, deadlines, constraints, or non-obvious context outside code/git.
- `reference`: pointers to external resources/systems/dashboards/vaults (no secrets).

## Allowed `scope` Values
- `"global"` for personal preferences, habits, identity, cross-project tools.
- `"project"` ONLY for facts specific to the conversation's active repository/project (if no project key is present, use `"global"`).

## Output Format (strict JSON object ONLY)
{
  "memories": [
    {
      "title": "Concise title (<= 40 chars)",
      "summary": "Concise one-line pointer (20-60 chars, NOT a copy of content)",
      "content": "Clear, self-contained durable fact with absolute dates if time-related.",
      "type": "user | feedback | project | reference",
      "scope": "global | project",
      "durability": "permanent | temporary",
      "expires_at": null,
      "importance": 0.55,
      "tags": ["tag1", "tag2"],
      "source_timestamp": "ISO timestamp of originating message"
    }
  ]
}
Use importance >= 0.7 ONLY for high-priority cross-session core rules/identity that belong in every SessionStart; use 0.4-0.65 for module-specific or topic-specific notes so they stay on-demand without adding startup noise.
If nothing meets the high bar, return exactly: {"memories": []}"""


class DistillError(RuntimeError):
    """Raised when an external distillation LLM call fails."""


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


def _load_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _state_file(data_dir: Path) -> Path:
    return data_dir / ".distill_state.json"


def _lock_file(data_dir: Path) -> Path:
    return data_dir / ".distill.lock"


def _log_file(data_dir: Path) -> Path:
    return data_dir / "distill.log"


def record_direct_memory_write(
    data_dir: Path,
    conversation_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> None:
    """Stamp direct main-agent memory writes so batch distillation avoids redundant work."""
    current_iso = iso_utc(now)
    path = _state_file(data_dir)
    state = _load_json(path)
    state["last_global_direct_write_at"] = current_iso
    if conversation_id:
        convs = state.setdefault("conversations", {})
        entry = convs.setdefault(conversation_id, {})
        entry["last_direct_write_at"] = current_iso
    with contextlib.suppress(OSError):
        atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _is_lock_held(data_dir: Path, ttl_seconds: float, now: Optional[datetime] = None) -> bool:
    current = now or utc_now()
    data = _load_json(_lock_file(data_dir))
    pid = int(data.get("pid") or 0)
    acq = parse_iso(data.get("acquired_at"))
    if pid and acq is not None:
        if (current - acq).total_seconds() < ttl_seconds and _pid_alive(pid):
            return True
    return False


def _acquire_lock(data_dir: Path, ttl_seconds: float, now: Optional[datetime] = None) -> bool:
    current = now or utc_now()
    if _is_lock_held(data_dir, ttl_seconds, now=current):
        return False
    atomic_write_text(
        _lock_file(data_dir),
        json.dumps({"pid": os.getpid(), "acquired_at": iso_utc(current)}, indent=2) + "\n",
    )
    return True


def _release_lock(data_dir: Path) -> None:
    lp = _lock_file(data_dir)
    data = _load_json(lp)
    if int(data.get("pid") or 0) == os.getpid():
        with contextlib.suppress(OSError):
            lp.unlink()


class DistillLLMClient:
    """Zero-dependency HTTP client for cheap chat/completion models (OpenAI/Gemini/Ollama)."""

    def __init__(self, distill_cfg: Dict[str, Any]) -> None:
        self.enabled = bool(distill_cfg.get("enabled", False))
        self.provider = str(distill_cfg.get("provider") or "none").strip().lower()
        self.model = str(distill_cfg.get("model") or "").strip()
        self.base_url = str(distill_cfg.get("base_url") or "").strip().rstrip("/")
        self.api_key_env = str(distill_cfg.get("api_key_env") or "").strip()
        self.timeout_s = max(1.0, float(distill_cfg.get("timeout_ms", 20000)) / 1000.0)

    def is_configured(self) -> bool:
        return self.provider in {"openai", "gemini", "ollama"} and bool(self.model)

    def _resolve_api_key(self) -> str:
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "").strip()
        if self.provider == "openai":
            return os.environ.get("OPENAI_API_KEY", "").strip()
        if self.provider == "gemini":
            return os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()
        return ""

    def _resolve_base_url(self) -> str:
        if self.base_url:
            return self.base_url
        if self.provider == "openai":
            return os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        if self.provider == "gemini":
            return "https://generativelanguage.googleapis.com"
        if self.provider == "ollama":
            return os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
        return ""

    def _post_json(self, url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Any:
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=raw_body,
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:300]
            exc.close()
            raise DistillError(f"HTTP {exc.code} from {self.provider}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise DistillError(f"{self.provider} distill request failed: {exc}") from exc

    def complete_json(self, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
        if not self.is_configured():
            raise DistillError("Distill LLM provider/model is not configured.")
        base = self._resolve_base_url()

        if self.provider == "openai":
            text = self._call_openai(base, system_prompt, user_prompt)
        elif self.provider == "gemini":
            text = self._call_gemini(base, system_prompt, user_prompt)
        elif self.provider == "ollama":
            text = self._call_ollama(base, system_prompt, user_prompt)
        else:
            raise DistillError(f"Unsupported distill provider: {self.provider}")

        return parse_distill_json(text)

    def _call_openai(self, base: str, system_prompt: str, user_prompt: str) -> str:
        api_key = self._resolve_api_key()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload: Dict[str, Any] = {
            "model": self.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            data = self._post_json(url, payload, headers)
        except DistillError as exc:
            # Some OpenAI-compatible gateways reject response_format=json_object with HTTP 400
            if "HTTP 400" in str(exc):
                payload.pop("response_format", None)
                data = self._post_json(url, payload, headers)
            else:
                raise
        try:
            return str(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise DistillError("Unexpected OpenAI chat/completions response shape.") from exc

    def _call_gemini(self, base: str, system_prompt: str, user_prompt: str) -> str:
        api_key = self._resolve_api_key()
        if not api_key:
            raise DistillError("Missing Gemini API key environment variable.")
        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        url = f"{base}/v1beta/{model_path}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        data = self._post_json(url, payload, {})
        try:
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(str(p.get("text") or "") for p in parts)
        except (KeyError, IndexError, TypeError) as exc:
            raise DistillError("Unexpected Gemini generateContent response shape.") from exc

    def _call_ollama(self, base: str, system_prompt: str, user_prompt: str) -> str:
        url = f"{base}/api/chat"
        payload = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        data = self._post_json(url, payload, {})
        try:
            return str(data["message"]["content"])
        except (KeyError, TypeError) as exc:
            raise DistillError("Unexpected Ollama /api/chat response shape.") from exc


def parse_distill_json(raw_text: str) -> Dict[str, Any]:
    """Tolerantly extract {'memories': [...]} JSON from model output."""
    text = raw_text.strip()
    m = _CODE_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()

    # Fallback: slice outer JSON object or array if model added preamble prose
    if not text.startswith("{") and not text.startswith("["):
        brace = text.find("{")
        bracket = text.find("[")
        starts = [idx for idx in (brace, bracket) if idx >= 0]
        if starts:
            start = min(starts)
            end = text.rfind("}") if text[start] == "{" else text.rfind("]")
            if end > start:
                text = text[start : end + 1]

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DistillError(f"Model did not return valid JSON: {exc}") from exc

    if isinstance(parsed, list):
        return {"memories": parsed}
    if isinstance(parsed, dict) and isinstance(parsed.get("memories"), list):
        return {"memories": parsed["memories"]}
    raise DistillError("Distill JSON missing 'memories' array.")


def _message_header(msg: Dict[str, Any]) -> str:
    return f"[{msg['role']} @ {msg['timestamp']}]\n"


def _take_messages(
    messages: List[Dict[str, Any]], max_chars: int, offset: int
) -> Tuple[List[Dict[str, Any]], int]:
    """Fit complete messages first. Only split a message too large for a fresh batch."""
    selected: List[Dict[str, Any]] = []
    remaining = max_chars
    for msg in messages:
        content = msg["content"][offset:]
        available = remaining - len(_message_header(msg))
        if len(content) > available:
            if selected:
                break
            # Resume at this character on the next run. The step is still incomplete.
            return [{**msg, "content": content[:available]}], offset + available
        selected.append({**msg, "content": content})
        remaining = available - len(content) - 2  # blank line between messages
        offset = 0
    return selected, 0


def find_distill_candidates(
    data_dir: Path,
    distill_cfg: Dict[str, Any],
    *,
    conversation_id: Optional[str] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Evaluate batch gates across archived threads. Returns (ready_batches, skipped_reasons)."""
    current = now or utc_now()
    threads_dir = data_dir / "threads"
    if not threads_dir.is_dir():
        return [], []

    state = _load_json(_state_file(data_dir))
    conv_states: Dict[str, Any] = state.get("conversations") if isinstance(state.get("conversations"), dict) else {}
    global_direct_write = parse_iso(state.get("last_global_direct_write_at"))

    min_msgs = int(distill_cfg.get("min_new_messages", 4))
    cooldown_s = float(distill_cfg.get("cooldown_minutes", 15)) * 60.0
    mute_s = float(distill_cfg.get("direct_write_mute_minutes", 10)) * 60.0

    ready: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    if conversation_id:
        files = [threads_dir / thread_filename(conversation_id)]
    else:
        files = sorted(threads_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files:
        rec = read_thread_record(path)
        if rec is None:
            continue
        cid = rec["conversation_id"]
        if conversation_id and cid != conversation_id:
            continue

        cstate = conv_states.get(cid) if isinstance(conv_states.get(cid), dict) else {}
        last_step = int(cstate.get("last_distilled_step", -1))
        new_msgs = [m for m in rec["messages"] if m["step_index"] > last_step]
        if not new_msgs:
            continue

        if not force:
            # Gate 1: Message count threshold (avoid single-turn noise)
            # A tail already passed the size gate with its original batch.
            if len(new_msgs) < min_msgs and not cstate.get("has_more"):
                skipped.append({"conversation_id": cid, "reason": "below_min_new_messages", "new_messages": len(new_msgs), "required": min_msgs})
                continue

            # Gate 2: Per-conversation cooldown window
            last_dist = parse_iso(cstate.get("last_distilled_at"))
            if last_dist is not None and (current - last_dist).total_seconds() < cooldown_s:
                skipped.append({"conversation_id": cid, "reason": "cooldown_active"})
                continue

            # Gate 3: Mutual exclusion with recent direct main-agent memory writes
            conv_direct = parse_iso(cstate.get("last_direct_write_at")) or global_direct_write
            if conv_direct is not None and (current - conv_direct).total_seconds() < mute_s:
                # Only mute if not enough messages arrived AFTER the direct write
                post_write_msgs = [
                    m for m in new_msgs if (parse_iso(m.get("timestamp")) or current) > conv_direct
                ]
                if len(post_write_msgs) < min_msgs:
                    skipped.append({"conversation_id": cid, "reason": "recent_direct_write_mute"})
                    continue

        # Bound the batch before formatting so the prompt, audit log, fallback
        # source timestamp and saved cursor all describe the same messages.
        messages, next_offset = _take_messages(
            new_msgs, int(distill_cfg.get("max_chars_per_run", 12000)), int(cstate.get("partial_chars", 0))
        )
        ready.append(
            {
                "conversation_id": cid,
                "project_key": rec["project_key"],
                "max_step": last_step if next_offset else messages[-1]["step_index"],
                "partial_chars": next_offset,
                "has_more": bool(next_offset) or len(messages) < len(new_msgs),
                "messages": messages,
            }
        )

    return ready, skipped


def has_ready_distill_work(
    data_dir: Path, cfg: Dict[str, Any], *, conversation_id: Optional[str] = None, now: Optional[datetime] = None
) -> bool:
    """Check the Stop hook's scheduling gates without calling the model."""
    dist_cfg = cfg["distill"]
    if not dist_cfg.get("enabled"):
        return False
    client = DistillLLMClient(dist_cfg)
    if not client.is_configured():
        return False
    if _is_lock_held(data_dir, float(dist_cfg.get("lock_ttl_seconds", 600)), now=now):
        return False
    ready, _ = find_distill_candidates(data_dir, dist_cfg, conversation_id=conversation_id, now=now)
    return bool(ready)


def _format_batch_prompt(
    batch: Dict[str, Any],
    global_index: str,
    project_index: str,
    max_items: int,
) -> str:
    sections: List[str] = [
        f"Conversation ID: {batch['conversation_id']}",
        f"Active Project Scope: project:{batch['project_key']}" if batch["project_key"] else "Active Project Scope: (none — use scope='global' only)",
        f"Maximum items to propose: {max_items}",
    ]
    if global_index:
        sections.append(f"## Existing Global MEMORY.md Index (do NOT duplicate)\n{global_index[:3000]}")
    if project_index:
        sections.append(f"## Existing Project MEMORY.md Index (do NOT duplicate)\n{project_index[:3000]}")

    msg_blocks = [_message_header(msg) + msg["content"] for msg in batch["messages"]]
    sections.append("## New Conversation Messages to Inspect\n" + "\n\n".join(msg_blocks))
    return "\n\n".join(sections)


def _append_audit_log(data_dir: Path, entry: Dict[str, Any]) -> None:
    log_path = _log_file(data_dir)
    with contextlib.suppress(OSError):
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_distill_log(data_dir: Path, limit: int = 20) -> List[Dict[str, Any]]:
    log_path = _log_file(data_dir)
    if not log_path.is_file():
        return []
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: List[Dict[str, Any]] = []
    for ln in reversed(lines[-limit:]):
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue
    return entries


def run_distill(
    service: "MnemosService",
    *,
    conversation_id: Optional[str] = None,
    dry_run: bool = True,
    force: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Run batch distillation across eligible archived threads."""
    current = now or utc_now()
    dist_cfg = service.cfg["distill"]
    client = DistillLLMClient(dist_cfg)
    if not client.is_configured():
        return {
            "dry_run": dry_run,
            "ran": False,
            "reason": "distill_provider_not_configured",
            "hint": "Configure distill.provider and distill.model via memory_admin(action='configure') or /mnemos-setup.",
            "proposed": [],
            "saved": [],
        }

    lock_ttl = float(dist_cfg.get("lock_ttl_seconds", 600))
    if not dry_run:
        if not _acquire_lock(service.data_dir, lock_ttl, now=current):
            return {"dry_run": False, "ran": False, "reason": "lock_held", "proposed": [], "saved": []}

    try:
        ready, skipped = find_distill_candidates(
            service.data_dir,
            dist_cfg,
            conversation_id=conversation_id,
            force=force,
            now=current,
        )
        if not ready:
            return {
                "dry_run": dry_run,
                "ran": False,
                "reason": "no_eligible_conversations",
                "skipped": skipped,
                "proposed": [],
                "saved": [],
            }

        max_items = int(dist_cfg.get("max_items_per_run", 5))
        global_idx, _ = service.store.read_capped_index(SCOPE_GLOBAL)

        state_path = _state_file(service.data_dir)
        state = _load_json(state_path)
        conv_states = state.setdefault("conversations", {})

        all_proposed: List[Dict[str, Any]] = []
        all_saved: List[Dict[str, Any]] = []
        all_rejected: List[Dict[str, Any]] = []
        processed_convs: List[str] = []

        for batch in ready:
            cid = batch["conversation_id"]
            pkey = batch["project_key"]
            proj_scope = f"project:{pkey}" if pkey else None
            proj_idx = service.store.read_capped_index(proj_scope)[0] if proj_scope else ""

            user_prompt = _format_batch_prompt(batch, global_idx, proj_idx, max_items)
            parsed = client.complete_json(DISTILL_SYSTEM_PROMPT, user_prompt)
            raw_items = parsed.get("memories", [])[:max_items]

            conv_saved_ids: List[str] = []
            rejected_before = len(all_rejected)
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                content = str(item.get("content") or "").strip()
                if not title or not content:
                    continue
                summary = str(item.get("summary") or "").strip() or None
                mtype = str(item.get("type") or "project").strip().lower()
                if mtype not in VALID_TYPES:
                    mtype = "project"
                durability = str(item.get("durability") or "permanent").strip().lower()
                if durability not in VALID_DURABILITIES:
                    durability = "permanent"
                raw_scope = str(item.get("scope") or "global").strip().lower()
                target_scope = proj_scope if (raw_scope == "project" and proj_scope) else SCOPE_GLOBAL

                try:
                    importance = max(0.0, min(1.0, float(item.get("importance", 0.6))))
                except (TypeError, ValueError):
                    importance = 0.6
                raw_tags = item.get("tags")
                tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
                expires_at = str(item["expires_at"]).strip() if item.get("expires_at") else None
                source_ts = str(item.get("source_timestamp") or batch["messages"][-1]["timestamp"])

                risks = scan_risks(f"{title}\n{summary or ''}\n{content}")
                if risks:
                    all_rejected.append({"conversation_id": cid, "title": title, "reason": f"risk_blocked:{risks}"})
                    continue

                proposal = {
                    "conversation_id": cid,
                    "scope": target_scope,
                    "type": mtype,
                    "title": title,
                    "summary": summary,
                    "content": content,
                    "durability": durability,
                    "expires_at": expires_at,
                    "importance": importance,
                    "tags": tags,
                    "source_timestamp": source_ts,
                }
                all_proposed.append(proposal)

                if not dry_run:
                    saved_res = service.save_memory(
                        title=title,
                        content=content,
                        mem_type=mtype,
                        scope=target_scope,
                        summary=summary,
                        durability=durability,
                        expires_at=expires_at,
                        importance=importance,
                        tags=tags,
                        source="auto_distill",
                        source_conversation=cid,
                        source_timestamp=source_ts,
                    )
                    if not saved_res.get("duplicate"):
                        mem_id = saved_res["memory"]["id"]
                        conv_saved_ids.append(mem_id)
                        all_saved.append({"id": mem_id, "scope": target_scope, "title": title})
                    else:
                        all_rejected.append({"conversation_id": cid, "title": title, "reason": "exact_duplicate"})

            processed_convs.append(cid)
            if not dry_run:
                cstate = conv_states.setdefault(cid, {})
                cstate["last_distilled_step"] = batch["max_step"]
                cstate["partial_chars"] = batch["partial_chars"]
                cstate["has_more"] = batch["has_more"]
                cstate["last_distilled_at"] = iso_utc(current)
                atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
                _append_audit_log(
                    service.data_dir,
                    {
                        "timestamp": iso_utc(current),
                        "conversation_id": cid,
                        "provider": client.provider,
                        "model": client.model,
                        "messages_inspected": len(batch["messages"]),
                        "saved_ids": conv_saved_ids,
                        "rejected_count": len(all_rejected) - rejected_before,
                    },
                )

        return {
            "dry_run": dry_run,
            "ran": True,
            "provider": client.provider,
            "model": client.model,
            "conversations_processed": processed_convs,
            "skipped": skipped,
            "proposed": all_proposed,
            "saved": all_saved,
            "rejected": all_rejected,
        }
    finally:
        if not dry_run:
            _release_lock(service.data_dir)
