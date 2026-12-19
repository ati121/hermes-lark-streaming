"""CardKit v2.0 — Primitive element builders: panels, footers, helpers."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .budget import card_fits, count_elements, json_size, text_prefix
from .i18n import _T, _i18n, _t
from .md import (
    _RE_LIST_MARKER,
    MAX_MARKDOWN_COMPONENT_TABLES,
    SPACING_TOP_MARGIN,
    _code_block_ranges,
    _downgrade_tables,
    _longest_backtick_run,
    _open_fence_at_end,
)

if TYPE_CHECKING:
    from .history import PanelHistory, PanelView

__all__ = [
    'STREAMING_ELEMENT_ID',
    'ANSWER_ELEMENT_ID',
    'UNIFIED_PANEL_ELEMENT_ID',
    'COLLAPSE_HINT_ELEMENT_ID',
    '_LOADING_ELEMENT_ID',
    '_LOADING_HINT_ELEMENT_ID',
    '_LOADING_IMG_KEY',
    '_IMG_MD_PATTERN',
    '_extract_images_from_markdown',
    '_collapsible_panel',
    '_streaming_element',
    'build_answer_elements',
    '_loading_element',
    '_loading_status_cell',
    '_loading_status_text',
    '_loading_hint_element',
    '_build_tool_step_elements',
    '_build_tool_step_title',
    '_build_reasoning_round_title',
    '_build_tool_step_detail',
    '_build_tool_step_output',
    '_tool_status_info',
    '_format_code_block',
    '_longest_backtick_run',
    '_escape_md',
    '_build_error_panel',
    '_build_background_review_panel',
    '_build_footer_elements',
    'build_preservative_seal_actions',
    '_render_footer_field',
    '_compact',
    '_format_elapsed',
    '_format_speed',
    '_format_ttft',
    '_build_unified_panel_placeholder',
    'build_unified_panel',
    'build_panel_header',
    'build_panel_children',
    '_count_tag_objects',
    '_collapse_hint',
    '_collapse_hint_counts',
    '_collapse_hint_text',
    'enforce_element_limit',
    'limit_streaming_panel',
    '_role_text_size',
    'build_card_text_size_style',
]

_IMG_MD_PATTERN = re.compile(r"!\[([^\]]*)\]\((img_[^)\s]+)\)")
_RE_MULTI_NEWLINE = re.compile(r"\n{3,}")
_RE_MD_SPECIAL = re.compile(r"([`*_{}\[\]<>])")
# Folded-count rows. The panel builder writes the first two forms, the
# element-limit safety net used to write only the third.
_RE_FOLDED_ROUNDS = re.compile(r"(\d+)\s*轮早期推理")
_RE_FOLDED_TOOLS = re.compile(r"(\d+)\s*步早期操作")
_RE_FOLDED_OTHER = re.compile(r"(\d+)\s*项早期内容")
_RE_FOLDED_TOTAL = re.compile(r"(\d+)\s*项已折叠")

def _extract_images_from_markdown(text: str) -> tuple[str, list[dict]]:
    """提取飞书图片为独立 Card 2.0 img 元素，返回 (清理后的文本, img元素列表)."""
    images: list[dict] = []

    def _replace(m: re.Match) -> str:
        alt = m.group(1)
        img_key = m.group(2)
        images.append({
            "tag": "img",
            "img_key": img_key,
            "scale_type": "fit_horizontal",
            "alt": {"tag": "plain_text", "content": alt},
            "corner_radius": "8px",
            "preview": True,
        })
        return ""

    cleaned = _IMG_MD_PATTERN.sub(_replace, text)
    cleaned = _RE_MULTI_NEWLINE.sub("\n\n", cleaned).strip()
    return cleaned, images

STREAMING_ELEMENT_ID = "streaming_content"
ANSWER_ELEMENT_ID = "answer_content"
UNIFIED_PANEL_ELEMENT_ID = "agent_process_panel"
COLLAPSE_HINT_ELEMENT_ID = "panel_collapse_hint"
_LOADING_ELEMENT_ID = "loading_icon"
_LOADING_HINT_ELEMENT_ID = "context_loading_hint"
_LOADING_IMG_KEY = "img_v3_02vb_496bec09-4b43-4773-ad6b-0cdd103cd2bg"

# Horizontal inset for the spinner row. The panel's own rows are indented by
# its 8px padding, so an un-inset spinner icon sits further left than every
# tool icon below it and the column looks broken. Matching that padding keeps
# the spinner mark on the same optical line as the tool marks.
_STATUS_ROW_INSET = "0px 0px 0px 8px"

# Feishu Card 2.0 caps every JSON object carrying a ``tag`` key, at every
# nesting level, at 200. The margin absorbs elements the surrounding card
# assembler adds after the panel (answer, footer, error block).
_FEISHU_ELEMENT_LIMIT = 200
_ELEMENT_LIMIT_MARGIN = 5
_ELEMENT_LIMIT_THRESHOLD = _FEISHU_ELEMENT_LIMIT - _ELEMENT_LIMIT_MARGIN

_TEXT_SIZE_ROLE_ORDER = ("body", "reasoning", "tool", "notice", "footer")


def _role_text_size(
    text_sizes: Mapping[str, Any] | None,
    role: str,
    *,
    default: str | None,
) -> str | None:
    value = (text_sizes or {}).get(role)
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return f"hls_{role}"
    return default


def build_card_text_size_style(
    text_sizes: Mapping[str, Any] | None,
) -> dict[str, dict[str, str]]:
    """Build CardKit device aliases for configured mapping-valued roles."""
    if not isinstance(text_sizes, Mapping):
        return {}
    return {
        f"hls_{role}": dict(value)
        for role in _TEXT_SIZE_ROLE_ORDER
        if isinstance((value := text_sizes.get(role)), Mapping)
    }


def _set_text_size(element: dict[str, Any], text_size: str | None) -> dict[str, Any]:
    if text_size is not None:
        element["text_size"] = text_size
    return element


def _count_tag_objects(obj: Any) -> int:
    """Recursively count JSON objects with tag key. Feishu Card 2.0 caps at 200 elements."""
    return count_elements(obj)


def _collapse_hint(content: str, text_sizes: Mapping[str, Any] | None) -> dict[str, Any]:
    """The panel's "N items folded" row.

    Carries a stable ``element_id`` so enforcement can find it again without
    matching text — a tool result or answer that happens to contain "已折叠"
    used to be mistaken for the hint and overwritten.
    """
    return {
        "tag": "markdown",
        "element_id": COLLAPSE_HINT_ELEMENT_ID,
        "content": content,
        "text_size": _role_text_size(text_sizes, "notice", default="notation"),
    }


def _collapse_hint_counts(hint: dict[str, Any]) -> tuple[int, int, int]:
    """``(rounds, tools, other)`` folded counts from a hint row.

    Accepts both hint formats: the panel builder's
    ``"⚡ 还有 3 轮早期推理、2 步早期操作已折叠"`` and the enforcement row's
    ``"⚡ 还有 5 项已折叠"``. Parsing only the second one meant every later
    enforcement pass reset the counts to zero.

    ``other`` is the composition-unknown bucket: rows dropped by enforcement
    itself, which cannot tell a reasoning block from a tool step.
    """
    content = hint.get("content") if isinstance(hint, dict) else None
    if not isinstance(content, str):
        return 0, 0, 0
    rounds = _RE_FOLDED_ROUNDS.search(content)
    tools = _RE_FOLDED_TOOLS.search(content)
    other = _RE_FOLDED_OTHER.search(content)
    if rounds or tools or other:
        return (
            int(rounds.group(1)) if rounds else 0,
            int(tools.group(1)) if tools else 0,
            int(other.group(1)) if other else 0,
        )
    generic = _RE_FOLDED_TOTAL.search(content)
    return (0, 0, int(generic.group(1))) if generic else (0, 0, 0)


def _collapse_hint_text(rounds: int, tools: int, other: int = 0) -> str:
    """Render folded counts back into the panel hint's wording."""
    parts: list[str] = []
    if rounds > 0:
        parts.append(f"{rounds} 轮早期推理")
    if tools > 0:
        parts.append(f"{tools} 步早期操作")
    if other > 0:
        parts.append(f"{other} 项早期内容")
    if not parts:
        return "⚡ 还有 0 项已折叠"
    return "⚡ 还有 " + "、".join(parts) + "已折叠"


