import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from mnemos.codex_hooks import handle_codex_hook
from mnemos.distill import find_distill_candidates, read_distill_log, run_distill
from mnemos.maintenance import mark_dream_complete
from mnemos.markdown_store import utc_now
from mnemos.service import MnemosService

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class _MockDistillLLMServer:
    def __init__(self, response_text: str, reject_response_format_once: bool = False) -> None:
        self.response_text = response_text
        self.reject_response_format_once = reject_response_format_once
        self.calls: List[Dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.calls.append({"path": self.path, "body": body})

                if parent.reject_response_format_once and "response_format" in body:
                    parent.reject_response_format_once = False
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"response_format unsupported"}')
                    return

                if self.path.endswith("/chat/completions"):
                    payload = {
                        "choices": [{"message": {"role": "assistant", "content": parent.response_text}}]
                    }
                elif self.path.endswith("/api/chat"):
                    payload = {"message": {"role": "assistant", "content": parent.response_text}}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_MockDistillLLMServer":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def _write_transcript(path: Path, pairs: List[tuple[str, str]]) -> None:
    rows = []
    step = 0
    for idx, (user_msg, assistant_msg) in enumerate(pairs):
        ts_u = f"2027-01-01T05:{idx:02d}:00Z"
        ts_a = f"2027-01-01T05:{idx:02d}:10Z"
        rows.append(
            {
                "step_index": step,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": ts_u,
                "content": f"<USER_REQUEST>\n{user_msg}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>",
            }
        )
        step += 1
        rows.append(
            {
                "step_index": step,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": ts_a,
                "content": assistant_msg,
            }
        )
        step += 1
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


