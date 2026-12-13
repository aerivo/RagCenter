import os
from collections.abc import Sequence
from math import isfinite
from typing import Self

import httpx

from .base import ProviderError, RerankProvider
from .volc_auth import VikingKnowledgeAuth


def _endpoint(url: str) -> httpx.URL:
    try:
        endpoint = httpx.URL(url.strip())
    except httpx.InvalidURL:
        raise ProviderError("RAGCENTER_RERANK_URL 无效") from None
    if endpoint.scheme not in ("http", "https") or not endpoint.host or endpoint.userinfo:
        raise ProviderError("RAGCENTER_RERANK_URL 需要完整的 HTTP(S) 地址，认证请使用独立密钥")
    return endpoint


def _timeout_from_env() -> float:
    try:
        return float(os.getenv("RAGCENTER_RERANK_TIMEOUT", "").strip() or "10")
    except ValueError:
        raise ProviderError("RAGCENTER_RERANK_TIMEOUT 必须为正数") from None


def _score(value: object) -> float:
    if type(value) not in (float, int):
        raise ProviderError("重排结果缺少有效的相关性得分")
    try:
        score = float(value)
    except OverflowError:
        raise ProviderError("重排结果得分超出有效范围") from None
    if not isfinite(score):
        raise ProviderError("重排结果得分必须为有限数")
    return score


