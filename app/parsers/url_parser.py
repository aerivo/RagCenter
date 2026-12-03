import re
from urllib.parse import urlparse

if __package__:
    from .models import (
        FeishuLink,
        InvalidFeishuUrlError,
        UnsupportedFeishuDocumentError,
    )
else:
    from models import (
        FeishuLink,
        InvalidFeishuUrlError,
        UnsupportedFeishuDocumentError,
    )

_ALLOWED_BASE_DOMAINS = (
    "feishu.cn",
    "feishu.net",
    "larksuite.com",
    "larkoffice.com",
)
_SUPPORTED_LINK_TYPES = frozenset({"docx", "wiki"})
_UNSUPPORTED_RESOURCE_TYPES = {
    "docs": "旧版飞书文档 (docs)",
    "doc": "旧版飞书文档 (doc)",
    "sheets": "飞书电子表格 (sheets)",
    "base": "飞书多维表格 (base)",
    "mindnotes": "飞书思维笔记 (mindnotes)",
    "file": "飞书云空间文件 (file)",
    "minutes": "飞书妙记 (minutes)",
    "slides": "飞书幻灯片 (slides)",
    "board": "飞书画板 (board)",
    "drive": "飞书云空间目录 (drive)",
}
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,128}$")


def _is_feishu_host(host: str) -> bool:
    lowered = host.lower()
    return any(
        lowered == domain or lowered.endswith(f".{domain}")
        for domain in _ALLOWED_BASE_DOMAINS
    )


def parse_feishu_url(url: str) -> FeishuLink:
    """校验并解析飞书文档链接，提取链接类型（docx/wiki）与 token。"""
    if not isinstance(url, str):
        raise InvalidFeishuUrlError("飞书文档链接必须是字符串")

    raw_url = url.strip()
    if not raw_url:
        raise InvalidFeishuUrlError("飞书文档链接不能为空")

    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise InvalidFeishuUrlError(f"无效的飞书文档链接: {raw_url}")

    host = parsed.hostname.lower()
    if not _is_feishu_host(host):
        raise InvalidFeishuUrlError(f"仅支持飞书/Lark 官方域名链接，当前域名不支持: {host}")

    segments = [segment for segment in parsed.path.split("/") if segment]
    if len(segments) < 2:
        raise InvalidFeishuUrlError(f"无法从飞书链接中识别文档路径与 token: {raw_url}")

    # 查找路径中首个受支持或已知不支持的资源类型段
    for index, segment in enumerate(segments[:-1]):
        lowered = segment.lower()
        if lowered in _SUPPORTED_LINK_TYPES:
            token = segments[index + 1]
            if not _TOKEN_PATTERN.match(token):
                raise InvalidFeishuUrlError(f"飞书链接中的文档 token 格式非法: {token}")
            normalized_url = f"https://{host}/{lowered}/{token}"
            return FeishuLink(
                raw_url=raw_url,
                normalized_url=normalized_url,
                link_type=lowered,  # type: ignore[arg-type]
                token=token,
                host=host,
            )

        if lowered in _UNSUPPORTED_RESOURCE_TYPES:
            label = _UNSUPPORTED_RESOURCE_TYPES[lowered]
            raise UnsupportedFeishuDocumentError(
                f"暂不支持解析 {label}，目前仅支持新版飞书云文档 (docx) 与知识库文档 (wiki)"
            )

    raise InvalidFeishuUrlError(f"无法识别的飞书文档链接类型: {raw_url}")