class TestBatchDistill(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.workspace = Path(self.tmp.name) / "demo-repo"
        self.workspace.mkdir()
        self.svc = MnemosService(data_dir=self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_anti_garbage_gates_and_direct_write_mute(self) -> None:
        tr = Path(self.tmp.name) / "t1.jsonl"
        # Only 1 turn (2 messages) -> must be skipped by min_new_messages=4
        _write_transcript(tr, [("帮我看下报错", "好的，已修复。")])
        self.svc.archive_transcript(conversation_id="conv-short", transcript_path=tr, workspace_paths=[str(self.workspace)])

        ready, skipped = find_distill_candidates(self.data_dir, self.svc.cfg["distill"])
        self.assertEqual(ready, [])
        self.assertEqual(skipped[0]["reason"], "below_min_new_messages")

        # Grow to 2 turns (4 messages) -> passes count gate
        _write_transcript(
            tr,
            [
                ("以后后端接口都别用 axios，统一用原生 fetch。", "明白，后续统一使用 fetch。"),
                ("测试也别写一堆无意义的 mock。", "收到，优先写精简高价值集成测试。"),
            ],
        )
        self.svc.archive_transcript(conversation_id="conv-short", transcript_path=tr, workspace_paths=[str(self.workspace)])
        ready2, _ = find_distill_candidates(self.data_dir, self.svc.cfg["distill"])
        self.assertEqual(len(ready2), 1)
        self.assertEqual(len(ready2[0]["messages"]), 4)

        # Direct main-agent save in same conversation mutes redundant distillation
        self.svc.save_memory(
            title="偏好 fetch",
            content="前端与脚本统一用原生 fetch 而非 axios。",
            mem_type="feedback",
            source="manual",
            source_conversation="conv-short",
        )
        ready3, skipped3 = find_distill_candidates(self.data_dir, self.svc.cfg["distill"])
        self.assertEqual(ready3, [])
        self.assertEqual(skipped3[0]["reason"], "recent_direct_write_mute")

    def test_dry_run_apply_risk_blocking_and_cooldown(self) -> None:
        tr = Path(self.tmp.name) / "t2.jsonl"
        _write_transcript(
            tr,
            [
                ("记得我下周二 2027-01-05 要上线新版本", "好的，祝顺利。"),
                ("顺便 API 都走内网网关 10.0.0.8", "已了解。"),
            ],
        )
        self.svc.archive_transcript(conversation_id="conv-distill", transcript_path=tr, workspace_paths=[str(self.workspace)])

        mock_llm_out = """```json
{
  "memories": [
    {
      "title": "新版本上线日期",
      "summary": "2027-01-05 计划上线新版本",
      "content": "项目计划于 2027-01-05 上线新版本，接口通过内网网关 10.0.0.8 访问。",
      "type": "project",
      "scope": "project",
      "durability": "temporary",
      "importance": 0.8,
      "tags": ["release", "gateway"]
    },
    {
      "title": "泄露凭据测试",
      "summary": "含密钥",
      "content": "API key is sk-proj1234567890abcdefghijklmnop",
      "type": "reference",
      "scope": "global"
    }
  ]
}
```"""
        with _MockDistillLLMServer(mock_llm_out, reject_response_format_once=True) as srv:
            self.svc.admin(
                action="configure",
                config_patch={
                    "distill": {
                        "enabled": True,
                        "provider": "openai",
                        "model": "cheap-mini",
                        "base_url": srv.url,
                    }
                },
            )

            # Dry run previews proposals & filters risky secret, writes nothing
            preview = run_distill(self.svc, dry_run=True)
            self.assertTrue(preview["ran"])
            self.assertEqual(len(preview["proposed"]), 1)
            self.assertEqual(len(preview["saved"]), 0)
            self.assertEqual(len(preview["rejected"]), 1)
            self.assertIn("risk_blocked", preview["rejected"][0]["reason"])
            # Verified HTTP 400 fallback retried cleanly without response_format
            self.assertEqual(len(srv.calls), 2)

            # Real run writes memory with source='auto_distill', advances cursor, logs audit
            applied = run_distill(self.svc, dry_run=False)
            self.assertTrue(applied["ran"])
            self.assertEqual(len(applied["saved"]), 1)
            saved_rec = self.svc.store.find_by_id(applied["saved"][0]["id"])
            self.assertIsNotNone(saved_rec)
            assert saved_rec is not None
            self.assertEqual(saved_rec.source, "auto_distill")
            self.assertTrue(saved_rec.scope.startswith("project:"))

            log_entries = read_distill_log(self.data_dir)
            self.assertEqual(len(log_entries), 1)
            self.assertEqual(log_entries[0]["saved_ids"], [saved_rec.id])

            # Immediate second run finds nothing new (cursor advanced)
            again = run_distill(self.svc, dry_run=False)
            self.assertFalse(again["ran"])
            self.assertEqual(again["reason"], "no_eligible_conversations")

    def test_resume_at_unsent_text_across_batch_and_message_boundaries(self) -> None:
        tr = self.workspace / "long.jsonl"
        # Split one oversized message, then leave a final reply below the
        # four-message gate. All three batches must remain independently eligible.
        long_prompt = "first" + "甲" * 1150 + "last"
        final_reply = "乙" * 850 + "end"
        _write_transcript(tr, [(long_prompt, "received"), ("next question", final_reply)])
        self.svc.archive_transcript(conversation_id="long", transcript_path=tr)
        self.svc.admin(action="configure", config_patch={"distill": {
            "provider": "ollama", "model": "test", "max_chars_per_run": 1000, "cooldown_minutes": 0,
        }})

        with patch("mnemos.distill.DistillLLMClient.complete_json", return_value={"memories": []}) as model:
            for _ in range(3):
                self.assertTrue(run_distill(self.svc, dry_run=False)["ran"])
            self.assertFalse(run_distill(self.svc, dry_run=False)["ran"])

        batches = [call.args[1].split("## New Conversation Messages to Inspect\n")[1] for call in model.call_args_list]
        self.assertTrue(all(len(batch) <= 1000 for batch in batches))
        self.assertEqual(sum(batch.count("甲") for batch in batches), 1150)
        self.assertIn("last", batches[1])
        self.assertIn("next question", batches[1])
        self.assertIn(final_reply, batches[2])
        self.assertEqual([row["messages_inspected"] for row in read_distill_log(self.data_dir)], [1, 3, 1])

    def test_codex_stop_only_schedules_the_archived_conversation(self) -> None:
        tr = self.workspace / "other.jsonl"
        _write_transcript(tr, [("Unrelated project", "ok"), ("Other request", "done")])
        self.svc.archive_transcript(conversation_id="unrelated", transcript_path=tr)
        payload = {"session_id": "active", "cwd": str(self.workspace)}

        def turn(number: int) -> None:
            base = {**payload, "turn_id": str(number)}
            handle_codex_hook(dict(base, hook_event_name="UserPromptSubmit", prompt="Current project"))
            handle_codex_hook(dict(base, hook_event_name="Stop", last_assistant_message="Current reply"))

        with _MockDistillLLMServer('{"memories": []}') as server:
            self.svc.admin(action="configure", config_patch={"distill": {
                "enabled": True, "provider": "ollama", "model": "test", "base_url": server.url,
            }})
            # Capture the actual worker command, then run it synchronously below.
            with patch.dict(os.environ, {"MNEMOS_DATA_DIR": str(self.data_dir)}), patch("mnemos.hooks.subprocess.Popen") as spawn:
                turn(1)  # Capture is disabled.
                self.svc.admin(action="configure", config_patch={"codex": {"archive_threads": True}})
                turn(2)  # Only two new messages, even though another thread is ready.
                spawn.assert_not_called()
                turn(3)
                self.svc.admin(action="configure", config_patch={"codex": {"archive_threads": False}})
                turn(4)  # Disabling capture must also stop automatic scheduling.
                spawn.assert_called_once()
                command = spawn.call_args.args[0]

            subprocess.run(command, check=True, timeout=5)
            self.assertEqual(len(server.calls), 1)
            prompt = server.calls[0]["body"]["messages"][-1]["content"]
            self.assertIn("Current project", prompt)
            self.assertNotIn("Unrelated project", prompt)
            stats = self.svc.admin(action="stats")
            self.assertFalse(stats["codex_archive_threads"])
            self.assertEqual(stats["distill_status"]["eligible_conversations_now"], 1)
            self.assertEqual(stats["retrieval"]["min_vector_cosine"], 0.38)

    def test_stop_hook_spawns_detached_bg_worker_end_to_end(self) -> None:
        tr = Path(self.tmp.name) / "t3.jsonl"
        _write_transcript(
            tr,
            [
                ("以后写文档一律用中文，不要中英混杂太严重。", "收到！"),
                ("代码注释也尽量简洁。", "明白！"),
            ],
        )
        mock_out = json.dumps(
            {
                "memories": [
                    {
                        "title": "文档语言偏好",
                        "summary": "文档统一使用中文并保持注释简洁",
                        "content": "主人偏好技术文档一律使用中文，代码注释保持简洁。",
                        "type": "user",
                        "scope": "global",
                        "importance": 0.75,
                    }
                ]
            },
            ensure_ascii=False,
        )
        with _MockDistillLLMServer(mock_out) as srv:
            self.svc.admin(
                action="configure",
                config_patch={
                    "distill": {
                        "enabled": True,
                        "provider": "ollama",
                        "model": "qwen-mini",
                        "base_url": srv.url,
                    }
                },
            )
            env = os.environ.copy()
            env["PLUGIN_DATA"] = str(self.data_dir)
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, "./scripts/hook_stop.py"],
                cwd=str(PLUGIN_ROOT),
                env=env,
                input=json.dumps(
                    {
                        "conversationId": "conv-bg-1",
                        "workspacePaths": [str(self.workspace)],
                        "transcriptPath": str(tr),
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                    }
                ),
                text=True,
                capture_output=True,
                check=True,
                timeout=5,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertLess(elapsed_ms, 2000)

            # Wait briefly for detached background worker to finish and write distill.log
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if read_distill_log(self.data_dir):
                    break
                time.sleep(0.05)

            logs = read_distill_log(self.data_dir)
            self.assertEqual(len(logs), 1)
            self.assertEqual(len(logs[0]["saved_ids"]), 1)
            recalled = self.svc.search(query="文档语言偏好")
            self.assertEqual(len(recalled["results"]), 1)

    def test_recent_threads_after_last_dream_filter(self) -> None:
        tr_old = Path(self.tmp.name) / "old.jsonl"
        tr_new = Path(self.tmp.name) / "new.jsonl"
        _write_transcript(tr_old, [("旧消息", "旧回复")])
        self.svc.archive_transcript(conversation_id="conv-old", transcript_path=tr_old, workspace_paths=[str(self.workspace)])
        # Set dream completion timestamp 10 seconds in the future of old thread
        mark_dream_complete(self.data_dir, now=utc_now() + timedelta(seconds=10))
        time.sleep(0.05)

        _write_transcript(tr_new, [("新消息关于 Rust", "新回复")])
        res_new = self.svc.archive_transcript(conversation_id="conv-new", transcript_path=tr_new, workspace_paths=[str(self.workspace)])
        # Bump new thread mtime past dream completion time
        future_ts = (utc_now() + timedelta(seconds=20)).timestamp()
        os.utime(res_new["path"], (future_ts, future_ts))

        recent = self.svc.recent_threads(after_last_dream=True)
        cids = [t["conversation_id"] for t in recent["threads"]]
        self.assertEqual(cids, ["conv-new"])
        page = self.svc.recent_threads(max_threads=1, offset=1)
        self.assertEqual(page["total_available"], 2)
        self.assertEqual(page["threads"][0]["conversation_id"], "conv-old")
        with self.assertRaisesRegex(ValueError, "workspace_path"):
            self.svc.recent_threads(project_only=True)


if __name__ == "__main__":
    unittest.main()
