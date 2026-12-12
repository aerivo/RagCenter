import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic, perf_counter
from urllib.parse import urlencode

from lark_oapi.api.authen.v1 import (
    CreateOidcAccessTokenRequest,
    CreateOidcAccessTokenRequestBody,
    CreateOidcRefreshAccessTokenRequest,
    CreateOidcRefreshAccessTokenRequestBody,
)

if __package__:
    from .client import FeishuClient
    from .errors import FeishuApiError, raise_for_feishu_response
    from .identity import FeishuIdentityResolver, FeishuUserIdentity
else:
    from client import FeishuClient
    from errors import FeishuApiError, raise_for_feishu_response
    from identity import FeishuIdentityResolver, FeishuUserIdentity

if __package__ and "." in __package__:
    from ..log.log import logger
else:
    from log.log import logger

DEFAULT_OAUTH_REDIRECT_URI = "http://127.0.0.1:5173/auth/feishu/callback"
DEFAULT_OAUTH_STATE_TTL = 600.0
MAX_PENDING_STATES = 1024


class FeishuOAuthStateError(ValueError):
    """飞书 OAuth state 缺失、无效或已过期时抛出的异常。"""


@dataclass(frozen=True)
class FeishuOAuthAuthorizeResult:
    authorize_url: str
    state: str
    redirect_uri: str


@dataclass(frozen=True)
class FeishuOAuthSession:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    token_type: str = "Bearer"
    expires_in: int = 7200
    refresh_expires_in: int | None = None
    scope: str | None = None
    user: FeishuUserIdentity | None = None


