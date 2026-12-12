class AuthorizationError(PermissionError):
    """鉴权失败的基础异常。"""


class IdentityResolutionError(AuthorizationError):
    """提供的认证凭据无效或无法解析用户身份时抛出的异常。"""


class KnowledgeBasePermissionDeniedError(AuthorizationError):
    """当前用户对目标知识库缺少所需操作权限时抛出的异常。"""


class DocumentPermissionDeniedError(AuthorizationError):
    """当前用户对目标文档缺少阅读权限时抛出的异常。"""
