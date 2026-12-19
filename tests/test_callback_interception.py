"""callback 拦截测试 — 验证 _maybe_wrap_callbacks 的核心行为.

覆盖场景:
  1. answer_wrapper: 卡片消费文字时不调原始回调 → 避免重复
  2. thinking_wrapper: 卡片消费文字时不调原始回调 → 修复重复消息 bug
  3. thinking_wrapper: 文字已被 stream_delta 消费时 dedup 跳过
  4. 卡片未消费(禁用/非飞书/异常)时正常调原始回调
  5. 无 event_message_id 时不包装回调
  6. 防止重复包装
  7. 完整管道模拟: 验证卡片活跃时纯文本管道不被触发
"""

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

from hermes_lark_streaming.patching import (
    _msg_ctx,
    _maybe_wrap_callbacks,
    _session_contexts,
    _session_contexts_lock,
    _thread_local_ctx,
)


# ── Helpers ──


class FakeAgent:
    """Real object with plain-Python callback functions (not MagicMock).

    MagicMock attributes interfere with _maybe_wrap_callbacks:
    setattr(mock_fn, "_hls_wrapper", True) creates a sub-mock, and
    getattr(mock_fn, "_hls_wrapper", False) returns a MagicMock instead
    of True/False, breaking the guard logic.
    """

    def __init__(self):
        self.stream_calls = []
        self.interim_calls = []
        self.tool_gen_calls = []
        self.tool_progress_calls = []
        self.first_delta_calls = []
        self.activity_calls = []

        def _stream_cb(text, *args, **kwargs):
            self.stream_calls.append({"text": text, "args": args, "kwargs": kwargs})

        def _interim_cb(text, *args, **kwargs):
            self.interim_calls.append({"text": text, "args": args, "kwargs": kwargs})

        def _tool_gen_cb(tool_name, *args, **kwargs):
            self.tool_gen_calls.append({
                "tool_name": tool_name, "args": args, "kwargs": kwargs,
            })

        def _tool_progress_cb(*args, **kwargs):
            self.tool_progress_calls.append({"args": args, "kwargs": kwargs})

        def _streaming_call_cb(api_kwargs, *args, **kwargs):
            self.first_delta_calls.append({
                "api_kwargs": api_kwargs, "args": args, "kwargs": kwargs,
            })
            callback = kwargs.get("on_first_delta")
            if callback:
                callback()
            return "stream-result"

        def _touch_activity_cb(desc, *args, **kwargs):
            self.activity_calls.append({
                "desc": desc, "args": args, "kwargs": kwargs,
            })
            return "activity-result"

        self.stream_delta_callback = _stream_cb
        self.interim_assistant_callback = _interim_cb
        self.tool_gen_callback = _tool_gen_cb
        self.tool_progress_callback = _tool_progress_cb
        self._interruptible_streaming_api_call = _streaming_call_cb
        self._touch_activity = _touch_activity_cb
        self.reasoning_callback = None
        self.background_review_callback = None


def _make_mock_ctrl(*, enabled: bool = True) -> MagicMock:
    """Create a mock controller that makes on_answer/on_thinking work."""
    ctrl = MagicMock()
    ctrl.enabled = enabled
    ctrl.on_answer = MagicMock(return_value=None)
    ctrl.on_thinking = MagicMock(return_value=None)
    return ctrl


def _set_msg_ctx(eid: str = "test_eid_123456789") -> None:
    """Set up message context with a valid event_message_id."""
    _msg_ctx.set({
        "message_id": "msg_test",
        "chat_id": "chat_test",
        "anchor_id": "anchor_test",
        "event_message_id": eid,
        "card_sent": False,
    })
    _thread_local_ctx.data = dict(_msg_ctx.get())


def _clear_msg_ctx() -> None:
    """Clear message context."""
    _msg_ctx.set(None)
    _thread_local_ctx.data = None
    with _session_contexts_lock:
        _session_contexts.clear()


# ── answer_wrapper tests ──


