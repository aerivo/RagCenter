from dataclasses import dataclass, field
from typing import Literal

if __package__ and "." in __package__:
    from ..storage import AccessMode, KnowledgeBaseRole
else:
    from storage import AccessMode, KnowledgeBaseRole

KnowledgeBaseAction = Literal["read", "write", "manage"]
IdentitySource = Literal["feishu_token", "header", "anonymous"]


@dataclass(frozen=True)
class AccessSubject:
    """调用方传入的原始访问主体信息。"""

    user_id: str | None = None
    feishu_user_access_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        cleaned_user_id = (self.user_id or "").strip() or None
        cleaned_token = (self.feishu_user_access_token or "").strip() or None
        object.__setattr__(self, "user_id", cleaned_user_id)
        object.__setattr__(self, "feishu_user_access_token", cleaned_token)

    @classmethod
    def anonymous(cls) -> "AccessSubject":
        return cls()

    @classmethod
    def from_request(
        cls,
        *,
        header_user_id: str | None = None,
        body_user_id: str | None = None,
        header_feishu_token: str | None = None,
        body_feishu_token: str | None = None,
    ) -> "AccessSubject":
        resolved_user_id = (header_user_id or body_user_id or "").strip() or None
        resolved_token = (header_feishu_token or body_feishu_token or "").strip() or None
        return cls(
            user_id=resolved_user_id,
            feishu_user_access_token=resolved_token,
        )


@dataclass(frozen=True)
class ResolvedSubject:
    """经过身份解析后的可信访问主体。"""

    user_id: str | None
    identity_source: IdentitySource
    feishu_user_access_token: str | None = field(default=None, repr=False)

    @property
    def is_authenticated(self) -> bool:
        return self.user_id is not None


@dataclass(frozen=True)
class DocumentResource:
    """待执行文档级访问控制的文档资源描述。"""

    access_mode: AccessMode = "public"
    doc_token: str | None = None
    doc_type: str = "docx"


__all__ = [
    "AccessMode",
    "AccessSubject",
    "DocumentResource",
    "IdentitySource",
    "KnowledgeBaseAction",
    "KnowledgeBaseRole",
    "ResolvedSubject",
]