class HttpRerankProvider(RerankProvider):
    """调用兼容 Cohere Rerank v2 的服务。只有显式配置的端点会接收查询和正文。"""

    def __init__(
        self,
        url: str,
        model: str,
        *,
        api_key: str = "",
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._url = _endpoint(url)
        if not model.strip():
            raise ProviderError("请设置 RAGCENTER_RERANK_MODEL")
        if not isfinite(timeout) or timeout <= 0:
            raise ProviderError("RAGCENTER_RERANK_TIMEOUT 必须为正数")

        self._model = model.strip()
        self._api_key = api_key.strip()
        self._auth: httpx.Auth | None = None
        self._timeout = timeout
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client()

    @classmethod
    def from_env(cls, *, optional: bool = False) -> Self | None:
        url = os.getenv("RAGCENTER_RERANK_URL", "").strip()
        if not url and optional:
            return None
        return cls(
            url=url,
            model=os.getenv("RAGCENTER_RERANK_MODEL", ""),
            api_key=os.getenv("RAGCENTER_RERANK_API_KEY", ""),
            timeout=_timeout_from_env(),
        )

    @property
    def model_name(self) -> str:
        return self._model

    def _payload(self, query: str, documents: Sequence[str]) -> dict[str, object]:
        return {
            "model": self._model,
            "query": query,
            "documents": list(documents),
            "top_n": len(documents),
        }

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        if isinstance(documents, (str, bytes)):
            raise TypeError("documents 必须是文本序列")
        if not documents:
            return []
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        payload = self._payload(query, documents)
        # 只向指定端点发送正文，不跟随重定向，也不转发上游错误正文或请求信息。
        try:
            response = self._client.post(
                self._url, json=payload, headers=headers, auth=self._auth,
                timeout=self._timeout, follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(f"重排服务返回 HTTP {exc.response.status_code}") from None
        except httpx.TimeoutException:
            raise ProviderError("重排服务请求超时") from None
        except (httpx.HTTPError, ValueError):
            raise ProviderError("重排服务请求失败或响应不是有效 JSON") from None
        return self._parse_scores(body, len(documents))

    @staticmethod
    def _parse_scores(body: object, count: int) -> list[float]:
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list) or len(results) != count:
            raise ProviderError("重排结果数量与候选分块数量不一致")

        # 服务按相关度排序。仅按 index 取回分数，正文和来源始终使用原始候选。
        scores: dict[int, float] = {}
        for result in results:
            if not isinstance(result, dict):
                raise ProviderError("重排结果格式无效")
            index = result.get("index")
            if type(index) is not int or not 0 <= index < count or index in scores:
                raise ProviderError("重排结果包含无效或重复索引")
            scores[index] = _score(result.get("relevance_score"))
        return [scores[index] for index in range(count)]

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class DoubaoRerankProvider(HttpRerankProvider):
    """火山引擎 VikingDB 知识库重排接口，按输入顺序返回得分。"""

    DEFAULT_MODEL = "doubao-seed-rerank"
    DEFAULT_REGION = "cn-beijing"
    PATH = "/api/knowledge/service/rerank"

    def __init__(
        self,
        url: str,
        model: str = DEFAULT_MODEL,
        *,
        access_key: str = "",
        secret_key: str = "",
        region: str = DEFAULT_REGION,
        api_key: str = "",
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        access_key, secret_key, api_key = access_key.strip(), secret_key.strip(), api_key.strip()
        if api_key and (access_key or secret_key):
            raise ProviderError("豆包重排请只配置 AK/SK 或 RAGCENTER_RERANK_API_KEY 其中一种")
        if not api_key and not (access_key and secret_key):
            raise ProviderError("豆包重排需要同时配置 VOLC_ACCESS_KEY 和 VOLC_SECRET_KEY")
        if access_key and ("?" in url or "#" in url):
            raise ProviderError("签名重排端点不能包含查询参数或片段")
        super().__init__(url, model, api_key=api_key, timeout=timeout, client=client)
        if access_key:
            self._auth = VikingKnowledgeAuth(access_key, secret_key, region.strip() or self.DEFAULT_REGION)

    @classmethod
    def from_env(cls, *, optional: bool = False) -> Self | None:
        url = os.getenv("RAGCENTER_RERANK_URL", "").strip()
        if not url and optional:
            return None
        return cls(
            url=url,
            model=os.getenv("RAGCENTER_RERANK_MODEL", "").strip() or cls.DEFAULT_MODEL,
            access_key=os.getenv("VOLC_ACCESS_KEY", ""),
            secret_key=os.getenv("VOLC_SECRET_KEY", ""),
            region=os.getenv("RAGCENTER_RERANK_REGION", cls.DEFAULT_REGION),
            api_key=os.getenv("RAGCENTER_RERANK_API_KEY", ""),
            timeout=_timeout_from_env(),
        )

    def _payload(self, query: str, documents: Sequence[str]) -> dict[str, object]:
        if len(documents) > 200:
            raise ProviderError("豆包重排单次最多支持 200 个候选分块")
        return {
            "rerank_model": self._model,
            "datas": [{"query": query, "content": document} for document in documents],
        }

    @staticmethod
    def _parse_scores(body: object, count: int) -> list[float]:
        if not isinstance(body, dict) or type(body.get("code")) is not int:
            raise ProviderError("豆包重排响应缺少有效的状态码")
        if body["code"] != 0:
            raise ProviderError(f"豆包重排服务返回错误码 {body['code']}")
        data = body.get("data")
        scores = data.get("scores") if isinstance(data, dict) else None
        if not isinstance(scores, list) or len(scores) != count:
            raise ProviderError("重排结果数量与候选分块数量不一致")
        return [_score(score) for score in scores]


def rerank_provider_from_env(*, optional: bool = False) -> HttpRerankProvider | None:
    """按端点识别 VikingDB，旧版 Cohere 兼容配置保持不变。"""
    provider = os.getenv("RAGCENTER_RERANK_PROVIDER", "").strip().lower() or "auto"
    if provider == "auto":
        url = os.getenv("RAGCENTER_RERANK_URL", "").strip()
        path = _endpoint(url).path.rstrip("/") if url else ""
        provider = "doubao" if path.endswith(DoubaoRerankProvider.PATH) else "cohere"
    if provider == "doubao":
        return DoubaoRerankProvider.from_env(optional=optional)
    if provider == "cohere":
        return HttpRerankProvider.from_env(optional=optional)
    raise ProviderError("RAGCENTER_RERANK_PROVIDER 必须为 auto、doubao 或 cohere")
