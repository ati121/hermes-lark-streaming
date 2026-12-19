"""Provider decode aggregation, turn isolation, and gateway footer delivery."""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from hermes_lark_streaming.cardkit.elements import _render_footer_field
from hermes_lark_streaming.controller import CardSession, StreamCardController
from hermes_lark_streaming.patching import (
    _maybe_wrap_callbacks,
    _msg_ctx,
    _session_contexts,
    _session_contexts_lock,
    _thread_local_ctx,
)
from hermes_lark_streaming.patching.gateway import (
    _wrap_run_agent,
    _wrap_run_background_task,
)
from hermes_lark_streaming.patching.usage import (
    RequestTotals,
    _maybe_wrap_api_usage,
    _output_tokens,
    _snapshot_usage,
    _speed_footer,
    _totals_for_context,
)
from hermes_lark_streaming.state.linear import UnifiedLinearState
from hermes_lark_streaming.state.phase import CardPhase


def _chat_usage(output=135, reasoning=678, total=839):
    return {
        "prompt_tokens": 26, "completion_tokens": output,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": total,
    }


@pytest.fixture
def make_agent(monkeypatch):
    relay = ModuleType("agent.relay_llm")

    def stream(request, factory, **kwargs):
        return factory(request)

    relay.stream = stream
    monkeypatch.setitem(sys.modules, "agent.relay_llm", relay)
    token = _msg_ctx.set({"message_id": "speed-message", "event_message_id": "speed-message"})
    previous = getattr(_thread_local_ctx, "data", None)
    _thread_local_ctx.data = None

    def make(usage=None):
        agent = SimpleNamespace(
            session_id="speed-session", response=SimpleNamespace(usage=usage),
            _last_turn_usage={"output_tokens": 9999}, calls=[], during=None,
            stream_delta_callback=lambda text: None,
            interim_assistant_callback=lambda text: None,
        )

        def api_call(api_kwargs, **kwargs):
            agent.calls.append((api_kwargs, kwargs))
            if agent.during:
                agent.during()
            if isinstance(agent.response, BaseException):
                raise agent.response
            # Both helpers can stream internally (Codex passthrough included).
            if not getattr(agent, "nonstream", False):
                list(relay.stream(api_kwargs, lambda _: iter([
                    {"choices": [{"delta": {"content": "first"}}]},
                    {"choices": [{"delta": {"content": "last"}}]},
                ]), session_id=agent.session_id))
            if kwargs.get("on_first_delta"):
                kwargs["on_first_delta"]()
            return agent.response

        agent._interruptible_api_call = api_call
        agent._interruptible_streaming_api_call = api_call
        return agent

    yield make
    _msg_ctx.reset(token)
    _thread_local_ctx.data = previous


def _call(agent, start, end, method="_interruptible_streaming_api_call", ttft=0.0, **kwargs):
    with patch(
        "hermes_lark_streaming.patching.usage.monotonic",
        side_effect=[start - ttft, start, end, end],
    ):
        return getattr(agent, method)({}, **kwargs)


def _speed(data):
    return _render_footer_field(
        "speed", data, is_error=False, is_aborted=False, show_label=False,
    )[0]


@pytest.mark.parametrize(("output", "reasoning", "total", "expected"), [
    (135, 678, 839, 813), (1000, 200, 1226, 1200), (135, 135, 296, 270),
    (500, 320, 526, 500), (135, 135, 161, 135), (135, 0, 161, 135),
    (135, 678, None, 135), (135, 678, 999, 135),
])
def test_output_includes_reasoning_once(output, reasoning, total, expected):
    assert _output_tokens(_snapshot_usage(_chat_usage(output, reasoning, total))) == expected


@pytest.mark.parametrize("bad", [None, "135", True, float("nan"), float("inf"), -1, 1.5])
def test_invalid_output_is_not_guessed(bad):
    assert _output_tokens(_snapshot_usage(_chat_usage(output=bad))) is None


