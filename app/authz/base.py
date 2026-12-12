from collections.abc import Mapping, Sequence
from typing import Any, Protocol

if __package__:
    from .models import (
        AccessSubject,
        DocumentResource,
        KnowledgeBaseAction,
        ResolvedSubject,
    )
else:
    from models import (
        AccessSubject,
        DocumentResource,
        KnowledgeBaseAction,
        ResolvedSubject,
    )


class AccessAuthorizer(Protocol):
    """统一鉴权抽象接口，解耦业务逻辑与具体身份/ACL 实现（如飞书、RBAC 等）。"""

    def resolve_subject(self, subject: AccessSubject | ResolvedSubject) -> ResolvedSubject:
        """解析访问主体的真实用户标识。"""
        ...

    def authorize_knowledge_base_row(
        self,
        repo: Any,
        kb_row: Mapping[str, Any],
        *,
        action: KnowledgeBaseAction,
        subject: ResolvedSubject,
    ) -> None:
        """基于已读取的知识库记录校验用户是否具备 read / write / manage 权限。"""
        ...

    def can_access_restricted_documents(self, subject: ResolvedSubject) -> bool:
        """当前主体是否具备访问受控文档（如 feishu_acl）的前提条件。"""
        ...

    def authorize_external_document_read(
        self,
        *,
        doc_token: str,
        doc_type: str = "docx",
        subject: AccessSubject | ResolvedSubject,
    ) -> None:
        """入库前校验当前主体对外部文档的阅读权限；无权限时抛出 DocumentPermissionDeniedError。"""
        ...

    def authorize_document_resource_read(
        self,
        resource: DocumentResource,
        subject: AccessSubject | ResolvedSubject,
    ) -> None:
        """校验当前主体对单篇已入库文档资源的阅读权限；无权限时抛出 DocumentPermissionDeniedError。"""
        ...

    def filter_readable_documents(
        self,
        resources: Sequence[DocumentResource],
        subject: AccessSubject | ResolvedSubject,
    ) -> list[bool]:
        """批量校验候选文档资源的可读性，返回与 resources 等长的布尔掩码。"""
        ...
