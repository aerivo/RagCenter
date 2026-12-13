import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from app.providers import (
    DoubaoRerankProvider,
    HttpRerankProvider,
    ProviderError,
    RerankProvider,
    rerank_provider_from_env,
)


class HttpRerankProviderTests(unittest.TestCase):
    url = "https://rank.example.test/v2/rerank"

    def test_configuration_requires_explicit_endpoint_and_valid_settings(self) -> None:
        with patch.dict(os.environ, {"RAGCENTER_RERANK_MODEL": "rank"}, clear=True):
            self.assertIsNone(HttpRerankProvider.from_env(optional=True))
            with self.assertRaises(ProviderError):
                HttpRerankProvider.from_env()
        for url, model, timeout in [
            ("relative/path", "rank", "1"),
            ("https://user:pwd@rank.example.test/", "rank", "1"),
            (self.url, " ", "1"),
            (self.url, "rank", "bad"),
            (self.url, "rank", "NaN"),
            (self.url, "rank", "0"),
        ]:
            env = {
                "RAGCENTER_RERANK_URL": url,
                "RAGCENTER_RERANK_MODEL": model,
                "RAGCENTER_RERANK_TIMEOUT": timeout,
            }
            with self.subTest(url=url, model=model, timeout=timeout), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ProviderError):
                    HttpRerankProvider.from_env(optional=True)

    def test_configured_request_and_unsorted_results(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), self.url)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            self.assertEqual(request.extensions["timeout"]["read"], 2.5)
            self.assertEqual(json.loads(request.content), {
                "model": "rank", "query": "广告", "documents": ["甲", "乙"], "top_n": 2,
            })
            return httpx.Response(200, json={"results": [
                {"index": 1, "relevance_score": 2, "document": {"text": "忽略"}},
                {"index": 0, "relevance_score": -0.2},
            ]})

        env = {
            "RAGCENTER_RERANK_URL": self.url,
            "RAGCENTER_RERANK_MODEL": "rank",
            "RAGCENTER_RERANK_API_KEY": "test-key",
            "RAGCENTER_RERANK_TIMEOUT": "2.5",
        }
        client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        with patch.dict(os.environ, env, clear=True), patch("httpx.Client", return_value=client):
            provider = HttpRerankProvider.from_env()
        self.assertIsInstance(provider, RerankProvider)
        self.assertEqual(provider.model_name, "rank")
        self.assertEqual(provider.rerank("广告", ("甲", "乙")), [-0.2, 2.0])
        provider.close()
        self.assertTrue(client.is_closed)

    def test_optional_key_default_timeout_and_borrowed_client(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertNotIn("authorization", request.headers)
            self.assertEqual(request.extensions["timeout"]["read"], 10.0)
            self.assertEqual(json.loads(request.content)["documents"], ["甲"])
            return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            provider = HttpRerankProvider(self.url, "rank", client=client)
            self.assertEqual(provider.rerank("广告", []), [])
            self.assertEqual(provider.rerank("广告", ["甲"]), [0.5])
            provider.close()
            self.assertFalse(client.is_closed)

    def test_invalid_results_fail_closed(self) -> None:
        first = {"index": 0, "relevance_score": 1}
        invalid = [
            None, [], [first], [first, first], [first, None],
            *[[first, {"index": i, "relevance_score": 0}] for i in (-1, 2, True, "1")],
            *[[first, {"index": 1, "relevance_score": score}]
              for score in (None, False, "0.5", float("nan"), float("inf"), 10**400)],
        ]
        for results in invalid:
            with self.subTest(results=results):
                response = httpx.Response(200, content=json.dumps({"results": results}))
                with httpx.Client(transport=httpx.MockTransport(lambda _: response)) as client:
                    provider = HttpRerankProvider(self.url, "rank", client=client)
                    with self.assertRaises(ProviderError):
                        provider.rerank("广告", ["甲", "乙"])

    def test_http_failures_are_sanitized_and_redirects_not_followed(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), self.url)
            if status is None:
                raise httpx.ReadTimeout("secret", request=request)
            return httpx.Response(status, text="secret", headers={"Location": "https://other.example.test/"})

        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            provider = HttpRerankProvider(self.url, "rank", api_key="secret", client=client)
            for status in (None, 200, 307, 401, 500):
                with self.subTest(status=status), self.assertRaises(ProviderError) as error:
                    provider.rerank("secret", ["secret"])
                self.assertNotIn("secret", str(error.exception))
                self.assertNotIn(self.url, str(error.exception))


