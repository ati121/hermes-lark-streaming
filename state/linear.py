"""Unified linear state — single-panel reasoning+tool tracking for linear mode."""

from __future__ import annotations

import time

class ReasoningRound:
    """One round of AI reasoning / thinking."""

    __slots__ = ("index", "text", "elapsed_ms", "start_time", "finalized")

    def __init__(self, index: int, text: str = "", start_time: float = 0.0) -> None:
        self.index = index
        self.text = text
        self.elapsed_ms: float = 0.0
        self.start_time = start_time
        self.finalized: bool = False

class UnifiedLinearState:
    """Unified panel linear state — all reasoning+tool in 1 panel, 1 answer element."""

    __slots__ = (
        "reasoning_rounds",
        "reasoning_expanded",
        "_current_reasoning",
        "_preview_only",
        "_reasoning_start",
        "tool_steps_dirty",
        "panel_view",
        "final_panel_snapshot",
        "answer_text",
        "panel_dirty",
        "answer_dirty",
        "panel_visible",
        "bg_review_messages",
        "_panel_events",
        "_tool_count",
    )

    def __init__(self) -> None:
        # Reasoning tracking
        self.reasoning_rounds: list[ReasoningRound] = []
        # 老大 2026-09-20: 思考块是否展开全部（点卡片按钮切换）
        # 是否被用户点开（默认否：生成中自动显示 2 行，正文输出后自动隐藏）
        self.reasoning_expanded: bool = False
        self._current_reasoning: str = ""
        self._preview_only = False
        self._reasoning_start: float = 0.0

        # Tool tracking — navigation stays local to this card, never the agent turn.
        self.panel_view = None
        self.final_panel_snapshot = None
        self.tool_steps_dirty: bool = False

        # Answer tracking
        self.answer_text: str = ""

        # Dirty flags
        self.panel_dirty: bool = False
        self.answer_dirty: bool = False

        # Panel visibility — set to True once the first reasoning or tool
        # event arrives so the renderer knows to create the element.
        self.panel_visible: bool = False

        # Background review
        self.bg_review_messages: list[str] = []

        self._panel_events: list[tuple[str, int]] = []
        self._tool_count: int = 0

    def on_reasoning_preview(self, text: str) -> None:
        """Hermes sends this once after a response without native deltas."""
        if self._current_reasoning or not text.strip():
            return
        if self._panel_events and self._panel_events[-1][0] == "reasoning":
            if self.reasoning_rounds[-1].text.strip().startswith(text.strip()):
                return
        self.on_reasoning_delta(text)
        self._preview_only = True

    def on_reasoning_delta(self, text: str) -> None:
        """Reasoning text increment. Starts a new round if not already in one."""
        import logging as _logging
        _diag_logger = _logging.getLogger("hermes_lark_streaming")
        _diag_logger.debug(
            "HLS: on_reasoning_delta chars=%d current_len=%d rounds=%d",
            len(text),
            len(self._current_reasoning),
            len(self.reasoning_rounds),
        )
        if self._preview_only:
            self._current_reasoning = ""
            self._preview_only = False
        # v1.3.0 bug fix: the previous implementation compared only the first
        # The correct check is the FULL prefix: if ``text`` starts with the
        if (
            self._current_reasoning
            and len(text) >= len(self._current_reasoning)
            and text[:len(self._current_reasoning)] == self._current_reasoning
        ):
            _diag_logger.debug(
                "HLS: on_reasoning_delta skips post-stream duplicate "
                "text_len=%d current_len=%d",
                len(text), len(self._current_reasoning),
            )
            return
        if not self._current_reasoning:
            # First token of a new reasoning round
            self._reasoning_start = time.time()
        self._current_reasoning += text
        self.panel_dirty = True
        self.panel_visible = True

    def on_answer_delta(self, text: str) -> None:
        """Answer text increment. Finalizes any in-progress reasoning first."""
        self._finalize_current_reasoning()
        self.answer_text += text
        self.answer_dirty = True

    def on_tool_event(self, is_new_tool: bool = True, *, finalize_reasoning: bool = True) -> None:
        """Tool call event. Finalizes any in-progress reasoning first."""
        if finalize_reasoning:
            self._finalize_current_reasoning()
        if is_new_tool:
            self._panel_events.append(("tool", self._tool_count))
            self._tool_count += 1
        self.tool_steps_dirty = True
        self.panel_dirty = True
        self.panel_visible = True

    def on_background_review(self, message: str) -> None:
        """Background review message (e.g. quality check, memory update)."""
        self.bg_review_messages.append(message)

    def _finalize_current_reasoning(self) -> None:
        """Finalize the current reasoning round, moving it to :attr:`reasoning_rounds`."""
        if not self._current_reasoning:
            return
        elapsed = (time.time() - self._reasoning_start) * 1000 if self._reasoning_start else 0.0
        round_ = ReasoningRound(
            index=len(self.reasoning_rounds) + 1,
            text=self._current_reasoning,
            start_time=self._reasoning_start,
        )
        round_.elapsed_ms = elapsed
        round_.finalized = True
        self.reasoning_rounds.append(round_)
        self._panel_events.append(("reasoning", len(self.reasoning_rounds) - 1))
        self._current_reasoning = ""
        self._preview_only = False
        self._reasoning_start = 0.0

    def reconcile_reasoning(self, sections: list[tuple[int, str]]) -> None:
        """Restore missing rounds before sealing, retaining live timing and tool order."""
        self._finalize_current_reasoning()
        rounds = self.reasoning_rounds
        if sections[0][0] < 0:
            # last_reasoning has no position. Don't append a second rendering
            # of an already streamed round or overwrite a longer live version.
            text = sections[0][1]
            if rounds:
                if text.startswith(rounds[-1].text.strip()) and len(text) > len(rounds[-1].text.strip()):
                    rounds[-1].text = text
                    self.panel_dirty = True
                return
            sections = [(self._tool_count, text)]

        # Align the live rounds with the authoritative sequence. Extra live
        # rounds (e.g. retries) must never be erased by an incomplete result.
        merged = []
        live = 0
        changed = False
        for _, text in sections:
            previous = rounds[live] if live < len(rounds) else None
            seen = previous.text.strip() if previous else ""
            if previous and (text.startswith(seen) or seen.startswith(text)):
                live += 1
                if len(seen) >= len(text):
                    merged.append(previous)
                    continue
            else:
                previous = None
            restored = ReasoningRound(len(merged) + 1, text)
            restored.finalized = True
            if previous:
                restored.start_time = previous.start_time
                restored.elapsed_ms = previous.elapsed_ms
            merged.append(restored)
            changed = True
        if not changed or live < len(rounds):
            return

        events = []
        tool = 0
        for index, (preceding, _) in enumerate(sections):
            while tool < min(preceding, self._tool_count):
                events.append(("tool", tool))
                tool += 1
            merged[index].index = index + 1
            events.append(("reasoning", index))
        events.extend(("tool", i) for i in range(tool, self._tool_count))
        self.reasoning_rounds = merged
        self._panel_events = events
        self.panel_visible = self.panel_dirty = True

    def finalize(self) -> None:
        """Finalize any in-progress reasoning (called at message completion)."""
        self._finalize_current_reasoning()

    @property
    def current_reasoning_text(self) -> str:
        """Get the in-progress reasoning text (for streaming display)."""
        return self._current_reasoning

    @property
    def has_current_reasoning(self) -> bool:
        """Whether there is an in-progress reasoning round."""
        return bool(self._current_reasoning)

    @property
    def total_reasoning_count(self) -> int:
        """Total reasoning rounds (finalized + in-progress)."""
        count = len(self.reasoning_rounds)
        if self._current_reasoning:
            count += 1
        return count

    @property
    def total_reasoning_elapsed_ms(self) -> float:
        """Total reasoning elapsed time across all rounds (milliseconds)."""
        total = sum(r.elapsed_ms for r in self.reasoning_rounds)
        if self._reasoning_start:
            total += (time.time() - self._reasoning_start) * 1000
        return total

    @property
    def panel_events(self) -> list[tuple[str, int]]:
        """Chronological timeline of panel events."""
        return self._panel_events

    @property
    def has_dirty(self) -> bool:
        """Whether any dirty data needs flushing to the card.

        ``bg_review_messages`` is deliberately excluded: reviews are rendered
        only by the seal footer (``build_preservative_seal_actions``), never by
        a streaming frame, and the list is never cleared. Including it made
        ``has_dirty`` permanently true after the first review, so every flush
        rescheduled another one forever.
        """
        return (
            self.panel_dirty
            or self.answer_dirty
        )
