"""Path resolution and deterministic scope/project key derivation."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import unquote, urlparse

SCOPE_GLOBAL = "global"
PROJECT_SCOPE_PREFIX = "project:"
_PROJECT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def resolve_plugin_data(override: Optional[str | Path] = None) -> Path:
    """Resolve persistent writable data directory for Mnemos."""
    raw = override or os.environ.get("MNEMOS_DATA_DIR") or os.environ.get("PLUGIN_DATA")
    if raw:
        path = Path(os.path.expanduser(str(raw))).resolve()
    else:
        path = (Path.home() / ".gemini" / "config" / "plugin_data" / "mnemos").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def resolve_memory_root(data_dir: Path, configured_memory_dir: Optional[str] = None) -> Path:
    """Resolve Markdown source-of-truth root directory."""
    raw = os.environ.get("MNEMOS_MEMORY_DIR") or configured_memory_dir
    if raw:
        path = Path(os.path.expanduser(raw)).resolve()
    else:
        path = (data_dir / "memories").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def uri_or_path_to_path(value: str) -> Path:
    """Convert a file:// URI or filesystem path string to a resolved Path."""
    text = value.strip()
    if text.startswith("file://"):
        parsed = urlparse(text)
        text = unquote(parsed.path)
    return Path(os.path.expanduser(text)).resolve()


def _find_git_common_root(start: Path) -> Optional[Path]:
    """Find the canonical repository root, sharing one root across git worktrees."""
    cur = start if start.is_dir() else start.parent
    for candidate in (cur, *cur.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return candidate.resolve()
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return candidate.resolve()
            for line in content.splitlines():
                if line.lower().startswith("gitdir:"):
                    raw_gitdir = line.split(":", 1)[1].strip()
                    gitdir = (candidate / raw_gitdir).resolve()
                    commondir_file = gitdir / "commondir"
                    if commondir_file.is_file():
                        try:
                            rel_common = commondir_file.read_text(encoding="utf-8").strip()
                            common_git = (gitdir / rel_common).resolve()
                            if common_git.name == ".git":
                                return common_git.parent.resolve()
                            return common_git.resolve()
                        except OSError:
                            pass
                    # Fallback for standard .git/worktrees/<name> layout
                    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                        return gitdir.parent.parent.parent.resolve()
                    return candidate.resolve()
            return candidate.resolve()
    return None


def derive_project_key(workspace_paths: Optional[Iterable[str] | str]) -> Optional[str]:
    """Derive a stable project key from workspace path(s), git-worktree aware."""
    if not workspace_paths:
        return None
    if isinstance(workspace_paths, str):
        candidates = [workspace_paths]
    else:
        candidates = [p for p in workspace_paths if p and str(p).strip()]
    if not candidates:
        return None

    first = uri_or_path_to_path(str(candidates[0]))
    canonical = _find_git_common_root(first) or first
    base_name = canonical.name or "workspace"
    slug = re.sub(r"[^a-z0-9]+", "-", base_name.lower()).strip("-") or "workspace"
    slug = slug[:32].rstrip("-") or "workspace"
    digest = hashlib.sha1(str(canonical).encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


def normalize_scope(
    scope: Optional[str],
    workspace_paths: Optional[Iterable[str] | str] = None,
) -> str:
    """Validate and normalize a concrete scope ('global' or 'project:<key>')."""
    if not scope or scope == SCOPE_GLOBAL:
        return SCOPE_GLOBAL
    cleaned = scope.strip()
    if cleaned == "project":
        key = derive_project_key(workspace_paths)
        if not key:
            raise ValueError("scope='project' requires a valid workspace_path")
        return f"{PROJECT_SCOPE_PREFIX}{key}"
    if cleaned.startswith(PROJECT_SCOPE_PREFIX):
        key = cleaned[len(PROJECT_SCOPE_PREFIX) :]
        if not _PROJECT_KEY_RE.match(key):
            raise ValueError(f"Invalid project scope key: {key!r}")
        return f"{PROJECT_SCOPE_PREFIX}{key}"
    raise ValueError(f"Unsupported scope: {scope!r}. Expected 'global', 'project', or 'project:<key>'.")


def scope_to_dir(memory_root: Path, scope: str) -> Path:
    """Map a validated scope string to its Markdown directory."""
    if scope == SCOPE_GLOBAL:
        target = memory_root / "global"
    elif scope.startswith(PROJECT_SCOPE_PREFIX):
        key = scope[len(PROJECT_SCOPE_PREFIX) :]
        if not _PROJECT_KEY_RE.match(key):
            raise ValueError(f"Invalid project scope key: {key!r}")
        target = memory_root / "projects" / key
    else:
        raise ValueError(f"Unsupported scope: {scope!r}")
    target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_search_scopes(
    scope: Optional[str],
    workspace_paths: Optional[Iterable[str] | str] = None,
) -> tuple[list[str], Optional[str]]:
    """Resolve concrete scopes for retrieval plus the active project scope if any."""
    project_key = derive_project_key(workspace_paths)
    active_project = f"{PROJECT_SCOPE_PREFIX}{project_key}" if project_key else None

    if not scope or scope == "auto":
        scopes = [SCOPE_GLOBAL]
        if active_project:
            scopes.append(active_project)
        return scopes, active_project
    if scope == "all":
        return [], active_project
    if scope == SCOPE_GLOBAL:
        return [SCOPE_GLOBAL], active_project
    if scope == "project":
        if not active_project:
            raise ValueError("scope='project' requires workspace_path")
        return [active_project], active_project
    normalized = normalize_scope(scope, workspace_paths)
    return [normalized], active_project