class DoubaoRerankProviderTests(unittest.TestCase):
    url = "https://api-knowledgebase.mlp.cn-beijing.volces.com/api/knowledge/service/rerank"

    def test_vikingdb_url_uses_signed_doubao_and_preserves_input_order(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual((request.method, str(request.url)), ("POST", self.url))
            self.assertEqual(request.extensions["timeout"]["read"], 2.5)
            self.assertEqual(json.loads(request.content), {
                "rerank_model": "doubao-seed-rerank",
                "datas": [{"query": "广告", "content": "甲"}, {"query": "广告", "content": "乙"}],
            })
            # 固定时间和测试密钥，期望值由火山引擎官方 SignerV4 生成。
            self.assertEqual(request.headers["X-Date"], "20260901T102030Z")
            self.assertEqual(request.headers["X-Content-Sha256"],
                             "65ef7ae20caf4999dad66b38cf79d441552652d916ff9d1ebf3164865de08373")
            self.assertEqual(request.headers["Authorization"], (
                "HMAC-SHA256 Credential=test-ak/20260901/cn-beijing/air/request, "
                "SignedHeaders=content-type;host;x-content-sha256;x-date, "
                "Signature=09d9321eda4f71bd6247f7fadc607284d0abaa4aca1c2fabd1146aa3a9413ff5"
            ))
            return httpx.Response(200, json={"code": 0, "data": {"scores": [0.1, 0.9]}})

        env = {
            "RAGCENTER_RERANK_URL": self.url, "RAGCENTER_RERANK_MODEL": "",
            "RAGCENTER_RERANK_TIMEOUT": "2.5", "VOLC_ACCESS_KEY": "test-ak", "VOLC_SECRET_KEY": "test-sk",
        }
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch.dict(os.environ, env, clear=True), patch("httpx.Client", return_value=client):
            provider = rerank_provider_from_env(optional=True)
        self.assertIsInstance(provider, DoubaoRerankProvider)
        with patch("app.providers.volc_auth.datetime") as clock:
            clock.now.return_value = datetime(2026, 9, 1, 10, 20, 30, tzinfo=timezone.utc)
            self.assertEqual(provider.rerank("广告", ["甲", "乙"]), [0.1, 0.9])
        provider.close()
        self.assertTrue(client.is_closed)

    def test_explicit_doubao_gateway_with_bearer_key(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers["Authorization"], "Bearer gateway-key")
            self.assertNotIn("X-Date", request.headers)
            self.assertEqual(json.loads(request.content)["rerank_model"], "gateway-model")
            return httpx.Response(200, json={"code": 0, "data": {"scores": [1]}})

        env = {
            "RAGCENTER_RERANK_PROVIDER": "doubao", "RAGCENTER_RERANK_URL": "https://proxy.example.test/rank",
            "RAGCENTER_RERANK_MODEL": "gateway-model", "RAGCENTER_RERANK_API_KEY": "gateway-key",
        }
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, env, clear=True), patch("httpx.Client", return_value=client):
                provider = rerank_provider_from_env()
            self.assertEqual(provider.rerank("广告", ["甲"]), [1.0])

    def test_optional_endpoint_legacy_selection_and_invalid_configuration(self) -> None:
        with patch.dict(os.environ, {"RAGCENTER_RERANK_PROVIDER": "doubao"}, clear=True):
            self.assertIsNone(rerank_provider_from_env(optional=True))
        legacy = {"RAGCENTER_RERANK_URL": "https://rank.example.test/v2/rerank", "RAGCENTER_RERANK_MODEL": "rank"}
        with patch.dict(os.environ, legacy, clear=True):
            provider = rerank_provider_from_env()
            self.addCleanup(provider.close)
            self.assertIs(type(provider), HttpRerankProvider)
        keys = {"VOLC_ACCESS_KEY": "test-ak", "VOLC_SECRET_KEY": "test-sk"}
        for settings in (
            {"ARK_API_KEY": "embedding-key"}, {"VOLC_ACCESS_KEY": "test-ak"}, {"VOLC_SECRET_KEY": "test-sk"},
            {**keys, "RAGCENTER_RERANK_API_KEY": "mixed"}, {**keys, "RAGCENTER_RERANK_TIMEOUT": "-1"},
            {**keys, "RAGCENTER_RERANK_URL": self.url + "?extra=1", "RAGCENTER_RERANK_MODEL": "rank"},
            {**keys, "RAGCENTER_RERANK_PROVIDER": "unknown"},
        ):
            env = {"RAGCENTER_RERANK_URL": self.url, **settings}
            with self.subTest(settings=settings), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ProviderError):
                    rerank_provider_from_env(optional=True)

    def test_rejects_invalid_status_scores_and_count_without_leaking_upstream_text(self) -> None:
        invalid = [
            None, {}, {"data": {"scores": [1]}}, {"code": False, "data": {"scores": [1]}},
            {"code": 1000001, "message": "secret", "data": {"scores": [1]}}, {"code": 0, "data": None},
            *[{"code": 0, "data": {"scores": scores}} for scores in (
                None, [], [1, 2], [True], ["0.5"], [float("inf")], [float("nan")], [10**400],
            )],
        ]
        for body in invalid:
            response = httpx.Response(200, content=json.dumps(body))
            with self.subTest(body=body), httpx.Client(transport=httpx.MockTransport(lambda _: response)) as client:
                provider = DoubaoRerankProvider(self.url, api_key="secret", client=client)
                with self.assertRaises(ProviderError) as error:
                    provider.rerank("secret", ["甲"])
                self.assertNotIn("secret", str(error.exception))

    def test_empty_and_oversized_batches_do_not_send_documents(self) -> None:
        with httpx.Client(transport=httpx.MockTransport(lambda _: self.fail("unexpected request"))) as client:
            provider = DoubaoRerankProvider(self.url, api_key="key", client=client)
            self.assertEqual(provider.rerank("广告", []), [])
            with self.assertRaises(ProviderError):
                provider.rerank("广告", ["甲"] * 201)
            provider.close()
            self.assertFalse(client.is_closed)
