from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic, perf_counter

from lark_oapi.api.drive.v1 import AuthPermissionMemberRequest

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

DEFAULT_PERMISSION_CACHE_TTL = 60.0
DEFAULT_PERMISSION_MAX_WORKERS = 8


@dataclass(frozen=True)
class DocumentPermissionTarget:
    """待校验飞书读权限的文档目标。"""

    doc_token: str
    doc_type: str = "docx"


class FeishuPermissionChecker:
    """基于飞书 drive.v1.permission_member.auth 校验登录用户对文档的阅读权限。

    默认遵循 Fail-Closed 策略：无用户 Token、飞书返回错误或网络异常时一律判定为无权限。
    """

    def __init__(
        self,
        client: FeishuClient,
        *,
        cache_ttl_seconds: float = DEFAULT_PERMISSION_CACHE_TTL,
        max_workers: int = DEFAULT_PERMISSION_MAX_WORKERS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if cache_ttl_seconds < 0:
            raise ValueError("cache_ttl_seconds must be non-negative")
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self._client = client
        self._cache_ttl = cache_ttl_seconds
        self._max_workers = max_workers
        self._clock = clock
        self._lock = Lock()
        self._cache: dict[tuple[str, str, str], tuple[bool, float]] = {}

    @staticmethod
    def _token_fingerprint(user_access_token: str) -> str:
        return sha256(user_access_token.encode("utf-8")).hexdigest()

    def _get_cached(self, key: tuple[str, str, str]) -> bool | None:
        if self._cache_ttl <= 0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            allowed, expires_at = entry
            if now >= expires_at:
                self._cache.pop(key, None)
                return None
            return allowed

    def _set_cached(self, key: tuple[str, str, str], allowed: bool) -> None:
        if self._cache_ttl <= 0:
            return
        expires_at = self._clock() + self._cache_ttl
        with self._lock:
            self._cache[key] = (allowed, expires_at)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def can_read(
        self,
        doc_token: str,
        *,
        doc_type: str = "docx",
        user_access_token: str | None,
    ) -> bool:
        """校验指定登录用户是否对目标飞书文档具备阅读（view）权限。"""
        cleaned_doc_token = doc_token.strip()
        cleaned_doc_type = doc_type.strip()
        cleaned_user_token = (user_access_token or "").strip()
        if not cleaned_doc_token or not cleaned_doc_type or not cleaned_user_token:
            return False

        cache_key = (
            self._token_fingerprint(cleaned_user_token),
            cleaned_doc_type,
            cleaned_doc_token,
        )
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        request = (
            AuthPermissionMemberRequest.builder()
            .token(cleaned_doc_token)
            .type(cleaned_doc_type)
            .action("view")
            .build()
        )
        option = FeishuAuthContext.user(cleaned_user_token).to_request_option()
        started = perf_counter()

        try:
            response = self._client.sdk_client.drive.v1.permission_member.auth(request, option)
        except Exception as exc:
            logger.warning(
                "feishu_permission_check_failed",
                doc_token=cleaned_doc_token,
                doc_type=cleaned_doc_type,
                duration_ms=round((perf_counter() - started) * 1000, 2),
                error=str(exc),
            )
            return False

        if response is None or not response.success() or response.data is None:
            logger.warning(
                "feishu_permission_check_rejected",
                doc_token=cleaned_doc_token,
                doc_type=cleaned_doc_type,
                code=getattr(response, "code", None),
                reason=getattr(response, "msg", None),
                duration_ms=round((perf_counter() - started) * 1000, 2),
            )
            return False

        allowed = bool(response.data.auth_result)
        self._set_cached(cache_key, allowed)
        logger.info(
            "feishu_permission_checked",
            doc_token=cleaned_doc_token,
            doc_type=cleaned_doc_type,
            allowed=allowed,
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return allowed

    def filter_readable(
        self,
        targets: Sequence[DocumentPermissionTarget],
        *,
        user_access_token: str | None,
    ) -> set[tuple[str, str]]:
        """批量校验并返回当前用户有阅读权限的 (doc_type, doc_token) 集合（自动去重并并发查询）。"""
        cleaned_user_token = (user_access_token or "").strip()
        if not cleaned_user_token or not targets:
            return set()

        unique_pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for target in targets:
            doc_token = target.doc_token.strip()
            doc_type = target.doc_type.strip()
            if not doc_token or not doc_type:
                continue
            pair = (doc_type, doc_token)
            if pair not in seen:
                seen.add(pair)
                unique_pairs.append(pair)

        if not unique_pairs:
            return set()

        if len(unique_pairs) == 1 or self._max_workers == 1:
            return {
                pair
                for pair in unique_pairs
                if self.can_read(
                    pair[1],
                    doc_type=pair[0],
                    user_access_token=cleaned_user_token,
                )
            }

        readable: set[tuple[str, str]] = set()
        worker_count = min(self._max_workers, len(unique_pairs))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(
                    self.can_read,
                    pair[1],
                    doc_type=pair[0],
                    user_access_token=cleaned_user_token,
                ): pair
                for pair in unique_pairs
            }
            for future, pair in futures.items():
                try:
                    if future.result():
                        readable.add(pair)
                except Exception as exc:
                    logger.warning(
                        "feishu_permission_batch_item_failed",
                        doc_type=pair[0],
                        doc_token=pair[1],
                        error=str(exc),
                    )
        return readable