def test_responses_and_anthropic_usage_shapes():
    usage = SimpleNamespace(
        input_tokens=1026, output_tokens=500, total_tokens=1526,
        output_tokens_details=SimpleNamespace(reasoning_tokens=320),
    )
    assert _output_tokens(_snapshot_usage(usage)) == 500
    assert _output_tokens(_snapshot_usage(SimpleNamespace(output_tokens=135))) == 135


@pytest.mark.parametrize("method", ["_interruptible_api_call", "_interruptible_streaming_api_call"])
def test_capture_preserves_response_and_provider_usage(make_agent, method):
    usage = _chat_usage()
    agent = make_agent(usage)
    totals = _totals_for_context(_msg_ctx.get())
    _maybe_wrap_api_usage(agent, totals)
    assert _call(agent, 1, 4, method) is agent.response
    assert agent.calls == [({}, {})]
    usage["completion_tokens"] = 1
    assert totals.footer()["speed_output_tokens"] == 135
    assert totals.footer()["speed_request_seconds"] == 3
    assert _speed(totals.footer()) == "45 token/s"
    assert agent._last_turn_usage == {"output_tokens": 9999}


def test_weighted_average_includes_all_requests_not_tool_wait(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    _call(agent, 10, 12)
    # Repeated callback setup, tools, and idle time cannot clear the accumulator.
    _maybe_wrap_callbacks(agent)
    agent.response = SimpleNamespace(usage=_chat_usage(output=900, reasoning=0, total=926))
    _call(agent, 100, 109, method="_interruptible_api_call")
    footer = _speed_footer(_msg_ctx.get())
    assert footer == {
        "speed_output_tokens": 1000, "speed_request_seconds": 11,
        "speed_requests": 2, "speed_total_requests": 2,
    }
    assert _speed(footer) == "91 token/s"  # 1000 output tokens over 11 seconds.


@pytest.mark.asyncio
@pytest.mark.parametrize("second_turn_measurable", [True, False])
async def test_same_session_question_has_its_own_weighted_rate(make_agent, second_turn_measurable):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))

    async def run(self, message, *args, **kwargs):
        _maybe_wrap_callbacks(agent)
        first_turn = message == "first question"
        agent.nonstream = not first_turn and not second_turn_measurable
        agent.response = SimpleNamespace(usage=_chat_usage(
            output=100 if first_turn else 900,
            reasoning=0, total=126 if first_turn else 926,
        ))
        for index in range(12 if first_turn else 15):
            start = index * 20 + 1
            seconds = 2 if first_turn else (0.29 if index == 0 else 9)
            _call(agent, start, start + seconds)
        return {"final_response": "done"}

    wrapped = _wrap_run_agent(run)
    contexts = []
    with patch("hermes_lark_streaming.patching.hooks.on_message_completed", return_value=True) as completed:
        for message in ("first question", "second question"):
            ctx = {"message_id": message, "event_message_id": message}
            contexts.append(ctx)
            _msg_ctx.set(ctx)
            await wrapped(
                SimpleNamespace(), message, "", [], SimpleNamespace(), agent.session_id,
                event_message_id=message,
            )

    first_footer = completed.call_args_list[0].kwargs["tokens"]
    second_footer = completed.call_args_list[1].kwargs["tokens"]
    assert first_footer["speed_total_requests"] == 12
    assert first_footer["speed_requests"] == 12
    assert first_footer["speed_output_tokens"] == 1200
    assert first_footer["speed_request_seconds"] == 24
    assert _speed(first_footer) == "50 token/s"
    assert second_footer["speed_total_requests"] == 15
    if second_turn_measurable:
        assert second_footer["speed_requests"] == 14
        assert second_footer["speed_output_tokens"] == 12600
        assert second_footer["speed_request_seconds"] == 126
        assert _speed(second_footer) == "100 token/s"
    else:
        assert second_footer["speed_requests"] == 0
        assert "speed_output_tokens" not in second_footer
        assert _speed(second_footer) is None
    assert contexts[0]["_speed_totals"] is not contexts[1]["_speed_totals"]
    assert _speed(_speed_footer(contexts[0])) == "50 token/s"


