from typing import Any, Literal, overload

import lark_oapi as lark

if __package__:
    from .auth import FeishuAuthContext
    from .config import FeishuAppConfig
else:
    from auth import FeishuAuthContext
    from config import FeishuAppConfig


class FeishuClient:
    """飞书开放平台 SDK 客户端封装，统一支持应用身份与用户身份调用。"""

    def __init__(
        self,
        config: FeishuAppConfig,
        *,
        sdk_client: Any | None = None,
    ) -> None:
        self._config = config
        if sdk_client is not None:
            self._sdk_client = sdk_client
        else:
            # 必须启用 enable_set_token(True)：
            # - 传入 RequestOption(user_access_token=...) 时，SDK 会按用户身份发送请求；
            # - 不传 token（应用身份）时，SDK 仍会根据 app_id/app_secret 自动获取并缓存 tenant_access_token。
            self._sdk_client = (
                lark.Client.builder()
                .app_id(config.app_id)
                .app_secret(config.app_secret)
                .domain(config.domain)
                .timeout(config.timeout)
                .enable_set_token(True)
                .log_level(lark.LogLevel.WARNING)
                .build()
            )

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[False] = False) -> "FeishuClient": ...

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[True]) -> "FeishuClient | None": ...

    @classmethod
    def from_env(cls, *, optional: bool = False) -> "FeishuClient | None":
        if optional:
            config = FeishuAppConfig.from_env(optional=True)
            if config is None:
                return None
            return cls(config)
        return cls(FeishuAppConfig.from_env(optional=False))

    @property
    def config(self) -> FeishuAppConfig:
        return self._config

    @property
    def app_id(self) -> str:
        return self._config.app_id

    @property
    def domain(self) -> str:
        return self._config.domain

    @property
    def sdk_client(self) -> Any:
        return self._sdk_client

    @staticmethod
    def build_request_option(auth: FeishuAuthContext | None = None) -> lark.RequestOption | None:
        if auth is None:
            return None
        return auth.to_request_option()
