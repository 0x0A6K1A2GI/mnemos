"""Zero-dependency MCP stdio JSON-RPC 2.0 server exposing Mnemos memory tools."""

from __future__ import annotations

import json
import sys
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

from . import __version__
from .service import MnemosService

SERVER_INSTRUCTIONS = (
    "Mnemos provides persistent cross-session memory backed by Markdown files, "
    "SQLite FTS5 + optional vector hybrid search, archived conversation grep, "
    "and a 30-day recoverable archive. Keep queries in the user's original language, "
    "respect scope boundaries ('global' vs 'project'), and never store secrets."
)

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "memory_search",
        "description": (
            "Hybrid search across curated memories (SQLite FTS5 trigram/unicode61 + optional vector RRF). "
            "Keep query in the user's original language; do not translate proper nouns or error codes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query in original language."},
                "scope": {
                    "type": "string",
                    "enum": ["auto", "global", "project", "all"],
                    "default": "auto",
                    "description": "'auto' searches global + current project; 'global' or 'project' narrows scope.",
                },
                "workspace_path": {"type": "string", "description": "Active workspace directory path for project scope."},
                "type": {"type": "string", "enum": ["user", "feedback", "project", "reference"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_save",
        "description": (
            "Save a new durable memory as Markdown and update search index. "
            "Only L1 core memories (pinned=true or importance>=0.7) appear in startup MEMORY.md; "
            "lower-importance module/topic notes (default 0.5) stay L2 on-demand to avoid startup noise. "
            "Keep summary concise (<=60 chars). Never save secrets or code-derivable facts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Concise title."},
                "content": {"type": "string", "description": "Detailed memory content with absolute dates."},
                "type": {
                    "type": "string",
                    "enum": ["user", "feedback", "project", "reference"],
                    "default": "project",
                },
                "scope": {
                    "type": "string",
                    "default": "global",
                    "description": "'global', 'project' (requires workspace_path), or explicit 'project:<key>'.",
                },
                "workspace_path": {"type": "string", "description": "Required when scope='project'."},
                "summary": {"type": "string", "description": "Concise one-line pointer (20-60 chars) for MEMORY.md."},
                "durability": {"type": "string", "enum": ["permanent", "temporary"], "default": "permanent"},
                "expires_at": {"type": "string", "description": "Optional ISO 8601 expiry for temporary memories."},
                "importance": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "default": 0.5,
                    "description": "0.7+ enters startup MEMORY.md (L1 core); <0.7 stays L2 on-demand recall only.",
                },
                "pinned": {
                    "type": "boolean",
                    "default": False,
                    "description": "Force-include in startup MEMORY.md regardless of importance.",
                },
                "tags": {"type": "array", "items": {"type": "string"}},
                "source_conversation": {"type": "string"},
                "source_timestamp": {"type": "string", "description": "ISO 8601 timestamp of the originating message."},
            },
            "required": ["title", "content"],
        },
    },
    {
        "name": "memory_update",
        "description": "Update an existing memory by ID, refreshing modified timestamp, MEMORY.md, and index.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "content": {"type": "string"},
                "type": {"type": "string", "enum": ["user", "feedback", "project", "reference"]},
                "durability": {"type": "string", "enum": ["permanent", "temporary"]},
                "expires_at": {"type": "string"},
                "clear_expires_at": {"type": "boolean", "default": False},
                "importance": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "pinned": {"type": "boolean"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "source_timestamp": {"type": "string"},
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "memory_forget",
        "description": "Soft-delete a memory by ID, moving it into the 30-day recoverable archive.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "reason": {"type": "string", "default": "manual_forget"},
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "memory_get",
        "description": "Read the full Markdown content and metadata of a single memory by memory_id or filename.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "filename": {"type": "string"},
                "scope": {"type": "string", "default": "global"},
                "workspace_path": {"type": "string"},
            },
        },
    },
    {
        "name": "memory_list",
        "description": "List curated memories (metadata and summaries) for global and/or current project scopes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["auto", "global", "project", "all"], "default": "auto"},
                "workspace_path": {"type": "string"},
                "type": {"type": "string", "enum": ["user", "feedback", "project", "reference"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
    },
    {
        "name": "memory_grep_threads",
        "description": (
            "Search exact keywords or regex patterns across archived conversation threads. "
            "Use alongside memory_search to recall exact terms, error codes, or quotes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Keyword or regular expression to search for."},
                "workspace_path": {"type": "string", "description": "Workspace path when project_only=true."},
                "project_only": {"type": "boolean", "default": False},
                "conversation_id": {"type": "string", "description": "Optional single conversation ID filter."},
                "regex": {"type": "boolean", "default": False},
                "case_sensitive": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "context_lines": {"type": "integer", "minimum": 0, "maximum": 5, "default": 1},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "memory_recent_threads",
        "description": (
            "Read recent cleaned archived conversation excerpts (e.g. since the last Dream consolidation) "
            "so memory-dreamer or the agent can catch durable preferences/decisions missed during chat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_path": {"type": "string"},
                "project_only": {"type": "boolean", "default": False},
                "after_last_dream": {"type": "boolean", "default": False},
                "since_hours": {"type": "number", "minimum": 0.1},
                "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Skip this many matching threads to review the next page."},
                "max_threads": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                "max_chars_per_thread": {"type": "integer", "minimum": 500, "maximum": 16000, "default": 4000},
            },
        },
    },
    {
        "name": "memory_distill",
        "description": (
            "Send eligible archived messages and memory index excerpts to the configured model. "
            "Even dry_run=true calls the provider and can incur charges, but saves no memories. "
            "Use conversation_id to limit the scope. Only show_log=true is a local audit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Optional single conversation ID to distill."},
                "dry_run": {"type": "boolean", "default": True},
                "force": {"type": "boolean", "default": False, "description": "Bypass message count, cooldown and recent direct-write checks."},
                "show_log": {"type": "boolean", "default": False, "description": "Return recent entries from distill.log instead of running."},
                "log_limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
    },
    {
        "name": "memory_sleep_run",
        "description": (
            "Run local Layer 1 (exact dedup + expired temporary cleanup) and Layer 2 (same-scope vector clustering). "
            "Defaults to dry_run=true for safe preview; returns merge_candidates for memory-dreamer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["all", "auto", "global", "project"], "default": "all"},
                "workspace_path": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "include_vector": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "memory_merge",
        "description": (
            "Atomically synthesize multiple same-scope memories into one concise entry. "
            "Writes and verifies the new Markdown/index/vector first before archiving source_ids (rollback-safe)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "type": {"type": "string", "enum": ["user", "feedback", "project", "reference"]},
                "summary": {"type": "string"},
                "durability": {"type": "string", "enum": ["permanent", "temporary"], "default": "permanent"},
                "expires_at": {"type": "string"},
                "importance": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "pinned": {"type": "boolean"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["source_ids", "title", "content", "type"],
        },
    },
    {
        "name": "memory_archive_manage",
        "description": "List memories in the 30-day archive or restore a previously archived memory by ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "restore"]},
                "memory_id": {"type": "string", "description": "Required when action='restore'."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["action"],
        },
    },
    {
        "name": "memory_admin",
        "description": (
            "Inspect memory health/stats, update embedding or storage config, rebuild SQLite FTS5 or vector "
            "embeddings, or record completion of a Dream consolidation cycle."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["stats", "configure", "rebuild_index", "rebuild_embeddings", "mark_dream_complete"],
                },
                "workspace_path": {"type": "string"},
                "config": {"type": "object", "description": "Config patch object for action='configure'."},
            },
            "required": ["action"],
        },
    },
]


