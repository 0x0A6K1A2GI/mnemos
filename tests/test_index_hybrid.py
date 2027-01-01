import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List

from mnemos.service import MnemosService


def _fake_embed(text: str, dim: int = 4) -> List[float]:
    """Deterministic semantic-like toy vectors for testing RRF hybrid search."""
    t = text.lower()
    if any(k in t for k in ("数据库", "sqlite", "postgres", "sql")):
        base = [0.95, 0.05, 0.0, 0.0]
    elif any(k in t for k in ("前端", "react", "vite", "css")):
        base = [0.05, 0.95, 0.0, 0.0]
    elif any(k in t for k in ("打包", "依赖", "uv", "虚拟环境")):
        base = [0.0, 0.05, 0.95, 0.0]
    else:
        base = [0.25, 0.25, 0.25, 0.25]
    if dim == 4:
        return base
    return (base + [0.1] * dim)[:dim]


class _MockEmbeddingServer:
    def __init__(self, dim: int = 4, delay_s: float = 0.0) -> None:
        self.dim = dim
        self.delay_s = delay_s
        self.requests: List[Dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.requests.append({"path": self.path, "body": body})
                if parent.delay_s > 0:
                    time.sleep(parent.delay_s)

                if self.path.endswith("/api/embed"):
                    inputs = body.get("input", [])
                    resp = {"embeddings": [_fake_embed(x, parent.dim) for x in inputs]}
                elif self.path.endswith("/embeddings"):
                    inputs = body.get("input", [])
                    resp = {
                        "data": [
                            {"index": i, "embedding": _fake_embed(x, parent.dim)}
                            for i, x in enumerate(inputs)
                        ]
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                encoded = json.dumps(resp).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    return

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_MockEmbeddingServer":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestHybridIndex(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.svc = MnemosService(data_dir=self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fts5_cjk_short_term_and_punctuation_safety(self) -> None:
        self.svc.save_memory(
            title="记忆系统方案",
            content="Antigravity 插件采用纯 Markdown 搭配 SQLite FTS5 trigram 实现中文子串检索，解决 ERR_CONN_RESET。",
            mem_type="project",
            tags=["mnemos", "sqlite"],
        )
        self.svc.save_memory(
            title="猫娘设定",
            content="代号 Neko，偏好简洁直接的工程反馈。",
            mem_type="user",
            tags=["persona"],
        )

        # CJK substring (>= 3 chars) via trigram
        r1 = self.svc.search(query="中文子串")
        self.assertEqual(r1["mode"], "fts_only")
        self.assertEqual(len(r1["results"]), 1)
        self.assertEqual(r1["results"][0]["title"], "记忆系统方案")

        # Short 2-char CJK fallback
        r2 = self.svc.search(query="猫娘")
        self.assertEqual(len(r2["results"]), 1)
        self.assertEqual(r2["results"][0]["title"], "猫娘设定")

        # Special punctuation & error identifier should never trigger FTS5 syntax error
        r3 = self.svc.search(query='ERR_CONN_RESET "C++" -bad *OR*')
        self.assertEqual(len(r3["results"]), 1)
        self.assertEqual(r3["results"][0]["title"], "记忆系统方案")

    def test_hybrid_vector_search_degradation_and_dimension_rebuild(self) -> None:
        with _MockEmbeddingServer(dim=4) as srv:
            self.svc.admin(
                action="configure",
                config_patch={
                    "embedding": {
                        "provider": "ollama",
                        "model": "mock-embed-v1",
                        "base_url": srv.url,
                        "timeout_ms": 600,
                    }
                },
            )
            self.svc.save_memory(
                title="存储引擎选型",
                content="决定采用 PostgreSQL 替代 MongoDB 存储交易账本。",
                mem_type="project",
            )
            self.svc.save_memory(
                title="前端脚手架",
                content="UI 界面使用 Vite 与 React 构建。",
                mem_type="project",
            )

            # Pure semantic match: query has "数据库" which is NOT in text ("PostgreSQL")!
            res = self.svc.search(query="数据库选型")
            self.assertEqual(res["mode"], "hybrid")
            self.assertEqual(len(res["results"]), 1)
            self.assertEqual(res["results"][0]["title"], "存储引擎选型")
            self.assertIsNotNone(res["results"][0]["vector_cosine"])

            # Configurable min_vector_cosine filters weak noise when raised above cosine
            self.svc.admin(action="configure", config_patch={"retrieval": {"min_vector_cosine": 0.99}})
            res_strict = self.svc.search(query="数据库选型")
            self.assertEqual(len(res_strict["results"]), 1)  # cosine=1.0 still passes
            self.svc.admin(action="configure", config_patch={"retrieval": {"min_vector_cosine": 0.38}})

        # Switch to a new model with different dimension (8d): should report stale then rebuild cleanly
        with _MockEmbeddingServer(dim=8) as srv8:
            self.svc.admin(
                action="configure",
                config_patch={
                    "embedding": {
                        "provider": "openai",
                        "model": "mock-embed-v2-8d",
                        "base_url": srv8.url,
                        "timeout_ms": 600,
                    }
                },
            )
            stats_before = self.svc.admin(action="stats")
            self.assertTrue(stats_before["vector_status"]["needs_rebuild"])

            rebuilt = self.svc.admin(action="rebuild_embeddings")
            self.assertEqual(rebuilt["embedded"], 2)
            self.assertEqual(rebuilt["dim"], 8)

            stats_after = self.svc.admin(action="stats")
            self.assertFalse(stats_after["vector_status"]["needs_rebuild"])
            self.assertEqual(stats_after["vector_status"]["stored_dim"], 8)

        # Graceful degradation when embedding endpoint times out
        with _MockEmbeddingServer(dim=8, delay_s=0.4) as slow_srv:
            self.svc.admin(
                action="configure",
                config_patch={
                    "embedding": {
                        "provider": "openai",
                        "model": "mock-embed-v2-8d",
                        "base_url": slow_srv.url,
                        "timeout_ms": 120,
                    }
                },
            )
            res_deg = self.svc.search(query="PostgreSQL")
            self.assertEqual(res_deg["mode"], "fts_only")
            self.assertEqual(len(res_deg["results"]), 1)
            self.assertEqual(res_deg["results"][0]["title"], "存储引擎选型")


if __name__ == "__main__":
    unittest.main()
