from collections.abc import Callable
from time import perf_counter
from typing import Any, Literal, overload

from lark_oapi.api.docx.v1 import GetDocumentRequest, ListDocumentBlockRequest
from lark_oapi.api.wiki.v2 import GetNodeSpaceRequest

if __package__:
    from .block_renderer import render_blocks, sanitize_text
    from .models import (
        EmptyDocumentError,
        FeishuLink,
        ParsedDocument,
        UnsupportedFeishuDocumentError,
    )
    from .url_parser import parse_feishu_url
else:
    from block_renderer import render_blocks, sanitize_text
    from models import (
        EmptyDocumentError,
        FeishuLink,
        ParsedDocument,
        UnsupportedFeishuDocumentError,
    )
    from url_parser import parse_feishu_url

if __package__ and "." in __package__:
    from ..feishu import (
        FeishuApiError,
        FeishuAuthContext,
        FeishuClient,
        raise_for_feishu_response,
    )
    from ..log.log import logger
else:
    from feishu import (
        FeishuApiError,
        FeishuAuthContext,
        FeishuClient,
        raise_for_feishu_response,
    )
    from log.log import logger

DEFAULT_BLOCK_PAGE_SIZE = 500
DEFAULT_MAX_BLOCK_PAGES = 200


class FeishuDocumentParser:
    """飞书文档解析器：输入飞书文档链接，支持应用身份（公共库）与用户身份（受控 ACL）解析。"""

    def __init__(
        self,
        client: FeishuClient,
        *,
        page_size: int = DEFAULT_BLOCK_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_BLOCK_PAGES,
    ) -> None:
        if not 1 <= page_size <= 500:
            raise ValueError("page_size must be between 1 and 500")
        if max_pages < 1:
            raise ValueError("max_pages must be at least 1")
        self._client = client
        self._page_size = page_size
        self._max_pages = max_pages

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[False] = False) -> "FeishuDocumentParser": ...

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[True]) -> "FeishuDocumentParser | None": ...

    @classmethod
    def from_env(cls, *, optional: bool = False) -> "FeishuDocumentParser | None":
        if optional:
            client = FeishuClient.from_env(optional=True)
            if client is None:
                return None
            return cls(client)
        return cls(FeishuClient.from_env(optional=False))

    @property
    def client(self) -> FeishuClient:
        return self._client

    def parse(
        self,
        url: str,
        *,
        auth: FeishuAuthContext | None = None,
        on_document_resolved: Callable[[str, str], None] | None = None,
    ) -> ParsedDocument:
        """根据飞书文档链接解析完整结构化内容。

        - auth=None 或 FeishuAuthContext.app()：使用应用身份（tenant_access_token），access_mode='public'；
        - auth=FeishuAuthContext.user(token)：使用用户身份（user_access_token），access_mode='feishu_acl'；
        - on_document_resolved：在定位到真实 (document_id, doc_type) 后、拉取文档正文与块列表前的回调钩子（可用于读权限前置校验）。
        """
        resolved_auth = auth or FeishuAuthContext.app()
        link = parse_feishu_url(url)
        option = self._client.build_request_option(resolved_auth)
        started = perf_counter()

        wiki_space_id: str | None = None
        wiki_node_token: str | None = None
        wiki_title: str | None = None

        if link.link_type == "wiki":
            document_id, wiki_space_id, wiki_node_token, wiki_title = self._resolve_wiki_node(
                link,
                option=option,
            )
        else:
            document_id = link.token

        if on_document_resolved is not None:
            on_document_resolved(document_id, "docx")

        doc_title, revision_id = self._fetch_document_meta(document_id, option=option)
        raw_blocks = self._fetch_all_blocks(document_id, option=option)
        parsed_blocks, content, warnings = render_blocks(raw_blocks)

        if not content:
            logger.warning(
                "feishu_document_empty",
                document_id=document_id,
                link_type=link.link_type,
                auth_mode=resolved_auth.mode,
                warning_count=len(warnings),
            )
            raise EmptyDocumentError(f"飞书文档未提取到有效正文内容: document_id={document_id}")

        resolved_title = sanitize_text(doc_title or wiki_title or "") or document_id
        document = ParsedDocument(
            document_id=document_id,
            title=resolved_title,
            source_url=link.normalized_url,
            content=content,
            blocks=parsed_blocks,
            access_mode=resolved_auth.access_mode,
            external_doc_type="docx",
            revision_id=revision_id,
            wiki_space_id=wiki_space_id,
            wiki_node_token=wiki_node_token,
            warnings=warnings,
        )

        logger.info(
            "feishu_document_parsed",
            document_id=document.document_id,
            link_type=link.link_type,
            auth_mode=resolved_auth.mode,
            access_mode=document.access_mode,
            revision_id=document.revision_id,
            block_count=len(document.blocks),
            char_count=len(document.content),
            warning_count=len(document.warnings),
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        return document

    def _resolve_wiki_node(
        self,
        link: FeishuLink,
        *,
        option: Any,
    ) -> tuple[str, str | None, str, str | None]:
        request = GetNodeSpaceRequest.builder().token(link.token).build()
        try:
            response = self._client.sdk_client.wiki.v2.space.get_node(request, option)
        except Exception as exc:
            logger.error("feishu_wiki_node_fetch_failed", token=link.token, error=str(exc))
            raise FeishuApiError(f"获取飞书知识库节点信息失败: {exc}") from exc

        raise_for_feishu_response(response, operation="wiki.v2.space.get_node")

        node = getattr(getattr(response, "data", None), "node", None)
        if node is None:
            raise FeishuApiError(f"飞书知识库节点响应缺少 node 数据: token={link.token}")

        obj_type = (getattr(node, "obj_type", None) or "").strip().lower()
        obj_token = (getattr(node, "obj_token", None) or "").strip()
        if obj_type != "docx":
            raise UnsupportedFeishuDocumentError(
                f"该知识库节点类型为 {obj_type or 'unknown'}，目前仅支持解析新版飞书文档 (docx)"
            )
        if not obj_token:
            raise FeishuApiError(f"飞书知识库节点缺少有效的 obj_token: token={link.token}")

        space_id = (getattr(node, "space_id", None) or "").strip() or None
        node_token = (getattr(node, "node_token", None) or "").strip() or link.token
        title = (getattr(node, "title", None) or "").strip() or None
        return obj_token, space_id, node_token, title

    def _fetch_document_meta(
        self,
        document_id: str,
        *,
        option: Any,
    ) -> tuple[str | None, int | None]:
        request = GetDocumentRequest.builder().document_id(document_id).build()
        try:
            response = self._client.sdk_client.docx.v1.document.get(request, option)
        except Exception as exc:
            logger.error("feishu_document_meta_fetch_failed", document_id=document_id, error=str(exc))
            raise FeishuApiError(f"获取飞书文档元信息失败: {exc}") from exc

        raise_for_feishu_response(response, operation="docx.v1.document.get")

        doc = getattr(getattr(response, "data", None), "document", None)
        if doc is None:
            return None, None
        title = (getattr(doc, "title", None) or "").strip() or None
        revision_id = getattr(doc, "revision_id", None)
        return title, revision_id if isinstance(revision_id, int) else None

    def _fetch_all_blocks(
        self,
        document_id: str,
        *,
        option: Any,
    ) -> list[Any]:
        blocks: list[Any] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()

        for _ in range(self._max_pages):
            builder = (
                ListDocumentBlockRequest.builder()
                .document_id(document_id)
                .page_size(self._page_size)
            )
            if page_token:
                builder = builder.page_token(page_token)
            request = builder.build()

            try:
                response = self._client.sdk_client.docx.v1.document_block.list(request, option)
            except Exception as exc:
                logger.error(
                    "feishu_document_blocks_fetch_failed",
                    document_id=document_id,
                    error=str(exc),
                )
                raise FeishuApiError(f"获取飞书文档内容块失败: {exc}") from exc

            raise_for_feishu_response(response, operation="docx.v1.document_block.list")

            data = getattr(response, "data", None)
            items = getattr(data, "items", None) or []
            blocks.extend(items)

            has_more = bool(getattr(data, "has_more", False))
            next_token = (getattr(data, "page_token", None) or "").strip() or None
            if not has_more:
                return blocks
            if not next_token or next_token in seen_tokens:
                raise FeishuApiError(
                    f"飞书文档分页游标异常（has_more=True 但 page_token 无效或重复）: document_id={document_id}"
                )
            seen_tokens.add(next_token)
            page_token = next_token

        raise FeishuApiError(
            f"飞书文档块分页超过上限 ({self._max_pages} 页): document_id={document_id}"
        )
