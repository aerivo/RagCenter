import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from .bm25 import chunk_features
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
            self._initialize_bm25(connection)

    @staticmethod
    def _initialize_bm25(connection: psycopg.Connection) -> None:
        # Reuse the startup advisory lock and transaction. Never re-embed old
        # text or load the whole corpus into the API/worker process.
        needs_backfill, = connection.execute(
            """SELECT EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'chunks'::regclass AND attname IN ('bm25_tf', 'bm25_length')
                 AND NOT attnotnull AND NOT attisdropped)"""
        ).fetchone()
        if needs_backfill:
            with connection.cursor(name="bm25_backfill") as reader, connection.cursor() as writer:
                reader.execute("SELECT id, content FROM chunks WHERE bm25_tf IS NULL OR bm25_length IS NULL")
                while batch := reader.fetchmany(256):
                    writer.executemany(
                        "UPDATE chunks SET bm25_tf = %s, bm25_length = %s WHERE id = %s",
                        ((*chunk_features(content), chunk_id) for chunk_id, content in batch),
                    )
            connection.execute(
                "ALTER TABLE chunks ALTER COLUMN bm25_tf SET NOT NULL, ALTER COLUMN bm25_length SET NOT NULL"
            )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_chunks_bm25_tf ON chunks USING gin (bm25_tf)")

    @contextmanager
    def transaction(self, *, repeatable_read: bool = False) -> Iterator[Repository]:
        with psycopg.connect(self._dsn, row_factory=dict_row) as connection:
            if repeatable_read:
                connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            with connection.transaction():
                yield Repository(connection, self.dimensions)
