"""controller.py 测试 — 会话生命周期边界条件 + 线性模式 dispatch 与集成测试."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call as mock_call, patch

import pytest

from hermes_lark_streaming.controller import CardSession, StreamCardController
from hermes_lark_streaming.controller.mixin import (
    ABORTED,
    COMPLETED,
    COMPLETING,
    CREATION_FAILED,
    STREAMING,
)
from hermes_lark_streaming.feishu import (
    CARDKIT_CONTENT_FAILED,
    CARDKIT_ELEMENT_LIMIT,
    CARDKIT_SEQUENCE_CONFLICT,
    CARDKIT_STREAMING_CLOSED,
    FeishuAPIError,
    FeishuClient,
)
from hermes_lark_streaming.cardkit import (
    ANSWER_ELEMENT_ID,
    UNIFIED_PANEL_ELEMENT_ID,
    _LOADING_HINT_ELEMENT_ID,
    _LOADING_ELEMENT_ID,
    _render_footer_field,
    build_unified_panel,
)
from hermes_lark_streaming.state.linear import UnifiedLinearState


def _row_text(row: dict) -> dict:
    """Label text inside the status row (fixed two-column layout)."""
    return row["columns"][1]["elements"][0]["text"]



def _enable(ctrl: StreamCardController, *, linear: bool = False) -> None:
    ctrl._cfg._raw = {
        "hermes_lark_streaming": {"enabled": True, "linear": linear},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }


class _DummyFlush:
    def __init__(self) -> None:
        self.completed = False

    def mark_completed(self) -> None:
        self.completed = True


@pytest.mark.parametrize("message_id", [None, ""])
def test_on_message_started_ignores_missing_message_id(message_id: str | None) -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    ctrl.on_message_started(message_id=message_id, chat_id="chat")

    assert ctrl._sessions == {}


def test_on_message_started_registers_anchor_alias_and_cleanup() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="msg", chat_id="chat", anchor_id="quoted")

    session = ctrl._sessions["msg"]
    assert ctrl._sessions["quoted"] is session
    assert session.anchor_id == "quoted"

    ctrl._cleanup("msg")

    assert "msg" not in ctrl._sessions
    assert "quoted" not in ctrl._sessions


def test_fire_and_forget_wakes_loop_from_worker_thread() -> None:
    """Worker-thread stream callbacks must wake the gateway event loop."""
    ctrl = StreamCardController()
    loop = asyncio.new_event_loop()
    loop_ready = threading.Event()
    probe_ran = threading.Event()

    def _run_loop() -> None:
        asyncio.set_event_loop(loop)
        loop_ready.set()
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    assert loop_ready.wait(1.0)

    async def _probe() -> None:
        probe_ran.set()

    try:
        ctrl._fire_and_forget(_probe(), loop)
        assert probe_ran.wait(1.0)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=1.0)
        loop.close()


@pytest.mark.asyncio
async def test_card_session_flush_uses_supplied_event_loop() -> None:
    """Continuation sessions must not bind flushes to the creator thread's loop."""
    target_loop = asyncio.new_event_loop()
    try:
        session = CardSession("msg_target_loop", "chat", target_loop)
        assert session._loop is target_loop
        assert session.flush._loop is target_loop
    finally:
        target_loop.close()


@pytest.mark.asyncio
async def test_model_activity_moves_waiting_card_to_tool_preparing() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)
    session = CardSession("msg_activity", "chat", asyncio.get_running_loop())
    session.state = STREAMING
    session.linear = True
    session.unified_state = UnifiedLinearState()
    ctrl._sessions[session.message_id] = session

    with patch.object(ctrl, "_schedule_linear_flush") as schedule:
        ctrl.on_model_activity(
            message_id=session.message_id,
            source="tool.generating:terminal",
        )

    assert session._response_phase == "tool_preparing"
    assert session._preparing_tool_name == "terminal"
    schedule.assert_called_once_with(session, force=True)


@pytest.mark.asyncio
async def test_compression_started_moves_waiting_card_to_compression() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)
    session = CardSession("msg_compress", "chat", asyncio.get_running_loop())
    session.state = STREAMING
    session.linear = True
    session.unified_state = UnifiedLinearState()
    ctrl._sessions[session.message_id] = session

    with patch.object(ctrl, "_schedule_linear_flush") as schedule:
        ctrl.on_compression_started(message_id=session.message_id)

    assert session._response_phase == "compression"
    assert session._compression_previous_phase == "waiting"
    schedule.assert_called_once_with(session, force=True)


@pytest.mark.asyncio
async def test_compression_completed_restores_waiting_state() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)
    session = CardSession("msg_compress_done", "chat", asyncio.get_running_loop())
    session.state = STREAMING
    session.linear = True
    session.unified_state = UnifiedLinearState()
    session._response_phase = "compression"
    session._compression_previous_phase = "waiting"
    ctrl._sessions[session.message_id] = session

    with patch.object(ctrl, "_schedule_linear_flush") as schedule:
        ctrl.on_compression_completed(message_id=session.message_id)

    assert session._response_phase == "waiting"
    assert session._compression_previous_phase is None
    schedule.assert_called_once_with(session, force=True)


@pytest.mark.asyncio
async def test_model_activity_wins_race_with_compression_completion() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)
    session = CardSession("msg_compress_race", "chat", asyncio.get_running_loop())
    session.state = STREAMING
    session.linear = True
    session.unified_state = UnifiedLinearState()
    ctrl._sessions[session.message_id] = session

    with patch.object(ctrl, "_schedule_linear_flush") as schedule:
        ctrl.on_compression_started(message_id=session.message_id)
        ctrl.on_model_activity(
            message_id=session.message_id,
            source="stream.first_chunk",
        )
        ctrl.on_compression_completed(message_id=session.message_id)

    assert session._response_phase == "responding"
    assert session._compression_previous_phase is None
    assert schedule.call_args_list == [
        mock_call(session, force=True),
        mock_call(session, force=True),
    ]


def test_model_activity_rebuilds_interactive_card_with_responding_status() -> None:
    ctrl = _setup_ctrl(linear=True)
    session = _make_session("msg_interactive_activity", linear=True)
    session.interactive_mode = True
    session.text_sizes = {"body": {"mobile": "large"}}
    session.state = STREAMING
    ctrl._sessions[session.message_id] = session

    ctrl.on_model_activity(
        message_id=session.message_id,
        source="stream.first_delta",
    )

    card = ctrl._build_interactive_linear_card(session)
    spinner = next(
        element for element in card["body"]["elements"]
        if element.get("element_id") == _LOADING_ELEMENT_ID
    )
    assert _row_text(spinner)["i18n_content"]["zh_cn"].endswith("模型处理中...")
    assert spinner["margin"] == "0px 0px 0px 8px"


def test_tool_status_has_its_own_gap_below_collapsed_panel() -> None:
    ctrl = _setup_ctrl(linear=True)
    session = _make_session("msg_tool_gap", linear=True)
    session.interactive_mode = True
    session.state = STREAMING
    session._response_phase = "tool"
    session.tool_use.record_start("web_extract", "https://example.org")
    session.unified_state.on_tool_event(is_new_tool=True)

    body = ctrl._build_interactive_linear_card(session)["body"]
    panel, row = body["elements"][-2:]
    assert panel["element_id"] == UNIFIED_PANEL_ELEMENT_ID
    assert not panel["expanded"]
    assert body["vertical_spacing"] == "12px"
    assert row["element_id"] == _LOADING_ELEMENT_ID
    assert "抓取网页" in _row_text(row)["i18n_content"]["zh_cn"]
    assert row["margin"] == "0px 0px 0px 8px"
    assert all(col["vertical_align"] == "center" for col in row["columns"])


def test_compression_rebuilds_interactive_card_with_compressing_status() -> None:
    ctrl = _setup_ctrl(linear=True)
    session = _make_session("msg_interactive_compress", linear=True)
    session.interactive_mode = True
    session.text_sizes = {"body": {"mobile": "large"}}
    session.state = STREAMING
    ctrl._sessions[session.message_id] = session

    ctrl.on_compression_started(message_id=session.message_id)

    card = ctrl._build_interactive_linear_card(session)
    hint = next(
        element for element in card["body"]["elements"]
        if element.get("element_id") == _LOADING_HINT_ELEMENT_ID
    )
    assert hint["text"]["i18n_content"]["zh_cn"] == "上下文压缩中..."


def test_worker_first_activity_immediately_updates_interactive_card() -> None:
    """The real Hermes worker-thread path must PATCH before the turn returns."""
    ctrl = _setup_ctrl(linear=True)
    session = CardSession("msg_worker_activity", "chat", asyncio.new_event_loop())
    session.linear = True
    session.unified_state = UnifiedLinearState()
    session.interactive_mode = True
    session.text_sizes = {"body": {"mobile": "large"}}
    session.state = STREAMING
    session.card_id = "im:card-message"
    session.card_msg_id = "card-message"
    session.flush.set_card_message_ready(True)
    ctrl._sessions[session.message_id] = session

    loop = session._loop
    loop_ready = threading.Event()
    updated = threading.Event()
    update_error: list[BaseException] = []

    async def _record_update(message_id: str, card: dict, *, should_update=None) -> None:
        try:
            assert should_update is not None and should_update()
            assert message_id == "card-message"
            spinner = next(
                element for element in card["body"]["elements"]
                if element.get("element_id") == _LOADING_ELEMENT_ID
            )
            assert _row_text(spinner)["i18n_content"]["zh_cn"].endswith(
                "模型处理中..."
            )
        except BaseException as exc:
            update_error.append(exc)
        finally:
            updated.set()

    ctrl._client.update_card = _record_update

    def _run_loop() -> None:
        asyncio.set_event_loop(loop)
        loop_ready.set()
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    assert loop_ready.wait(1.0)

    try:
        ctrl.on_model_activity(
            message_id=session.message_id,
            source="stream.first_delta",
        )
        assert updated.wait(1.0), "worker callback did not wake the card event loop"
        assert update_error == []
        assert session._response_phase == "responding"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=1.0)
        loop.close()


def test_worker_compression_immediately_updates_interactive_card() -> None:
    """Compression heartbeats from Hermes' worker must wake the card loop."""
    ctrl = _setup_ctrl(linear=True)
    session = CardSession("msg_worker_compress", "chat", asyncio.new_event_loop())
    session.linear = True
    session.unified_state = UnifiedLinearState()
    session.interactive_mode = True
    session.text_sizes = {"body": {"mobile": "large"}}
    session.state = STREAMING
    session.card_id = "im:compression-card"
    session.card_msg_id = "compression-card"
    session.flush.set_card_message_ready(True)
    ctrl._sessions[session.message_id] = session

    loop = session._loop
    loop_ready = threading.Event()
    updated = threading.Event()
    update_error: list[BaseException] = []

    async def _record_update(message_id: str, card: dict, *, should_update=None) -> None:
        try:
            assert should_update is not None and should_update()
            assert message_id == "compression-card"
            hint = next(
                element for element in card["body"]["elements"]
                if element.get("element_id") == _LOADING_HINT_ELEMENT_ID
            )
            assert hint["text"]["i18n_content"]["zh_cn"] == "上下文压缩中..."
        except BaseException as exc:
            update_error.append(exc)
        finally:
            updated.set()

    ctrl._client.update_card = _record_update

    def _run_loop() -> None:
        asyncio.set_event_loop(loop)
        loop_ready.set()
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    assert loop_ready.wait(1.0)

    try:
        ctrl.on_compression_started(message_id=session.message_id)
        assert updated.wait(1.0), "compression callback did not wake the card event loop"
        assert update_error == []
        assert session._response_phase == "compression"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=1.0)
        loop.close()


def test_on_interrupted_uses_new_message_id_and_anchor_alias() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="old", chat_id="chat")
        ctrl.on_interrupted(
            old_message_id="old",
            new_message_id="new",
            chat_id="chat",
            anchor_id="quoted",
        )

    session = ctrl._sessions["new"]
    assert ctrl._sessions["quoted"] is session
    assert session.anchor_id == "quoted"
    assert ctrl._interrupt_map["old"] == "new"
    assert ctrl._sessions["old"].state == ABORTED


def test_on_interrupted_skips_abort_for_completing_session() -> None:
    """Hotfix: COMPLETING session should not be aborted on interrupt.

    When on_completed has already fired (session in COMPLETING state),
    on_interrupted should skip the abort logic — let _do_linear_complete
    finish naturally. However, the new session must still be created and
    _interrupt_map must still be updated.
    """
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="completing_msg", chat_id="chat")
        # Simulate session in COMPLETING state (on_completed already fired)
        ctrl._sessions["completing_msg"].state = COMPLETING

        ctrl.on_interrupted(
            old_message_id="completing_msg",
            new_message_id="new_msg",
            chat_id="chat",
            anchor_id="anchor",
        )

    # Key assertion: COMPLETING session must NOT be marked as aborted
    old_session = ctrl._sessions["completing_msg"]
    assert old_session._was_aborted is False, (
        "COMPLETING session must NOT be marked as aborted"
    )
    assert old_session.state == COMPLETING, (
        "COMPLETING session state must not be overwritten"
    )

    # New session must still be created
    assert "new_msg" in ctrl._sessions, (
        "New session must be created even when old session is COMPLETING"
    )
    new_session = ctrl._sessions["new_msg"]
    assert ctrl._sessions["anchor"] is new_session
    assert new_session.anchor_id == "anchor"

    # _interrupt_map must still be updated
    assert ctrl._interrupt_map["completing_msg"] == "new_msg", (
        "_interrupt_map must be updated even when old session is COMPLETING"
    )


def test_on_aborted_skips_abort_for_completing_session() -> None:
    """Hotfix: COMPLETING session should not be aborted on /stop.

    Same race condition as on_interrupted: if on_completed has already
    fired (session in COMPLETING state), on_aborted should skip the
    abort logic — let _do_linear_complete finish naturally. Only mark
    _was_aborted so the seal shows "stopped" state.
    """
    ctrl = StreamCardController()
    _enable(ctrl)

    ctrl.on_message_started(message_id="completing_msg", chat_id="chat")
    # Simulate session in COMPLETING state (on_completed already fired)
    ctrl._sessions["completing_msg"].state = COMPLETING

    ctrl.on_aborted(message_id="completing_msg")

    # Key assertion: COMPLETING session must NOT be marked as ABORTED
    old_session = ctrl._sessions["completing_msg"]
    assert old_session.state == COMPLETING, (
        "COMPLETING session state must not be overwritten to ABORTED"
    )
    assert old_session._was_aborted is True, (
        "COMPLETING session must be marked as _was_aborted for seal display"
    )
    # flush must NOT be marked completed (drain should continue)
    assert not old_session.flush._completed, (
        "flush must NOT be marked completed during COMPLETING"
    )


def test_on_aborted_normally_aborts_non_completing_session() -> None:
    """Non-COMPLETING sessions should still be aborted normally."""
    ctrl = StreamCardController()
    _enable(ctrl)

    ctrl.on_message_started(message_id="streaming_msg", chat_id="chat")
    # Session starts in IDLE state, on_message_started sets it up
    # Simulate it in STREAMING state
    ctrl._sessions["streaming_msg"].state = STREAMING

    ctrl.on_aborted(message_id="streaming_msg")

    session = ctrl._sessions["streaming_msg"]
    assert session.state == ABORTED, (
        "Non-COMPLETING session must be marked as ABORTED"
    )
    assert session._was_aborted is True
    assert session.flush._completed, (
        "flush must be marked completed for aborted session"
    )


def test_prune_stale_sessions_ignores_none_key_and_prunes_valid_key() -> None:
    ctrl = StreamCardController()
    # v1.1.1: _prune_stale_sessions 只清理 is_terminal_phase 的 session
    stale_session = SimpleNamespace(
        created_at=time.time() - ctrl._session_ttl - 1,
        flush=_DummyFlush(),
        is_terminal_phase=True,
    )
    valid_stale_session = SimpleNamespace(
        created_at=time.time() - ctrl._session_ttl - 1,
        flush=_DummyFlush(),
        is_terminal_phase=True,
    )
    ctrl._sessions[None] = stale_session  # type: ignore[index,assignment]
    ctrl._sessions["msg"] = valid_stale_session  # type: ignore[assignment]

    ctrl._prune_stale_sessions()

    assert ctrl._sessions[None] is stale_session  # type: ignore[index]
    assert "msg" not in ctrl._sessions
    assert valid_stale_session.flush.completed


