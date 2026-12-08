import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_CHUNK_SIZE = 800
DEFAULT_CHUNK_OVERLAP = 120
_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})([^\n]*)$")

# 切分分隔符优先级：(分隔符, 是否保留在左侧分段末尾)
_SPLIT_SEPARATORS: tuple[tuple[str, bool], ...] = (
    ("\n\n", False),
    ("\n", False),
    ("。", True),
    ("！", True),
    ("？", True),
    (". ", True),
    ("! ", True),
    ("? ", True),
    ("；", True),
    (";", True),
    ("，", True),
    (",", True),
    (" ", False),
)


def _parse_bool_env(raw: str | None, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"无效的布尔环境变量值: {raw}")


def _clean_text(text: str) -> str:
    cleaned = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    return _EXCESS_NEWLINES_RE.sub("\n\n", cleaned).strip()


@dataclass(frozen=True)
class ChunkingConfig:
    """文档切块配置。"""

    chunk_size: int = DEFAULT_CHUNK_SIZE
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP
    include_heading_path: bool = True

    def __post_init__(self) -> None:
        if self.chunk_size < 1:
            raise ValueError("RAGCENTER_CHUNK_SIZE must be at least 1")
        if self.chunk_overlap < 0:
            raise ValueError("RAGCENTER_CHUNK_OVERLAP must be non-negative")
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("RAGCENTER_CHUNK_OVERLAP must be smaller than RAGCENTER_CHUNK_SIZE")

    @classmethod
    def from_env(cls) -> "ChunkingConfig":
        chunk_size = int(os.environ.get("RAGCENTER_CHUNK_SIZE") or DEFAULT_CHUNK_SIZE)
        chunk_overlap = int(os.environ.get("RAGCENTER_CHUNK_OVERLAP") or DEFAULT_CHUNK_OVERLAP)
        include_heading_path = _parse_bool_env(
            os.environ.get("RAGCENTER_CHUNK_INCLUDE_HEADING_PATH"),
            default=True,
        )
        return cls(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            include_heading_path=include_heading_path,
        )


@dataclass(frozen=True)
class DocumentChunk:
    """切块输出结果，保留块序号、所属标题路径及来源结构块 ID 便于溯源。"""

    index: int
    content: str
    heading_path: tuple[str, ...] = ()
    source_block_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _NormalizedBlock:
    block_id: str
    block_type: str
    content: str
    heading_path: tuple[str, ...]


@dataclass
class _Section:
    heading_path: tuple[str, ...]
    blocks: list[_NormalizedBlock]


def _normalize_blocks(blocks: Sequence[Any] | None) -> list[_NormalizedBlock]:
    if not blocks:
        return []

    normalized: list[_NormalizedBlock] = []
    for idx, item in enumerate(blocks):
        if isinstance(item, Mapping):
            raw_id = item.get("block_id")
            raw_type = item.get("block_type")
            raw_content = item.get("content")
            raw_path = item.get("heading_path") or ()
        else:
            raw_id = getattr(item, "block_id", None)
            raw_type = getattr(item, "block_type", None)
            raw_content = getattr(item, "content", None)
            raw_path = getattr(item, "heading_path", ()) or ()

        block_type = str(raw_type or "paragraph").strip().lower()
        if block_type == "divider":
            continue

        content = _clean_text(str(raw_content or ""))
        if not content:
            continue

        heading_path = tuple(
            cleaned
            for part in raw_path
            if (cleaned := _clean_text(str(part)))
        )
        block_id = str(raw_id or f"block_{idx}")
        normalized.append(
            _NormalizedBlock(
                block_id=block_id,
                block_type=block_type,
                content=content,
                heading_path=heading_path,
            )
        )
    return normalized


def _split_text(text: str, *, max_len: int, overlap: int) -> list[str]:
    """按标点/换行优先级将长文本切分为不超过 max_len 的片段，支持滑动窗口重叠。"""
    cleaned = _clean_text(text)
    if not cleaned:
        return []
    if len(cleaned) <= max_len:
        return [cleaned]

    effective_overlap = min(max(overlap, 0), max_len - 1)
    pieces: list[str] = []
    length = len(cleaned)
    start = 0

    while start < length:
        end = min(start + max_len, length)
        if end < length:
            cut = _find_split_point(cleaned, start, end)
        else:
            cut = end

        piece = cleaned[start:cut].strip()
        if piece:
            pieces.append(piece)

        if cut >= length:
            break

        next_start = max(cut - effective_overlap, start + 1)
        while next_start < cut and cleaned[next_start].isspace():
            next_start += 1
        start = next_start if next_start > start else cut

    return pieces


