"""GatewayRunner method wrappers and cron delivery interception."""

from __future__ import annotations

import functools
import time
import uuid
from typing import Any, Callable

from .. import __version__
from ..config import hermes_home
from . import (
    _cron_delivery_ctx,
    _msg_ctx,
    _non_feishu_turn,
    _started_msg_ids,
    _started_msg_ids_lock,
    _thread_local_ctx,
    _logger,
    _session_contexts,
    _session_contexts_lock,
)
from .usage import _speed_footer, _totals_for_context

# ── GatewayRunner method wrappers ──────────────────────────────────

def _turn_reasoning(result: dict) -> list[tuple[int, str]]:
    """Current turn only: (preceding tool calls, display text). Never replay history."""
    if (result.get("failed") or result.get("partial") or result.get("interrupted")
            or result.get("response_reused") or result.get("completed") is False):
        return []
    messages = result.get("messages")
    start = result.get("current_turn_user_idx")
    if "current_turn_user_idx" not in result and not (result.get("_compressed") or result.get("compacted_in_place")):
        start = result.get("history_offset")
    sections = []
    if (isinstance(messages, list) and type(start) is int and 0 <= start < len(messages)
            and isinstance(messages[start], dict) and messages[start].get("role") == "user"):
        tools = 0
        for message in messages[start + 1:]:
            if not isinstance(message, dict) or message.get("role") == "user":
                sections.clear()  # ambiguous or stale boundary
                break
            if message.get("role") != "assistant":
                continue
            for field in ("reasoning", "reasoning_content"):
                value = message.get(field)
                if isinstance(value, str) and value.strip():
                    sections.append((tools, value.strip()))
                    break
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                tools += len(calls)
    if sections:
        return sections
    last = result.get("last_reasoning")
    return [(-1, last.strip())] if isinstance(last, str) and last.strip() else []


def _fire_complete_hook(
    ctx: dict,
    result: dict | None,
    *,
    message_id: str | None = None,
    warn_prefix: str | None = "",
    aborted: bool | None = None,
    include_interrupt_message: bool = True,
    strict_result: bool = False,
) -> bool:
    """Fire on_message_completed with the standard token/cost footer.

    Shared by the child-agent, normal-agent and background-task completion
    paths. ``warn_prefix`` (None disables the finish_reason/error warnings
    entirely), ``aborted`` and ``include_interrupt_message`` keep each path's
    historical semantics; ``strict_result`` makes a None result fail like the
    old inline ``result.get`` calls did (background tasks pass None legally).
    Returns the hook's card_sent verdict; errors propagate to the caller's
    try/except.
    """
    from .hooks import on_message_completed

    if strict_result and result is None:
        raise AttributeError("'NoneType' object has no attribute 'get'")
    r = result or {}
    mid = ctx["message_id"] if message_id is None else message_id
    elapsed = time.monotonic() - ctx.get("_msg_start_time", time.monotonic())

    is_interrupted = r.get("interrupted", False) or r.get("partial", False)
    error_msg = r.get("error", "") or (r.get("interrupt_message", "") if include_interrupt_message else "")
    if warn_prefix is not None:
        finish_reason = r.get("finish_reason", "")
        if finish_reason and finish_reason != "stop":
            _logger.warning(
                "hermes-lark-streaming v%s: %snon-stop finish_reason=%s model=%s msg=%s",
                __version__, warn_prefix, finish_reason,
                r.get("model", "?"), (mid or "?")[:12],
            )
        if error_msg:
            _logger.warning(
                "hermes-lark-streaming v%s: %sagent error: %s model=%s msg=%s",
                __version__, warn_prefix, error_msg[:200],
                r.get("model", "?"), (mid or "?")[:12],
            )

    # Cache/cost tokens from the agent reference (set by _maybe_wrap_callbacks)
    agent_ref = ctx.get("_agent_ref")
    cache_read = getattr(agent_ref, "session_cache_read_tokens", 0) if agent_ref else 0
    cache_write = getattr(agent_ref, "session_cache_write_tokens", 0) if agent_ref else 0
    reasoning_tokens = getattr(agent_ref, "session_reasoning_tokens", 0) if agent_ref else 0
    estimated_cost_usd = getattr(agent_ref, "session_estimated_cost_usd", 0) if agent_ref else 0
    cost_status = getattr(agent_ref, "session_cost_status", "unknown") if agent_ref else "unknown"

    return bool(on_message_completed(
        message_id=mid,
        answer=r.get("final_response", ""),
        turn_reasoning=_turn_reasoning(r) if not ctx.get("standalone") and not aborted else [],
        duration=elapsed,
        model=r.get("model", ""),
        tokens={
            "input_tokens": r.get("input_tokens", 0),
            "output_tokens": r.get("output_tokens", 0),
            **_speed_footer(ctx),
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
        },
        context={
            "used_tokens": r.get("last_prompt_tokens", 0),
            "max_tokens": r.get("context_length", 0),
        },
        api_calls=r.get("api_calls", 0),
        history_offset=r.get("history_offset", 0),
        compression_exhausted=r.get("compression_exhausted", False),
        aborted=is_interrupted if aborted is None else aborted,
        error_message=error_msg,
        reasoning_tokens=reasoning_tokens,
        estimated_cost_usd=estimated_cost_usd,
        cost_status=cost_status,
    ))

