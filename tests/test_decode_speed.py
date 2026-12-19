"""Provider-side decode timing, independently of gateway/display latency."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
from hermes_lark_streaming.cardkit.elements import _render_footer_field
from hermes_lark_streaming.patching import _maybe_wrap_callbacks, _msg_ctx
from hermes_lark_streaming.patching.usage import (
    StreamTiming,
    _chunk_sizes,
    _ObservedStream,
    _speed_footer,
)


def _usage(output, reasoning=0):
    return {
        "output_tokens": output, "reasoning_tokens": reasoning,
        "prompt_tokens": 100, "total_tokens": 100 + output,
    }


def _timing(events, end):
    return StreamTiming("synthetic", first=events[0][0], ended=end, events=events, streams=1)


def test_decode_excludes_prefill_and_host_teardown():
    # Request started at zero, first text at 8s, provider EOF at 10s;
    # UI callbacks and the host's monitoring thread may return at 12s.
    timing = _timing([(8, 10, 0, 0), (9, 10, 0, 0), (10, 10, 0, 0)], 10)
    assert timing.decode(_usage(400)) == (400, 2)


@pytest.mark.parametrize(("events", "end", "usage", "expected"), [
    ([(1, 0, 10, 0), (8, 10, 0, 0), (9, 10, 0, 0), (10, 10, 0, 0)], 10, _usage(1500, 1100), (400, 2)),
    ([(8, 10, 0, 0), (9, 10, 0, 0), (10, 10, 0, 0)], 10, _usage(500, 400), (100, 2)),
    ([(1, 0, 10, 0), (3, 0, 10, 0), (5, 0, 0, 10)], 5, _usage(800, 700), (800, 4)),
    ([(1, 0, 0, 10), (3, 0, 0, 10), (5, 0, 0, 10)], 5, _usage(800), (800, 4)),
    ([(1, 0, 0, 10), (3, 0, 0, 10), (5, 0, 0, 10)], 5, _usage(800, 700), (100, 4)),
    (
        [(1, 0, 10, 0), (2, 20, 0, 0), (2.2, 0, 0, 200), (2.5, 0, 0, 200), (2.8, 0, 0, 200), (3.0, 0, 0, 200)],
        3.0,
        _usage(900, 500),
        (400, 1.0),
    ),
    (
        [(1, 0, 10, 0), (2, 20, 0, 0), (2.95, 0, 0, 25), (2.96, 0, 0, 2900)],
        3.0,
        _usage(900, 500),
        (400, 1.0),
    ),
    (
        [(1, 0, 10, 0), (2, 20, 0, 0), (2.02, 0, 0, 800)],
        5.0,
        _usage(900, 500),
        (None, 0),
    ),
    ([(8, 10, 0, 0)], 8.5, _usage(800), (None, 0)),
    ([(1, 10, 0, 0), (1.08, 10, 0, 0)], 1.08, _usage(250), (None, 0)),
    ([(1, 10, 0, 0), (1.299, 10, 0, 0)], 1.299, _usage(20), (None, 0)),
    ([(1, 10, 0, 0), (1.3, 10, 0, 0)], 1.3, _usage(20), (20, pytest.approx(0.3))),
    ([(1, 10, 0, 0), (1.3, 10, 0, 0)], 1.3, _usage(3001), (None, 0)),
    ([(1, 10, 0, 0), (1.301, 10, 0, 0)], 1.301, _usage(20), (20, pytest.approx(0.301))),
    ([(1, 10, 0, 0), (1.5, 10, 0, 0)], 1.5, _usage(20), (20, 0.5)),
    ([(1, 10, 0, 0), (1.5, 10, 0, 0)], 1.5, _usage(5001), (None, 0)),
    ([(1, 10, 0, 0), (1.501, 10, 0, 0)], 1.501, _usage(20), (20, pytest.approx(0.501))),
    ([(1, 10, 0, 0), (1.9, 10, 0, 0)], 1.9, _usage(20), (20, pytest.approx(0.9))),
    ([(1, 10, 0, 0), (2, 10, 0, 0)], 2, _usage(20), (20, 1)),
    ([(1, 10, 0, 0), (2.1, 10, 0, 0)], 2.1, _usage(20), (20, pytest.approx(1.1))),
    ([(1, 1, 0, 0), (9, 99, 0, 0)], 10, _usage(800), (None, 0)),
    ([(1, 0, 10, 0), (11, 50, 0, 0), (11.2, 50, 0, 0)], 11.2, _usage(550, 20), (None, 0)),
    ([(1, 10, 0, 0), (1.05, 10, 0, 0)], 1.05, _usage(100), (None, 0)),
    ([(1, 10, 0, 0), (2, 10, 0, 0)], 2, _usage(10001), (None, 0)),
])
def test_reasoning_aware_speed_and_minimum_window(events, end, usage, expected):
    assert _timing(events, end).decode(usage) == expected


@pytest.mark.parametrize(("chunk", "sizes"), [
    ({"choices": [{"delta": {"role": "assistant"}}]}, (0, 0, 0)),
    ({"usage": {"completion_tokens": 100}}, (0, 0, 0)),
    ({"choices": [{"delta": {"reasoning_content": "think"}}]}, (0, 5, 0)),
    ({"choices": [{"delta": {"tool_calls": [{"function": {"arguments": "abcd"}}]}}]}, (0, 0, 4)),
    ({"type": "content_block_delta", "delta": {"thinking": "abc"}}, (0, 3, 0)),
    ({"type": "content_block_delta", "delta": {"partial_json": "{}"}}, (0, 0, 2)),
    ({"type": "content_block_start", "content_block": {"type": "tool_use", "name": "read"}}, (0, 0, 4)),
    ({"type": "response.output_text.delta", "delta": "abcd"}, (4, 0, 0)),
    ({"type": "response.reasoning_summary_text.delta", "delta": "plan"}, (0, 4, 0)),
    ({"type": "response.reasoning_text.delta", "delta": "think"}, (0, 5, 0)),
    ({"type": "response.output_item.added", "item": {"type": "function_call", "name": "terminal"}}, (0, 0, 8)),
    ({"type": "response.function_call_arguments.delta", "delta": "args"}, (0, 0, 4)),
])
def test_transport_shapes(chunk, sizes):
    assert _chunk_sizes(chunk) == sizes


def test_stream_proxy_preserves_identity_close_and_provider_exception():
    chunk = {"choices": [{"delta": {"content": "text"}}]}
    failure = RuntimeError("synthetic disconnect")

    class Raw:
        final_response = None
        closed = False

        def __iter__(self):
            yield chunk
            raise failure

        def close(self):
            self.closed = True

    raw = Raw()
    observed = _ObservedStream(raw, StreamTiming("synthetic"))
    assert observed.final_response is None
    assert next(observed) is chunk
    with pytest.raises(RuntimeError) as caught:
        next(observed)
    assert caught.value is failure
    observed.close()
    assert raw.closed


def test_request_with_multiple_raw_attempts_does_not_mix_usage():
    timing = _timing([(1, 10, 0, 0), (2, 10, 0, 0)], 2)
    timing.streams = 2
    assert timing.decode(_usage(100)) == (None, 0)


def test_provider_measurement_survives_executor_prefetch_and_ui_delay(monkeypatch):
    # This uses the same Relay factory seam as Hermes: raw iteration is in a
    # context-copied worker, and all UI delivery happens AFTER it was consumed.
    clock = [0.0]
    relay = ModuleType("agent.relay_llm")

    def stream(request, factory, **kwargs):
        chunks = copy_context().run(lambda: list(factory(request)))
        clock[0] = 12.0  # Relay post-processing / buffered display.
        return iter(chunks)

    relay.stream = stream
    monkeypatch.setitem(sys.modules, "agent.relay_llm", relay)
    ctx = {"message_id": "synthetic", "event_message_id": "synthetic"}
    token = _msg_ctx.set(ctx)
    try:
        agent = SimpleNamespace(session_id="synthetic")

        def raw(_):
            clock[0] = 1.0
            yield {"choices": [{"delta": {"role": "assistant"}}]}
            for at in (8, 9, 10):
                clock[0] = float(at)
                yield {"choices": [{"delta": {"content": "synthetic"}}]}

        def api(request, **kwargs):
            with ThreadPoolExecutor(max_workers=1) as pool:
                chunks = pool.submit(copy_context().run, lambda: list(relay.stream(
                    request, raw, session_id=agent.session_id,
                ))).result()
            assert len(chunks) == 4
            assert clock[0] == 12
            return SimpleNamespace(usage={"completion_tokens": 400})

        agent._interruptible_streaming_api_call = api
        _maybe_wrap_callbacks(agent)
        with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=lambda: clock[0]):
            agent._interruptible_streaming_api_call({})
        footer = _speed_footer(ctx)
        assert footer["speed_output_tokens"] == 400
        assert footer["speed_request_seconds"] == 2
        assert footer["speed_total_requests"] == 1
        assert footer["speed_ttft_seconds"] == 8
        assert footer["speed_ttft_requests"] == 1
    finally:
        _msg_ctx.reset(token)


@pytest.mark.parametrize("chunk", [
    {"choices": [{"delta": {"model_extra": {"reasoning": "think"}}}]},
    {"choices": [{"delta": {"reasoning_details": [{"summary": "plan"}]}}]},
    {"choices": [{"delta": {"refusal": "no"}}]},
    {"type": "content_block_start", "content_block": {"type": "redacted_thinking", "data": "enc"}},
    {"type": "content_block_start", "content_block": {"type": "server_tool_use", "name": "lookup"}},
    {"type": "response.text.delta", "delta": "hello"},
    {"type": "response.refusal.delta", "delta": "no"},
])
def test_ttft_signals_do_not_change_legacy_decode_start(chunk):
    timing = StreamTiming("synthetic", started=0, streams=1)
    with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=[2, 6, 7, 8]):
        timing.observe(chunk)
        for _ in range(3):
            timing.observe({"type": "response.output_text.delta", "delta": "text"})
    timing.ended = 8
    assert timing.ttft() == 2
    assert timing.decode(_usage(100)) == (100, 2)


def test_octopus_ttft_and_legacy_answer_only_window_are_independent():
    timing = StreamTiming("synthetic", started=0, streams=1, octopus=True)
    with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=[2, 4, 8, 9, 10]):
        timing.observe({"type": "response.created"})
        timing.observe({"type": "response.reasoning_summary_text.delta", "delta": "plan"})
        for _ in range(3):
            timing.observe({"type": "response.output_text.delta", "delta": "text"})
        timing.observe({"type": "response.completed"})
    timing.ended = 10.5
    assert timing.ttft() == 2
    assert timing.decode(_usage(500, 400)) == (100, 2.5)


def test_responses_visible_reasoning_tool_only_measures_full_decode():
    timing = StreamTiming("synthetic", started=0, streams=1, octopus=True)
    with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=[2, 4, 8, 10]):
        timing.observe({"type": "response.created"})
        timing.observe({"type": "response.reasoning_summary_text.delta", "delta": "summary"})
        for _ in range(2):
            timing.observe({"type": "response.function_call_arguments.delta", "delta": "args"})
    timing.ended = 10
    assert timing.ttft() == 2
    assert timing.decode(_usage(500, 400)) == (500, 6)
    assert timing.last_skip_reason is None


def test_hidden_reasoning_tool_only_subtracts_reasoning_and_measures_tool_window():
    timing = StreamTiming("synthetic", started=0, streams=1, octopus=True)
    with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=[2.1, 2.1, 7.65, 7.67]):
        timing.observe({"type": "response.created"})
        timing.observe({"type": "response.output_item.added", "item": {"type": "function_call", "name": "write_note"}})
        timing.observe({"type": "response.function_call_arguments.delta", "delta": '{"title":"x","content":"'})
        timing.observe({"type": "response.function_call_arguments.delta", "delta": "y" * 2000})
    timing.ended = 7.75
    assert timing.ttft() == pytest.approx(2.1)
    assert timing.decode(_usage(1415, 238)) == (1177, pytest.approx(5.65))
    assert timing.last_skip_reason is None


def test_hidden_reasoning_without_visible_output_preserves_ttft_without_speed():
    timing = StreamTiming("synthetic", started=0, streams=1, octopus=True)
    with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=[2, 8]):
        timing.observe({"type": "response.created"})
        timing.observe({"type": "response.refusal.delta", "delta": "no"})
    timing.ended = 10
    assert timing.ttft() == 2
    assert timing.decode(_usage(500, 400)) == (None, 0)
    assert timing.last_skip_reason == "no_stream"


def test_reasoning_with_preamble_text_and_buffered_tool_json_measures_decode():
    timing = StreamTiming("synthetic", started=0, streams=1, octopus=True)
    with patch("hermes_lark_streaming.patching.usage.monotonic", side_effect=[2.3, 2.3, 2.37, 2.39, 9.85, 9.852]):
        timing.observe({"type": "response.created"})
        timing.observe({"type": "response.reasoning_summary_text.delta", "delta": "thinking"})
        timing.observe({"type": "response.output_text.delta", "delta": "checking now"})
        timing.observe({"type": "response.output_item.added", "item": {"type": "function_call", "name": "write_note"}})
        timing.observe({"type": "response.function_call_arguments.delta", "delta": '{"title":"t","content":"'})
        timing.observe({"type": "response.function_call_arguments.delta", "delta": "x" * 2900})
    timing.ended = 10.0
    assert timing.ttft() == pytest.approx(2.3)
    assert timing.decode(_usage(1943, 325)) == (1618, pytest.approx(7.63))
    assert timing.last_skip_reason is None


def test_api_count_prefers_current_turn_over_session_total():
    data = {"api_calls": 1, "speed_api_requests": 2, "speed_total_requests": 14}
    assert _render_footer_field("api_calls", data, False, False, False)[0] == "API 2"
    assert _render_footer_field(
        "api_calls", {"api_calls": 1, "speed_total_requests": 14}, False, False, False,
    )[0] == "API 14"
    assert _render_footer_field("api_calls", {"api_calls": 3}, False, False, False)[0] == "API 3"
