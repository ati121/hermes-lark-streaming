"""Bounded process-panel pages. Callback values contain offsets, never tool arguments."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .budget import card_fits, count_elements, json_size, text_prefix
from .elements import (
    UNIFIED_PANEL_ELEMENT_ID,
    _build_reasoning_round_title,
    _build_tool_step_detail,
    _build_tool_step_elements,
    _build_tool_step_title,
    _display_prefix,
    _reasoning_body_element,
    _reasoning_prefix,
    _truncate_reasoning,
)
from .md import _downgrade_tables

PANEL_BYTES = 6000
PANEL_TAGS = 48
PAGE_SIZE = 5


@dataclass(frozen=True)
class PanelView:
    # Zero follows the newest event. Positive = exclusive end (older page),
    # negative = inclusive start (newer page). Absolute indices survive appends.
    cursor: int = 0
    detail: int = -1


def _callback(cursor: int, detail: int = -1) -> list[dict]:
    return [{"type": "callback", "value": {"hls_action": "tool_page", "cursor": cursor, "detail": detail}}]


def _button(label: str, cursor: int) -> dict:
    return {
        "tag": "button", "type": "default", "size": "small",
        "text": {"tag": "plain_text", "content": label}, "behaviors": _callback(cursor),
    }


def navigable(panel: dict) -> bool:
    return any(action.get("value", {}).get("hls_action") == "tool_page"
               for child in panel.get("elements", []) for action in child.get("behaviors", []))


def history_reserve(elements: list[dict]) -> tuple[int, int]:
    """Leave space for other pages; navigating must never displace the answer."""
    for panel in elements:
        if panel.get("element_id") == UNIFIED_PANEL_ELEMENT_ID and navigable(panel):
            return max(0, PANEL_BYTES - json_size(panel)), max(0, PANEL_TAGS - count_elements(panel))
    return 0, 0


class PanelHistory:
    """Display-only timeline, independent of the tool tracker and completed session."""

    def __init__(self, steps: list[dict], rounds: list, current: str, events: list,
                 max_tools: int, max_rounds: int, sizes: dict | None) -> None:
        self.sizes = sizes
        self.max_tools = min(PAGE_SIZE, max_tools)
        self.max_rounds = min(PAGE_SIZE, max_rounds)
        self.steps = steps
        self.rounds = [(r.index, r.elapsed_ms, r.text, True) for r in rounds]
        self.events: list[tuple[str, int]] = []
        seen = set()
        for kind, index in events or []:
            if kind == "tool" and 0 <= index < len(steps) and index not in seen:
                self.events.append((kind, index))
                seen.add(index)
            elif kind == "reasoning" and 0 <= index < len(rounds):
                self.events.append((kind, index))
        if not events:
            self.events.extend(("reasoning", i) for i in range(len(rounds)))
        if current:
            self.events.append(("reasoning", len(rounds)))
            self.rounds.append((len(rounds) + 1, 0, current, False))
        self.events.extend(("tool", i) for i in range(len(steps)) if i not in seen)

    def prepare_snapshot(self) -> None:
        """Retain only data that a later page can display, not raw tool results."""
        keys = ("name", "title", "title_zh", "status", "emoji", "brand", "detail", "full_detail")
        saved = []
        for step in self.steps:
            item = {key: step.get(key) for key in keys}
            for key in ("error_block", "result_block"):
                if block := step.get(key):
                    item[key] = {"language": block["language"], "content": block["content"]}
            saved.append(item)
        self.steps = saved
        self.rounds = [(index, ms, _truncate_reasoning(text), done) for index, ms, text, done in self.rounds]

    def accepts(self, view: PanelView) -> bool:
        return (-len(self.events) < view.cursor <= len(self.events) and
                (view.detail == -1 or (0 <= view.detail < len(self.steps)
                                       and bool(self.steps[view.detail].get("full_detail")))))

    def _tool(self, index: int, cursor: int, *, compact: bool = False) -> list[dict]:
        step = self.steps[index]
        if compact:
            step = dict(step)
            for key in ("title", "title_zh"):
                step[key] = _display_prefix(step.get(key) or "Tool", byte_limit=96)
            for key in ("error_block", "result_block"):
                if block := step.get(key):
                    content = block["content"]
                    if json_size(content) > 900:
                        # Preserve both the exit status and the last log lines.
                        content = (text_prefix(content, byte_limit=360) + "\n…\n" +
                                   text_prefix(content[::-1], byte_limit=500)[::-1])
                    step[key] = {"content": content, "language": "text"}
        rows = _build_tool_step_elements(step, text_sizes=self.sizes)
        if step.get("full_detail") and step.get("detail"):
            rows[1] = {
                "tag": "interactive_container", "padding": "0px",
                "hover_tips": {"tag": "plain_text", "content": _display_prefix(
                    step["full_detail"], byte_limit=240 if compact else 768,
                )},
                "behaviors": _callback(cursor, index), "elements": [rows[1]],
            }
        return rows

    def _round(self, index: int, *, compact: bool = False) -> list[dict]:
        number, elapsed, text, done = self.rounds[index]
        rows = [_build_reasoning_round_title(number, elapsed, done, text_sizes=self.sizes)]
        if text.strip():
            if compact:
                text = _reasoning_prefix(text, 2200, by_bytes=True)
            rows.append(_reasoning_body_element(text, self.sizes))
        return rows

    def render(self, panel: dict, view: PanelView | None) -> dict:
        """Fit whole timeline entries only. Materialize at most one page per refresh."""
        if view is None or not self.accepts(view):
            view = PanelView()
        panel = {**panel, "elements": []}
        if view.detail >= 0:
            step = self.steps[view.detail]
            title = {k: _display_prefix(step.get(k) or "Tool", byte_limit=128) for k in ("title", "title_zh")}
            panel["elements"] = [
                _button("返回执行过程", view.cursor),
                _build_tool_step_title({**step, **title}, text_sizes=self.sizes),
                _build_tool_step_detail({"detail": _display_prefix(step["full_detail"], byte_limit=2600)},
                                        text_sizes=self.sizes),
            ]
            return panel

        n = len(self.events)
        forward = view.cursor < 0
        boundary = abs(view.cursor) or n
        indices = range(boundary, n) if forward else range(boundary - 1, -1, -1)
        start = end = boundary
        rows: list[dict[str, Any]] = []
        counts = {"tool": 0, "reasoning": 0}
        for pos in indices:
            kind, idx = self.events[pos]
            if counts[kind] >= (self.max_tools if kind == "tool" else self.max_rounds):
                break
            lo, hi = min(start, pos), max(end, pos + 1)
            nav = []
            if lo:
                tools = sum(event[0] == "tool" for event in self.events[:lo])
                labels = ([f"{tools} 次工具调用"] if tools else []) + ([f"{lo-tools} 轮思考"] if lo > tools else [])
                nav.append(_button("查看更早的" + "、".join(labels), lo))
            if hi < n:
                nav.append(_button("下一页", -hi))
                nav.append(_button("回到最新", 0))
            for compact in (False, True):
                group = self._tool(idx, view.cursor, compact=compact) if kind == "tool" else self._round(idx, compact=compact)
                new_rows = rows + group if forward else group + rows
                candidate = {**panel, "elements": nav + new_rows}
                # When the answer owns every table slot, Markdown tables become
                # fenced text. Budget the extra delimiters before accepting a row.
                extra = 0
                if counts["reasoning"] or kind == "reasoning":
                    for row in new_rows:
                        content = row.get("content", "")
                        if "|" in content:
                            extra += json_size(_downgrade_tables(content, limit=0)) - json_size(content)
                if card_fits(candidate, byte_limit=PANEL_BYTES - extra, element_limit=PANEL_TAGS):
                    panel = candidate
                    rows = new_rows
                    start, end = lo, hi
                    counts[kind] += 1
                    break
                if rows:
                    return panel
            else:
                # Pathological user-supplied labels or code fences: keep navigation.
                panel["elements"] = nav + [{"tag": "markdown", "content": "此条内容过长，无法显示。"}]
                return panel
            if end - start >= PAGE_SIZE:
                break
        if not rows:
            panel["elements"] = [{"tag": "markdown", "content": " "}]
        return panel
