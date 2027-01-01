import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class TestMcpServerEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "plugin_data"
        self.env = os.environ.copy()
        self.env["PLUGIN_DATA"] = str(self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _start_proc(self) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, str(PLUGIN_ROOT / "scripts" / "mcp_server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )

    def _rpc_ndjson(self, proc: subprocess.Popen, msg: Dict[str, Any]) -> Dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        line = proc.stdout.readline()
        return json.loads(line.decode("utf-8"))

    def _rpc_framed(self, proc: subprocess.Popen, msg: Dict[str, Any]) -> Dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        proc.stdin.flush()
        header = proc.stdout.readline().decode("ascii").strip()
        length = int(header.split(":", 1)[1].strip())
        proc.stdout.readline()  # blank line
        return json.loads(proc.stdout.read(length).decode("utf-8"))

    def test_ndjson_full_tool_lifecycle(self) -> None:
        proc = self._start_proc()
        try:
            init = self._rpc_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
                },
            )
            self.assertEqual(init["result"]["serverInfo"]["name"], "mnemos-memory")

            # Send notification (must not produce a response)
            assert proc.stdin is not None
            proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            proc.stdin.flush()

            tools = self._rpc_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = {t["name"] for t in tools["result"]["tools"]}
            self.assertEqual(len(tool_names), 13)
            self.assertTrue(
                {
                    "memory_search",
                    "memory_save",
                    "memory_merge",
                    "memory_admin",
                    "memory_recent_threads",
                    "memory_distill",
                }.issubset(tool_names)
            )

            # Save two memories
            s1 = self._rpc_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_save",
                        "arguments": {
                            "title": "默认编辑风格",
                            "content": "回复保持简洁，优先给可执行命令。",
                            "type": "user",
                            "scope": "global",
                            "importance": 0.85,
                        },
                    },
                },
            )
            self.assertFalse(s1["result"]["isError"])
            id1 = json.loads(s1["result"]["content"][0]["text"])["memory"]["id"]

            # Search
            q = self._rpc_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "memory_search", "arguments": {"query": "可执行命令"}},
                },
            )
            q_data = json.loads(q["result"]["content"][0]["text"])
            self.assertEqual(len(q_data["results"]), 1)
            self.assertEqual(q_data["results"][0]["id"], id1)

            # Forget -> Archive list -> Restore
            fg = self._rpc_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "memory_forget", "arguments": {"memory_id": id1}},
                },
            )
            self.assertFalse(fg["result"]["isError"])

            rs = self._rpc_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_archive_manage",
                        "arguments": {"action": "restore", "memory_id": id1},
                    },
                },
            )
            self.assertFalse(rs["result"]["isError"])
            self.assertEqual(json.loads(rs["result"]["content"][0]["text"])["restored_memory"]["id"], id1)

            # Admin stats
            st = self._rpc_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "memory_admin", "arguments": {"action": "stats"}},
                },
            )
            st_data = json.loads(st["result"]["content"][0]["text"])
            self.assertEqual(st_data["counts_by_scope"]["global"], 1)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=5)

    def test_content_length_framing_supported(self) -> None:
        proc = self._start_proc()
        try:
            resp = self._rpc_framed(proc, {"jsonrpc": "2.0", "id": 10, "method": "ping", "params": {}})
            self.assertEqual(resp["id"], 10)
            self.assertEqual(resp["result"], {})
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
