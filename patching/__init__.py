"""Runtime monkey patching — replaces AST source injection at import time."""

from __future__ import annotations

import contextvars
import inspect
import logging
import threading
import time
from typing import Any, Callable
from weakref import WeakSet

from .. import __version__
from ..runtime_globals import shared_dict, shared_object

try:
    from .hermes_adapter import HermesCompat, _try_import
except ImportError:  # pragma: no cover — fallback for pytest-only path
    from hermes_lark_streaming.patching.hermes_adapter import (  # type: ignore[no-redef]
        HermesCompat,
        _try_import,
    )

__all__ = [
    # Shared state
    '_thread_local_ctx',
    '_logger',
    '_msg_ctx',
    '_cron_delivery_ctx',
    '_gateway_status_ctx',
    '_started_msg_ids',
    '_started_msg_ids_lock',
    '_gateway_cards',
    '_gateway_cards_lock',
    '_session_contexts',
    '_session_contexts_lock',
    '_gw_runner_patched',
    '_patch_status',
    # v1.4.0: FeishuAdapter patched-class registry (deferred loading fix)
    '_patched_feishu_classes',
    # Functions
    '_get_config',
    '_apply_gateway_runner_patches',
    'apply_patches',
        '_apply_direct_agent_patch',
    # v1.6.2: generalized deferred retry (all targets, not just GatewayRunner)
    '_run_pending_patches',
    '_start_deferred_patch_thread',
    # FeishuAdapter patch helpers
    '_apply_feishu_adapter_patches',
    # v1.6.0: hook platform_registry.create_adapter — main-chain fix for deferred loading
    '_wrap_platform_registry_create_adapter',
    '_apply_create_adapter_hook',
    # From gateway
    '_wrap_handle_message',
    '_wrap_handle_message_with_agent',
    # v1.6.37: busy 路径（agent 忙时新消息）— 绕过 inbound 入口的那条
    '_wrap_handle_active_session_busy_message',
    '_wrap_run_agent',
    '_wrap_run_background_task',
    '_wrap_cron_deliver',
    '_wrap_run_conversation',
    # From callbacks
    '_maybe_wrap_callbacks',
    # From adapter
    '_classify_gateway_message',
    '_wrap_feishu_adapter_send',
    '_register_gateway_card',
    '_unregister_gateway_card',
    '_wrap_feishu_adapter_edit',
    '_wrap_feishu_adapter_add_reaction',
    '_wrap_feishu_adapter_delete_reaction',
    '_wrap_feishu_adapter_send_clarify',
        '_wrap_handle_card_action_event',
    '_handle_clarify_card_action',
    '_REACTION_STATUS_MAP',
    '_clarify_choices',
    '_clarify_questions',
    '_clarify_card_msg_ids',
    '_clarify_selections',
    '_clarify_answers',
    '_clarify_card_info',
    # From hooks
    'on_feishu_normalize',
    'on_message_started',
    'on_message_completed',
    'on_tool_updated',
    'on_memory_prefetch_updated',
    'on_answer_delta',
    'on_thinking_delta',
    'on_compression_started',
    'on_compression_completed',
    'on_model_activity',
    'on_reasoning_delta',
    'on_background_review_message',
    'on_message_aborted',
    'on_message_interrupted',
    'on_busy_superseded',
    '_safe_hook',
]

# Thread-local storage for context propagation into worker threads
_thread_local_ctx = threading.local()
_thread_local_ctx.data = None

_logger = logging.getLogger("hermes_lark_streaming")

def _get_config():
    """Config bound to the CURRENT profile home.

    Under multiplex the unbound ``Config()`` singleton caches whichever home
    resolved first, so a ``gateway_cards: false`` in one profile would silently
    downgrade every other profile's cards to plain text.  Binding the home keeps
    each profile on its own file.
    """
    from ..config import Config, hermes_home
    return Config(hermes_home())

_msg_ctx: contextvars.ContextVar[dict[str, Any] | None] = shared_object(
    "patching.msg_ctx",
    lambda: contextvars.ContextVar("hermes_lark_streaming_msg_ctx", default=None),
)
_non_feishu_turn = shared_object(
    'patching.non_feishu_turn',
    lambda: contextvars.ContextVar('hermes_lark_streaming_non_feishu_turn', default=False),
)