def _find_split_point(text: str, start: int, end: int) -> int:
    window_len = end - start
    min_cut = start + max(1, window_len // 3)
    for sep, keep_on_left in _SPLIT_SEPARATORS:
        pos = text.rfind(sep, min_cut, end)
        if pos != -1:
            candidate = pos + len(sep) if keep_on_left else pos
            if candidate > start:
                return candidate
    return end


def _split_code_block(content: str, *, max_len: int, overlap: int) -> list[str]:
    lines = content.splitlines()
    if len(lines) < 3:
        return _split_text(content, max_len=max_len, overlap=overlap)

    open_line = lines[0].strip()
    close_line = lines[-1].strip()
    match = _FENCE_OPEN_RE.match(open_line)
    if not match or close_line != match.group(1):
        return _split_text(content, max_len=max_len, overlap=overlap)

    wrapper_len = len(open_line) + len(close_line) + 2
    inner_budget = max_len - wrapper_len
    if inner_budget < 20:
        return _split_text(content, max_len=max_len, overlap=overlap)

    inner_lines = lines[1:-1]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0

    def flush() -> None:
        nonlocal buf, buf_len
        if buf:
            body = "\n".join(buf).rstrip()
            if body.strip():
                chunks.append(f"{open_line}\n{body}\n{close_line}")
            buf = []
            buf_len = 0

    for line in inner_lines:
        if len(line) > inner_budget:
            flush()
            for part in _split_text(line, max_len=inner_budget, overlap=min(overlap, inner_budget // 4)):
                chunks.append(f"{open_line}\n{part}\n{close_line}")
            continue

        added_len = len(line) if not buf else len(line) + 1
        if buf and buf_len + added_len > inner_budget:
            flush()
        buf.append(line)
        buf_len += len(line) if len(buf) == 1 else len(line) + 1

    flush()
    return chunks or _split_text(content, max_len=max_len, overlap=overlap)


def _split_table_block(content: str, *, max_len: int, overlap: int) -> list[str]:
    lines = [line for line in content.splitlines() if line.strip()]
    if len(lines) < 3 or not lines[0].startswith("|") or not lines[1].startswith("|"):
        return _split_text(content, max_len=max_len, overlap=overlap)

    header = f"{lines[0]}\n{lines[1]}"
    if len(header) + 2 >= max_len:
        return _split_text(content, max_len=max_len, overlap=overlap)

    chunks: list[str] = []
    current_rows: list[str] = []
    current_len = len(header)

    for row in lines[2:]:
        candidate_len = current_len + 1 + len(row)
        if current_rows and candidate_len > max_len:
            chunks.append("\n".join([header, *current_rows]))
            current_rows = []
            current_len = len(header)

        if len(header) + 1 + len(row) > max_len:
            if current_rows:
                chunks.append("\n".join([header, *current_rows]))
                current_rows = []
                current_len = len(header)
            chunks.extend(_split_text(row, max_len=max_len, overlap=overlap))
            continue

        current_rows.append(row)
        current_len += 1 + len(row)

    if current_rows:
        chunks.append("\n".join([header, *current_rows]))
    return chunks


def _extract_tail_overlap(text: str, overlap: int) -> str:
    if overlap <= 0 or not text:
        return ""
    if len(text) <= overlap:
        return text.strip()
    start = len(text) - overlap
    # 尽量在换行或标点之后开始重叠片段，避免截断在词语/句子中间
    for sep, keep_on_left in _SPLIT_SEPARATORS:
        pos = text.find(sep, start)
        if pos != -1 and pos < len(text) - 1:
            candidate_start = pos + len(sep)
            tail = text[candidate_start:].strip()
            if tail:
                return tail
    return text[start:].strip()


def _should_prepend_heading_prefix(body: str, heading_path: tuple[str, ...]) -> bool:
    if not heading_path:
        return False
    if len(heading_path) == 1:
        first_line = body.splitlines()[0].strip() if body else ""
        stripped = first_line.lstrip("#").strip()
        if first_line.startswith("#") and stripped == heading_path[0]:
            return False
    return True


class StructureChunker:
    """基于文档结构块（标题路径 + 块类型）的本地切块器，无 blocks 时回退到纯文本切分。"""

    def __init__(self, config: ChunkingConfig | None = None) -> None:
        self._config = config or ChunkingConfig()

    @classmethod
    def from_env(cls) -> "StructureChunker":
        return cls(ChunkingConfig.from_env())

    @property
    def config(self) -> ChunkingConfig:
        return self._config

    def chunk(
        self,
        *,
        blocks: Sequence[Any] | None = None,
        content: str | None = None,
    ) -> list[DocumentChunk]:
        normalized = _normalize_blocks(blocks)
        if not normalized:
            return self._chunk_plain_content(content or "")

        sections = self._group_sections(normalized)
        results: list[DocumentChunk] = []
        for section in sections:
            for chunk_text, block_ids in self._chunk_section(section):
                cleaned = _clean_text(chunk_text)
                if not cleaned:
                    continue
                results.append(
                    DocumentChunk(
                        index=len(results),
                        content=cleaned,
                        heading_path=section.heading_path,
                        source_block_ids=block_ids,
                    )
                )
        return results

    def _chunk_plain_content(self, content: str) -> list[DocumentChunk]:
        pieces = _split_text(
            content,
            max_len=self._config.chunk_size,
            overlap=self._config.chunk_overlap,
        )
        return [
            DocumentChunk(index=idx, content=piece)
            for idx, piece in enumerate(pieces)
        ]

    @staticmethod
    def _group_sections(blocks: list[_NormalizedBlock]) -> list[_Section]:
        raw_sections: list[_Section] = []
        for block in blocks:
            if (
                not raw_sections
                or raw_sections[-1].heading_path != block.heading_path
                or block.block_type == "heading"
            ):
                raw_sections.append(_Section(heading_path=block.heading_path, blocks=[block]))
            else:
                raw_sections[-1].blocks.append(block)

        # 将“仅包含标题、没有正文”的章节向下并入其直接子章节，避免产出孤立的纯标题分块
        merged: list[_Section] = []
        idx = 0
        while idx < len(raw_sections):
            current = raw_sections[idx]
            if (
                idx + 1 < len(raw_sections)
                and all(b.block_type == "heading" for b in current.blocks)
                and current.heading_path
                and raw_sections[idx + 1].heading_path[: len(current.heading_path)]
                == current.heading_path
            ):
                next_section = raw_sections[idx + 1]
                raw_sections[idx + 1] = _Section(
                    heading_path=next_section.heading_path,
                    blocks=[*current.blocks, *next_section.blocks],
                )
                idx += 1
                continue
            merged.append(current)
            idx += 1
        return merged

    def _chunk_section(self, section: _Section) -> list[tuple[str, tuple[str, ...]]]:
        chunk_size = self._config.chunk_size
        overlap = self._config.chunk_overlap

        prefix = ""
        if self._config.include_heading_path and section.heading_path:
            candidate_prefix = f"[{' > '.join(section.heading_path)}]\n"
            if len(candidate_prefix) <= chunk_size // 2:
                prefix = candidate_prefix

        body_limit = max(1, chunk_size - len(prefix))
        effective_overlap = min(overlap, max(0, body_limit - 1))

        emitted: list[tuple[str, tuple[str, ...]]] = []
        buf_text = ""
        buf_ids: list[str] = []
        last_block_type: str | None = None
        prev_body_for_overlap = ""

        def finalize(body: str, block_ids: list[str]) -> None:
            nonlocal prev_body_for_overlap
            cleaned_body = _clean_text(body)
            if not cleaned_body:
                return
            if prefix and _should_prepend_heading_prefix(cleaned_body, section.heading_path):
                full = f"{prefix}{cleaned_body}"
            else:
                full = cleaned_body
            # 去重保序 block_ids
            unique_ids = tuple(dict.fromkeys(block_ids))
            emitted.append((full, unique_ids))
            prev_body_for_overlap = cleaned_body

        def flush_buf() -> None:
            nonlocal buf_text, buf_ids, last_block_type
            if buf_text:
                finalize(buf_text, buf_ids)
                buf_text = ""
                buf_ids = []
                last_block_type = None

        for block in section.blocks:
            sep = "\n" if last_block_type == "list" and block.block_type == "list" else "\n\n"
            if buf_text and len(buf_text) + len(sep) + len(block.content) <= body_limit:
                buf_text = f"{buf_text}{sep}{block.content}"
                buf_ids.append(block.block_id)
                last_block_type = block.block_type
                continue

            if buf_text:
                flush_buf()

            if len(block.content) <= body_limit:
                # 同一章节内跨 chunk 时，如空间允许携带上一段尾部重叠上下文
                if prev_body_for_overlap and effective_overlap > 0:
                    tail = _extract_tail_overlap(prev_body_for_overlap, effective_overlap)
                    if tail and len(tail) + 2 + len(block.content) <= body_limit:
                        buf_text = f"{tail}\n\n{block.content}"
                        buf_ids = [block.block_id]
                        last_block_type = block.block_type
                        continue
                buf_text = block.content
                buf_ids = [block.block_id]
                last_block_type = block.block_type
                continue

            # 单个块超过 body_limit，按块类型智能切分
            for piece in self._split_oversized_block(
                block,
                max_len=body_limit,
                overlap=effective_overlap,
            ):
                finalize(piece, [block.block_id])

        flush_buf()
        return emitted

    @staticmethod
    def _split_oversized_block(
        block: _NormalizedBlock,
        *,
        max_len: int,
        overlap: int,
    ) -> list[str]:
        if block.block_type == "code":
            return _split_code_block(block.content, max_len=max_len, overlap=overlap)
        if block.block_type == "table":
            return _split_table_block(block.content, max_len=max_len, overlap=overlap)
        return _split_text(block.content, max_len=max_len, overlap=overlap)
