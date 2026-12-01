from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import isfinite

from psycopg import Connection
from psycopg.rows import DictRow


@dataclass(frozen=True)
class ChunkInput:
    content: str
    embedding: Sequence[float] | None = None


class Repository:
    def __init__(self, connection: Connection[DictRow], dimensions: int) -> None:
        self._connection = connection
        self._dimensions = dimensions

    def create_knowledge_base(self, name: str, description: str = "") -> int:
        cursor = self._connection.execute(
            "INSERT INTO knowledge_bases (name, description) VALUES (%s, %s) RETURNING id",
            (name, description),
        )
        return cursor.fetchone()["id"]

    def get_knowledge_base(self, knowledge_base_id: int) -> DictRow | None:
        return self._connection.execute(
            "SELECT * FROM knowledge_bases WHERE id = %s", (knowledge_base_id,)
        ).fetchone()

    def list_knowledge_bases(self) -> list[DictRow]:
        return self._connection.execute("SELECT * FROM knowledge_bases ORDER BY id").fetchall()

    def update_knowledge_base(self, knowledge_base_id: int, name: str, description: str) -> bool:
        result = self._connection.execute(
            "UPDATE knowledge_bases SET name = %s, description = %s WHERE id = %s",
            (name, description, knowledge_base_id),
        )
        return result.rowcount > 0

    def delete_knowledge_base(self, knowledge_base_id: int) -> bool:
        result = self._connection.execute(
            "DELETE FROM knowledge_bases WHERE id = %s", (knowledge_base_id,)
        )
        return result.rowcount > 0

    def create_document(
        self,
        knowledge_base_id: int,
        filename: str,
        *,
        source_uri: str | None = None,
        media_type: str | None = None,
        size_bytes: int | None = None,
    ) -> int:
        cursor = self._connection.execute(
            """INSERT INTO documents (knowledge_base_id, filename, source_uri, media_type, size_bytes)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (knowledge_base_id, filename, source_uri, media_type, size_bytes),
        )
        return cursor.fetchone()["id"]

    def get_document(self, document_id: int) -> DictRow | None:
        return self._connection.execute(
            "SELECT * FROM documents WHERE id = %s", (document_id,)
        ).fetchone()

    def list_documents(self, knowledge_base_id: int) -> list[DictRow]:
        return self._connection.execute(
            "SELECT * FROM documents WHERE knowledge_base_id = %s ORDER BY id", (knowledge_base_id,)
        ).fetchall()

    def update_document(
        self,
        document_id: int,
        *,
        filename: str,
        source_uri: str | None,
        media_type: str | None,
        size_bytes: int | None,
    ) -> bool:
        result = self._connection.execute(
            """UPDATE documents SET filename = %s, source_uri = %s, media_type = %s, size_bytes = %s
               WHERE id = %s""",
            (filename, source_uri, media_type, size_bytes, document_id),
        )
        return result.rowcount > 0

    def delete_document(self, document_id: int) -> bool:
        result = self._connection.execute("DELETE FROM documents WHERE id = %s", (document_id,))
        return result.rowcount > 0

    def _vector(self, embedding: Sequence[float]) -> list[float]:
        if isinstance(embedding, (str, bytes)) or len(embedding) != self._dimensions:
            raise ValueError(f"Expected an embedding of dimension {self._dimensions}")
        values = [float(value) for value in embedding]
        if not all(isfinite(value) for value in values) or not any(values):
            raise ValueError("Cosine search requires a finite, nonzero embedding")
        return values

    def replace_chunks(self, document_id: int, contents: Iterable[str | ChunkInput]) -> None:
        """Atomically replace one document's ordered chunks and optional embeddings."""
        if isinstance(contents, (str, bytes)):
            raise TypeError("Pass an iterable of chunks")

        def rows():
            for index, item in enumerate(contents):
                chunk = ChunkInput(item) if isinstance(item, str) else item
                embedding = None if chunk.embedding is None else self._vector(chunk.embedding)
                yield document_id, index, chunk.content, embedding

        with self._connection.transaction(), self._connection.cursor() as cursor:
            # Serialize concurrent replacements, including the first write to an empty document.
            cursor.execute("SELECT id FROM documents WHERE id = %s FOR UPDATE", (document_id,))
            if cursor.fetchone() is None:
                raise KeyError(f"Unknown document ID {document_id}")
            cursor.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
            cursor.executemany(
                """INSERT INTO chunks (document_id, chunk_index, content, embedding)
                   VALUES (%s, %s, %s, %s::real[]::vector)""",
                rows(),
            )

    def set_chunk_embedding(self, chunk_id: int, embedding: Sequence[float]) -> bool:
        result = self._connection.execute(
            "UPDATE chunks SET embedding = %s::real[]::vector WHERE id = %s",
            (self._vector(embedding), chunk_id),
        )
        return result.rowcount > 0

    def get_chunk(self, chunk_id: int) -> DictRow | None:
        return self._connection.execute(
            """SELECT id, document_id, chunk_index, content, embedding::real[] AS embedding
               FROM chunks WHERE id = %s""",
            (chunk_id,),
        ).fetchone()

    def list_chunks(self, document_id: int) -> list[DictRow]:
        return self._connection.execute(
            """SELECT id, document_id, chunk_index, content, embedding::real[] AS embedding
               FROM chunks WHERE document_id = %s ORDER BY chunk_index""",
            (document_id,),
        ).fetchall()

    def search_chunks(
        self, knowledge_base_id: int, embedding: Sequence[float], limit: int = 5
    ) -> list[DictRow]:
        """Return this knowledge base's nearest embedded chunks by ascending cosine distance."""
        if limit < 1:
            raise ValueError("limit must be positive")
        # Continue scanning HNSW candidates when the knowledge-base filter discards a match.
        self._connection.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        return self._connection.execute(
            """SELECT c.id, c.document_id, c.chunk_index, c.content,
                      c.embedding <=> %s::real[]::vector AS distance
               FROM chunks AS c JOIN documents AS d ON d.id = c.document_id
               WHERE d.knowledge_base_id = %s AND c.embedding IS NOT NULL
               ORDER BY distance LIMIT %s""",
            (self._vector(embedding), knowledge_base_id, limit),
        ).fetchall()
