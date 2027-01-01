import json
import tempfile
import unittest
from pathlib import Path

from mnemos.threads_archive import archive_transcript_incremental, grep_threads


class TestThreadsArchive(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir()
        self.transcript = Path(self.tmp.name) / "transcript.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_incremental_archive_and_grep(self) -> None:
        rows = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2027-01-01T05:00:00Z",
                "content": "<USER_REQUEST>\n上次那个 ERR_CONN_RESET 怎么修的？\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2027-01-01T05:00:05Z",
                "thinking": "internal thought should never be archived",
                "tool_calls": [{"name": "read_file"}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2027-01-01T05:00:06Z",
                "content": "giant tool dump should be skipped",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2027-01-01T05:00:10Z",
                "content": "当时把 keepalive timeout 从 60s 改成 30s 就解决了 ERR_CONN_RESET。",
            },
        ]
        self.transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

        res1 = archive_transcript_incremental(
            self.data_dir, "conv-abc-123", self.transcript, project_key="demo-1234"
        )
        self.assertEqual(res1["archived_messages"], 2)
        archived_text = Path(res1["path"]).read_text(encoding="utf-8")
        self.assertNotIn("ADDITIONAL_METADATA", archived_text)
        self.assertNotIn("internal thought", archived_text)
        self.assertNotIn("giant tool dump", archived_text)
        self.assertIn("ERR_CONN_RESET", archived_text)

        # Second call with no new lines archives 0 messages
        res2 = archive_transcript_incremental(
            self.data_dir, "conv-abc-123", self.transcript, project_key="demo-1234"
        )
        self.assertEqual(res2["archived_messages"], 0)

        # Append one more user step and verify incremental append
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 4,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "created_at": "2027-01-01T05:05:00Z",
                        "content": "<USER_REQUEST>\n顺便记录端口是 5432。\n</USER_REQUEST>",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        res3 = archive_transcript_incremental(
            self.data_dir, "conv-abc-123", self.transcript, project_key="demo-1234"
        )
        self.assertEqual(res3["archived_messages"], 1)
        self.assertEqual(res3["total_messages"], 3)

        # Exact grep with project filter
        found = grep_threads(self.data_dir, "keepalive timeout", project_key="demo-1234")
        self.assertEqual(len(found["matches"]), 1)
        self.assertEqual(found["matches"][0]["role"], "Assistant")
        self.assertEqual(found["matches"][0]["timestamp"], "2027-01-01T05:00:10Z")

        wrong_proj = grep_threads(self.data_dir, "keepalive timeout", project_key="other-9999")
        self.assertEqual(len(wrong_proj["matches"]), 0)


if __name__ == "__main__":
    unittest.main()