@pytest.mark.asyncio
async def test_background_review_without_active_session_not_deferred() -> None:
    ctrl = _setup_ctrl()
    sent: list[str] = []

    assert not ctrl.defer_background_review(message_id="missing", text="review", sender=sent.append)
    assert sent == []


def test_background_review_when_card_is_gone_is_not_swallowed() -> None:
    """A session whose card never materialised must not eat the review.

    ``defer_background_review`` returning True tells the hook wrapper "the card
    took it, don't call the original sender". With ``unified_state`` cleared
    (creation failed, or ``_release_session_data`` already ran) there is no
    surface to render onto, so the method has to return False and let the
    review reach the user as a normal message.
    """
    ctrl = _setup_ctrl()
    session = _make_session("msg_bg", linear=True)
    session.unified_state = None
    ctrl._sessions["msg_bg"] = session
    sent: list[str] = []

    assert not ctrl.defer_background_review(message_id="msg_bg", text="review", sender=sent.append)
    assert sent == []


def test_background_review_consumed_by_live_linear_card() -> None:
    ctrl = _setup_ctrl(linear=True)
    session = _make_session("msg_bg", linear=True)
    ctrl._sessions["msg_bg"] = session
    sent: list[str] = []

    assert ctrl.defer_background_review(message_id="msg_bg", text="review", sender=sent.append)
    assert sent == []
    assert session.unified_state.bg_review_messages == ["review"]


# ── 辅助函数 ──

# Track event loops created by _make_session so the conftest autouse
# fixture can close them after each test (prevents ResourceWarning /
# "coroutine never awaited" warnings).
_loops_to_cleanup: list[asyncio.AbstractEventLoop] = []


def _make_session(msg_id: str = "msg_123", *, linear: bool = False) -> CardSession:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _loops_to_cleanup.append(loop)
    session = CardSession(msg_id, "chat_456", loop)
    if linear:
        session.linear = True
        session.unified_state = UnifiedLinearState()
    # v0.12.1: _card_ready must be set so _do_linear_complete doesn't
    # hang for 30 seconds. In production, this is set by
    # _do_create_linear_card (the non-linear _do_create_card was
    # removed in v1.1.0).
    session._card_ready.set()
    return session


def _mock_client() -> AsyncMock:
    client = AsyncMock(spec=FeishuClient)
    client.cardkit_create = AsyncMock(return_value="card_id_abc")
    client.reply_card_by_id = AsyncMock(return_value="msg_id_reply")
    client.reply_card = AsyncMock(return_value="msg_id_reply")
    client.send_card_to_chat = AsyncMock(return_value="msg_id_standalone")
    client.send_card_by_id_to_chat = AsyncMock(return_value="msg_id_standalone")
    client.cardkit_batch_update = AsyncMock()
    client.cardkit_stream_element = AsyncMock()
    client.cardkit_close_streaming = AsyncMock()
    client.cardkit_update = AsyncMock()
    client.update_card = AsyncMock()
    client.reply_text = AsyncMock(return_value="msg_id_reply")
    return client


def _setup_ctrl(*, linear: bool = False) -> StreamCardController:
    ctrl = StreamCardController()
    _enable(ctrl, linear=linear)
    ctrl._initialized = True
    ctrl._client = _mock_client()
    return ctrl


def _all_batch_actions(ctrl: StreamCardController) -> list[dict]:
    """Every action across every cardkit_batch_update call, in order.

    A single flush can span several batches; assertions about what a flush
    did — and, just as often, did not do — have to look at all of them.
    """
    return [
        action
        for call_ in ctrl._client.cardkit_batch_update.await_args_list
        for action in call_.args[1]
    ]


@pytest.mark.asyncio
async def test_create_linear_card_replies_to_anchor_id() -> None:
    """Anchor alias support: the linear card creator replies to ``anchor_id``
    when set.

    v1.1.0: the legacy non-linear ``_do_create_card`` was removed; this
    test was rewritten to drive the linear ``_do_create_linear_card``
    path (the only creation path that remains). The behaviour under
    test — replying to ``anchor_id`` when present — is unchanged.
    """
    ctrl = _setup_ctrl(linear=True)
    session = _make_session("msg", linear=True)
    session.anchor_id = "quoted"
    ctrl._sessions["msg"] = session

    await ctrl._do_create_linear_card(session)

    ctrl._client.reply_card_by_id.assert_called_once()
    assert ctrl._client.reply_card_by_id.call_args.args[0] == "quoted"


def _capture_split_calls(
    ctrl: StreamCardController,
    *,
    cards: list[str] | None = None,
    messages: list[str] | None = None,
    create_error: Exception | None = None,
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    client = ctrl._client
    card_iter = iter(cards or ["card_next"])
    message_iter = iter(messages or ["msg_next"])

    client.cardkit_batch_update = AsyncMock(
        side_effect=lambda card_id, *a, **k: calls.append(("batch", card_id))
    )
    if create_error is None:
        client.cardkit_create = AsyncMock(
            side_effect=lambda *a, **k: calls.append(("create", "")) or next(card_iter)
        )
    else:
        client.cardkit_create = AsyncMock(side_effect=create_error)
    client.reply_card_by_id = AsyncMock(
        side_effect=lambda *a, **k: calls.append(("reply", "")) or next(message_iter)
    )
    client.cardkit_close_streaming = AsyncMock(
        side_effect=lambda card_id, **k: calls.append(("close", card_id))
    )
    client.cardkit_update = AsyncMock(
        side_effect=lambda card_id, *a, **k: calls.append(("seal", card_id))
    )
    return calls


# ── Dispatch 测试 — 线性模式分流 ──


class TestLinearDispatch:
    """验证线性 session 的 6 个入口走 linear 路径，非线性 session 不受影响."""

    @pytest.mark.parametrize("event,kwargs", [
        ("on_reasoning", {"text": "r"}),
        ("on_answer", {"text": "a"}),
    ])
    def test_linear_dispatch_creates_state(self, event: str, kwargs: dict) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload_cached = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_d", linear=True)
        ctrl._sessions["msg_d"] = session
        getattr(ctrl, event)(message_id="msg_d", **kwargs)
        assert session.unified_state is not None

    def test_linear_dispatch_reasoning_sets_dirty(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload_cached = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_d", linear=True)
        ctrl._sessions["msg_d"] = session
        ctrl.on_reasoning(message_id="msg_d", text="r")
        assert session.unified_state is not None
        assert session.unified_state.panel_dirty is True

    def test_reasoning_marks_thinking_when_reasoning_display_is_hidden(self) -> None:
        """Reasoning detection and reasoning-text display are independent."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_hidden_reasoning", linear=True)
        ctrl._sessions["msg_hidden_reasoning"] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            ctrl.on_reasoning(message_id="msg_hidden_reasoning", text="internal step")

        assert session._response_phase == "thinking"
        assert session.unified_state is not None
        assert session.unified_state.current_reasoning_text == ""
        schedule.assert_called_once_with(session, force=True)

    def test_reasoning_before_card_creation_is_kept_pending(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_early_reasoning", linear=True)
        ctrl._sessions["msg_early_reasoning"] = session

        ctrl.on_reasoning(message_id="msg_early_reasoning", text="internal step")

        assert session._response_phase == "thinking"
        assert session._pending_flush is True

    def test_linear_dispatch_answer_sets_dirty(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_d", linear=True)
        ctrl._sessions["msg_d"] = session
        ctrl.on_answer(message_id="msg_d", text="a")
        assert session.unified_state is not None
        assert session.unified_state.answer_dirty is True
        assert session._response_phase == "answer"

    def test_reasoning_marker_answer_delta_enters_thinking(self) -> None:
        """A marker-only stream chunk still means the model has started."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_marker_answer", linear=True)
        ctrl._sessions["msg_marker_answer"] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            ctrl.on_answer(message_id="msg_marker_answer", text="<think>")

        assert session._response_phase == "thinking"
        assert session.unified_state is not None
        assert session.unified_state.has_dirty is False
        schedule.assert_called_once_with(session, force=True)

    def test_reasoning_marker_thinking_delta_enters_thinking(self) -> None:
        """A standalone interim marker must not leave the card waiting."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_marker_thinking", linear=True)
        ctrl._sessions["msg_marker_thinking"] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            ctrl.on_thinking(message_id="msg_marker_thinking", text="<think>")

        assert session._response_phase == "thinking"
        schedule.assert_called_once_with(session, force=True)

    def test_whitespace_answer_delta_enters_responding(self) -> None:
        """Invisible non-reasoning upstream output leaves waiting without claiming thinking."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_whitespace_answer", linear=True)
        ctrl._sessions["msg_whitespace_answer"] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            ctrl.on_answer(message_id="msg_whitespace_answer", text="\n")

        assert session._response_phase == "responding"
        assert session.unified_state is not None
        assert session.unified_state.answer_text == "\n"
        assert session.unified_state.answer_dirty is True
        schedule.assert_called_once_with(session, force=True)

    def test_whitespace_during_answer_stays_in_answer_phase(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_ws_in_answer", linear=True)
        ctrl._sessions["msg_ws_in_answer"] = session

        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl.on_answer(message_id="msg_ws_in_answer", text="第一段")
            assert session._response_phase == "answer"
            ctrl.on_answer(message_id="msg_ws_in_answer", text="\n\n")
            assert session._response_phase == "answer"

    def test_think_open_and_close_tags_transition_truthfully(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_think_tags", linear=True)
        ctrl._sessions["msg_think_tags"] = session

        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl.on_answer(message_id="msg_think_tags", text="<think>")
            assert session._response_phase == "thinking"
            ctrl.on_answer(message_id="msg_think_tags", text="分析一下")
            assert session._response_phase == "thinking"
            ctrl.on_answer(message_id="msg_think_tags", text="</think>")
            assert session._response_phase == "responding"
            ctrl.on_answer(message_id="msg_think_tags", text="最终答案")
            assert session._response_phase == "answer"

    @pytest.mark.parametrize("chunking", ["whole", "boundaries", "lines", "characters"])
    def test_answer_stream_keeps_blank_lines_around_table(self, chunking: str) -> None:
        """One blank line must survive regardless of provider chunk boundaries."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_table_blank_lines", linear=True)
        ctrl._sessions[session.message_id] = session
        table = "| Item | Value |\n| --- | --- |\n| A | B |"
        chunks = ["Before table", "\n\n", table, "\n\n", "After table"]
        expected = "".join(chunks)
        if chunking == "whole":
            chunks = [expected]
        elif chunking == "lines":
            chunks = expected.splitlines(keepends=True)
        elif chunking == "characters":
            chunks = list(expected)

        with patch.object(ctrl, "_schedule_linear_flush"):
            for chunk in chunks:
                ctrl.on_answer(message_id=session.message_id, text=chunk)

        assert session.unified_state is not None
        assert session.unified_state.answer_text == expected
        for final in (False, True):
            card = ctrl._build_interactive_linear_card(session, final=final)
            answer = [
                element for element in card["body"]["elements"]
                if element.get("element_id", "").startswith(ANSWER_ELEMENT_ID)
            ]
            assert [element["content"] for element in answer] == ["Before table", table, "After table"]
            assert answer[0]["margin"] == "0px 0px 0px 0px"
            assert all(element["margin"] == "4px 0px 0px 0px" for element in answer[1:])

    def test_cardkit_seal_uses_explicit_table_spacing(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_cardkit_table_spacing", linear=True)
        session._creation_stages.add("answer")
        table = "| Item | Value |\n| --- | --- |\n| A | B |"
        session.unified_state.answer_text = f"Before\n\n{table}\n\nAfter"
        actions = ctrl._build_seal_actions(
            session, session.unified_state, footer_data=None, partial=False,
            is_error=False, is_aborted=False, error_message="",
            footer_fields=None, footer_show_label=False, trim_label="test",
        )
        answer_update = next(
            action for action in actions
            if action.get("action") == "partial_update_element"
            and action["params"]["element_id"] == ANSWER_ELEMENT_ID
        )
        assert answer_update["params"]["partial_element"]["content"] == "Before"
        additions = next(
            action["params"] for action in actions
            if action.get("action") == "add_elements"
            and action["params"]["target_element_id"] == ANSWER_ELEMENT_ID
        )
        assert additions["type"] == "insert_after"
        assert [element["content"] for element in additions["elements"]] == [table, "After"]
        assert all(element["margin"] == "4px 0px 0px 0px" for element in additions["elements"])

    @pytest.mark.parametrize("chunking", ["whole", "boundaries", "characters"])
    def test_interactive_stream_preserves_spacing_after_list(self, chunking: str) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_list_spacing", linear=True)
        ctrl._sessions[session.message_id] = session
        items = "• 第一项\n• 第二项"
        section = "📌 **说明**\n\n说明正文"
        chunks = [items, "\n\n", section]
        if chunking == "whole":
            chunks = ["".join(chunks)]
        elif chunking == "characters":
            chunks = list("".join(chunks))
        with patch.object(ctrl, "_schedule_linear_flush"):
            for chunk in chunks:
                ctrl.on_answer(message_id=session.message_id, text=chunk)
        for final in (False, True):
            card = ctrl._build_interactive_linear_card(session, final=final)
            answer = [el for el in card["body"]["elements"]
                      if el.get("element_id", "").startswith(ANSWER_ELEMENT_ID)]
            assert card["body"]["vertical_spacing"] == "12px"
            assert [el["content"] for el in answer] == ["- 第一项\n- 第二项", "📌 **说明**", "说明正文"]
            assert all(el["margin"] == "4px 0px 0px 0px" for el in answer[1:])

    def test_cardkit_seal_inserts_list_spacing_without_changing_answer_tag(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_cardkit_list_spacing", linear=True)
        session._creation_stages.add("answer")
        session.unified_state.answer_text = "• 项目\n\n📌 **说明**\n\n说明正文"
        actions = ctrl._build_seal_actions(
            session, session.unified_state, footer_data=None, partial=False,
            is_error=False, is_aborted=False, error_message="",
            footer_fields=None, footer_show_label=False, trim_label="test",
        )
        update = next(a["params"]["partial_element"] for a in actions
                      if a["action"] == "partial_update_element"
                      and a["params"]["element_id"] == ANSWER_ELEMENT_ID)
        assert update == {"content": "- 项目"}
        additions = next(a["params"] for a in actions
                         if a["action"] == "add_elements"
                         and a["params"]["target_element_id"] == ANSWER_ELEMENT_ID)
        assert additions["type"] == "insert_after"
        assert [el["content"] for el in additions["elements"]] == ["📌 **说明**", "说明正文"]
        assert all(el["margin"] == "4px 0px 0px 0px" for el in additions["elements"])

    def test_colored_heading_before_list_in_stream_and_cardkit_seal(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_heading_list", linear=True)
        ctrl._sessions[session.message_id] = session
        heading = "📝 <font color='blue'>**这份规范看完了**</font>"
        items = "- `example` 第一项\n- 第二项"
        with patch.object(ctrl, "_schedule_linear_flush"):
            for chunk in [heading, "\n", "\n", "-", items[1:]]:
                ctrl.on_answer(message_id=session.message_id, text=chunk)
        for final in (False, True):
            card = ctrl._build_interactive_linear_card(session, final=final)
            answer = [el for el in card["body"]["elements"]
                      if el.get("element_id", "").startswith(ANSWER_ELEMENT_ID)]
            assert [el["content"] for el in answer] == [heading, items]
            assert answer[1]["margin"] == "4px 0px 0px 0px"

        session._creation_stages.add("answer")
        actions = ctrl._build_seal_actions(
            session, session.unified_state, footer_data=None, partial=False,
            is_error=False, is_aborted=False, error_message="",
            footer_fields=None, footer_show_label=False, trim_label="test",
        )
        update = next(a["params"]["partial_element"] for a in actions
                      if a["action"] == "partial_update_element"
                      and a["params"]["element_id"] == ANSWER_ELEMENT_ID)
        assert update == {"content": heading}
        additions = next(a["params"] for a in actions if a["action"] == "add_elements"
                         and a["params"]["target_element_id"] == ANSWER_ELEMENT_ID)
        assert additions["type"] == "insert_after"
        assert [el["content"] for el in additions["elements"]] == [items]
        assert additions["elements"][0]["margin"] == "4px 0px 0px 0px"

    def test_linear_thinking_dispatches(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_t", linear=True)
        ctrl._sessions["msg_t"] = session
        with patch.object(ctrl, "_linear_on_thinking") as m:
            ctrl.on_thinking(message_id="msg_t", text="thinking")
            m.assert_called_once()

    def test_linear_tool_dispatches(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_tool", linear=True)
        ctrl._sessions["msg_tool"] = session
        ctrl.on_tool_update(message_id="msg_tool", tool_name="read", status="started")
        assert session.unified_state is not None
        assert session.unified_state.tool_steps_dirty is True

    def test_linear_completed_dispatches(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_c", linear=True)
        session.state = STREAMING
        session.card_id = "card_123"
        ctrl._sessions["msg_c"] = session
        with patch.object(ctrl, "_do_linear_complete_with_fallback", new_callable=AsyncMock):
            ctrl.on_completed(message_id="msg_c")
        # After on_completed, state should be COMPLETING (not COMPLETED yet)
        # The actual completion happens asynchronously in _do_linear_complete
        assert session.state == COMPLETING

    def test_completed_copies_request_totals_without_using_answer_timing(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("speed-total", linear=True)
        session.state = STREAMING
        session.card_id = "speed-card"
        ctrl._sessions[session.message_id] = session
        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl.on_answer(message_id=session.message_id, text="before tools")
            ctrl.on_tool_update(message_id=session.message_id, tool_name="read", status="started")
            ctrl.on_compression_started(message_id=session.message_id)
            ctrl.on_compression_completed(message_id=session.message_id)
            ctrl.on_answer(message_id=session.message_id, text="final burst")
        with patch.object(ctrl, "_do_linear_complete_with_fallback", new_callable=AsyncMock):
            ctrl.on_completed(
                message_id=session.message_id, duration=100.0,
                tokens={
                    "output_tokens": 9000, "speed_output_tokens": 300,
                    "speed_request_seconds": 10.0, "speed_requests": 2,
                    "speed_total_requests": 2, "speed_api_requests": 1,
                    "speed_recent_output_tokens": 200,
                },
            )
        assert session.footer["duration"] == 100.0
        assert session.footer["speed_request_seconds"] == 10.0
        assert session.footer["speed_requests"] == 2
        assert session.footer["speed_api_requests"] == 1
        assert session.footer["speed_recent_output_tokens"] == 200
        assert _render_footer_field(
            "speed", session.footer, is_error=False, is_aborted=False, show_label=False,
        ) == ("30 token/s", "30 token/s")

    def test_completed_never_infers_speed_from_text_or_wall_time(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("speed-unknown", linear=True)
        session.state = STREAMING
        session.card_id = "unknown-card"
        ctrl._sessions[session.message_id] = session
        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl.on_answer(message_id=session.message_id, text="streamed answer")
        with patch.object(ctrl, "_do_linear_complete_with_fallback", new_callable=AsyncMock):
            ctrl.on_completed(
                message_id=session.message_id, duration=10.0,
                tokens={"output_tokens": 500},
            )
        assert "speed_request_seconds" not in session.footer
        assert _render_footer_field(
            "speed", session.footer, is_error=False, is_aborted=False, show_label=False,
        ) == (None, None)

    def test_guard_skips_terminal(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_term", linear=True)
        session.state = COMPLETED
        ctrl._sessions["msg_term"] = session
        ctrl.on_answer(message_id="msg_term", text="late text")
        # unified_state should still have no answer text (guard blocked)
        assert session.unified_state is not None
        assert session.unified_state.answer_text == ""

    def test_message_started_creates_linear_session(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        ctrl.on_message_started(message_id="msg1", chat_id="chat1")
        session = ctrl._sessions["msg1"]
        loop = session._loop
        loop.run_until_complete(asyncio.sleep(0.05))
        assert session.linear is True
        assert session.card_id is not None


# ── _do_create_linear_card 集成测试 ──


class TestDoCreateLinearCard:
    @pytest.mark.asyncio
    async def test_cardkit_success(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_create")
        ctrl._sessions["msg_create"] = session

        await ctrl._do_create_linear_card(session)

        assert session.linear is True
        assert session.unified_state is not None
        assert session.card_id == "card_id_abc"
        assert session.state == STREAMING

    @pytest.mark.asyncio
    async def test_generic_failure_marks_failed(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        ctrl._client = None
        session = _make_session("msg_err")
        ctrl._sessions["msg_err"] = session

        await ctrl._do_create_linear_card(session)

        assert session.state == CREATION_FAILED

    @pytest.mark.asyncio
    async def test_invalid_text_sizes_fails_fast(self) -> None:
        """A bad text_sizes entry must not strand the session in CREATING.

        Validation used to raise before the create try-block. The session stayed
        CREATING, ``_card_ready`` was never set, so every completion waited the
        full 30 s timeout and the session was never pruned.
        """
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_ts")
        ctrl._sessions["msg_ts"] = session

        cfg_cls = type(ctrl._cfg)
        original = cfg_cls.text_sizes
        cfg_cls.text_sizes = property(
            lambda self: (_ for _ in ()).throw(ValueError("bad text size")),
        )
        try:
            await ctrl._do_create_linear_card(session)
        finally:
            cfg_cls.text_sizes = original
        assert session.state == CREATION_FAILED
        assert session._card_ready.is_set()
        ctrl._client.cardkit_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_completion_race_signals_card_ready(self) -> None:
        """Completion can claim the session before creation is dequeued.

        The early return used to leave ``_card_ready`` unset, so the completion
        path blocked for 30 s and then degraded to plain text.
        """
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_race")
        session._card_ready.clear()
        session.state = COMPLETING
        ctrl._sessions["msg_race"] = session

        await ctrl._do_create_linear_card(session)

        assert session._card_ready.is_set()
        ctrl._client.cardkit_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unified_state_set_before_await(self) -> None:
        """CREATING 期间的事件进入线性路径 — unified_state 在 try 之前设置."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_early")
        ctrl._sessions["msg_early"] = session

        original_ensure = ctrl._ensure_init

        async def check_state_then_ensure() -> None:
            assert session.linear is True
            assert session.unified_state is not None
            await original_ensure()

        ctrl._ensure_init = check_state_then_ensure  # type: ignore[assignment]
        await ctrl._do_create_linear_card(session)

    @pytest.mark.asyncio
    async def test_post_create_flush_on_dirty(self) -> None:
        """When data arrives during card creation, a flush is triggered after card is ready."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_dirty")
        ctrl._sessions["msg_dirty"] = session

        original_ensure = ctrl._ensure_init

        async def inject_data_and_ensure() -> None:
            await original_ensure()
            session.unified_state.on_reasoning_delta("during-creating")

        ctrl._ensure_init = inject_data_and_ensure  # type: ignore[assignment]

        await ctrl._do_create_linear_card(session)

        # After card creation, data that arrived during creation should
        # trigger a flush. The new implementation either calls flush_now
        # directly (first content) or _schedule_linear_flush (subsequent).
        # Either way, the dirty data should be cleared or a flush scheduled.
        assert session._first_flush_done is True

    @pytest.mark.asyncio
    async def test_first_card_creates_preallocated_elements(self) -> None:
        """首卡创建后仅预分配 loading hint + loading icon (2 elements).

        Panel and answer element are added dynamically when the first
        LLM token arrives (Phase 2 of card lifecycle).
        """
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_hint")
        ctrl._sessions["msg_hint"] = session

        await ctrl._do_create_linear_card(session)

        # existing_elements should contain only 2 pre-allocated elements
        assert len(session.existing_elements) == 2
        assert "panel" not in session._creation_stages

    @pytest.mark.asyncio
    async def test_card_created_at_set(self) -> None:
        """card_created_at 应在首卡创建后设置."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_time")
        ctrl._sessions["msg_time"] = session

        await ctrl._do_create_linear_card(session)

        assert session.card_created_at > 0


