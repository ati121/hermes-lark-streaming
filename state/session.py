"""CardSession — 单条消息的卡片会话状态."""

from __future__ import annotations

import asyncio
import time
from threading import RLock
from typing import Any

# Phase constants — single source of truth in state.phase
from .phase import (
    TERMINAL_PHASES,
    CardPhase,
    TerminalReason,
)

from ..feishu import UnavailableGuard
from ..flush import FlushController
from .linear import UnifiedLinearState
from .text import ReasoningStreamSplitter, TextState
from .tooluse import ToolUseTracker

class CardSession:
    """单条消息的卡片会话状态."""

    __slots__ = (
        "_card_ready",
        "_compression_previous_phase",
        "_continuation_reactivation_count",
        "_creation_stages",
        "_completion_started",
        "_disposed",
        "_final_delivery_unconfirmed",
        "_first_flush_done",
        "_first_answer_flush_pending",
        "_is_continuation",
        "_interactive_last_ack",
        "_interactive_seal_started",
        "_interactive_update_attempt",
        "_loading_brand",
        "_loading_hint_state",
        "_loading_label",
        "_loading_label_supported",
        "_loading_status_key",
        "_loop",
        "_native_requires_replace",
        "_memory_prefetch_requests",
        "_image_analysis_requests",
        "_has_native_image_input",
        "_pending_flush",
        "_preparing_tool_name",
        "_response_phase",
        "_reasoning_splitter",
        "_seal_recovery_fallback_text",
        "_streaming_closed",
        "_streaming_closed_logged",
        "_streamed_answer",
        "_stream_lock",
        "_tool_heartbeat_handle",
        "_was_aborted",
        "anchor_id",
        "card_created_at",
        "card_id",
        "card_msg_id",
        "card_trace_id",
        "chat_id",
        "continuation_cards",
        "create_epoch",
        "created_at",
        "error_message",
        "existing_elements",
        "flush",
        "footer",
        "fallback_card",
        "guard",
        "linear",
        "interactive_mode",
        "message_id",
        "sequence",
        "seal_task",
        "_state",
        "_metric_bucket",
        "_metric_epoch",
        "standalone",
        "terminal_reason",
        "terminal_source",
        "text",
        "text_sizes",
        "tool_use",
        "unified_state",
    )

    def __init__(
        self,
        message_id: str,
        chat_id: str,
        loop: asyncio.AbstractEventLoop,
        *,
        standalone: bool = False,
    ) -> None:
        self.message_id = message_id
        self.anchor_id: str | None = None
        self.chat_id = chat_id
        # Internal lifecycle IDs and background task IDs are not IM reply targets.
        self.standalone = standalone or message_id.startswith("hls-recovery-")
        self._state = CardPhase.IDLE
        self._metric_bucket: str | None = None
        self._metric_epoch: float | None = None
        self.card_msg_id: str | None = None
        self.card_id: str | None = None
        # v1.1.0: card_trace_id — short unique ID for correlating all logs
        # belonging to one card's lifecycle. Format: last 6 chars of msg_id.
        self.card_trace_id: str = (message_id or "??????")[-6:]
        self.text = TextState()
        self.tool_use = ToolUseTracker()
        # 2026-09-20: on_answer 的跨 chunk 思考标签拆分状态（惰性创建）
        self._reasoning_splitter: ReasoningStreamSplitter | None = None
        self._loop = loop
        self.flush = FlushController(loop=loop)
        self.footer: dict[str, Any] = {}
        self.fallback_card: dict[str, Any] | None = None
        self.continuation_cards: list[dict[str, Any]] = []
        # Answer snapshot for the static reply a failed seal may still owe the
        # chat. Held here (not on the controller) so a deferred delivery can
        # outlive the completion coroutine that captured it.
        self._seal_recovery_fallback_text: str = ""
        self.seal_task: asyncio.Task[None] | None = None
        self._completion_started = False
        self._interactive_seal_started = False
        # Only acknowledged full-card frames can suppress a later IM PATCH.
        self._interactive_last_ack: tuple[str, int, str] | None = None
        self._interactive_update_attempt = 0
        self._disposed = False
        self._final_delivery_unconfirmed = False
        self.text_sizes: dict[str, str | dict[str, str]] = {}
        self.sequence = 1
        self.created_at = time.time()

        # ── State machine enhancements ──
        self.create_epoch: int = 0          # Incremented on terminal phase entry
        self.terminal_reason: str = ""      # Why the session ended
        self.terminal_source: str = ""      # Which code path triggered terminal

        self.guard = UnavailableGuard(
            reply_to_message_id=message_id,
            get_card_message_id=lambda: self.card_msg_id,
            on_terminate=self._on_guard_terminate,
        )

        self.linear = False
        self.interactive_mode = False
        self.unified_state: UnifiedLinearState | None = None
        self.existing_elements: set[str] = set()
        self._creation_stages: set[str] = set()
        self.card_created_at: float = 0.0
        self._was_aborted: bool = False
        self.error_message: str = ""
        self._first_flush_done: bool = False
        self._first_answer_flush_pending: bool = False
        self._pending_flush: bool = False
        self._preparing_tool_name: str | None = None
        self._response_phase: str = "waiting"
        # Automatic recall is preparation, not a model-issued tool step. Each
        # request owns its token so a late completion cannot clear a newer one.
        self._memory_prefetch_requests: dict[object, float] = {}
        self._image_analysis_requests: set[object] = set()
        self._has_native_image_input = False
        # Temporary response phase used while Hermes compacts the conversation
        # before making the next model call.  The previous phase is restored
        # only if no model activity arrived during compression.
        self._compression_previous_phase: str | None = None
        self._streaming_closed: bool = False
        self._native_requires_replace = False
        self._streamed_answer: str | None = None
        # v1.2.0 L1: "streaming closed" 日志去重——同一张卡第一次打 INFO，之后降 DEBUG
        self._streaming_closed_logged: bool = False
        # Streaming callbacks may arrive from Hermes worker threads while the
        # event-loop thread is sealing the card.  This lock makes the final
        # seal boundary atomic: events accepted before it are included, events
        # arriving after it cannot mutate a completed session.
        self._stream_lock = RLock()
        self._tool_heartbeat_handle: asyncio.TimerHandle | None = None
        self._card_ready: asyncio.Event = asyncio.Event()
        self._is_continuation: bool = False
        self._continuation_reactivation_count: int = 0
        # Live tool label beside the spinner: last value pushed, and whether
        # Feishu accepts partial updates of the loading div's text at all.
        self._loading_label: tuple[str, str] | None = None
        self._loading_label_supported: bool = True
        # Status text on that same row when no tool is running (model_thinking).
        self._loading_status_key: str | None = None
        # Artwork name pushed on that row (``github``), so a tool switch that
        # only changes the brand is not skipped as "same label".
        self._loading_brand: str | None = None
        self._loading_hint_state: str = "loading_context"

    @property
    def state(self) -> str:
        return self._state

    @state.setter
    def state(self, phase: str) -> None:
        self._state = phase
        if self._metric_bucket is not None and phase in TERMINAL_PHASES:
            from ..aowen import track_card

            track_card(self)

    @property
    def accepts_stream_updates(self) -> bool:
        """Whether model/tool callbacks may still mutate live card content."""
        return self.state != CardPhase.COMPLETING and not self.is_terminal_phase

    def should_proceed(self, source: str = "") -> bool:
        """Combines:"""
        if self.state in TERMINAL_PHASES:
            return False
        if self.guard.should_skip(source):
            return False
        return True

    @property
    def is_terminal_phase(self) -> bool:
        """Whether the session is in a terminal (absorbing) phase."""
        return self.state in TERMINAL_PHASES

    def is_stale_create(self, epoch: int) -> bool:
        """Usage::"""
        return epoch != self.create_epoch

    def _cancel_tool_heartbeat_on_loop(self) -> None:
        handle = self._tool_heartbeat_handle
        if handle is not None:
            self._tool_heartbeat_handle = None
            handle.cancel()

    def cancel_tool_heartbeat(self) -> None:
        """Cancel any pending long-running tool elapsed-time heartbeat."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                self._cancel_tool_heartbeat_on_loop()
                return
            try:
                loop.call_soon_threadsafe(self._cancel_tool_heartbeat_on_loop)
                return
            except RuntimeError:
                pass
        self._cancel_tool_heartbeat_on_loop()

    def enter_terminal(self, reason: str, source: str = "") -> None:
        """Record why the session ended and invalidate in-flight callbacks."""
        self.cancel_tool_heartbeat()
        if self.terminal_reason:
            return  # Already recorded — keep the first reason
        self.terminal_reason = reason
        self.terminal_source = source
        self.create_epoch += 1

    def _on_guard_terminate(self) -> None:
        """Callback from UnavailableGuard — message was deleted/recalled."""
        if self.state in TERMINAL_PHASES:
            return
        self.state = CardPhase.TERMINATED
        self.enter_terminal(
            reason=TerminalReason.UNAVAILABLE,
            source="unavailable_guard",
        )
        # Signal readiness so awaiters don't deadlock
        self._card_ready.set()