def _wrap_enrich_inbound_images(orig: Callable) -> Callable:
    """Observe newly attached native pixels; never resolve or change routing."""
    @functools.wraps(orig)
    async def wrapper(self, source, session_key, message_text, image_paths, *args, **kwargs):
        ctx = _msg_ctx.get()
        mid = (ctx or {}).get("event_message_id") or (ctx or {}).get("message_id")
        before = None
        try:
            before = self._session_state(session_key).persistent.native_image_paths
        except (AttributeError, KeyError, TypeError):
            pass
        result = await orig(self, source, session_key, message_text, image_paths, *args, **kwargs)
        if mid and image_paths:
            try:
                after = self._session_state(session_key).persistent.native_image_paths
                # The native route assigns a new list. A stale attachment from
                # an earlier turn must not brand this turn's text-only route.
                if after is not before and after and list(after) == list(image_paths):
                    from .hooks import on_native_image_input
                    on_native_image_input(message_id=mid)
            except Exception:  # noqa: BLE001 — status must not change image delivery
                _logger.debug("HLS: native image status unavailable", exc_info=True)
        return result

    return wrapper


def _wrap_enrich_message_with_vision(orig: Callable) -> Callable:
    """Observe the gateway's auxiliary vision wait without changing image routing."""
    if getattr(orig, "_hls_image_analysis_wrapped", False) is True:
        return orig

    @functools.wraps(orig)
    async def wrapper(self, user_text, image_paths, *args, **kwargs):
        # This coroutine owns the START context, before _run_agent. Do not use
        # thread-local fallback: it may belong to another bot or an earlier turn.
        ctx = _msg_ctx.get()
        mid = (ctx or {}).get("event_message_id") or (ctx or {}).get("message_id")
        if not mid or not image_paths:
            return await orig(self, user_text, image_paths, *args, **kwargs)
        request_id = object()

        def notify(active: bool) -> None:
            try:
                from .hooks import on_image_analysis_updated
                on_image_analysis_updated(
                    message_id=mid, request_id=request_id, active=active,
                )
            except Exception:  # noqa: BLE001 — display failures must not abort vision
                _logger.debug("HLS: image analysis status failed", exc_info=True)

        notify(True)
        try:
            return await orig(self, user_text, image_paths, *args, **kwargs)
        finally:
            notify(False)

    wrapper._hls_image_analysis_wrapped = True
    return wrapper


