from dataclasses import dataclass, field
from typing import Literal

import lark_oapi as lark

AuthMode = Literal["app", "user"]
AccessMode = Literal["public", "feishu_acl"]


@dataclass(frozen=True)
class FeishuAuthContext:
    """飞书请求身份上下文：区分应用身份（公共库）与用户身份（按飞书 ACL 管控）。"""

    mode: AuthMode = "app"
    user_access_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.mode == "app":
            if self.user_access_token is not None and self.user_access_token.strip():
                raise ValueError("应用身份模式不能同时提供 user_access_token")
            object.__setattr__(self, "user_access_token", None)
        elif self.mode == "user":
            token = (self.user_access_token or "").strip()
            if not token:
                raise ValueError("用户身份模式必须提供非空的 user_access_token")
            object.__setattr__(self, "user_access_token", token)
        else:
            raise ValueError(f"不支持的飞书认证模式: {self.mode}")

    @classmethod
    def app(cls) -> "FeishuAuthContext":
        """使用应用自身身份（tenant_access_token），适用于公共仓库文档。"""
        return cls(mode="app")

    @classmethod
    def user(cls, user_access_token: str) -> "FeishuAuthContext":
        """使用当前登录用户的身份（user_access_token），适用于受飞书权限保护的文档。"""
        return cls(mode="user", user_access_token=user_access_token)

    @property
    def access_mode(self) -> AccessMode:
        """映射到文档落库后的访问控制模式。"""
        return "public" if self.mode == "app" else "feishu_acl"

    def to_request_option(self) -> lark.RequestOption | None:
        """构造传递给 lark-oapi 的 RequestOption；应用身份返回 None 由 SDK 自动获取 tenant_access_token。"""
        if self.mode == "user" and self.user_access_token is not None:
            return lark.RequestOption.builder().user_access_token(self.user_access_token).build()
        return None