# ── Cross-copy shared state (multiplex) ────────────────────────────────
#
# The objects below are read by wrappers that may have been installed by a
# DIFFERENT plugin copy than the one serving the current turn (only one copy wins
# the race to wrap each shared host object).  They must therefore be process-wide,
# not per-copy — otherwise the winning copy registers a turn into its own
# context and every other copy's wrapper sees an empty one.  See
# ``runtime_globals``.
# Set by the cron ``_deliver_result`` wrapper for the duration of one delivery.
# Hermes schedules the live send onto the gateway loop with
# ``run_coroutine_threadsafe``, which copies the scheduling thread's context, so
# only that send sees it.  Replaces the old instance-level ``adapter.send`` swap,
# which hijacked every concurrent send on the shared adapter.
_cron_delivery_ctx: contextvars.ContextVar[dict[str, Any] | None] = shared_object(
    "patching.cron_delivery_ctx",
    lambda: contextvars.ContextVar("hermes_lark_streaming_cron_delivery", default=None),
)

# The official gateway status sender can be wrapped by a different profile copy
# than the adapter. Share its task-local marker without changing a shared adapter
# instance or the agent's reply context.
_gateway_status_ctx: contextvars.ContextVar[bool] = shared_object(
    "patching.gateway_status_ctx",
    lambda: contextvars.ContextVar("hermes_lark_streaming_gateway_status", default=False),
)

_started_msg_ids: set[str] = shared_object("patching.started_msg_ids", set)
_started_msg_ids_lock = shared_object("patching.started_msg_ids.lock", threading.Lock)

_gateway_cards: dict[str, dict[str, Any]] = shared_dict("patching.gateway_cards", {})
_gateway_cards_lock = shared_object("patching.gateway_cards.lock", threading.Lock)

# Explicit cross-thread context handoff keyed by Hermes session id. Hermes
# executes AIAgent.run_conversation in a worker thread; ContextVar propagation
# has changed across gateway releases, while the session id is stable on both
# sides of that boundary.
_session_contexts: dict[str, dict[str, Any]] = shared_dict("patching.session_contexts", {})
_session_contexts_lock = shared_object("patching.session_contexts.lock", threading.Lock)

_gw_runner_patched: bool = False

_patch_status: dict[str, Any] = {}

# Adapter classes can be unloaded and recreated; integer IDs can then be reused.
# Weak references track the actual classes without retaining retired plugins.
_patched_feishu_classes: WeakSet[type] = WeakSet()

# ── Cross-copy wrap markers (multiplex) ────────────────────────────────
#
# Under ``gateway.multiplex_profiles`` Hermes loads a directory plugin ONCE PER
# SERVED PROFILE (``hermes_cli/plugins_loader.py`` namespaces them
# ``hermes_plugins.<slug>`` / ``.<slug>__home_<digest>``), so this module exists
# three times in one process while the host modules it patches
# (``gateway.run``, ``feishu_platform.adapter``, ``agent.conversation_loop`` …)
# exist once.  A module-level "already patched" flag is therefore per-copy: every
# copy patched the same class again, nesting N wrappers, and one inbound event ran
# through all N (NAS: 3× ``feishu inbound ids``, 3× ``HLS: session created``,
# 3× card create → ``230002``).
#
# Fix: mark the SHARED object — an attribute on the wrapped callable or on the
# patched class — so whichever copy runs first wins and the others adopt the
# existing wrapper instead of nesting another one.  ``functools.wraps`` copies
# ``__dict__`` onto the wrapper, so the marker also survives introspection.
_WRAP_MARK_ATTR = "_hls_wrapped"
_GW_CLASS_MARK_ATTR = "__hls_gw_wrapped__"
_FEISHU_CLASS_MARK_ATTR = "__hls_feishu_wrapped__"

def _already_wrapped(fn: Any) -> bool:
    """True when ``fn`` is an HLS wrapper already installed (possibly by another copy)."""
    return bool(getattr(fn, _WRAP_MARK_ATTR, False))

def _mark_wrapped(fn: Any) -> Any:
    """Mark ``fn`` as an HLS wrapper; best-effort (builtins may refuse attributes)."""
    try:
        setattr(fn, _WRAP_MARK_ATTR, True)
    except (AttributeError, TypeError):  # pragma: no cover - non-settable callable
        pass
    return fn

def _class_marked(cls: Any, attr: str) -> bool:
    """True only when ``cls`` ITSELF carries ``attr``.

    ``getattr`` would also see an inherited attribute, so a subclass of a class
    we patched (a host variant, a test double overriding ``send``) would be
    treated as already patched and silently never wrapped — cards degrade to
    plain text while the log still reports success.  Only the class's own
    ``__dict__`` proves THIS class was wrapped.
    """
    try:
        return attr in vars(cls)
    except TypeError:  # pragma: no cover - exotic metaclass
        return bool(getattr(cls, attr, False))