class MnemosMcpServer:
    """Stdio MCP server dispatching JSON-RPC 2.0 calls to MnemosService."""

    def __init__(self, service: Optional[MnemosService] = None) -> None:
        self.service = service or MnemosService()

    def _call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "memory_search":
            return self.service.search(
                query=str(args["query"]),
                scope=str(args.get("scope", "auto")),
                workspace_paths=args.get("workspace_path"),
                mem_type=args.get("type"),
                limit=args.get("limit"),
            )
        if name == "memory_save":
            return self.service.save_memory(
                title=str(args["title"]),
                content=str(args["content"]),
                mem_type=str(args.get("type", "project")),
                scope=str(args.get("scope", "global")),
                workspace_path=args.get("workspace_path"),
                summary=args.get("summary"),
                durability=str(args.get("durability", "permanent")),
                expires_at=args.get("expires_at"),
                importance=float(args.get("importance", 0.5)),
                pinned=bool(args.get("pinned", False)),
                tags=args.get("tags"),
                source_conversation=args.get("source_conversation"),
                source_timestamp=args.get("source_timestamp"),
            )
        if name == "memory_update":
            return self.service.update_memory(
                memory_id=str(args["memory_id"]),
                title=args.get("title"),
                summary=args.get("summary"),
                content=args.get("content"),
                mem_type=args.get("type"),
                durability=args.get("durability"),
                expires_at=args.get("expires_at"),
                clear_expires_at=bool(args.get("clear_expires_at", False)),
                importance=args.get("importance"),
                pinned=args.get("pinned"),
                tags=args.get("tags"),
                source_timestamp=args.get("source_timestamp"),
            )
        if name == "memory_forget":
            return self.service.forget_memory(
                memory_id=str(args["memory_id"]),
                reason=str(args.get("reason", "manual_forget")),
            )
        if name == "memory_get":
            return self.service.get_memory(
                memory_id=args.get("memory_id"),
                filename=args.get("filename"),
                scope=args.get("scope"),
                workspace_path=args.get("workspace_path"),
            )
        if name == "memory_list":
            return self.service.list_memories(
                scope=str(args.get("scope", "auto")),
                workspace_path=args.get("workspace_path"),
                mem_type=args.get("type"),
                limit=int(args.get("limit", 50)),
            )
        if name == "memory_grep_threads":
            return self.service.grep_threads(
                pattern=str(args["pattern"]),
                workspace_path=args.get("workspace_path"),
                project_only=bool(args.get("project_only", False)),
                conversation_id=args.get("conversation_id"),
                regex=bool(args.get("regex", False)),
                case_sensitive=bool(args.get("case_sensitive", False)),
                limit=int(args.get("limit", 20)),
                context_lines=int(args.get("context_lines", 1)),
            )
        if name == "memory_recent_threads":
            return self.service.recent_threads(
                workspace_path=args.get("workspace_path"),
                project_only=bool(args.get("project_only", False)),
                after_last_dream=bool(args.get("after_last_dream", False)),
                since_hours=args.get("since_hours"),
                offset=int(args.get("offset", 0)),
                max_threads=int(args.get("max_threads", 8)),
                max_chars_per_thread=int(args.get("max_chars_per_thread", 4000)),
            )
        if name == "memory_distill":
            return self.service.distill(
                conversation_id=args.get("conversation_id"),
                dry_run=bool(args.get("dry_run", True)),
                force=bool(args.get("force", False)),
                show_log=bool(args.get("show_log", False)),
                log_limit=int(args.get("log_limit", 20)),
            )
        if name == "memory_sleep_run":
            return self.service.sleep_run(
                scope=str(args.get("scope", "all")),
                workspace_path=args.get("workspace_path"),
                dry_run=bool(args.get("dry_run", True)),
                include_vector=bool(args.get("include_vector", True)),
            )
        if name == "memory_merge":
            return self.service.merge_memories(
                source_ids=list(args["source_ids"]),
                title=str(args["title"]),
                content=str(args["content"]),
                mem_type=str(args["type"]),
                summary=args.get("summary"),
                durability=str(args.get("durability", "permanent")),
                expires_at=args.get("expires_at"),
                importance=args.get("importance"),
                pinned=args.get("pinned"),
                tags=args.get("tags"),
            )
        if name == "memory_archive_manage":
            return self.service.archive_manage(
                action=str(args["action"]),
                memory_id=args.get("memory_id"),
                limit=int(args.get("limit", 50)),
            )
        if name == "memory_admin":
            return self.service.admin(
                action=str(args["action"]),
                workspace_path=args.get("workspace_path"),
                config_patch=args.get("config"),
            )
        raise KeyError(f"Unknown tool: {name}")

    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no 'id' and must not receive a response.
        if req_id is None:
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2024-11-05")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "mnemos-memory", "version": __version__},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                tool_args = {}
            try:
                result = self._call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_message(stream: BinaryIO) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read one JSON-RPC message supporting both NDJSON and Content-Length framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{") or stripped.startswith(b"["):
            return json.loads(stripped.decode("utf-8")), "ndjson"
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining headers until blank line
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "framed"
            return json.loads(body.decode("utf-8")), "framed"


def _write_message(stream: BinaryIO, payload: Dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "framed":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(service: Optional[MnemosService] = None) -> None:
    server = MnemosMcpServer(service=service)
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_message(stdin_buf)
        except Exception as exc:
            sys.stderr.write(f"[mnemos-mcp] parse error: {exc}\n")
            sys.stderr.flush()
            continue
        if msg is None:
            break
        if isinstance(msg, dict):
            resp = server.handle_message(msg)
            if resp is not None:
                _write_message(stdout_buf, resp, framing)
