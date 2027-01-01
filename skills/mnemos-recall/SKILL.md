---
name: mnemos-recall
description: >-
  Deep recall workflow across Mnemos hybrid memory (FTS5 + optional vectors)
  and archived conversation transcripts. Use when the user asks what was
  discussed before, asks to recall past decisions/preferences/errors, or when
  automatic startup recall is not specific enough.
---

# Mnemos Deep Recall

Use a two-layer search strategy to retrieve both curated long-term facts and exact historical conversation excerpts.

## Workflow

1. **Respect user-set boundaries first**:
   - Pass the active `workspace_path` when searching project memories. For project-only requests, use `scope="project"` for curated search and `project_only=true` for thread grep.
   - If the user restricts search to a specific time window or topic, keep queries focused on that scope.
2. **Layer 1 — Hybrid curated memory search**:
   - Call `memory_search` with the user's natural-language query in its **original language** (never translate Chinese queries into English; preserve project names, error codes, versions, and dates verbatim).
   - If a hit summary looks relevant, call `memory_get` to inspect the full Markdown content and `source_timestamp`.
3. **Layer 2 — Exact conversation archive grep**:
   - Call `memory_grep_threads` with key terms, filenames, error strings, or identifiers to find exact historical quotes in archived threads.
   - Always try both layers when one returns sparse or uncertain results, within the user's requested scope.
   - In Codex, check `codex_archive_threads` in `memory_admin(action="stats")` when explaining missing history. Only previously archived messages are searchable. Never enable archiving as part of recall.
4. **Synthesize accurately**:
   - Distinguish between curated memory facts and raw conversation quotes.
   - Cite absolute dates from `source_timestamp` or thread timestamps rather than guessing relative time.
   - If nothing is found in either layer, state that clearly instead of fabricating prior context.