def _mark_class(cls: Any, attr: str, home: str = "") -> None:
    try:
        setattr(cls, attr, home or True)
    except (AttributeError, TypeError):  # pragma: no cover - exotic metaclass
        pass

# v1.6.2: per-target completion flags for the deferred retry loop.
#
# _resolve_modules() no longer force-imports host modules (a blocking import on
# Hermes' plugin-discovery thread deadlocks the gateway — see _try_import), so
# ANY target can now start out unresolved, not just GatewayRunner.  The deferred
# thread retries whatever is still missing.  _wrap_run_conversation and
# _wrap_cron_deliver carry no double-wrap marker of their own, so these flags are
# what keeps a retry from wrapping an already-wrapped callable twice.
_conversation_loop_patched: bool = False
_cron_patched: bool = False
_feishu_patched: bool = False

_deferred_thread: threading.Thread | None = None
_deferred_thread_lock = threading.Lock()

# These imports must come AFTER shared state is defined to avoid circular

from .gateway import (  # noqa: E402
    _wrap_enrich_inbound_images,
    _wrap_enrich_message_with_vision,
    _wrap_handle_message,
    _wrap_handle_message_with_agent,
    _wrap_handle_active_session_busy_message,
    _wrap_fold_into_running_turn,
    _wrap_busy_interrupt,
    _wrap_run_agent,
    _wrap_run_background_task,
    _wrap_cron_deliver,
    _wrap_run_conversation,
)
from .callbacks import (  # noqa: E402
    _maybe_wrap_callbacks,
)
from .status import _wrap_gateway_status_send
from .adapter import (  # noqa: E402
    _classify_gateway_message,
    _wrap_feishu_adapter_send,
    _register_gateway_card,
    _unregister_gateway_card,
    _wrap_feishu_adapter_edit,
    _wrap_feishu_adapter_add_reaction,
    _wrap_feishu_adapter_delete_reaction,
    _wrap_feishu_adapter_send_clarify,
    _wrap_handle_card_action_event,
    _wrap_feishu_approval_card_ack,
    _wrap_feishu_interactive_authorization,
    _wrap_feishu_send_interactive_card,
    _wrap_feishu_build_resolved_approval_card,
    _wrap_feishu_resolve_approval,
    _wrap_native_clarify_card_action,
    _handle_clarify_card_action,
    _REACTION_STATUS_MAP,
    _clarify_choices,
    _clarify_questions,
    _clarify_card_msg_ids,
    _clarify_selections,
    _clarify_answers,
    _clarify_card_info,
)
from .hooks import (  # noqa: E402
    on_feishu_normalize,
    on_message_started,
    on_message_completed,
    on_tool_updated,
    on_memory_prefetch_updated,
    on_answer_delta,
    on_thinking_delta,
    on_compression_started,
    on_compression_completed,
    on_model_activity,
    on_reasoning_delta,
    on_background_review_message,
    on_message_aborted,
    on_message_interrupted,
    on_busy_superseded,
    _safe_hook,
)

# ── Public entry point ─────────────────────────────────────────────

def _installing_home() -> str:
    """The Hermes home of the plugin copy running this patch (diagnostics only)."""
    try:
        from ..config import hermes_home
        return str(hermes_home())
    except (ImportError, AttributeError, TypeError, OSError):  # pragma: no cover - defensive
        return ""

def _wrap_method_once(cls: Any, name: str, wrapper_factory: Callable) -> str:
    """Wrap ``cls.<name>`` only when it is not an HLS wrapper yet.

    Returns ``"patched"``, ``"adopted"`` (another copy already wrapped it) or
    ``"missing"``.
    """
    orig = getattr(cls, name, None)
    if orig is None:
        return "missing"
    if _already_wrapped(orig):
        return "adopted"
    wrapped = _mark_wrapped(wrapper_factory(orig))
    if isinstance(inspect.getattr_static(cls, name, None), staticmethod):
        wrapped = staticmethod(wrapped)
    setattr(cls, name, wrapped)
    return "patched"

