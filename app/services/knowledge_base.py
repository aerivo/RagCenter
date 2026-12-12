from dataclasses import dataclass
from datetime import datetime
from typing import Any

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        IdentityResolutionError,
        RagAccessAuthorizer,
        ResolvedSubject,
    )
    from ..log.log import logger
    from ..storage import KnowledgeBaseAccessMode, KnowledgeBaseRole, Storage
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        IdentityResolutionError,
        RagAccessAuthorizer,
        ResolvedSubject,
    )
    from log.log import logger
    from storage import KnowledgeBaseAccessMode, KnowledgeBaseRole, Storage


class KnowledgeBaseNotFoundError(LookupError):
    """目标知识库不存在时抛出的异常。"""


class KnowledgeBasePermissionNotFoundError(LookupError):
    """目标用户在指定知识库下不存在权限记录时抛出的异常。"""


@dataclass(frozen=True)
class KnowledgeBase:
    id: int
    name: str
    description: str
    created_at: datetime
    access_mode: KnowledgeBaseAccessMode = "public"
    owner_id: str | None = None
    document_count: int = 0
    my_role: KnowledgeBaseRole | None = None


@dataclass(frozen=True)
class KnowledgeBasePermission:
    id: int
    knowledge_base_id: int
    user_id: str
    role: KnowledgeBaseRole
    created_at: datetime
    updated_at: datetime


def _to_knowledge_base(
    row: dict[str, Any],
    *,
    document_count: int | None = None,
    my_role: KnowledgeBaseRole | None = None,
) -> KnowledgeBase:
    resolved_doc_count = (
        document_count
        if document_count is not None
        else int(row.get("document_count") or 0)
    )
    resolved_role = my_role if my_role is not None else row.get("user_role")
    return KnowledgeBase(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        created_at=row["created_at"],
        access_mode=row.get("access_mode") or "public",
        owner_id=row.get("owner_id"),
        document_count=resolved_doc_count,
        my_role=resolved_role,
    )


def _to_permission_record(row: dict[str, Any]) -> KnowledgeBasePermission:
    return KnowledgeBasePermission(
        id=row["id"],
        knowledge_base_id=row["knowledge_base_id"],
        user_id=row["user_id"],
        role=row["role"],
        created_at=row["created_at"],
        updated_at=row.get("updated_at") or row["created_at"],
    )


def _has_owner(repo: Any, kb_row: dict[str, Any]) -> bool:
    if (kb_row.get("owner_id") or "").strip():
        return True
    counter = getattr(repo, "count_knowledge_base_owners", None)
    if callable(counter):
        return int(counter(int(kb_row["id"]))) > 0
    return False


def _resolve_user_role(
    repo: Any,
    kb_row: dict[str, Any],
    user_id: str | None,
) -> KnowledgeBaseRole | None:
    if not user_id:
        return None
    getter = getattr(repo, "get_knowledge_base_permission", None)
    if callable(getter):
        perm = getter(int(kb_row["id"]), user_id)
        if perm is not None:
            return perm["role"]
    if (kb_row.get("owner_id") or "").strip() == user_id:
        return "owner"
    return None


def _authorize_kb_admin_or_legacy_public(
    authorizer: AccessAuthorizer,
    repo: Any,
    kb_row: dict[str, Any],
    *,
    subject: ResolvedSubject,
) -> None:
    """私有库或已设定 owner 的公共库要求 owner 权限；无 owner 的历史公共库向后兼容允许管理。"""
    kb_mode = str(kb_row.get("access_mode") or "public").strip()
    if kb_mode == "private" or _has_owner(repo, kb_row):
        authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="manage",
            subject=subject,
        )


