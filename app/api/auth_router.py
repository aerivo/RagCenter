from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

if __package__ and "." in __package__:
    from ..feishu import (
        FeishuApiError,
        FeishuIdentityResolver,
        FeishuOAuthService,
        FeishuOAuthSession,
        FeishuOAuthStateError,
        FeishuPermissionError,
        FeishuUserIdentity,
    )
    from ..log.log import logger
else:
    from feishu import (
        FeishuApiError,
        FeishuIdentityResolver,
        FeishuOAuthService,
        FeishuOAuthSession,
        FeishuOAuthStateError,
        FeishuPermissionError,
        FeishuUserIdentity,
    )
    from log.log import logger

auth_router = APIRouter(prefix="/auth/feishu", tags=["认证"])


class FeishuOAuthStatusData(BaseModel):
    enabled: bool


class FeishuOAuthStatusResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: FeishuOAuthStatusData


class FeishuLoginUrlData(BaseModel):
    authorize_url: str
    state: str
    redirect_uri: str


class FeishuLoginUrlResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "获取飞书登录链接成功"
    data: FeishuLoginUrlData


class FeishuCallbackRequest(BaseModel):
    code: str = Field(..., description="飞书 OAuth 回调返回的授权码 code")
    state: str = Field(..., description="登录链接签发的防 CSRF state")

    @field_validator("code", "state")
    @classmethod
    def validate_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("参数不能为空")
        return cleaned


class FeishuRefreshRequest(BaseModel):
    refresh_token: str = Field(..., description="飞书 OAuth refresh_token")

    @field_validator("refresh_token")
    @classmethod
    def validate_refresh_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("refresh_token 不能为空")
        return cleaned


class FeishuUserData(BaseModel):
    open_id: str
    union_id: str | None = None
    user_id: str | None = None
    name: str | None = None
    avatar_url: str | None = None


class FeishuSessionData(BaseModel):
    access_token: str
    refresh_token: str | None
    token_type: str
    expires_in: int
    refresh_expires_in: int | None
    scope: str | None
    user: FeishuUserData | None


class FeishuSessionResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "飞书登录成功"
    data: FeishuSessionData


class FeishuMeResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: FeishuUserData


def get_feishu_oauth_service(request: Request) -> FeishuOAuthService:
    service = getattr(request.app.state, "feishu_oauth_service", None)
    if service is None:
        logger.error("feishu_oauth_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="飞书 OAuth 登录尚未初始化，请先在 .env 中配置 FEISHU_APP_ID 和 FEISHU_APP_SECRET",
        )
    return service


def get_feishu_identity_resolver(request: Request) -> FeishuIdentityResolver:
    resolver = getattr(request.app.state, "feishu_identity_resolver", None)
    if resolver is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="飞书身份解析器尚未初始化，请先在 .env 中配置 FEISHU_APP_ID 和 FEISHU_APP_SECRET",
        )
    return resolver


def _to_user_data(user: FeishuUserIdentity | None) -> FeishuUserData | None:
    if user is None:
        return None
    return FeishuUserData(
        open_id=user.open_id,
        union_id=user.union_id,
        user_id=user.user_id,
        name=user.name,
        avatar_url=user.avatar_url,
    )


def _to_session_data(session: FeishuOAuthSession) -> FeishuSessionData:
    return FeishuSessionData(
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        token_type=session.token_type,
        expires_in=session.expires_in,
        refresh_expires_in=session.refresh_expires_in,
        scope=session.scope,
        user=_to_user_data(session.user),
    )


@auth_router.get(
    "/status",
    status_code=status.HTTP_200_OK,
    summary="查询服务端是否已启用飞书 OAuth 自动登录",
)
def get_feishu_oauth_status(request: Request) -> FeishuOAuthStatusResponse:
    enabled = getattr(request.app.state, "feishu_oauth_service", None) is not None
    return FeishuOAuthStatusResponse(data=FeishuOAuthStatusData(enabled=enabled))


@auth_router.get(
    "/login-url",
    status_code=status.HTTP_200_OK,
    summary="生成飞书 OAuth 授权跳转链接（含防 CSRF state）",
)
def get_feishu_login_url(
    redirect_uri: str | None = Query(
        default=None,
        description="前端回调地址（当服务端未强制配置 FEISHU_OAUTH_REDIRECT_URI 时生效）",
    ),
    oauth_service: FeishuOAuthService = Depends(get_feishu_oauth_service),
) -> FeishuLoginUrlResponse:
    result = oauth_service.build_authorize_url(redirect_uri=redirect_uri)
    return FeishuLoginUrlResponse(
        data=FeishuLoginUrlData(
            authorize_url=result.authorize_url,
            state=result.state,
            redirect_uri=result.redirect_uri,
        )
    )


@auth_router.post(
    "/callback",
    status_code=status.HTTP_200_OK,
    summary="使用飞书回调 code 与 state 换取 user_access_token 与用户信息",
)
def feishu_oauth_callback(
    payload: FeishuCallbackRequest,
    oauth_service: FeishuOAuthService = Depends(get_feishu_oauth_service),
) -> FeishuSessionResponse:
    try:
        session = oauth_service.exchange_code(code=payload.code, state=payload.state)
    except (FeishuOAuthStateError, ValueError) as exc:
        logger.warning("feishu_oauth_callback_rejected", reason=str(exc))
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FeishuPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except FeishuApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return FeishuSessionResponse(data=_to_session_data(session))


@auth_router.post(
    "/refresh",
    status_code=status.HTTP_200_OK,
    summary="使用 refresh_token 刷新飞书 user_access_token",
)
def feishu_oauth_refresh(
    payload: FeishuRefreshRequest,
    oauth_service: FeishuOAuthService = Depends(get_feishu_oauth_service),
) -> FeishuSessionResponse:
    try:
        session = oauth_service.refresh_access_token(refresh_token=payload.refresh_token)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FeishuPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except FeishuApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return FeishuSessionResponse(msg="飞书 Token 刷新成功", data=_to_session_data(session))


@auth_router.get(
    "/me",
    status_code=status.HTTP_200_OK,
    summary="根据 X-Feishu-User-Access-Token 获取当前飞书登录用户信息",
)
def feishu_oauth_me(
    x_feishu_user_access_token: str | None = Header(default=None),
    resolver: FeishuIdentityResolver = Depends(get_feishu_identity_resolver),
) -> FeishuMeResponse:
    token = (x_feishu_user_access_token or "").strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少 X-Feishu-User-Access-Token 请求头",
        )
    identity = resolver.resolve(token)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="飞书 user_access_token 无效或已过期",
        )
    user_data = _to_user_data(identity)
    assert user_data is not None
    return FeishuMeResponse(data=user_data)