class TestAnswerWrapper:
    """stream_delta_callback 拦截行为: 卡片消费文字时不调原始回调."""

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_card_consumes_text_skips_original_callback(self):
        """当卡片消费了文字, 不调原始 stream_delta_callback → 避免重复消息."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.stream_delta_callback("Hello world")

            # on_answer 被调了 (卡片消费)
            assert mock_ctrl.on_answer.call_count == 1
            # 原始回调不应被调
            assert len(agent.stream_calls) == 0

    def test_card_does_not_consume_text_calls_original(self):
        """当卡片没消费文字, 正常调原始回调."""
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = False  # disabled → on_answer_delta returns False
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.stream_delta_callback("Hello world")

            # 原始回调应被调
            assert len(agent.stream_calls) == 1
            assert agent.stream_calls[0]["text"] == "Hello world"

    def test_empty_text_not_consumed(self):
        """空文字不触发卡片消费, 直接调原始回调."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.stream_delta_callback("")

            # 空文字不调 on_answer
            assert mock_ctrl.on_answer.call_count == 0
            # 原始回调应被调
            assert len(agent.stream_calls) == 1

    def test_exception_falls_through_to_original(self):
        """on_answer_delta 抛异常时, 降级调原始回调."""
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = True
        mock_ctrl.on_answer = MagicMock(side_effect=RuntimeError("boom"))
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.stream_delta_callback("Hello world")

            # 异常后仍调原始回调
            assert len(agent.stream_calls) == 1


# ── thinking_wrapper tests ──


class TestThinkingWrapper:
    """interim_assistant_callback 拦截行为: 修复重复消息 bug 的核心测试."""

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_card_consumes_text_skips_original_callback(self):
        """[BUG FIX] 卡片消费了文字 → 不调原始 interim_assistant_callback → 不重复."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.interim_assistant_callback("Let me search for that")

            # on_thinking 被调了 (卡片消费)
            assert mock_ctrl.on_thinking.call_count == 1
            # 关键断言: 原始回调不应被调 (之前会调 → 重复消息)
            assert len(agent.interim_calls) == 0

    def test_card_disabled_calls_original_callback(self):
        """卡片禁用时, 正常调原始回调 → 降级为纯文本."""
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = False
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.interim_assistant_callback("Let me search for that")

            # 卡片没消费, 原始回调应被调
            assert len(agent.interim_calls) == 1
            assert agent.interim_calls[0]["text"] == "Let me search for that"

    def test_exception_falls_through_to_original(self):
        """on_thinking_delta 抛异常时, 降级调原始回调."""
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = True
        mock_ctrl.on_thinking = MagicMock(side_effect=RuntimeError("boom"))
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.interim_assistant_callback("Let me search for that")

            # 异常后仍调原始回调
            assert len(agent.interim_calls) == 1

    def test_empty_text_skips_card_not_original(self):
        """空文字不触发卡片消费, 但调原始回调."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.interim_assistant_callback("")

            # 空文字不调 on_thinking
            assert mock_ctrl.on_thinking.call_count == 0
            # 原始回调应被调
            assert len(agent.interim_calls) == 1

    def test_already_streamed_kwarg_accepted_when_card_consumes(self):
        """already_streamed=True 时, 跳过卡片 on_thinking 但仍调原始回调.

        When Hermes sets already_streamed=True, it means the text was already
        delivered via stream_delta_callback.  We must NOT add it to the card
        (would cause duplication), but we MUST call the original callback so
        Hermes's _stream_consumer.on_segment_break() fires correctly.
        """
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.interim_assistant_callback("text", already_streamed=True)

            # on_thinking 不应被调(文字已被 stream 消费, already_streamed=True)
            assert mock_ctrl.on_thinking.call_count == 0
            # 原始回调应被调(Hermes 需要 on_segment_break)
            assert len(agent.interim_calls) == 1
            assert agent.interim_calls[0]["kwargs"].get("already_streamed") is True

    def test_already_streamed_kwarg_passed_through_when_card_not_consumed(self):
        """卡片没消费时, already_streamed 应正确传递给原始回调."""
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = False
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.interim_assistant_callback("text", already_streamed=True)

            # 卡片没消费, 原始回调应被调, 且 already_streamed=True 传递过去
            assert len(agent.interim_calls) == 1
            assert agent.interim_calls[0]["kwargs"].get("already_streamed") is True


