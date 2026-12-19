"""Measure provider decode speed before chunks reach UI callbacks."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from importlib import import_module
from threading import Lock
from time import monotonic
from typing import Any

from ..runtime_globals import shared_object

_logger = logging.getLogger("hermes_lark_streaming")
_API_METHODS = ("_interruptible_api_call", "_interruptible_streaming_api_call")
_active_calls: ContextVar[tuple[int, ...]] = ContextVar("hls_speed_calls", default=())
_stream_timing = shared_object(
    "speed.stream_timing", lambda: ContextVar("hls_stream_timing", default=None),
)
_observer_lock = shared_object("speed.observer_lock", Lock)
_MIN_DECODE_SECONDS = 0.3
_MAX_DECODE_TPS = 10000.0


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def _call_role(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> str:
    """Read Hermes' provider call role without depending on one argument shape."""
    sources = [kwargs]
    if args:
        sources.insert(0, args[0])
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        role = source.get("call_role")
        if role:
            return str(role)
        metadata = source.get("metadata")
        if isinstance(metadata, Mapping) and metadata.get("call_role"):
            return str(metadata["call_role"])
    return ""


def _is_auxiliary_role(role: str) -> bool:
    """Auxiliary work must never enter the main-model speed sample."""
    value = role.strip().lower()
    return (
        value == "auxiliary"
        or value.startswith(("auxiliary:", "auxiliary.", "compression:", "compaction:"))
        or value in ("compression", "compaction")
    )


def _snapshot_usage(usage: Any) -> dict[str, Any] | None:
    """Copy only counters, preserving the provider's original total."""
    if usage is None:
        return None
    output = _field(usage, "completion_tokens")
    prompt = _field(usage, "prompt_tokens")
    reasoning = _field(_field(usage, "completion_tokens_details"), "reasoning_tokens")
    if output is None:
        output = _field(usage, "output_tokens")
    if prompt is None:
        prompt = _field(usage, "input_tokens")
    if reasoning is None:
        reasoning = _field(_field(usage, "output_tokens_details"), "reasoning_tokens")
    if reasoning is None:
        reasoning = _field(usage, "reasoning_tokens")
    return {
        "output_tokens": output,
        "reasoning_tokens": reasoning,
        "prompt_tokens": prompt,
        "total_tokens": _field(usage, "total_tokens"),
    }


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or int(value) != value:
        return None
    return int(value)


def _output_tokens(usage: dict | None) -> int | None:
    """Include reasoning exactly once in the provider's total output."""
    if usage is None:
        return None
    output = _count(usage.get("output_tokens"))
    if output is None:
        return None
    reasoning = _count(usage.get("reasoning_tokens")) or 0
    prompt = _count(usage.get("prompt_tokens"))
    total = _count(usage.get("total_tokens"))
    if reasoning and prompt is not None and total == prompt + output + reasoning:
        # Some compatible providers bill reasoning separately from output.
        return output + reasoning
    return output


def _text_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, (list, tuple)):
        return sum(_text_size(_field(part, "text")) for part in value)
    return 0


def _chunk_sizes(chunk: Any) -> tuple[int, int, int]:
    """Return text/reasoning/tool sizes without retaining response content."""
    text = reasoning = tool = 0
    for choice in _field(chunk, "choices") or ():
        delta = _field(choice, "delta")
        text += _text_size(_field(delta, "content"))
        reasoning += _text_size(
            _field(delta, "reasoning_content") or _field(delta, "reasoning")
            or _field(delta, "reasoning_text")
        )
        for call in _field(delta, "tool_calls") or ():
            function = _field(call, "function")
            tool += _text_size(_field(function, "name")) + _text_size(_field(function, "arguments"))
    kind = _field(chunk, "type")
    if kind == "content_block_start":
        block = _field(chunk, "content_block")
        if _field(block, "type") == "text":
            text += _text_size(_field(block, "text"))
        elif _field(block, "type") == "thinking":
            reasoning += _text_size(_field(block, "thinking"))
        elif _field(block, "type") == "tool_use":
            tool += _text_size(_field(block, "name"))
    elif kind == "content_block_delta":
        delta = _field(chunk, "delta")
        text += _text_size(_field(delta, "text"))
        reasoning += _text_size(_field(delta, "thinking"))
        tool += _text_size(_field(delta, "partial_json"))
    elif kind == "response.output_text.delta":
        text += _text_size(_field(chunk, "delta"))
    elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
        reasoning += _text_size(_field(chunk, "delta"))
    elif kind == "response.output_item.added":
        item = _field(chunk, "item")
        if "function_call" in str(_field(item, "type") or ""):
            tool += _text_size(_field(item, "name")) + _text_size(_field(item, "arguments"))
    elif kind == "response.function_call_arguments.delta":
        tool += _text_size(_field(chunk, "delta"))
    return text, reasoning, tool