def _apply_gateway_runner_patches(compat: Any | None = None) -> bool:
    """Apply the three critical GatewayRunner method patches.

    ``compat`` lets a caller that already built a :class:`HermesCompat` reuse it
    instead of paying for a second module resolution pass.

    Idempotency is anchored on ``GatewayRunner`` itself (one class object for the
    whole process) plus a marker on each wrapped method, so the extra plugin
    copies multiplex loads cannot stack a second wrapper on top (see
    ``_WRAP_MARK_ATTR``).
    """
    global _gw_runner_patched

    if compat is None:
        compat = HermesCompat()
    GatewayRunner = compat.gateway_runner_class
    if GatewayRunner is None:
        return False  # Not available yet

    if _gw_runner_patched:
        return True  # Already patched by this copy (e.g. immediate path succeeded)

    # Deliberately NOT short-circuiting on the class marker alone.  Under
    # multiplex every profile copy shares ONE GatewayRunner class object, so the
    # copy that loads first wins.  When that copy is an older build it only
    # wraps the methods it knows about and then drops the marker; a newer copy
    # loaded afterwards used to see the marker and skip wholesale, so its own
    # new wrappers (v1.6.37's busy-path entry) never installed — while the
    # summary line still claimed ``GatewayRunner=✓``.  Per-method idempotency is
    # already guaranteed by _wrap_method_once ("adopted"), so re-running the
    # per-method pass against a marked class is safe and only adds what the
    # earlier copy could not know about.

    try:
        # Patch each method individually so one missing method
        # doesn't prevent the others from being patched.
        _patched_methods = []
        _adopted_methods = []
        for _name, _factory in (
            ('_handle_message', _wrap_handle_message),
            ('_handle_message_with_agent', _wrap_handle_message_with_agent),
            ('_handle_active_session_busy_message', _wrap_handle_active_session_busy_message),
            ('_fold_into_running_turn', _wrap_fold_into_running_turn),
            ('_hm_busy_interrupt', _wrap_busy_interrupt),
            ('_interrupt_running_agent_for_busy_event', _wrap_busy_interrupt),
            ('_run_agent', _wrap_run_agent),
            ('_run_background_task', _wrap_run_background_task),
            ('_enrich_message_with_vision', _wrap_enrich_message_with_vision),
            ('_enrich_inbound_images', _wrap_enrich_inbound_images),
        ):
            _outcome = _wrap_method_once(GatewayRunner, _name, _factory)
            if _outcome == "patched":
                _patched_methods.append(_name)
            elif _outcome == "adopted":
                _adopted_methods.append(_name)
            elif _name in ('_handle_message', '_handle_message_with_agent', '_run_agent'):
                _logger.warning(
                    "hermes-lark-streaming: GatewayRunner.%s not found, skipping patch", _name,
                )
            else:
                _logger.debug(
                    "hermes-lark-streaming: GatewayRunner.%s not found, "
                    "optional hook unavailable", _name,
                )

        if not _patched_methods and not _adopted_methods:
            _logger.error(
                "hermes-lark-streaming: GatewayRunner patch FAILED — "
                "no methods found. Streaming cards will NOT work."
            )
            return False

        # Keep the FIRST installer's home on the marker: it is what the next
        # copy's diagnostics read, and later copies only add missing wrappers.
        if not _class_marked(GatewayRunner, _GW_CLASS_MARK_ATTR):
            _mark_class(GatewayRunner, _GW_CLASS_MARK_ATTR, _installing_home())
        _gw_runner_patched = True
        _logger.info(
            "hermes-lark-streaming: GatewayRunner patched methods: %s%s",
            ', '.join(_patched_methods) or '(none)',
            f" [adopted from another copy: {', '.join(_adopted_methods)}]" if _adopted_methods else "",
        )
        return True
    except (ImportError, AttributeError) as e:
        _logger.error(
            "hermes-lark-streaming: GatewayRunner patch FAILED — "
            "gateway.run found but incompatible. "
            "Streaming cards will NOT work. Error: %s", e,
        )
        return False

def _patch_conversation_loop(compat: Any) -> bool:
    """Patch ``agent.conversation_loop.run_conversation`` (module-level patch)."""
    global _conversation_loop_patched
    if _conversation_loop_patched:
        return True
    if not compat.has_conversation_loop:
        return False
    _mod = compat.conversation_loop_module
    if _already_wrapped(getattr(_mod, "run_conversation", None)):
        # Another plugin copy (other profile home) already wrapped the one
        # process-wide module function.
        _conversation_loop_patched = True
        return True
    try:
        _mod.run_conversation = _mark_wrapped(
            _wrap_run_conversation(compat.conversation_loop_func)
        )
        _conversation_loop_patched = True
        _logger.info("hermes-lark-streaming: agent.conversation_loop module patched ✓")
        return True
    except (AttributeError, TypeError) as e:
        _logger.warning(
            "hermes-lark-streaming: agent.conversation_loop found but "
            "patch failed (%s). Falling back to direct AIAgent patch.", e,
        )
        return False