def create_knowledge_base(
    storage: Storage,
    name: str,
    description: str = "",
    *,
    access_mode: KnowledgeBaseAccessMode = "public",
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> KnowledgeBase:
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ValueError("知识库名称不能为空")

    cleaned_mode = access_mode.strip()
    if cleaned_mode not in ("public", "private"):
        raise ValueError("知识库 access_mode 仅支持 public 或 private")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    if cleaned_mode == "private" and resolved_subject.user_id is None:
        raise IdentityResolutionError(
            "创建私有知识库需要提供有效的用户身份（X-User-Id 或飞书 user_access_token）"
        )

    with storage.transaction() as repo:
        if cleaned_mode == "public" and resolved_subject.user_id is None:
            kb_id = repo.create_knowledge_base(cleaned_name, description)
        else:
            kb_id = repo.create_knowledge_base(
                cleaned_name,
                description,
                access_mode=cleaned_mode,  # type: ignore[arg-type]
                owner_id=resolved_subject.user_id,
            )
        row = repo.get_knowledge_base(kb_id)

    if row is None:
        logger.error("knowledge_base_readback_failed", knowledge_base_id=kb_id)
        raise RuntimeError(f"创建知识库后未能读取记录: id={kb_id}")

    knowledge_base = _to_knowledge_base(
        row,
        document_count=0,
        my_role="owner" if resolved_subject.user_id is not None else None,
    )
    logger.info(
        "knowledge_base_created",
        knowledge_base_id=knowledge_base.id,
        name=knowledge_base.name,
        access_mode=knowledge_base.access_mode,
        owner_id=knowledge_base.owner_id,
    )
    return knowledge_base


def list_knowledge_bases(
    storage: Storage,
    *,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> list[KnowledgeBase]:
    """列出当前用户有读权限的所有知识库（公开库 + 已授权私有库）。"""
    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        rows = repo.list_accessible_knowledge_bases(resolved_subject.user_id)

    return [_to_knowledge_base(row) for row in rows]


def get_knowledge_base_detail(
    storage: Storage,
    knowledge_base_id: int,
    *,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> KnowledgeBase:
    """查询单个知识库详情与文档数量（执行 KB 读权限校验）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="read",
            subject=resolved_subject,
        )
        doc_count = repo.count_documents(knowledge_base_id)
        role = _resolve_user_role(repo, kb_row, resolved_subject.user_id)

    return _to_knowledge_base(kb_row, document_count=doc_count, my_role=role)


def update_knowledge_base(
    storage: Storage,
    knowledge_base_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    access_mode: KnowledgeBaseAccessMode | None = None,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> KnowledgeBase:
    """更新知识库名称、描述或访问模式（私有/有主库仅 owner 可操作）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    cleaned_name: str | None = None
    if name is not None:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("知识库名称不能为空")

    cleaned_mode: KnowledgeBaseAccessMode | None = None
    if access_mode is not None:
        raw_mode = access_mode.strip()
        if raw_mode not in ("public", "private"):
            raise ValueError("知识库 access_mode 仅支持 public 或 private")
        cleaned_mode = raw_mode  # type: ignore[assignment]

    if cleaned_name is None and description is None and cleaned_mode is None:
        raise ValueError("至少需要提供 name、description 或 access_mode 中的一项进行更新")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")

        _authorize_kb_admin_or_legacy_public(
            effective_authorizer,
            repo,
            kb_row,
            subject=resolved_subject,
        )

        next_name = cleaned_name if cleaned_name is not None else str(kb_row["name"])
        next_desc = description if description is not None else str(kb_row.get("description") or "")
        next_mode = cleaned_mode or str(kb_row.get("access_mode") or "public")

        assign_owner: str | None = None
        if next_mode == "private" and not _has_owner(repo, kb_row):
            if resolved_subject.user_id is None:
                raise IdentityResolutionError(
                    "将知识库切换为私有模式需要提供有效的用户身份（X-User-Id 或飞书 user_access_token）"
                )
            assign_owner = resolved_subject.user_id

        update_kwargs: dict[str, Any] = {}
        if cleaned_mode is not None:
            update_kwargs["access_mode"] = cleaned_mode
        if assign_owner is not None:
            update_kwargs["owner_id"] = assign_owner

        repo.update_knowledge_base(knowledge_base_id, next_name, next_desc, **update_kwargs)
        if assign_owner is not None:
            repo.upsert_knowledge_base_permission(knowledge_base_id, assign_owner, "owner")

        updated_row = repo.get_knowledge_base(knowledge_base_id)
        if updated_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        doc_count = repo.count_documents(knowledge_base_id)
        role = _resolve_user_role(repo, updated_row, resolved_subject.user_id)

    knowledge_base = _to_knowledge_base(updated_row, document_count=doc_count, my_role=role)
    logger.info(
        "knowledge_base_updated",
        knowledge_base_id=knowledge_base.id,
        name=knowledge_base.name,
        access_mode=knowledge_base.access_mode,
        operator_user_id=resolved_subject.user_id,
    )
    return knowledge_base


def delete_knowledge_base(
    storage: Storage,
    knowledge_base_id: int,
    *,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> None:
    """删除知识库并级联清理下属文档、分块与权限记录（私有/有主库仅 owner 可操作）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")

        _authorize_kb_admin_or_legacy_public(
            effective_authorizer,
            repo,
            kb_row,
            subject=resolved_subject,
        )

        deleted = repo.delete_knowledge_base(knowledge_base_id)
        if not deleted:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")

    logger.info(
        "knowledge_base_deleted",
        knowledge_base_id=knowledge_base_id,
        operator_user_id=resolved_subject.user_id,
    )


def grant_knowledge_base_permission(
    storage: Storage,
    *,
    knowledge_base_id: int,
    target_user_id: str,
    role: KnowledgeBaseRole,
    subject: AccessSubject,
    authorizer: AccessAuthorizer | None = None,
) -> KnowledgeBasePermission:
    """授予或更新用户在目标知识库的角色权限（仅 owner 可操作）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")
    cleaned_target = target_user_id.strip()
    if not cleaned_target:
        raise ValueError("目标用户 ID 不能为空")
    if role not in ("viewer", "editor", "owner"):
        raise ValueError("角色仅支持 viewer、editor 或 owner")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject)

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="manage",
            subject=resolved_subject,
        )

        existing = repo.get_knowledge_base_permission(knowledge_base_id, cleaned_target)
        if existing is not None and existing["role"] == "owner" and role != "owner":
            if repo.count_knowledge_base_owners(knowledge_base_id) <= 1:
                raise ValueError("不能降级知识库的最后一个 owner")

        row = repo.upsert_knowledge_base_permission(knowledge_base_id, cleaned_target, role)

    permission = _to_permission_record(row)
    logger.info(
        "knowledge_base_permission_granted",
        knowledge_base_id=knowledge_base_id,
        target_user_id=permission.user_id,
        role=permission.role,
        operator_user_id=resolved_subject.user_id,
    )
    return permission


def list_knowledge_base_permissions(
    storage: Storage,
    *,
    knowledge_base_id: int,
    subject: AccessSubject,
    authorizer: AccessAuthorizer | None = None,
) -> list[KnowledgeBasePermission]:
    """查看目标知识库的成员权限列表（仅 owner 可操作）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject)

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="manage",
            subject=resolved_subject,
        )
        rows = repo.list_knowledge_base_permissions(knowledge_base_id)

    return [_to_permission_record(row) for row in rows]


def revoke_knowledge_base_permission(
    storage: Storage,
    *,
    knowledge_base_id: int,
    target_user_id: str,
    subject: AccessSubject,
    authorizer: AccessAuthorizer | None = None,
) -> None:
    """撤销指定用户在目标知识库的访问权限（仅 owner 可操作，禁止移除最后一个 owner）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")
    cleaned_target = target_user_id.strip()
    if not cleaned_target:
        raise ValueError("目标用户 ID 不能为空")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject)

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="manage",
            subject=resolved_subject,
        )

        existing = repo.get_knowledge_base_permission(knowledge_base_id, cleaned_target)
        if existing is None:
            raise KnowledgeBasePermissionNotFoundError(
                f"用户 {cleaned_target} 在知识库 (id={knowledge_base_id}) 中没有权限记录"
            )
        if existing["role"] == "owner" and repo.count_knowledge_base_owners(knowledge_base_id) <= 1:
            raise ValueError("不能移除知识库的最后一个 owner")

        repo.delete_knowledge_base_permission(knowledge_base_id, cleaned_target)

    logger.info(
        "knowledge_base_permission_revoked",
        knowledge_base_id=knowledge_base_id,
        target_user_id=cleaned_target,
        operator_user_id=resolved_subject.user_id,
    )
