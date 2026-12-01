import os
from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite
from time import perf_counter
from typing import Literal, NoReturn, overload

import httpx

if __package__:
    from .base import EmbeddingProvider, ProviderError
else:
    from base import EmbeddingProvider, ProviderError

if __package__ and "." in __package__:
    from ..log.log import logger
else:
    from log.log import logger

DEFAULT_DOUBAO_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_DOUBAO_TIMEOUT = 30.0
DEFAULT_DOUBAO_BATCH_SIZE = 64
MAX_DOUBAO_BATCH_SIZE = 256
ApiMode = Literal["auto", "text", "multimodal"]
_VALID_API_MODES = ("auto", "text", "multimodal")


@dataclass(frozen=True)
class DoubaoEmbeddingConfig:
    api_key: str
    model: str
    base_url: str = DEFAULT_DOUBAO_BASE_URL
    dimensions: int | None = None
    timeout: float = DEFAULT_DOUBAO_TIMEOUT
    batch_size: int = DEFAULT_DOUBAO_BATCH_SIZE
    api_mode: ApiMode = "auto"

    def __post_init__(self) -> None:
        api_key = self.api_key.strip()
        model = self.model.strip()
        base_url = self.base_url.strip().rstrip("/")
        api_mode = self.api_mode.strip().lower()
        if not api_key:
            raise ValueError("Set DOUBAO_EMBEDDING_API_KEY to your Volcengine Ark API key")
        if not model:
            raise ValueError("Set DOUBAO_EMBEDDING_MODEL to the Doubao embedding model or endpoint ID")
        if not base_url:
            raise ValueError("DOUBAO_EMBEDDING_BASE_URL must not be empty")
        if self.dimensions is not None and not 1 <= self.dimensions <= 16000:
            raise ValueError("dimensions must be between 1 and 16000")
        if not isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("DOUBAO_EMBEDDING_TIMEOUT must be a positive number")
        if not 1 <= self.batch_size <= MAX_DOUBAO_BATCH_SIZE:
            raise ValueError(f"DOUBAO_EMBEDDING_BATCH_SIZE must be between 1 and {MAX_DOUBAO_BATCH_SIZE}")
        if api_mode not in _VALID_API_MODES:
            raise ValueError(f"DOUBAO_EMBEDDING_API_MODE must be one of {_VALID_API_MODES}")
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "api_mode", api_mode)