class FeishuOAuthService:
    """飞书 OIDC 网页应用登录服务：生成授权跳转链接、校验 state、code 换 Token 与自动续期。"""

    def __init__(
        self,
        client: FeishuClient,
        identity_resolver: FeishuIdentityResolver | None = None,
        *,
        default_redirect_uri: str | None = None,
        scope: str | None = None,
        state_ttl_seconds: float = DEFAULT_OAUTH_STATE_TTL,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if state_ttl_seconds <= 0:
            raise ValueError("state_ttl_seconds must be positive")
        self._client = client
        self._identity_resolver = identity_resolver or FeishuIdentityResolver(client)
        self._default_redirect_uri = (
            (default_redirect_uri or os.environ.get("FEISHU_OAUTH_REDIRECT_URI") or "").strip()
            or None
        )
        self._scope = (scope if scope is not None else os.environ.get("FEISHU_OAUTH_SCOPE") or "").strip() or None
        self._state_ttl = state_ttl_seconds
        self._clock = clock
        self._lock = Lock()
        self._pending_states: dict[str, float] = {}

    def _prune_expired_states(self, now: float) -> None:
        expired = [k for k, exp in self._pending_states.items() if now >= exp]
        for key in expired:
            self._pending_states.pop(key, None)

    def _issue_state(self) -> str:
        now = self._clock()
        state = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_expired_states(now)
            if len(self._pending_states) >= MAX_PENDING_STATES:
                # 淘汰最早过期的一条，防止极端场景下内存无限增长
                oldest = min(self._pending_states, key=lambda k: self._pending_states[k])
                self._pending_states.pop(oldest, None)
            self._pending_states[state] = now + self._state_ttl
        return state

    def _consume_state(self, state: str | None) -> None:
        cleaned = (state or "").strip()
        if not cleaned:
            raise FeishuOAuthStateError("缺少 OAuth state 参数，请重新发起飞书登录")
        now = self._clock()
        with self._lock:
            self._prune_expired_states(now)
            expires_at = self._pending_states.pop(cleaned, None)
        if expires_at is None or now >= expires_at:
            raise FeishuOAuthStateError("飞书登录 state 无效或已过期，请重新登录")

    def build_authorize_url(self, *, redirect_uri: str | None = None) -> FeishuOAuthAuthorizeResult:
        """构造飞书 OAuth 授权跳转链接。

        若环境变量配置了 FEISHU_OAUTH_REDIRECT_URI，则优先使用服务端固定配置；
        否则使用请求传入的 redirect_uri，缺省为本地前端回调地址。
        """
        resolved_redirect = (
            self._default_redirect_uri
            or (redirect_uri or "").strip()
            or DEFAULT_OAUTH_REDIRECT_URI
        )
        state = self._issue_state()
        params: dict[str, str] = {
            "app_id": self._client.app_id,
            "redirect_uri": resolved_redirect,
            "state": state,
        }
        if self._scope:
            params["scope"] = self._scope

        authorize_url = f"{self._client.domain}/open-apis/authen/v1/authorize?{urlencode(params)}"
        logger.info("feishu_oauth_authorize_url_created", redirect_uri=resolved_redirect)
        return FeishuOAuthAuthorizeResult(
            authorize_url=authorize_url,
            state=state,
            redirect_uri=resolved_redirect,
        )

    def exchange_code(
        self,
        *,
        code: str,
        state: str | None,
    ) -> FeishuOAuthSession:
        """校验 state 并使用飞书 OIDC 授权码换取 user_access_token 及当前用户信息。"""
        cleaned_code = code.strip()
        if not cleaned_code:
            raise ValueError("飞书授权码 code 不能为空")

        self._consume_state(state)

        body = (
            CreateOidcAccessTokenRequestBody.builder()
            .grant_type("authorization_code")
            .code(cleaned_code)
            .build()
        )
        request = CreateOidcAccessTokenRequest.builder().request_body(body).build()
        started = perf_counter()

        try:
            response = self._client.sdk_client.authen.v1.oidc_access_token.create(request)
        except Exception as exc:
            logger.error("feishu_oauth_exchange_failed", error=str(exc))
            raise FeishuApiError(f"飞书授权码换取 Token 失败: {exc}") from exc

        raise_for_feishu_response(response, operation="authen.v1.oidc_access_token.create")
        session = self._parse_token_response(response)
        logger.info(
            "feishu_oauth_login_succeeded",
            open_id=session.user.open_id if session.user else None,
            expires_in=session.expires_in,
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return session

    def refresh_access_token(self, *, refresh_token: str) -> FeishuOAuthSession:
        """使用 refresh_token 刷新飞书 user_access_token。"""
        cleaned_refresh = refresh_token.strip()
        if not cleaned_refresh:
            raise ValueError("refresh_token 不能为空")

        body = (
            CreateOidcRefreshAccessTokenRequestBody.builder()
            .grant_type("refresh_token")
            .refresh_token(cleaned_refresh)
            .build()
        )
        request = CreateOidcRefreshAccessTokenRequest.builder().request_body(body).build()
        started = perf_counter()

        try:
            response = self._client.sdk_client.authen.v1.oidc_refresh_access_token.create(request)
        except Exception as exc:
            logger.error("feishu_oauth_refresh_failed", error=str(exc))
            raise FeishuApiError(f"刷新飞书 user_access_token 失败: {exc}") from exc

        raise_for_feishu_response(response, operation="authen.v1.oidc_refresh_access_token.create")
        session = self._parse_token_response(response)
        logger.info(
            "feishu_oauth_refresh_succeeded",
            open_id=session.user.open_id if session.user else None,
            expires_in=session.expires_in,
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return session

    def _parse_token_response(self, response: object) -> FeishuOAuthSession:
        data = getattr(response, "data", None)
        access_token = (getattr(data, "access_token", None) or "").strip()
        if not access_token:
            raise FeishuApiError("飞书 OIDC 响应缺少有效的 access_token")

        refresh_token = (getattr(data, "refresh_token", None) or "").strip() or None
        token_type = (getattr(data, "token_type", None) or "Bearer").strip() or "Bearer"
        raw_expires = getattr(data, "expires_in", None)
        expires_in = int(raw_expires) if isinstance(raw_expires, int) and raw_expires > 0 else 7200
        raw_refresh_exp = getattr(data, "refresh_expires_in", None)
        refresh_expires_in = (
            int(raw_refresh_exp) if isinstance(raw_refresh_exp, int) and raw_refresh_exp > 0 else None
        )
        scope = (getattr(data, "scope", None) or "").strip() or None

        user = self._identity_resolver.resolve(access_token)
        return FeishuOAuthSession(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type=token_type,
            expires_in=expires_in,
            refresh_expires_in=refresh_expires_in,
            scope=scope,
            user=user,
        )
