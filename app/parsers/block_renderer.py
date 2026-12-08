import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import unquote

if __package__:
    from .models import ParsedBlock
else:
    from models import ParsedBlock

_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")

# 飞书 docx v1 BlockType 数值映射
_BLOCK_TYPE_MAP: dict[int, str] = {
    1: "page",
    2: "text",
    3: "heading1",
    4: "heading2",
    5: "heading3",
    6: "heading4",
    7: "heading5",
    8: "heading6",
    9: "heading7",
    10: "heading8",
    11: "heading9",
    12: "bullet",
    13: "ordered",
    14: "code",
    15: "quote",
    16: "equation",
    17: "todo",
    18: "bitable",
    19: "callout",
    20: "chat_card",
    21: "diagram",
    22: "divider",
    23: "file",
    24: "grid",
    25: "grid_column",
    26: "iframe",
    27: "image",
    28: "isv",
    29: "mindnote",
    30: "sheet",
    31: "table",
    32: "table_cell",
    33: "view",
    34: "quote_container",
    35: "task",
    40: "add_ons",
    42: "wiki_catalog",
    43: "board",
    44: "agenda",
    45: "agenda_item",
    46: "agenda_item_title",
    47: "agenda_item_content",
    48: "source_synced",
    49: "reference_synced",
    50: "sub_page_list",
    52: "reference_base",
    999: "undefined",
}

_HEADING_LEVELS: dict[str, int] = {
    f"heading{level}": level for level in range(1, 10)
}

_CONTAINER_BLOCK_TYPES = frozenset(
    {
        "page",
        "grid",
        "grid_column",
        "view",
        "agenda",
        "agenda_item",
        "agenda_item_content",
        "source_synced",
        "reference_synced",
    }
)

_NON_TEXT_BLOCK_LABELS: dict[str, str] = {
    "image": "图片",
    "file": "附件文件",
    "sheet": "内嵌电子表格",
    "bitable": "内嵌多维表格",
    "board": "画板",
    "mindnote": "思维笔记",
    "iframe": "内嵌网页",
    "diagram": "流程图/UML",
    "chat_card": "群名片",
    "isv": "第三方小组件",
    "add_ons": "文档小组件",
    "wiki_catalog": "知识库目录",
    "sub_page_list": "子页面列表",
}

# 飞书代码块语言枚举常见映射
_CODE_LANGUAGE_MAP: dict[int, str] = {
    1: "",
    7: "bash",
    10: "c",
    12: "cpp",
    13: "csharp",
    14: "css",
    18: "dockerfile",
    22: "go",
    24: "html",
    28: "json",
    29: "java",
    30: "javascript",
    32: "kotlin",
    39: "markdown",
    43: "objectivec",
    47: "php",
    49: "python",
    52: "ruby",
    53: "rust",
    56: "sql",
    57: "scala",
    60: "shell",
    61: "swift",
    63: "typescript",
    66: "xml",
    67: "yaml",
}


def sanitize_text(text: str, *, preserve_indent: bool = False) -> str:
    """清理不可入库的 NUL 空字节并统一换行与空行。"""
    cleaned = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _EXCESS_NEWLINES_RE.sub("\n\n", cleaned)
    if preserve_indent:
        cleaned = cleaned.strip("\n").rstrip()
        return cleaned if cleaned.strip() else ""
    return cleaned.strip()


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _resolve_block_type(block: Any) -> str:
    raw_type = _get(block, "block_type")
    if isinstance(raw_type, str) and raw_type.strip():
        return raw_type.strip().lower()
    if isinstance(raw_type, int) and raw_type in _BLOCK_TYPE_MAP:
        return _BLOCK_TYPE_MAP[raw_type]

    for candidate in (
        "page",
        "heading1",
        "heading2",
        "heading3",
        "heading4",
        "heading5",
        "heading6",
        "heading7",
        "heading8",
        "heading9",
        "text",
        "bullet",
        "ordered",
        "code",
        "quote",
        "equation",
        "todo",
        "table",
        "table_cell",
        "callout",
        "quote_container",
        "divider",
        "grid",
        "grid_column",
        "image",
        "file",
        "sheet",
        "bitable",
        "board",
        "mindnote",
        "iframe",
    ):
        if _get(block, candidate) is not None:
            return candidate
    return "undefined"


def _render_text_run(text_run: Any, *, preserve_markdown: bool) -> str:
    content = _get(text_run, "content") or ""
    if not content:
        return ""
    content = content.replace("\x00", "")
    if not preserve_markdown:
        return content

    style = _get(text_run, "text_element_style")
    if style is None:
        return content

    text = content
    if _get(style, "inline_code"):
        ticks = "``" if "`" in text else "`"
        text = f"{ticks}{text}{ticks}"
    else:
        if _get(style, "bold"):
            text = f"**{text}**"
        if _get(style, "italic"):
            text = f"*{text}*"
        if _get(style, "strikethrough"):
            text = f"~~{text}~~"

    link = _get(style, "link")
    raw_url = _get(link, "url")
    if raw_url:
        decoded_url = unquote(str(raw_url)).strip()
        if decoded_url:
            text = f"[{text}]({decoded_url})"
    return text