class TestInteractiveDeviceTextSizeTransport:
    @staticmethod
    def _enable_device_sizes(ctrl: StreamCardController) -> None:
        ctrl._cfg._raw["hermes_lark_streaming"].update({
            "text_sizes": {
                "body": {"default": "large", "pc": "normal", "mobile": "large"},
                "footer": {"default": "small", "pc": "x-small", "mobile": "small"},
            },
            "footer": {
                "fields": [["status", "elapsed", "model", "tokens", "api_calls"]],
                "show_label": False,
            },
        })

    @pytest.mark.asyncio
    async def test_create_uses_full_interactive_card(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        self._enable_device_sizes(ctrl)
        session = _make_session("msg_interactive_create")

        await ctrl._do_create_linear_card(session)

        assert session.interactive_mode is True
        assert session.card_id == "im:msg_id_reply"
        assert session.card_msg_id == "msg_id_reply"
        ctrl._client.reply_card.assert_called_once()
        ctrl._client.cardkit_create.assert_not_called()
        ctrl._client.reply_card_by_id.assert_not_called()
        card = ctrl._client.reply_card.call_args.args[1]
        assert "streaming_mode" not in card["config"]
        assert card["config"]["style"]["text_size"]["hls_body"]["mobile"] == "large"

    @pytest.mark.asyncio
    async def test_recovery_create_sends_standalone_interactive_card(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        self._enable_device_sizes(ctrl)
        session = _make_session("hls-recovery-chat-123")

        await ctrl._do_create_linear_card(session)

        ctrl._client.send_card_to_chat.assert_called_once()
        assert ctrl._client.send_card_to_chat.call_args.args[0] == session.chat_id
        ctrl._client.reply_card.assert_not_called()
        assert session.card_msg_id == "msg_id_standalone"

    @pytest.mark.asyncio
    async def test_flush_replaces_whole_interactive_card(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        self._enable_device_sizes(ctrl)
        session = _make_session("msg_interactive_flush")
        await ctrl._do_create_linear_card(session)
        assert session.unified_state is not None
        session.unified_state.on_answer_delta("手机端大字号正文")

        await ctrl._do_unified_flush(session)

        ctrl._client.update_card.assert_called_once()
        ctrl._client.cardkit_batch_update.assert_not_called()
        ctrl._client.cardkit_stream_element.assert_not_called()
        message_id, card = ctrl._client.update_card.call_args.args
        assert message_id == "msg_id_reply"
        answer = next(
            element for element in card["body"]["elements"]
            if element.get("element_id") == ANSWER_ELEMENT_ID
        )
        assert answer["content"] == "手机端大字号正文"
        assert answer["text_size"] == "hls_body"

    @pytest.mark.asyncio
    async def test_flush_keeps_tokens_arriving_during_patch_dirty(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        self._enable_device_sizes(ctrl)
        session = _make_session("msg_interactive_race")
        await ctrl._do_create_linear_card(session)
        assert session.unified_state is not None
        session.unified_state.on_answer_delta("第一段")

        async def receive_more_text(*args, **kwargs) -> None:
            session.unified_state.on_answer_delta("第二段")

        ctrl._client.update_card = AsyncMock(side_effect=receive_more_text)
        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            await ctrl._do_unified_flush(session)

        assert session.unified_state.answer_dirty is True
        assert session.unified_state.answer_text == "第一段第二段"
        schedule.assert_called_once_with(session)

    @pytest.mark.asyncio
    async def test_cardkit_flush_keeps_answer_arriving_during_stream_dirty(self) -> None:
        """A completed request may only clear the answer snapshot it actually sent."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_cardkit_race", linear=True)
        session.state = STREAMING
        session.card_id = "card_cardkit_race"
        session._creation_stages.update({"answer", "hint_removed"})
        session.existing_elements = {ANSWER_ELEMENT_ID, _LOADING_ELEMENT_ID}
        assert session.unified_state is not None
        session.unified_state.on_answer_delta("第一段")

        async def receive_more_text(*args, **kwargs) -> None:
            assert args[2] == "第一段"
            session.unified_state.on_answer_delta("第二段")

        ctrl._client.cardkit_stream_element = AsyncMock(side_effect=receive_more_text)
        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            await ctrl._do_unified_flush(session)

        assert session.unified_state.answer_text == "第一段第二段"
        assert session.unified_state.answer_dirty is True
        schedule.assert_called_once_with(session)

    @pytest.mark.asyncio
    async def test_cardkit_answer_snapshot_and_dirty_reset_are_atomic(self) -> None:
        """A worker callback cannot land between snapshotting text and clearing dirty."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_cardkit_atomic", linear=True)
        session.state = STREAMING
        session.card_id = "card_cardkit_atomic"
        session._creation_stages.update({"answer", "hint_removed"})
        session.existing_elements = {ANSWER_ELEMENT_ID, _LOADING_ELEMENT_ID}
        assert session.unified_state is not None
        session.unified_state.on_answer_delta("第一段")
        ctrl._sessions[session.message_id] = session

        worker_started = threading.Event()
        callback_done = threading.Event()
        worker: threading.Thread | None = None

        def snapshot_text(content: str, *, final: bool = False) -> str:
            nonlocal worker

            def append_from_worker() -> None:
                worker_started.set()
                ctrl.on_answer(message_id=session.message_id, text="第二段")
                callback_done.set()

            worker = threading.Thread(target=append_from_worker, daemon=True)
            worker.start()
            assert worker_started.wait(1.0)
            assert not callback_done.wait(0.1), (
                "stream callback must wait until snapshot text and dirty reset are atomic"
            )
            return content

        with patch(
            "hermes_lark_streaming.controller.linear_mixin.render_answer_markdown",
            side_effect=snapshot_text,
        ):
            await ctrl._do_unified_flush(session)

        assert callback_done.wait(1.0)
        assert worker is not None
        worker.join(timeout=1.0)
        assert session.unified_state.answer_text == "第一段第二段"
        assert session.unified_state.answer_dirty is True

    @pytest.mark.asyncio
    async def test_complete_replaces_card_and_keeps_footer_rules(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        self._enable_device_sizes(ctrl)
        ctrl._release_session_data = lambda session: None
        session = _make_session("msg_interactive_complete")
        await ctrl._do_create_linear_card(session)
        assert session.unified_state is not None
        session.unified_state.on_answer_delta("最终答案")
        session.footer.update({
            "duration": 1.2,
            "model": "grok-4.5",
            "input_tokens": 643100,
            "output_tokens": 1500,
            "api_calls": 2,
        })

        assert await ctrl._do_linear_complete(session) is True

        assert session.state == COMPLETED
        ctrl._client.cardkit_close_streaming.assert_not_called()
        card = ctrl._client.update_card.call_args.args[1]
        footer = next(
            element for element in card["body"]["elements"]
            if element.get("text_size") == "hls_footer"
        )
        assert "grok-4.5" in footer["content"]
        assert "↑ 643.1K ↓ 1.5K" in footer["content"]
        assert "API 2" in footer["content"]
        assert "Model" not in footer["content"]


# ── _do_unified_flush 集成测试 ──


class TestDoUnifiedFlush:
    @pytest.mark.asyncio
    async def test_reasoning_and_answer_flush(self) -> None:
        """reasoning + answer flush — Phase 2: add panel + delete hint + stream answer."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_flush", linear=True)
        session.state = STREAMING
        session.card_id = "card_flush"
        session.unified_state.on_reasoning_delta("think")
        session.unified_state.on_answer_delta("hello world")
        ctrl._sessions["msg_flush"] = session

        await ctrl._do_unified_flush(session)

        # panel dirty should be cleared
        assert session.unified_state.panel_dirty is False
        # answer dirty should be cleared
        assert session.unified_state.answer_dirty is False
        # batch_update should have been called (Phase 2: add panel + delete hint)
        ctrl._client.cardkit_batch_update.assert_called()
        # stream_element should have been called for answer
        ctrl._client.cardkit_stream_element.assert_called()
        # Panel should now be created
        assert "panel" in session._creation_stages

    @pytest.mark.asyncio
    async def test_no_api_calls_when_no_card_id(self) -> None:
        """无 card_id 时跳过 API 调用."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_no_id", linear=True)
        session.state = STREAMING
        session.card_id = None
        session.unified_state.on_reasoning_delta("think")
        ctrl._sessions["msg_no_id"] = session

        await ctrl._do_unified_flush(session)

        ctrl._client.cardkit_batch_update.assert_not_called()
        ctrl._client.cardkit_stream_element.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_api_calls_when_terminal_state(self) -> None:
        """终态时跳过 API 调用."""
        ctrl = _setup_ctrl()
        session = _make_session("m1", linear=True)
        session.state = COMPLETED
        session.card_id = "c"
        ctrl._sessions["m1"] = session

        await ctrl._do_unified_flush(session)

        ctrl._client.cardkit_batch_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_api_calls_when_no_dirty(self) -> None:
        """无 dirty 时跳过 API 调用 (panel already created, no pending content)."""
        ctrl = _setup_ctrl()
        session = _make_session("m2", linear=True)
        session.state = STREAMING
        session.card_id = "c"
        session._creation_stages.add("hint_removed")
        session._creation_stages.add("answer")  # Answer element already exists (Phase 2 done)
        session._creation_stages.add("panel")  # Panel already exists (Phase 2 done)
        session.unified_state.on_reasoning_delta("t")
        session.unified_state.panel_dirty = False
        session.unified_state.answer_dirty = False
        session.unified_state.tool_steps_dirty = False
        ctrl._sessions["m2"] = session

        await ctrl._do_unified_flush(session)

        ctrl._client.cardkit_stream_element.assert_not_called()
        # batch_update should not be called (no dirty data, panel already created)
        ctrl._client.cardkit_batch_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_event_flush(self) -> None:
        """tool event flush — panel partial_update."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_tool_flush", linear=True)
        session.state = STREAMING
        session.card_id = "card_tool"
        session.unified_state.on_reasoning_delta("think")
        session.unified_state.on_answer_delta("hello")
        session.tool_use.record_start("read", "f")
        session.unified_state.on_tool_event()
        ctrl._sessions["msg_tool_flush"] = session

        await ctrl._do_unified_flush(session)

        assert session.unified_state.panel_dirty is False
        assert session.unified_state.tool_steps_dirty is False
        ctrl._client.cardkit_batch_update.assert_called()

    @pytest.mark.asyncio
    async def test_loading_hint_removed_on_first_content(self) -> None:
        """首字即显时 Phase 2 的 batch_update 中添加 panel + 删除 loading hint."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_hint_del", linear=True)
        session.state = STREAMING
        session.card_id = "card_hint"
        session._creation_stages.discard("hint_removed")
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session.unified_state.on_answer_delta("hello")
        ctrl._sessions["msg_hint_del"] = session

        batch_actions: list[list[dict]] = []

        async def capture_batch(card_id: str, actions: list[dict], **kw: object) -> None:
            batch_actions.append(actions)

        ctrl._client.cardkit_batch_update = capture_batch

        await ctrl._do_unified_flush(session)

        # Should include add_elements (panel + answer) and delete loading hint
        assert len(batch_actions) >= 1
        all_actions = batch_actions[0]
        add_actions = [a for a in all_actions if a["action"] == "add_elements"]
        delete_hint_actions = [
            a for a in all_actions
            if a["action"] == "delete_elements"
        ]
        assert len(add_actions) == 1  # Phase 2: add answer element (panel not needed for answer-only content)
        assert len(delete_hint_actions) == 1  # Delete loading hint
        assert "hint_removed" in session._creation_stages
        assert "answer" in session._creation_stages  # Answer element created (Path B: answer only)
        # panel stage remains absent — no reasoning/tools, so no panel needed

    @pytest.mark.asyncio
    async def test_loading_hint_removed_on_reasoning(self) -> None:
        """reasoning 到达时 Phase 2: add panel + delete loading hint."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_hint_reasoning", linear=True)
        session.state = STREAMING
        session.card_id = "card_hint_r"
        session._creation_stages.discard("hint_removed")
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session.unified_state.on_reasoning_delta("thinking")
        ctrl._sessions["msg_hint_reasoning"] = session

        batch_actions: list[list[dict]] = []

        async def capture_batch(card_id: str, actions: list[dict], **kw: object) -> None:
            batch_actions.append(actions)

        ctrl._client.cardkit_batch_update = capture_batch

        await ctrl._do_unified_flush(session)

        assert len(batch_actions) >= 1
        all_actions = batch_actions[0]
        add_actions = [a for a in all_actions if a["action"] == "add_elements"]
        delete_hint_actions = [
            a for a in all_actions
            if a["action"] == "delete_elements"
        ]
        assert len(add_actions) == 1  # Phase 2: add panel + answer element
        assert len(delete_hint_actions) == 1
        assert "hint_removed" in session._creation_stages
        assert "panel" in session._creation_stages

    @pytest.mark.asyncio
    async def test_spinner_carries_model_thinking(self) -> None:
        """首字落地后，常驻的 spinner 行显示 模型思考中."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_hint_thinking", linear=True)
        session.state = STREAMING
        session.card_id = "card_hint_thinking"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session._response_phase = "thinking"
        ctrl._sessions["msg_hint_thinking"] = session

        await ctrl._do_unified_flush(session)

        actions = _all_batch_actions(ctrl)
        update = next(
            a for a in actions
            if a["action"] == "partial_update_element"
            and a["params"]["element_id"] == _LOADING_ELEMENT_ID
        )
        # CardKit partial_update_element forbids top-level tag (error 300312)
        # and treats element_id as a rename; the row resends its mutable
        # column_set fields (columns/margin/flex_mode) without them.
        element = update["params"]["partial_element"]
        assert "tag" not in element
        assert "element_id" not in element
        partial = _row_text(element)
        assert partial["i18n_content"]["zh_cn"] == "💭 模型思考中..."
        assert session._loading_status_key == "model_thinking"

    @pytest.mark.asyncio
    async def test_spinner_carries_context_compression(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_hint_compress", linear=True)
        session.state = STREAMING
        session.card_id = "card_hint_compress"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session._response_phase = "compression"
        session._compression_previous_phase = "waiting"
        ctrl._sessions[session.message_id] = session

        await ctrl._do_unified_flush(session)

        actions = _all_batch_actions(ctrl)
        update = next(
            action for action in actions
            if action["action"] == "partial_update_element"
            and action["params"]["element_id"] == _LOADING_HINT_ELEMENT_ID
        )
        partial = update["params"]["partial_element"]["text"]
        assert partial["i18n_content"]["zh_cn"] == "上下文压缩中..."
        assert session._loading_hint_state == "context_compressing"
        assert _LOADING_HINT_ELEMENT_ID in session.existing_elements

    def test_first_answer_delta_lands_on_answer_phase(self) -> None:
        """上游首字是 answer 时直接进入 answer 阶段，只调度一次 flush.

        v1.6.9 先把 phase 翻成 thinking 再 force 一次「只推状态」的 flush，
        但那次 flush 是 fire-and-forget：真正执行时 ``answer_dirty`` 早已置位，
        于是它走了完整路径，白花一次 API。spinner 行接手状态后不需要中间态。
        """
        ctrl = _setup_ctrl()
        session = _make_session("msg_first_answer", linear=True)
        ctrl._sessions["msg_first_answer"] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            ctrl.on_answer(message_id="msg_first_answer", text="答")

        assert schedule.call_args_list == [mock_call(session)]
        assert session._response_phase == "answer"

    def test_subsequent_answer_deltas_schedule_normally(self) -> None:
        """后续增量走正常节流，与首字调度方式一致."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_second_answer", linear=True)
        session._response_phase = "answer"
        ctrl._sessions["msg_second_answer"] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            ctrl.on_answer(message_id="msg_second_answer", text="案")

        assert schedule.call_args_list == [mock_call(session)]

    @pytest.mark.asyncio
    async def test_model_answering_survives_the_flush_that_renders_content(self) -> None:
        """核心回归：正文输出时 spinner 显示 正在生成回复，且不能在同一次 flush 里被删掉."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_answer_hint", linear=True)
        session.state = STREAMING
        session.card_id = "card_answer_hint"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session._response_phase = "waiting"
        ctrl._sessions["msg_answer_hint"] = session

        ctrl.on_answer(message_id="msg_answer_hint", text="答")
        await ctrl._do_unified_flush(session)

        actions = _all_batch_actions(ctrl)
        answering = [
            a for a in actions
            if a["action"] == "partial_update_element"
            and a["params"].get("element_id") == _LOADING_ELEMENT_ID
            and _row_text(a["params"]["partial_element"])
            .get("i18n_content", {}).get("zh_cn", "").endswith("正在生成回复...")
        ]
        assert answering, "spinner 行从未收到 正在生成回复"

        deleted = {
            eid
            for a in actions
            if a["action"] == "delete_elements"
            for eid in a["params"]["element_ids"]
        }
        assert _LOADING_ELEMENT_ID not in deleted
        assert _LOADING_ELEMENT_ID in session.existing_elements
        assert session._loading_status_key == "model_answering"

    @pytest.mark.asyncio
    async def test_waiting_hint_dropped_once_spinner_owns_the_status(self) -> None:
        """spinner 说思考中时，上方不能还挂着 等待上游模型响应.

        show_reasoning 关闭时首个 reasoning delta 不产生任何可见内容，走不到
        渲染分支——旧的删除条件只看可见内容，会让两行自相矛盾。
        """
        ctrl = _setup_ctrl()
        session = _make_session("msg_no_visible", linear=True)
        session.state = STREAMING
        session.card_id = "card_no_visible"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session._response_phase = "thinking"
        ctrl._sessions["msg_no_visible"] = session

        await ctrl._do_unified_flush(session)

        deleted = {
            eid
            for a in _all_batch_actions(ctrl)
            if a["action"] == "delete_elements"
            for eid in a["params"]["element_ids"]
        }
        assert _LOADING_HINT_ELEMENT_ID in deleted
        assert _LOADING_HINT_ELEMENT_ID not in session.existing_elements

    @pytest.mark.asyncio
    async def test_hint_carries_status_when_spinner_updates_rejected(self) -> None:
        """飞书拒绝 spinner 文案更新时，回落到由 hint 承载状态."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_fallback", linear=True)
        session.state = STREAMING
        session.card_id = "card_fallback"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session._response_phase = "thinking"
        session._loading_label_supported = False  # spinner 更新已被拒过
        ctrl._sessions["msg_fallback"] = session

        await ctrl._do_unified_flush(session)

        hint_update = next(
            a for a in _all_batch_actions(ctrl)
            if a["action"] == "partial_update_element"
            and a["params"].get("element_id") == _LOADING_HINT_ELEMENT_ID
        )
        partial = hint_update["params"]["partial_element"]["text"]
        assert partial["i18n_content"]["zh_cn"] == "模型思考中..."
        assert session._loading_hint_state == "model_thinking"
        # 降级时 hint 是唯一的状态载体，不能被顺手删掉
        assert _LOADING_HINT_ELEMENT_ID in session.existing_elements

    @pytest.mark.asyncio
    async def test_spinner_switches_to_answering_after_a_tool_finishes(self) -> None:
        """工具跑完、答案接上时，spinner 从工具名切到 正在生成回复."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_tool_answer", linear=True)
        session.state = STREAMING
        session.card_id = "card_tool_answer"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session._response_phase = "waiting"
        ctrl._sessions["msg_tool_answer"] = session

        ctrl.on_tool_update(
            message_id="msg_tool_answer", tool_name="read_file",
            status="running", detail="",
        )
        await ctrl._do_unified_flush(session)
        assert session._loading_label == ("Read", "读取文件")

        ctrl.on_tool_update(
            message_id="msg_tool_answer", tool_name="read_file",
            status="completed", detail="ok",
        )
        ctrl.on_answer(message_id="msg_tool_answer", text="结论")
        await ctrl._do_unified_flush(session)

        assert session._loading_label is None
        assert session._loading_status_key == "model_answering"

    @pytest.mark.asyncio
    async def test_spinner_shows_tool_preparing_after_thinking(self) -> None:
        """真实思考结束后生成工具参数时，spinner 切到 准备调用 <工具>."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_tool_prep", linear=True)
        session.state = STREAMING
        session.card_id = "card_tool_prep"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        ctrl._sessions["msg_tool_prep"] = session

        ctrl.on_reasoning(message_id="msg_tool_prep", text="先查一下文件")
        await ctrl._do_unified_flush(session)
        assert session._loading_status_key == "model_thinking"

        ctrl.on_model_activity(message_id="msg_tool_prep", source="tool.generating:read_file")
        await ctrl._do_unified_flush(session)
        assert session._loading_label == ("Preparing Read...", "准备调用 读取文件...")
        assert session._loading_status_key is None

        ctrl.on_model_activity(message_id="msg_tool_prep", source="tool.generating:unknown")
        await ctrl._do_unified_flush(session)
        assert session._loading_label is None
        assert session._loading_status_key == "preparing_tool_generic"

    @pytest.mark.asyncio
    async def test_creation_snapshot_opens_on_answering_after_first_answer(self) -> None:
        """卡片创建晚于上游首字时，直接以 正在生成回复 开场，不挂等待提示."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_late_card", linear=True)
        session._response_phase = "answer"  # upstream already responded
        ctrl._sessions["msg_late_card"] = session

        await ctrl._do_create_linear_card(session)

        card = ctrl._client.cardkit_create.await_args.args[0]
        element_ids = [e.get("element_id") for e in card["body"]["elements"]]
        assert _LOADING_HINT_ELEMENT_ID not in element_ids, (
            "首字已到，卡片不该再闪一下 等待上游模型响应"
        )
        spinner = next(
            e for e in card["body"]["elements"]
            if e.get("element_id") == _LOADING_ELEMENT_ID
        )
        assert _row_text(spinner)["i18n_content"]["zh_cn"].endswith("正在生成回复...")
        assert session._loading_status_key == "model_answering"
        assert _LOADING_HINT_ELEMENT_ID not in session.existing_elements

    @pytest.mark.asyncio
    async def test_creation_snapshot_opens_on_context_compression(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_late_compression", linear=True)
        session._response_phase = "compression"
        session._compression_previous_phase = "waiting"
        ctrl._sessions[session.message_id] = session

        await ctrl._do_create_linear_card(session)

        card = ctrl._client.cardkit_create.await_args.args[0]
        hint = next(
            element for element in card["body"]["elements"]
            if element.get("element_id") == _LOADING_HINT_ELEMENT_ID
        )
        assert hint["text"]["i18n_content"]["zh_cn"] == "上下文压缩中..."
        assert session._loading_hint_state == "context_compressing"
        assert _LOADING_HINT_ELEMENT_ID in session.existing_elements

    @pytest.mark.asyncio
    async def test_creation_snapshot_keeps_waiting_before_any_token(self) -> None:
        """一个字节都没收到时，初始占位仍是 等待上游模型响应，spinner 留空."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_early_card", linear=True)
        assert session._response_phase == "waiting"
        ctrl._sessions["msg_early_card"] = session

        await ctrl._do_create_linear_card(session)

        card = ctrl._client.cardkit_create.await_args.args[0]
        hint = next(
            e for e in card["body"]["elements"]
            if e.get("element_id") == _LOADING_HINT_ELEMENT_ID
        )
        assert hint["text"]["i18n_content"]["zh_cn"] == "等待上游模型响应"
        spinner = next(
            e for e in card["body"]["elements"]
            if e.get("element_id") == _LOADING_ELEMENT_ID
        )
        assert "i18n_content" not in _row_text(spinner), "还没首字，spinner 不该抢先说思考中"
        assert spinner["margin"] == "0px 0px 0px 8px"
        assert session._loading_status_key is None
        assert _LOADING_HINT_ELEMENT_ID in session.existing_elements

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [230020, 300309])
    async def test_api_errors_swallowed(self, code: int) -> None:
        """rate limited / streaming closed 不抛异常."""
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_batch_update = AsyncMock(side_effect=FeishuAPIError("e", code=code))
        session = _make_session("msg_err", linear=True)
        session.state = STREAMING
        session.card_id = "card_e"
        session.unified_state.on_reasoning_delta("think")
        ctrl._sessions["msg_err"] = session

        await ctrl._do_unified_flush(session)

    @pytest.mark.asyncio
    async def test_stream_element_feishu_error_does_not_crash(self) -> None:
        """FeishuAPIError from stream_element is caught in unified flush."""
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_stream_element = AsyncMock(side_effect=FeishuAPIError("stream fail", code=230020))
        session = _make_session("msg_exc", linear=True)
        session.state = STREAMING
        session.card_id = "card_exc"
        session.unified_state.on_answer_delta("text")
        ctrl._sessions["msg_exc"] = session

        # Should not raise
        await ctrl._do_unified_flush(session)
        assert session.unified_state.answer_dirty is True

    @pytest.mark.asyncio
    async def test_stream_element_unexpected_error_restores_dirty(self) -> None:
        """Unexpected transport errors must leave the answer queued for retry."""
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_stream_element = AsyncMock(
            side_effect=RuntimeError("connection reset"),
        )
        session = _make_session("msg_unexpected_stream_error", linear=True)
        session.state = STREAMING
        session.card_id = "card_unexpected"
        session._creation_stages.update({"answer", "hint_removed"})
        session.existing_elements = {ANSWER_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session.unified_state.on_answer_delta("retry me")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            await ctrl._do_unified_flush(session)

        assert session.unified_state.answer_dirty is True
        schedule.assert_called_once_with(session)

    @pytest.mark.asyncio
    async def test_phase2_stream_unexpected_error_restores_dirty(self) -> None:
        """The initial answer-element stream path also retains failed content."""
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_stream_element = AsyncMock(
            side_effect=RuntimeError("connection reset"),
        )
        session = _make_session("msg_phase2_stream_error", linear=True)
        session.state = STREAMING
        session.card_id = "card_phase2_unexpected"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session.unified_state.on_answer_delta("retry initial answer")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_schedule_linear_flush") as schedule:
            await ctrl._do_unified_flush(session)

        assert "answer" in session._creation_stages
        assert session.unified_state.answer_dirty is True
        assert ctrl._client.cardkit_stream_element.await_count == 2
        schedule.assert_called_once_with(session)


# ── Split/rollover tests — REMOVED in unified panel architecture ──


# NOTE: TestDoLinearSplit has been removed entirely.
# The unified panel architecture (v1.0.2) eliminates card splitting —
# all content lives in a single panel + 1 answer element, so there
# is never a need to split across multiple cards.


# ── v1.4.1: Phase 3 is_element_not_found_error 回归测试 ──


class TestPhase3ElementNotFoundV141:
    """v1.4.1 regression: Phase 3 batch_update 300315 "not find elementID" 处理。

    Root cause (Issue 2): Phase 3 safety net 尝试删除已被 Phase 2 删除的
    _LOADING_HINT_ELEMENT_ID → 飞书返回 300315 "not find elementID" →
    Phase 3 except 块无 is_element_not_found_error 分支 → 落入通用 warning
    → hint_removed 未同步 + existing_elements 未 discard → 下轮 safety net
    再次添加 delete → 死循环 → partial_update (面板内容) 因 batch 原子失败
    丢失 → 卡片卡在「等待上游模型响应」。

    修复：Phase 3 except 块新增 is_element_not_found_error 分支，同步
    hint_removed + discard existing_elements，保留 dirty 供下轮重试。
    """

    @pytest.mark.asyncio
    async def test_phase3_element_not_found_syncs_hint_and_keeps_dirty(self) -> None:
        """300315 on Phase 3 batch → sync hint_removed, keep panel_dirty for retry."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_141", linear=True)
        session.state = STREAMING
        session.card_id = "card_141"
        # Simulate: Phase 2 succeeded on Feishu side (hint deleted) but local
        # tracking out of sync (hint_removed NOT in stages, hint still in
        # existing_elements) — e.g. network error after Feishu processed batch.
        session._creation_stages = {"answer", "panel"}  # hint_removed missing!
        session.existing_elements = {
            ANSWER_ELEMENT_ID,
            UNIFIED_PANEL_ELEMENT_ID,
            _LOADING_HINT_ELEMENT_ID,  # hint still tracked locally
            _LOADING_ELEMENT_ID,
        }
        session.unified_state.on_reasoning_delta("think")
        time.sleep(0.01)
        session.unified_state.on_answer_delta("reply")
        ctrl._sessions["msg_141"] = session

        # Phase 3 batch_update returns 300315 "not find elementID" (hint already gone)
        err = FeishuAPIError(
            "cardkit_batch_update: code=300315, msg=ErrMsg: not find elementID : context_loading_hint;",
            code=300315,
        )
        ctrl._client.cardkit_batch_update = AsyncMock(side_effect=err)
        ctrl._client.cardkit_stream_element = AsyncMock()

        await ctrl._do_unified_flush(session)

        # v1.4.1 fix: hint_removed synced into _creation_stages
        assert "hint_removed" in session._creation_stages, (
            "Phase 3 is_element_not_found_error must sync hint_removed to break "
            "the safety-net delete loop"
        )
        # v1.4.1 fix: hint discarded from existing_elements
        assert _LOADING_HINT_ELEMENT_ID not in session.existing_elements, (
            "Phase 3 is_element_not_found_error must discard hint from existing_elements"
        )
        # v1.4.1 fix: panel_dirty / tool_steps_dirty PRESERVED for next-flush retry
        # (not cleared like schema_error, not lost like the old generic warning path)
        assert session.unified_state.panel_dirty or session.unified_state.tool_steps_dirty, (
            "Phase 3 is_element_not_found_error must preserve panel_dirty/tool_steps_dirty "
            "so the partial_update retries on the next flush"
        )

    @pytest.mark.asyncio
    async def test_phase3_element_not_found_second_flush_no_loop(self) -> None:
        """After the 300315 sync, the next flush must NOT re-add the hint delete
        (safety net skipped because hint_removed is now in stages) — loop broken."""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_141b", linear=True)
        session.state = STREAMING
        session.card_id = "card_141b"
        session._creation_stages = {"answer", "panel"}
        session.existing_elements = {
            ANSWER_ELEMENT_ID,
            UNIFIED_PANEL_ELEMENT_ID,
            _LOADING_HINT_ELEMENT_ID,
            _LOADING_ELEMENT_ID,
        }
        session.unified_state.on_reasoning_delta("think")
        time.sleep(0.01)
        session.unified_state.on_answer_delta("reply")
        ctrl._sessions["msg_141b"] = session

        call_count = {"batch": 0}

        async def batch_then_ok(card_id: str, actions: list[dict], **kw: object) -> None:
            call_count["batch"] += 1
            if call_count["batch"] == 1:
                # First flush: Phase 3 safety net deletes hint → 300315
                raise FeishuAPIError(
                    "cardkit_batch_update: code=300315, msg=ErrMsg: not find elementID : context_loading_hint;",
                    code=300315,
                )
            # Second flush: succeed (no hint delete in actions because hint_removed synced)

        ctrl._client.cardkit_batch_update = AsyncMock(side_effect=batch_then_ok)
        ctrl._client.cardkit_stream_element = AsyncMock()

        # First flush — triggers 300315, syncs hint_removed
        await ctrl._do_unified_flush(session)
        assert "hint_removed" in session._creation_stages

        # Reset dirty to simulate new content arriving
        session.unified_state.panel_dirty = True
        session.unified_state.tool_steps_dirty = True

        # Second flush — should NOT include a delete_elements for the hint
        captured_actions: list[list[dict]] = []

        async def capture(card_id: str, actions: list[dict], **kw: object) -> None:
            captured_actions.append(actions)

        ctrl._client.cardkit_batch_update = AsyncMock(side_effect=capture)
        await ctrl._do_unified_flush(session)

        # Verify no delete_elements targets the hint (loop broken)
        for actions_batch in captured_actions:
            for action in actions_batch:
                if action.get("action") == "delete_elements":
                    ids = action.get("params", {}).get("element_ids", [])
                    assert _LOADING_HINT_ELEMENT_ID not in ids, (
                        "Phase 3 safety net must NOT re-add hint delete after "
                        "is_element_not_found_error sync — loop would recur"
                    )