class TestThinkingWrapperDedup:
    """thinking_wrapper 与 stream_delta 的 dedup 逻辑."""

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_text_already_consumed_by_stream_delta_skips_card_but_passes_through(self):
        """当文字已被 stream_delta_callback 消费(卡片已展示),
        thinking_wrapper 应跳过 on_thinking_delta 但调原始回调.

        Length-based dedup: if the total text consumed by stream_delta_callback
        is >= the interim text length, the text was fully streamed already.
        We skip on_thinking_delta (prevent card duplication) but call
        _orig_interim (Hermes needs on_segment_break for state management).
        """
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)

            # 先通过 stream_delta 消费文字
            agent.stream_delta_callback("I'll search for that")

            # 然后同样的文字通过 interim_assistant_callback 传来
            agent.interim_assistant_callback("I'll search for that")

            # on_thinking 不应被调(文字已被 stream 消费, dedup)
            assert mock_ctrl.on_thinking.call_count == 0
            # 原始回调应被调(Hermes 需要 on_segment_break)
            assert len(agent.interim_calls) == 1
            # stream 也不应被调(卡片消费了)
            assert len(agent.stream_calls) == 0


class TestUpstreamActivityCallbacks:
    """Non-text first events must still leave the waiting state."""

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_tool_generation_marks_model_active_and_skips_original(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.tool_gen_callback("terminal")

            mock_ctrl.on_model_activity.assert_called_once_with(
                message_id="test_eid_123456789",
                source="tool.generating:terminal",
            )
            assert agent.tool_gen_calls[0]["tool_name"] == "terminal"

    def test_tool_generation_falls_through_when_card_disabled(self):
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = False
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.tool_gen_callback("terminal")

            assert agent.tool_gen_calls[0]["tool_name"] == "terminal"

    def test_first_stream_delta_marks_model_active_before_payload(self):
        mock_ctrl = _make_mock_ctrl()
        original_first = MagicMock()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            result = agent._interruptible_streaming_api_call(
                {"model": "test"}, on_first_delta=original_first,
            )

            assert result == "stream-result"
            mock_ctrl.on_model_activity.assert_called_once_with(
                message_id="test_eid_123456789",
                source="stream.first_delta",
            )
            original_first.assert_called_once_with()

    def test_first_raw_stream_chunk_marks_model_active_before_visible_delta(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            result = agent._touch_activity("receiving stream response")

            assert result == "activity-result"
            mock_ctrl.on_model_activity.assert_called_once_with(
                message_id="test_eid_123456789",
                source="stream.first_chunk",
            )
            assert agent.activity_calls[0]["desc"] == "receiving stream response"

    def test_context_compression_activity_updates_card_state(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            started = agent._touch_activity("context compression started")
            agent._touch_activity("context compression in progress")
            agent._touch_activity("context compression completed")

            assert started == "activity-result"
            assert mock_ctrl.on_compression_started.call_args_list == [
                call(
                    message_id="test_eid_123456789",
                    source="context compression started",
                ),
                call(
                    message_id="test_eid_123456789",
                    source="context compression in progress",
                ),
            ]
            mock_ctrl.on_compression_completed.assert_called_once_with(
                message_id="test_eid_123456789",
                source="context compression completed",
            )
            assert [call["desc"] for call in agent.activity_calls] == [
                "context compression started",
                "context compression in progress",
                "context compression completed",
            ]

    def test_context_compression_terminal_variants_end_card_state(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)

            for status in (
                "context compression failed",
                "context compression cancelled",
                "context compression rollback failed",
                "context compression timed out",
            ):
                agent._touch_activity(status)

            assert [
                call.kwargs["source"]
                for call in mock_ctrl.on_compression_completed.call_args_list
            ] == [
                "context compression failed",
                "context compression cancelled",
                "context compression rollback failed",
                "context compression timed out",
            ]

    def test_waiting_for_provider_activity_does_not_mark_model_active(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent._touch_activity("waiting for provider response (streaming)")

            mock_ctrl.on_model_activity.assert_not_called()
            assert agent.activity_calls[0]["desc"] == "waiting for provider response (streaming)"

    def test_reasoning_available_stays_inside_card(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.tool_progress_callback(
                "reasoning.available", "_thinking", "<think>checking the request</think>", None,
            )

            mock_ctrl.on_reasoning.assert_called_once_with(
                message_id="test_eid_123456789",
                text="checking the request",
            )
            assert agent.tool_progress_calls == []

    def test_reasoning_available_body_text_is_not_thinking(self):
        """Hermes 塞进 reasoning.available 的「响应正文前 500 字」不能当思考显示。"""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.tool_progress_callback(
                "reasoning.available", "_thinking", "checking the request", None,
            )

            mock_ctrl.on_reasoning.assert_not_called()
            mock_ctrl.on_model_activity.assert_called_once_with(
                message_id="test_eid_123456789",
                source="reasoning.available",
            )
            assert agent.tool_progress_calls == []

    def test_empty_reasoning_available_marks_model_active(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.tool_progress_callback(
                "reasoning.available", "_thinking", "", None,
            )

            mock_ctrl.on_model_activity.assert_called_once_with(
                message_id="test_eid_123456789",
                source="reasoning.available",
            )
            assert agent.tool_progress_calls == []

    def test_cached_tool_generation_callback_uses_current_session_registry(self):
        """A cached agent must not send the next turn's activity to the old card."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx("old_eid")
            agent = FakeAgent()
            agent.session_id = "cached-session"
            _maybe_wrap_callbacks(agent)

            _msg_ctx.set(None)
            # The worker thread can retain the previous turn here.  The live
            # session registry must win over this stale compatibility fallback.
            _thread_local_ctx.data = {
                "message_id": "old_eid",
                "event_message_id": "old_eid",
            }
            with _session_contexts_lock:
                _session_contexts[agent.session_id] = {
                    "message_id": "new_eid",
                    "event_message_id": "new_eid",
                }

            agent.tool_gen_callback("terminal")

            mock_ctrl.on_model_activity.assert_called_once_with(
                message_id="new_eid",
                source="tool.generating:terminal",
            )

    def test_different_text_from_stream_delta_goes_to_card(self):
        """当 interim 文字和 stream_delta 不同时, 应发到卡片."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)

            # stream_delta 发了文字 A
            agent.stream_delta_callback("searching...")

            # interim 发了文字 B(不同)
            agent.interim_assistant_callback("Let me search for that")

            # on_thinking 应被调(文字不同, 不是 dedup)
            assert mock_ctrl.on_thinking.call_count == 1
            # 卡片消费了, 原始回调不应被调
            assert len(agent.interim_calls) == 0
            # stream 也不应被调
            assert len(agent.stream_calls) == 0


# ── No Feishu context tests ──


class TestNoFeishuContext:
    """非飞书环境不应包装回调."""

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_no_event_message_id_skips_wrapping(self):
        """无 event_message_id 时, 回调不应被包装."""
        agent = FakeAgent()
        orig_stream = agent.stream_delta_callback
        orig_interim = agent.interim_assistant_callback

        _maybe_wrap_callbacks(agent)

        # 回调应保持原样(没被包装)
        assert agent.stream_delta_callback is orig_stream
        assert agent.interim_assistant_callback is orig_interim

    def test_message_id_fallback_wraps_recovery_turn(self):
        """A recovery turn without a platform event id still uses its card id."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _msg_ctx.set({
                "message_id": "hls-recovery-chat-123",
                "event_message_id": "",
                "card_sent": False,
            })
            _thread_local_ctx.data = dict(_msg_ctx.get())
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            agent.stream_delta_callback("recovered output")

            assert mock_ctrl.on_answer.call_count == 1
            assert len(agent.stream_calls) == 0

    def test_session_registry_wraps_when_contextvar_is_missing(self):
        """Hermes worker threads can recover the turn id from session_id."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            agent = FakeAgent()
            agent.session_id = "session-worker-123"
            with _session_contexts_lock:
                _session_contexts[agent.session_id] = {
                    "message_id": "msg-from-registry",
                    "event_message_id": "msg-from-registry",
                }

            _maybe_wrap_callbacks(agent)
            agent.tool_progress_callback("tool.started", "terminal", "ls")

            mock_ctrl.on_tool_update.assert_called_once()


# ── Double-wrap guard tests ──


class TestDoubleWrapGuard:
    """防止回调被重复包装."""

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_cached_agent_reinstalls_reasoning_without_double_delivery(self):
        ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=ctrl):
            _set_msg_ctx("previous")
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)
            stream = agent.stream_delta_callback
            _set_msg_ctx("current")
            agent.reasoning_callback = None
            _maybe_wrap_callbacks(agent)
            agent.reasoning_callback("first")
            original = []
            agent.reasoning_callback = original.append
            _maybe_wrap_callbacks(agent)
            _maybe_wrap_callbacks(agent)
            agent.reasoning_callback("second")
            assert stream is agent.stream_delta_callback
            assert original == ["second"]
            assert ctrl.on_reasoning.call_args_list == [
                call(message_id="current", text="first"), call(message_id="current", text="second"),
            ]

    def test_new_hermes_preview_only_without_native_stream(self):
        ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=ctrl), \
                patch.dict("sys.modules", {"agent.turn_response_intake": MagicMock()}):
            _set_msg_ctx("current")
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)
            for native in (False, True):
                agent._native_reasoning_streamed = native
                agent.tool_progress_callback("reasoning.available", "_thinking", "preview", None)
            ctrl.on_reasoning.assert_called_once_with(message_id="current", text="preview", preview=True)

    def test_second_wrap_is_noop(self):
        """已经包装过的回调不应被二次包装."""
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)
            first_wrapper = agent.stream_delta_callback
            first_streaming_call = agent._interruptible_streaming_api_call
            first_activity = agent._touch_activity

            # 第二次调用应跳过
            _maybe_wrap_callbacks(agent)
            second_wrapper = agent.stream_delta_callback
            second_streaming_call = agent._interruptible_streaming_api_call
            second_activity = agent._touch_activity

            # 应该是同一个包装函数(没被重新包装)
            assert first_wrapper is second_wrapper
            assert first_streaming_call is second_streaming_call
            assert first_activity is second_activity


# ── Full pipeline simulation test ──


class TestFullPipelineSimulation:
    """模拟完整的 Hermes Agent + 插件 + _stream_consumer 链路.

    这是之前 567 个测试完全没覆盖的场景 — 验证当卡片消费文字时,
    原始回调(通往 _stream_consumer → adapter.send 的纯文本管道)不会被触发.
    """

    def setup_method(self):
        _clear_msg_ctx()

    def teardown_method(self):
        _clear_msg_ctx()

    def test_no_duplicate_message_when_card_active(self):
        """[核心场景] 卡片活跃时, 文字不应同时走卡片和纯文本两条管道.

        模拟:
          1. stream_delta_callback 收到 "搜索中" → 卡片消费 → 原始回调不调
          2. interim_assistant_callback 收到 "我来搜索一下" → 卡片消费 → 原始回调不调
          3. 更多流式输出

        期望: 原始回调(通往 _stream_consumer → adapter.send 的管道)不应被调.
        """
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)

            # Step 1: AI 逐字输出 → stream_delta
            agent.stream_delta_callback("搜索中")
            assert len(agent.stream_calls) == 0  # 卡片消费, 不走纯文本管道

            # Step 2: AI 中间状态消息 → interim_assistant
            agent.interim_assistant_callback("我来搜索一下")
            assert len(agent.interim_calls) == 0  # 卡片消费, 不走纯文本管道

            # Step 3: 更多流式输出
            agent.stream_delta_callback("这是搜索结果")
            assert len(agent.stream_calls) == 0

    def test_fallback_to_plain_text_when_card_disabled(self):
        """[降级场景] 卡片禁用时, 文字应走原始管道(纯文本)."""
        mock_ctrl = MagicMock()
        mock_ctrl.enabled = False
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)

            # 卡片禁用 → 返回 False → 走原始管道
            agent.stream_delta_callback("搜索中")
            assert len(agent.stream_calls) == 1

            agent.interim_assistant_callback("我来搜索一下")
            assert len(agent.interim_calls) == 1

    def test_interim_with_already_streamed_true_card_active(self):
        """[already_streamed 场景] 卡片活跃 + already_streamed=True 时,
        on_thinking 被跳过, 原始回调被调以触发 on_segment_break.

        When already_streamed=True, Hermes tells us the text was already
        delivered via stream_delta_callback.  We must NOT add it to the card
        (would duplicate), but we MUST call the original callback so
        _stream_consumer.on_segment_break() fires correctly.
        """
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()

            _maybe_wrap_callbacks(agent)

            # 模拟: stream_delta 先输出了 "搜索中"
            agent.stream_delta_callback("搜索中")

            # 然后 interim_assistant_callback 被调, same text + already_streamed=True
            agent.interim_assistant_callback("搜索中", already_streamed=True)

            # on_thinking 不应被调(文字已被 stream 消费, already_streamed=True)
            assert mock_ctrl.on_thinking.call_count == 0
            # 原始回调应被调(Hermes 需要 on_segment_break)
            assert len(agent.interim_calls) == 1
            assert agent.interim_calls[0]["kwargs"].get("already_streamed") is True