def _wrap_handle_message(orig: Callable) -> Callable:
    """Inject NORMALIZE hook at the top of GatewayRunner._handle_message."""

    @functools.wraps(orig)
    async def wrapper(self, event, *args, **kwargs):
        # NORMALIZE hook — fires before any message processing
        try:
            from .hooks import on_feishu_normalize

            on_feishu_normalize(
                message_id=event.message_id,
                source=event.source,
                event=event,
                reply_anchor_id=self._reply_anchor_for_event(event),
            )
        except Exception:
            _logger.warning("HLS: suppressed exception", exc_info=True)

        try:
            _text = (getattr(event, "text", "") or "").strip()
            if _text.lower().startswith("/aowen"):
                _source = getattr(event, "source", None)
                _platform = getattr(getattr(_source, "platform", None), "value", "")
                if _platform == "feishu" and hasattr(self, "_running_agents"):
                    _quick_key = None
                    try:
                        _quick_key = self._session_key_for_source(_source)
                    except Exception:
                        _logger.debug("HLS: _session_key_for_source failed", exc_info=True)
                    if _quick_key and _quick_key in self._running_agents:
                        # Agent is running — send interrupt hint card
                        from ..aowen import build_interrupt_hint_card, _send_card_async
                        _chat_id = getattr(_source, "chat_id", "") if _source else ""
                        if _chat_id:
                            _logger.info(
                                "HLS: /aowen during active agent (session=%s), "
                                "sending interrupt hint card",
                                str(_quick_key)[:12],
                            )
                            _send_card_async(_chat_id, build_interrupt_hint_card(), "interrupt_hint")
                            return ""
        except Exception:
            _logger.debug("HLS: /aowen interrupt hint check failed", exc_info=True)

        return await orig(self, event, *args, **kwargs)

    return wrapper

def _abort_open_card(message_id: str) -> None:
    """Release an unfinished turn without exposing the exception to the chat."""
    try:
        from ..controller import get_controller

        ctrl = get_controller()
        session = ctrl._get_session_for_delivery(message_id)
        if session and session.accepts_stream_updates:
            ctrl.on_aborted(message_id=message_id)
    except Exception:
        _logger.debug('HLS: could not close unfinished card', exc_info=True)


def _wrap_handle_message_with_agent(orig: Callable) -> Callable:
    """Own the inbound card until a completion or native fallback takes over."""

    @functools.wraps(orig)
    async def wrapper(self, event, source, *args, **kwargs):
        platform = getattr(source, 'platform', None)
        platform = getattr(platform, 'value', platform)
        if isinstance(platform, str) and platform and platform.lower() not in ('feishu', 'lark'):
            token = _msg_ctx.set(None)
            skip = _non_feishu_turn.set(True)
            try:
                return await orig(self, event, source, *args, **kwargs)
            finally:
                _non_feishu_turn.reset(skip)
                _msg_ctx.reset(token)
        mid = getattr(event, "message_id", None) or getattr(event, "reply_to_message_id", None)
        anchor_id = self._reply_anchor_for_event(event)
        standalone = getattr(event, "internal", False) or not mid
        if standalone:
            # Internal wakes carry producer identities, not platform reply
            # targets. Recovery events can also lack an id. Give both a local
            # lifecycle id so creation sends a standalone streaming card.
            chat_id_for_id = getattr(source, "chat_id", "") or "unknown"
            mid = f"hls-recovery-{chat_id_for_id}-{uuid.uuid4().hex}"
            anchor_id = None
            _logger.info(
                "HLS: inbound event has no platform reply target; using synthetic id=%s",
                mid[:48],
            )
        chat_id = source.chat_id if hasattr(source, "chat_id") else ""

        # Diagnostics only. Interrupts are signalled by the busy/recursive hooks.
        with _started_msg_ids_lock:
            _started_msg_ids.add(mid)

        # ── START hook ──
        try:
            from .hooks import on_message_started

            on_message_started(
                message_id=mid,
                chat_id=chat_id,
                anchor_id=anchor_id,
            )
        except Exception:
            _logger.warning("HLS: suppressed exception", exc_info=True)
        msg_context = {
            "message_id": mid,
            "chat_id": chat_id,
            "anchor_id": anchor_id,
            "standalone": standalone,
            "profile_home": hermes_home(),
            "event_message_id": "",  # filled by _wrap_run_agent
            "agent_running": False,
            "card_sent": False,
            "_msg_start_time": time.monotonic(),  # 自计时：替代无法获取的 _response_time 局部变量
        }
        token = _msg_ctx.set(msg_context)
        ctx = msg_context
        try:
            result = await orig(self, event, source, *args, **kwargs)
            if ctx.get('card_sent') or (isinstance(result, str) and result == ctx.get('native_reply')):
                return None
            # A receipt for a placeholder does not prove delivery of the reply.
            # If Hermes bypassed COMPLETE, explicitly hand the final text over.
            eid = ctx.get('event_message_id') or mid
            if isinstance(result, str) and result.strip() and not ctx.get('completion_failed'):
                try:
                    from ..controller import get_controller

                    ctrl = get_controller()
                    session = ctrl._get_session_for_delivery(eid)
                    if (session and session.chat_id == chat_id and session.card_msg_id
                            and ctrl.on_completed(message_id=eid, answer=result,
                                                  duration=time.monotonic() - ctx['_msg_start_time'])):
                        ctx['card_sent'] = True
                        return None
                except Exception:
                    _logger.warning('HLS: keeping native final reply', exc_info=True)
            return result
        finally:
            if not ctx.get('card_sent'):
                _abort_open_card(mid)
            with _started_msg_ids_lock:
                _started_msg_ids.discard(mid)
            _msg_ctx.reset(token)
            _thread_local_ctx.data = None

    return wrapper