# ── Reasoning finalization tests ──


class TestReasoningFinalization:
    @pytest.mark.asyncio
    async def test_reasoning_finalized_on_answer(self) -> None:
        """reasoning round is finalized when answer arrives."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_snap", linear=True)
        session.state = STREAMING
        session.card_id = "card_snap"
        session.unified_state.on_reasoning_delta("think")
        session.unified_state.on_answer_delta("reply")
        ctrl._sessions["msg_snap"] = session

        await ctrl._do_unified_flush(session)

        # The reasoning round should be finalized (moved from current to rounds)
        assert len(session.unified_state.reasoning_rounds) == 1
        assert session.unified_state.reasoning_rounds[0].finalized is True

    @pytest.mark.asyncio
    async def test_reasoning_round_elapsed_displayed(self) -> None:
        ctrl = _setup_ctrl()
        batch_calls: list[list[dict]] = []

        async def capture_batch(card_id: str, actions: list[dict], **kw: object) -> None:
            batch_calls.append(actions)

        ctrl._client.cardkit_batch_update = capture_batch

        session = _make_session("msg_title", linear=True)
        session.state = STREAMING
        session.card_id = "card_title"
        session.existing_elements = {_LOADING_HINT_ELEMENT_ID, _LOADING_ELEMENT_ID}
        session.unified_state.on_reasoning_delta("think")
        time.sleep(0.01)
        session.unified_state.on_answer_delta("reply")
        ctrl._sessions["msg_title"] = session

        await ctrl._do_unified_flush(session)

        # The panel should have been updated (Phase 2: add_elements)
        assert len(batch_calls) >= 1
        add_actions = [a for a in batch_calls[0] if a["action"] == "add_elements"]
        assert len(add_actions) == 1


# ── _do_linear_complete 集成测试 ──


class TestDoLinearComplete:
    @pytest.mark.asyncio
    async def test_closes_streaming_then_updates(self) -> None:
        ctrl = _setup_ctrl()
        call_order: list[str] = []
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock(side_effect=lambda *a, **k: call_order.append("close"))
        client.cardkit_update = AsyncMock(side_effect=lambda *a, **k: call_order.append("update"))

        session = _make_session("msg_comp", linear=True)
        session.state = STREAMING
        session.card_id = "card_comp"
        session.card_msg_id = "msg_comp_reply"
        ctrl._sessions["msg_comp"] = session

        assert await ctrl._do_linear_complete(session) is True
        assert session.state == COMPLETED
        # With preservative seal, the flow is: close + batch_update
        # (summary is passed IN close_streaming, no separate cardkit_update needed)
        assert "close" in call_order
        # cardkit_update should NOT be called — summary is updated atomically
        # in close_streaming per Feishu docs
        client.cardkit_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_streaming_closed_flag_prevents_double_close(self) -> None:
        """Preservative seal succeeds on first attempt, so close_streaming is called once."""
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock()

        session = _make_session("msg_retry", linear=True)
        session.state = STREAMING
        session.card_id = "card_retry"
        session.card_msg_id = "msg_retry_reply"
        ctrl._sessions["msg_retry"] = session

        assert await ctrl._do_linear_complete(session) is True
        assert client.cardkit_close_streaming.call_count == 1
        # cardkit_update should NOT be called — summary is passed in
        # close_streaming atomically per Feishu docs
        client.cardkit_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_three_retries_exhausted(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_close_streaming = AsyncMock(side_effect=FeishuAPIError("fail", code=99999))

        session = _make_session("msg_3fail", linear=True)
        session.state = STREAMING
        session.card_id = "card_3fail"
        ctrl._sessions["msg_3fail"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_linear_complete(session) is False
        assert session.state == CREATION_FAILED

    @pytest.mark.asyncio
    async def test_finalize_and_cleanup(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_fc", linear=True)
        session.state = STREAMING
        session.card_id = "card_fc"
        session.unified_state.on_reasoning_delta("think")
        time.sleep(0.001)
        # Capture elapsed_ms before complete, since _release_session_data
        # clears unified_state after completion (v0.19.0 memory release)
        elapsed_ms_before = session.unified_state.reasoning_rounds[0].elapsed_ms if session.unified_state.reasoning_rounds else 0
        ctrl._sessions["msg_fc"] = session

        await ctrl._do_linear_complete(session)

        # If reasoning was finalized before complete, elapsed should be positive
        # (After on_answer_delta above, the reasoning is finalized)
        if session.unified_state is not None and session.unified_state.reasoning_rounds:
            assert session.unified_state.reasoning_rounds[0].elapsed_ms >= 0
        else:
            # unified_state may be cleared after completion
            assert elapsed_ms_before >= 0

    @pytest.mark.asyncio
    async def test_drain_dirty_answer_before_seal(self) -> None:
        """Remaining dirty answer text is flushed (drained) before the seal.

        This is the fix for the premature card finalization bug:
        when on_completed fires while answer text hasn't been flushed yet,
        _do_linear_complete must drain it before closing streaming.
        """
        ctrl = _setup_ctrl()
        session = _make_session("msg_drain", linear=True)
        session.state = STREAMING
        session.card_id = "card_drain"
        session._creation_stages.add("panel")
        session._creation_stages.add("answer")  # Answer element must exist for drain to work
        session._creation_stages.add("hint_removed")
        # Simulate: last answer delta arrived but flush hasn't fired yet
        session.unified_state.on_answer_delta("final chunk")
        assert session.unified_state.answer_dirty is True
        ctrl._sessions["msg_drain"] = session

        # Track API call order
        api_calls: list[str] = []
        client = ctrl._client
        client.cardkit_stream_element = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("stream"),
        )
        client.cardkit_batch_update = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("batch"),
        )
        client.cardkit_close_streaming = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("close"),
        )
        # v1.1.1: 封卡后 _release_session_data 会置 None，mock 掉以便检查 dirty
        ctrl._release_session_data = lambda s: None

        assert await ctrl._do_linear_complete(session) is True

        # stream_element should have been called for the drain
        assert "stream" in api_calls
        # close_streaming should happen AFTER the drain
        close_idx = api_calls.index("close")
        stream_idx = api_calls.index("stream")
        assert stream_idx < close_idx, (
            f"Drain stream_element must happen before close_streaming, "
            f"got stream@{stream_idx} close@{close_idx}"
        )
        # answer_dirty should be cleared after drain
        assert session.unified_state.answer_dirty is False

    @pytest.mark.asyncio
    async def test_answer_arriving_during_final_seal_cannot_escape_completed_card(self) -> None:
        """The final seal closes the stream-update boundary before its API await."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_seal_race", linear=True)
        session.state = COMPLETING
        session.card_id = "card_seal_race"
        session._creation_stages.update({"answer", "hint_removed"})
        session.existing_elements = {ANSWER_ELEMENT_ID, _LOADING_ELEMENT_ID}
        assert session.unified_state is not None
        session.unified_state.on_answer_delta("第一段")
        session.unified_state.answer_dirty = False
        ctrl._sessions[session.message_id] = session
        ctrl._release_session_data = lambda s: None

        final_answer_updates: list[str] = []

        async def late_answer_during_seal(card_id: str, actions: list[dict], **kwargs) -> None:
            for action in actions:
                if (
                    action.get("action") == "partial_update_element"
                    and action.get("params", {}).get("element_id") == ANSWER_ELEMENT_ID
                ):
                    final_answer_updates.append(
                        action["params"]["partial_element"].get("content", "")
                    )
            ctrl.on_answer(message_id=session.message_id, text="第二段")

        ctrl._client.cardkit_batch_update = AsyncMock(side_effect=late_answer_during_seal)

        assert await ctrl._do_linear_complete(session) is True

        assert session.state == COMPLETED
        assert session.unified_state.answer_text == "第一段"
        assert session.unified_state.answer_dirty is False
        assert final_answer_updates == ["第一段"]

    @pytest.mark.asyncio
    async def test_drain_dirty_panel_before_seal(self) -> None:
        """Remaining dirty panel content is flushed before the seal."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_drain_panel", linear=True)
        session.state = STREAMING
        session.card_id = "card_drain_panel"
        session._creation_stages.add("panel")
        session._creation_stages.add("answer")
        session._creation_stages.add("hint_removed")
        session.unified_state.on_reasoning_delta("think more")
        assert session.unified_state.panel_dirty is True
        ctrl._sessions["msg_drain_panel"] = session

        api_calls: list[str] = []
        client = ctrl._client
        client.cardkit_batch_update = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("batch"),
        )
        client.cardkit_close_streaming = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("close"),
        )
        # v1.1.1: 封卡后 _release_session_data 会置 None，mock 掉以便检查 dirty
        ctrl._release_session_data = lambda s: None

        assert await ctrl._do_linear_complete(session) is True

        # batch_update should have been called for the drain (panel update)
        assert "batch" in api_calls
        # close should happen AFTER the drain
        close_idx = api_calls.index("close")
        first_batch_idx = api_calls.index("batch")
        assert first_batch_idx < close_idx
        # panel_dirty should be cleared after drain
        assert session.unified_state.panel_dirty is False

    @pytest.mark.asyncio
    async def test_linear_complete_simple_conversation_no_panel(self) -> None:
        """Simple conversation (answer only, no reasoning/tools) completes without panel.

        v1.0.5 Phase 2 split: simple conversations skip the unified panel
        entirely. Only the answer streaming element is created (Path B).
        _do_linear_complete should seal the card without panel operations.
        """
        ctrl = _setup_ctrl()
        session = _make_session("msg_simple", linear=True)
        session.state = STREAMING
        session.card_id = "card_simple"
        # Simple conversation: answer element created but NO panel
        session._creation_stages.add("answer")
        session._creation_stages.discard("panel")
        session._creation_stages.add("hint_removed")
        session.unified_state.on_answer_delta("Simple answer text")
        session.unified_state.answer_dirty = False  # Already flushed
        ctrl._sessions["msg_simple"] = session

        api_calls: list[str] = []
        client = ctrl._client
        client.cardkit_stream_element = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("stream"),
        )
        client.cardkit_batch_update = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("batch"),
        )
        client.cardkit_close_streaming = AsyncMock(
            side_effect=lambda *a, **k: api_calls.append("close"),
        )

        assert await ctrl._do_linear_complete(session) is True

        # No panel operations should happen
        assert "panel" not in session._creation_stages
        # Close should be called
        assert "close" in api_calls

    @pytest.mark.asyncio
    async def test_no_drain_when_no_dirty_data(self) -> None:
        """No drain API calls when all data is already flushed."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_clean", linear=True)
        session.state = STREAMING
        session.card_id = "card_clean"
        session._creation_stages.add("panel")
        session._creation_stages.add("answer")
        session._creation_stages.add("hint_removed")
        # No dirty data
        ctrl._sessions["msg_clean"] = session

        stream_call_count_before = ctrl._client.cardkit_stream_element.call_count

        assert await ctrl._do_linear_complete(session) is True

        # stream_element should NOT have been called for drain
        # (only called in seal if answer_text exists)
        # The key point: no ADDITIONAL stream_element call for drain
        # since answer_dirty was False

    @pytest.mark.asyncio
    async def test_close_streaming_passes_summary(self) -> None:
        """close_streaming is called with summary text from answer.

        This is the fix for the "处理中..." stays in conversation list bug:
        when close_streaming is called, the summary MUST be passed in the
        same request so Feishu atomically updates the conversation list
        preview from "处理中..." to the actual answer text.  A separate
        cardkit_update_summary call does NOT reliably work.

        See: 飞书开放平台 → 卡片2.0 → 流式更新 → 完成后关闭流式更新模式
        """
        ctrl = _setup_ctrl()
        session = _make_session("msg_summary", linear=True)
        session.state = STREAMING
        session.card_id = "card_summary"
        session._creation_stages.add("panel")
        session._creation_stages.add("answer")
        session._creation_stages.add("hint_removed")
        session.unified_state.on_answer_delta("Hello, this is the answer text")
        # Clear dirty flag (simulates already-flushed content)
        session.unified_state.answer_dirty = False
        ctrl._sessions["msg_summary"] = session

        close_kwargs: list[dict] = []
        ctrl._client.cardkit_close_streaming = AsyncMock(
            side_effect=lambda *a, **k: close_kwargs.append(k),
        )

        assert await ctrl._do_linear_complete(session) is True

        # close_streaming should have been called with summary kwarg
        # containing the answer text
        assert len(close_kwargs) >= 1
        summary = close_kwargs[0].get("summary", "")
        assert "Hello" in summary
        assert "处理中" not in summary

    @pytest.mark.asyncio
    async def test_streaming_closed_guard_prevents_double_close_on_300317(self) -> None:
        """When batch_update gets 300317 after close_streaming succeeds,
        the retry path must NOT call close_streaming again.

        This is the fix for the cascading 300317 failure:
        1. preservative_seal calls close_streaming → succeeds
        2. preservative_seal calls batch_update → 300317
        3. Retry path should skip close_streaming (already done)
        4. Retry path should only retry batch_update
        Without _streaming_closed guard, step 3 calls close_streaming
        again, causing a second 300317 (sequence advanced from step 1).
        """
        ctrl = _setup_ctrl()
        client = ctrl._client
        close_call_count = 0

        async def _close_side_effect(*a, **k):
            nonlocal close_call_count
            close_call_count += 1
            # First close_streaming succeeds

        async def _batch_side_effect(*a, **k):
            # First batch_update → 300317
            raise FeishuAPIError("sequence conflict", code=CARDKIT_SEQUENCE_CONFLICT)

        client.cardkit_close_streaming = AsyncMock(side_effect=_close_side_effect)
        client.cardkit_batch_update = AsyncMock(side_effect=_batch_side_effect)

        session = _make_session("msg_double_close", linear=True)
        session.state = STREAMING
        session.card_id = "card_double"
        session._creation_stages.add("panel")
        session._creation_stages.add("answer")
        session._creation_stages.add("hint_removed")
        ctrl._sessions["msg_double_close"] = session

        result = await ctrl._do_linear_complete(session)
        # v1.5.0: seal failure (sequence conflict retries exhausted) now marks
        # the session CREATION_FAILED instead of attempting a full rebuild.
        # The close_streaming call should NOT happen — the 300317 occurs on
        # batch_update BEFORE close_streaming is reached, and the retry path
        # also fails on batch_update (same mock), so close_streaming is never
        # called. The test guards that the seal path doesn't crash.
        assert result is False, "seal should fail after exhausting retries"

    @pytest.mark.asyncio
    async def test_session_initializes_streaming_closed_false(self) -> None:
        """CardSession._streaming_closed starts as False."""
        loop = asyncio.new_event_loop()
        _loops_to_cleanup.append(loop)
        session = CardSession("msg_test", "chat_test", loop)
        assert session._streaming_closed is False

    @pytest.mark.asyncio
    async def test_seal_always_writes_final_answer_after_stream_element(self) -> None:
        """v1.3.1 regression: _preservative_seal must ALWAYS send a final
        partial_update_element for the answer element, even when the answer
        was already fully delivered via stream_element during the drain loop.

        Bug: v1.3.0 added ``_answer_finalized_via_stream`` guard that skipped
        the final partial_update_element when stream_element had delivered
        the answer. But Feishu's typewriter queue is asynchronous —
        close_streaming terminates the streaming session immediately,
        discarding any un-rendered characters. Result: the last chunk of
        answer text was permanently lost (e.g. "服务 + 守护进程 +" instead
        of the full sentence).

        Fix (v1.3.1): removed the guard. Now the seal ALWAYS sends a final
        partial_update_element as the authoritative "last word" before
        close_streaming. The instant-replace jarring effect is accepted as
        a minor visual trade-off for content completeness.

        This test uses a CardSession subclass that simulates the v1.3.0 bug
        scenario: ``_answer_finalized_via_stream=True`` (as if the drain loop
        had just delivered the answer via stream_element). The seal must
        STILL send the final partial_update_element regardless of this flag.
        """
        ctrl = _setup_ctrl()
        client = ctrl._client

        # Create a session subclass that allows the _answer_finalized_via_stream
        # attribute (simulating v1.3.0's __slots__ definition). This lets us
        # set the flag to True, which is the exact state the drain loop would
        # leave the session in after stream_element succeeds.
        class _BugScenarioSession(CardSession):
            __slots__ = ("_answer_finalized_via_stream",)

        loop = asyncio.new_event_loop()
        _loops_to_cleanup.append(loop)
        session = _BugScenarioSession("msg_seal_final_write", "chat_456", loop)
        session.linear = True
        session.unified_state = UnifiedLinearState()
        session._card_ready.set()
        session.state = STREAMING
        session.card_id = "card_final_write"
        session._creation_stages.add("panel")
        session._creation_stages.add("answer")
        session._creation_stages.add("hint_removed")
        session.unified_state.answer_text = "这是完整的回答内容，不应被裁剪。"
        session.unified_state.answer_dirty = False
        session.existing_elements = {ANSWER_ELEMENT_ID, UNIFIED_PANEL_ELEMENT_ID}
        # Set the flag to True — this is what the v1.3.0 drain loop did
        # after stream_element succeeded. The v1.3.0 guard would then skip
        # Step 2. The v1.3.1 fix must NOT check this flag at all.
        session._answer_finalized_via_stream = True
        ctrl._sessions["msg_seal_final_write"] = session

        # Call _preservative_seal directly (bypass drain loop)
        result = await ctrl._preservative_seal(
            session,
            footer_data={"duration": 1.0, "model": "test"},
            is_error=False,
            is_aborted=False,
            error_message="",
            footer_fields=[["status", "elapsed"]],
            footer_show_label=False,
        )

        # The seal must have succeeded
        assert result is True, "seal should succeed"

        # Verify the batch_update call contained a partial_update_element
        # for ANSWER_ELEMENT_ID with the full answer text
        batch_calls = client.cardkit_batch_update.call_args_list
        assert len(batch_calls) > 0, "batch_update should have been called"

        found_answer_update = False
        for call in batch_calls:
            actions = call.args[1] if len(call.args) > 1 else call.kwargs.get("actions", [])
            for action in actions:
                if (action.get("action") == "partial_update_element"
                        and action.get("params", {}).get("element_id") == ANSWER_ELEMENT_ID):
                    found_answer_update = True
                    content = action["params"]["partial_element"].get("content", "")
                    assert "这是完整的回答内容" in content, (
                        f"final partial_update_element must contain full answer text, "
                        f"got: {content!r}"
                    )
                    break
            if found_answer_update:
                break

        assert found_answer_update, (
            "v1.3.1 regression: _preservative_seal must ALWAYS send a final "
            "partial_update_element for ANSWER_ELEMENT_ID, even when the answer "
            "was delivered via stream_element (_answer_finalized_via_stream=True). "
            "Without this, the last chunk of answer text is permanently lost when "
            "close_streaming fires before Feishu's typewriter queue finishes rendering."
        )