def limit_streaming_panel(panel: dict[str, Any], text_sizes: Mapping[str, Any] | None) -> dict[str, Any]:
    """Reserve room in the same CardKit entity for its growing answer."""
    fits = lambda: card_fits(panel, byte_limit=6_000, element_limit=120)
    if fits():
        return panel
    children = panel["elements"]
    hint = children[0] if children and children[0].get("element_id") == COLLAPSE_HINT_ELEMENT_ID else {}
    rounds, tools, other = _collapse_hint_counts(hint)
    if hint:
        children.pop(0)
    children.insert(0, _collapse_hint(_collapse_hint_text(rounds, tools, other), text_sizes))
    while len(children) > 1 and not fits():
        children.pop(1)
        other += 1
        children[0]["content"] = _collapse_hint_text(rounds, tools, other)
    return panel


def enforce_element_limit(
    card: dict[str, Any],
    *,
    panel_element_id: str = UNIFIED_PANEL_ELEMENT_ID,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Trim a finished card down to Feishu's tag-object budget.

    Only the unified panel is trimmed: the answer and footer carry user-visible
    content that must never be dropped silently. When the card is over budget
    and no panel exists, the card is returned unchanged — the caller decides
    whether to accept the risk or truncate content elsewhere.

    This is the single implementation; ``build_interactive_card_v2`` and the
    CardKit seal/flush paths all route through it so a card cannot be trimmed
    on one path and rejected on another.
    """
    total = _count_tag_objects(card)
    if total <= _ELEMENT_LIMIT_THRESHOLD:
        return card

    body = card.get("body", {})
    elements = body.get("elements", [])
    panel = None
    for elem in elements:
        if elem.get("element_id") == panel_element_id and elem.get("tag") == "collapsible_panel":
            panel = elem
            break
    if panel is None:
        return card

    from .history import navigable

    if navigable(panel):
        # paginate_card will move the answer overflow to another page. Never
        # remove individual components from an already paged timeline.
        return card
    children: list[dict] = panel.get("elements", [])
    if len(children) <= 1:
        return card

    hint_idx = next(
        (i for i, c in enumerate(children) if c.get("element_id") == COLLAPSE_HINT_ELEMENT_ID),
        None,
    )
    if hint_idx is None:
        total += _count_tag_objects([_collapse_hint("", text_sizes)])

    rounds_folded = 0
    tools_folded = 0
    other_folded = 0
    if hint_idx is not None:
        rounds_folded, tools_folded, other_folded = _collapse_hint_counts(children[hint_idx])

    trimmed = 0
    while total > _ELEMENT_LIMIT_THRESHOLD and len(children) > 1:
        # Never drop the hint row itself; it is the record of what is missing.
        remove_idx = 1 if hint_idx == 0 and len(children) > 1 else 0
        if remove_idx == hint_idx:
            remove_idx = 1
        removed = children.pop(remove_idx)
        total -= _count_tag_objects([removed])
        trimmed += 1
        if hint_idx is not None and remove_idx < hint_idx:
            hint_idx -= 1

    if trimmed == 0:
        return card

    # Composition of the trimmed rows is unknown here, so they go into the
    # "other" bucket instead of being added to the tool count.
    hint = _collapse_hint(
        _collapse_hint_text(rounds_folded, tools_folded, other_folded + trimmed),
        text_sizes,
    )
    if hint_idx is not None:
        children[hint_idx] = hint
    else:
        children.insert(0, hint)

    panel["elements"] = children
    return card

def _display_prefix(text: str, *, byte_limit: int) -> str:
    """Bound display labels without changing tool names used by the host."""
    prefix = text_prefix(text, byte_limit=byte_limit - 3)
    return prefix + "…" if prefix != text else text


def _i18n_title(en: str, zh: str, *, color: str = "grey") -> dict:
    """i18n plain_text panel title — the shared shape of every panel header."""
    return {
        "tag": "plain_text",
        "content": en,
        "i18n_content": _i18n(en, zh),
        "text_color": color,
        "text_size": "notation",
    }

def _panel_header(title_el: dict, *, icon_position: str = "right") -> dict:
    """collapsible_panel header with the grey chevron icon."""
    icon_el: dict = {
        "tag": "standard_icon",
        "token": "down-small-ccm_outlined",
        "size": "16px 16px",
    }
    if icon_position == "right":
        icon_el["color"] = "grey"
    return {
        "title": title_el,
        "vertical_align": "center",
        "icon": icon_el,
        "icon_position": icon_position,
        "icon_expanded_angle": -180,
    }

def _collapsible_panel(
    *,
    expanded: bool,
    title_el: dict,
    elements: list[dict],
    vertical_spacing: str = "4px",
    icon_position: str = "right",
) -> dict:
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": _panel_header(title_el, icon_position=icon_position),
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": vertical_spacing,
        "padding": "8px 8px 8px 8px",
        "elements": elements,
    }

def _streaming_element(
    content: str = "",
    *,
    element_id: str = STREAMING_ELEMENT_ID,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict:
    return {
        "tag": "markdown",
        "content": content,
        "text_align": "left",
        "text_size": _role_text_size(text_sizes, "body", default="normal"),
        "margin": "0px 0px 0px 0px",
        "element_id": element_id,
    }

def build_answer_elements(
    content: str,
    *,
    element_id: str = ANSWER_ELEMENT_ID,
    text_sizes: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Use one explicit margin for each top-level paragraph boundary."""
    from .md import split_answer_spacing_blocks

    elements = []
    for index, block in enumerate(split_answer_spacing_blocks(content)):
        element = _streaming_element(
            content=_downgrade_tables(block, limit=MAX_MARKDOWN_COMPONENT_TABLES),
            element_id=element_id if index == 0 else f"{element_id[:14]}_{index}",
            text_sizes=text_sizes,
        )
        if index:
            element["margin"] = SPACING_TOP_MARGIN
        elements.append(element)
    return elements


def _loading_status_text(
    label: tuple[str, str] | None = None,
    *,
    status_key: str | None = None,
    emoji: str | None = None,
    branded: bool = False,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict:
    """Text object beside the spinner.

    ``label`` is the ``(en, zh)`` tool name and wins when a tool is running;
    otherwise ``status_key`` names an entry in ``_T`` (e.g. ``model_thinking``).
    With neither, the row renders blank.

    The tool name carries no verb prefix: the spinner already reads as "in
    progress" and every tool title is itself a verb phrase (读取文件,
    写入文件), so a prefix would be the third thing saying the same word.
    The column gap separates the animation from the label. A ``branded`` row
    omits the emoji because its real artwork sits in the icon slot.

    Stays ``plain_text`` in every state — Feishu rejects a changed ``tag`` on a
    partial update, so the blank and labelled forms must share one tag. That
    also rules out Feishu's animated sticker syntax, which needs ``lark_md``.
    """
    if label:
        en_text, zh_text = label
    elif status_key and status_key in _T:
        en_text, zh_text = _T[status_key]
    else:
        return {"tag": "plain_text", "content": " "}
    is_openviking = status_key == "openviking_recall" or bool(label and label[0].startswith("OpenViking · "))
    mark = f"{emoji} " if emoji and not is_openviking and not branded else ""
    en_text = _display_prefix(f"{mark}{en_text}", byte_limit=192)
    zh_text = _display_prefix(f"{mark}{zh_text}", byte_limit=192)
    text: dict[str, Any] = {
        "tag": "plain_text",
        "content": en_text,
        "i18n_content": _i18n(en_text, zh_text),
        "text_color": "grey",
    }
    return _set_text_size(text, _role_text_size(text_sizes, "notice", default="notation"))

def _loading_status_cell(
    label: tuple[str, str] | None = None,
    *,
    status_key: str | None = None,
    emoji: str | None = None,
    brand: str | None = None,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The right-hand cell of the status row: optional brand mark + label."""
    from ..feishu.branding import brand_icon

    text = _loading_status_text(
        label, status_key=status_key, emoji=emoji, branded=bool(brand),
        text_sizes=text_sizes,
    )
    cell: dict[str, Any] = {"tag": "div", "text": text}
    if brand:
        cell["icon"] = brand_icon(brand)
    return cell


def _loading_element(
    label: tuple[str, str] | None = None,
    *,
    status_key: str | None = None,
    emoji: str | None = None,
    brand: str | None = None,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The status row: loading animation on the left, optional brand mark beside it.

    Always the same shape — a two-column ``column_set``.

    Feishu allows one icon per ``div`` (``icon`` is a single object, there is
    no list form) and ``lark_md`` cannot render images, so an animation and a
    brand mark can only coexist as two elements. The shape must not depend on
    whether a brand is present: ``partial_update_element`` refuses to change an
    element's ``tag``, and a row that flipped between ``div`` and
    ``column_set`` would be rejected the first time a `gh` call started.

    ``_LOADING_ELEMENT_ID`` stays on the outer element, so the seal's delete
    path and the label update both keep addressing one element at one id.
    """
    cell = _loading_status_cell(
        label, status_key=status_key, emoji=emoji, brand=brand,
        text_sizes=text_sizes,
    )
    return {
        "tag": "column_set",
        "element_id": _LOADING_ELEMENT_ID,
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "margin": _STATUS_ROW_INSET,
        "columns": [
            {
                "tag": "column",
                "width": "auto",
                "vertical_align": "center",
                "elements": [{
                    "tag": "div",
                    "icon": {
                        "tag": "custom_icon",
                        "img_key": _LOADING_IMG_KEY,
                    },
                }],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [cell],
            },
        ],
    }

def _loading_hint_element(status_key: str = "loading_context") -> dict:
    """上下文状态占位元素 — 首卡创建后插入，首字即显时删除."""
    if status_key not in (
        "loading_context", "openviking_recall", "image_analyzing", "image_processing",
        "context_compressing", "model_responding", "model_thinking", "model_answering",
        "preparing_tool_generic",
    ):
        status_key = "loading_context"
    from ..feishu.branding import openviking_icon

    return {
        "tag": "div",
        "icon": openviking_icon() if status_key == "openviking_recall" else {
            "tag": "standard_icon",
            "token": "time_outlined",
        },
        "text": {
            "tag": "lark_md",
            "content": _T[status_key][0],
            "i18n_content": _t(status_key),
        },
        "element_id": _LOADING_HINT_ELEMENT_ID,
    }

def _build_unified_panel_placeholder(*, expanded: bool = False) -> dict:
    """Build empty unified panel placeholder for initial streaming card."""
    en_title, zh_title = _T["agent_process"]
    panel = _collapsible_panel(
        expanded=expanded,
        title_el=_i18n_title(en_title, zh_title),
        elements=[{"tag": "markdown", "content": " "}],
    )
    panel["element_id"] = UNIFIED_PANEL_ELEMENT_ID
    return panel

def _panel_title_el(
    *,
    reasoning_rounds: list,
    current_reasoning_text: str,
    tool_steps: list[dict],
    tool_elapsed_ms: float,
    total_elapsed_ms: float,
    show_reasoning: bool,
    active_tool: tuple[str, str] | None,
) -> dict:
    """Title computed from state (rounds/tools/elapsed)."""
    en_title, zh_title = _T["agent_process"]
    en_parts: list[str] = [en_title]
    zh_parts: list[str] = [zh_title]

    has_reasoning = show_reasoning and (
        reasoning_rounds or current_reasoning_text
    )
    num_rounds = len(reasoning_rounds) + (1 if current_reasoning_text else 0)

    if has_reasoning and num_rounds > 0:
        en_rounds, zh_rounds = _T["rounds"]
        en_parts.append(en_rounds.format(num_rounds))
        zh_parts.append(zh_rounds.format(num_rounds))

    if tool_steps:
        en_tools, zh_tools = _T["tools_count"]
        en_parts.append(en_tools.format(len(tool_steps)))
        zh_parts.append(zh_tools.format(len(tool_steps)))

    # The process-panel clock is intentionally tool/request time only. Reasoning
    # is shown as content, not added to the request duration. Omit sub-second
    # values so a freshly started long tool never sits on a misleading "0s".
    if total_elapsed_ms <= 0:
        total_elapsed_ms = tool_elapsed_ms if tool_steps else 0
    if total_elapsed_ms >= 1000 and (has_reasoning or tool_steps):
        elapsed_str = _format_panel_elapsed(total_elapsed_ms)
        en_parts.append(elapsed_str)
        zh_parts.append(elapsed_str)

    # Fallback slot for the spinner label — used when Feishu rejects a partial
    # update of the loading div's text (see UnifiedControllerMixin).
    if active_tool:
        en_tpl, zh_tpl = _T["calling_tool"]
        en_parts.append(en_tpl.format(active_tool[0]))
        zh_parts.append(zh_tpl.format(active_tool[1]))

    return _i18n_title(
        _display_prefix(" · ".join(en_parts), byte_limit=512),
        _display_prefix(" · ".join(zh_parts), byte_limit=512),
    )

def build_panel_header(*, reasoning_rounds: list, current_reasoning_text: str = "", tool_steps: list[dict], tool_elapsed_ms: float = 0, total_elapsed_ms: float = 0, show_reasoning: bool = True, active_tool: tuple[str, str] | None = None) -> dict:
    """Build header dict for unified panel. Title computed from state (rounds/tools/elapsed)."""
    return _panel_header(_panel_title_el(
        reasoning_rounds=reasoning_rounds,
        current_reasoning_text=current_reasoning_text,
        tool_steps=tool_steps,
        tool_elapsed_ms=tool_elapsed_ms,
        total_elapsed_ms=total_elapsed_ms,
        show_reasoning=show_reasoning,
        active_tool=active_tool,
    ))

_REASONING_DISPLAY_LIMIT = 2000  # 单条推理文本最大显示字数

def _reasoning_prefix(text: str, limit: int, *, by_bytes: bool = False, suffix: str = "\n…") -> str:
    """Fit a reasoning fragment, keeping the truncation notice outside any fence."""
    measure = json_size if by_bytes else len
    prefix = text_prefix(text, byte_limit=limit) if by_bytes else text[:limit]
    # Recheck the opener after shortening: the cut may have moved before it.
    while prefix:
        opener = _open_fence_at_end(prefix)
        close = ""
        if opener:
            run = opener[:len(opener) - len(opener.lstrip(opener[0]))]
            close = f"\n{run}"
        result = prefix + close + (suffix if prefix != text else "")
        excess = measure(result) - limit
        if excess <= 0:
            return result
        prefix = prefix[:max(0, len(prefix) - excess)]
    return suffix if text else ""


def _truncate_reasoning(text: str) -> str:
    """截断过长推理文本至 _REASONING_DISPLAY_LIMIT."""
    suffix = f"\n\n... (已截断，共 {len(text)} 字)"
    return _reasoning_prefix(text, _REASONING_DISPLAY_LIMIT, suffix=suffix)

# ── 思考过程固定面板顶部（老大 2026-09-20 定制）─────────────────────────
# 只有一个按钮：🫧 思考过程（标题做进按钮里）
_PINNED_REASONING_TITLE = "🫧 思考过程"
# 生成中自动展示的最新思考：按显示宽度算 2 行（中文/全角算 2，英文/数字算 1）
# 桌面飞书一行约 105 格、手机窄一些 → 200 格 ≈ 桌面 2 行
REASONING_PREVIEW_CELLS = 200
# 点按钮展开后的上限：超过就截断并标注总字数。
# 飞书消息卡片整卡有约 30KB 的体积上限，1 万个中文字 JSON 序列化后就已经
# 顶到这个数，再叠上正文和工具面板必然被拒（表现为按钮点了没反应）。
# 5000 先用着，再撞限再往下调或改成按字节预算截。
REASONING_EXPANDED_LIMIT = 5000
# 卡片头部那块思考区域的 element_id（整卡替换时要先摘掉）
_REASONING_REGION_IDS = ("rsn_row", "rsn_title", "rsn_toggle", "rsn_more", "rsn_body")


def _compact_reasoning(text: str) -> str:
    """Fold short prose lines, not Markdown structure or literal code."""
    blocks: list[str] = []
    prose: list[str] = []

    def flush() -> None:
        if prose:
            blocks.append(" ".join(prose))
            prose.clear()

    cursor = 0
    for start, end in [*_code_block_ranges(text), (len(text), len(text))]:
        for line in text[cursor:start].splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if _RE_LIST_MARKER.match(line) or stripped.startswith(("#", ">")) or "|" in line:
                flush()
                blocks.append(line.rstrip())
            else:
                prose.append(stripped)
        flush()
        if start < end:
            blocks.append(text[start:end])
        cursor = end
    return "\n".join(blocks)


def _flatten_reasoning_lines(text: str) -> str:
    """把模型自己拆的碎行折成一整段（老大 2026-09-22）。

    有些模型的思考是一行一个短句（`（输出 tool call）` 都能单独占一行），
    按显示宽度取预览时会变成十几行碎句。这里把硬换行折成空格，
    同样的 200 格宽度就从「十几行碎句」变回稳定的 2 行。
    """
    return re.sub(r"\s*\n+\s*", " ", text).strip()


def pinned_reasoning_full_text(reasoning_rounds: list, current_reasoning_text: str = "") -> str:
    # Keep the snapshot lossless: folding the preview must not strip code indentation.
    parts = [r.text for r in reasoning_rounds if getattr(r, "text", "").strip()]
    if current_reasoning_text and current_reasoning_text.strip():
        parts.append(current_reasoning_text)
    return "\n".join(parts)


def _char_cells(ch: str) -> int:
    """显示宽度：全角/宽字符算 2，其他算 1。"""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_cells(text: str, cap: int | None = None) -> int:
    """显示宽度和。给了 cap 就在超过 cap 时提前停（只用于"是否超宽"判断）。"""
    if text.isascii():
        return len(text)
    total = 0
    for ch in text:
        total += _char_cells(ch)
        if cap is not None and total > cap:
            return total
    return total


_SENTENCE_END_CHARS = "。！？；!?;"


def _align_preview_start(text: str, start: int) -> int:
    """别从半行/半句/半个单词开始。"""
    limit = min(len(text), start + 24)
    nl_pos = text.find("\n", start, limit)
    if nl_pos != -1:
        return nl_pos + 1
    for i in range(start, limit):
        if text[i] in _SENTENCE_END_CHARS:
            return i + 1
    # 折平后的空格就是模型原来的换行处，这样能对齐到整行/整词
    sp = text.find(" ", start, limit)
    if sp != -1:
        return sp + 1
    return start


def pinned_reasoning_preview_text(full: str, cells: int = REASONING_PREVIEW_CELLS) -> str:
    """生成中自动显示：最新思考的末尾约 2 行（按显示宽度算，尽量填满）。

    先折平模型自己的硬换行（老大 2026-09-22）——碎行模型按宽度取尾巴会
    变成十几行；折平后同样 200 格，稳定占满 2 行。
    """
    # A one-line tail cannot carry a balanced multiline code fence.
    text = _flatten_reasoning_lines(re.sub(r"`{3,}|~{3,}", " ", full or ""))
    if not text:
        return ""
    if _display_cells(text, cap=cells) <= cells:
        return text
    total = 0
    start = 0
    for i in range(len(text) - 1, -1, -1):
        total += _char_cells(text[i])
        if total > cells:
            start = i + 1
            break
    start = _align_preview_start(text, start)
    return "…" + text[start:].strip()


def pinned_reasoning_expanded_text(full: str) -> str:
    """展开时仅折平普通碎行，保留代码块、列表和表格。"""
    text = _compact_reasoning(full or "")
    suffix = f"\n\n... (已截断，共 {len(text)} 字)"
    if len(text) > REASONING_EXPANDED_LIMIT:
        return _reasoning_prefix(text, REASONING_EXPANDED_LIMIT, suffix="") + suffix
    return _reasoning_prefix(text, REASONING_EXPANDED_LIMIT, suffix=suffix)


def pinned_reasoning_title_element(expanded: bool) -> dict:
    """唯一的那个按钮：点它展开/收起。"""
    return {
        "tag": "button",
        "element_id": "rsn_toggle",
        "text": {"tag": "plain_text", "content": _PINNED_REASONING_TITLE},
        "type": "default",
        "size": "small",
        "behaviors": [{"type": "callback", "value": {
            "hls_action": "reasoning_toggle",
            "expanded": (not expanded),
        }}],
    }


def _pinned_reasoning_body_element(content: str, size: str) -> dict:
    return {
        "tag": "markdown",
        "element_id": "rsn_body",
        "margin": "0px",
        "content": content,
        "text_size": size,
    }


def _element_ids(el) -> set:
    ids: set = set()
    if not isinstance(el, dict):
        return ids
    eid = el.get("element_id")
    if isinstance(eid, str):
        ids.add(eid)
    for col in el.get("columns") or []:
        ids |= _element_ids(col)
    for sub in el.get("elements") or []:
        ids |= _element_ids(sub)
    return ids


def strip_reasoning_region(elements: list) -> list:
    """摘掉卡片头部那块思考区域（整卡替换时用，结构变了也能换）。"""
    i = 0
    while i < len(elements) and (_element_ids(elements[i]) & set(_REASONING_REGION_IDS)):
        i += 1
    return list(elements[i:])


def build_pinned_reasoning_elements_from_text(
    full: str,
    *,
    text_sizes: Mapping[str, Any] | None = None,
    expanded: bool = False,
    preview: bool = True,
) -> list[dict]:
    """思考块（老大 2026-09-20 定的行为）：
    - 生成中：按钮 + 最新 2 行思考（自动刷新）
    - 正文输出完：只留按钮（自动隐藏）
    - 点按钮：展开到 REASONING_EXPANDED_LIMIT，再点收回
    """
    if not full or not full.strip():
        return []
    size = _role_text_size(text_sizes, "reasoning", default="notation")
    out = [pinned_reasoning_title_element(bool(expanded))]
    if expanded:
        out.append(_pinned_reasoning_body_element(pinned_reasoning_expanded_text(full), size))
    elif preview and (tail := pinned_reasoning_preview_text(full)):
        out.append(_pinned_reasoning_body_element(tail, size))
    return out


def build_pinned_reasoning_refresh(full: str, *, expanded: bool, text_sizes=None) -> list[dict]:
    """CardKit 实体卡兜底：只做元素级字段刷新。"""
    size = _role_text_size(text_sizes, "reasoning", default="notation")
    out = [pinned_reasoning_title_element(bool(expanded))]
    if expanded:
        out.append(_pinned_reasoning_body_element(pinned_reasoning_expanded_text(full), size))
    return out


def build_panel_children(
    *,
    reasoning_rounds: list,
    current_reasoning_text: str = "",
    tool_steps: list[dict],
    show_reasoning: bool = True,
    panel_events: list[tuple[str, int]] | None = None,
    max_tool_steps: int = 20,
    max_reasoning_rounds: int = 20,
    text_sizes: Mapping[str, Any] | None = None,
) -> list[dict]:
    """Build child elements for unified panel body. Renders chronologically (panel_events)
    or sequentially (fallback). Trims to max_* limits (Feishu 200-element cap)."""
    trimmed_rounds = 0
    trimmed_tools = 0

    if len(reasoning_rounds) > max_reasoning_rounds:
        trimmed_rounds = len(reasoning_rounds) - max_reasoning_rounds
        reasoning_rounds = reasoning_rounds[-max_reasoning_rounds:]

    if len(tool_steps) > max_tool_steps:
        trimmed_tools = len(tool_steps) - max_tool_steps
        tool_steps = tool_steps[-max_tool_steps:]

    num_rounds = len(reasoning_rounds) + (1 if current_reasoning_text else 0)

    # Filter panel_events to match trimmed items (offset mapping).
    if panel_events and (trimmed_rounds > 0 or trimmed_tools > 0):
        round_offset = trimmed_rounds
        tool_offset = trimmed_tools
        filtered_events: list[tuple[str, int]] = []
        for kind, idx in panel_events:
            if kind == "reasoning":
                if idx >= round_offset:
                    filtered_events.append((kind, idx - round_offset))
            elif kind == "tool":
                if idx >= tool_offset:
                    filtered_events.append((kind, idx - tool_offset))
        panel_events = filtered_events if filtered_events else None

    children: list[dict] = []

    if trimmed_rounds > 0 or trimmed_tools > 0:
        children.append(_collapse_hint(
            _collapse_hint_text(trimmed_rounds, trimmed_tools),
            text_sizes,
        ))

    if panel_events:
        rendered_tools: set[int] = set()
        for kind, idx in panel_events:
            if kind == "reasoning" and show_reasoning and idx < len(reasoning_rounds):
                round_ = reasoning_rounds[idx]
                children.append(_build_reasoning_round_title(
                    round_.index, round_.elapsed_ms, finalized=True,
                    text_sizes=text_sizes,
                ))
                if round_.text.strip():
                    children.append(_reasoning_body_element(round_.text, text_sizes))
            elif kind == "tool" and idx < len(tool_steps):
                if idx not in rendered_tools:
                    step = tool_steps[idx]
                    children.extend(_build_tool_step_elements(
                        step, text_sizes=text_sizes,
                    ))
                    rendered_tools.add(idx)

        # In-progress reasoning.
        if current_reasoning_text and show_reasoning:
            in_progress_idx = num_rounds  # 1-based
            children.append(_build_reasoning_round_title(
                in_progress_idx, 0, finalized=False, text_sizes=text_sizes,
            ))
            if current_reasoning_text.strip():
                children.append(_reasoning_body_element(current_reasoning_text, text_sizes))

        # Remaining tool steps not in panel_events.
        for i, step in enumerate(tool_steps):
            if i not in rendered_tools:
                children.extend(_build_tool_step_elements(
                    step, text_sizes=text_sizes,
                ))

    else:
        # No timeline, render sequentially.
        has_reasoning = show_reasoning and (
            reasoning_rounds or current_reasoning_text
        )
        if has_reasoning:
            for round_ in reasoning_rounds:
                children.append(_build_reasoning_round_title(
                    round_.index, round_.elapsed_ms, finalized=True,
                    text_sizes=text_sizes,
                ))
                if round_.text.strip():
                    children.append(_reasoning_body_element(round_.text, text_sizes))

            # In-progress reasoning.
            if current_reasoning_text:
                in_progress_idx = num_rounds
                children.append(_build_reasoning_round_title(
                    in_progress_idx, 0, finalized=False, text_sizes=text_sizes,
                ))
                if current_reasoning_text.strip():
                    children.append(_reasoning_body_element(current_reasoning_text, text_sizes))

        # Tool steps.
        for step in tool_steps:
            children.extend(_build_tool_step_elements(
                step, text_sizes=text_sizes,
            ))

    if not children:
        children.append({"tag": "markdown", "content": " "})

    return children

def build_unified_panel(
    *,
    reasoning_rounds: list,
    current_reasoning_text: str = "",
    tool_steps: list[dict],
    tool_elapsed_ms: float = 0,
    total_elapsed_ms: float = 0,
    show_reasoning: bool = True,
    expanded: bool = False,
    element_id: str | None = None,
    panel_events: list[tuple[str, int]] | None = None,
    max_tool_steps: int = 20,
    max_reasoning_rounds: int = 20,
    text_sizes: Mapping[str, Any] | None = None,
    active_tool: tuple[str, str] | None = None,
    history: PanelHistory | None = None,
    view: PanelView | None = None,
) -> dict:
    """Only callback-enabled cards can page through the retained timeline."""
    children = [] if history is not None else build_panel_children(
        reasoning_rounds=reasoning_rounds,
        current_reasoning_text=current_reasoning_text,
        tool_steps=tool_steps,
        show_reasoning=show_reasoning,
        panel_events=panel_events,
        max_tool_steps=max_tool_steps,
        max_reasoning_rounds=max_reasoning_rounds,
        text_sizes=text_sizes,
    )
    panel = _collapsible_panel(
        expanded=expanded,
        title_el=_panel_title_el(
            reasoning_rounds=reasoning_rounds,
            current_reasoning_text=current_reasoning_text,
            tool_steps=tool_steps,
            tool_elapsed_ms=tool_elapsed_ms,
            total_elapsed_ms=total_elapsed_ms,
            show_reasoning=show_reasoning,
            active_tool=active_tool,
        ),
        elements=children,
    )
    panel["element_id"] = element_id or UNIFIED_PANEL_ELEMENT_ID
    return history.render(panel, view) if history is not None else panel

def _build_tool_step_elements(
    step: dict,
    *,
    text_sizes: Mapping[str, Any] | None = None,
) -> list[dict]:
    elements: list[dict] = [_build_tool_step_title(step, text_sizes=text_sizes)]
    detail = _build_tool_step_detail(step, text_sizes=text_sizes)
    if detail:
        elements.append(detail)
    output = _build_tool_step_output(step, text_sizes=text_sizes)
    if output:
        elements.append(output)
    return elements

def _build_tool_step_title(
    step: dict,
    *,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict:
    status = step.get("status", "running")
    title = step.get("title", step.get("name", "tool"))
    title_zh = step.get("title_zh") or title
    color = _tool_status_info(status)
    # The mark is the tool's emoji, in the text rather than in the div's icon
    # slot: Feishu's standard_icon tokens are monochrome line art, so a row
    # built from one is grey whatever token is chosen. Emoji carry their own
    # colour. It sits *outside* the bold run on purpose — Feishu drops a bold
    # span that mixes emoji or punctuation into it.
    from ..feishu.branding import brand_icon, openviking_icon

    is_openviking = str(step.get("name", "")).startswith("viking_")
    brand = None if is_openviking else step.get("brand")
    mark = "" if is_openviking or brand else step.get("emoji") or ""
    prefix = f"{mark} " if mark else ""
    content = f"{prefix}<font color='{color}'>**{_escape_md(title)}**</font>"
    text: dict[str, Any] = {
        "tag": "lark_md",
        "content": content,
        "text_size": _role_text_size(text_sizes, "tool", default="notation"),
    }
    if title_zh != title:
        zh_content = f"{prefix}<font color='{color}'>**{_escape_md(title_zh)}**</font>"
        text["i18n_content"] = _i18n(content, zh_content)
    icon = openviking_icon() if is_openviking else (brand_icon(brand) if brand else None)
    return {
        "tag": "div",
        "text": text,
        **({"icon": icon} if icon else {}),
    }

def _reasoning_body_element(text: str, text_sizes: Mapping[str, Any] | None = None) -> dict:
    """Indented reasoning body under a round title (markdown supports fenced code/lists)."""
    return {
        "tag": "markdown",
        "margin": "0px 0px 0px 22px",
        "content": _truncate_reasoning(text),
        "text_size": _role_text_size(
            text_sizes, "reasoning", default="notation",
        ),
    }

def _build_reasoning_round_title(
    round_index: int,
    elapsed_ms: float,
    finalized: bool,
    failed: bool = False,
    *,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict:
    """构建推理轮次标题 div. Colors: 进行中 orange-300, 已完成 green, 失败 red."""
    if failed:
        color = "red"
    elif finalized:
        color = "green"
    else:
        color = "orange-300"

    _, zh_label = _T["round_n"]
    text = zh_label.format(round_index)  # 用中文格式
    elapsed = _format_elapsed(elapsed_ms) if elapsed_ms > 0 else ""
    if elapsed:
        text += f" · {elapsed}"

    content = f"<font color='{color}'>**{text}**</font>"
    return {
        "tag": "div",
        "icon": {
            "tag": "standard_icon",
            "token": "robot-add_outlined",
            "color": "grey",
        },
        "text": {
            "tag": "lark_md",
            "content": content,
            "text_size": _role_text_size(text_sizes, "reasoning", default="notation"),
        },
    }

def _build_tool_step_detail(
    step: dict,
    *,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict | None:
    detail = step.get("detail", "").strip()
    if not detail:
        return None
    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "plain_text",
            "content": detail,
            "text_color": "grey",
            "text_size": _role_text_size(text_sizes, "tool", default="notation"),
        },
    }

def _build_tool_step_output(
    step: dict,
    *,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict | None:
    error_block = step.get("error_block")
    result_block = step.get("result_block")
    tool_text_size = _role_text_size(text_sizes, "tool", default="notation")

    if error_block:
        fenced = error_block.get("fenced") or _format_code_block(
            error_block.get("content", ""), error_block.get("language", "text")
        )
        panel = _collapsible_panel(
            expanded=False,
            title_el={
                "tag": "plain_text",
                "content": "Error",
                "text_color": "red",
                "text_size": tool_text_size,
            },
            elements=[{
                "tag": "markdown",
                "content": fenced,
                "text_size": tool_text_size,
            }],
        )
        panel["margin"] = "0px 0px 0px 22px"
        panel["padding"] = "4px 8px 4px 8px"
        return panel

    if result_block:
        fenced = result_block.get("fenced") or _format_code_block(
            result_block.get("content", ""), result_block.get("language", "json")
        )
        return {
            "tag": "markdown",
            "margin": "0px 0px 0px 22px",
            "content": f"**Result**\n{fenced}",
            "text_size": tool_text_size,
        }

    return None

def _tool_status_info(status: str) -> str:
    return {
        "running": "orange-300",
        "pending": "orange-300",
        "success": "green",
        "error": "red",
    }.get(status, "grey")

def _format_code_block(content: str, language: str) -> str:
    normalized = content.replace("\r\n", "\n").strip()
    fence = "`" * max(3, _longest_backtick_run(normalized) + 1)
    return f"{fence}{language}\n{normalized}\n{fence}"

def _escape_md(value: str) -> str:
    return _RE_MD_SPECIAL.sub(r"\\\1", value.replace("\\", "\\\\"))

def _build_error_panel(
    error_message: str,
    *,
    is_aborted: bool = False,
    expanded: bool = False,
    card_trace_id: str = "",
    text_sizes: Mapping[str, Any] | None = None,
) -> dict:
    """Build collapsible error/interrupt panel. Error: red border. Interrupt: orange."""
    if is_aborted:
        en_label, zh_label = _T["interrupt_panel"]
        border_color = "orange"
        body_content = error_message
        body_i18n = None  # 中断消息无需 i18n
    else:
        en_label, zh_label = _T["error_panel"]
        border_color = "red"
        friendly_en = "AI encountered an error while replying. Please try again."
        friendly_zh = "AI 回复时出现错误，请重试。"
        if card_trace_id:
            friendly_en += f"\n\nDebug ID: `{card_trace_id}`"
            friendly_zh += f"\n\n调试 ID: `{card_trace_id}`"
            friendly_en += "\n\nIf this keeps happening, report the Debug ID to the developer."
            friendly_zh += "\n\n如果反复出错，请把调试 ID 反馈给开发者。"

        tech_detail = error_message.strip() if error_message else ""
        if tech_detail:
            # The detail can itself contain ``` — fence it with a longer run.
            detail_block = _format_code_block(tech_detail, "")
            body_content = f"{friendly_zh}\n\n---\n**技术详情**\n{detail_block}"
            body_content_en = f"{friendly_en}\n\n---\n**Technical Details**\n{detail_block}"
            body_i18n = _i18n(body_content_en, body_content)
        else:
            body_content = friendly_zh
            body_i18n = _i18n(friendly_en, friendly_zh)

    markdown_el: dict[str, Any] = {
        "tag": "markdown",
        "content": body_content,
        "text_size": _role_text_size(text_sizes, "notice", default="notation"),
    }
    if body_i18n is not None:
        markdown_el["i18n_content"] = body_i18n

    panel = _collapsible_panel(
        expanded=expanded,
        title_el=_i18n_title(en_label, zh_label, color="red" if not is_aborted else "orange"),
        elements=[markdown_el],
        vertical_spacing="8px",
    )
    panel["border"]["color"] = border_color
    return panel

def _build_background_review_panel(
    messages: list[str],
    *,
    expanded: bool = True,
    element_id: str | None = None,
    text_sizes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建后台审查进度面板."""
    en_title, zh_title = _T["bg_review_panel"]
    children: list[dict] = []
    for msg in messages:
        children.append(_set_text_size(
            {"tag": "markdown", "content": msg},
            _role_text_size(text_sizes, "notice", default=None),
        ))
    if not messages:
        children.append({"tag": "markdown", "content": " "})
    panel = _collapsible_panel(
        expanded=expanded,
        title_el=_i18n_title(en_title, zh_title),
        elements=children,
    )
    if element_id:
        panel["element_id"] = element_id
    return panel

def _build_footer_elements(
    footer_data: dict | None,
    is_error: bool = False,
    is_aborted: bool = False,
    fields: list[list[str]] | None = None,
    show_label: bool = False,
    text_sizes: Mapping[str, Any] | None = None,
) -> list[dict]:
    if fields is None:
        fields = [["status", "elapsed", "context", "model"]]

    data = footer_data or {}
    has_explicit_ttft = any("ttft" in row for row in fields)
    render_data = {**data, "_ttft_explicit": True} if has_explicit_ttft else data
    en_lines: list[str] = []
    zh_lines: list[str] = []
    for row in fields:
        en_parts: list[str] = []
        zh_parts: list[str] = []
        for field in row:
            en, zh = _render_footer_field(field, render_data, is_error, is_aborted, show_label)
            if en:
                en_parts.append(en)
                if zh:
                    zh_parts.append(zh)
        if en_parts:
            en_lines.append(" · ".join(en_parts))
            zh_lines.append(" · ".join(zh_parts))

    if not en_lines:
        return []

    en_content = "\n".join(en_lines)
    zh_content = "\n".join(zh_lines)
    if is_error:
        en_content = f"<font color='red'>{en_content}</font>"
        zh_content = f"<font color='red'>{zh_content}</font>"

    return [
        {"tag": "hr"},
        {
            "tag": "markdown",
            "content": en_content,
            "i18n_content": _i18n(en_content, zh_content),
            "text_size": _role_text_size(text_sizes, "footer", default="notation"),
        },
    ]

def build_preservative_seal_actions(
    *,
    partial: bool = False,
    footer_data: dict | None = None,
    is_error: bool = False,
    is_aborted: bool = False,
    error_message: str = "",
    footer_fields: list[list[str]] | None = None,
    footer_show_label: bool = False,
    existing_elements: set[str] | None = None,
    card_trace_id: str = "",
    text_sizes: Mapping[str, Any] | None = None,
) -> list[dict]:
    """构建保留式封卡 batch_update actions. Inserts error panel + footer via insert_before
    loading_icon, then deletes loading_hint + loading_icon. existing_elements filters deletes."""
    actions: list[dict] = []

    def _elem_exists(eid: str) -> bool:
        return existing_elements is None or eid in existing_elements

    def _insert_before(elements: list[dict]) -> dict:
        return {
            "action": "add_elements",
            "params": {
                "type": "insert_before",
                "target_element_id": _LOADING_ELEMENT_ID,
                "elements": elements,
            },
        }

    def _delete(eid: str) -> dict:
        return {
            "action": "delete_elements",
            "params": {"element_ids": [eid]},
        }

    # Error/interrupt panel.
    if error_message:
        actions.append(_insert_before([_build_error_panel(
            error_message, is_aborted=is_aborted, expanded=False,
            card_trace_id=card_trace_id,
            text_sizes=text_sizes,
        )]))

    # Background review panel.
    bg_review_messages = footer_data.get("bg_review_messages") if footer_data else None
    if bg_review_messages:
        actions.append(_insert_before([_build_background_review_panel(
            bg_review_messages,
            expanded=True,
            text_sizes=text_sizes,
        )]))

    # Partial indicator or footer.
    if partial:
        en_text, zh_text = _T["partial_continues"]
        partial_notice = _set_text_size(
            {
                "tag": "markdown",
                "content": f"▸ {en_text} ↩",
                "i18n_content": _i18n(f"▸ {en_text} ↩", f"▸ {zh_text} ↩"),
            },
            _role_text_size(text_sizes, "notice", default=None),
        )
        actions.append(_insert_before([
            {"tag": "hr"},
            partial_notice,
        ]))
    else:
        footer_elements = _build_footer_elements(
            footer_data,
            is_error=is_error,
            is_aborted=is_aborted,
            fields=footer_fields,
            show_label=footer_show_label,
            text_sizes=text_sizes,
        )
        if footer_elements:
            actions.append(_insert_before(footer_elements))

    # Delete loading hint (may remain if sealed before answer arrived).
    if _elem_exists(_LOADING_HINT_ELEMENT_ID):
        actions.append(_delete(_LOADING_HINT_ELEMENT_ID))

    # Delete loading icon.
    if _elem_exists(_LOADING_ELEMENT_ID):
        actions.append(_delete(_LOADING_ELEMENT_ID))

    return actions

def _labelled(key: str, val: str, show_label: bool) -> tuple[str, str]:
    """Footer value with/without its i18n label prefix."""
    en_tpl, zh_tpl = _T[key]
    if show_label:
        return en_tpl.format(val), zh_tpl.format(val)
    return val, val

def _render_footer_field(
    name: str,
    data: dict,
    is_error: bool,
    is_aborted: bool,
    show_label: bool,
) -> tuple[str | None, str | None]:
    if name == "status":
        if is_error:
            return _T["status_error"]
        if is_aborted:
            return _T["status_stopped"]
        return _T["status_completed"]

    if name == "elapsed":
        duration = data.get("duration", 0)
        if isinstance(duration, (int, float)) and duration > 0:
            return _labelled("elapsed", _format_elapsed(duration * 1000), show_label)
        return None, None

    if name == "speed":
        val = _format_speed(
            data.get("speed_output_tokens", 0) or 0,
            data.get("speed_request_seconds", 0) or 0,
        )
        ttft_val = (
            None
            if data.get("_ttft_explicit")
            else _format_ttft(
                data.get("speed_ttft_seconds", 0) or 0,
                data.get("speed_ttft_requests", 0) or 0,
            )
        )
        if val and ttft_val:
            en_speed, zh_speed = _labelled("speed", val, show_label)
            return f"{ttft_val} · {en_speed}", f"{ttft_val} · {zh_speed}"
        if val:
            return _labelled("speed", val, show_label)
        if ttft_val:
            return ttft_val, ttft_val
        return None, None

    if name == "ttft":
        ttft_val = _format_ttft(
            data.get("speed_ttft_seconds", 0) or 0,
            data.get("speed_ttft_requests", 0) or 0,
        )
        if ttft_val:
            return ttft_val, ttft_val
        return None, None

    if name == "model":
        v = data.get("model") or None
        if v:
            v = v.rsplit("/", 1)[-1]
        return v, v

    if name == "tokens":
        input_t = data.get("input_tokens", 0) or 0
        output_t = data.get("output_tokens", 0) or 0
        reasoning_t = data.get("reasoning_tokens", 0) or 0
        if input_t or output_t:
            v = f"↑ {_compact(input_t)} ↓ {_compact(output_t)}"
            if reasoning_t:
                v += f" 💭 {_compact(reasoning_t)}"
            return v, v
        return None, None

    if name == "context":
        used = data.get("context_used", 0) or 0
        max_c = data.get("context_max", 0) or 0
        if max_c:
            pct = int(used / max_c * 100)
            return _labelled("context", f"{_compact(used)}/{_compact(max_c)} ({pct}%)", show_label)
        return None, None

    if name == "api_calls":
        # A queued continuation can return only its final run's count.
        v = (
            data.get("speed_api_requests", 0)
            or data.get("speed_total_requests", 0)
            or data.get("api_calls", 0)
            or 0
        )
        if v:
            en_val, zh_val = _T["api_calls"]
            return f"{en_val} {v}", f"{zh_val} {v}"
        return None, None

    if name == "history_offset":
        v = data.get("history_offset", 0) or 0
        if v:
            en_val, zh_val = _T["history_offset"]
            if show_label:
                return f"{en_val} {v}", f"{zh_val} {v}"
            return str(v), str(v)
        return None, None

    if name == "compression_exhausted":
        v = data.get("compression_exhausted", False)
        if v:
            en_val, zh_val = _T["compression_exhausted"]
            return en_val, zh_val
        return None, None

    if name == "cache":
        cache_read = data.get("cache_read_tokens", 0) or 0
        input_total = data.get("input_tokens", 0) or 0
        if cache_read and input_total:
            hit_pct = int(cache_read / input_total * 100)
            v = f"{_compact(cache_read)}/{_compact(input_total)} ({hit_pct}%)"
            return _labelled("cache", v, show_label)
        return None, None

    if name == "cost":
        cost_usd = data.get("estimated_cost_usd", 0) or 0
        cost_status = data.get("cost_status", "unknown")
        if cost_status == "included":
            return _T["cost_included"]
        if cost_status in ("actual", "estimated") and cost_usd:
            if cost_usd < 0.01:
                val = f"${cost_usd:.4f}"
            elif cost_usd < 1:
                val = f"${cost_usd:.3f}"
            else:
                val = f"${cost_usd:.2f}"
            key = "cost_actual" if cost_status == "actual" else "cost_estimated"
            en_val, zh_val = _T[key]
            if show_label:
                return f"Cost {en_val.format(val.lstrip('$'))}", f"费用 {zh_val.format(val.lstrip('$'))}"
            return en_val.format(val.lstrip('$')), zh_val.format(val.lstrip('$'))
        return None, None

    return None, None

def _compact(n: int) -> str:
    if n >= 1_000_000:
        m = n / 1_000_000
        return f"{int(m)}M" if m >= 100 else f"{m:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)

def _format_elapsed(ms: float) -> str:
    seconds = ms / 1000
    return f"{seconds:.1f}s" if seconds < 60 else f"{int(seconds // 60)}m {int(seconds % 60)}s"


def _format_panel_elapsed(ms: float) -> str:
    """Compact process-panel duration without adding reasoning time."""
    seconds = max(0, int(ms / 1000))
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60}s"

def _format_speed(output_tokens: int, request_seconds: float) -> str | None:
    """Weighted provider decode speed, not card delivery throughput."""
    for value in (output_tokens, request_seconds):
        if (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0
        ):
            return None
    tps = output_tokens / request_seconds
    if not math.isfinite(tps):
        return None
    return f"{tps:.1f} token/s" if tps < 10 else f"{round(tps)} token/s"


def _format_ttft(ttft_seconds: float, ttft_requests: int) -> str | None:
    """Average time-to-first-token across measured requests in this turn."""
    if (
        isinstance(ttft_seconds, bool)
        or not isinstance(ttft_seconds, (int, float))
        or not math.isfinite(ttft_seconds)
        or ttft_seconds <= 0
    ):
        return None
    if (
        isinstance(ttft_requests, bool)
        or not isinstance(ttft_requests, int)
        or ttft_requests <= 0
    ):
        return None
    avg = ttft_seconds / ttft_requests
    if not math.isfinite(avg) or avg <= 0:
        return None
    return f"TTFT {avg:.1f}s"