def _notify_busy_supersede(event: Any) -> None:
    """转达「用户新消息挤进了忙碌会话」，仅限飞书上的真人消息.

    Hermes 自己的注释写着 busy callbacks bypass the message handler —— 这条路径
    不会触发插件平时依赖的 START/ABORT 注入点，只能在这里补一次通知。
    """
    if event is None:
        return
    # 内部合成事件（后台委派完成、心跳、网关唤醒）走同一个 busy 入口，而且非常
    # 频繁；它们不是用户打断，绝不能拿来封用户的卡片。
    if getattr(event, "internal", False):
        return
    source = getattr(event, "source", None)
    if source is None:
        return
    platform = getattr(getattr(source, "platform", None), "value", "")
    if platform != "feishu":
        return
    mid = getattr(event, "message_id", None) or getattr(event, "reply_to_message_id", None)
    chat_id = getattr(source, "chat_id", "") or ""
    if not mid or not chat_id:
        return
    from .hooks import on_busy_superseded

    on_busy_superseded(message_id=mid, chat_id=chat_id)

def _wrap_handle_active_session_busy_message(orig: Callable) -> Callable:
    """Busy-path twin of ``_wrap_handle_message_with_agent``.

    ``_handle_active_session_busy_message`` is the single entry for "a message
    arrived while an agent was already running" (steer / redirect / interrupt +
    queue).  It hands the follow-up to the running run and never reaches the
    inbound handler the plugin hooks elsewhere, so a busy follow-up used to keep
    streaming into the card of the turn it just interrupted — the new output
    landed above the fold and the user had to scroll back to find it.

    A truthy return means the busy path consumed the event (queued / steered /
    interrupted), which is exactly the moment the current card is done and the
    rest of the output belongs on a fresh one.
    """

    @functools.wraps(orig)
    async def wrapper(self, event, session_key, *args, **kwargs):
        result = await orig(self, event, session_key, *args, **kwargs)
        try:
            if result:
                _notify_busy_supersede(event)
        except Exception:
            _logger.debug("HLS: busy supersede notify failed", exc_info=True)
        return result

    return wrapper


def _wrap_fold_into_running_turn(orig: Callable) -> Callable:
    """Observe accepted steer/redirect input, including the priority path."""

    @functools.wraps(orig)
    def wrapper(self, running_agent, session_key, event, *args, **kwargs):
        result = orig(self, running_agent, session_key, event, *args, **kwargs)
        if result is not None:
            try:
                _notify_busy_supersede(event)
            except Exception:  # noqa: BLE001 - display hooks must not break the host turn
                _logger.debug("HLS: folded busy input notify failed", exc_info=True)
        return result

    return wrapper


def _wrap_busy_interrupt(orig: Callable) -> Callable:
    """Observe actual interrupts before the host awaits its busy acknowledgement."""

    @functools.wraps(orig)
    async def wrapper(self, event, *args, **kwargs):
        result = await orig(self, event, *args, **kwargs)
        try:
            _notify_busy_supersede(event)
        except Exception:  # noqa: BLE001 - display hooks must not break the host turn
            _logger.debug("HLS: busy interrupt notify failed", exc_info=True)
        return result

    return wrapper