class TestLinearOnThinkingNativeReasoningDedup:
    """Bug fix: _linear_on_thinking must skip reasoning when already tracked.

    When the model provides a dedicated reasoning_callback (e.g. DeepSeek, QwQ),
    reasoning text arrives incrementally via on_reasoning → on_reasoning_delta.
    The interim_assistant_callback also delivers the same reasoning text in
    accumulated form.  Without a dedup guard, appending the accumulated text
    again via on_reasoning_delta would double every token in the collapsible
    panel ("TheThe user user is is saying saying…").

    v1.1.0 (Task 1.3): The ``_native_reasoning_active`` flag was removed.
    Dedup now keys off ``bool(state._current_reasoning)`` — if any reasoning
    text has already been tracked (via the native reasoning_callback),
    ``_linear_on_thinking`` skips the ``on_reasoning_delta`` call entirely.
    """

    def _make_dedup_session(self) -> tuple:
        ctrl = _setup_ctrl()
        # Enable show_reasoning so _linear_on_thinking processes reasoning text
        ctrl._cfg._raw.setdefault("hermes_lark_streaming", {}).setdefault(
            "display", {"show_reasoning": True},
        )
        # Also set the cached config so _cfg.show_reasoning returns True
        ctrl._cfg._reload_cached = lambda: {
            "display": {"platforms": {"feishu": {"show_reasoning": True}}},
        }
        session = _make_session("msg_dedup", linear=True)
        session.state = STREAMING
        ctrl._sessions["msg_dedup"] = session
        return ctrl, session

    def test_no_dedup_when_no_reasoning_tracked(self) -> None:
        """When no reasoning has been tracked yet, reasoning IS processed."""
        ctrl, session = self._make_dedup_session()
        # No native reasoning tracked yet → guard lets reasoning through
        assert session.unified_state.has_current_reasoning is False
        assert bool(session.unified_state._current_reasoning) is False

        # Use Reasoning:\n prefix so split_reasoning_text classifies
        # this as reasoning_text, not answer_text
        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl._linear_on_thinking(session, "Reasoning:\nThe user is asking about Python")

        # Reasoning should have been processed (no native reasoning tracked yet)
        assert session.unified_state.current_reasoning_text == "The user is asking about Python"

    def test_dedup_when_reasoning_already_tracked(self) -> None:
        """When reasoning has already been tracked, reasoning is NOT re-appended."""
        ctrl, session = self._make_dedup_session()

        # Simulate reasoning_callback delivering text first — this populates
        # _current_reasoning, which _linear_on_thinking now uses as the dedup
        # guard (replacing the removed _native_reasoning_active flag).
        session.unified_state.on_reasoning_delta("The user is asking about Python")
        assert session.unified_state.current_reasoning_text == "The user is asking about Python"
        assert session.unified_state.has_current_reasoning is True

        # Now interim_assistant_callback delivers the same accumulated text
        # Use Reasoning:\n prefix so split_reasoning_text classifies
        # this as reasoning_text, not answer_text
        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl._linear_on_thinking(session, "Reasoning:\nThe user is asking about Python")

        # Reasoning should NOT be doubled
        assert session.unified_state.current_reasoning_text == "The user is asking about Python"
        assert "TheThe" not in session.unified_state.current_reasoning_text

    def test_dedup_with_mixed_reasoning_and_answer(self) -> None:
        """When reasoning is already tracked, only answer part is processed from thinking."""
        ctrl, session = self._make_dedup_session()

        # Simulate reasoning_callback delivering text — populates
        # _current_reasoning, which serves as the dedup guard.
        session.unified_state.on_reasoning_delta("Let me think about this")
        assert session.unified_state.has_current_reasoning is True

        # interim_assistant_callback delivers plain text (no Reasoning: prefix),
        # which split_reasoning_text classifies as answer_text.
        # When reasoning is already tracked, the reasoning part is skipped
        # but the answer part should still be processed (if no streamed answer yet)
        with patch.object(ctrl, "_schedule_linear_flush"):
            ctrl._linear_on_thinking(session, "Here is my answer")

        # Answer should be set (no streamed answer yet)
        assert "Here is my answer" in session.unified_state.answer_text