def _ttft_only_content(chunk: Any) -> bool:
    """Extra first-token signals that v1.79 did not use for decode speed."""
    for choice in _field(chunk, "choices") or ():
        delta = _field(choice, "delta")
        extra = _field(delta, "model_extra")
        for name in ("content", "refusal", "reasoning_content", "reasoning", "reasoning_text", "reasoning_details"):
            value = _field(delta, name) or _field(extra, name)
            if _text_size(value) or (
                isinstance(value, (list, tuple))
                and any(_text_size(_field(part, "summary")) for part in value)
            ):
                return True
    kind = _field(chunk, "type")
    if kind == "content_block_start":
        block = _field(chunk, "content_block")
        if _field(block, "type") == "redacted_thinking":
            return bool(_text_size(_field(block, "data")))
        return _field(block, "type") == "server_tool_use" and bool(_text_size(_field(block, "name")))
    if kind == "response.output_item.added":
        item = _field(chunk, "item")
        return "function_call" in str(_field(item, "type") or "") and bool(
            _text_size(_field(item, "name")) or _text_size(_field(item, "arguments"))
        )
    if kind in ("response.text.delta", "response.refusal.delta") or (
        isinstance(kind, str) and kind.startswith("response.") and "reasoning" in kind and "delta" in kind
    ):
        return bool(_text_size(_field(chunk, "delta")))
    return False


@dataclass
class StreamTiming:
    session_id: str
    first: float | None = None
    ended: float | None = None
    # Keep sizes/times only, bounded independently of a long stream's chunk count.
    events: list[tuple[float, int, int, int]] = field(default_factory=list)
    overflow: bool = False
    streams: int = 0
    started: float | None = None
    ttft_first: float | None = None
    octopus: bool = False
    created: float | None = None
    last_skip_reason: str | None = None

    def observe(self, chunk: Any) -> None:
        if self.octopus and self.created is None and _field(chunk, "type") == "response.created":
            self.created = monotonic()
            return
        sizes = _chunk_sizes(chunk)
        if not any(sizes):
            if self.ttft_first is None and _ttft_only_content(chunk):
                self.ttft_first = monotonic()
            return
        now = monotonic()
        if self.ttft_first is None:
            self.ttft_first = now
        if self.first is None:
            self.first = now
        if len(self.events) >= 65536:
            self.overflow = True
            return
        self.events.append((now, *sizes))

    def decode(self, usage: dict | None) -> tuple[int | None, float]:
        self.last_skip_reason = None
        output = _output_tokens(usage)
        if output is None or self.first is None or self.ended is None or self.overflow or self.streams != 1:
            self.last_skip_reason = "no_usage" if output is None else "no_stream"
            return None, 0.0
        reasoning = _count((usage or {}).get("reasoning_tokens")) or 0
        first_text = next((at for at, text, _, _ in self.events if text), None)
        first_reasoning = next((at for at, _, think, _ in self.events if think), None)
        first_tool = next((at for at, _, _, tool in self.events if tool), None)
        start = self.first
        events = self.events
        if reasoning:
            if reasoning > output:
                self.last_skip_reason = "hidden_reasoning"
                return None, 0.0
            if first_text is not None:
                output -= reasoning
                start = next(at for at, text, _, tool in self.events if text or tool)
                events = [(at, text, 0, tool) for at, text, _, tool in self.events if text or tool]
            elif first_reasoning is not None:
                start = first_reasoning
                events = [event for event in self.events if event[0] >= start]
            elif first_tool is not None:
                output -= reasoning
                start = first_tool
                events = [(at, 0, 0, tool) for at, _, _, tool in self.events if tool]
            else:
                self.last_skip_reason = "hidden_reasoning"
                return None, 0.0
        if output <= 0:
            self.last_skip_reason = "no_usage"
            return None, 0.0
        seconds = self.ended - start
        if seconds < _MIN_DECODE_SECONDS or output > _MAX_DECODE_TPS * seconds:
            self.last_skip_reason = "short" if seconds < _MIN_DECODE_SECONDS else "max_tps"
            return None, 0.0
        # Magpie's 10%-90% content flow detects a buffered burst, not decode.
        # Providers often buffer structured tool-call JSON until complete and flush
        # the arguments at the end of decode, so tool-bearing windows verify that
        # chunks span the decode window rather than requiring incremental JSON flow.
        size = sum(text + think + tool for _, text, think, tool in events)
        lower = upper = None
        consumed = 0
        for at, text, think, tool in events:
            consumed += text + think + tool
            if lower is None and consumed >= size * 0.1:
                lower = at
            if upper is None and consumed >= size * 0.9:
                upper = at
        flow = (upper - lower) / 0.8 if lower is not None and upper is not None else 0.0
        has_tool = any(tool for _, _, _, tool in events)
        span = events[-1][0] - start if events else 0.0
        effective_flow = max(flow, span) if has_tool else flow
        if effective_flow <= 0 or effective_flow * 4 < seconds:
            self.last_skip_reason = "burst"
            return None, 0.0
        return output, seconds

    def ttft(self) -> float | None:
        first = self.ttft_first if self.ttft_first is not None else self.first
        if self.started is None or first is None or self.streams != 1:
            return None
        if self.created is not None:
            first = self.created
        seconds = first - self.started
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return seconds