def _wrap_run_agent(orig: Callable) -> Callable:
    """Inject COMPLETE hook after agent runs; propagate event_message_id."""

    @functools.wraps(orig)
    async def wrapper(
        self,
        message,
        context_prompt,
        history,
        source,
        session_id,
        session_key=None,
        run_generation=None,
        _interrupt_depth=0,
        event_message_id=None,
        channel_prompt=None,
        **kwargs,
    ):
        # A real follow-up owns a new card. Eventless recursion continues the
        # same card and must retain its usage totals and completion callbacks.
        _saved_parent_ctx = None
        _original_msg_context_ref = None
        ctx = _msg_ctx.get()
        # A resumed/recovery turn may not carry Hermes' platform event id.
        # The message wrapper above still gives it an internal id so all
        # streaming callbacks share the same card session.
        effective_event_message_id = (
            event_message_id
            or (ctx or {}).get("event_message_id")
            or (ctx or {}).get("message_id")
        )
        if ctx is not None and effective_event_message_id:
            if _interrupt_depth > 0 and ctx.get("event_message_id") != effective_event_message_id:
                # BUG FIX (v0.15.4): We must keep a reference to the original
                _original_msg_context_ref = ctx.get("_original_msg_context_ref") or ctx
                _saved_parent_ctx = ctx
                ctx = {
                    "message_id": effective_event_message_id,
                    "chat_id": getattr(source, "chat_id", None) or ctx.get("chat_id", ""),
                    "anchor_id": effective_event_message_id,
                    "profile_home": hermes_home(),
                    "event_message_id": effective_event_message_id,
                    "card_sent": False,
                    "_msg_start_time": time.monotonic(),
                    "_agent_ref": None,
                    "_interrupt_depth": _interrupt_depth,
                    "_parent_message_id": ctx.get("message_id"),  # Track parent for cleanup
                    "_original_msg_context_ref": _original_msg_context_ref,  # Propagate ref to original
                }
                _msg_ctx.set(ctx)
                _thread_local_ctx.data = dict(ctx)

                # anchor_id fix: use event_message_id as the new card's
                try:
                    from .hooks import on_message_interrupted
                    on_message_interrupted(
                        message_id=_saved_parent_ctx.get("message_id", ""),
                        new_message_id=effective_event_message_id,
                        chat_id=ctx["chat_id"],
                        anchor_id=effective_event_message_id,
                    )
                except Exception:
                    _logger.debug("run_agent: interrupt hook failed", exc_info=True)

                # Fire START hook for the new (interrupted-into) message
                try:
                    from .hooks import on_message_started
                    on_message_started(
                        message_id=effective_event_message_id,
                        chat_id=ctx["chat_id"],
                        anchor_id=effective_event_message_id,
                    )
                except Exception:
                    _logger.warning("HLS: suppressed exception", exc_info=True)
            else:
                ctx["event_message_id"] = effective_event_message_id
            _totals_for_context(ctx)
            was_running = ctx.get('agent_running', False)
            ctx['agent_running'] = True
            # Copy to thread-local for thread-pool workers
            _thread_local_ctx.data = dict(ctx)

        _registered_session_id = str(session_id or "")
        registration = None
        if _registered_session_id and ctx is not None:
            registration = dict(ctx)
            with _session_contexts_lock:
                _session_contexts[_registered_session_id] = registration

        try:
            result = await orig(
                self,
                message,
                context_prompt,
                history,
                source,
                session_id,
                session_key=session_key,
                run_generation=run_generation,
                _interrupt_depth=_interrupt_depth,
                event_message_id=event_message_id,
                channel_prompt=channel_prompt,
                **kwargs,
            )
        except BaseException:
            if _saved_parent_ctx is not None:
                _abort_open_card(effective_event_message_id)
                _msg_ctx.set(_saved_parent_ctx)
                _thread_local_ctx.data = dict(_saved_parent_ctx)
            raise
        finally:
            if ctx is not None and effective_event_message_id:
                ctx['agent_running'] = was_running
            if registration is not None:
                with _session_contexts_lock:
                    if _session_contexts.get(_registered_session_id) is registration:
                        _session_contexts.pop(_registered_session_id, None)

        if _saved_parent_ctx is not None:
            # Step 1: Fire B's COMPLETE only if it was the last follow-up.
            if not ctx.get('child_completed'):
                try:
                    card_sent_child = _fire_complete_hook(
                        ctx, result, warn_prefix="child ", strict_result=True,
                    )
                    if card_sent_child:
                        result["already_sent"] = True
                        ctx["card_sent"] = True
                        _logger.info(
                            "run_agent: child COMPLETE hook fired for msg=%s card_sent=True",
                            (ctx["message_id"] or "?")[:12],
                        )
                except Exception:
                    _logger.debug("run_agent: child COMPLETE hook failed", exc_info=True)

            try:
                # Step 2: Fire A's (parent) ABORTED COMPLETE
                from .hooks import on_message_completed
                on_message_completed(
                    message_id=_saved_parent_ctx["message_id"],
                    answer="",
                    duration=time.monotonic() - _saved_parent_ctx.get("_msg_start_time", time.monotonic()),
                    aborted=True,
                    error_message="Interrupted by new message",
                )
            except Exception:
                _logger.debug("run_agent: parent ABORTED completion failed", exc_info=True)
            _saved_parent_ctx['child_completed'] = True
            _saved_parent_ctx['card_sent'] = bool(ctx.get('card_sent'))
            _saved_parent_ctx['completion_failed'] = not _saved_parent_ctx['card_sent']
            if _saved_parent_ctx['card_sent']:
                _original_msg_context_ref["card_sent"] = True
                if isinstance(result, dict):
                    result["already_sent"] = True
            else:
                _abort_open_card(effective_event_message_id)
            _msg_ctx.set(_saved_parent_ctx)
            _thread_local_ctx.data = dict(_saved_parent_ctx)
        elif ctx is not None and not ctx.get('child_completed'):
            try:
                card_sent = _fire_complete_hook(ctx, result, strict_result=True)
                if card_sent:
                    result["already_sent"] = True
                    ctx["card_sent"] = True
            except Exception:
                _logger.warning("HLS: suppressed exception", exc_info=True)
            ctx['completion_failed'] = not ctx.get('card_sent')
        return result

    return wrapper