def _patch_cron(compat: Any) -> bool:
    """Patch the cron scheduler's ``_deliver_result``."""
    global _cron_patched
    if _cron_patched:
        return True
    if not compat.has_cron_scheduler:
        return False
    _cron_mod = compat.cron_scheduler_module
    if _already_wrapped(getattr(_cron_mod, "_deliver_result", None)):
        _cron_patched = True
        return True
    try:
        _cron_mod._deliver_result = _mark_wrapped(
            _wrap_cron_deliver(_cron_mod._deliver_result)
        )
        _cron_patched = True
        _logger.info(
            "hermes-lark-streaming: cron scheduler patched ✓ (module=%s)",
            getattr(_cron_mod, "__name__", "?"),
        )
        return True
    except (AttributeError, TypeError) as e:
        _logger.debug("hermes-lark-streaming: cron.scheduler patch failed (%s)", e)
        return False
def _patch_feishu(compat: Any) -> bool:
    """Patch the resolved ``FeishuAdapter`` class."""
    global _feishu_patched
    if _feishu_patched:
        return True
    FeishuAdapter = compat.feishu_adapter_class
    if FeishuAdapter is None:
        _logger.debug(
            "hermes-lark-streaming: FeishuAdapter not available via HermesCompat yet"
        )
        return False
    _feishu_patched = _apply_feishu_adapter_patches(FeishuAdapter)
    return _feishu_patched


def _patch_gateway_status(compat: Any | None = None) -> bool:
    """Protect the host's status sender, including dynamically imported calls."""
    module = _try_import("gateway.run")
    original = getattr(module, "_send_or_update_status_coro", None)
    if not callable(original):
        return False
    if _already_wrapped(original):
        return True
    module._send_or_update_status_coro = _mark_wrapped(
        _wrap_gateway_status_send(original)
    )
    _logger.info("hermes-lark-streaming: gateway status sender patched ✓")
    return True


# Targets the deferred thread retries, in application order.  Each entry is
# (name, apply_fn, critical) — ``critical`` decides whether a miss at the
# deadline is logged as an error or as informational.
def _patch_targets() -> tuple[tuple[str, Any, bool], ...]:
    return (
        ("gateway_status", _patch_gateway_status, False),
        ("gateway_runner", _apply_gateway_runner_patches, True),
        ("conversation_loop", _patch_conversation_loop, False),
        ("aiagent", _apply_direct_agent_patch, False),
        ("cron_scheduler", _patch_cron, False),
        ("feishu_adapter", _patch_feishu, True),
        # v1.6.0: hook platform_registry.create_adapter — main-chain fix for
        # hermes v0.17.0+ bundled platform deferred loading.  The FeishuAdapter
        # class resolved elsewhere may be a "替身" (source-path class A) because
        # the gateway's "真身" (hermes_plugins.feishu_platform.adapter class B)
        # is not loaded yet at apply_patches() time.  v1.4.0 used 2s+10s timer
        # repatch (赌时窗，治标); v1.5.0 replaced it with on-demand repatch
        # inside _wrap_feishu_adapter_send (chicken-and-egg 死结: wrapper only
        # installed on already-patched class, so unpatched 真身 never triggers
        # it; and clarify goes through send_clarify not send, so even a working
        # on-demand check on send cannot save clarify).  v1.6.0 hooks the single
        # public adapter-creation entry — platform_registry.create_adapter — so
        # every FeishuAdapter instance hermes ever creates (initial / reconnect
        # / multiplex) has its class patched BEFORE it is handed to callers.
        ("create_adapter_hook", _apply_create_adapter_hook, True),
    )

def _run_pending_patches(compat: Any | None = None) -> dict[str, bool]:
    """Attempt every patch target once; return ``{name: applied}``.

    Idempotent — each target either carries its own guard or a module-level
    completion flag, so calling this repeatedly never double-wraps.
    """
    if compat is None:
        compat = HermesCompat()
    results: dict[str, bool] = {}
    for name, fn, _critical in _patch_targets():
        try:
            results[name] = bool(fn(compat))
        except Exception:
            _logger.debug("hermes-lark-streaming: %s patch attempt failed", name, exc_info=True)
            results[name] = False
    return results