@pytest.mark.parametrize("auxiliary", [
    {"call_role": "auxiliary:compression"},
    {"metadata": {"call_role": "compaction"}},
])
def test_auxiliary_requests_never_enter_speed_samples(make_agent, auxiliary):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    ctx = {"message_id": "auxiliary", "event_message_id": "auxiliary"}
    _msg_ctx.set(ctx)
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    agent.response = SimpleNamespace(
        usage=_chat_usage(output=900, reasoning=0, total=926)
    )
    _call(agent, 10, 19, **auxiliary)

    footer = _speed_footer(ctx)
    assert footer["speed_output_tokens"] == 100
    assert footer["speed_request_seconds"] == 2
    assert footer["speed_requests"] == 1
    assert footer["speed_total_requests"] == 1


def test_compaction_keeps_entire_question_rate_and_excludes_auxiliary(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    agent._touch_activity = Mock()
    ctx = {"message_id": "compacted", "event_message_id": "compacted"}
    _msg_ctx.set(ctx)
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)

    agent.response = SimpleNamespace(
        usage=_chat_usage(output=900, reasoning=0, total=926)
    )
    with patch("hermes_lark_streaming.patching.hooks.on_compression_started"), patch(
        "hermes_lark_streaming.patching.hooks.on_compression_completed",
    ):
        agent._touch_activity("context compression started")
        _call(agent, 10, 19, call_role="auxiliary:compression")
        agent._touch_activity("context compression in progress")
        agent._touch_activity("context compression completed")
    _call(agent, 100, 109)

    footer = _speed_footer(ctx)
    assert footer["speed_output_tokens"] == 1000
    assert footer["speed_request_seconds"] == 11
    assert footer["speed_requests"] == 2
    assert footer["speed_total_requests"] == 2
    assert _speed(footer) == "91 token/s"


