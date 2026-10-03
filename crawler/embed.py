"""Local sentence embeddings for dedupe. No network, no API: the model ships in the image and runs on CPU."""
from __future__ import annotations

import os

MODEL = os.getenv("EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
DIMS = 384
MAX_CHARS = int(os.getenv("EMBED_MAX_CHARS", "2000"))


def text_for(job: dict) -> str:
    desc = (job.get("description") or "")[:MAX_CHARS]
    return f"{job.get('title') or ''}\n{job.get('company') or ''}\n{job.get('location') or ''}\n{desc}"


class Embedder:
    def __init__(self, model_name: str = MODEL):
        self.model_name = model_name
        self._model = None

    @classmethod
    def from_env(cls) -> "Embedder | None":
        if os.getenv("DEDUPE_EMBEDDINGS", "1") == "0":
            return None
        try:
            import sentence_transformers  # noqa: F401
        except ImportError:
            return None
        return cls()

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model_name, device="cpu")
        return self._model

    def encode(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vecs = self._load().encode(texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False)
        return [[float(x) for x in v] for v in vecs]
