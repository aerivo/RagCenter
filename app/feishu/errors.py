from typing import Any

# 飞书开放平台常见权限与资源不存在错误码集合
_PERMISSION_ERROR_CODES = frozenset(
    {
        91403,      # Permission denied
        131006,     # wiki permission denied
        1061004,    # drive permission denied
        1770032,    # docx forbidden
        99991663,   # invalid access token / tenant token
        99991664,   # invalid app token
        99991668,   # invalid user_access_token
        99991672,   # no api scope permission
    }
)

_NOT_FOUND_ERROR_CODES = frozenset(
    {
        91404,      # resource not found
        131005,     # wiki node not found
        1061002,    # drive file not found
        1770002,    # docx not found
    }
)


class FeishuError(RuntimeError):
    """飞书集成相关错误的基类。"""


class FeishuConfigError(FeishuError):
    """飞书应用配置缺失或非法时抛出的异常。"""


class FeishuApiError(FeishuError):
    """飞书开放平台接口调用失败时抛出的异常。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        status_code: int | None = None,
        log_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.log_id = log_id


class FeishuPermissionError(FeishuApiError):
    """应用或当前登录用户无权访问目标飞书文档/知识库时抛出的异常。"""


class FeishuDocumentNotFoundError(FeishuApiError):
    """目标飞书文档或知识库节点不存在/已被删除时抛出的异常。"""


def _extract_status_code(response: Any) -> int | None:
    raw = getattr(response, "raw", None)
    status_code = getattr(raw, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def _extract_log_id(response: Any) -> str | None:
    getter = getattr(response, "get_log_id", None)
    if callable(getter):
        try:
            log_id = getter()
        except Exception:
            return None
        return str(log_id) if log_id else None
    return None


def raise_for_feishu_response(response: Any, *, operation: str) -> None:
    """检查飞书 SDK 响应；失败时按错误码与 HTTP 状态码抛出语义化异常。"""
    if response is None:
        raise FeishuApiError(f"飞书接口 {operation} 未返回有效响应")

    success = getattr(response, "success", None)
    if callable(success) and success():
        return

    code = getattr(response, "code", None)
    msg = (getattr(response, "msg", None) or "").strip() or "未知错误"
    status_code = _extract_status_code(response)
    log_id = _extract_log_id(response)

    lowered = msg.lower()
    detail = f"飞书接口 {operation} 调用失败"
    if code is not None:
        detail = f"{detail} (code={code})"
    if status_code is not None:
        detail = f"{detail} [HTTP {status_code}]"
    detail = f"{detail}: {msg}"

    if (
        code in _PERMISSION_ERROR_CODES
        or status_code in (401, 403)
        or "permission" in lowered
        or "forbidden" in lowered
        or "no authority" in lowered
        or "unauthorized" in lowered
    ):
        raise FeishuPermissionError(
            detail,
            code=code,
            status_code=status_code,
            log_id=log_id,
        )

    if (
        code in _NOT_FOUND_ERROR_CODES
        or status_code == 404
        or "not found" in lowered
        or "not exist" in lowered
    ):
        raise FeishuDocumentNotFoundError(
            detail,
            code=code,
            status_code=status_code,
            log_id=log_id,
        )

    raise FeishuApiError(
        detail,
        code=code,
        status_code=status_code,
        log_id=log_id,
    )
