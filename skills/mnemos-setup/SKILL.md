---
name: mnemos-setup
description: >-
  Configure Mnemos hybrid memory settings: enable optional vector embeddings
  (Ollama, OpenAI, Google Gemini, or OpenAI-compatible endpoints), point
  Markdown storage to a custom directory (such as an Obsidian Vault subfolder),
  or rebuild SQLite FTS5 and vector indexes.
---

# Mnemos Setup & Configuration

Guide the user to configure optional vector semantic search or custom storage paths for Mnemos.

## Supported Embedding Providers

| Provider | Typical Model | Default Base URL | API Key Env Var |
| :--- | :--- | :--- | :--- |
| `none` | *(FTS5 + grep only)* | — | — |
| `ollama` | `bge-m3` or `nomic-embed-text` | `http://127.0.0.1:11434` | *(none required)* |
| `openai` | `text-embedding-3-small` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `gemini` | `text-embedding-004` | `https://generativelanguage.googleapis.com` | `GEMINI_API_KEY` |

## Workflow

1. Inspect current status with `memory_admin(action="stats")`.
2. Ask the user which provider, model, optional custom `base_url`, API key environment variable name (never store raw secrets inside `config.json`), or custom `memory_dir` they want.
3. Apply configuration using `memory_admin(action="configure", config={...})`.
4. If an embedding provider was enabled or changed:
   - Run `memory_admin(action="rebuild_embeddings")` to atomically backfill and validate vectors for all active memories.
   - Run a quick `memory_search` sanity check and confirm whether `mode` reports `"hybrid"` (FTS5 + vector) or `"fts_only"` (fallback).
5. If `memory_dir` was changed (e.g., to an Obsidian Vault folder), run `memory_admin(action="rebuild_index")` so SQLite indexes all Markdown files in the new root.
6. **Optional: Batch Async Distillation (cheap external LLM)**:
   - Supports `openai` (including DeepSeek, OpenRouter, SiliconFlow, Volcano, DashScope, or any `/v1/chat/completions` compatible endpoint), `gemini` (`gemini-2.5-flash-lite` / Flash), and `ollama`.
   - Always configure `distill.api_key_env` as an environment variable NAME (never store raw secrets in `config.json`).
   - Recommended rollout: set `distill.provider`, `distill.model`, `distill.base_url`, and `distill.api_key_env` with `distill.enabled: false` first, run `memory_distill(dry_run=true, force=true)` to verify selectivity (most ordinary coding chats should yield `[]`), and only flip `distill.enabled: true` once satisfied.
   - Adjust `retrieval.min_vector_cosine` (default `0.38`) if vector recall feels too noisy or too strict for the chosen embedding model.
