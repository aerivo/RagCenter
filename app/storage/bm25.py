"""Shared lexical analysis for stored chunks and BM25 queries."""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator

from psycopg.types.json import Jsonb


MAX_QUERY_TERMS = 256

# Keep experiment identifiers (EXP-42_v2) intact. Adjacent Han characters
# form overlapping bigrams so matching does not depend on word boundaries.
_TOKEN = re.compile(
    r"(?P<han>[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f]+)"
    r"|[a-z0-9]+(?:[-_][a-z0-9]+)*"
)


def _tokens(text: str, *, query: bool) -> Iterator[str]:
    for match in _TOKEN.finditer(unicodedata.normalize("NFKC", text).casefold()):
        word = match.group()
        if not match["han"] or len(word) == 1:
            yield word
            continue
        # Index individual characters for one-character searches, but avoid
        # matching unrelated chunks on a single character of a longer query.
        if not query:
            yield from word
        for i in range(len(word) - 1):
            yield word[i : i + 2]


def chunk_features(text: str) -> tuple[Jsonb, int]:
    frequencies = Counter(_tokens(text, query=False))
    return Jsonb(frequencies), frequencies.total()


def query_terms(query: str) -> list[str]:
    # Bound the number of posting lists before the database join, not just
    # the number of ranked results. Repeated terms should not inflate df.
    terms: dict[str, None] = {}
    for term in _tokens(query, query=True):
        terms[term] = None
        if len(terms) > MAX_QUERY_TERMS:
            raise ValueError(f"BM25 检索最多支持 {MAX_QUERY_TERMS} 个不同词项，请缩短查询")
    return list(terms)