def test_cached_agent_resets_only_when_turn_changes(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    wrapped = agent._interruptible_streaming_api_call
    first = Mock()
    with patch("hermes_lark_streaming.patching.hooks.on_model_activity") as activity:
        _call(agent, 1, 3, on_first_delta=first)
    first.assert_called_once_with()
    activity.assert_called_once()
    old_ctx = _msg_ctx.get()
    _msg_ctx.set({"message_id": "next", "event_message_id": "next"})
    _maybe_wrap_callbacks(agent)
    assert agent._interruptible_streaming_api_call is wrapped
    assert _speed(_speed_footer(_msg_ctx.get())) is None
    _call(agent, 20, 25)
    assert _speed(_speed_footer(old_ctx)) == "50 token/s"
    assert _speed(_speed_footer(_msg_ctx.get())) == "20 token/s"


@pytest.mark.parametrize("outcome", ["missing", "exception", "unreadable"])
def test_incomplete_request_uses_measured_subset_with_coverage(make_agent, outcome):
    agent = make_agent(_chat_usage(reasoning=0, total=161))
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    if outcome == "exception":
        failure = RuntimeError("provider failed")
        agent.response = failure
        with pytest.raises(RuntimeError) as raised:
            _call(agent, 4, 6)
        assert raised.value is failure
    else:
        class Unreadable:
            @property
            def usage(self):
                raise ValueError("unreadable usage")
        agent.response = Unreadable() if outcome == "unreadable" else SimpleNamespace(usage=None)
        assert _call(agent, 4, 6) is agent.response
    footer = _speed_footer(_msg_ctx.get())
    assert footer == {
        "speed_output_tokens": 135, "speed_request_seconds": 2.0,
        "speed_requests": 1, "speed_total_requests": 2,
    }
    assert _speed(footer) == "68 token/s"


def test_old_canonical_usage_is_not_a_current_turn_measurement(make_agent):
    agent = SimpleNamespace(_last_turn_usage={"output_tokens": 500})
    _maybe_wrap_callbacks(agent)
    assert _speed(_speed_footer(_msg_ctx.get())) is None


def test_nested_stream_to_nonstream_fallback_is_not_double_counted(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    agent._interruptible_streaming_api_call = lambda *a, **kw: agent._interruptible_api_call(*a, **kw)
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    assert _speed_footer(_msg_ctx.get())["speed_total_requests"] == 1
    assert _speed(_speed_footer(_msg_ctx.get())) == "50 token/s"


def test_inflight_request_keeps_old_owner_when_agent_is_rebound(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    old_ctx = _msg_ctx.get()
    new_ctx = {"message_id": "new", "event_message_id": "new"}

    def change_turn():
        _msg_ctx.set(new_ctx)
        _maybe_wrap_callbacks(agent)
        assert _speed(_speed_footer(old_ctx)) is None  # In-flight is incomplete.

    agent.during = change_turn
    _call(agent, 1, 3)
    assert _speed(_speed_footer(old_ctx)) == "50 token/s"
    assert _speed(_speed_footer(new_ctx)) is None


def test_live_context_wins_over_rebound_agent_totals(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    old_turn = _msg_ctx.get()
    new_turn = {"message_id": "other-turn", "event_message_id": "other-turn"}
    _msg_ctx.set(new_turn)
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 6)
    _msg_ctx.set(old_turn)
    _call(agent, 10, 12)
    assert _speed(_speed_footer(old_turn)) == "50 token/s"
    assert _speed(_speed_footer(new_turn)) == "20 token/s"


def test_replacement_agent_keeps_previous_requests_in_same_turn(make_agent):
    first = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(first)
    _call(first, 1, 3)
    replacement = make_agent(_chat_usage(output=900, reasoning=0, total=926))
    _maybe_wrap_callbacks(replacement)
    _call(replacement, 10, 19)
    footer = _speed_footer(_msg_ctx.get())
    assert footer["speed_requests"] == 2
    assert _speed(footer) == "91 token/s"


def test_nonstream_request_does_not_use_full_request_latency(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    agent.nonstream = True
    _call(agent, 10, 15, method="_interruptible_api_call")
    footer = _speed_footer(_msg_ctx.get())
    assert footer == {
        "speed_output_tokens": 100, "speed_request_seconds": 2.0,
        "speed_requests": 1, "speed_total_requests": 2,
    }
    assert _speed(footer) == "50 token/s"


@pytest.mark.asyncio
async def test_eventless_continuation_keeps_entire_card_totals(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))

    async def run(self, message, *args, **kwargs):
        _maybe_wrap_callbacks(agent)
        if kwargs.get("_interrupt_depth", 0) == 0:
            for n in range(3):
                _call(agent, n * 10 + 1, n * 10 + 3)
            return await wrapped(
                self, "internal continuation", "", [], SimpleNamespace(), agent.session_id,
                _interrupt_depth=1, event_message_id=None,
            )
        _call(agent, 50, 52)
        return {"final_response": "done", "api_calls": 1}

    wrapped = _wrap_run_agent(run)
    with patch("hermes_lark_streaming.patching.hooks.on_message_completed", return_value=True) as completed:
        result = await wrapped(
            SimpleNamespace(), "question", "", [], SimpleNamespace(), agent.session_id,
            event_message_id="speed-message",
        )
    assert result["api_calls"] == 1
    assert len(completed.call_args_list) == 2
    for call in completed.call_args_list:
        footer = call.kwargs["tokens"]
        assert footer["speed_total_requests"] == 4
        assert footer["speed_output_tokens"] == 400
        assert footer["speed_request_seconds"] == 8
        assert _speed(footer) == "50 token/s"
        data = {**footer, "api_calls": call.kwargs["api_calls"]}
        assert _render_footer_field("api_calls", data, False, False, False)[0] == "API 4"


def test_detached_fork_cannot_steal_usage_or_output(make_agent):
    agent = make_agent(_chat_usage())
    fork = make_agent(_chat_usage())
    fork._persist_disabled = True
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    _maybe_wrap_callbacks(fork)
    assert _msg_ctx.get()["_agent_ref"] is agent
    assert not getattr(fork._interruptible_api_call, "_hls_usage_wrapper", False)
    assert _speed_footer(_msg_ctx.get())["speed_total_requests"] == 1


def test_worker_registry_context_shares_totals_with_gateway(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    ctx = _msg_ctx.get()
    totals = _totals_for_context(ctx)
    with _session_contexts_lock:
        _session_contexts[agent.session_id] = dict(ctx)
    try:
        _msg_ctx.set(None)
        _maybe_wrap_callbacks(agent)
        _call(agent, 1, 3)
        assert agent._hls_speed_totals is totals
        assert _speed(_speed_footer(ctx)) == "50 token/s"
    finally:
        with _session_contexts_lock:
            _session_contexts.pop(agent.session_id, None)


def test_parallel_requests_have_matched_sums(make_agent):
    totals = RequestTotals()

    def measure(_):
        totals.start()
        totals.record(100, 2)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(measure, range(20)))
    assert totals.footer() == {
        "speed_requests": 20, "speed_total_requests": 20,
        "speed_output_tokens": 2000, "speed_request_seconds": 40,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stream", "burst", "nonstream"])
async def test_gateway_aggregates_all_tool_rounds_independent_of_text_delivery(make_agent, monkeypatch, transport):
    ctrl = StreamCardController()
    ctrl._cfg._raw = {
        "hermes_lark_streaming": {"enabled": True},
        "feishu": {"app_id": "test-app", "app_secret": "test-secret"},
    }
    monkeypatch.setattr(ctrl, "_schedule_linear_flush", Mock())
    monkeypatch.setattr(ctrl, "_complete_session", Mock())
    monkeypatch.setattr("hermes_lark_streaming.patching.hooks.get_controller", lambda: ctrl)
    session = CardSession("speed-message", "chat", asyncio.get_running_loop())
    session.state = CardPhase.STREAMING
    session.linear = True
    session.unified_state = UnifiedLinearState()
    ctrl._sessions[session.message_id] = session
    usage = _chat_usage(output=100, reasoning=0, total=126)
    agent = make_agent(usage)

    async def run_agent(*args, **kwargs):
        # Mirrors Hermes' executor hop: context copies share the accumulator.
        copy_context().run(_maybe_wrap_callbacks, agent)
        _call(agent, 1, 3)
        agent.tool_gen_callback("read")
        ctrl.on_tool_update(message_id=session.message_id, tool_name="read", status="started")
        ctrl.on_tool_update(message_id=session.message_id, tool_name="read", status="completed")
        ctrl.on_compression_started(message_id=session.message_id)
        ctrl.on_compression_completed(message_id=session.message_id)
        agent.response = SimpleNamespace(usage=_chat_usage(output=900, reasoning=0, total=926))
        method = "_interruptible_api_call" if transport == "nonstream" else "_interruptible_streaming_api_call"
        _call(agent, 100, 109, method=method)
        if transport == "stream":
            agent.stream_delta_callback("first ")
            agent.stream_delta_callback("last")
        elif transport == "burst":
            agent.stream_delta_callback("first last")
        # Hermes' mutated/session totals must never be used for this rate.
        agent._last_turn_usage = {"output_tokens": 90000}
        return {"final_response": "first last", "model": "example", "output_tokens": 9000, "api_calls": 1}

    result = await _wrap_run_agent(run_agent)(
        SimpleNamespace(), "question", "", [], SimpleNamespace(), agent.session_id,
        event_message_id=session.message_id,
    )
    assert result["already_sent"] is True
    assert session.footer["output_tokens"] == 9000
    assert session.footer["speed_output_tokens"] == 1000
    assert session.footer["speed_request_seconds"] == 11
    assert session.footer["speed_requests"] == 2
    assert _render_footer_field("api_calls", session.footer, False, False, False)[0] == "API 2"
    assert _speed(session.footer) == "91 token/s"
    assert usage == _chat_usage(output=100, reasoning=0, total=126)


@pytest.mark.asyncio
async def test_background_completion_receives_aggregate(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))

    async def run(*args, **kwargs):
        _maybe_wrap_callbacks(agent)
        _call(agent, 1, 3)
        _call(agent, 5, 7)
        return {"final_response": "done"}

    source = SimpleNamespace(platform=SimpleNamespace(value="feishu"), chat_id="test-chat")
    with patch("hermes_lark_streaming.patching.hooks.on_message_started"), patch(
        "hermes_lark_streaming.patching.hooks.on_message_completed", return_value=True,
    ) as completed:
        result = await _wrap_run_background_task(run)(SimpleNamespace(), "question", source, "test-task")
    assert result["_hls_card_sent"] is True
    assert _speed(completed.call_args.kwargs["tokens"]) == "50 token/s"
    assert completed.call_args.kwargs["tokens"]["speed_requests"] == 2


@pytest.mark.asyncio
async def test_recursive_interrupt_has_independent_request_totals(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    parent = _msg_ctx.get()
    parent_totals = _totals_for_context(parent)

    async def child(*args, **kwargs):
        _maybe_wrap_callbacks(agent)
        assert _totals_for_context(_msg_ctx.get()) is not parent_totals
        _call(agent, 10, 15)
        _call(agent, 20, 25)
        return {"final_response": "child answer"}

    with patch("hermes_lark_streaming.patching.hooks.on_message_started"), patch(
        "hermes_lark_streaming.patching.hooks.on_message_interrupted",
    ), patch(
        "hermes_lark_streaming.patching.hooks.on_message_completed", return_value=True,
    ) as completed:
        await _wrap_run_agent(child)(
            SimpleNamespace(), "follow-up", "", [], SimpleNamespace(), agent.session_id,
            event_message_id="child-message", _interrupt_depth=1,
        )

    child_completion, parent_completion = completed.call_args_list
    assert child_completion.kwargs["message_id"] == "child-message"
    assert _speed(child_completion.kwargs["tokens"]) == "20 token/s"
    assert child_completion.kwargs["tokens"]["speed_total_requests"] == 2
    assert parent_completion.kwargs["aborted"] is True
    assert _speed(_speed_footer(parent)) == "50 token/s"
    assert _msg_ctx.get()["_speed_totals"] is parent_totals


def test_zero_output_request_has_no_decode_window(make_agent):
    agent = make_agent(_chat_usage(output=0, reasoning=0, total=26))
    _maybe_wrap_callbacks(agent)
    _call(agent, 1, 3)
    agent.response = SimpleNamespace(usage=_chat_usage(output=100, reasoning=0, total=126))
    _call(agent, 10, 13)
    footer = _speed_footer(_msg_ctx.get())
    assert footer["speed_total_requests"] == 2
    assert footer["speed_output_tokens"] == 100
    assert footer["speed_request_seconds"] == 3.0
    assert _speed(footer) == "33 token/s"


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan")])
def test_unusable_request_clock_is_excluded_from_partial_average(seconds):
    totals = RequestTotals()
    totals.start()
    totals.record(100, 2)
    totals.start()
    totals.record(100, seconds)
    assert _speed(totals.footer()) == "50 token/s"


def test_min_window_counts_toward_weighted_speed_but_shorter_only_toward_ttft(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    _call(agent, 5.0, 5.299, ttft=1.0)
    _call(agent, 10.0, 10.3, ttft=2.0)
    _call(agent, 15.0, 16.7, ttft=3.0)
    footer = _speed_footer(_msg_ctx.get())
    assert footer["speed_requests"] == 2
    assert footer["speed_total_requests"] == 3
    assert footer["speed_output_tokens"] == 200
    assert footer["speed_request_seconds"] == pytest.approx(2.0)
    assert footer["speed_ttft_requests"] == 3
    assert footer["speed_ttft_seconds"] == 6.0
    assert _speed(footer) == "TTFT 2.0s · 100 token/s"


def test_turn_average_ttft_includes_short_requests_and_formats_before_speed(make_agent):
    agent = make_agent(_chat_usage(output=100, reasoning=0, total=126))
    _maybe_wrap_callbacks(agent)
    # Short tool-call request (0.05s decode -> excluded from decode speed, included in TTFT).
    _call(agent, 5.0, 5.05, ttft=1.0)
    # Measurable decode request (2.0s decode, 50 token/s, 3.0s TTFT).
    _call(agent, 15.0, 17.0, ttft=3.0)
    footer = _speed_footer(_msg_ctx.get())
    assert footer["speed_ttft_requests"] == 2
    assert footer["speed_ttft_seconds"] == pytest.approx(4.0)
    assert _speed(footer) == "TTFT 2.0s · 50 token/s"
