import json
import math
import os
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import httpx
import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.api.router import api_v1_router
from app.authz import AccessSubject, RagAccessAuthorizer
from app.chunking import StructureChunker
from app.providers import HttpRerankProvider
from app.services import retrieve_chunks
from app.storage import ChunkInput, Storage
from app.storage.bm25 import MAX_QUERY_TERMS, chunk_features, query_terms
from app.workers.celery_app import WorkerRuntime
from app.workers.tasks import index_document_task


class BM25TokenTests(unittest.TestCase):
    def test_mixed_keywords_and_normalization(self) -> None:
        text = "双列广告 ARPU／ｅＣＰＭ，Exp-42_v2 arpu"
        self.assertEqual(query_terms(text), ["双列", "列广", "广告", "arpu", "ecpm", "exp-42_v2"])
        frequencies, length = chunk_features(text)
        self.assertEqual(frequencies.obj["arpu"], 2)
        self.assertEqual(frequencies.obj["广告"], 1)
        self.assertEqual(frequencies.obj["广"], 1)
        self.assertEqual(query_terms("广"), ["广"])
        self.assertEqual(length, 11)
        self.assertEqual(query_terms("！？ / *"), [])

    def test_limit_counts_unique_terms(self) -> None:
        self.assertEqual(query_terms("CTR " * (MAX_QUERY_TERMS + 1)), ["ctr"])
        with self.assertRaises(ValueError):
            query_terms(" ".join(str(i) for i in range(MAX_QUERY_TERMS + 1)))


def _hit(identifier: int, score: float, token: str | None = None) -> dict:
    return {
        "id": identifier, "document_id": identifier, "chunk_index": 0,
        "content": "广告 ARPU", "filename": "广告策略", "score": score,
        "access_mode": "feishu_acl" if token else "public", "external_doc_token": token,
    }


class BM25RetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = MagicMock(spec=Storage)
        self.repo = self.storage.transaction.return_value.__enter__.return_value
        self.repo.get_knowledge_base.return_value = {"id": 1, "access_mode": "public"}
        app = FastAPI()
        app.include_router(api_v1_router)
        app.state.storage = self.storage
        self.client = TestClient(app)
        self.payload = {"knowledge_base_id": 1, "query": "ARPU"}
        self.url = "/api/v1/rag/retrieve"

    def test_bm25_works_without_embeddings_and_returns_raw_score(self) -> None:
        self.assertEqual(self.client.post(self.url, json=self.payload).status_code, 503)
        self.repo.search_chunks_bm25.return_value = [_hit(1, 2.75), _hit(2, 1.1)]
        response = self.client.post(
            self.url, json={**self.payload, "mode": "bm25", "score_threshold": 1.5},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["mode"], "bm25")
        item, = response.json()["data"]["items"]
        self.assertEqual(item["score"], 2.75)
        self.assertIsNone(item["distance"])
        self.assertEqual(item["filename"], "广告策略")
        self.repo.search_chunks_bm25.assert_called_once_with(1, "ARPU", limit=5, only_public=True)
        self.repo.search_chunks.assert_not_called()

    def test_invalid_mode_and_thresholds(self) -> None:
        self.client.app.state.embedding_provider = Mock()
        invalid = [("unknown", 0), ("dense", 1.5), ("bm25", -1), ("bm25", "NaN"), ("bm25", "inf")]
        for mode, threshold in invalid:
            with self.subTest(mode=mode, threshold=threshold):
                payload = {**self.payload, "mode": mode, "score_threshold": threshold, "user_access_token": "dummy-secret"}
                response = self.client.post(self.url, json=payload)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("dummy-secret", response.text)
        self.repo.search_chunks_bm25.assert_not_called()

    def test_private_kb_denied_before_bm25(self) -> None:
        self.repo.get_knowledge_base.return_value = {"id": 1, "access_mode": "private"}
        response = self.client.post(self.url, json={**self.payload, "mode": "bm25"})
        self.assertEqual(response.status_code, 403)
        self.repo.search_chunks_bm25.assert_not_called()

    def test_threshold_then_acl_then_top_k_without_model_calls(self) -> None:
        self.repo.search_chunks_bm25.return_value = [
            _hit(1, 4.0, "denied"), _hit(2, 3.0, "allowed"), _hit(3, 2.5), _hit(4, 0.5, "low"),
        ]
        checker = Mock()
        checker.filter_readable.return_value = {("docx", "allowed")}
        embedder = Mock()
        result = retrieve_chunks(
            self.storage, embedder, **self.payload, mode="bm25", top_k=1, score_threshold=2.5,
            subject=AccessSubject(feishu_user_access_token="user-token"),
            authorizer=RagAccessAuthorizer(feishu_permission_checker=checker),
        )
        embedder.embed_query.assert_not_called()
        options = self.repo.search_chunks_bm25.call_args.kwargs
        self.assertFalse(options["only_public"])
        self.assertGreater(options["limit"], 1)
        targets = checker.filter_readable.call_args.args[0]
        self.assertEqual([target.doc_token for target in targets], ["denied", "allowed"])
        self.assertEqual([item.chunk_id for item in result.items], [2])
        self.assertEqual((result.filtered_out_by_acl, result.filtered_out_by_score), (1, 1))