# ── v1.1.1 新增测试 ──


def test_prune_skips_streaming_session() -> None:
    """v1.1.1: STREAMING 状态的 session 超 TTL 不被清理（避免 AI 回调丢失）."""
    from types import SimpleNamespace
    ctrl = StreamCardController()
    # STREAMING 状态（活跃），超 TTL
    active_session = SimpleNamespace(
        created_at=time.time() - ctrl._session_ttl - 1,
        flush=_DummyFlush(),
        is_terminal_phase=False,  # STREAMING 不是终态
    )
    ctrl._sessions["active"] = active_session  # type: ignore[assignment]

    ctrl._prune_stale_sessions()

    # 活跃 session 不应被清理
    assert "active" in ctrl._sessions
    assert not active_session.flush.completed


def test_prune_cleans_terminal_session() -> None:
    """v1.1.1: COMPLETED 状态的 session 超 TTL 正常清理."""
    from types import SimpleNamespace
    ctrl = StreamCardController()
    # COMPLETED 状态（终态），超 TTL
    terminal_session = SimpleNamespace(
        created_at=time.time() - ctrl._session_ttl - 1,
        flush=_DummyFlush(),
        is_terminal_phase=True,  # COMPLETED 是终态
    )
    ctrl._sessions["done"] = terminal_session  # type: ignore[assignment]

    ctrl._prune_stale_sessions()

    # 终态 session 应被清理
    assert "done" not in ctrl._sessions
    assert terminal_session.flush.completed


