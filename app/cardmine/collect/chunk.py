"""三级确定性密度切分：合集子篇 → 面试轮次 → 密度原子块。"""

import re
from dataclasses import dataclass

from ..ai import AIError
from .clean import SECTION_RE

MAX_INPUT_CHARS = 60_000
MAX_CHUNKS = 50
CHUNK_MAX_ITEMS = 12
CHUNK_MAX_CHARS = 1500
SINGLE_PARA_HARD_CHARS = 2000
OVERLAP_MAX_CHARS = 200

_UNIT_HEADER_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\*\*)?"
    r"(面经\s*\d+|第[一二三四五六七八九十百\d]+篇)"
    r"(?:\*\*)?(?:\s*[:：·\-—]?\s*(.*))?$"
)
_LIST_ITEM_RE = re.compile(
    r"^(?:[-*+]\s+|\d+[.、)]\s*|[（(]\d+[)）]\s*)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。？！?!；;\n])")


class ChunkLimitError(AIError):
    """正文长度或切分块数超过安全上限。"""


@dataclass(frozen=True)
class ExtractChunkSpec:
    chunk_index: int
    unit_no: int
    unit_title: str
    section: str
    overlap_prefix: str
    body: str


def _normalize_section_name(value: str) -> str:
    return "HR面" if value.lower().startswith("hr") else value


def _split_units(text: str) -> list[tuple[int, str, str]]:
    """Level 1：识别合集子篇；至少命中 2 个子篇头才启用合集模式。"""
    lines = text.splitlines()
    matches: list[tuple[int, str]] = []
    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped:
            continue
        match = _UNIT_HEADER_RE.match(stripped)
        if match:
            title = stripped.lstrip("#").strip("* ").strip()[:120]
            matches.append((idx, title))

    if len(matches) < 2:
        return [(0, "", text)]

    units: list[tuple[int, str, str]] = []
    first_idx = matches[0][0]
    preamble = "\n".join(lines[:first_idx]).strip()
    if preamble:
        units.append((0, "", preamble))

    for pos, (start_idx, unit_title) in enumerate(matches):
        end_idx = matches[pos + 1][0] if pos + 1 < len(matches) else len(lines)
        unit_text = "\n".join(lines[start_idx:end_idx]).strip()
        if unit_text:
            units.append((pos + 1, unit_title, unit_text))

    return units or [(0, "", text)]


def _split_unit_sections(unit_text: str) -> list[tuple[str, str]]:
    """Level 2：在子篇内部按轮次标记切分，保留粘性 section 元数据。"""
    current = ""
    buckets: list[tuple[str, list[str]]] = []

    def append_line(sec: str, line: str) -> None:
        if buckets and buckets[-1][0] == sec:
            buckets[-1][1].append(line)
        else:
            buckets.append((sec, [line]))

    for raw_line in unit_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            if buckets:
                buckets[-1][1].append("")
            continue
        match = SECTION_RE.match(stripped)
        if match:
            current = _normalize_section_name(match.group(1))
            rest = match.group(2).strip()
            if rest:
                append_line(current, rest)
            elif not buckets or buckets[-1][0] != current:
                buckets.append((current, []))
            continue
        append_line(current, raw_line.rstrip())

    result: list[tuple[str, str]] = []
    for sec, sec_lines in buckets:
        body = "\n".join(sec_lines).strip()
        if body:
            result.append((sec, body))
    return result


def _split_oversized_block(block: str) -> list[str]:
    """兜底拆分超过 SINGLE_PARA_HARD_CHARS 的超长单段。"""
    if len(block) <= SINGLE_PARA_HARD_CHARS:
        return [block]

    parts: list[str] = []
    current = ""
    pieces = _SENTENCE_SPLIT_RE.split(block)
    for piece in pieces:
        if not piece:
            continue
        if len(piece) > CHUNK_MAX_CHARS:
            if current.strip():
                parts.append(current.strip())
                current = ""
            for start in range(0, len(piece), CHUNK_MAX_CHARS):
                segment = piece[start : start + CHUNK_MAX_CHARS].strip()
                if segment:
                    parts.append(segment)
            continue
        if current and len(current) + len(piece) > CHUNK_MAX_CHARS:
            parts.append(current.strip())
            current = piece
        else:
            current += piece
    if current.strip():
        parts.append(current.strip())
    return parts or [block]