def _start_deferred_patch_thread(pending: list[str]) -> None:
    """Retry unfinished patches until they land or the 60s deadline passes.

    Since v1.6.2, host modules are resolved from ``sys.modules`` rather than
    force-imported (a blocking import on Hermes' plugin-discovery thread
    deadlocks the gateway), so at register() time ``gateway.run`` is typically
    still mid-import and ``GatewayRunner`` does not exist yet.  Everything that
    could not be patched synchronously lands here.

    The backoff starts at 0.1s because these patches must be installed before
    the gateway finishes booting and hands the first message (or the first
    ``create_adapter`` call) to an unpatched class.
    """
    global _deferred_thread

    with _deferred_thread_lock:
        if _deferred_thread is not None and _deferred_thread.is_alive():
            return

        def _poll() -> None:
            deadline = time.monotonic() + 60.0
            delay = 0.1
            critical = {n for n, _f, c in _patch_targets() if c}
            while time.monotonic() < deadline:
                time.sleep(delay)
                delay = min(delay * 2.0, 2.0)
                results = _run_pending_patches()
                remaining = [n for n in pending if not results.get(n, False)]
                landed = [n for n in pending if n not in remaining]
                if landed:
                    _logger.info(
                        "hermes-lark-streaming: deferred patches applied ✓ — %s",
                        ", ".join(landed),
                    )
                pending[:] = remaining
                if not pending:
                    return
            missing_critical = [n for n in pending if n in critical]
            if missing_critical:
                _logger.error(
                    "hermes-lark-streaming: patches NOT applied after 60s — %s. "
                    "Streaming cards will NOT work. Please check: 1) Hermes is "
                    "running via gateway mode, 2) Hermes version >= v0.5.0, "
                    "3) Re-run: hermes setup && hermes gateway start",
                    ", ".join(missing_critical),
                )
            else:
                _logger.info(
                    "hermes-lark-streaming: optional patches unavailable in this "
                    "Hermes build — %s", ", ".join(pending),
                )

        _deferred_thread = threading.Thread(
            target=_poll, name="hls-deferred-patch", daemon=True
        )
        _deferred_thread.start()

def apply_patches() -> None:
    """Apply all runtime monkey patches to ``GatewayRunner`` and ``AIAgent``."""
    if getattr(apply_patches, "_applied", False):
        return
    apply_patches._applied = True  # type: ignore[attr-defined]

    _logger.info("hermes-lark-streaming v%s: apply_patches() starting", __version__)

    compat = HermesCompat()
    # ``layout`` is kept for the doctor CLI's ``hermes_layout`` print and
    # for parity with the legacy ``_detect_hermes_layout()`` contract.
    layout = compat.get_layout_report()

    results = _run_pending_patches(compat)
    pending = [name for name, applied in results.items() if not applied]

    if pending:
        _logger.info(
            "hermes-lark-streaming: %s not resolvable yet — starting deferred "
            "patch poll (0.1s→2s backoff, 60s timeout)", ", ".join(pending),
        )
        _start_deferred_patch_thread(pending)

    def _mark(name: str) -> str:
        return "✓" if results.get(name) else ("pending" if name in pending else "✗")

    # ── Summary ──
    # v1.1.0: Record patch status in a structured dict for doctor command
    global _patch_status
    _patch_status = {
        "version": __version__,
        "gateway_runner": _mark("gateway_runner"),
        "gateway_status": _mark("gateway_status"),
        "conversation_loop": (
            "✓" if results.get("conversation_loop") else "n/a (direct AIAgent)"
        ),
        "aiagent_direct": "applied" if results.get("aiagent") else _mark("aiagent"),
        "cron_scheduler": "✓" if results.get("cron_scheduler") else "n/a",
        "background_task": _mark("gateway_runner"),
        "feishu_adapter": _mark("feishu_adapter"),
        "create_adapter_hook": _mark("create_adapter_hook"),
        "hermes_layout": layout,
    }
    _logger.info(
        "HLS: patch summary v%s — GatewayRunner=%s conversation_loop=%s "
        "AIAgent=%s cron=%s background=%s FeishuAdapter=%s create_adapter_hook=%s "
        "gateway_status=%s layout=%s",
        __version__,
        _patch_status["gateway_runner"],
        _patch_status["conversation_loop"],
        _patch_status["aiagent_direct"],
        _patch_status["cron_scheduler"],
        _patch_status["background_task"],
        _patch_status["feishu_adapter"],
        _patch_status["create_adapter_hook"],
        _patch_status["gateway_status"],
        layout,
    )