class _ObservedStream:
    """Transparent stream proxy; closes and yields exactly as the host would."""

    def __init__(self, stream: Any, timing: StreamTiming):
        self._stream = stream
        self._iterator = iter(stream)
        self._timing = timing
        timing.streams += 1

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def __iter__(self):
        return self

    def __next__(self):
        try:
            chunk = next(self._iterator)
        except StopIteration:
            self._timing.ended = monotonic()
            raise
        try:
            self._timing.observe(chunk)
        except Exception:  # Observability must never interrupt a provider stream.
            self._timing.overflow = True
            _logger.debug("HLS: provider chunk timing unavailable", exc_info=True)
        return chunk


def _install_stream_observer() -> None:
    with _observer_lock:
        _install_stream_observer_locked()


def _install_stream_observer_locked() -> None:
    try:
        relay = import_module("agent.relay_llm")
    except ImportError:
        return  # Older hosts cannot measure provider decode reliably.
    original = getattr(relay, "stream", None)
    if not callable(original) or getattr(original, "_hls_speed_observer", False):
        return

    @wraps(original)
    def stream(request, stream_factory, **kwargs):
        timing = _stream_timing.get()
        role = _call_role((), kwargs)
        if (
            timing is None
            or str(kwargs.get("session_id") or "") != timing.session_id
            or _is_auxiliary_role(role)
        ):
            return original(request, stream_factory, **kwargs)

        def observed_factory(next_request):
            if timing.first is None:
                timing.started = monotonic()
            raw = stream_factory(next_request)
            # Some providers ignore stream=True and return a completed object.
            predicate = kwargs.get("completed_response_predicate")
            if predicate is not None and predicate(raw):
                return raw
            return _ObservedStream(raw, timing)

        return original(request, observed_factory, **kwargs)

    stream._hls_speed_observer = True
    relay.stream = stream


@dataclass
class RequestTotals:
    """Shared by context copies; an in-flight call pins its original owner."""

    requests: int = 0
    measured: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    ttft_requests: int = 0
    ttft_seconds: float = 0.0
    skipped: dict[str, int] = field(default_factory=dict)
    _lock: Any = field(default_factory=Lock, repr=False)

    def start(self) -> None:
        with self._lock:
            self.requests += 1

    def record(
        self,
        output: int | None,
        seconds: float,
        ttft_seconds: float | None = None,
        skip_reason: str | None = None,
    ) -> None:
        with self._lock:
            if ttft_seconds is not None and math.isfinite(ttft_seconds) and ttft_seconds > 0:
                self.ttft_requests += 1
                self.ttft_seconds += ttft_seconds
            if output is None or not math.isfinite(seconds) or seconds <= 0:
                if skip_reason:
                    self.skipped[skip_reason] = self.skipped.get(skip_reason, 0) + 1
                return
            self.measured += 1
            self.output_tokens += output
            self.seconds += seconds

    def skip_summary(self) -> str:
        with self._lock:
            return ",".join(f"{k}:{v}" for k, v in sorted(self.skipped.items()) if v)

    def footer(self) -> dict[str, int | float]:
        with self._lock:
            result: dict[str, int | float] = {
                "speed_requests": self.measured,
                "speed_total_requests": self.requests,
            }
            if self.measured:
                result.update(
                    speed_output_tokens=self.output_tokens,
                    speed_request_seconds=self.seconds,
                )
            if self.ttft_requests:
                result.update(
                    speed_ttft_seconds=self.ttft_seconds,
                    speed_ttft_requests=self.ttft_requests,
                )
            return result


