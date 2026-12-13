from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, is_dataclass
from math import isfinite
from typing import Any, Literal

from psycopg import Connection, Cursor
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from .bm25 import chunk_features, query_terms

_ChunkRow = tuple[int, int, str, list[float] | None, Jsonb, int]
AccessMode = Literal["public", "feishu_acl"]
KnowledgeBaseAccessMode = Literal["public", "private"]
KnowledgeBaseRole = Literal["viewer", "editor", "owner"]
IndexStatus = Literal["pending", "indexing", "ready", "failed"]
_VALID_ACCESS_MODES = frozenset({"public", "feishu_acl"})
_VALID_KB_ACCESS_MODES = frozenset({"public", "private"})
_VALID_KB_ROLES = frozenset({"viewer", "editor", "owner"})
_VALID_INDEX_STATUSES = frozenset({"pending", "indexing", "ready", "failed"})
_MAX_INDEX_ERROR_LENGTH = 2000
_UNSET = object()


@dataclass(frozen=True)
class ChunkInput:
    content: str
    embedding: Sequence[float] | None = None


@dataclass(frozen=True)
class DocumentBlockInput:
    block_id: str
    block_type: str
    content: str
    heading_path: Sequence[str] = ()


def _validate_access_mode(access_mode: str) -> str:
    cleaned = access_mode.strip()
    if cleaned not in _VALID_ACCESS_MODES:
        raise ValueError(f"access_mode must be one of {sorted(_VALID_ACCESS_MODES)}")
    return cleaned


def _validate_kb_access_mode(access_mode: str) -> KnowledgeBaseAccessMode:
    cleaned = access_mode.strip()
    if cleaned not in _VALID_KB_ACCESS_MODES:
        raise ValueError(f"knowledge base access_mode must be one of {sorted(_VALID_KB_ACCESS_MODES)}")
    return cleaned  # type: ignore[return-value]


def _validate_kb_role(role: str) -> KnowledgeBaseRole:
    cleaned = role.strip()
    if cleaned not in _VALID_KB_ROLES:
        raise ValueError(f"knowledge base role must be one of {sorted(_VALID_KB_ROLES)}")
    return cleaned  # type: ignore[return-value]


def _validate_user_id(user_id: str) -> str:
    if not isinstance(user_id, str):
        raise TypeError("user_id must be a string")
    cleaned = user_id.strip()
    if not cleaned:
        raise ValueError("user_id must not be blank")
    if "\x00" in cleaned:
        raise ValueError("user_id must not contain NUL bytes")
    return cleaned


def _validate_index_status(index_status: str) -> str:
    cleaned = index_status.strip()
    if cleaned not in _VALID_INDEX_STATUSES:
        raise ValueError(f"index_status must be one of {sorted(_VALID_INDEX_STATUSES)}")
    return cleaned


def _sanitize_index_error(error: str | None) -> str | None:
    if error is None:
        return None
    if not isinstance(error, str):
        raise TypeError("index_error must be a string or None")
    cleaned = error.replace("\x00", "").strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_INDEX_ERROR_LENGTH:
        return f"{cleaned[: _MAX_INDEX_ERROR_LENGTH - 3]}..."
    return cleaned


def _validate_content(content: str | None) -> str | None:
    if content is None:
        return None
    if not isinstance(content, str):
        raise TypeError("content must be a string or None")
    if "\x00" in content:
        raise ValueError("content must not contain NUL bytes")
    return content


