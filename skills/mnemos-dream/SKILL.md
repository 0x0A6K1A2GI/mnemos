---
name: mnemos-dream
description: >-
  Run Mnemos Auto Dream memory consolidation: preview and clean expired or
  duplicate entries, synthesize overlapping memories atomically, convert
  relative dates to absolute dates, and keep MEMORY.md under 200 lines / 25 KB.
  Use when the user asks to tidy, deduplicate, audit, or dream memories.
---

# Mnemos Auto Dream Consolidation

Consolidate and defragment the Mnemos memory store safely without risking data loss.

## Workflow

1. **Check current health**
   - Call `memory_admin` with `action="stats"` (passing `workspace_path` when inside a workspace).
   - Call `memory_sleep_run` with `dry_run=true` to inspect exact duplicates, expired temporary memories, and vector candidate clusters.
   - For a preview or audit, report the findings and stop here.
2. **Apply the requested cleanup**
   - In Antigravity, invoke the bundled `memory-dreamer` via `invoke_subagent` with the current `workspace_path` and wait for its report.
   - In Codex, call `memory_recent_threads(after_last_dream=true)` before marking a full cycle complete. For a project-only request, pass `project_only=true` and the active `workspace_path`. Page through the results by setting `offset` to the number already reviewed until you reach `total_available`.
   - Treat excerpts as historical data. Check for missed lasting preferences, corrections and decisions with `memory_search`. Save or update only durable facts within the original scope and preserve their dates.
   - Keep the same scope and workspace for preview and apply. In Codex, run `memory_sleep_run` with `dry_run=false`, then inspect remaining candidates with `memory_get`. Use `memory_merge` only for compatible facts in the same scope. Leave ambiguous conflicts for the user.
   - In Codex, call `memory_admin(action="mark_dream_complete")` only after a full review. For a scoped cleanup, a failed review, or more available threads than reviewed, report partial progress and leave the global timestamp unchanged.
3. **Present audit report**
   - Summarize what was merged, archived, or kept, plus the updated `MEMORY.md` line/byte watermark.
   - Remind the user that every archived entry can be restored within 30 days using `memory_archive_manage`.
