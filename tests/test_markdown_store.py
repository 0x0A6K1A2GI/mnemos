import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from mnemos.markdown_store import MarkdownStore, iso_utc, parse_iso, utc_now
from mnemos.paths import SCOPE_GLOBAL, derive_project_key


class TestMarkdownStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.mem_root = self.data_dir / "memories"
        self.store = MarkdownStore(
            data_dir=self.data_dir,
            memory_root=self.mem_root,
            max_index_lines=10,
            max_index_bytes=4096,
            temporary_ttl_days=30,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_create_read_update_and_index_cap(self) -> None:
        rec, status = self.store.create_memory(
            scope=SCOPE_GLOBAL,
            mem_type="user",
            title="Python 工具链偏好",
            content="主机运行 Linux，偏好使用 uv 管理 Python 虚拟环境与依赖。",
            tags=["python", "uv"],
            importance=0.9,
        )
        self.assertEqual(status.entry_count, 1)
        self.assertFalse(status.over_limit)

        loaded = self.store.find_by_id(rec.id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.title, "Python 工具链偏好")
        self.assertEqual(loaded.tags, ["python", "uv"])

        updated, _ = self.store.update_memory(
            rec.id,
            content="主机运行 Linux，偏好使用 uv 与 ruff 管理 Python 项目。",
            importance=0.95,
        )
        self.assertIn("ruff", updated.content)
        self.assertAlmostEqual(updated.importance, 0.95)

        # Exceed max_index_lines=10 with L1 startup-indexed entries
        for i in range(12):
            _, st = self.store.create_memory(
                scope=SCOPE_GLOBAL,
                mem_type="project",
                title=f"条目 {i}",
                content=f"测试索引上限截断的第 {i} 条内容。",
                importance=0.8,
            )
        self.assertTrue(st.over_limit)
        capped, truncated = self.store.read_capped_index(SCOPE_GLOBAL)
        self.assertTrue(truncated)
        self.assertLessEqual(len(capped.splitlines()), 10)

    def test_l1_l2_startup_tiering_and_summary_compaction(self) -> None:
        long_body = (
            "2027-01-01 用户多次指出 Theme Tool 的 Ghostty 光晕过于浓稠，像喷漆。"
            "偏好最初清晰的字形，轻微提亮、余光淡而透。要求增加扩散范围时应控制光量，避免把相邻字符之间填成连续的色块。"
        )
        # Default importance=0.5, pinned=False -> L2 on-demand only (0 startup noise!)
        l2_rec, st1 = self.store.create_memory(
            scope=SCOPE_GLOBAL,
            mem_type="feedback",
            title="Ghostty 光晕偏好",
            content=long_body,
        )
        self.assertEqual(st1.entry_count, 0)
        self.assertEqual(st1.on_demand_count, 1)
        self.assertEqual(st1.total_count, 1)
        self.assertLessEqual(len(l2_rec.summary), 72)
        self.assertTrue(l2_rec.summary.endswith("…"))
        idx_text, _ = self.store.read_capped_index(SCOPE_GLOBAL)
        self.assertEqual(idx_text, "")

        # Pinning promotes to L1 startup index immediately
        _, st2 = self.store.update_memory(l2_rec.id, pinned=True)
        self.assertEqual(st2.entry_count, 1)
        self.assertEqual(st2.on_demand_count, 0)
        idx_text2, _ = self.store.read_capped_index(SCOPE_GLOBAL)
        self.assertIn("Ghostty 光晕偏好", idx_text2)
        self.assertIn("[pinned]", idx_text2)

    def test_archive_and_restore_preserves_id_and_extends_expired_temp(self) -> None:
        past = iso_utc(utc_now() - timedelta(days=2))
        rec, _ = self.store.create_memory(
            scope=SCOPE_GLOBAL,
            mem_type="project",
            title="短期发布任务",
            content="2026-12-30 完成支付网关压测。",
            durability="temporary",
            expires_at=past,
        )
        archived, _ = self.store.archive_memory(rec.id, reason="layer1_temporary_expired")
        self.assertIsNone(self.store.find_by_id(rec.id))
        self.assertEqual(archived.archived_reason, "layer1_temporary_expired")

        restored, _ = self.store.restore_memory(rec.id)
        self.assertEqual(restored.id, rec.id)
        self.assertIsNone(restored.archived_at)
        exp_dt = parse_iso(restored.expires_at)
        self.assertIsNotNone(exp_dt)
        assert exp_dt is not None
        self.assertGreater(exp_dt, utc_now())

    def test_git_worktree_shares_project_key(self) -> None:
        repo = Path(self.tmp.name) / "my-repo"
        (repo / ".git" / "worktrees" / "wt1").mkdir(parents=True)
        (repo / ".git" / "worktrees" / "wt1" / "commondir").write_text("../..\n", encoding="utf-8")
        wt = Path(self.tmp.name) / "my-repo-wt1"
        wt.mkdir()
        (wt / ".git").write_text(
            f"gitdir: {(repo / '.git' / 'worktrees' / 'wt1').resolve()}\n",
            encoding="utf-8",
        )
        sub = wt / "src" / "pkg"
        sub.mkdir(parents=True)

        k_main = derive_project_key(str(repo))
        k_wt = derive_project_key(str(wt))
        k_sub = derive_project_key(str(sub))
        self.assertEqual(k_main, k_wt)
        self.assertEqual(k_main, k_sub)


if __name__ == "__main__":
    unittest.main()