def _serialize_block_item(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        raw = dict(item)
    elif is_dataclass(item) and not isinstance(item, type):
        raw = {
            "block_id": getattr(item, "block_id"),
            "block_type": getattr(item, "block_type"),
            "content": getattr(item, "content"),
            "heading_path": list(getattr(item, "heading_path", ())),
        }
    else:
        raise TypeError("Each block must be a mapping or block dataclass")

    if "heading_path" in raw and raw["heading_path"] is not None:
        raw["heading_path"] = list(raw["heading_path"])
    return raw


def _serialize_blocks(blocks: Sequence[Any] | None) -> Jsonb | None:
    if blocks is None:
        return None
    if isinstance(blocks, (str, bytes, Mapping)):
        raise TypeError("Pass a sequence of structured document blocks")
    return Jsonb([_serialize_block_item(item) for item in blocks])


class Repository:
    def __init__(self, connection: Connection[DictRow], dimensions: int) -> None:
        self._connection = connection
        self._dimensions = dimensions

    def create_knowledge_base(
        self,
        name: str,
        description: str = "",
        *,
        access_mode: KnowledgeBaseAccessMode = "public",
        owner_id: str | None = None,
    ) -> int:
        validated_mode = _validate_kb_access_mode(access_mode)
        validated_owner = _validate_user_id(owner_id) if owner_id is not None else None
        cursor = self._connection.execute(
            """INSERT INTO knowledge_bases (name, description, access_mode, owner_id)
               VALUES (%s, %s, %s, %s)
               RETURNING id""",
            (name, description, validated_mode, validated_owner),
        )
        kb_id = cursor.fetchone()["id"]
        if validated_owner is not None:
            self.upsert_knowledge_base_permission(kb_id, validated_owner, "owner")
        return kb_id

    def get_knowledge_base(self, knowledge_base_id: int) -> DictRow | None:
        return self._connection.execute(
            "SELECT * FROM knowledge_bases WHERE id = %s", (knowledge_base_id,)
        ).fetchone()

    def list_knowledge_bases(self) -> list[DictRow]:
        return self._connection.execute("SELECT * FROM knowledge_bases ORDER BY id").fetchall()

    def list_accessible_knowledge_bases(self, user_id: str | None = None) -> list[DictRow]:
        """查询当前用户可见的知识库列表（public + 已授权的 private），附带文档数与当前角色。"""
        if user_id is None:
            return self._connection.execute(
                """SELECT kb.*,
                          NULL::TEXT AS user_role,
                          (SELECT COUNT(*) FROM documents AS d WHERE d.knowledge_base_id = kb.id) AS document_count
                   FROM knowledge_bases AS kb
                   WHERE kb.access_mode = 'public'
                   ORDER BY kb.id ASC"""
            ).fetchall()

        validated_user = _validate_user_id(user_id)
        return self._connection.execute(
            """SELECT kb.*,
                      COALESCE(
                          p.role,
                          CASE WHEN kb.owner_id = %s THEN 'owner' ELSE NULL END
                      ) AS user_role,
                      (SELECT COUNT(*) FROM documents AS d WHERE d.knowledge_base_id = kb.id) AS document_count
               FROM knowledge_bases AS kb
               LEFT JOIN knowledge_base_permissions AS p
                      ON p.knowledge_base_id = kb.id AND p.user_id = %s
               WHERE kb.access_mode = 'public'
                  OR p.user_id IS NOT NULL
                  OR kb.owner_id = %s
               ORDER BY kb.id ASC""",
            (validated_user, validated_user, validated_user),
        ).fetchall()

    def count_documents(self, knowledge_base_id: int) -> int:
        row = self._connection.execute(
            "SELECT COUNT(*) AS count FROM documents WHERE knowledge_base_id = %s",
            (knowledge_base_id,),
        ).fetchone()
        return int(row["count"]) if row is not None else 0

    def update_knowledge_base(
        self,
        knowledge_base_id: int,
        name: str,
        description: str,
        *,
        access_mode: Any = _UNSET,
        owner_id: Any = _UNSET,
    ) -> bool:
        assignments = ["name = %s", "description = %s"]
        params: list[Any] = [name, description]
        if access_mode is not _UNSET:
            assignments.append("access_mode = %s")
            params.append(_validate_kb_access_mode(access_mode))
        if owner_id is not _UNSET:
            assignments.append("owner_id = %s")
            params.append(_validate_user_id(owner_id) if owner_id is not None else None)
        params.append(knowledge_base_id)
        result = self._connection.execute(
            f"UPDATE knowledge_bases SET {', '.join(assignments)} WHERE id = %s",
            tuple(params),
        )
        return result.rowcount > 0

    def delete_knowledge_base(self, knowledge_base_id: int) -> bool:
        result = self._connection.execute(
            "DELETE FROM knowledge_bases WHERE id = %s", (knowledge_base_id,)
        )
        return result.rowcount > 0

    def upsert_knowledge_base_permission(
        self,
        knowledge_base_id: int,
        user_id: str,
        role: KnowledgeBaseRole,
    ) -> DictRow:
        validated_user = _validate_user_id(user_id)
        validated_role = _validate_kb_role(role)
        return self._connection.execute(
            """INSERT INTO knowledge_base_permissions (knowledge_base_id, user_id, role)
               VALUES (%s, %s, %s)
               ON CONFLICT (knowledge_base_id, user_id)
               DO UPDATE SET role = EXCLUDED.role, updated_at = CURRENT_TIMESTAMP
               RETURNING *""",
            (knowledge_base_id, validated_user, validated_role),
        ).fetchone()

    def get_knowledge_base_permission(
        self,
        knowledge_base_id: int,
        user_id: str,
    ) -> DictRow | None:
        validated_user = _validate_user_id(user_id)
        return self._connection.execute(
            """SELECT * FROM knowledge_base_permissions
               WHERE knowledge_base_id = %s AND user_id = %s""",
            (knowledge_base_id, validated_user),
        ).fetchone()

    def list_knowledge_base_permissions(self, knowledge_base_id: int) -> list[DictRow]:
        return self._connection.execute(
            """SELECT * FROM knowledge_base_permissions
               WHERE knowledge_base_id = %s
               ORDER BY id ASC""",
            (knowledge_base_id,),
        ).fetchall()

    def count_knowledge_base_owners(self, knowledge_base_id: int) -> int:
        row = self._connection.execute(
            """SELECT COUNT(*) AS count
               FROM knowledge_base_permissions
               WHERE knowledge_base_id = %s AND role = 'owner'""",
            (knowledge_base_id,),
        ).fetchone()
        return int(row["count"]) if row is not None else 0

    def delete_knowledge_base_permission(self, knowledge_base_id: int, user_id: str) -> bool:
        validated_user = _validate_user_id(user_id)
        result = self._connection.execute(
            """DELETE FROM knowledge_base_permissions
               WHERE knowledge_base_id = %s AND user_id = %s""",
            (knowledge_base_id, validated_user),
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
        content: str | None = None,
        blocks: Sequence[Any] | None = None,
        access_mode: AccessMode = "public",
        external_doc_token: str | None = None,
        external_doc_type: str | None = None,
        wiki_node_token: str | None = None,
        wiki_space_id: str | None = None,
        revision_id: int | None = None,
        index_status: IndexStatus = "pending",
    ) -> int:
        validated_content = _validate_content(content)
        serialized_blocks = _serialize_blocks(blocks)
        validated_access_mode = _validate_access_mode(access_mode)
        validated_index_status = _validate_index_status(index_status)
        resolved_size = (
            len(validated_content.encode("utf-8"))
            if size_bytes is None and validated_content is not None
            else size_bytes
        )

        cursor = self._connection.execute(
            """INSERT INTO documents (
                   knowledge_base_id, filename, source_uri, media_type, size_bytes,
                   content, blocks, access_mode, external_doc_token, external_doc_type,
                   wiki_node_token, wiki_space_id, revision_id, index_status
               )
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (
                knowledge_base_id,
                filename,
                source_uri,
                media_type,
                resolved_size,
                validated_content,
                serialized_blocks,
                validated_access_mode,
                external_doc_token,
                external_doc_type,
                wiki_node_token,
                wiki_space_id,
                revision_id,
                validated_index_status,
            ),
        )
        return cursor.fetchone()["id"]

    def get_document(self, document_id: int) -> DictRow | None:
        return self._connection.execute(
            "SELECT * FROM documents WHERE id = %s", (document_id,)
        ).fetchone()

    def get_document_by_external_token(
        self,
        knowledge_base_id: int,
        external_doc_token: str,
    ) -> DictRow | None:
        return self._connection.execute(
            """SELECT * FROM documents
               WHERE knowledge_base_id = %s AND external_doc_token = %s
               ORDER BY id DESC LIMIT 1""",
            (knowledge_base_id, external_doc_token),
        ).fetchone()

    def list_documents(
        self,
        knowledge_base_id: int,
        *,
        index_status: IndexStatus | None = None,
        only_public: bool = False,
    ) -> list[DictRow]:
        conditions = ["knowledge_base_id = %s"]
        params: list[Any] = [knowledge_base_id]
        if index_status is not None:
            conditions.append("index_status = %s")
            params.append(_validate_index_status(index_status))
        if only_public:
            conditions.append("access_mode = 'public'")
        where_clause = " AND ".join(conditions)
        return self._connection.execute(
            f"SELECT * FROM documents WHERE {where_clause} ORDER BY id ASC",
            tuple(params),
        ).fetchall()

    def update_document(
        self,
        document_id: int,
        *,
        filename: str,
        source_uri: str | None,
        media_type: str | None,
        size_bytes: int | None,
        content: Any = _UNSET,
        blocks: Any = _UNSET,
        access_mode: Any = _UNSET,
        external_doc_token: Any = _UNSET,
        external_doc_type: Any = _UNSET,
        wiki_node_token: Any = _UNSET,
        wiki_space_id: Any = _UNSET,
        revision_id: Any = _UNSET,
        index_status: Any = _UNSET,
        index_error: Any = _UNSET,
        bump_content_version: bool = False,
    ) -> bool:
        resolved_size = size_bytes
        if content is not _UNSET:
            validated_content = _validate_content(content)
            if resolved_size is None and validated_content is not None:
                resolved_size = len(validated_content.encode("utf-8"))
        else:
            validated_content = _UNSET

        assignments = [
            "filename = %s",
            "source_uri = %s",
            "media_type = %s",
            "size_bytes = %s",
        ]
        params: list[Any] = [filename, source_uri, media_type, resolved_size]

        if validated_content is not _UNSET:
            assignments.append("content = %s")
            params.append(validated_content)
        if blocks is not _UNSET:
            assignments.append("blocks = %s")
            params.append(_serialize_blocks(blocks))
        if access_mode is not _UNSET:
            assignments.append("access_mode = %s")
            params.append(_validate_access_mode(access_mode))
        if external_doc_token is not _UNSET:
            assignments.append("external_doc_token = %s")
            params.append(external_doc_token)
        if external_doc_type is not _UNSET:
            assignments.append("external_doc_type = %s")
            params.append(external_doc_type)
        if wiki_node_token is not _UNSET:
            assignments.append("wiki_node_token = %s")
            params.append(wiki_node_token)
        if wiki_space_id is not _UNSET:
            assignments.append("wiki_space_id = %s")
            params.append(wiki_space_id)
        if revision_id is not _UNSET:
            assignments.append("revision_id = %s")
            params.append(revision_id)
        if bump_content_version:
            assignments.append("content_version = content_version + 1")
        if index_status is not _UNSET:
            assignments.append("index_status = %s")
            params.append(_validate_index_status(index_status))
        if index_error is not _UNSET:
            assignments.append("index_error = %s")
            params.append(_sanitize_index_error(index_error))

        assignments.append("updated_at = CURRENT_TIMESTAMP")
        params.append(document_id)

        result = self._connection.execute(
            f"UPDATE documents SET {', '.join(assignments)} WHERE id = %s",
            tuple(params),
        )
        return result.rowcount > 0

    def mark_document_indexing(self, document_id: int, target_version: int) -> DictRow | None:
        """原子将匹配版本的文档状态置为 indexing，返回文档记录；版本不匹配或不存在时返回 None。"""
        return self._connection.execute(
            """UPDATE documents
               SET index_status = 'indexing',
                   index_error = NULL,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = %s AND content_version = %s
               RETURNING *""",
            (document_id, target_version),
        ).fetchone()

    def mark_document_index_pending(
        self,
        document_id: int,
        *,
        bump_content_version: bool = False,
    ) -> DictRow | None:
        """将文档重置为 pending（可选递增版本号使旧的在途任务自动失效），返回更新后的文档记录。"""
        version_clause = "content_version = content_version + 1, " if bump_content_version else ""
        return self._connection.execute(
            f"""UPDATE documents
                SET {version_clause}index_status = 'pending',
                    index_error = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING *""",
            (document_id,),
        ).fetchone()

    def mark_document_index_failed(
        self,
        document_id: int,
        target_version: int,
        error: str,
    ) -> bool:
        """仅当文档仍处于 target_version 时标记索引失败，避免旧任务覆盖新版本状态。"""
        result = self._connection.execute(
            """UPDATE documents
               SET index_status = 'failed',
                   index_error = %s,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = %s AND content_version = %s""",
            (_sanitize_index_error(error), document_id, target_version),
        )
        return result.rowcount > 0

    def list_stale_pending_documents(
        self,
        *,
        older_than_seconds: int = 300,
        limit: int = 100,
    ) -> list[DictRow]:
        """查询长时间停留在 pending 状态的文档，供兜底扫表重投任务使用。"""
        if older_than_seconds < 0:
            raise ValueError("older_than_seconds must be non-negative")
        if limit < 1:
            raise ValueError("limit must be positive")
        return self._connection.execute(
            """SELECT id, content_version
               FROM documents
               WHERE index_status = 'pending'
                 AND updated_at <= CURRENT_TIMESTAMP - (%s * INTERVAL '1 second')
               ORDER BY updated_at ASC
               LIMIT %s""",
            (older_than_seconds, limit),
        ).fetchall()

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

    def _prepare_chunk_rows(
        self,
        document_id: int,
        contents: Iterable[str | ChunkInput],
    ) -> list[_ChunkRow]:
        if isinstance(contents, (str, bytes)):
            raise TypeError("Pass an iterable of chunks")

        rows: list[_ChunkRow] = []
        for index, item in enumerate(contents):
            chunk = ChunkInput(item) if isinstance(item, str) else item
            embedding = None if chunk.embedding is None else self._vector(chunk.embedding)
            rows.append((document_id, index, chunk.content, embedding, *chunk_features(chunk.content)))
        return rows

    @staticmethod
    def _replace_chunk_rows(cursor: Cursor[DictRow], document_id: int, rows: list[_ChunkRow]) -> None:
        cursor.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
        if rows:
            cursor.executemany(
                """INSERT INTO chunks (document_id, chunk_index, content, embedding, bm25_tf, bm25_length)
                   VALUES (%s, %s, %s, %s::real[]::vector, %s, %s)""",
                rows,
            )

    def replace_chunks(self, document_id: int, contents: Iterable[str | ChunkInput]) -> None:
        """Atomically replace one document's ordered chunks and optional embeddings."""
        rows = self._prepare_chunk_rows(document_id, contents)
        with self._connection.transaction(), self._connection.cursor() as cursor:
            # Serialize concurrent replacements, including the first write to an empty document.
            cursor.execute("SELECT id FROM documents WHERE id = %s FOR UPDATE", (document_id,))
            if cursor.fetchone() is None:
                raise KeyError(f"Unknown document ID {document_id}")
            self._replace_chunk_rows(cursor, document_id, rows)

    def complete_document_indexing(
        self,
        document_id: int,
        target_version: int,
        contents: Iterable[str | ChunkInput],
    ) -> bool:
        """在版本仍为 target_version 时原子替换文档分块并标记索引完成；版本已过期则返回 False。"""
        rows = self._prepare_chunk_rows(document_id, contents)
        with self._connection.transaction(), self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, content_version FROM documents WHERE id = %s FOR UPDATE",
                (document_id,),
            )
            row = cursor.fetchone()
            if row is None or row["content_version"] != target_version:
                return False
            self._replace_chunk_rows(cursor, document_id, rows)
            cursor.execute(
                """UPDATE documents
                   SET index_status = 'ready',
                       indexed_version = %s,
                       index_error = NULL,
                       indexed_at = CURRENT_TIMESTAMP,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = %s""",
                (target_version, document_id),
            )
            return True

    def count_chunks(self, document_id: int) -> int:
        row = self._connection.execute(
            "SELECT COUNT(*) AS count FROM chunks WHERE document_id = %s",
            (document_id,),
        ).fetchone()
        return int(row["count"]) if row is not None else 0

    def count_chunks_by_document_ids(self, document_ids: Sequence[int]) -> dict[int, int]:
        if not document_ids:
            return {}
        unique_ids = list(dict.fromkeys(int(doc_id) for doc_id in document_ids))
        rows = self._connection.execute(
            """SELECT document_id, COUNT(*) AS count
               FROM chunks
               WHERE document_id = ANY(%s)
               GROUP BY document_id""",
            (unique_ids,),
        ).fetchall()
        return {int(row["document_id"]): int(row["count"]) for row in rows}

    def list_chunk_summaries(
        self,
        document_id: int,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DictRow]:
        if limit < 1:
            raise ValueError("limit must be positive")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        return self._connection.execute(
            """SELECT id, document_id, chunk_index, content, (embedding IS NOT NULL) AS has_embedding
               FROM chunks
               WHERE document_id = %s
               ORDER BY chunk_index ASC
               LIMIT %s OFFSET %s""",
            (document_id, limit, offset),
        ).fetchall()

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
        self,
        knowledge_base_id: int,
        embedding: Sequence[float],
        limit: int = 5,
        *,
        only_public: bool = False,
    ) -> list[DictRow]:
        """Return this knowledge base's nearest embedded chunks by ascending cosine distance."""
        if limit < 1:
            raise ValueError("limit must be positive")
        # Continue scanning HNSW candidates when the knowledge-base filter discards a match.
        self._connection.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        access_filter = " AND d.access_mode = 'public'" if only_public else ""
        return self._connection.execute(
            f"""SELECT c.id, c.document_id, c.chunk_index, c.content,
                      c.embedding <=> %s::real[]::vector AS distance,
                      d.access_mode, d.external_doc_token, d.external_doc_type, d.wiki_node_token,
                      d.filename, d.source_uri, d.wiki_space_id
               FROM chunks AS c JOIN documents AS d ON d.id = c.document_id
               WHERE d.knowledge_base_id = %s AND c.embedding IS NOT NULL{access_filter}
               ORDER BY distance LIMIT %s""",
            (self._vector(embedding), knowledge_base_id, limit),
        ).fetchall()

    def search_chunks_bm25(
        self,
        knowledge_base_id: int,
        query: str,
        limit: int = 5,
        *,
        only_public: bool = False,
    ) -> list[DictRow]:
        """Rank lexical matches by BM25 using each chunk as one document."""
        if limit < 1:
            raise ValueError("limit must be positive")
        terms = query_terms(query)
        if not terms:
            return []

        # The statistics and matches share the same scope and MVCC snapshot.
        # Inline the corpus CTE so the term lookup can use the JSONB GIN index.
        access_filter = " AND d.access_mode = 'public'" if only_public else ""
        return self._connection.execute(
            f"""WITH corpus AS NOT MATERIALIZED (
                    SELECT c.id, c.bm25_tf, c.bm25_length
                    FROM chunks c JOIN documents d ON d.id = c.document_id
                    WHERE d.knowledge_base_id = %(kb_id)s AND c.bm25_length > 0{access_filter}
                ), stats AS (
                    SELECT COUNT(*)::float8 AS n, AVG(bm25_length)::float8 AS avgdl FROM corpus
                ), matches AS (
                    SELECT c.id, c.bm25_length AS dl, (c.bm25_tf ->> q.term)::float8 AS tf,
                           COUNT(*) OVER (PARTITION BY q.term) AS df
                    FROM unnest(%(terms)s::text[]) AS q(term)
                    JOIN corpus c ON c.bm25_tf ? q.term
                ), ranked AS (
                    SELECT id, SUM(
                        ln(1 + (n - df + 0.5) / (df + 0.5)) *
                        (tf * (%(k1)s + 1)) / (tf + %(k1)s * (1 - %(b)s + %(b)s * dl / avgdl))
                    ) AS score
                    FROM matches CROSS JOIN stats
                    GROUP BY id ORDER BY score DESC, id LIMIT %(limit)s
                )
                SELECT c.id, c.document_id, c.chunk_index, c.content, r.score,
                       d.access_mode, d.external_doc_token, d.external_doc_type, d.wiki_node_token,
                       d.filename, d.source_uri, d.wiki_space_id
                FROM ranked r JOIN chunks c ON c.id = r.id JOIN documents d ON d.id = c.document_id
                ORDER BY r.score DESC, c.id""",
            {"kb_id": knowledge_base_id, "terms": terms, "k1": 1.2, "b": 0.75, "limit": limit},
        ).fetchall()