def _render_text_elements(text_obj: Any, *, preserve_markdown: bool = True) -> str:
    if text_obj is None:
        return ""
    elements = _get(text_obj, "elements") or []
    parts: list[str] = []
    for element in elements:
        text_run = _get(element, "text_run")
        if text_run is not None:
            parts.append(_render_text_run(text_run, preserve_markdown=preserve_markdown))
            continue

        equation = _get(element, "equation")
        if equation is not None:
            eq_content = (_get(equation, "content") or "").replace("\x00", "").strip()
            if eq_content:
                parts.append(f"${eq_content}$" if preserve_markdown else eq_content)
            continue

        mention_doc = _get(element, "mention_doc")
        if mention_doc is not None:
            title = (_get(mention_doc, "title") or _get(mention_doc, "token") or "").strip()
            url = (_get(mention_doc, "url") or "").strip()
            if title and url and preserve_markdown:
                parts.append(f"[{title}]({unquote(url)})")
            elif title:
                parts.append(title)
            continue

        mention_user = _get(element, "mention_user")
        if mention_user is not None:
            user_id = (_get(mention_user, "user_id") or "").strip()
            if user_id:
                parts.append(f"@{user_id}")
            continue

        link_preview = _get(element, "link_preview")
        if link_preview is not None:
            url = (_get(link_preview, "url") or "").strip()
            if url:
                parts.append(unquote(url))
            continue

        inline_file = _get(element, "file")
        if inline_file is not None:
            token = (_get(inline_file, "file_token") or "").strip()
            if token:
                parts.append(f"[文件:{token}]")
            continue

    return "".join(parts).replace("\x00", "")


def _normalize_cell_text(text: str) -> str:
    cleaned = sanitize_text(text)
    if not cleaned:
        return ""
    return cleaned.replace("|", "\\|").replace("\n", "<br>")