@unittest.skipUnless(os.environ.get("RAGCENTER_TEST_DATABASE_URL"), "set RAGCENTER_TEST_DATABASE_URL")
class BM25PostgresTests(unittest.TestCase):
    def setUp(self) -> None:
        database = os.environ["RAGCENTER_TEST_DATABASE_URL"]
        schema = "test_ragcenter_bm25_" + uuid4().hex
        identifier = sql.Identifier(schema)
        with psycopg.connect(database) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))

        def drop_schema() -> None:
            with psycopg.connect(database) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))

        self.addCleanup(drop_schema)
        self.enterContext(patch.dict(os.environ, RAGCENTER_EMBEDDING_DIM="3"))
        self.dsn = make_conninfo(database, options=f"-c search_path={schema},public")
        self.storage = Storage(self.dsn)
        self.storage.initialize()

    def test_hybrid_retrieval_and_http_reranking(self) -> None:
        with self.storage.transaction() as repo:
            kb = repo.create_knowledge_base("商业化")
            doc = repo.create_document(kb, "策略库")
            repo.replace_chunks(doc, [
                ChunkInput("增加消费深度", [1, 0, 0]),
                ChunkInput("双列 ARPU", [0.8, 0.6, 0]),
                "ARPU ARPU",
            ])
            restricted = repo.create_document(kb, "受控策略", access_mode="feishu_acl", external_doc_token="private")
            repo.replace_chunks(restricted, [ChunkInput("ARPU 受控", [1, 0, 0])])

        def model(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertEqual(body["documents"], ["双列 ARPU", "增加消费深度", "ARPU ARPU"])
            return httpx.Response(200, json={"results": [
                {"index": 2, "relevance_score": 0.98},
                {"index": 0, "relevance_score": 0.7},
                {"index": 1, "relevance_score": 0.1},
            ]})

        app = FastAPI()
        app.include_router(api_v1_router)
        app.state.storage = self.storage
        app.state.embedding_provider = Mock()
        app.state.embedding_provider.embed_query.return_value = [1, 0, 0]
        http = self.enterContext(httpx.Client(transport=httpx.MockTransport(model)))
        app.state.rerank_provider = HttpRerankProvider("https://rank.example.test/v2/rerank", "test", client=http)
        client = self.enterContext(TestClient(app))
        payload = {"knowledge_base_id": kb, "mode": "hybrid", "query": "ARPU", "top_k": 1}
        url = "/api/v1/rag/retrieve"
        first, = client.post(url, json=payload).json()["data"]["items"]
        self.assertEqual((first["content"], first["dense_rank"], first["bm25_rank"]), ("双列 ARPU", 2, 2))
        self.assertAlmostEqual(first["score"], 2 / 62)
        promoted, = client.post(url, json={**payload, "rerank": True}).json()["data"]["items"]
        self.assertEqual((promoted["content"], promoted["rerank_score"]), ("ARPU ARPU", 0.98))
        self.assertIsNone(promoted["dense_rank"])
        self.assertAlmostEqual(promoted["score"], 1 / 61)

    def test_bm25_only_worker_to_api_without_model(self) -> None:
        with self.storage.transaction() as repo:
            kb = repo.create_knowledge_base("商业化")
            doc = repo.create_document(kb, "实验复盘", content="双列信息流广告曝光 EXP-47")
        runtime = WorkerRuntime(self.storage, None, StructureChunker())
        with (
            patch.dict(os.environ, RAGCENTER_INDEX_BM25_ONLY="true"),
            patch("app.workers.tasks.get_worker_runtime", return_value=runtime),
        ):
            result = index_document_task.run(document_id=doc, target_version=1)
        self.assertEqual(result["status"], "ready")
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.list_chunks(doc)[0]["embedding"])
            self.assertEqual(repo.search_chunks(kb, [1, 0, 0]), [])
        app = FastAPI()
        app.include_router(api_v1_router)
        app.state.storage = self.storage
        response = TestClient(app).post(
            "/api/v1/rag/retrieve",
            json={"knowledge_base_id": kb, "mode": "bm25", "query": "广告 EXP-47"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        hit, = response.json()["data"]["items"]
        self.assertEqual(hit["document_id"], doc)
        self.assertGreater(hit["score"], 0)
        self.assertIsNone(hit["distance"])

    def test_backfill_is_batched_and_preserves_existing_ids_and_vectors(self) -> None:
        with self.storage.transaction() as repo:
            kb = repo.create_knowledge_base("旧库")
            doc = repo.create_document(kb, "旧文档")
            repo.replace_chunks(doc, ["广告"] * 256 + [ChunkInput("EXP-42_v2", [1, 0, 0])])
            previous = repo.list_chunks(doc)
        # Simulate the pre-BM25 schema only in this test's temporary namespace.
        with psycopg.connect(self.dsn) as conn:
            conn.execute("ALTER TABLE chunks DROP COLUMN bm25_tf, DROP COLUMN bm25_length")
        self.storage.initialize()
        self.storage.initialize()
        with self.storage.transaction() as repo:
            self.assertEqual(repo.list_chunks(doc), previous)
            hit, = repo.search_chunks_bm25(kb, "exp-42_v2")
            self.assertEqual(hit["id"], previous[-1]["id"])
            self.assertEqual(repo.search_chunks_bm25(kb, "EXP-42_v3"), [])
            self.assertEqual(repo.search_chunks_bm25(kb, "？！"), [])
            tied = repo.search_chunks_bm25(kb, "广告 广告", limit=2)
            self.assertEqual([row["id"] for row in tied], [row["id"] for row in previous[:2]])
            self.assertEqual(tied, repo.search_chunks_bm25(kb, "广告", limit=2))

    def test_ranking_uses_only_public_kb_corpus_including_no_vector_chunks(self) -> None:
        with self.storage.transaction() as repo:
            kb = repo.create_knowledge_base("广告")
            doc = repo.create_document(kb, "指标")
            private_doc = repo.create_document(
                kb, "内部指标", access_mode="feishu_acl", external_doc_token="Acl",
            )
            other_doc = repo.create_document(repo.create_knowledge_base("其他"), "其他指标")
            repo.replace_chunks(doc, ["ARPU eCPM ROI", "CVR", "ARPU arpu"])
            repo.replace_chunks(private_doc, ["ARPU ARPU ARPU"])
            repo.replace_chunks(other_doc, ["ARPU"])

            hits = repo.search_chunks_bm25(kb, "arpu", only_public=True)
            self.assertEqual([row["content"] for row in hits], ["ARPU arpu", "ARPU eCPM ROI"])
            # Public corpus has 3 chunks, 2 matches and average length 2.
            idf = math.log(1 + (3 - 2 + 0.5) / (2 + 0.5))
            self.assertAlmostEqual(float(hits[0]["score"]), idf * 2 * 2.2 / (2 + 1.2), places=6)
            norm = 1.2 * (0.25 + 0.75 * 3 / 2)
            self.assertAlmostEqual(float(hits[1]["score"]), idf * 2.2 / (1 + norm), places=6)
            self.assertEqual(repo.search_chunks_bm25(kb, "ARPU", limit=1, only_public=True), hits[:1])
            self.assertEqual(len(repo.search_chunks_bm25(kb, "ARPU")), 3)
            self.assertEqual(repo.search_chunks_bm25(kb, "unknown"), [])

    def test_chinese_keyword_index_tracks_replacement_and_rollback(self) -> None:
        with self.storage.transaction() as repo:
            kb = repo.create_knowledge_base("广告")
            doc = repo.create_document(kb, "策略")
            repo.replace_chunks(doc, ["双列广告曝光优化"])
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.storage.transaction() as repo:
            repo.replace_chunks(doc, ["搜索策略"])
            self.assertEqual(repo.search_chunks_bm25(kb, "广告"), [])
            raise RuntimeError("rollback")
        result = retrieve_chunks(self.storage, knowledge_base_id=kb, query="广告", mode="bm25")
        self.assertEqual([item.content for item in result.items], ["双列广告曝光优化"])
        with self.storage.transaction() as repo:
            self.assertTrue(repo.complete_document_indexing(doc, 1, ["搜索策略 eCPM"]))
            self.assertFalse(repo.complete_document_indexing(doc, 2, ["过期广告"]))
            self.assertEqual(repo.search_chunks_bm25(kb, "广告"), [])
            self.assertEqual(repo.search_chunks_bm25(kb, "ecpm")[0]["document_id"], doc)
            repo.delete_document(doc)
            self.assertEqual(repo.search_chunks_bm25(kb, "搜索策略"), [])
