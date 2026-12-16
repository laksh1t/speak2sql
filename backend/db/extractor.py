import logging
from typing import List

import numpy as np

from config import settings

logger = logging.getLogger("speak2sql.extractor")


class SchemaExtractor:
    """Computes FastEmbed embeddings (all-MiniLM-L6-v2, 384-dim) for schema text."""

    def __init__(self):
        self.model_name = settings.EMBEDDING_MODEL_NAME
        if "/" not in self.model_name:
            self.model_name = f"sentence-transformers/{self.model_name}"
        self.model = None

    def _load_model(self):
        if self.model is not None:
            return
        try:
            from fastembed import TextEmbedding

            self.model = TextEmbedding(model_name=self.model_name)
            logger.info(f"FastEmbed TextEmbedding ({self.model_name}) loaded.")
        except Exception as e:
            raise RuntimeError(
                f"FastEmbed embedding model '{self.model_name}' could not be loaded: {e}"
            ) from e

    def embed_many(self, texts: List[str]) -> List[List[float]]:
        """Embeds a batch of texts in a single model call."""
        if not texts:
            return []
        self._load_model()

        try:
            raw_vectors = list(self.model.embed(texts))
        except Exception as e:
            raise RuntimeError(f"FastEmbed embedding failed: {e}") from e

        vectors: List[List[float]] = []
        for raw in raw_vectors:
            vec = np.asarray(raw, dtype=np.float32)
            norm = np.linalg.norm(vec)
            if norm > 0:
                vec = vec / norm
            vectors.append([float(x) for x in vec])
        return vectors

    def embed_text(self, text: str) -> List[float]:
        """Produces a normalized embedding vector using FastEmbed only."""
        vectors = self.embed_many([text])
        return vectors[0] if vectors else []


schema_extractor = SchemaExtractor()