class _BlockTreeRenderer:
    def __init__(self, blocks: Sequence[Any]) -> None:
        self._blocks_by_id: dict[str, Any] = {}
        self._ordered_ids: list[str] = []
        for idx, block in enumerate(blocks):
            block_id = str(_get(block, "block_id") or f"__anon_{idx}")
            self._blocks_by_id[block_id] = block
            self._ordered_ids.append(block_id)

        self._visited: set[str] = set()
        self._heading_stack: list[tuple[int, str]] = []
        self._parsed_blocks: list[ParsedBlock] = []
        self._warnings: list[str] = []

    def render(self) -> tuple[tuple[ParsedBlock, ...], str, tuple[str, ...]]:
        root_ids = self._find_root_ids()
        for root_id in root_ids:
            self._visit_block(root_id, list_depth=0)

        # 兜底遍历未挂在根节点下的孤立块，避免遗漏正文
        for block_id in self._ordered_ids:
            if block_id not in self._visited:
                self._visit_block(block_id, list_depth=0)

        parts: list[str] = []
        previous_type: str | None = None
        for item in self._parsed_blocks:
            if parts:
                separator = "\n" if previous_type == "list" and item.block_type == "list" else "\n\n"
                parts.append(separator)
            parts.append(item.content)
            previous_type = item.block_type

        full_text = sanitize_text("".join(parts))
        return tuple(self._parsed_blocks), full_text, tuple(self._warnings)

    def _find_root_ids(self) -> list[str]:
        page_ids = [
            block_id
            for block_id in self._ordered_ids
            if _resolve_block_type(self._blocks_by_id[block_id]) == "page"
        ]
        if page_ids:
            return page_ids

        roots: list[str] = []
        for block_id in self._ordered_ids:
            parent_id = _get(self._blocks_by_id[block_id], "parent_id")
            if not parent_id or str(parent_id) not in self._blocks_by_id:
                roots.append(block_id)
        return roots or list(self._ordered_ids)

    def _current_heading_path(self) -> tuple[str, ...]:
        return tuple(title for _, title in self._heading_stack)

    def _update_heading_stack(self, level: int, title: str) -> None:
        while self._heading_stack and self._heading_stack[-1][0] >= level:
            self._heading_stack.pop()
        self._heading_stack.append((level, title))

    def _children_ids(self, block: Any) -> list[str]:
        children = _get(block, "children") or []
        return [str(child_id) for child_id in children if str(child_id) in self._blocks_by_id]

    def _append_block(self, block_id: str, block_type: str, content: str) -> None:
        cleaned = sanitize_text(content, preserve_indent=(block_type == "list"))
        if not cleaned:
            return
        self._parsed_blocks.append(
            ParsedBlock(
                block_id=block_id,
                block_type=block_type,
                content=cleaned,
                heading_path=self._current_heading_path(),
            )
        )

    def _visit_children(self, block: Any, *, list_depth: int) -> None:
        ordered_counter = 0
        for child_id in self._children_ids(block):
            child_block = self._blocks_by_id[child_id]
            child_type = _resolve_block_type(child_block)
            if child_type == "ordered":
                ordered_counter += 1
                self._visit_block(child_id, list_depth=list_depth, ordered_index=ordered_counter)
            else:
                ordered_counter = 0
                self._visit_block(child_id, list_depth=list_depth)

    def _collect_plain_subtree(self, block_id: str) -> str:
        """用于 table_cell、callout、quote_container 等容器内部文本汇总。"""
        if block_id in self._visited or block_id not in self._blocks_by_id:
            return ""
        self._visited.add(block_id)
        block = self._blocks_by_id[block_id]
        block_type = _resolve_block_type(block)

        lines: list[str] = []
        if block_type in _HEADING_LEVELS:
            text = _render_text_elements(_get(block, block_type)).strip()
            if text:
                lines.append(text)
        elif block_type in ("text", "quote"):
            text = _render_text_elements(_get(block, block_type)).strip()
            if text:
                lines.append(text)
        elif block_type == "bullet":
            text = _render_text_elements(_get(block, "bullet")).strip()
            if text:
                lines.append(f"- {text}")
        elif block_type == "ordered":
            text = _render_text_elements(_get(block, "ordered")).strip()
            if text:
                lines.append(f"1. {text}")
        elif block_type == "todo":
            todo_obj = _get(block, "todo")
            style = _get(todo_obj, "style")
            done = bool(_get(style, "done", False))
            text = _render_text_elements(todo_obj).strip()
            if text:
                mark = "x" if done else " "
                lines.append(f"- [{mark}] {text}")
        elif block_type == "code":
            code_md = self._format_code_block(block)
            if code_md:
                lines.append(code_md)
        elif block_type == "equation":
            eq_text = _render_text_elements(_get(block, "equation"), preserve_markdown=False).strip()
            if eq_text:
                lines.append(f"$$\n{eq_text}\n$$")
        elif block_type == "table":
            table_md = self._format_table_block(block)
            if table_md:
                lines.append(table_md)
        elif block_type in _NON_TEXT_BLOCK_LABELS:
            self._record_non_text_warning(block_id, block_type, block)

        for child_id in self._children_ids(block):
            child_text = self._collect_plain_subtree(child_id)
            if child_text:
                lines.append(child_text)

        return sanitize_text("\n".join(lines))

    def _format_code_block(self, block: Any) -> str:
        code_obj = _get(block, "code")
        code_text = _render_text_elements(code_obj, preserve_markdown=False)
        if not code_text.strip():
            return ""
        style = _get(code_obj, "style")
        lang_code = _get(style, "language")
        lang = _CODE_LANGUAGE_MAP.get(lang_code, "") if isinstance(lang_code, int) else ""
        fence = "~~~" if "```" in code_text else "```"
        return f"{fence}{lang}\n{code_text.rstrip()}\n{fence}"

    def _format_table_block(self, block: Any) -> str:
        table_obj = _get(block, "table")
        if table_obj is None:
            return ""
        prop = _get(table_obj, "property")
        row_size = _get(prop, "row_size") or 0
        col_size = _get(prop, "column_size") or 0
        cells = _get(table_obj, "cells") or self._children_ids(block)
        if not cells or row_size <= 0 or col_size <= 0:
            return ""

        cell_texts: list[str] = []
        for cell_id in cells:
            cell_texts.append(_normalize_cell_text(self._collect_plain_subtree(str(cell_id))))

        expected = row_size * col_size
        if len(cell_texts) < expected:
            cell_texts.extend([""] * (expected - len(cell_texts)))

        rows: list[list[str]] = [
            cell_texts[row * col_size : (row + 1) * col_size]
            for row in range(row_size)
        ]
        if not any(any(cell for cell in row) for row in rows):
            return ""

        header = rows[0]
        md_lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(["---"] * col_size) + " |",
        ]
        for row in rows[1:]:
            md_lines.append("| " + " | ".join(row) + " |")
        return "\n".join(md_lines)

    def _record_non_text_warning(self, block_id: str, block_type: str, block: Any) -> None:
        label = _NON_TEXT_BLOCK_LABELS.get(block_type, block_type)
        payload = _get(block, block_type)
        token = _get(payload, "token")
        name = _get(payload, "name")
        extra_parts: list[str] = []
        if name:
            extra_parts.append(f"name={name}")
        if token:
            extra_parts.append(f"token={token}")
        suffix = f" ({', '.join(extra_parts)})" if extra_parts else ""
        self._warnings.append(f"已跳过非文本块 [{label}] block_id={block_id}{suffix}")

    def _visit_block(
        self,
        block_id: str,
        *,
        list_depth: int,
        ordered_index: int = 1,
    ) -> None:
        if block_id in self._visited or block_id not in self._blocks_by_id:
            return
        self._visited.add(block_id)
        block = self._blocks_by_id[block_id]
        block_type = _resolve_block_type(block)

        if block_type in _CONTAINER_BLOCK_TYPES:
            self._visit_children(block, list_depth=list_depth)
            return

        if block_type in _HEADING_LEVELS:
            level = _HEADING_LEVELS[block_type]
            raw_title = _render_text_elements(_get(block, block_type), preserve_markdown=False).strip()
            formatted_title = _render_text_elements(_get(block, block_type), preserve_markdown=True).strip()
            if raw_title:
                self._update_heading_stack(level, raw_title)
                hashes = "#" * min(level, 6)
                self._append_block(block_id, "heading", f"{hashes} {formatted_title}")
            self._visit_children(block, list_depth=list_depth)
            return

        if block_type == "text":
            text = _render_text_elements(_get(block, "text")).strip()
            if text:
                self._append_block(block_id, "paragraph", text)
            self._visit_children(block, list_depth=list_depth)
            return

        if block_type == "bullet":
            text = _render_text_elements(_get(block, "bullet")).strip()
            if text:
                indent = "  " * list_depth
                self._append_block(block_id, "list", f"{indent}- {text}")
            self._visit_children(block, list_depth=list_depth + 1)
            return

        if block_type == "ordered":
            text = _render_text_elements(_get(block, "ordered")).strip()
            if text:
                indent = "  " * list_depth
                self._append_block(block_id, "list", f"{indent}{ordered_index}. {text}")
            self._visit_children(block, list_depth=list_depth + 1)
            return

        if block_type == "todo":
            todo_obj = _get(block, "todo")
            style = _get(todo_obj, "style")
            done = bool(_get(style, "done", False))
            text = _render_text_elements(todo_obj).strip()
            if text:
                indent = "  " * list_depth
                mark = "x" if done else " "
                self._append_block(block_id, "list", f"{indent}- [{mark}] {text}")
            self._visit_children(block, list_depth=list_depth + 1)
            return

        if block_type == "code":
            code_md = self._format_code_block(block)
            if code_md:
                self._append_block(block_id, "code", code_md)
            return

        if block_type == "quote":
            text = _render_text_elements(_get(block, "quote")).strip()
            if text:
                quoted = "\n".join(f"> {line}" for line in text.splitlines())
                self._append_block(block_id, "quote", quoted)
            self._visit_children(block, list_depth=list_depth)
            return

        if block_type in ("quote_container", "callout"):
            inner_parts = [
                part
                for child_id in self._children_ids(block)
                if (part := self._collect_plain_subtree(child_id))
            ]
            combined = sanitize_text("\n\n".join(inner_parts))
            if combined:
                quoted = "\n".join(f"> {line}" if line else ">" for line in combined.splitlines())
                self._append_block(block_id, block_type, quoted)
            return

        if block_type == "equation":
            eq_text = _render_text_elements(_get(block, "equation"), preserve_markdown=False).strip()
            if eq_text:
                self._append_block(block_id, "equation", f"$$\n{eq_text}\n$$")
            return

        if block_type == "divider":
            self._append_block(block_id, "divider", "---")
            return

        if block_type == "table":
            table_md = self._format_table_block(block)
            if table_md:
                self._append_block(block_id, "table", table_md)
            return

        if block_type == "table_cell":
            cell_text = self._collect_plain_subtree(block_id)
            if cell_text:
                self._append_block(block_id, "paragraph", cell_text)
            return

        if block_type in _NON_TEXT_BLOCK_LABELS:
            self._record_non_text_warning(block_id, block_type, block)
            self._visit_children(block, list_depth=list_depth)
            return

        # 未知块类型：尽量递归其子节点并记录告警
        self._warnings.append(f"遇到未支持的飞书块类型 block_type={block_type} block_id={block_id}")
        self._visit_children(block, list_depth=list_depth)


def render_blocks(blocks: Sequence[Any]) -> tuple[tuple[ParsedBlock, ...], str, tuple[str, ...]]:
    """将飞书 docx Block 列表按树形结构渲染为结构化块列表、完整 Markdown 正文与告警列表。"""
    if not blocks:
        return (), "", ()
    return _BlockTreeRenderer(blocks).render()