def _apply_feishu_adapter_patches(FeishuAdapter) -> bool:
    """Apply all FeishuAdapter method patches to the given class.

    Each Hermes profile loads its OWN feishu_platform directory plugin, so every
    profile owns a distinct ``FeishuAdapter`` class object — this must run once
    per class.  The dedup key is therefore the class itself (marker attribute
    plus a weak class registry), never a module-level flag: under multiplex the
    same wrapper module exists once per profile, and a module-level flag would
    let copy B re-wrap the class copy A already patched.
    """
    if FeishuAdapter is None:
        return False

    cls_id = id(FeishuAdapter)
    if _class_marked(FeishuAdapter, _FEISHU_CLASS_MARK_ATTR) or FeishuAdapter in _patched_feishu_classes:
        _patched_feishu_classes.add(FeishuAdapter)
        return True
    _outcomes: dict[str, str] = {}
    try:
        for _name, _factory, _alt in (
            ("send", _wrap_feishu_adapter_send, None),
            ("edit_message", _wrap_feishu_adapter_edit, None),
            ("add_reaction", _wrap_feishu_adapter_add_reaction, "_add_reaction"),
            ("delete_reaction", _wrap_feishu_adapter_delete_reaction, "_remove_reaction"),
            ("send_clarify", _wrap_feishu_adapter_send_clarify, None),
            ("_is_interactive_operator_authorized", _wrap_feishu_interactive_authorization, None),
            ("_send_interactive_card", _wrap_feishu_send_interactive_card, None),
            ("_build_resolved_approval_card", _wrap_feishu_build_resolved_approval_card, None),
            ("_resolve_approval", _wrap_feishu_resolve_approval, None),
            ("_handle_approval_card_action", _wrap_feishu_approval_card_ack, None),
            ("_handle_card_action_event", _wrap_handle_card_action_event, None),
            ("_handle_clarify_card_action", _wrap_native_clarify_card_action, None),
        ):
            _outcome = _wrap_method_once(FeishuAdapter, _name, _factory)
            if _outcome == "missing" and _alt:
                # Older Hermes builds use the underscore-prefixed name.
                _outcome = _wrap_method_once(FeishuAdapter, _alt, _factory)
            _outcomes[_name] = _outcome
            if _outcome == "patched":
                _logger.info(
                    "hermes-lark-streaming: FeishuAdapter.%s patched ✓ (class_id=%s)",
                    _name, cls_id,
                )
            elif _outcome == "missing":
                _logger.debug(
                    "hermes-lark-streaming: FeishuAdapter.%s not found, interception skipped",
                    _name,
                )
    except AttributeError as e:
        _logger.info("hermes-lark-streaming: FeishuAdapter patch skipped (%s)", e)
        return False

    if _outcomes.get("send") == "missing":
        _logger.info("hermes-lark-streaming: FeishuAdapter.send not found, patch skipped")
        return False

    # Record this class as patched AFTER successful patch (only on success,
    # so a failed attempt can be retried later in the deferred stage).  The
    # marker attribute is what the OTHER plugin copies see (their own
    # ``_patched_feishu_classes`` is per-copy).
    _patched_feishu_classes.add(FeishuAdapter)
    _mark_class(FeishuAdapter, _FEISHU_CLASS_MARK_ATTR, _installing_home())
    _logger.info(
        "hermes-lark-streaming: FeishuAdapter.send/edit/reaction/clarify patched ✓ "
        "(gateway message cards enabled, class_id=%s, home=%s)",
        cls_id, _installing_home() or "?",
    )
    return True


def _wrap_platform_registry_create_adapter(orig_create_adapter: Callable) -> Callable:
    """v1.6.0: wrap platform_registry.create_adapter so every adapter instance
    hermes creates has its class patched BEFORE it reaches callers.

    This is the main-chain fix for hermes v0.17.0+ bundled platform deferred
    loading.  See _apply_create_adapter_hook docstring for the full rationale.
    """

    def _wrapped(name, config):
        adapter = orig_create_adapter(name, config)
        if adapter is None:
            return adapter
        # Only patch feishu adapters — other platforms (irc/telegram/...) are
        # none of our business.  ``name`` is platform.value ("feishu"/"lark");
        # also sniff the class module as a belt-and-suspenders match.
        _is_feishu = False
        if isinstance(name, str) and name.lower() in ("feishu", "lark"):
            _is_feishu = True
        else:
            _cls_mod = getattr(type(adapter), "__module__", "") or ""
            if "feishu" in _cls_mod.lower():
                _is_feishu = True
        if not _is_feishu:
            return adapter
        cls = type(adapter)
        cls_id = id(cls)
        if cls in _patched_feishu_classes:
            return adapter
        try:
            if _apply_feishu_adapter_patches(cls):
                _logger.info(
                    "HLS: FeishuAdapter class patched at create_adapter hook "
                    "(class_id=%s, deferred loading intercepted, name=%s)",
                    cls_id, name,
                )
            else:
                _logger.warning(
                    "HLS: create_adapter hook could not patch FeishuAdapter "
                    "(class_id=%s name=%s)",
                    cls_id, name,
                )
        except Exception as e:
            _logger.warning(
                "HLS: create_adapter hook patch failed (class_id=%s name=%s): %s",
                cls_id, name, e,
            )
        return adapter

    _wrapped._hls_create_adapter_wrapped = True  # type: ignore[attr-defined]
    return _wrapped


