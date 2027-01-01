# Mnemos Memory

Mnemos gives Antigravity and Codex persistent memory backed by local Markdown files and a searchable SQLite index.

## Highlights

- Mnemos stores each note as **Markdown with YAML frontmatter** under the host's `memories/` directory. Set `MNEMOS_MEMORY_DIR` to use a custom folder, such as an Obsidian vault.
- **Two-tier startup vs. on-demand recall (`MEMORY.md` cap)**: Only L1 core memories (`pinned: true` or `importance >= 0.7`, configurable via `index_limits.startup_min_importance`) appear in `SessionStart` `MEMORY.md` (with summaries clamped to `index_limits.max_summary_chars`, default `72`, under the 200-line / 25 KB cap). Lower-importance module/topic notes stay L2 on-demand so unrelated sessions stay noise-free while remaining searchable via automatic prompt recall and `memory_search`.
- **Hybrid retrieval** combines SQLite FTS5 (`trigram` for CJK and code, `unicode61` for words) with optional vector search via RRF. Set `retrieval.min_vector_cosine` to adjust the similarity threshold (default `0.38`).
- **Conversation archive and exact search**. Antigravity extracts messages from its transcript. Codex can capture prompts and replies using hooks when you enable archiving.
- **Optional background distillation** extracts durable facts from the active conversation using a separately configured model.
- **Dream maintenance** includes local cleanup, vector clustering and review of recent conversations. Antigravity delegates consolidation to `memory-dreamer`. Codex runs the Dream skill with the same MCP tools.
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
| `Stop` | Records the reply if archiving is on, runs hourly cleanup when due and checks the current thread for optional background distillation. |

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

## Optional background distillation

Automatic distillation is **off by default**. Set `distill.provider` (`ollama`, `openai` or `gemini`), `distill.model` and any provider-specific settings through `memory_admin(action="configure")`. Store only an environment variable name in `distill.api_key_env`. Enable `distill.enabled` separately from chat archiving. Codex requires both `codex.archive_threads` and `distill.enabled` for automatic runs.

The Stop hook schedules only the active conversation. By default it waits for four new messages, allows 15 minutes between batches and suppresses redundant work after direct memory writes. Each batch reads up to `distill.max_chars_per_run` characters of messages. Unprocessed text stays pending for the next eligible run, including the remainder of an oversized message.

**Privacy and cost.** Manual `memory_distill` calls can send archived messages and excerpts from global and project indexes to the configured model, even when automatic runs are off. A preview (`dry_run=true`) can incur charges and does not advance the cursor. Supply `conversation_id` to limit the request to one thread. Omitting it includes all eligible threads in the store. Use `memory_distill(show_log=true)` to inspect the local audit log without calling a model.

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
