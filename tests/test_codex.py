"""Exercise the plugin's declared commands with an isolated Codex home."""

import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from mnemos.service import MnemosService

ROOT = Path(__file__).resolve().parents[1]


class TestCodexPlugin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {"PATH": os.environ["PATH"], "CODEX_HOME": str(self.home)}
        self.workspace = self.home / "example project"
        self.workspace.mkdir()
        self.data = self.home / "mnemos"
        manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_text())
        self.hooks = json.loads((ROOT / manifest["hooks"]).read_text())["hooks"]
        self.server = json.loads((ROOT / manifest["mcpServers"]).read_text())["mcpServers"]["mnemos_memory"]

    def hook(self, event, **fields):
        payload = {
            "hook_event_name": event,
            "session_id": "demo",
            "turn_id": "t1",
            "cwd": str(self.workspace),
            **fields,
        }
        command = self.hooks[event][0]["hooks"][0]["command"]
        proc = subprocess.run(
            shlex.split(command.replace("${PLUGIN_ROOT}", str(ROOT))),
            cwd=self.workspace,
            # PLUGIN_DATA exists only in hooks. MCP and hooks must still agree.
            env={**self.env, "PLUGIN_DATA": str(self.home / "hook-only")},
            input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=5,
        )
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def test_mcp_save_then_scoped_hook_recall(self):
        # Save one L1 core memory (importance=0.8) and one L2 on-demand note (default importance=0.5)
        saves = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_save",
                    "arguments": {
                        "title": "Plot exports",
                        "summary": "Export Atlas charts as SVG",
                        "content": "Export charts as SVG for Atlas.",
                        "scope": "project",
                        "workspace_path": str(self.workspace),
                        "importance": 0.8,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "memory_save",
                    "arguments": {
                        "title": "Ghostty glow tuning",
                        "content": "Keep Ghostty terminal glow subtle and translucent between glyphs.",
                        "type": "feedback",
                        "scope": "project",
                        "workspace_path": str(self.workspace),
                    },
                },
            },
        ]
        proc = subprocess.run(
            [self.server["command"], *self.server["args"]],
            cwd=ROOT / self.server["cwd"], env=self.env,
            input="\n".join(json.dumps(s) for s in saves) + "\n",
            text=True, capture_output=True, check=True, timeout=5,
        )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        self.assertFalse(responses[0]["result"]["isError"])
        self.assertFalse(responses[1]["result"]["isError"])
        self.assertEqual(json.loads(responses[0]["result"]["content"][0]["text"])["tier"], "startup_index")
        self.assertEqual(json.loads(responses[1]["result"]["content"][0]["text"])["tier"], "on_demand")

        start = self.hook("SessionStart", source="startup")["hookSpecificOutput"]
        self.assertEqual(start["hookEventName"], "SessionStart")
        # L1 appears at startup; L2 stays hidden at startup to avoid unrelated-session noise
        self.assertIn("Plot exports", start["additionalContext"])
        self.assertNotIn("Ghostty glow tuning", start["additionalContext"])
        self.assertEqual(self.hook("UserPromptSubmit", prompt="Atlas", cwd=str(self.home)), {})
        result = self.hook("UserPromptSubmit", prompt="Atlas")["hookSpecificOutput"]
        self.assertEqual(result["hookEventName"], "UserPromptSubmit")
        self.assertIn("SVG", result["additionalContext"])
        # L2 still surfaces on demand when the user actually asks about Ghostty glow
        l2_recall = self.hook("UserPromptSubmit", prompt="Ghostty glow", turn_id="t1b")["hookSpecificOutput"]
        self.assertIn("translucent", l2_recall["additionalContext"])
        self.assertEqual(self.hook("UserPromptSubmit", prompt="Atlas", turn_id="t2"), {})
        self.hook("SessionStart", source="compact")
        self.assertIn("hookSpecificOutput", self.hook("UserPromptSubmit", prompt="Atlas", turn_id="t3"))
        self.assertEqual(self.hook("Stop", last_assistant_message="ok"), {})
        self.assertFalse((self.data / "threads").exists())

    def test_archive_is_opt_in_and_deduplicates_replayed_events(self):
        svc = MnemosService(data_dir=self.data)
        svc.admin(action="configure", config_patch={"codex": {"archive_threads": True}})
        for _ in range(2):
            self.hook("UserPromptSubmit", prompt="Which port?", transcript_path=None)
            self.hook("Stop", last_assistant_message="Port 6380", transcript_path=None)
        self.hook("UserPromptSubmit", prompt="-----BEGIN PRIVATE KEY-----", turn_id="t2")
        self.hook("Stop", last_assistant_message="sensitive response", turn_id="t2")
        self.hook("UserPromptSubmit", prompt="Next question", turn_id="t3")
        self.hook("Stop", last_assistant_message="Done", turn_id="t3")

        matches = svc.grep_threads(pattern="6380", project_only=True, workspace_path=str(self.workspace))
        self.assertEqual([hit["role"] for hit in matches["matches"]], ["Assistant"])
        thread, = (self.data / "threads").glob("*.md")
        history = thread.read_text()
        self.assertEqual(history.count("Which port?"), 1)
        self.assertIn("message_count: 4", history)
        self.assertNotIn("PRIVATE KEY", history)
        self.assertNotIn("sensitive response", history)
