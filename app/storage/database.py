import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .repository import Repository


_SCHEMA = Path(__file__).with_name("schema.sql")


class Storage:
    def __init__(self, dsn: str | None = None) -> None:
        self._dsn = dsn or os.environ.get("RAGCENTER_DATABASE_URL")
        if not self._dsn:
            raise ValueError("Set RAGCENTER_DATABASE_URL to the PostgreSQL connection string")
        self.dimensions = int(os.environ.get("RAGCENTER_EMBEDDING_DIM", "1536"))
        if not 1 <= self.dimensions <= 16000:
            raise ValueError("RAGCENTER_EMBEDDING_DIM must be between 1 and 16000")

    def initialize(self) -> None:
        schema = sql.SQL(_SCHEMA.read_text(encoding="utf-8")).format(
            dimensions=sql.Literal(self.dimensions)
        )
        with psycopg.connect(self._dsn) as connection:
            # Multiple service workers may start against the same database.
            connection.execute("SELECT pg_advisory_xact_lock(hashtext('ragcenter.storage.init'))")
            connection.execute(schema)
            actual_dim, = connection.execute(
                """SELECT atttypmod FROM pg_attribute
                   WHERE attrelid = 'chunks'::regclass AND attname = 'embedding' AND NOT attisdropped"""
            ).fetchone()
            if actual_dim != self.dimensions:
                raise ValueError(
                    f"chunks.embedding has {actual_dim} dimensions, "
                    f"but RAGCENTER_EMBEDDING_DIM specifies {self.dimensions}"
                )
            # pgvector's HNSW index on vector supports up to 2000 dimensions.
            if self.dimensions <= 2000:
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS idx_chunks_embedding_cosine
                       ON chunks USING hnsw (embedding vector_cosine_ops)"""
                )

    @contextmanager
    def transaction(self) -> Iterator[Repository]:
        with psycopg.connect(self._dsn, row_factory=dict_row) as connection:
            with connection.transaction():
                yield Repository(connection, self.dimensions)
