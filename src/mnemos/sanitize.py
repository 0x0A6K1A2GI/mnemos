"""Input sanitization, system annotation stripping, and secret/injection scanning.

Prevents system metadata, slash-command prompts, forwarded notifications, and
timestamps from polluting memory retrieval or extraction (Alma PM-720 / PM-723).
"""

from __future__ import annotations

import re
from typing import List

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)

_STRIP_TAG_BLOCKS = [
    re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", re.IGNORECASE),
    re.compile(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", re.IGNORECASE),
    re.compile(r"<PLAN>[\s\S]*?</PLAN>", re.IGNORECASE),
    re.compile(r"<mnemos_recalled_memories>[\s\S]*?</mnemos_recalled_memories>", re.IGNORECASE),
    re.compile(r"<mnemos_startup_memory>[\s\S]*?</mnemos_startup_memory>", re.IGNORECASE),
]

_SYSTEM_NOTE_LINE_PREFIXES = (
    "[Message sent-at:",
    "[Incoming notification",
    "The current local time is:",
    "The user has mentioned some items in the form @[ITEM]",
    "Comments on artifact URI:",
    "The user has approved this document.",
    "Created At:",
    "Completed At:",
)

_SLASH_CMD_PREFIX_RE = re.compile(r"^/[a-zA-Z0-9_-]+\s+")

_SECRET_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("aws_secret_hint", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
]

_INJECTION_PATTERNS = [
    (
        "prompt_injection",
        re.compile(
            r"(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:system\s+)?instructions",
            re.IGNORECASE,
        ),
    ),
    (
        "system_override",
        re.compile(r"</?(?:system|developer|instruction)\s*>", re.IGNORECASE),
    ),
]

_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def extract_user_text(raw: str) -> str:
    """Extract only the user's own words, stripping Antigravity and system notes."""
    if not raw:
        return ""
    text = raw.strip()

    # Fast path: Antigravity wraps explicit user messages in <USER_REQUEST>...</USER_REQUEST>.
    matches = _USER_REQUEST_RE.findall(text)
    if matches:
        text = "\n".join(m.strip() for m in matches if m.strip())
    else:
        for pattern in _STRIP_TAG_BLOCKS:
            text = pattern.sub("", text)

    # Filter out injected system annotation lines while preserving user-written dates.
    kept_lines: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if any(stripped.startswith(prefix) for prefix in _SYSTEM_NOTE_LINE_PREFIXES):
            continue
        kept_lines.append(line)

    cleaned = "\n".join(kept_lines).strip()

    # Strip leading slash-command token if followed by natural language (e.g. "/plan build memory").
    if _SLASH_CMD_PREFIX_RE.match(cleaned):
        cleaned = _SLASH_CMD_PREFIX_RE.sub("", cleaned, count=1).strip()

    # Collapse excessive blank lines.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def is_substantive_query(text: str) -> bool:
    """Return True if cleaned query has enough signal to justify memory retrieval."""
    if not text:
        return False
    stripped = text.strip()
    if not stripped:
        return False
    # Ignore bare slash commands like "/compact" or "/help".
    if re.fullmatch(r"/[a-zA-Z0-9_-]+", stripped):
        return False
    cjk_count = len(_CJK_RE.findall(stripped))
    if cjk_count >= 2:
        return True
    word_chars = len(_WORD_CHAR_RE.findall(stripped))
    return word_chars >= 3


def scan_risks(text: str) -> List[str]:
    """Scan candidate memory text for leaked credentials or prompt-injection attempts."""
    if not text:
        return []
    findings: List[str] = []
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            findings.append(label)
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            findings.append(label)
    return findings