def _apply_create_adapter_hook(compat: Any | None = None) -> bool:
    """v1.6.0: install the platform_registry.create_adapter hook.

    Why this is the main-chain fix (not a fallback/compat shim):

    - hermes v0.17.0+ loads bundled platforms (feishu/telegram/...) via a
      *deferred loader*: the real FeishuAdapter class object is only created
      when the gateway first asks for it, which happens AFTER the plugin's
      apply_patches() runs at startup.  So apply_patches() sees only the
      source-path "替身" class A, patches it, but the gateway later builds a
      different "真身" class B object (same source, different module object →
      different class object) and uses class B instances.  Class B is never
      patched → clarify/delegate/cards fall back to hermes' plain-text
      BasePlatformAdapter defaults.

    - v1.4.0 fixed this with a 2s+10s timer that re-resolved & re-patched
      class B.  That works but bets on a time window (fragile if hermes ever
      loads slower) and is a "兜底" pattern, not a main-chain fix.

    - v1.5.0 replaced the timer with an on-demand repatch inside
      _wrap_feishu_adapter_send.  That has a chicken-and-egg deadlock: the
      on-demand check is itself a wrapper installed only on already-patched
      classes, so the unpatched 真身 never runs it; and clarify dispatches
      through send_clarify (not send), so even a working on-demand check on
      send cannot save clarify.

    - v1.6.0 hooks the single PUBLIC adapter-creation entry,
      platform_registry.create_adapter (gateway/platform_registry.py:278),
      which ALL four adapter-creation paths (initial / reconnect / multiplex
      start / multiplex reconnect) funnel through.  Every FeishuAdapter
      instance hermes ever builds has its class patched before it is returned
      to callers — no timer, no chicken-and-egg, covers send_clarify and
      every other method.  platform_registry.py had ZERO commits between
      hermes v0.17.0 and v0.19.0 (22 days, 2976 commits), so this hook point
      is extremely stable.

    Returns True if the hook was installed (or was already installed).
    """
    # v1.6.2: via _try_import — gateway.platform_registry does not import
    # gateway.run and is only imported lazily inside host functions, so this
    # still resolves synchronously at register() time in practice.  Going
    # through _try_import means it can never block on a module lock held by
    # MainThread if that ever changes.
    _pr = _try_import("gateway.platform_registry", "platform_registry")
    if _pr is None:
        # debug, not info: the deferred loop retries this up to ~35 times.
        _logger.debug(
            "hermes-lark-streaming: platform_registry not available yet, "
            "create_adapter hook deferred (will retry)"
        )
        return False

    _current = getattr(_pr, "create_adapter", None)
    if _current is None:
        _logger.debug(
            "hermes-lark-streaming: platform_registry.create_adapter missing, "
            "create_adapter hook skipped"
        )
        return False

    if getattr(_current, "_hls_create_adapter_wrapped", False):
        return True  # already wrapped

    _pr.create_adapter = _wrap_platform_registry_create_adapter(_current)
    _logger.info(
        "hermes-lark-streaming: platform_registry.create_adapter hooked ✓ "
        "(main-chain deferred-loading fix — every FeishuAdapter instance gets "
        "its class patched at creation)"
    )
    return True

def _apply_direct_agent_patch(compat: Any | None = None) -> bool:
    """Directly patch AIAgent.run_conversation as belt-and-suspenders.

    Returns True once the patch is installed, so the deferred retry loop can
    stop chasing it.
    """
    if compat is None:
        compat = HermesCompat()
    AIAgent = compat.aiagent_class
    if AIAgent is None:
        _logger.debug("hermes-lark-streaming: AIAgent.run_conversation direct patch deferred (run_agent not yet loaded)")
        return False

    try:
        _orig_method = AIAgent.run_conversation

        # Guard: skip if already patched
        if getattr(_orig_method, "_hls_direct_patched", False):
            _logger.debug("hermes-lark-streaming: AIAgent.run_conversation already directly patched, skip")
            return True

        # Same wrapper the module-level conversation_loop patch installs. This
        # path only exists for Hermes versions where that module cannot be
        # patched, and the two used to carry separate copies of the argument
        # forwarding, which could drift independently.
        _patched_run_conversation = _wrap_run_conversation(_orig_method)
        _patched_run_conversation._hls_direct_patched = True
        AIAgent.run_conversation = _patched_run_conversation
        _logger.info("hermes-lark-streaming: AIAgent.run_conversation patched directly")
        return True
    except AttributeError as e:
        _logger.debug("hermes-lark-streaming: AIAgent.run_conversation direct patch deferred (run_agent not yet loaded: %s)", e)
        return False
