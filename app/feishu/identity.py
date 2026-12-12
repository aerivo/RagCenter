from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic, perf_counter

from lark_oapi.api.authen.v1 import GetUserInfoRequest

if __package__:
    from .auth import FeishuAuthContext
    from .client import FeishuClient
else:
    from auth import FeishuAuthContext
    from client import FeishuClient

if __package__ and "." in __package__:
    from ..log.log import logger
else:
    from log.log import logger

DEFAULT_IDENTITY_CACHE_TTL = 300.0


@dataclass(frozen=True)
class FeishuUserIdentity:
    """通过飞书 user_access_token 解析出的登录用户身份信息。"""

    open_id: str
    union_id: str | None = None
    user_id: str | None = None
    name: str | None = None
    avatar_url: str | None = None


class FeishuIdentityResolver:
    """基于飞书 authen.v1.user_info.get 将 user_access_token 解析为飞书 open_id。

    默认遵循 Fail-Closed 策略：Token 无效、飞书返回错误或网络异常时返回 None。
    """

    def __init__(
        self,
        client: FeishuClient,
        *,
        cache_ttl_seconds: float = DEFAULT_IDENTITY_CACHE_TTL,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if cache_ttl_seconds < 0:
            raise ValueError("cache_ttl_seconds must be non-negative")
        self._client = client
        self._cache_ttl = cache_ttl_seconds
        self._clock = clock
        self._lock = Lock()
        self._cache: dict[str, tuple[FeishuUserIdentity, float]] = {}

    @staticmethod
    def _token_fingerprint(user_access_token: str) -> str:
        return sha256(user_access_token.encode("utf-8")).hexdigest()

    def _get_cached(self, key: str) -> FeishuUserIdentity | None:
        if self._cache_ttl <= 0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            identity, expires_at = entry
            if now >= expires_at:
                self._cache.pop(key, None)
                return None
            return identity

    def _set_cached(self, key: str, identity: FeishuUserIdentity) -> None:
        if self._cache_ttl <= 0:
            return
        expires_at = self._clock() + self._cache_ttl
        with self._lock:
            self._cache[key] = (identity, expires_at)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def resolve(self, user_access_token: str | None) -> FeishuUserIdentity | None:
        """根据 user_access_token 解析飞书用户身份；失败或无有效 open_id 时返回 None。"""
        cleaned_token = (user_access_token or "").strip()
        if not cleaned_token:
            return None

        cache_key = self._token_fingerprint(cleaned_token)
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        request = GetUserInfoRequest.builder().build()
        option = FeishuAuthContext.user(cleaned_token).to_request_option()
        started = perf_counter()

        try:
            response = self._client.sdk_client.authen.v1.user_info.get(request, option)
        except Exception as exc:
            logger.warning(
                "feishu_identity_resolve_failed",
                duration_ms=round((perf_counter() - started) * 1000, 2),
                error=str(exc),
            )
            return None

        if response is None or not response.success() or response.data is None:
            logger.warning(
                "feishu_identity_resolve_rejected",
                code=getattr(response, "code", None),
                reason=getattr(response, "msg", None),
                duration_ms=round((perf_counter() - started) * 1000, 2),
            )
            return None

        open_id = (getattr(response.data, "open_id", None) or "").strip()
        if not open_id:
            logger.warning(
                "feishu_identity_missing_open_id",
                duration_ms=round((perf_counter() - started) * 1000, 2),
            )
            return None

        identity = FeishuUserIdentity(
            open_id=open_id,
            union_id=(getattr(response.data, "union_id", None) or "").strip() or None,
            user_id=(getattr(response.data, "user_id", None) or "").strip() or None,
            name=(getattr(response.data, "name", None) or "").strip() or None,
            avatar_url=(
                getattr(response.data, "avatar_url", None)
                or getattr(response.data, "avatar_middle", None)
                or getattr(response.data, "avatar_thumb", None)
                or ""
            ).strip()
            or None,
        )
        self._set_cached(cache_key, identity)
        logger.info(
            "feishu_identity_resolved",
            open_id=identity.open_id,
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return identity

    def resolve_open_id(self, user_access_token: str | None) -> str | None:
        identity = self.resolve(user_access_token)
        return identity.open_id if identity is not None else None
