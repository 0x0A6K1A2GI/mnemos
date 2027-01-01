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
   - In Codex, use the Mnemos MCP tools directly. Keep the same scope and workspace for preview and apply. Run `memory_sleep_run` with `dry_run=false`, then inspect remaining candidates with `memory_get`. Use `memory_merge` only for compatible facts in the same scope. Preserve original dates and leave ambiguous conflicts for the user.
   - In Codex, record a completed full cleanup with `memory_admin(action="mark_dream_complete")`. Skip that step for a partial cleanup.
3. **Present audit report**
   - Summarize what was merged, archived, or kept, plus the updated `MEMORY.md` line/byte watermark.
   - Remind the user that every archived entry can be restored within 30 days using `memory_archive_manage`.