def _wrap_run_conversation(orig: Callable) -> Callable:
    """Wrap all 6 streaming callbacks right before run_conversation executes."""
    # Lazy import to avoid circular dependency at module load time
    from .callbacks import _maybe_wrap_callbacks  # noqa: F811

    # v1.3.4 fix (P1): inspect.signature 可能对 C 扩展函数/wrapped callable
    import inspect
    try:
        _has_persist_ts = "persist_user_timestamp" in inspect.signature(orig).parameters
    except (ValueError, TypeError):
        _has_persist_ts = False

    @functools.wraps(orig)
    def wrapper(
        self,
        user_message,
        system_message=None,
        conversation_history=None,
        task_id=None,
        stream_callback=None,
        persist_user_message=None,
        persist_user_timestamp=None,
        **kwargs,
    ):
        # v1.3.0: inject_time removed — Hermes v0.17.0+ has built-in
        # gateway.message_timestamps.enabled for this purpose.

        _maybe_wrap_callbacks(self)
        # 用关键字参数传递，兼容有/无 persist_user_timestamp 的 Hermes 版本
        call_kwargs = {
            "system_message": system_message,
            "conversation_history": conversation_history,
            "task_id": task_id,
            "stream_callback": stream_callback,
            "persist_user_message": persist_user_message,
        }
        if _has_persist_ts:
            call_kwargs["persist_user_timestamp"] = persist_user_timestamp
        call_kwargs.update(kwargs)
        if _non_feishu_turn.get() or _msg_ctx.get() is not None or getattr(self, "_persist_disabled", False):
            return orig(self, user_message, **call_kwargs)
        session_id = str(getattr(self, "session_id", None) or "")
        with _session_contexts_lock:
            registered = _session_contexts.get(session_id)
        if not registered or registered.get("profile_home") != hermes_home():
            return orig(self, user_message, **call_kwargs)
        token = _msg_ctx.set(registered)
        try:
            return orig(self, user_message, **call_kwargs)
        finally:
            _msg_ctx.reset(token)

    return wrapper

# ── Background task wrapper ───────────────────────────────────────