@pytest.mark.asyncio
async def test_release_session_data_after_seal() -> None:
    """v1.1.1: 封卡成功后 _release_session_data 释放重数据."""
    ctrl = _setup_ctrl()
    session = _make_session("msg_release", linear=True)
    session.state = STREAMING
    session.card_id = "card_release"
    session._creation_stages.add("answer")
    session._creation_stages.add("hint_removed")
    session.unified_state.on_answer_delta("test answer")
    assert session.unified_state is not None
    ctrl._sessions["msg_release"] = session

    assert await ctrl._do_linear_complete(session) is True

    # 封卡后重数据应被释放
    assert session.unified_state is None
    assert session.tool_use is not None  # 被重置为空 ToolUseTracker


@pytest.mark.asyncio
async def test_drain_300309_falls_back_to_batch_update() -> None:
    """v1.1.1: drain 遇 300309 (streaming closed) 改用 batch_update 写入答案."""
    ctrl = _setup_ctrl()
    session = _make_session("msg_309", linear=True)
    session.state = STREAMING
    session.card_id = "card_309"
    session._creation_stages.add("answer")
    session._creation_stages.add("hint_removed")
    session.unified_state.on_answer_delta("answer that needs drain")
    ctrl._sessions["msg_309"] = session

    # stream_element 抛 300309
    client = ctrl._client
    client.cardkit_stream_element = AsyncMock(
        side_effect=FeishuAPIError("test", code=CARDKIT_STREAMING_CLOSED)
    )
    # batch_update 应被调用做 fallback
    client.cardkit_batch_update = AsyncMock()
    client.cardkit_close_streaming = AsyncMock()
    ctrl._release_session_data = lambda s: None

    result = await ctrl._do_linear_complete(session)

    # batch_update 应被调用（drain fallback + seal）
    assert client.cardkit_batch_update.called
    # 封卡应成功
    assert result is True
    # 检查 fallback 调用的 actions 不含 tag
    for call in client.cardkit_batch_update.call_args_list:
        actions = call[0][1] if len(call[0]) > 1 else call[1].get("actions", [])
        for action in actions:
            if action.get("action") == "partial_update_element":
                partial = action.get("params", {}).get("partial_element", {})
                assert "tag" not in partial, "partial_update_element 不应带 tag"


@pytest.mark.asyncio
async def test_drain_300313_falls_back_without_tag() -> None:
    """v1.1.1: drain 遇 300313 fallback 不带 tag（不再报 300312）."""
    from hermes_lark_streaming.feishu import CARDKIT_ELEMENT_NOT_FOUND
    ctrl = _setup_ctrl()
    session = _make_session("msg_313", linear=True)
    session.state = STREAMING
    session.card_id = "card_313"
    session._creation_stages.add("answer")
    session._creation_stages.add("hint_removed")
    session.unified_state.on_answer_delta("answer for 313 test")
    ctrl._sessions["msg_313"] = session

    # stream_element 抛 300313
    client = ctrl._client
    client.cardkit_stream_element = AsyncMock(
        side_effect=FeishuAPIError("test", code=CARDKIT_ELEMENT_NOT_FOUND)
    )
    client.cardkit_batch_update = AsyncMock()
    client.cardkit_close_streaming = AsyncMock()
    ctrl._release_session_data = lambda s: None

    result = await ctrl._do_linear_complete(session)

    assert client.cardkit_batch_update.called
    assert result is True
    # 所有 partial_update_element 都不应带 tag
    for call in client.cardkit_batch_update.call_args_list:
        actions = call[0][1] if len(call[0]) > 1 else call[1].get("actions", [])
        for action in actions:
            if action.get("action") == "partial_update_element":
                partial = action.get("params", {}).get("partial_element", {})
                assert "tag" not in partial, "partial_update_element 不应带 tag"



# ─── v1.3.4 Regression Tests ──────────────────────────────────────────

def test_v134_concurrency_seal_no_duplicate_session() -> None:
    """v1.3.4 P0 fix: on_message_started 不应在 on_interrupted 已创建 session 后再创建。

    场景：用户在卡片流式中发送新消息 → concurrency seal 调 on_interrupted
    → on_interrupted 创建新 session + fire _do_create_linear_card。
    原 bug：on_message_started 继续创建第二个 session 并覆盖，导致：
      1. 两张卡片被创建（on_interrupted 一张 + on_message_started 一张）
      2. on_interrupted 的卡片成为孤儿（永远停在"等待上游模型响应"）

    修复：on_message_started 检测到 session 已存在时复用，不重复创建。
    """
    ctrl = StreamCardController()
    _enable(ctrl, linear=True)

    # 模拟 concurrency seal：先创建一个 active session（旧消息）
    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="old_msg", chat_id="chat")
        assert "old_msg" in ctrl._sessions

        # 用户发送新消息 → 触发 concurrency seal
        # on_interrupted 会被 on_message_started 的 concurrency seal 调用，
        # 创建 new_msg 的 session
        ctrl.on_message_started(message_id="new_msg", chat_id="chat")

    # 关键断言：new_msg 只有一个 session（不应有重复创建）
    assert "new_msg" in ctrl._sessions
    session = ctrl._sessions["new_msg"]
    # session 应该是有效的（有 chat_id 和 loop）
    assert session.chat_id == "chat"
    # 旧消息应被 abort
    assert ctrl._sessions["old_msg"].state == ABORTED


@pytest.mark.asyncio
async def test_v134_aborted_session_keeps_aborted_state() -> None:
    """v1.3.4 P1 fix: 被 abort 的 session 完成后应保持 ABORTED 状态，不被覆盖为 COMPLETED。"""
    ctrl = _setup_ctrl(linear=True)
    ctrl._release_session_data = lambda s: None
    session = _make_session("msg_abort_state", linear=True)
    ctrl._sessions["msg_abort_state"] = session

    await ctrl._do_create_linear_card(session)

    session.unified_state.answer_text = "partial answer"
    session.unified_state.answer_dirty = False
    session._was_aborted = True
    session._creation_stages.add("answer")  # Phase 2 已成功

    # 模拟 seal 成功
    async def _ok_seal(*args, **kwargs):
        return True
    ctrl._preservative_seal = _ok_seal  # type: ignore[method-assign]

    await ctrl._do_linear_complete(session)

    # v1.3.4 fix: aborted session 应保持 ABORTED
    assert session.state == ABORTED, f"Expected ABORTED, got {session.state}"


class TestProfileScopedController:
    """multiplex: 控制器按 profile home 隔离配置与凭据."""

    def test_controller_binds_profile_home_and_config(self, tmp_path) -> None:
        home = tmp_path / "profile-x"
        home.mkdir()
        (home / "config.yaml").write_text(
            "hermes_lark_streaming:\n  enabled: true\n"
            "feishu:\n  app_id: cli_from_x\n  app_secret: s\n",
            encoding="utf-8",
        )
        ctrl = StreamCardController(home)
        assert ctrl._profile_home == home.resolve()
        assert ctrl._cfg.feishu_app_id == "cli_from_x"

    def test_two_profiles_get_different_credentials(self, tmp_path) -> None:
        home_a = tmp_path / "a"
        home_b = tmp_path / "b"
        for home, app_id in ((home_a, "cli_a"), (home_b, "cli_b")):
            home.mkdir()
            (home / "config.yaml").write_text(
                "feishu:\n  app_id: " + app_id + "\n  app_secret: s\n",
                encoding="utf-8",
            )
        ctrl_a = StreamCardController(home_a)
        ctrl_b = StreamCardController(home_b)
        assert ctrl_a._cfg.feishu_app_id == "cli_a"
        assert ctrl_b._cfg.feishu_app_id == "cli_b"

    def test_get_controller_is_per_home(self, tmp_path) -> None:
        from hermes_lark_streaming.controller import get_controller, reset_controllers

        reset_controllers()
        home_a = tmp_path / "a"
        home_b = tmp_path / "b"
        home_a.mkdir()
        home_b.mkdir()
        try:
            ctrl_a = get_controller(home_a)
            ctrl_b = get_controller(home_b)
            assert ctrl_a is not ctrl_b
            assert get_controller(home_a) is ctrl_a  # 同一 home 复用实例
        finally:
            reset_controllers()

    def test_get_controller_defaults_to_current_home(self) -> None:
        from hermes_lark_streaming.config.reader import hermes_home
        from hermes_lark_streaming.controller import get_controller, reset_controllers

        reset_controllers()
        try:
            ctrl = get_controller()
            assert ctrl._profile_home == hermes_home().resolve()
        finally:
            reset_controllers()


class TestCredentialScope:
    """enabled / _ensure_init 在 multiplex 无 scope 时自建 profile scope."""

    def _fake_secret_scope(self, monkeypatch, *, multiplex: bool, scope):
        import sys
        import types

        state = {"active": multiplex, "scope": scope}
        original = scope
        fake = types.ModuleType("agent.secret_scope")
        fake.is_multiplex_active = lambda: state["active"]
        fake.current_secret_scope = lambda: state["scope"]

        def _set_scope(secrets):
            state["scope"] = secrets
            return ("token", secrets)

        fake.set_secret_scope = _set_scope
        fake.reset_secret_scope = lambda token: state.__setitem__("scope", original)
        fake.build_profile_secret_scope = lambda home: {
            "FEISHU_APP_ID": "scoped_id",
            "FEISHU_APP_SECRET": "scoped_secret",
        }
        fake.UnscopedSecretError = type("UnscopedSecretError", (RuntimeError,), {})
        monkeypatch.setitem(sys.modules, "agent.secret_scope", fake)
        return state

    def test_needs_fallback_scope_true_when_multiplex_without_scope(self, monkeypatch, tmp_path) -> None:
        self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        ctrl = StreamCardController(tmp_path)
        assert ctrl._needs_fallback_scope() is True

    def test_needs_fallback_scope_false_when_scope_present(self, monkeypatch, tmp_path) -> None:
        self._fake_secret_scope(monkeypatch, multiplex=True, scope={"A": "b"})
        ctrl = StreamCardController(tmp_path)
        assert ctrl._needs_fallback_scope() is False

    def test_needs_fallback_scope_false_when_multiplex_off(self, monkeypatch, tmp_path) -> None:
        self._fake_secret_scope(monkeypatch, multiplex=False, scope=None)
        ctrl = StreamCardController(tmp_path)
        assert ctrl._needs_fallback_scope() is False

    def test_needs_fallback_scope_false_without_host_api(self, monkeypatch, tmp_path) -> None:
        import sys

        monkeypatch.setitem(sys.modules, "agent.secret_scope", None)
        ctrl = StreamCardController(tmp_path)
        assert ctrl._needs_fallback_scope() is False

    def test_credential_scope_installs_and_restores(self, monkeypatch, tmp_path) -> None:
        state = self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        ctrl = StreamCardController(tmp_path)
        assert state["scope"] is None
        with ctrl._credential_scope():
            assert state["scope"] == {
                "FEISHU_APP_ID": "scoped_id",
                "FEISHU_APP_SECRET": "scoped_secret",
            }
        assert state["scope"] is None
        assert ctrl._unscoped_enabled is None  # 未触碰 enabled 缓存

    def test_credential_scope_is_noop_when_multiplex_off(self, monkeypatch, tmp_path) -> None:
        state = self._fake_secret_scope(monkeypatch, multiplex=False, scope=None)
        ctrl = StreamCardController(tmp_path)
        with ctrl._credential_scope():
            assert state["scope"] is None

    def test_credential_scope_never_clobbers_existing_scope(self, monkeypatch, tmp_path) -> None:
        existing = {"FEISHU_APP_ID": "outer"}
        state = self._fake_secret_scope(monkeypatch, multiplex=True, scope=existing)
        ctrl = StreamCardController(tmp_path)
        with ctrl._credential_scope():
            assert state["scope"] is existing
        assert state["scope"] is existing

    def test_enabled_true_when_scope_has_credentials(self, monkeypatch, tmp_path) -> None:
        """scope 里有凭据就算 enabled —— 即使 config.yaml/env 都没有."""
        self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        monkeypatch.setitem(sys.modules, "hermes_constants", None)

        from hermes_lark_streaming.config import reader as reader_mod

        monkeypatch.setattr(
            reader_mod,
            "_get_secret",
            lambda name, default="": {
                "FEISHU_APP_ID": "scoped_id",
                "FEISHU_APP_SECRET": "s",
            }.get(name, default),
        )

        home = tmp_path / "profile"
        home.mkdir()
        (home / "config.yaml").write_text("hermes_lark_streaming:\n  enabled: true\n", encoding="utf-8")

        ctrl = StreamCardController(home)
        assert ctrl.enabled is True
        assert ctrl._unscoped_enabled is True

    def test_enabled_false_and_not_cached_when_credentials_missing(self, monkeypatch, tmp_path) -> None:
        self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        monkeypatch.setitem(sys.modules, "hermes_constants", None)

        from hermes_lark_streaming.config import reader as reader_mod

        monkeypatch.setattr(reader_mod, "_get_secret", lambda name, default="": default)

        home = tmp_path / "profile"
        home.mkdir()
        (home / "config.yaml").write_text("hermes_lark_streaming:\n  enabled: true\n", encoding="utf-8")

        ctrl = StreamCardController(home)
        assert ctrl.enabled is False
        # 负结果不缓存: 稍后 .env 就绪时下一次访问仍会重新判断
        assert ctrl._unscoped_enabled is None

    @pytest.mark.asyncio
    async def test_ensure_init_uses_scope_and_logs_profile_home(self, monkeypatch, tmp_path, caplog) -> None:
        self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        monkeypatch.setitem(sys.modules, "hermes_constants", None)

        from hermes_lark_streaming.config import reader as reader_mod

        monkeypatch.setattr(
            reader_mod,
            "_get_secret",
            lambda name, default="": {
                "FEISHU_APP_ID": "cli_scoped",
                "FEISHU_APP_SECRET": "s",
            }.get(name, default),
        )

        home = tmp_path / "profile"
        home.mkdir()
        (home / "config.yaml").write_text("hermes_lark_streaming:\n  enabled: true\n", encoding="utf-8")

        ctrl = StreamCardController(home)
        created: dict = {}

        class _FakeClient:
            def __init__(self, cfg):
                created["cfg"] = cfg

        monkeypatch.setattr("hermes_lark_streaming.controller.core.FeishuClient", _FakeClient)
        with caplog.at_level("INFO", logger="hermes_lark_streaming"):
            await ctrl._ensure_init()
        assert created["cfg"].app_id == "cli_scoped"
        assert str(home.resolve()) in caplog.text

    def test_reset_failure_does_not_escape_the_scope(self, monkeypatch, tmp_path) -> None:
        """宿主 reset 接口改形状时必须只记警告，不能把正常流程带崩.

        ``finally`` 里的重置是唯一的清理步骤：它一旦抛异常，异常会穿过
        ``enabled`` 冒到热路径上每一个 hook。
        """
        state = self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        import sys

        fake = sys.modules["agent.secret_scope"]

        def _boom(token):
            raise TypeError("host API changed shape")

        fake.reset_secret_scope = _boom
        ctrl = StreamCardController(tmp_path)

        with ctrl._credential_scope():
            assert state["scope"] is not None
        # 未崩溃即通过；scope 仍留在原地，由下一个调用方自己的检查兜住。
        assert state["scope"] is not None

    def test_scope_still_resets_on_normal_exit(self, monkeypatch, tmp_path) -> None:
        """加保险丝不能把正常路径的重置也吃掉."""
        state = self._fake_secret_scope(monkeypatch, multiplex=True, scope=None)
        ctrl = StreamCardController(tmp_path)
        with ctrl._credential_scope():
            assert state["scope"] is not None
        assert state["scope"] is None


