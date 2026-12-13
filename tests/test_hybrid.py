import json
import unittest
from unittest.mock import MagicMock, Mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.router import api_v1_router
from app.authz import AccessSubject, RagAccessAuthorizer
from app.providers import DoubaoRerankProvider, ProviderError
from app.services import retrieve_chunks
from app.storage import Storage


def _hit(chunk_id: int, *, keyword: bool = False, token: str | None = None) -> dict:
    return {
        "id": chunk_id,
        "document_id": chunk_id if token else 10,
        "chunk_index": chunk_id,
        "content": f"策略 {chunk_id}",
        "filename": "广告实验",
        "access_mode": "feishu_acl" if token else "public",
        "external_doc_token": token,
        **({"score": 4.0} if keyword else {"distance": 0.1}),
    }


class HybridRetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = MagicMock(spec=Storage)
        self.repo = self.storage.transaction.return_value.__enter__.return_value
        self.repo.get_knowledge_base.return_value = {"id": 1, "access_mode": "public"}
        self.repo.search_chunks.return_value = []
        self.repo.search_chunks_bm25.return_value = []
        self.embedder = Mock()
        self.embedder.embed_query.return_value = [1.0, 0.0]
        self.reranker = Mock()
        self.app = FastAPI()
        self.app.include_router(api_v1_router)
        self.app.state.storage = self.storage
        self.app.state.embedding_provider = self.embedder
        self.app.state.rerank_provider = self.reranker
        self.client = TestClient(self.app)
        self.payload = {"knowledge_base_id": 1, "query": "曝光", "mode": "hybrid"}

    def _post(self, **options):
        return self.client.post("/api/v1/rag/retrieve", json={**self.payload, **options})

    def test_rrf_deduplicates_chunks_and_breaks_ties_by_id(self) -> None:
        self.repo.search_chunks.return_value = [_hit(i) for i in (7, 7, 2, 1)]
        self.repo.search_chunks_bm25.return_value = [_hit(i, keyword=True) for i in (2, 7, 3)]
        response = self._post()
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["mode"], "hybrid")
        self.assertFalse(data["rerank"])
        self.assertEqual(
            [(x["chunk_id"], x["dense_rank"], x["bm25_rank"]) for x in data["items"]],
            [(2, 2, 1), (7, 1, 2), (1, 3, None), (3, None, 3)],
        )
        for item in data["items"]:
            self.assertIsNone(item["distance"])
            expected = 1 / 61 + 1 / 62 if item["chunk_id"] in (2, 7) else 1 / 63
            self.assertAlmostEqual(item["score"], expected, places=6)
        for search in (self.repo.search_chunks, self.repo.search_chunks_bm25):
            self.assertTrue(search.call_args.kwargs["only_public"])
            self.assertGreater(search.call_args.kwargs["limit"], data["top_k"])
        self.reranker.rerank.assert_not_called()

    def test_rrf_keeps_single_branch_hits_and_includes_threshold_boundary(self) -> None:
        for dense, keyword in ((True, False), (False, True), (True, True)):
            with self.subTest(dense=dense, keyword=keyword):
                self.repo.search_chunks.return_value = [_hit(1)] if dense else []
                self.repo.search_chunks_bm25.return_value = [_hit(1, keyword=True)] if keyword else []
                expected = (dense + keyword) / 61
                response = self._post(score_threshold=expected)
                self.assertEqual(response.status_code, 200, response.text)
                item, = response.json()["data"]["items"]
                self.assertAlmostEqual(item["score"], expected, places=6)

    def test_filter_before_rerank_and_allow_promotion_beyond_top_k(self) -> None:
        tokens = {1: "denied", 2: "allowed", 4: "low"}
        self.repo.search_chunks.return_value = [_hit(i, token=tokens.get(i)) for i in (1, 2, 3)]
        self.repo.search_chunks_bm25.return_value = [
            _hit(i, keyword=True, token=tokens.get(i)) for i in (1, 2, 3, 4)
        ]
        checker = Mock()
        checker.filter_readable.return_value = {("docx", "allowed")}

        def rerank(query, documents):
            self.assertEqual(query, "曝光")
            self.assertEqual(list(documents), ["策略 2", "策略 3"])
            return [0.1, 0.9]

        self.reranker.rerank.side_effect = rerank
        result = retrieve_chunks(
            self.storage, self.embedder, **self.payload, top_k=1, score_threshold=0.02,
            subject=AccessSubject(feishu_user_access_token="user-token"),
            authorizer=RagAccessAuthorizer(feishu_permission_checker=checker),
            rerank=True, rerank_provider=self.reranker,
        )
        self.assertEqual([t.doc_token for t in checker.filter_readable.call_args.args[0]], ["denied", "allowed"])
        self.reranker.rerank.assert_called_once()
        self.assertEqual((result.filtered_out_by_score, result.filtered_out_by_acl), (1, 1))
        item, = result.items
        self.assertEqual((item.chunk_id, item.rerank_score), (3, 0.9))
        self.assertAlmostEqual(item.score, 2 / 63, places=6)

    def test_empty_after_acl_skips_reranking(self) -> None:
        self.repo.search_chunks.return_value = [_hit(1, token="denied")]
        checker = Mock()
        checker.filter_readable.return_value = set()
        self.app.state.authorizer = RagAccessAuthorizer(feishu_permission_checker=checker)
        response = self._post(rerank=True, user_access_token="user-token")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["items"], [])
        self.reranker.rerank.assert_not_called()

    def test_doubao_only_receives_readable_content_and_promotes_second_hit(self) -> None:
        self.repo.search_chunks.return_value = [_hit(1, token="denied"), _hit(2), _hit(3)]
        checker = Mock()
        checker.filter_readable.return_value = set()
        self.app.state.authorizer = RagAccessAuthorizer(feishu_permission_checker=checker)

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(json.loads(request.content), {
                "rerank_model": "doubao-seed-rerank",
                "datas": [{"query": "曝光", "content": f"策略 {i}"} for i in (2, 3)],
            })
            self.assertNotIn("user-token", str(request.headers))
            return httpx.Response(200, json={"code": 0, "data": {"scores": [0.3, 0.95]}})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            self.app.state.rerank_provider = DoubaoRerankProvider(
                "https://rank.example.test/api/knowledge/service/rerank",
                access_key="test-ak", secret_key="test-sk", client=client,
            )
            response = self._post(rerank=True, top_k=1, user_access_token="user-token")
        self.assertEqual(response.status_code, 200, response.text)
        item, = response.json()["data"]["items"]
        self.assertEqual((item["chunk_id"], item["rerank_score"]), (3, 0.95))
        self.assertAlmostEqual(item["score"], 1 / 63, places=6)

    def test_default_dense_and_single_branch_reranking(self) -> None:
        self.payload.pop("mode")
        self.repo.search_chunks.return_value = [_hit(3), _hit(1)]
        default = self._post().json()["data"]
        self.assertEqual((default["mode"], default["rerank"]), ("dense", False))
        self.assertEqual(default["items"][0]["score"], 0.9)
        self.reranker.rerank.assert_not_called()
        self.reranker.rerank.return_value = [0.1, 0.8]
        data = self._post(top_k=1, rerank=True).json()["data"]
        self.assertTrue(data["rerank"])
        self.assertGreater(self.repo.search_chunks.call_args.kwargs["limit"], 1)
        item, = data["items"]
        self.assertEqual((item["chunk_id"], item["score"], item["rerank_score"]), (1, 0.9, 0.8))
        self.app.state.embedding_provider = None
        self.repo.search_chunks_bm25.return_value = [_hit(i, keyword=True) for i in (3, 1)]
        self.reranker.rerank.return_value = [0.5, 0.5]
        items = self._post(mode="bm25", rerank=True).json()["data"]["items"]
        self.assertEqual([item["chunk_id"] for item in items], [3, 1])

    def test_private_kb_denied_before_any_retrieval_or_model_call(self) -> None:
        self.repo.get_knowledge_base.return_value = {"id": 1, "access_mode": "private"}
        self.assertEqual(self._post(rerank=True).status_code, 403)
        self.embedder.embed_query.assert_not_called()
        self.repo.search_chunks.assert_not_called()
        self.repo.search_chunks_bm25.assert_not_called()
        self.reranker.rerank.assert_not_called()

    def test_recheck_snapshot_if_kb_becomes_private_during_embedding(self) -> None:
        self.repo.get_knowledge_base.side_effect = [
            {"id": 1, "access_mode": "public"}, {"id": 1, "access_mode": "private"},
        ]
        self.assertEqual(self._post(rerank=True).status_code, 403)
        self.embedder.embed_query.assert_called_once()
        self.storage.transaction.assert_called_with(repeatable_read=True)
        self.repo.search_chunks.assert_not_called()
        self.repo.search_chunks_bm25.assert_not_called()
        self.reranker.rerank.assert_not_called()

    def test_oversize_keyword_query_does_not_call_embedder(self) -> None:
        response = self._post(query=" ".join(str(i) for i in range(257)))
        self.assertEqual(response.status_code, 400)
        self.embedder.embed_query.assert_not_called()

    def test_invalid_rrf_thresholds_and_model_errors(self) -> None:
        for threshold in (-1, 2 / 61 + 0.000001):
            response = self._post(score_threshold=threshold, user_access_token="dummy-secret")
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("dummy-secret", response.text)
        self.repo.search_chunks.return_value = [_hit(1), _hit(2)]
        self.reranker.rerank.side_effect = [ProviderError("rerank failed"), [0.5], [float("nan"), 0.2]]
        for failure in ("provider", "count", "nonfinite"):
            with self.subTest(failure=failure):
                self.assertEqual(self._post(rerank=True).status_code, 502)
        self.app.state.rerank_provider = None
        self.assertEqual(self._post(rerank=True).status_code, 503)
        self.app.state.embedding_provider = None
        self.assertEqual(self._post().status_code, 503)