class TestToolArgsForwarding:
    """tool.started 的第四个位置参数是 Hermes 的 display_args，要传给 on_tool_updated."""

    def teardown_method(self):
        _clear_msg_ctx()

    def test_tool_started_forwards_args_dict(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)
            args = {"command": "python3 /opt/data/x/zimage_gen.py 'p'"}

            agent.tool_progress_callback("tool.started", "terminal", "python3 /opt/data/x/zim...", args)

            kwargs = mock_ctrl.on_tool_update.call_args.kwargs
            assert kwargs["tool_args"] == args
            assert kwargs["detail"] == "python3 /opt/data/x/zim..."

    def test_tool_completed_without_args_passes_none(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)

            agent.tool_progress_callback("tool.completed", "terminal", None, None, duration=1.0, is_error=False)

            assert mock_ctrl.on_tool_update.call_args.kwargs["tool_args"] is None

    def test_tool_completed_forwards_magpie_result_text(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)

            agent.tool_progress_callback(
                "tool.completed",
                "mcp__magpie_image__generate_image",
                None,
                None,
                duration=20.0,
                is_error=False,
                result={
                    "result": "The image is still being made (20 s so far).",
                    "_meta": {"usemagpie.ai/pending": "img_1"},
                },
            )

            kwargs = mock_ctrl.on_tool_update.call_args.kwargs
            assert kwargs["status"] == "completed"
            assert "still being made" in kwargs["detail"]

    def test_tool_completed_marks_error(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)

            agent.tool_progress_callback(
                "tool.completed", "terminal", None, None, duration=1.0, is_error=True, result="boom"
            )

            kwargs = mock_ctrl.on_tool_update.call_args.kwargs
            assert kwargs["status"] == "error"
            assert kwargs["detail"] == "boom"

    def test_terminal_error_retains_exit_code_and_output_tail_before_clipping(self):
        import json

        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)
            data = {"output": "x" * 16000 + "\nlast line", "exit_code": 17, "stderr": "a\nb", "error": "failed"}
            for result in (data, json.dumps(data)):
                agent.tool_progress_callback("tool.completed", "terminal", None, None, is_error=True, result=result)
                kwargs = mock_ctrl.on_tool_update.call_args.kwargs
                detail = kwargs["detail"]
                assert kwargs["status"] == "error"
                assert detail.startswith("退出码: 17") and detail.endswith("last line")
                assert "failed" in detail and "a\nb" in detail and len(detail) < 1200

    def test_tool_completed_keeps_preview_for_other_tools(self):
        mock_ctrl = _make_mock_ctrl()
        with patch("hermes_lark_streaming.patching.hooks.get_controller", return_value=mock_ctrl):
            _set_msg_ctx()
            agent = FakeAgent()
            _maybe_wrap_callbacks(agent)

            agent.tool_progress_callback(
                "tool.completed", "terminal", "done", None, duration=1.0, is_error=False, result="x" * 9000
            )

            assert mock_ctrl.on_tool_update.call_args.kwargs["detail"] == "done"
