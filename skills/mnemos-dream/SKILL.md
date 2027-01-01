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

1. **Check current health**:
   - Call `memory_admin` with `action="stats"` (passing `workspace_path` when inside a workspace).
   - Call `memory_sleep_run` with `dry_run=true` to inspect exact duplicates, expired temporary memories, and vector candidate clusters.
2. **Delegate deep consolidation to `memory-dreamer`**:
   - Invoke the bundled `memory-dreamer` subagent via `invoke_subagent` (`TypeName: "memory-dreamer"`, `Role: "Memory Consolidator"`), passing the current `workspace_path` and whether the user requested a preview-only audit or full apply.
   - Wait for `memory-dreamer` to complete its four-phase cycle (Orient -> Gather -> Consolidate -> Prune).
3. **Present audit report**:
   - Summarize what was merged, archived, or kept, plus the updated `MEMORY.md` line/byte watermark.
   - Remind the user that every archived entry can be restored within 30 days using `memory_archive_manage`.
