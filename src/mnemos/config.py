"""Configuration loading, validation, and safe persistence for Mnemos."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any, Dict

DEFAULT_CONFIG: Dict[str, Any] = {
    "memory_dir": None,
    # Keep a second copy of Codex conversations only when explicitly enabled.
    "codex": {"archive_threads": False},
    "embedding": {
        "provider": "none",  # none | ollama | openai | gemini
        "model": "",
        "base_url": "",
        "api_key_env": "",
        "timeout_ms": 600,
        "batch_timeout_ms": 15000,
    },
    "retrieval": {
        "max_results": 5,
        "min_score": 0.005,
        "vector_weight": 0.5,
        "fts_weight": 0.5,
        "project_boost": 1.15,
    },
    "index_limits": {
        "max_lines": 200,
        "max_bytes": 25600,
    },
    "retention": {
        "temporary_ttl_days": 30,
        "archive_retention_days": 30,
    },
    "dream": {
        "min_hours": 24,
        "min_sessions": 5,
        "scan_throttle_minutes": 10,
        "lock_ttl_seconds": 3600,
        "similarity_duplicate_threshold": 0.95,
        "similarity_candidate_low": 0.75,
    },
}

VALID_PROVIDERS = {"none", "ollama", "openai", "gemini"}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def validate_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize merged configuration."""
    merged = _deep_merge(DEFAULT_CONFIG, cfg)
    if not isinstance(merged["codex"]["archive_threads"], bool):
        raise ValueError("codex.archive_threads must be a boolean.")
    emb = merged["embedding"]
    provider = str(emb.get("provider") or "none").strip().lower()
    if provider not in VALID_PROVIDERS:
        raise ValueError(
            f"Unsupported embedding.provider={provider!r}. Expected one of {sorted(VALID_PROVIDERS)}."
        )
    emb["provider"] = provider

    api_key_env = str(emb.get("api_key_env") or "").strip()
    if api_key_env and not _ENV_NAME_RE.match(api_key_env):
        raise ValueError(
            "embedding.api_key_env must be an environment variable NAME (e.g. 'OPENAI_API_KEY'), "
            "not a raw API key secret."
        )
    emb["api_key_env"] = api_key_env

    emb["timeout_ms"] = max(100, min(10000, int(emb.get("timeout_ms", 600))))
    emb["batch_timeout_ms"] = max(1000, min(120000, int(emb.get("batch_timeout_ms", 15000))))

    ret = merged["retrieval"]
    ret["max_results"] = max(1, min(50, int(ret.get("max_results", 5))))
    ret["min_score"] = max(0.0, float(ret.get("min_score", 0.005)))
    ret["vector_weight"] = max(0.0, float(ret.get("vector_weight", 0.5)))
    ret["fts_weight"] = max(0.0, float(ret.get("fts_weight", 0.5)))
    ret["project_boost"] = max(1.0, min(3.0, float(ret.get("project_boost", 1.15))))

    lim = merged["index_limits"]
    lim["max_lines"] = max(20, min(1000, int(lim.get("max_lines", 200))))
    lim["max_bytes"] = max(2048, min(200000, int(lim.get("max_bytes", 25600))))

    reten = merged["retention"]
    reten["temporary_ttl_days"] = max(1, min(3650, int(reten.get("temporary_ttl_days", 30))))
    reten["archive_retention_days"] = max(1, min(3650, int(reten.get("archive_retention_days", 30))))

    dream = merged["dream"]
    dream["min_hours"] = max(1.0, float(dream.get("min_hours", 24)))
    dream["min_sessions"] = max(1, int(dream.get("min_sessions", 5)))
    dream["similarity_duplicate_threshold"] = max(
        0.5, min(1.0, float(dream.get("similarity_duplicate_threshold", 0.95)))
    )
    dream["similarity_candidate_low"] = max(
        0.3, min(dream["similarity_duplicate_threshold"], float(dream.get("similarity_candidate_low", 0.75)))
    )

    mem_dir = merged.get("memory_dir")
    if mem_dir is not None:
        mem_dir_str = str(mem_dir).strip()
        merged["memory_dir"] = mem_dir_str if mem_dir_str else None

    return merged


def load_config(data_dir: Path) -> Dict[str, Any]:
    """Load config.json merged with defaults and optional MNEMOS_* env overrides."""
    cfg_path = data_dir / "config.json"
    raw: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, json.JSONDecodeError):
            raw = {}

    merged = _deep_merge(DEFAULT_CONFIG, raw)

    # Apply explicit runtime environment overrides without mutating disk config
    if os.environ.get("MNEMOS_MEMORY_DIR"):
        merged["memory_dir"] = os.environ["MNEMOS_MEMORY_DIR"]
    if os.environ.get("MNEMOS_EMBEDDING_PROVIDER"):
        merged["embedding"]["provider"] = os.environ["MNEMOS_EMBEDDING_PROVIDER"]
    if os.environ.get("MNEMOS_EMBEDDING_MODEL"):
        merged["embedding"]["model"] = os.environ["MNEMOS_EMBEDDING_MODEL"]
    if os.environ.get("MNEMOS_EMBEDDING_BASE_URL"):
        merged["embedding"]["base_url"] = os.environ["MNEMOS_EMBEDDING_BASE_URL"]
    if os.environ.get("MNEMOS_EMBEDDING_API_KEY_ENV"):
        merged["embedding"]["api_key_env"] = os.environ["MNEMOS_EMBEDDING_API_KEY_ENV"]

    return validate_config(merged)


def save_config(data_dir: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge patch into on-disk config.json, validate, and write atomically."""
    cfg_path = data_dir / "config.json"
    existing: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    updated = validate_config(_deep_merge(existing, patch))
    tmp_path = cfg_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return updated
