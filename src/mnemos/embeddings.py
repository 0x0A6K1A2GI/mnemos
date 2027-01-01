"""Zero-dependency embedding client (Ollama / OpenAI / Gemini) and vector math."""

from __future__ import annotations

import array
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence


def l2_normalize(vec: Sequence[float]) -> Optional[array.array]:
    """Convert sequence of floats into an L2-normalized float32 array."""
    if not vec:
        return None
    arr = array.array("f", (float(x) for x in vec))
    norm_sq = math.sumprod(arr, arr)
    if norm_sq <= 0.0 or not math.isfinite(norm_sq):
        return None
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return array.array("f", (x * inv_norm for x in arr))


def pack_normalized_vector(vec: Sequence[float]) -> Optional[bytes]:
    arr = l2_normalize(vec)
    return arr.tobytes() if arr is not None else None


def unpack_vector(blob: bytes) -> array.array:
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def cosine_normalized(a: array.array, b: array.array) -> float:
    """Cosine similarity of two pre-normalized float32 arrays via C-accelerated sumprod."""
    if len(a) != len(b) or not a:
        return 0.0
    val = float(math.sumprod(a, b))
    if val > 1.0:
        return 1.0
    if val < -1.0:
        return -1.0
    return val


class EmbeddingError(RuntimeError):
    """Raised when an explicit embedding request fails."""


class EmbeddingClient:
    """HTTP embedding client using Python stdlib only."""

    def __init__(self, embedding_cfg: Dict[str, Any]) -> None:
        self.provider = str(embedding_cfg.get("provider") or "none").strip().lower()
        self.model = str(embedding_cfg.get("model") or "").strip()
        self.base_url = str(embedding_cfg.get("base_url") or "").strip().rstrip("/")
        self.api_key_env = str(embedding_cfg.get("api_key_env") or "").strip()
        self.timeout_s = max(0.1, float(embedding_cfg.get("timeout_ms", 600)) / 1000.0)
        self.batch_timeout_s = max(1.0, float(embedding_cfg.get("batch_timeout_ms", 15000)) / 1000.0)

    def is_enabled(self) -> bool:
        return self.provider in {"ollama", "openai", "gemini"} and bool(self.model)

    def model_key(self) -> str:
        if not self.is_enabled():
            return ""
        return f"{self.provider}:{self.model}"

    def _resolve_api_key(self) -> str:
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "").strip()
        if self.provider == "openai":
            return os.environ.get("OPENAI_API_KEY", "").strip()
        if self.provider == "gemini":
            return os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()
        return ""

    def _resolve_base_url(self) -> str:
        if self.base_url:
            return self.base_url
        if self.provider == "ollama":
            return os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
        if self.provider == "openai":
            return os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        if self.provider == "gemini":
            return "https://generativelanguage.googleapis.com"
        return ""

    def _post_json(self, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout_s: float) -> Any:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:300]
            exc.close()
            raise EmbeddingError(f"HTTP {exc.code} from {self.provider}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise EmbeddingError(f"{self.provider} embedding request failed: {exc}") from exc

    def embed_texts(self, texts: List[str], *, use_batch_timeout: bool = True) -> List[bytes]:
        """Compute L2-normalized float32 vector blobs for a list of texts."""
        if not self.is_enabled():
            raise EmbeddingError("Embedding provider is not configured.")
        if not texts:
            return []

        timeout_s = self.batch_timeout_s if use_batch_timeout else self.timeout_s
        base = self._resolve_base_url()

        if self.provider == "ollama":
            raw_vecs = self._embed_ollama(base, texts, timeout_s)
        elif self.provider == "openai":
            raw_vecs = self._embed_openai(base, texts, timeout_s)
        elif self.provider == "gemini":
            raw_vecs = self._embed_gemini(base, texts, timeout_s)
        else:
            raise EmbeddingError(f"Unsupported embedding provider: {self.provider}")

        if len(raw_vecs) != len(texts):
            raise EmbeddingError(f"Expected {len(texts)} embeddings, received {len(raw_vecs)}")

        blobs: List[bytes] = []
        for vec in raw_vecs:
            blob = pack_normalized_vector(vec)
            if blob is None:
                raise EmbeddingError("Received empty or non-finite embedding vector.")
            blobs.append(blob)
        return blobs

    def embed_query_best_effort(self, text: str) -> tuple[Optional[array.array], Optional[str]]:
        """Attempt fast query embedding with short timeout; return (None, reason) on failure."""
        if not self.is_enabled():
            return None, "provider_not_configured"
        try:
            blobs = self.embed_texts([text], use_batch_timeout=False)
            return unpack_vector(blobs[0]), None
        except EmbeddingError as exc:
            return None, str(exc)

    def _embed_ollama(self, base: str, texts: List[str], timeout_s: float) -> List[List[float]]:
        # Modern Ollama >= 0.1.34 uses /api/embed with batch input
        try:
            data = self._post_json(f"{base}/api/embed", {"model": self.model, "input": texts}, {}, timeout_s)
            if isinstance(data, dict) and isinstance(data.get("embeddings"), list):
                return data["embeddings"]
        except EmbeddingError as exc:
            if "HTTP 404" not in str(exc):
                raise
        # Legacy Ollama fallback: /api/embeddings (single prompt per call)
        out: List[List[float]] = []
        for item in texts:
            data = self._post_json(f"{base}/api/embeddings", {"model": self.model, "prompt": item}, {}, timeout_s)
            vec = data.get("embedding") if isinstance(data, dict) else None
            if not isinstance(vec, list):
                raise EmbeddingError("Unexpected Ollama /api/embeddings response format.")
            out.append(vec)
        return out

    def _embed_openai(self, base: str, texts: List[str], timeout_s: float) -> List[List[float]]:
        api_key = self._resolve_api_key()
        headers: Dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = base if base.endswith("/embeddings") else f"{base}/embeddings"
        data = self._post_json(url, {"model": self.model, "input": texts}, headers, timeout_s)
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise EmbeddingError("Unexpected OpenAI embeddings response format.")
        rows_sorted = sorted(rows, key=lambda r: int(r.get("index", 0)))
        return [r["embedding"] for r in rows_sorted]

    def _embed_gemini(self, base: str, texts: List[str], timeout_s: float) -> List[List[float]]:
        api_key = self._resolve_api_key()
        if not api_key:
            raise EmbeddingError("Missing Gemini API key environment variable.")
        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        encoded_key = urllib.parse.quote(api_key, safe="")

        if len(texts) == 1:
            url = f"{base}/v1beta/{model_path}:embedContent?key={encoded_key}"
            payload = {"content": {"parts": [{"text": texts[0]}]}}
            data = self._post_json(url, payload, {}, timeout_s)
            values = data.get("embedding", {}).get("values") if isinstance(data, dict) else None
            if not isinstance(values, list):
                raise EmbeddingError("Unexpected Gemini embedContent response format.")
            return [values]

        url = f"{base}/v1beta/{model_path}:batchEmbedContents?key={encoded_key}"
        payload = {
            "requests": [
                {"model": model_path, "content": {"parts": [{"text": t}]}}
                for t in texts
            ]
        }
        data = self._post_json(url, payload, {}, timeout_s)
        embeddings = data.get("embeddings") if isinstance(data, dict) else None
        if not isinstance(embeddings, list):
            raise EmbeddingError("Unexpected Gemini batchEmbedContents response format.")
        return [item["values"] for item in embeddings]
