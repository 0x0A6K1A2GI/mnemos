# Mnemos Memory

Local-first hybrid long-term memory plugin for Antigravity, combining Claude Code's transparent Markdown architecture with Alma's hybrid retrieval and safety guardrails.

## Highlights

- **Transparent Markdown source of truth**: Every memory is a readable Markdown file with YAML frontmatter under `$PLUGIN_DATA/memories/` (or a custom directory via `MNEMOS_MEMORY_DIR`, such as an Obsidian Vault subfolder).
- **200-line / 25 KB `MEMORY.md` index cap**: Startup context stays fast and bounded per scope (`global` + git-worktree-aware `project:<key>`).
- **Hybrid retrieval with graceful degradation**: Built-in SQLite FTS5 (`trigram` for CJK/code substrings + `unicode61` for English words + short-term fallback) plus optional normalized vector search (Ollama / OpenAI / Gemini) fused via RRF with configurable `retrieval.min_vector_cosine` noise filtering (default `0.38`).
- **Conversation archive & exact `grep`**: `Stop` hook incrementally archives cleaned user requests and assistant replies into `$PLUGIN_DATA/threads/` (stripping system metadata tags) for exact term/error lookup and recent-thread review.
- **Optional gated batch async distillation**: Off by default; when enabled with a cheap external LLM API (`openai` / compatible, `gemini`, or `ollama`), `Stop` checks message-count, cooldown, and direct-write mute gates in `<5ms` and spawns a detached background worker so single-turn noise is never extracted and foreground turns are never blocked.
- **Auto Dream consolidation**: Rule-based Layer 1 cleanup and Layer 2 vector clustering run locally; deep semantic consolidation and recent-thread catch-up run via the bundled `memory-dreamer` subagent.
- **30-day archive & atomic merge**: Soft deletions and consolidation merges write and verify before archiving old entries so memories are never lost on write failures.

## Installation & Validation

Install directly from GitHub:

```bash
agy plugin install https://github.com/0x0A6K1A2GI/mnemos
```

Or validate and install from a local clone:

```bash
agy plugin validate --strict .
agy plugin install .
```

## Optional Embedding Setup

Run `/mnemos-setup` or call `memory_admin(action="configure")` to enable vector search:

```json
{
  "embedding": {
    "provider": "ollama",
    "model": "bge-m3",
    "base_url": "http://127.0.0.1:11434"
  }
}
```

Or for OpenAI / Gemini (reference an env var name, never paste raw secrets into `config.json`):

```json
{
  "embedding": {
    "provider": "openai",
    "model": "text-embedding-3-small",
    "api_key_env": "OPENAI_API_KEY"
  }
}
```

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](./LICENSE).
