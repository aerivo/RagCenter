from collections.abc import Mapping, Sequence
from typing import Any

if __package__:
    from .errors import (
        DocumentPermissionDeniedError,
        IdentityResolutionError,
        KnowledgeBasePermissionDeniedError,
    )
    from .models import (
        AccessSubject,
        DocumentResource,
        KnowledgeBaseAction,
        ResolvedSubject,
    )
else:
    from errors import (
        DocumentPermissionDeniedError,
        IdentityResolutionError,
        KnowledgeBasePermissionDeniedError,
    )
    from models import (
        AccessSubject,
        DocumentResource,
        KnowledgeBaseAction,
        ResolvedSubject,
    )

if __package__ and "." in __package__:
    from ..feishu import (
        DocumentPermissionTarget,
        FeishuIdentityResolver,
        FeishuPermissionChecker,
    )
    from ..log.log import logger
else:
    from feishu import (
        DocumentPermissionTarget,
        FeishuIdentityResolver,
        FeishuPermissionChecker,
    )
    from log.log import logger

_KB_READ_ROLES = frozenset({"viewer", "editor", "owner"})
_KB_WRITE_ROLES = frozenset({"editor", "owner"})
_KB_MANAGE_ROLES = frozenset({"owner"})


class RagAccessAuthorizer:
    """RagCenter 双层统一鉴权服务：

    1. 知识库级鉴权（KB-level ACL）：基于 knowledge_bases.access_mode 与 knowledge_base_permissions；
    2. 文档级鉴权（Document-level ACL）：public 文档直接放行，feishu_acl 文档经飞书实时校验（Fail-Closed）。
    """

    def __init__(
        self,
        *,
        feishu_permission_checker: FeishuPermissionChecker | None = None,
        feishu_identity_resolver: FeishuIdentityResolver | None = None,
    ) -> None:
        self._permission_checker = feishu_permission_checker
        self._identity_resolver = feishu_identity_resolver

    @property
    def has_feishu_permission_checker(self) -> bool:
        return self._permission_checker is not None

    @property
    def has_feishu_identity_resolver(self) -> bool:
        return self._identity_resolver is not None

    def resolve_subject(self, subject: AccessSubject | ResolvedSubject) -> ResolvedSubject:
        """解析访问主体：

        - 若提供飞书 user_access_token 且已配置身份解析器，优先换取飞书 open_id；
          token 无效或换取失败时直接抛出 IdentityResolutionError，不回退信任 X-User-Id。
        - 若未提供飞书 token（或未配置飞书解析器），允许使用显式传入的 user_id（如 X-User-Id）。
        """
        if isinstance(subject, ResolvedSubject):
            return subject

        token = subject.feishu_user_access_token
        if token is not None and self._identity_resolver is not None:
            open_id = self._identity_resolver.resolve_open_id(token)
            if not open_id:
                logger.warning("authz_feishu_identity_rejected")
                raise IdentityResolutionError("飞书 user_access_token 无效或已过期，无法识别当前用户身份")
            return ResolvedSubject(
                user_id=open_id,
                identity_source="feishu_token",
                feishu_user_access_token=token,
            )

        if subject.user_id is not None:
            return ResolvedSubject(
                user_id=subject.user_id,
                identity_source="header",
                feishu_user_access_token=token,
            )

        return ResolvedSubject(
            user_id=None,
            identity_source="anonymous",
            feishu_user_access_token=token,
        )

    def authorize_knowledge_base_row(
        self,
        repo: Any,
        kb_row: Mapping[str, Any],
        *,
        action: KnowledgeBaseAction,
        subject: ResolvedSubject,
    ) -> None:
        """校验用户对目标知识库的操作权限（read / write / manage）。"""
        kb_id = int(kb_row["id"])
        kb_access_mode = str(kb_row.get("access_mode") or "public").strip()
        owner_id = (kb_row.get("owner_id") or "").strip() or None

        role = self._resolve_kb_role(repo, kb_id, owner_id=owner_id, user_id=subject.user_id)

        if action == "read":
            if kb_access_mode == "public":
                return
            if role in _KB_READ_ROLES:
                return
            self._deny_kb(kb_id, action, subject, reason="私有知识库仅授权成员可读")

        if action == "write":
            if kb_access_mode == "private":
                if role in _KB_WRITE_ROLES:
                    return
                self._deny_kb(kb_id, action, subject, reason="私有知识库需要 editor 或 owner 权限才能写入")

            # public 知识库：若已设置 owner 则仅 editor/owner 可写；历史无 owner 公共库向后兼容允许写入
            has_owner = owner_id is not None or self._count_owners(repo, kb_id) > 0
            if not has_owner or role in _KB_WRITE_ROLES:
                return
            self._deny_kb(kb_id, action, subject, reason="当前知识库仅 editor 或 owner 允许写入文档")

        if action == "manage":
            if role in _KB_MANAGE_ROLES:
                return
            self._deny_kb(kb_id, action, subject, reason="仅知识库 owner 可以管理成员权限")

        raise ValueError(f"不支持的知识库操作类型: {action}")

    def _resolve_kb_role(
        self,
        repo: Any,
        kb_id: int,
        *,
        owner_id: str | None,
        user_id: str | None,
    ) -> str | None:
        if not user_id:
            return None
        getter = getattr(repo, "get_knowledge_base_permission", None)
        if callable(getter):
            perm = getter(kb_id, user_id)
            if perm is not None:
                return str(perm["role"])
        if owner_id is not None and owner_id == user_id:
            return "owner"
        return None

    @staticmethod
    def _count_owners(repo: Any, kb_id: int) -> int:
        counter = getattr(repo, "count_knowledge_base_owners", None)
        if callable(counter):
            return int(counter(kb_id))
        return 0

    @staticmethod
    def _deny_kb(
        kb_id: int,
        action: KnowledgeBaseAction,
        subject: ResolvedSubject,
        *,
        reason: str,
    ) -> None:
        logger.warning(
            "authz_kb_denied",
            knowledge_base_id=kb_id,
            action=action,
            user_id=subject.user_id,
            identity_source=subject.identity_source,
            reason=reason,
        )
        raise KnowledgeBasePermissionDeniedError(
            f"无权限对知识库 (id={kb_id}) 执行 {action} 操作：{reason}"
        )

    def can_access_restricted_documents(self, subject: ResolvedSubject) -> bool:
        return bool(subject.feishu_user_access_token and self._permission_checker is not None)

    def authorize_external_document_read(
        self,
        *,
        doc_token: str,
        doc_type: str = "docx",
        subject: AccessSubject | ResolvedSubject,
    ) -> None:
        """入库或访问单篇外部飞书文档前校验用户的阅读权限（Fail-Closed）。"""
        cleaned_token = doc_token.strip()
        cleaned_type = doc_type.strip()
        user_token = subject.feishu_user_access_token

        if not cleaned_token or not cleaned_type:
            raise DocumentPermissionDeniedError("缺少有效的飞书文档标识，无法校验阅读权限")
        if not user_token:
            raise DocumentPermissionDeniedError("缺少飞书 user_access_token，无法校验受控文档阅读权限")
        if self._permission_checker is None:
            logger.warning(
                "authz_doc_checker_missing",
                doc_token=cleaned_token,
                doc_type=cleaned_type,
            )
            raise DocumentPermissionDeniedError("飞书文档权限校验器未配置，拒绝访问受控文档")

        allowed = self._permission_checker.can_read(
            cleaned_token,
            doc_type=cleaned_type,
            user_access_token=user_token,
        )
        if not allowed:
            logger.warning(
                "authz_doc_denied",
                doc_token=cleaned_token,
                doc_type=cleaned_type,
            )
            raise DocumentPermissionDeniedError(
                f"当前用户没有飞书文档 ({cleaned_type}:{cleaned_token}) 的阅读权限"
            )

    def authorize_document_resource_read(
        self,
        resource: DocumentResource,
        subject: AccessSubject | ResolvedSubject,
    ) -> None:
        """校验主体对单篇已入库文档的读权限：public 直接放行，feishu_acl 实时核验。"""
        if resource.access_mode == "public":
            return
        if not resource.doc_token:
            raise DocumentPermissionDeniedError("受控文档缺少飞书文档 token，拒绝访问")
        self.authorize_external_document_read(
            doc_token=resource.doc_token,
            doc_type=resource.doc_type or "docx",
            subject=subject,
        )

    def filter_readable_documents(
        self,
        resources: Sequence[DocumentResource],
        subject: AccessSubject | ResolvedSubject,
    ) -> list[bool]:
        """批量过滤候选文档的可读性（public 自动放行，feishu_acl 并发查飞书并遵循 Fail-Closed）。"""
        if not resources:
            return []

        user_token = subject.feishu_user_access_token
        acl_targets: list[DocumentPermissionTarget] = []
        for resource in resources:
            if resource.access_mode == "feishu_acl" and resource.doc_token:
                acl_targets.append(
                    DocumentPermissionTarget(
                        doc_token=resource.doc_token,
                        doc_type=(resource.doc_type or "docx").strip() or "docx",
                    )
                )

        readable_acl: set[tuple[str, str]] = set()
        if acl_targets and user_token and self._permission_checker is not None:
            readable_acl = self._permission_checker.filter_readable(
                acl_targets,
                user_access_token=user_token,
            )

        mask: list[bool] = []
        for resource in resources:
            if resource.access_mode == "public":
                mask.append(True)
                continue
            if not resource.doc_token:
                mask.append(False)
                continue
            pair = ((resource.doc_type or "docx").strip() or "docx", resource.doc_token.strip())
            mask.append(pair in readable_acl)
        return mask