def _totals_for_context(ctx: dict) -> RequestTotals:
    return ctx.setdefault("_speed_totals", RequestTotals())


def _speed_footer(ctx: dict) -> dict[str, int | float]:
    turn = ctx.get("_speed_totals")
    if not isinstance(turn, RequestTotals):
        return {}

    result = turn.footer()
    measured = int(result.get("speed_requests", 0) or 0)
    requests = int(result.get("speed_total_requests", 0) or 0)
    ttft_reqs = int(result.get("speed_ttft_requests", 0) or 0)
    ttft_avg = float(result.get("speed_ttft_seconds", 0.0) or 0.0) / ttft_reqs if ttft_reqs else 0.0
    seconds = result.get("speed_request_seconds", 0.0)
    rate = result.get("speed_output_tokens", 0) / seconds if seconds else 0.0
    if measured != requests:
        skip = turn.skip_summary()
        _logger.info(
            "HLS: speed partial scope=turn measured=%s/%s output=%s decode_seconds=%.3f ttft_avg=%.3f tps=%.2f%s",
            measured, requests, result.get("speed_output_tokens", 0),
            seconds, ttft_avg, rate,
            f" skip={skip}" if skip else "",
        )
    else:
        _logger.info(
            "HLS: speed measured scope=turn requests=%s output=%s decode_seconds=%.3f ttft_avg=%.3f tps=%.2f",
            measured, result.get("speed_output_tokens", 0),
            seconds, ttft_avg, rate,
        )
    return result


def _wrap_api_usage(agent: Any, original: Callable) -> Callable:
    @wraps(original)
    def wrapper(*args, **kwargs):
        from . import _msg_ctx

        if getattr(agent, "_persist_disabled", False):
            return original(*args, **kwargs)
        role = _call_role(args, kwargs)
        if _is_auxiliary_role(role):
            _logger.debug("HLS: speed skip auxiliary role=%s", role)
            return original(*args, **kwargs)
        ctx = _msg_ctx.get()
        totals = (
            _totals_for_context(ctx) if ctx is not None
            else getattr(agent, "_hls_speed_totals", None)
        )
        if not isinstance(totals, RequestTotals):
            return original(*args, **kwargs)
        active = _active_calls.get()
        if id(agent) in active:
            return original(*args, **kwargs)
        token = _active_calls.set((*active, id(agent)))
        timing = StreamTiming(
            str(getattr(agent, "session_id", None) or ""),
            octopus=str(getattr(agent, "model", "")).lower().startswith("octopus/"),
        )
        timing_token = _stream_timing.set(timing)
        totals.start()
        try:
            response = original(*args, **kwargs)
            output, seconds = None, 0.0
            try:
                output, seconds = timing.decode(_snapshot_usage(_field(response, "usage")))
            except Exception:
                _logger.debug("HLS: response usage unavailable for speed", exc_info=True)
            ttft = timing.ttft()
            totals.record(output, seconds, ttft, skip_reason=timing.last_skip_reason)
            _logger.debug(
                "HLS: speed request measured=%s output=%s decode_seconds=%.3f ttft_seconds=%s skip=%s streams=%d events=%d",
                output is not None, output, seconds, f"{ttft:.3f}" if ttft is not None else None,
                timing.last_skip_reason, timing.streams, len(timing.events),
            )
            return response
        except BaseException:
            totals.record(None, 0.0, skip_reason="error")
            raise
        finally:
            _stream_timing.reset(timing_token)
            _active_calls.reset(token)

    wrapper._hls_usage_wrapper = True
    return wrapper


def _maybe_wrap_api_usage(agent: Any, totals: RequestTotals) -> None:
    _install_stream_observer()
    methods = [(name, getattr(agent, name, None)) for name in _API_METHODS]
    methods = [(name, original) for name, original in methods if callable(original)]
    if not methods:
        return
    # Repeated setup in the same turn must not discard earlier tool rounds.
    agent._hls_speed_totals = totals
    for name, original in methods:
        if not getattr(original, "_hls_usage_wrapper", False):
            setattr(agent, name, _wrap_api_usage(agent, original))