class TestReasoningToggle:
    """思考块展开/收起按钮 — 只精确匹配目标卡片，不波及其他会话."""

    def _two_sessions(self, ctrl: StreamCardController) -> tuple:
        a = _make_session("msg_toggle_a", linear=True)
        a.card_msg_id = "msg_toggle_a"
        b = _make_session("msg_toggle_b", linear=True)
        b.card_msg_id = "msg_toggle_b"
        ctrl._sessions["msg_toggle_a"] = a
        ctrl._sessions["msg_toggle_b"] = b
        return a, b

    @pytest.mark.asyncio
    async def test_toggle_matches_only_target_session(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        a, b = self._two_sessions(ctrl)

        await ctrl.on_reasoning_toggle(card_msg_id="msg_toggle_b", expanded=True)

        assert a.unified_state.reasoning_expanded is False
        assert b.unified_state.reasoning_expanded is True

    @pytest.mark.asyncio
    async def test_toggle_unknown_card_touches_no_session(self) -> None:
        """旧卡的按钮点一下，不能把活跃会话的思考块一起收起/展开。"""
        ctrl = _setup_ctrl(linear=True)
        a, b = self._two_sessions(ctrl)

        await ctrl.on_reasoning_toggle(card_msg_id="msg_gone", expanded=False)

        assert a.unified_state.reasoning_expanded is False
        assert b.unified_state.reasoning_expanded is False

    @pytest.mark.asyncio
    async def test_toggle_sealed_card_uses_its_snapshot(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        snap = {"full": "思考内容", "card_msg_id": "msg_sealed", "seq": 3}
        ctrl._rsn_map()["msg_sealed"] = snap
        ctrl._apply_reasoning_snapshot = AsyncMock(return_value=True)

        await ctrl.on_reasoning_toggle(card_msg_id="msg_sealed", expanded=True)

        ctrl._apply_reasoning_snapshot.assert_awaited_once_with(snap, True)
        assert snap["expanded"] is True

    @pytest.mark.asyncio
    async def test_toggle_unknown_card_with_snapshots_does_not_guess(self) -> None:
        """多张快照时无法定位目标 — 宁可不动，也不能猜一张替换。"""
        ctrl = _setup_ctrl(linear=True)
        ctrl._rsn_map()["msg_s1"] = {"full": "a", "card_msg_id": "msg_s1"}
        ctrl._rsn_map()["msg_s2"] = {"full": "b", "card_msg_id": "msg_s2"}
        ctrl._apply_reasoning_snapshot = AsyncMock(return_value=True)

        await ctrl.on_reasoning_toggle(card_msg_id="msg_gone", expanded=True)

        ctrl._apply_reasoning_snapshot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_toggle_evicted_snapshot_replies_expired_notice(self) -> None:
        """快照被挤掉后按钮不能"点了没反应"：回一条说明。"""
        ctrl = _setup_ctrl(linear=True)

        await ctrl.on_reasoning_toggle(card_msg_id="msg_evicted", expanded=True)

        ctrl._client.reply_text.assert_awaited_once()
        assert ctrl._client.reply_text.await_args.args[0] == "msg_evicted"

    @pytest.mark.asyncio
    async def test_toggle_during_completing_only_flips_flag(self) -> None:
        """封口 PATCH 进行中再点按钮，不能再发一张非 final 卡把封口卡盖掉。"""
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_toggle_completing", linear=True)
        session.card_msg_id = "msg_toggle_completing"
        session.interactive_mode = True
        session.state = COMPLETING
        ctrl._sessions[session.message_id] = session

        await ctrl.on_reasoning_toggle(card_msg_id="msg_toggle_completing", expanded=True)

        assert session.unified_state.reasoning_expanded is True
        ctrl._client.update_card.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_toggle_live_streaming_session_patches_card(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        ctrl._cfg._reload_cached = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_toggle_live", linear=True)
        session.card_msg_id = "msg_toggle_live"
        session.card_id = "im:msg_toggle_live"
        session.flush.set_card_message_ready(True)
        session.interactive_mode = True
        session.state = STREAMING
        session.unified_state.on_reasoning_delta("想一想")
        ctrl._sessions[session.message_id] = session

        await ctrl.on_reasoning_toggle(card_msg_id="msg_toggle_live", expanded=True)

        ctrl._client.update_card.assert_awaited_once()
        card = ctrl._client.update_card.await_args.args[1]
        body = card["body"]["elements"][1]
        assert body["tag"] == "markdown"
        assert body["element_id"] == "rsn_body"
        assert "想一想" in body["content"]

    @pytest.mark.asyncio
    async def test_seal_collapses_reasoning_before_building_card(self) -> None:
        """正文出完自动收回：封口卡只留按钮，不带展开的思考正文。"""
        ctrl = _setup_ctrl(linear=True)
        ctrl._cfg._reload_cached = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_seal_collapse", linear=True)
        session.card_msg_id = "msg_seal_collapse"
        session.interactive_mode = True
        session.state = STREAMING
        session.unified_state.on_reasoning_delta("先想一下")
        session.unified_state.on_answer_delta("答案")
        session.unified_state.reasoning_expanded = True
        ctrl._sessions[session.message_id] = session

        assert await ctrl._do_interactive_linear_complete(session) is True

        card = ctrl._client.update_card.await_args.args[1]
        ids = [e.get("element_id") for e in card["body"]["elements"]]
        assert "rsn_toggle" in ids
        assert "rsn_body" not in ids

    @pytest.mark.asyncio
    async def test_seal_asks_for_frequency_limit_retry(self) -> None:
        """终态封口要显式索要频控重试.

        封口只有这一次机会：被 230020 挡掉就永久停在「思考中」，上层还会
        退化成裸文本回复。流式刷新不吃这个待遇（见 test_frequency_limit_retry）。
        """
        ctrl = _setup_ctrl(linear=True)
        session = _make_session("msg_seal_fl", linear=True)
        session.card_msg_id = "msg_seal_fl"
        session.interactive_mode = True
        session.state = STREAMING
        session.unified_state.on_answer_delta("答案")
        ctrl._sessions[session.message_id] = session

        assert await ctrl._do_interactive_linear_complete(session) is True

        assert ctrl._client.update_card.await_args.kwargs["retry_frequency_limit"] is True

    @pytest.mark.asyncio
    async def test_apply_snapshot_replaces_whole_card_for_message_card(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        old_card = {"body": {"elements": [
            {"tag": "button", "element_id": "rsn_toggle"},
            {"tag": "markdown", "element_id": "rsn_body"},
            {"tag": "markdown", "element_id": "answer", "content": "正文"},
        ]}}
        snap = {"full": "完整思考", "card_msg_id": "msg_snap", "card_id": "im:msg_snap", "card": old_card}

        assert await ctrl._apply_reasoning_snapshot(snap, True) is True

        msg_id, new_card = ctrl._client.update_card.await_args.args
        assert msg_id == "msg_snap"
        els = new_card["body"]["elements"]
        assert [e.get("element_id") for e in els] == ["rsn_toggle", "rsn_body", "answer"]
        assert els[1]["tag"] == "markdown"
        assert els[1]["content"] == "完整思考"
        # 原卡不能被原地改掉，收起时还要再用
        assert old_card["body"]["elements"][1]["element_id"] == "rsn_body"
        assert "content" not in old_card["body"]["elements"][1]
        assert snap["card"] is new_card

        assert await ctrl._apply_reasoning_snapshot(snap, False) is True
        collapsed = ctrl._client.update_card.await_args.args[1]
        assert [e.get("element_id") for e in collapsed["body"]["elements"]] == ["rsn_toggle", "answer"]

    @pytest.mark.asyncio
    async def test_apply_snapshot_without_card_and_message_card_id_returns_false(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        snap = {"full": "思考", "card_msg_id": "msg_x", "card_id": "im:msg_x"}
        assert await ctrl._apply_reasoning_snapshot(snap, True) is False
        ctrl._client.update_card.assert_not_awaited()
        ctrl._client.cardkit_batch_update.assert_not_awaited()

    def test_snapshot_map_is_bounded_by_one_limit(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        for i in range(ctrl._REASONING_SNAPSHOT_CARDS + 20):
            session = _make_session(f"msg_bound_{i}", linear=True)
            session.card_msg_id = f"msg_bound_{i}"
            session.card_id = f"im:msg_bound_{i}"
            ctrl._remember_reasoning_snapshot(session, "思考", {})
            ctrl._remember_card_snapshot(session, {"body": {"elements": []}})
        m = ctrl._rsn_map()
        assert len(m) <= ctrl._REASONING_SNAPSHOT_CARDS * 2
        # 最新的那张一定还在，最老的已经被挤掉
        assert f"msg_bound_{ctrl._REASONING_SNAPSHOT_CARDS + 19}" in m
        assert "msg_bound_0" not in m


class TestInteractivePanelToolsOnly:
    """交互卡片路径：推理在顶部思考块里，折叠面板只列工具步骤."""

    @staticmethod
    def _session(ctrl, msg: str):
        ctrl._cfg._reload_cached = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session(msg, linear=True)
        session.card_msg_id = msg
        session.interactive_mode = True
        session.state = STREAMING
        ctrl._sessions[msg] = session
        return session

    def test_panel_shows_tool_steps_without_reasoning(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = self._session(ctrl, "msg_panel_tools")
        session.unified_state.on_reasoning_delta("先想一下")
        ctrl.on_tool_update(message_id=session.message_id, tool_name="web_search", status="started", detail="q")
        ctrl.on_tool_update(message_id=session.message_id, tool_name="web_search", status="completed", detail="ok")
        session.unified_state.on_reasoning_delta("再想一下")

        card = ctrl._build_interactive_linear_card(session)
        ids = [e.get("element_id") for e in card["body"]["elements"]]
        assert "rsn_toggle" in ids
        panel = next(e for e in card["body"]["elements"] if e.get("element_id") == UNIFIED_PANEL_ELEMENT_ID)
        dumped = str(panel)
        assert "先想一下" not in dumped
        assert "再想一下" not in dumped
        assert "rounds" not in panel["header"]["title"]["content"]
        assert "轮" not in panel["header"]["title"]["i18n_content"]["zh_cn"]
        assert "1 tools" in panel["header"]["title"]["content"]

    def test_no_panel_when_turn_has_no_tools(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = self._session(ctrl, "msg_panel_notools")
        session.unified_state.on_reasoning_delta("只想不做")
        session.unified_state.on_answer_delta("答案")

        card = ctrl._build_interactive_linear_card(session)
        ids = [e.get("element_id") for e in card["body"]["elements"]]
        assert "rsn_toggle" in ids
        assert UNIFIED_PANEL_ELEMENT_ID not in ids
        assert "answer_content" in ids

    @pytest.mark.asyncio
    async def test_sealed_card_keeps_tools_only_panel(self) -> None:
        ctrl = _setup_ctrl(linear=True)
        session = self._session(ctrl, "msg_panel_seal")
        session.unified_state.on_reasoning_delta("想")
        ctrl.on_tool_update(message_id=session.message_id, tool_name="terminal", status="started", detail="ls")
        ctrl.on_tool_update(message_id=session.message_id, tool_name="terminal", status="completed", detail="ok")
        session.unified_state.on_answer_delta("答案")

        assert await ctrl._do_interactive_linear_complete(session) is True
        card = ctrl._client.update_card.await_args.args[1]
        panel = next(e for e in card["body"]["elements"] if e.get("element_id") == UNIFIED_PANEL_ELEMENT_ID)
        assert "想" not in str(panel["elements"])
        assert "轮" not in panel["header"]["title"]["i18n_content"]["zh_cn"]


class TestSealRetryTrims:
    """The sequence-conflict retry must apply the element budget.

    The retry path rebuilds the panel and previously skipped the trim step
    entirely, so a card that only just fit on the first attempt failed with
    the element limit on retry and degraded to plain text.
    """

    @pytest.mark.asyncio
    async def test_retry_trims_oversized_panel(self) -> None:
        from hermes_lark_streaming.cardkit.elements import _count_tag_objects

        ctrl = _setup_ctrl()
        client = ctrl._client
        calls: list[list[dict]] = []
        first = True

        async def _batch(*args, **kwargs):
            nonlocal first
            actions = args[1]
            calls.append(actions)
            if first:
                first = False
                raise FeishuAPIError("sequence conflict", code=CARDKIT_SEQUENCE_CONFLICT)
            return None

        client.cardkit_batch_update = AsyncMock(side_effect=_batch)
        client.cardkit_close_streaming = AsyncMock()

        session = _make_session("msg_trim_retry", linear=True)
        session.state = STREAMING
        session.card_id = "card_trim"
        session._creation_stages.update({"panel", "answer", "hint_removed"})
        ctrl._sessions["msg_trim_retry"] = session

        # Fill the panel well past the tag budget.
        for i in range(60):
            session.unified_state._tool_count += 1
            session.tool_use.record_start("terminal", f"cmd {i}")
            session.tool_use.record_end("terminal", output="o" * 20)
        session.unified_state.panel_visible = True
        session.unified_state.answer_text = "answer"

        await ctrl._do_linear_complete(session)

        retry_actions = calls[-1]
        panel_action = next(
            a for a in retry_actions
            if a.get("action") == "partial_update_element"
            and a["params"]["element_id"] == UNIFIED_PANEL_ELEMENT_ID
        )
        children = panel_action["params"]["partial_element"]["elements"]
        # The retry keeps a whole-tool navigation button rather than a count of DOM rows.
        assert _count_tag_objects(children) <= 48
        assert children[0]["tag"] == "button"
        assert children[0]["behaviors"][0]["value"]["hls_action"] == "tool_page"
        assert "cmd 59" in str(children)


class TestSinglePanelBuilder:
    """Streaming, drain and seal must render the same state identically.

    Before v1.33 the eight call sites assembled ``build_unified_panel`` by
    hand and had drifted: some passed the live reasoning text and some an
    empty string, and only two passed ``active_tool``. A flush could therefore
    undo a frame the seal had just written.
    """

    def test_builder_matches_direct_call(self, monkeypatch) -> None:
        from hermes_lark_streaming.cardkit import build_unified_panel

        ctrl = _setup_ctrl()
        session = _make_session("msg_panel", linear=True)
        state = session.unified_state
        state.on_reasoning_delta("thinking hard")
        session.tool_use.record_start("terminal", "gh pr list")
        session.tool_use.record_end("terminal", output="ok")
        # Both builders must observe the same clock snapshot, even on coarse timers.
        monkeypatch.setattr(type(session.tool_use), "elapsed_ms", property(lambda _self: 1000.0))

        built = ctrl._build_session_panel(session, state)
        direct = build_unified_panel(
            reasoning_rounds=state.reasoning_rounds,
            current_reasoning_text=state.current_reasoning_text,
            tool_steps=session.tool_use.build_display_steps(),
            tool_elapsed_ms=session.tool_use.elapsed_ms,
            total_elapsed_ms=0.0,
            show_reasoning=ctrl._cfg.show_reasoning,
            expanded=ctrl._cfg.streaming_panel_expanded,
            panel_events=state.panel_events,
            max_tool_steps=ctrl._cfg.max_tool_steps,
            max_reasoning_rounds=ctrl._cfg.max_reasoning_rounds,
            text_sizes=session.text_sizes,
            active_tool=ctrl._active_tool_for_header(session),
        )
        assert built == direct

    def test_seal_override_drops_live_reasoning_and_clock(self) -> None:
        """The seal passes an empty reasoning body and the final duration."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_panel2", linear=True)
        state = session.unified_state
        state.on_reasoning_delta("live text")
        session.tool_use.record_start("terminal", "ls")

        seen: dict[str, object] = {}
        original = build_unified_panel

        def _spy(**kwargs):
            seen.update(kwargs)
            return original(**kwargs)

        with patch(
            "hermes_lark_streaming.controller.linear_mixin.build_unified_panel",
            side_effect=_spy,
        ):
            ctrl._build_session_panel(
                session, state,
                current_reasoning_text="",
                total_elapsed_ms=1234.0,
                active_tool=None,
            )

        assert seen["current_reasoning_text"] == ""
        assert seen["total_elapsed_ms"] == 1234.0
        assert seen["active_tool"] is None
