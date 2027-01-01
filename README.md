# Mnemos Memory

Mnemos gives Antigravity and Codex persistent memory backed by local Markdown files and a searchable SQLite index.

## Highlights

- Mnemos stores each note as **Markdown with YAML frontmatter** under the host's `memories/` directory. Set `MNEMOS_MEMORY_DIR` to use a custom folder, such as an Obsidian vault.
- **200-line / 25 KB `MEMORY.md` index cap**: Startup context stays fast and bounded per scope (`global` + git-worktree-aware `project:<key>`).
- **Hybrid retrieval with graceful degradation**: Built-in SQLite FTS5 (`trigram` for CJK/code substrings + `unicode61` for English words + short-term fallback) plus optional normalized vector search (Ollama / OpenAI / Gemini) fused via RRF.
- **Conversation archive and exact search**. Antigravity extracts messages from its transcript. Codex can capture prompts and replies using hooks when you enable archiving.
- **Dream maintenance**. Both hosts support local cleanup and vector clustering. Antigravity delegates consolidation to `memory-dreamer`. Codex runs the Dream skill using the same MCP tools.
- **30-day archive & atomic merge**: Soft deletions and consolidation merges write and verify before archiving old entries so memories are never lost on write failures.

## Installation & Validation

### Codex

With Python 3 and SQLite FTS5 available, run these commands from the repository root.

```bash
codex plugin marketplace add .
codex plugin add mnemos@mnemos-local
```

Review the three plugin hooks in the CLI with `/hooks` or in the desktop app under **Settings → Hooks**. Trust the hooks you want to run and start a new conversation. The plugin also provides the `mnemos_memory` MCP server and the `mnemos-setup`, `mnemos-recall`, and `mnemos-dream` skills.

| Event | What Mnemos does |
| --- | --- |
| `SessionStart` | Syncs Markdown, supplies global and current-project indexes, and resets recall deduplication after compaction or clearing. |
| `UserPromptSubmit` | Searches relevant notes once per prompt and supplies new matches as additional context. |
| `Stop` | Runs hourly cleanup when due. With archiving enabled, records the assistant reply for the submitted turn. |

Ask Codex to save a preference with Mnemos, then ask about it in a new conversation. Use `memory_admin(action="stats")` to inspect the active data directory and memory counts.

#### Codex data and privacy

- The default store is `$CODEX_HOME/mnemos` (normally `~/.codex/mnemos`). This leaves Antigravity and Codex's built-in memories untouched.
- To share curated Markdown only, set `memory_dir` to the absolute path of the existing Mnemos `memories/` directory via `memory_admin(action="configure")`, then run `memory_admin(action="rebuild_index")`. The two hosts keep separate indexes, settings and conversation archives. Edits and deletions affect the shared files. Avoid concurrent edits. Set `MNEMOS_DATA_DIR` before launching Codex to override the entire store instead.
- Codex conversation archiving is **off by default**. To opt in, use `memory_admin(action="configure", config={"codex":{"archive_threads":true}})`. Future prompts and final replies are stored as plaintext under `threads/` for `memory_grep_threads`. The adapter skips known sensitive patterns but cannot detect every secret. It never reads the transcript, tool results or reasoning. Setting the flag to `false` stops capture and keeps existing files.
- Search defaults to local full-text matching. Enabling a remote embedding provider can send memory text and search prompts to that provider. Use local Ollama to keep embeddings on your machine.

### Antigravity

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

Use the `mnemos-setup` skill or pass the following configuration to `memory_admin(action="configure")` for local Ollama embeddings.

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