class DoubaoEmbeddingProvider(EmbeddingProvider):
    """火山方舟（豆包）Embedding 模型接入实现，兼容纯文本与多模态接口。"""

    def __init__(
        self,
        config: DoubaoEmbeddingConfig,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._resolved_mode: Literal["text", "multimodal"] = self._initial_mode(config)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=config.base_url,
            timeout=config.timeout,
        )

    @staticmethod
    def _initial_mode(config: DoubaoEmbeddingConfig) -> Literal["text", "multimodal"]:
        if config.api_mode != "auto":
            return config.api_mode
        lowered = config.model.lower()
        if "vision" in lowered or "multimodal" in lowered:
            return "multimodal"
        return "text"

    @overload
    @classmethod
    def from_env(
        cls,
        *,
        dimensions: int | None = None,
        optional: Literal[False] = False,
    ) -> "DoubaoEmbeddingProvider": ...

    @overload
    @classmethod
    def from_env(
        cls,
        *,
        dimensions: int | None = None,
        optional: Literal[True],
    ) -> "DoubaoEmbeddingProvider | None": ...

    @classmethod
    def from_env(
        cls,
        *,
        dimensions: int | None = None,
        optional: bool = False,
    ) -> "DoubaoEmbeddingProvider | None":
        api_key = (
            os.environ.get("DOUBAO_EMBEDDING_API_KEY")
            or os.environ.get("ARK_API_KEY")
            or ""
        ).strip()
        if not api_key and optional:
            return None

        model = (os.environ.get("DOUBAO_EMBEDDING_MODEL") or "").strip()
        base_url = (os.environ.get("DOUBAO_EMBEDDING_BASE_URL") or DEFAULT_DOUBAO_BASE_URL).strip()
        timeout = float(os.environ.get("DOUBAO_EMBEDDING_TIMEOUT") or DEFAULT_DOUBAO_TIMEOUT)
        batch_size = int(os.environ.get("DOUBAO_EMBEDDING_BATCH_SIZE") or DEFAULT_DOUBAO_BATCH_SIZE)
        api_mode = (os.environ.get("DOUBAO_EMBEDDING_API_MODE") or "auto").strip().lower()

        resolved_dim = dimensions
        if resolved_dim is None:
            raw_dim = (
                os.environ.get("DOUBAO_EMBEDDING_DIM")
                or os.environ.get("RAGCENTER_EMBEDDING_DIM")
                or ""
            ).strip()
            if raw_dim:
                resolved_dim = int(raw_dim)

        config = DoubaoEmbeddingConfig(
            api_key=api_key,
            model=model,
            base_url=base_url,
            dimensions=resolved_dim,
            timeout=timeout,
            batch_size=batch_size,
            api_mode=api_mode,  # type: ignore[arg-type]
        )
        return cls(config)

    @property
    def model_name(self) -> str:
        return self._config.model

    @property
    def dimensions(self) -> int | None:
        return self._config.dimensions

    @property
    def api_mode(self) -> Literal["text", "multimodal"]:
        return self._resolved_mode

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if isinstance(texts, (str, bytes)):
            raise TypeError("Pass a sequence of texts, not a single string")
        if not texts:
            return []

        items = list(texts)
        for index, text in enumerate(items):
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"第 {index} 条待向量化文本不能为空")

        if self._resolved_mode == "multimodal":
            return [self._request_multimodal([{"type": "text", "text": text}]) for text in items]

        vectors: list[list[float]] = []
        batch_size = self._config.batch_size
        for start in range(0, len(items), batch_size):
            batch = items[start : start + batch_size]
            try:
                vectors.extend(self._request_text_batch(batch))
            except _UnsupportedApiError:
                self._resolved_mode = "multimodal"
                logger.info(
                    "embedding_api_mode_fallback",
                    provider="doubao",
                    model=self._config.model,
                    from_mode="text",
                    to_mode="multimodal",
                )
                vectors.extend(
                    self._request_multimodal([{"type": "text", "text": text}])
                    for text in items[start:]
                )
                break
        return vectors

    def embed_multimodal(self, inputs: Sequence[dict[str, object]]) -> list[float]:
        """对单条多模态输入（如文本与图片片段列表）生成联合向量。"""
        if not inputs:
            raise ValueError("多模态输入列表不能为空")
        return self._request_multimodal(list(inputs))

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
        }

    def _request_text_batch(self, batch: list[str]) -> list[list[float]]:
        url = f"{self._config.base_url}/embeddings"
        payload = {
            "model": self._config.model,
            "input": batch,
            "encoding_format": "float",
        }
        started = perf_counter()

        try:
            response = self._client.post(url, headers=self._headers(), json=payload)
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()
            if (
                self._config.api_mode == "auto"
                and exc.response.status_code == 400
                and "does not support this api" in detail.lower()
            ):
                raise _UnsupportedApiError from exc
            duration_ms = round((perf_counter() - started) * 1000, 2)
            logger.error(
                "embedding_request_failed",
                provider="doubao",
                api_mode="text",
                model=self._config.model,
                status_code=exc.response.status_code,
                duration_ms=duration_ms,
                error=detail,
            )
            raise ProviderError(
                f"豆包 Embedding 接口返回错误 ({exc.response.status_code}): {detail}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            duration_ms = round((perf_counter() - started) * 1000, 2)
            logger.error(
                "embedding_request_failed",
                provider="doubao",
                api_mode="text",
                model=self._config.model,
                duration_ms=duration_ms,
                error=str(exc),
            )
            raise ProviderError(f"豆包 Embedding 接口调用失败: {exc}") from exc

        vectors = self._parse_text_response(body, expected_count=len(batch))
        logger.info(
            "embedding_request_completed",
            provider="doubao",
            api_mode="text",
            model=self._config.model,
            input_count=len(batch),
            dimensions=len(vectors[0]),
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return vectors

    def _request_multimodal(self, inputs: list[dict[str, object]]) -> list[float]:
        url = f"{self._config.base_url}/embeddings/multimodal"
        payload: dict[str, object] = {
            "model": self._config.model,
            "input": inputs,
            "encoding_format": "float",
        }
        if self._config.dimensions is not None:
            payload["dimensions"] = self._config.dimensions
        started = perf_counter()

        try:
            response = self._client.post(url, headers=self._headers(), json=payload)
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()
            duration_ms = round((perf_counter() - started) * 1000, 2)
            logger.error(
                "embedding_request_failed",
                provider="doubao",
                api_mode="multimodal",
                model=self._config.model,
                status_code=exc.response.status_code,
                duration_ms=duration_ms,
                error=detail,
            )
            raise ProviderError(
                f"豆包多模态 Embedding 接口返回错误 ({exc.response.status_code}): {detail}"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            duration_ms = round((perf_counter() - started) * 1000, 2)
            logger.error(
                "embedding_request_failed",
                provider="doubao",
                api_mode="multimodal",
                model=self._config.model,
                duration_ms=duration_ms,
                error=str(exc),
            )
            raise ProviderError(f"豆包多模态 Embedding 接口调用失败: {exc}") from exc

        vector = self._parse_multimodal_response(body)
        logger.info(
            "embedding_request_completed",
            provider="doubao",
            api_mode="multimodal",
            model=self._config.model,
            input_parts=len(inputs),
            dimensions=len(vector),
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return vector

    def _raise_invalid_response(
        self,
        message: str,
        *,
        cause: Exception | None = None,
    ) -> NoReturn:
        logger.error(
            "embedding_response_invalid",
            provider="doubao",
            api_mode=self._resolved_mode,
            model=self._config.model,
            reason=message,
        )
        if cause is not None:
            raise ProviderError(message) from cause
        raise ProviderError(message)

    def _parse_text_response(self, body: object, *, expected_count: int) -> list[list[float]]:
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            self._raise_invalid_response("豆包 Embedding 响应格式异常：缺少 data 列表")

        data = body["data"]
        if len(data) != expected_count:
            self._raise_invalid_response(
                f"豆包 Embedding 返回数量不匹配：期望 {expected_count} 条，实际 {len(data)} 条"
            )

        try:
            ordered = sorted(data, key=lambda item: item["index"])
        except (KeyError, TypeError) as exc:
            self._raise_invalid_response(
                "豆包 Embedding 响应格式异常：缺少有效的 index 字段", cause=exc
            )

        if [item["index"] for item in ordered] != list(range(expected_count)):
            self._raise_invalid_response("豆包 Embedding 响应索引不连续或无效")

        return [self._validate_vector(item.get("embedding")) for item in ordered]

    def _parse_multimodal_response(self, body: object) -> list[float]:
        if not isinstance(body, dict) or "data" not in body:
            self._raise_invalid_response("豆包多模态 Embedding 响应格式异常：缺少 data 字段")

        data = body["data"]
        if isinstance(data, dict):
            item = data
        elif isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
            item = data[0]
        else:
            self._raise_invalid_response("豆包多模态 Embedding 响应格式异常：data 结构无效")

        return self._validate_vector(item.get("embedding"))

    def _validate_vector(self, raw_embedding: object) -> list[float]:
        if not isinstance(raw_embedding, list) or not raw_embedding:
            self._raise_invalid_response("豆包 Embedding 响应格式异常：缺少有效的 embedding 向量")

        try:
            vector = [float(value) for value in raw_embedding]
        except (TypeError, ValueError) as exc:
            self._raise_invalid_response("豆包 Embedding 向量包含非数值元素", cause=exc)

        if not all(isfinite(value) for value in vector) or not any(vector):
            self._raise_invalid_response("豆包 Embedding 返回了无效的零向量或非有限值")

        if self._config.dimensions is not None and len(vector) != self._config.dimensions:
            self._raise_invalid_response(
                f"豆包 Embedding 返回了 {len(vector)} 维向量，"
                f"但配置的向量维度为 {self._config.dimensions}，"
                "请检查 RAGCENTER_EMBEDDING_DIM 与模型输出维度是否一致"
            )
        return vector

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class _UnsupportedApiError(Exception):
    """内部信号：auto 模式下检测到接入点不支持纯文本 /embeddings 接口。"""