def _wrap_run_background_task(orig: Callable) -> Callable:
    """Inject START/COMPLETE hooks for ``/background`` tasks so they get streaming cards."""

    @functools.wraps(orig)
    async def wrapper(self, prompt, source, task_id, *args, **kwargs):
        # Only intercept Feishu platform
        platform = getattr(source, 'platform', None)
        platform_name = str(getattr(platform, 'value', platform)).lower()
        if platform_name not in ("feishu", "lark"):
            token = _msg_ctx.set(None)
            skip = _non_feishu_turn.set(True)
            try:
                return await orig(self, prompt, source, task_id, *args, **kwargs)
            finally:
                _non_feishu_turn.reset(skip)
                _msg_ctx.reset(token)

        chat_id = getattr(source, "chat_id", "")

        # Set up message context so _maybe_wrap_callbacks works
        previous_local = getattr(_thread_local_ctx, "data", None)
        context_token = _msg_ctx.set({
            "message_id": task_id,
            "chat_id": chat_id,
            "anchor_id": None,  # No reply anchor for background tasks
            "standalone": True,
            "background_task": True,
            "profile_home": hermes_home(),
            "event_message_id": task_id,  # Use task_id so callbacks find a valid eid
            "card_sent": False,
            "_msg_start_time": time.monotonic(),
            "_agent_ref": None,  # Will be filled by _maybe_wrap_callbacks
        })
        _totals_for_context(_msg_ctx.get())
        _thread_local_ctx.data = dict(_msg_ctx.get())

        # ── Fire START hook ──
        try:
            from .hooks import on_message_started
            on_message_started(
                message_id=task_id, chat_id=chat_id, anchor_id=None, standalone=True,
            )
        except Exception:
            _logger.debug("background task START hook failed", exc_info=True)

        # The class-level send wrapper uses this task's context and existing
        # card to suppress duplicate output. Never replace the shared adapter.
        # v1.3.4 fix (P1): orig() + COMPLETE hook 都在 try 块内，finally
        try:
            result = await orig(self, prompt, source, task_id, *args, **kwargs)

            # ── Fire COMPLETE hook ──
            ctx = _msg_ctx.get()
            if ctx is not None:
                if ctx.get('native_reply'):
                    _abort_open_card(task_id)
                    return result
                try:
                    # A fast task may try native delivery before the placeholder
                    # lands. Preserve its answer if the adapter rejected it.
                    completion = result or {'final_response': ctx.get('background_unsent', '')}
                    card_sent = ctx.get('background_delivered') or _fire_complete_hook(
                        ctx, completion,
                        message_id=task_id,
                        warn_prefix=None,
                        aborted=False,
                        include_interrupt_message=False,
                    )

                    if card_sent:
                        ctx["card_sent"] = True
                        if isinstance(result, dict):
                            result["_hls_card_sent"] = True
                    else:
                        _abort_open_card(task_id)
                except Exception:
                    _logger.debug("background task COMPLETE hook failed", exc_info=True)
                    _abort_open_card(task_id)

            return result
        except BaseException:
            _abort_open_card(task_id)
            raise
        finally:
            _msg_ctx.reset(context_token)
            _thread_local_ctx.data = previous_local

    return wrapper

# ── Cron delivery wrapper ──────────────────────────────────────────

def _wrap_cron_deliver(orig: Callable) -> Callable:
    """Intercept cron ``_deliver_result`` and redirect Feishu deliveries to CardKit cards.

    The wrapper only marks the delivery through ``_cron_delivery_ctx``; the
    class-level ``FeishuAdapter.send`` patch reads it and sends the card.  The
    shared adapter instance is never touched, so sends from concurrent sessions
    keep their normal path while a cron delivery is in flight.
    """

    @functools.wraps(orig)
    def wrapper(job, content, adapters=None, loop=None, **kwargs):
        if not adapters:
            return orig(job, content, adapters=adapters, loop=loop, **kwargs)

        job_id = str(job.get("id", "?")) if isinstance(job, dict) else "?"
        token = _cron_delivery_ctx.set({"job_id": job_id})
        try:
            return orig(job, content, adapters=adapters, loop=loop, **kwargs)
        finally:
            _cron_delivery_ctx.reset(token)

    return wrapper
