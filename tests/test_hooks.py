import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mnemos.service import MnemosService

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class TestHooksSubprocess(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "plugin_data"
        self.artifact_dir = Path(self.tmp.name) / "artifacts"
        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir()
        self.artifact_dir.mkdir()

        self.env = os.environ.copy()
        self.env["PLUGIN_DATA"] = str(self.data_dir)

        svc = MnemosService(data_dir=self.data_dir)
        svc.save_memory(
            title="Python 包管理工具",
            content="主人明确要求所有 Python 项目优先使用 uv 而不是 pip。",
            mem_type="user",
            scope="global",
            importance=0.9,
        )
        svc.save_memory(
            title="Ghostty 终端光晕",
            content="Theme Tool 的 Ghostty 光晕要轻薄透底，不要浓稠成喷漆色块。",
            mem_type="feedback",
            scope="global",
            importance=0.5,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_hook(self, script_name: str, payload: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, f"./scripts/{script_name}"],
            cwd=str(PLUGIN_ROOT),
            env=self.env,
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        return json.loads(proc.stdout)

    def test_session_start_injects_strict_protojson(self) -> None:
        out = self._run_hook(
            "hook_session_start.py",
            {
                "conversationId": "conv-1",
                "workspacePaths": [str(self.workspace)],
                "artifactDirectoryPath": str(self.artifact_dir),
                "hookEventName": "SessionStart",
            },
        )
        self.assertEqual(set(out.keys()), {"injectSteps"})
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Python 包管理工具", msg)
        self.assertNotIn("Ghostty 终端光晕", msg)
        self.assertIn("Plus 1 on-demand memories", msg)
        self.assertIn("<mnemos_startup_memory>", msg)

    def test_pre_invocation_cadence_and_deduplication(self) -> None:
        base_payload = {
            "conversationId": "conv-2",
            "workspacePaths": [str(self.workspace)],
            "artifactDirectoryPath": str(self.artifact_dir),
            "lastUserInput": "<USER_REQUEST>\nPython 包管理用什么工具？\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>",
            "hookEventName": "PreInvocation",
        }
        # invocationNum > 0 must immediately no-op
        out_mid = self._run_hook("hook_pre_invocation.py", {**base_payload, "invocationNum": 1})
        self.assertEqual(out_mid, {})

        # First turn invocationNum == 0 injects recalled memory
        out_first = self._run_hook("hook_pre_invocation.py", {**base_payload, "invocationNum": 0})
        self.assertEqual(set(out_first.keys()), {"injectSteps"})
        text = out_first["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<mnemos_recalled_memories>", text)
        self.assertIn("uv", text)

        # Second turn asking same thing in same conversation must not re-inject same memory ID
        out_second = self._run_hook("hook_pre_invocation.py", {**base_payload, "invocationNum": 0})
        self.assertEqual(out_second, {})

    def test_stop_hook_archives_transcript(self) -> None:
        transcript = self.artifact_dir / "transcript.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2027-01-01T06:00:00Z",
                    "content": "<USER_REQUEST>\n记一下 Redis 端口改成了 6380。\n</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        out = self._run_hook(
            "hook_stop.py",
            {
                "conversationId": "conv-stop-1",
                "workspacePaths": [str(self.workspace)],
                "transcriptPath": str(transcript),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "hookEventName": "Stop",
            },
        )
        self.assertEqual(out, {})
        archived = self.data_dir / "threads" / "conv-stop-1.md"
        self.assertTrue(archived.is_file())
        self.assertIn("6380", archived.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
