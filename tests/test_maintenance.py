import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from mnemos.embeddings import EmbeddingClient, pack_normalized_vector
from mnemos.maintenance import atomic_merge, check_dream_gate, mark_dream_complete, run_sleep_cycle
from mnemos.markdown_store import iso_utc, utc_now
from mnemos.service import MnemosService


class _FailingEmbedClient(EmbeddingClient):
    def __init__(self) -> None:
        super().__init__({"provider": "openai", "model": "broken-model", "base_url": "http://127.0.0.1:1"})


class TestMaintenance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.proj_a = Path(self.tmp.name) / "repo-a"
        self.proj_b = Path(self.tmp.name) / "repo-b"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.svc = MnemosService(data_dir=self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_scope_isolation_in_sleep_and_merge(self) -> None:
        # Identical content in global and project A must NEVER dedup across scopes (Alma PM-603)
        g = self.svc.save_memory(
            title="构建命令",
            content="使用 make test 运行全量测试。",
            scope="global",
        )["memory"]
        a = self.svc.save_memory(
            title="项目A构建命令",
            content="使用 make test 运行全量测试。",
            scope="project",
            workspace_path=str(self.proj_a),
        )["memory"]

        sleep_res = self.svc.sleep_run(scope="all", dry_run=False, include_vector=False)
        self.assertEqual(sleep_res["archived_count"], 0)
        self.assertIsNotNone(self.svc.store.find_by_id(g["id"]))
        self.assertIsNotNone(self.svc.store.find_by_id(a["id"]))

        # Cross-scope atomic_merge must be rejected
        with self.assertRaises(ValueError):
            self.svc.merge_memories(
                source_ids=[g["id"], a["id"]],
                title="非法跨作用域合并",
                content="合并内容",
                mem_type="project",
            )

    def test_layer1_expired_and_layer2_vector_clusters(self) -> None:
        past = iso_utc(utc_now() - timedelta(days=5))
        exp = self.svc.save_memory(
            title="已过期临时任务",
            content="2026-12-20 前提交报告。",
            durability="temporary",
            expires_at=past,
        )["memory"]

        # Create three memories with manually seeded normalized vectors for Layer 2 testing
        m1 = self.svc.save_memory(title="偏好A", content="用户偏好简洁代码风格。", importance=0.9)["memory"]
        m2 = self.svc.save_memory(title="偏好A重复", content="用户很喜欢简洁清晰的代码风格。", importance=0.4)["memory"]
        m3 = self.svc.save_memory(title="偏好A相关", content="用户偏好早返回并减少深层嵌套。", importance=0.6)["memory"]

        self.svc.admin(
            action="configure",
            config_patch={"embedding": {"provider": "ollama", "model": "test-vec"}},
        )
        mkey = self.svc.embeddings.model_key()
        for mid, vec in [
            (m1["id"], [1.0, 0.0, 0.0]),
            (m2["id"], [0.99, 0.08, 0.0]),  # cosine ~0.996 >= 0.95 (near duplicate)
            (m3["id"], [0.82, 0.57, 0.0]),  # cosine ~0.82 in [0.75, 0.95) (merge candidate)
        ]:
            rec = self.svc.store.find_by_id(mid)
            assert rec is not None
            self.svc.index.upsert_memory(rec, vector_blob=pack_normalized_vector(vec), model_key=mkey)

        preview = run_sleep_cycle(
            store=self.svc.store,
            index=self.svc.index,
            cfg=self.svc.cfg,
            embedding_client=self.svc.embeddings,
            dry_run=True,
        )
        reasons = {c["id"]: c["reason"] for c in preview["archive_candidates"]}
        self.assertEqual(reasons.get(exp["id"]), "layer1_temporary_expired")
        self.assertEqual(reasons.get(m2["id"]), "layer2_vector_near_duplicate")
        self.assertNotIn(m1["id"], reasons)
        self.assertEqual(len(preview["merge_candidates"]), 1)
        cand_ids = {e["id"] for e in preview["merge_candidates"][0]["entries"]}
        self.assertEqual(cand_ids, {m1["id"], m3["id"]})

        applied = run_sleep_cycle(
            store=self.svc.store,
            index=self.svc.index,
            cfg=self.svc.cfg,
            embedding_client=self.svc.embeddings,
            dry_run=False,
        )
        self.assertEqual(applied["archived_count"], 2)
        self.assertIsNone(self.svc.store.find_by_id(exp["id"]))
        self.assertIsNone(self.svc.store.find_by_id(m2["id"]))
        self.assertIsNotNone(self.svc.store.find_by_id(m1["id"]))

    def test_atomic_merge_rollback_on_failure_pm508(self) -> None:
        m1 = self.svc.save_memory(title="碎片1", content="后端服务端口为 8080。").get("memory")
        m2 = self.svc.save_memory(title="碎片2", content="后端服务启用了 WAL 模式 SQLite。").get("memory")

        # Failing embedder must abort BEFORE archiving m1 or m2
        with self.assertRaises(RuntimeError):
            atomic_merge(
                store=self.svc.store,
                index=self.svc.index,
                source_ids=[m1["id"], m2["id"]],
                title="后端服务配置汇总",
                content="后端监听 8080 并使用 WAL 模式 SQLite。",
                mem_type="project",
                embedding_client=_FailingEmbedClient(),
            )
        self.assertIsNotNone(self.svc.store.find_by_id(m1["id"]))
        self.assertIsNotNone(self.svc.store.find_by_id(m2["id"]))
        self.assertEqual(len(self.svc.store.list_archive()), 0)

        # Succeeding merge writes new record and archives sources with replaced_by pointer
        ok = self.svc.merge_memories(
            source_ids=[m1["id"], m2["id"]],
            title="后端服务配置汇总",
            content="后端监听 8080 并使用 WAL 模式 SQLite。",
            mem_type="project",
        )
        new_id = ok["merged_memory"]["id"]
        self.assertIsNotNone(self.svc.store.find_by_id(new_id))
        self.assertIsNone(self.svc.store.find_by_id(m1["id"]))
        self.assertIsNone(self.svc.store.find_by_id(m2["id"]))
        archived = {r.id: r for r in self.svc.store.list_archive()}
        self.assertEqual(archived[m1["id"]].replaced_by, new_id)
        self.assertEqual(archived[m2["id"]].replaced_by, new_id)

    def test_dream_four_gates_and_stale_lock_reclaim(self) -> None:
        dream_cfg = self.svc.cfg["dream"]
        threads_dir = self.data_dir / "threads"
        threads_dir.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            (threads_dir / f"conv_{i}.md").write_text("---\nconversation_id: c\n---\nhello\n", encoding="utf-8")

        # Never completed before + 5 sessions => ready
        g1 = check_dream_gate(self.data_dir, dream_cfg, ignore_throttle=True)
        self.assertTrue(g1["ready"])

        # After completion, time gate blocks for 24h
        now = utc_now()
        mark_dream_complete(self.data_dir, now=now)
        g2 = check_dream_gate(self.data_dir, dream_cfg, now=now + timedelta(hours=2), ignore_throttle=True)
        self.assertFalse(g2["ready"])
        self.assertEqual(g2["reason"], "time_gate")

        # Active live lock blocks
        lock_path = self.data_dir / ".dream-lock"
        lock_data = {
            "last_completed_at": iso_utc(now - timedelta(hours=48)),
            "holder_pid": os.getpid(),
            "acquired_at": iso_utc(now - timedelta(minutes=5)),
        }
        lock_path.write_text(json.dumps(lock_data), encoding="utf-8")
        g3 = check_dream_gate(self.data_dir, dream_cfg, now=now, ignore_throttle=True)
        self.assertFalse(g3["ready"])
        self.assertEqual(g3["reason"], "lock_held")

        # Lock older than 1h TTL is reclaimed even if PID is alive
        lock_data["acquired_at"] = iso_utc(now - timedelta(hours=2))
        lock_path.write_text(json.dumps(lock_data), encoding="utf-8")
        g4 = check_dream_gate(self.data_dir, dream_cfg, now=now, ignore_throttle=True)
        self.assertTrue(g4["ready"])


if __name__ == "__main__":
    unittest.main()