def _parse_atomic_blocks(text: str) -> list[str]:
    """Level 3 前置解析：顶级列表项与其缩进子行绑定为一个原子块。"""
    blocks: list[str] = []
    current_lines: list[str] = []
    in_list_item = False
    prev_ended_question = False

    def flush() -> None:
        nonlocal current_lines, in_list_item, prev_ended_question
        if current_lines:
            merged = "\n".join(current_lines).strip()
            if merged:
                blocks.extend(_split_oversized_block(merged))
        current_lines = []
        in_list_item = False
        prev_ended_question = False

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            flush()
            continue

        is_indented = bool(raw_line) and raw_line[0] in (" ", "\t")
        is_list_start = not is_indented and bool(_LIST_ITEM_RE.match(stripped))

        if is_indented and current_lines:
            current_lines.append(raw_line.rstrip())
            prev_ended_question = stripped.endswith(("?", "？"))
            continue

        if is_list_start:
            flush()
            current_lines = [raw_line.rstrip()]
            in_list_item = True
            prev_ended_question = stripped.endswith(("?", "？"))
            continue

        if in_list_item:
            # 无缩进非列表行：若前一行是独立问句或本行像新问句，则切开，否则视为续行
            if prev_ended_question or stripped.endswith(("?", "？")):
                flush()
                current_lines = [raw_line.rstrip()]
            else:
                current_lines.append(raw_line.rstrip())
            prev_ended_question = stripped.endswith(("?", "？"))
            continue

        # 连续非列表段落：每行如果以问号收尾后换行，视作独立提问行切分，以免无列表符号清单漏切
        if current_lines and prev_ended_question:
            flush()
        current_lines.append(raw_line.rstrip())
        prev_ended_question = stripped.endswith(("?", "？"))

    flush()
    return blocks


def _tail_overlap(blocks: list[str]) -> str:
    if not blocks:
        return ""
    snippet = "\n".join(blocks[-2:]).strip()
    if len(snippet) <= OVERLAP_MAX_CHARS:
        return snippet
    last = blocks[-1].strip()
    if len(last) <= OVERLAP_MAX_CHARS:
        return last
    return last[-OVERLAP_MAX_CHARS:].lstrip()


def build_extract_chunks(text: str) -> list[ExtractChunkSpec]:
    """把面经正文切分为受密度和长度控制的有序切题块。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) > MAX_INPUT_CHARS:
        raise ChunkLimitError(
            f"面经正文超过 {MAX_INPUT_CHARS} 字上限，请拆分后分次导入"
        )

    chunks: list[ExtractChunkSpec] = []
    for unit_no, unit_title, unit_text in _split_units(cleaned):
        sections = _split_unit_sections(unit_text)
        for section, section_body in sections:
            blocks = _parse_atomic_blocks(section_body)
            if not blocks:
                continue

            current_blocks: list[str] = []
            current_chars = 0
            pending_overlap = ""

            for block in blocks:
                block_len = len(block)
                projected_chars = current_chars + (1 if current_blocks else 0) + block_len
                if current_blocks and (
                    len(current_blocks) >= CHUNK_MAX_ITEMS
                    or projected_chars > CHUNK_MAX_CHARS
                ):
                    chunks.append(
                        ExtractChunkSpec(
                            chunk_index=len(chunks),
                            unit_no=unit_no,
                            unit_title=unit_title,
                            section=section,
                            overlap_prefix=pending_overlap,
                            body="\n".join(current_blocks),
                        )
                    )
                    pending_overlap = _tail_overlap(current_blocks)
                    current_blocks = [block]
                    current_chars = block_len
                else:
                    current_blocks.append(block)
                    current_chars = projected_chars

            if current_blocks:
                chunks.append(
                    ExtractChunkSpec(
                        chunk_index=len(chunks),
                        unit_no=unit_no,
                        unit_title=unit_title,
                        section=section,
                        overlap_prefix=pending_overlap,
                        body="\n".join(current_blocks),
                    )
                )

    if len(chunks) > MAX_CHUNKS:
        raise ChunkLimitError(
            f"切分块数超过 {MAX_CHUNKS} 块上限（当前 {len(chunks)} 块），请拆分后分次导入"
        )
    return chunks
