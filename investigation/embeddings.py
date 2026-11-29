"""Embedding providers. The index identity includes provider, model, dimensions and chunker.

`hash` is a deterministic, offline lexical baseline (signed feature hashing of word
unigrams and bigrams). It is not a semantic embedding model; it exists so retrieval,
ingestion and tests work without network access. `openai` uses the embeddings API.
"""

import hashlib
import itertools
import math
import re

TOKEN = re.compile(r"[a-z0-9_]+")


class HashEmbedder:
    provider = "hash"

    def __init__(self, model: str, dimensions: int):
        if model != "feature-hash-v1":
            raise ValueError(f"Unknown hash embedding model {model}")
        self.model, self.dimensions = model, dimensions

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        words = TOKEN.findall(text.lower())
        terms = words + [f"{a} {b}" for a, b in itertools.pairwise(words)]
        vector = [0.0] * self.dimensions
        for term in terms:
            digest = hashlib.sha256(term.encode()).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            vector[index] += 1.0 if digest[4] & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]


class OpenAIEmbedder:
    provider = "openai"

    def __init__(self, settings):
        from openai import OpenAI

        if not (settings.openai_live_enabled and settings.openai_api_key):
            raise RuntimeError("OpenAI embeddings need OPENAI_LIVE_ENABLED=true and OPENAI_API_KEY")
        self.model, self.dimensions = settings.embedding_model, settings.embedding_dimensions
        self.client = OpenAI(api_key=settings.openai_api_key.get_secret_value(), base_url=settings.openai_base_url,
                             timeout=settings.investigation_provider_timeout_seconds, max_retries=0)

    def embed(self, texts: list[str]) -> list[list[float]]:
        response = self.client.embeddings.create(model=self.model, input=texts, dimensions=self.dimensions)
        return [item.embedding for item in response.data]


def make_embedder(settings):
    if settings.embedding_provider == "hash":
        return HashEmbedder(settings.embedding_model, settings.embedding_dimensions)
    return OpenAIEmbedder(settings)


def vector_literal(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.8g}" for v in values) + "]"
