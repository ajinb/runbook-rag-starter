"""Embedding model — swap freely.

Defaults to OpenAI's small embedding model since it's cheap, fast, and 1536-dim
matches what most starter examples assume. Replace with any other provider by
returning a Python list[float].
"""

from __future__ import annotations

import os

from openai import OpenAI

_EMBED_MODEL = os.environ.get("RUNBOOK_RAG_EMBED_MODEL", "text-embedding-3-small")
EMBED_DIM = 1536  # text-embedding-3-small dimension

# text-embedding-3-* accepts at most 8,191 tokens. A whole long runbook used to
# fail the request with a 400 and abort the entire `index` run. ~4 chars per
# token keeps this under the limit with headroom; the full body is still
# stored and sent to the answer model — only the embedding sees the prefix.
MAX_EMBED_CHARS = 24_000

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI()
    return _client


def embed(text: str) -> list[float]:
    """Return the embedding vector for the given text."""
    if not text.strip():
        raise ValueError("cannot embed empty text")
    kwargs = {}
    if _EMBED_MODEL.startswith("text-embedding-3"):
        # These models can shorten their output; ask for the store's width so
        # RUNBOOK_RAG_EMBED_MODEL=text-embedding-3-large works too.
        kwargs["dimensions"] = EMBED_DIM
    response = _get_client().embeddings.create(
        model=_EMBED_MODEL, input=text[:MAX_EMBED_CHARS], **kwargs
    )
    vector = response.data[0].embedding
    if len(vector) != EMBED_DIM:
        raise ValueError(
            f"{_EMBED_MODEL} returned {len(vector)} dimensions; the store expects {EMBED_DIM}. "
            "Pick a model that can return that width, or change EMBED_DIM and re-index."
        )
    return vector
