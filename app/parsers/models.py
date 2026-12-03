from dataclasses import dataclass
from typing import Literal

if __package__ and "." in __package__:
    from ..feishu.auth import AccessMode
else:
    from feishu.auth import AccessMode

FeishuLinkType = Literal["docx", "wiki"]
FEISHU_DOCX_MEDIA_TYPE = "application/vnd.feishu.docx"


class ParserError(RuntimeError):
    """文档解析模块的统一基础异常。"""


class InvalidFeishuUrlError(ParserError):
    """输入的链接不是合法的飞书文档链接时抛出的异常。"""


class UnsupportedFeishuDocumentError(ParserError):
    """链接指向暂不支持解析的飞书文档类型（如电子表格、多维表格等）时抛出的异常。"""


class EmptyDocumentError(ParserError):
    """文档解析完成后未提取到有效正文内容时抛出的异常。"""


@dataclass(frozen=True)
class FeishuLink:
    """从飞书文档 URL 中提取出的结构化定位信息。"""

    raw_url: str
    normalized_url: str
    link_type: FeishuLinkType
    token: str
    host: str


@dataclass(frozen=True)
class ParsedBlock:
    """解析后的单个结构化文档块，保留标题层级路径以便后续按结构切分和溯源。"""

    block_id: str
    block_type: str
    content: str
    heading_path: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedDocument:
    """飞书文档解析输出的标准结果。"""

    document_id: str
    title: str
    source_url: str
    content: str
    blocks: tuple[ParsedBlock, ...]
    access_mode: AccessMode
    external_doc_type: str = "docx"
    revision_id: int | None = None
    wiki_space_id: str | None = None
    wiki_node_token: str | None = None
    media_type: str = FEISHU_DOCX_MEDIA_TYPE
    size_bytes: int | None = None
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.size_bytes is None:
            object.__setattr__(self, "size_bytes", len(self.content.encode("utf-8")))
