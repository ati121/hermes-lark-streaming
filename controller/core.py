"""StreamCardController — 流式卡片主控制器（单例）."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Future as ConcurrentFuture
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..cardkit.history import PanelView, history_reserve
from ..config import Config, hermes_home
from ..feishu import (
    FeishuClient,
    FeishuClientConfig,
)
from ..runtime_globals import shared_dict, shared_object
from ..state.linear import UnifiedLinearState
from ..state.session import CardSession
from ..state.text import ReasoningStreamSplitter, TextState, strip_reasoning_tags
from ..state.tooluse import ToolUseTracker
from .linear_mixin import UnifiedControllerMixin, _merge_streamed_answer
from .mixin import (
    ABORTED,
    COMPLETED,
    COMPLETING,
    TERMINATED,
    ControllerMixin,
)

_logger = logging.getLogger("hermes_lark_streaming")

# v1.3.2: module-level constant (was previously re-defined on every on_interrupted call)
_INTERRUPT_MAP_MAX = 200

class StreamCardController(ControllerMixin, UnifiedControllerMixin):
    """流式卡片控制器 — 管理多条消息的卡片生命周期."""

    def __init__(self, profile_home: Path | None = None) -> None:
        # Multiplex: one controller per served profile home.  ``profile_home``
        # decides which config.yaml / .env this controller reads, so a turn for
        # profile B never borrows profile A's credentials.
        self._profile_home = (
            Path(profile_home) if profile_home is not None else hermes_home()
        ).resolve()
        self._cfg = Config(self._profile_home)
        self._unscoped_enabled: bool | None = None
        # Ties the cached verdict to the config generation so /aowen config reload
        # invalidates it (see ``enabled``).
        self._unscoped_enabled_gen: int = -1
        self._client: FeishuClient | None = None
        self._sessions: dict[str, CardSession] = {}
        self._sessions_lock = threading.RLock()
        self._interrupt_map: dict[str, str] = {}
        # v1.3.0: _interrupt_map is accessed from event-loop thread (on_interrupted
        # writes, on_completed pops) and worker threads (_cleanup iterates+deletes).
        self._interrupt_map_lock = threading.Lock()
        # v1.4.0 fix (问题3 根因1 — delegate_task 后卡片降级纯文本):
        self._continuation_map: dict[str, str] = {}
        self._continuation_map_lock = threading.Lock()
        # v1.6.39: 已处理过的 busy 触发消息（chat_id:message_id）。同一事件若被通知两次，
        # 第二次不该再封一次卡；有界，满了丢最旧的。
        self._busy_trigger_seen: dict[str, float] = {}
        self._busy_trigger_lock = threading.Lock()
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        # v1.3.2 fix: hold strong references to fire-and-forget tasks to prevent
        # GC from collecting them mid-execution (asyncio only holds weak refs).
        self._pending_tasks: set[asyncio.Task] = set()

    def _sess_get(self, message_id: str) -> CardSession | None:
        """Thread-safe session lookup by message_id (or anchor_id)."""
        with self._sessions_lock:
            return self._sessions.get(message_id)

    def _sess_put(self, key: str, session: CardSession) -> None:
        """Thread-safe session store."""
        with self._sessions_lock:
            self._sessions[key] = session

    def _sess_put_if_absent(self, key: str, session: CardSession) -> CardSession | None:
        """Store a session once and return a concurrently published winner."""
        with self._sessions_lock:
            existing = self._sessions.get(key)
            if existing is None:
                if isinstance(session, CardSession) and key == session.message_id:
                    from ..aowen import track_card

                    # Worker callbacks can run before the create coroutine gets
                    # its first turn, including an entire short tool call.
                    if session.unified_state is None and not session.is_terminal_phase:
                        session.linear = True
                        session.unified_state = UnifiedLinearState()
                    track_card(session)
                self._sessions[key] = session
            return existing

    def _sess_pop(self, key: str) -> CardSession | None:
        """Thread-safe session removal (returns the removed session or None)."""
        with self._sessions_lock:
            return self._sessions.pop(key, None)

    def _sess_items_snapshot(self) -> list[tuple[str, CardSession]]:
        """Thread-safe snapshot of all (key, session) pairs."""
        with self._sessions_lock:
            return list(self._sessions.items())

    def _sess_values_snapshot(self) -> list[CardSession]:
        """Thread-safe snapshot of all sessions (values only)."""
        with self._sessions_lock:
            return list(self._sessions.values())

    @property
    def _session_ttl(self) -> int:
        return self._cfg.card_duration_sec

    def _sess_active_count(self) -> int:
        """Thread-safe count of non-terminal (active) sessions."""
        with self._sessions_lock:
            return len({id(s) for s in self._sessions.values() if not s.is_terminal_phase})

    def _sess_clear(self) -> None:
        """Thread-safe clear of all sessions (used by unregister)."""
        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        with self._interrupt_map_lock:
            self._interrupt_map.clear()
        with self._continuation_map_lock:
            self._continuation_map.clear()
        for session in sessions:
            self._dispose_session(session)

    @staticmethod
    def _dispose_session(session: CardSession) -> None:
        """Invalidate snapshots before cancelling work on its owning loop."""
        session.flush.mark_completed()
        # Tests pass duck-typed session stubs; full teardown needs real slots.
        if not isinstance(session, CardSession):
            return
        session._disposed = True
        if session._metric_bucket == 'active_sessions':
            from ..aowen import track_card

            track_card(session)
        session.cancel_tool_heartbeat()
        session.fallback_card = None
        session.continuation_cards.clear()
        session._streamed_answer = None
        task = session.seal_task
        session.seal_task = None
        if task is not None and not task.done():
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                _logger.debug("seal recovery loop already closed")

    @property
    def enabled(self) -> bool:
        unscoped = self._needs_fallback_scope()
        if (
            unscoped
            and self._unscoped_enabled is not None
            and self._unscoped_enabled_gen == Config._generation
        ):
            return self._unscoped_enabled
        with self._credential_scope():
            enabled = self._cfg.enabled and bool(
                self._cfg.feishu_app_id or self._cfg.env_app_id
            )
        if unscoped:
            # Cache only the positive verdict: a miss usually means the profile
            # .env had not been hydrated yet, and we want the next access to look
            # again.  Cheap because it is read on hot paths.  The verdict is tied
            # to the Config generation so ``/aowen config reload`` (which bumps
            # it) still lets ``enabled: false`` take effect without a restart.
            self._unscoped_enabled = True if enabled else None
            self._unscoped_enabled_gen = Config._generation
        return enabled

    @staticmethod
    def _needs_fallback_scope() -> bool:
        """True when we must build our own profile secret scope to read credentials.

        Multiplex + no scope installed means the caller path did not bind a
        profile scope (plugin register/pre-warm, cron tick, a hook running
        outside the turn).  ``get_secret`` fails closed there, so the controller
        installs the scope its own ``profile_home`` implies.
        """
        try:
            from agent.secret_scope import (  # type: ignore[import-not-found]
                current_secret_scope,
                is_multiplex_active,
            )
        except ImportError:
            return False
        try:
            return is_multiplex_active() and current_secret_scope() is None
        except (AttributeError, TypeError, RuntimeError):  # pragma: no cover - defensive
            return False

    @contextmanager
    def _credential_scope(self) -> Iterator[None]:
        """Bind this controller's profile home credentials for the block.

        No-op when the host has no secret-scope API, when multiplexing is off,
        or when a scope is already installed (the normal per-turn path installs
        one before we are called — never clobber it).
        """
        try:
            from agent.secret_scope import (  # type: ignore[import-not-found]
                build_profile_secret_scope,
                current_secret_scope,
                is_multiplex_active,
                reset_secret_scope,
                set_secret_scope,
            )
        except ImportError:
            yield
            return
        if not is_multiplex_active() or current_secret_scope() is not None:
            yield
            return
        token = set_secret_scope(build_profile_secret_scope(self._profile_home))
        try:
            yield
        finally:
            # The reset is the only cleanup step here, so it must never be the
            # thing that turns a successful turn into a crash: a host API change
            # to this signature would otherwise propagate out of ``enabled`` and
            # take every hook on the hot path down with it.  A failure to reset
            # is still worth a warning — the scope stays installed for this
            # context, which the next caller's own check handles.
            try:
                reset_secret_scope(token)
            except (AttributeError, TypeError, ValueError, RuntimeError):
                _logger.warning(
                    "HLS: reset_secret_scope failed after profile scope (home=%s)",
                    self._profile_home,
                    exc_info=True,
                )

    async def _ensure_init(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            with self._credential_scope():
                app_id = self._cfg.feishu_app_id or self._cfg.env_app_id
                app_secret = self._cfg.feishu_app_secret or self._cfg.env_app_secret
                if not app_id or not app_secret:
                    _logger.error(
                        "FeishuClient init failed: credentials not configured "
                        "(home=%s, app_id=%s, env_app_id=%s)",
                        self._profile_home,
                        bool(app_id),
                        bool(self._cfg.env_app_id),
                    )
                    raise RuntimeError("feishu credentials not configured")
                self._client = FeishuClient(
                    FeishuClientConfig(
                        app_id=app_id,
                        app_secret=app_secret,
                    )
                )
                self._initialized = True
            _logger.info(
                "FeishuClient initialized: app_id=%s base_url=%s home=%s",
                app_id[:8] + "..." if len(app_id) > 8 else app_id,
                self._cfg.feishu_base_url,
                self._profile_home,
            )

    def _client_ok(self) -> bool:
        return self._initialized and self._client is not None

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        """获取事件循环，缓存以便跨线程复用."""
        try:
            loop = asyncio.get_running_loop()
            self._loop = loop
            return loop
        except RuntimeError:
            pass
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        try:
            loop = asyncio.get_event_loop()
            self._loop = loop
            return loop
        except RuntimeError:
            return None

    def _get_active_session(self, message_id: str) -> CardSession | None:
        """获取非终态的活跃 session，不存在或已终态返回 None.

        v1.6.37: 若该 message_id 已被重激活到续写 session（busy 打断后开的新卡），
        这里统一回落到续写 session。Hermes 在 agent 忙时收到新消息不会给插件新的
        message_id —— 后续每个回调（answer/reasoning/tool）仍带着被打断那一轮的
        旧 id，只有在这一层转发，输出才会落在新卡上。
        """
        if self._continuation_map:
            continuation_id = self._resolve_continuation_id(message_id)
            if continuation_id:
                message_id = continuation_id
        session = self._sess_get(message_id)
        if session is None or session.is_terminal_phase:
            return None
        return session

    def _get_session_for_delivery(self, message_id: str) -> CardSession | None:
        """Find the card that owns delivery, without reviving a superseded one."""
        continuation_id = self._resolve_continuation_id(message_id)
        session = self._sess_get(continuation_id or message_id)
        if session is None or session._was_aborted:
            return None
        if session.is_terminal_phase and session.state != COMPLETED:
            return None
        return session

    # ── v1.4.0 fix (问题3 根因1): 会话续写重激活 ──────────────────

    def _resolve_continuation_id(self, message_id: str) -> str | None:
        """查询 message_id 最终续写到了哪个 session（可能连着续写多次）。

        v1.6.39: 同一个 chat 里可以被打断多次，映射会成链
        （``M1 → M2-cont-1 → M3-cont-1``）。只走一跳会把回调送回**已经封口**的那张
        卡上 —— 输出写进一张封了的卡，用户照样看不见。这里一路走到链尾，带环保护。
        """
        with self._continuation_map_lock:
            current = self._continuation_map.get(message_id)
            if current is None:
                return None
            seen = {message_id}
            while current not in seen:
                seen.add(current)
                nxt = self._continuation_map.get(current)
                if nxt is None:
                    return current
                current = nxt
            return current  # 环（理论上不会出现），停在这里

    def _continuation_session_for(self, message_id: str) -> CardSession | None:
        """Return a live continuation already claimed for ``message_id``.

        The busy-message hook can create ``<message>-cont-1`` before Hermes'
        recursive interrupt path reaches ``on_message_started``.  In that
        race the platform id itself has no session, but the continuation map
        does.  Treat a live mapped session as the existing turn so the normal
        start/interrupt hooks do not create a second waiting card.
        """
        continuation_id = self._resolve_continuation_id(message_id)
        if continuation_id is None:
            return None
        session = self._sess_get(continuation_id)
        if session is None or session.is_terminal_phase:
            return None
        return session

    def _register_continuation(self, old_message_id: str, new_message_id: str) -> None:
        """记录 old_message_id -> new_message_id 的续写映射。线程安全。"""
        with self._continuation_map_lock:
            self._continuation_map[old_message_id] = new_message_id

    def _pop_continuation_id(self, message_id: str) -> str | None:
        """取出并删除 message_id 对应的续写 id（用于 on_completed 一次性消费）。

        v1.6.39: 链式续写时返回**链尾**并清掉整条链 —— 收尾该封的是最后那张卡。
        """
        with self._continuation_map_lock:
            current = self._continuation_map.pop(message_id, None)
            if current is None:
                return None
            seen = {message_id}
            while current not in seen:
                seen.add(current)
                nxt = self._continuation_map.pop(current, None)
                if nxt is None:
                    # Busy-path aliases (the inbound platform id and the
                    # interrupted id) can converge on this same tail.  Once
                    # the tail is being completed, remove those aliases too
                    # so the mapping remains a one-shot lifecycle record.
                    tail = current
                    for key in list(self._continuation_map):
                        cursor = key
                        visited: set[str] = set()
                        while cursor not in visited:
                            visited.add(cursor)
                            nxt_alias = self._continuation_map.get(cursor)
                            if nxt_alias is None:
                                break
                            cursor = nxt_alias
                        if cursor == tail or cursor in seen:
                            self._continuation_map.pop(key, None)
                    return tail
                current = nxt
            return current  # 环

    def _reactivate_session_for_continuation(
        self, stale_session: CardSession, *, anchor_id: str | None = None,
    ) -> CardSession | None:
        """为已 _streaming_closed 的 stale session 创建一张新的流式卡片以续写。

        ``anchor_id`` 可覆盖续写卡的回复锚点：busy 打断场景要锚到**新**用户消息上，
        让新卡片挂在用户刚发的那条消息下面（默认沿用 stale session 的锚点）。
        """
        chat_id = stale_session.chat_id
        standalone = stale_session.standalone and not anchor_id
        # anchor_id 优先（调用方指定 → 用户原始消息 id → message_id）
        anchor_id = anchor_id or stale_session.anchor_id or stale_session.message_id
        if not chat_id or not anchor_id:
            _logger.warning(
                "HLS: reactivation aborted — missing chat_id/anchor_id "
                "old_msg=%s chat=%s anchor=%s",
                (stale_session.message_id or "?")[:12],
                (chat_id or "?")[:12],
                (anchor_id or "?")[:12],
            )
            return None

        loop = self._get_loop()
        if loop is None:
            _logger.warning(
                "HLS: reactivation aborted — no event loop old_msg=%s",
                (stale_session.message_id or "?")[:12],
            )
            return None

        # 标记 stale_session 已被重激活过（防止后续重复触发，限制最多 1 次）
        stale_session._continuation_reactivation_count += 1

        # 生成新的 message_id（anchor_id 后缀 -cont-<seq>，便于日志关联）
        seq = stale_session._continuation_reactivation_count
        new_message_id = f"{anchor_id}-cont-{seq}"

        # 防止与已有 session 冲突（理论上 -cont-1 后缀不会冲突，但防御性检查）
        with self._sessions_lock:
            if new_message_id in self._sessions:
                _logger.warning(
                    "HLS: reactivation aborted — new message_id already exists "
                    "old_msg=%s new_msg=%s",
                    (stale_session.message_id or "?")[:12],
                    new_message_id[:12],
                )
                return None

        new_session = CardSession(new_message_id, chat_id, loop, standalone=standalone)
        # anchor_id 设为原 anchor_id（reply 时仍回复到用户原始消息，保持线程上下文）
        new_session.anchor_id = anchor_id if anchor_id != new_message_id else None
        new_session._is_continuation = True
        if self._sess_put_if_absent(new_message_id, new_session) is not None:
            return None
        # 不抢 anchor_id key——原 session 仍可能用 anchor_id 作 alias key，
        # 新 session 只通过 new_message_id 索引（避免覆盖原 alias 引发误清理）。

        _logger.info(
            "HLS: reactivating card session for continued output after tool "
            "(delegate_task?) old_msg=%s new_msg=%s chat=%s trace=%s old_state=%s",
            (stale_session.message_id or "?")[:12],
            new_message_id[:12],
            chat_id[:12],
            new_session.card_trace_id,
            stale_session.state,
        )

        # 异步触发新卡片创建（_do_create_linear_card 内部 IDLE 守卫保证幂等）
        self._fire_and_forget(self._do_create_linear_card(new_session), loop)

        try:
            with stale_session._stream_lock:
                if not stale_session.is_terminal_phase and stale_session.state != COMPLETING:
                    stale_session.state = COMPLETING
                    self._fire_and_forget(
                        self._do_linear_complete_with_fallback(stale_session),
                        stale_session._loop,
                    )
        except Exception:
            _logger.debug(
                "HLS: stale session completion dispatch failed msg=%s",
                (stale_session.message_id or "?")[:12],
                exc_info=True,
            )

        return new_session

    def _maybe_reactivate_for_continuation(self, message_id: str) -> str | None:
        """检查并按需为 message_id 触发会话续写重激活。"""
        # 1. 已有映射 → 直接返回（幂等）
        existing = self._resolve_continuation_id(message_id)
        if existing is not None:
            return existing

        # 2. 查原 session 是否处于"流式已关闭但未终态"的可重激活状态
        stale = self._sess_get(message_id)
        if stale is None:
            return None  # 没有原 session，无法重激活
        # 已终态（COMPLETED/ABORTED/CREATION_FAILED/TERMINATED）的 session 不重激活
        # ——on_completed 已封卡，后续 token 是迟到的 race condition，应丢弃而非开新卡
        if stale.is_terminal_phase:
            return None
        # A completing card owns any final callbacks until its seal boundary.
        # Never open a continuation merely because close_streaming happened
        # while completion was already in progress.
        if stale.state == COMPLETING:
            return None
        # _streaming_closed=False 说明流式仍健康，正常路径处理
        if not stale._streaming_closed:
            return None
        # 防递归：本 session 自己是 continuation session 时不再次重激活
        if stale._is_continuation:
            return None
        # 限制最多重激活 1 次（极端情况：新 session 也遇到 300309 时不再重激活）
        if stale._continuation_reactivation_count >= 1:
            return None

        # 3. 触发重激活
        new_session = self._reactivate_session_for_continuation(stale)
        if new_session is None:
            return None
        self._register_continuation(message_id, new_session.message_id)
        return new_session.message_id

    # ── v1.6.37: busy 打断后续写新卡片 ──────────────────────────────

    def _claim_busy_trigger(self, chat_id: str, message_id: str) -> bool:
        """认领一条 busy 触发消息；同一条只认领一次（v1.6.39）。

        防的是同一个事件被通知两遍时连开两张卡。真正的"同一张卡不封两次"由
        ``_resolve_continuation_id`` 兜底 —— 封过的卡已有续写映射。
        """
        key = f"{chat_id}:{message_id}"
        with self._busy_trigger_lock:
            if key in self._busy_trigger_seen:
                return False
            self._busy_trigger_seen[key] = time.time()
            while len(self._busy_trigger_seen) > 128:
                self._busy_trigger_seen.pop(next(iter(self._busy_trigger_seen)))
        return True

    def _pick_supersede_target(self, chat_id: str) -> CardSession | None:
        """挑出该 chat 里最新、还能被打断封口的活跃 session。

        v1.6.39: **续写卡同样可以是目标。** 早先按 ``_is_continuation`` 把续写卡排除，
        本意是防同一事件重复触发套出一串卡；但用户在同一个 chat 里隔一会儿再打断一次
        是常态 —— 那一刻唯一活跃的卡正是上一轮开出来的续写卡，排除它等于第二次打断
        永远静默失效（线上现象：第一次生效，第二次毫无反应）。防重应该按触发消息
        （``_claim_busy_trigger``）和"已封过就不再封"（``_resolve_continuation_id``）来做，
        与卡片的身份无关。
        """
        target: CardSession | None = None
        newest = -1.0
        for _mid, candidate in self._sess_items_snapshot():
            if candidate.chat_id != chat_id:
                continue
            if candidate.standalone:
                continue
            if candidate.is_terminal_phase or candidate.state == COMPLETING:
                continue
            # 卡片还没落地就没得封口 —— 让它走自己的创建流程。这条也顺带挡住
            # "空卡套空卡"：上一张续写卡刚开出来还没建卡就又被打断一次。
            if not candidate.card_msg_id:
                continue
            created = float(getattr(candidate, "created_at", 0.0) or 0.0)
            if target is None or created > newest:
                target, newest = candidate, created
        return target

    def on_busy_superseded(
        self, *, message_id: str, chat_id: str, anchor_id: str | None = None,
    ) -> None:
        """用户在 agent 忙时发来新消息 — 封口当前卡片，后续输出开新卡继续.

        Hermes 的 busy 路径（``_handle_active_session_busy_message``）把新消息排队
        成下一回合、同时打断正在跑的 run，而且**不经过** ``_handle_message_with_agent``：
        插件看不到任何新的 message_id。不开新卡的话，打断后的输出会继续写在被打断
        的那张卡上，用户得往上翻才找得到 —— 实际等于看不见。

        这里复用续写机制：封掉旧卡（标记为被新消息打断），建一张新卡，并把旧
        message_id 的后续回调统一转发到新卡。回合真正结束时 on_completed 会
        消费这张映射，封的是新卡。
        """
        if not self.enabled:
            return
        try:
            if not self._cfg.busy_supersede_new_card:
                return
        except Exception:
            _logger.debug("HLS: busy supersede config read failed", exc_info=True)
            return

        if not self._claim_busy_trigger(chat_id, message_id):
            _logger.info(
                "HLS: busy supersede — duplicate trigger ignored chat=%s inbound=%s",
                (chat_id or "?")[:12], (message_id or "?")[:12],
            )
            return

        # The recursive run may already have started this inbound turn while
        # the busy handler was awaiting the interrupt acknowledgement send.
        # Its card can still be CREATING, so the target picker would miss it
        # and open an unused continuation.  The existing turn owns the card.
        existing = self._sess_get(message_id) or self._continuation_session_for(message_id)
        if existing is not None and existing.chat_id == chat_id:
            _logger.info(
                "HLS: busy supersede — turn already has a card msg=%s trace=%s",
                message_id[:12], existing.card_trace_id,
            )
            return

        target = self._pick_supersede_target(chat_id)
        if target is None:
            # INFO 而非 debug：这条"什么都没做"的路径必须能从日志看出来，
            # 否则线上表现为功能静默失效（v1.6.39 之前就是这样查了半天）。
            _logger.info(
                "HLS: busy supersede — no sealable active session chat=%s inbound=%s",
                (chat_id or "?")[:12], (message_id or "?")[:12],
            )
            return
        # 幂等：同一条被打断的会话只续写一次
        if self._resolve_continuation_id(target.message_id) is not None:
            return

        target._was_aborted = True
        if not target.error_message:
            target.error_message = "Superseded by a newer message"

        # 新卡锚到用户刚发的那条消息（stale 的锚点作为回退）
        continuation = self._reactivate_session_for_continuation(
            target, anchor_id=anchor_id or message_id or target.anchor_id,
        )
        if continuation is None:
            return
        self._register_continuation(target.message_id, continuation.message_id)
        # Hermes may still enter the regular recursive interrupt path for the
        # same inbound event.  Alias that platform id to the card we just
        # opened so its START hook reuses this session instead of creating a
        # second card that remains on the initial waiting hint.
        if message_id and message_id != target.message_id:
            self._register_continuation(message_id, continuation.message_id)
        _logger.info(
            "HLS: busy supersede — sealed old card msg=%s, continuing on new card msg=%s "
            "chat=%s triggered_by=%s",
            (target.message_id or "?")[:12],
            continuation.message_id[:12],
            (chat_id or "?")[:12],
            (message_id or "?")[:12],
        )

    def _fire_and_forget(self, coro: Coroutine[Any, Any, Any], loop: asyncio.AbstractEventLoop) -> None:
        """Schedule a coroutine for background execution without awaiting."""
        if loop.is_closed():
            coro.close()
            return

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        try:
            if running_loop is loop:
                task = loop.create_task(coro)
                # Hold strong reference until task completes.
                self._pending_tasks.add(task)
                task.add_done_callback(self._pending_tasks.discard)
            else:
                # Hermes invokes stream callbacks from its worker thread.  A
                # bare ``loop.create_task`` from that thread queues work but
                # does not wake SelectorEventLoop on Linux, so the first-token
                # card update can sit idle until the whole API call returns.
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                fut.add_done_callback(self._on_bg_task_done)
        except Exception:
            # v1.3.2 fix: close the coroutine to avoid 'never awaited' warning
            coro.close()
            _logger.debug("fire_and_forget failed", exc_info=True)

    def on_message_started(
        self,
        *,
        message_id: str | None,
        chat_id: str,
        anchor_id: str | None = None,
        standalone: bool = False,
    ) -> None:
        """消息处理开始 — 创建会话 + 发占位卡片."""
        if not self.enabled:
            return
        if not message_id:
            _logger.warning("HLS: on_message_started missing message_id chat=%s", chat_id[:12])
            return
        standalone = standalone or message_id.startswith("hls-recovery-")
        if self._continuation_session_for(message_id) is not None:
            _logger.info(
                "HLS: continuation already claimed msg=%s; reusing busy card",
                (message_id or "?")[:12],
            )
            return
        if self._sess_get(message_id) is not None:
            return

        self._prune_stale_sessions()

        # v1.3.6 fix: 用 seen set 跟踪已处理的 session 对象，防止同一 session
        seen_sessions: set[int] = set()
        for existing_msg_id, existing_session in self._sess_items_snapshot():
            if existing_session.chat_id != chat_id:
                continue
            if standalone or existing_session.standalone:
                continue
            if existing_session.is_terminal_phase:
                continue
            if existing_msg_id == message_id:
                continue
            if id(existing_session) in seen_sessions:
                continue
            seen_sessions.add(id(existing_session))
            _logger.info(
                "HLS: concurrency limit — sealing old active card "
                "msg=%s trace=%s chat=%s (new msg=%s arriving)",
                existing_msg_id[:12],
                existing_session.card_trace_id,
                chat_id[:12],
                message_id[:12],
            )
            # Fire interrupt to seal the old card
            try:
                self.on_interrupted(
                    old_message_id=existing_msg_id,
                    new_message_id=message_id,
                    chat_id=chat_id,
                    anchor_id=anchor_id,
                )
            except Exception:
                _logger.warning("HLS: concurrency seal failed", exc_info=True)

        loop = self._get_loop()
        if loop is None:
            _logger.warning("HLS: no event loop, skipping msg=%s", (message_id or "?")[:12])
            return

        # v1.3.4 fix (P0): concurrency seal 可能已通过 on_interrupted 创建了
        # v1.3.5 fix: on_interrupted 中 fire-and-forget 的 _do_create_linear_card
        existing = self._sess_get(message_id)
        if existing is not None:
            _logger.info(
                "HLS: session already created by concurrency seal, reusing msg=%s trace=%s",
                (message_id or "?")[:12], existing.card_trace_id,
            )
            if not existing._card_ready.is_set():
                self._fire_and_forget(self._do_create_linear_card(existing), loop)
            return

        session = CardSession(message_id, chat_id, loop, standalone=standalone)
        winner = self._sess_put_if_absent(message_id, session)
        if winner is not None:
            _logger.info(
                "HLS: session published concurrently, reusing msg=%s trace=%s",
                (message_id or "?")[:12], winner.card_trace_id,
            )
            if not winner._card_ready.is_set():
                self._fire_and_forget(self._do_create_linear_card(winner), loop)
            return
        if anchor_id and anchor_id != message_id:
            session.anchor_id = anchor_id
            self._sess_put_if_absent(anchor_id, session)
        _logger.info("HLS: session created msg=%s trace=%s chat=%s anchor=%s", (message_id or "?")[:12], session.card_trace_id, chat_id[:12], (anchor_id or "")[:12])

        self._fire_and_forget(self._do_create_linear_card(session), loop)

    def on_thinking(self, *, message_id: str, text: str) -> None:
        """思考内容增量."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_thinking"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return
            self._linear_on_thinking(session, text)

    def on_memory_prefetch_update(
        self, *, message_id: str, request_id: object, active: bool, outcome: str = "completed",
    ) -> None:
        """Track automatic retrieval without changing the model/tool phase."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_memory_prefetch_update"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return
            previous_status = self._loading_hint_status(session)
            recorded = False
            if active:
                session._memory_prefetch_requests.setdefault(request_id, time.monotonic())
            else:
                started = session._memory_prefetch_requests.pop(request_id, None)
                if started is not None:
                    recorded = session.tool_use.record_memory_retrieval(
                        (time.monotonic() - started) * 1000, outcome,
                    )
                    if recorded and session.unified_state is not None:
                        session.unified_state.on_tool_event(finalize_reasoning=False)
            if (
                recorded or (session._response_phase == "waiting"
                and self._loading_hint_status(session) != previous_status)
            ):
                self._schedule_linear_flush(session, force=True)

    def on_native_image_input(self, *, message_id: str) -> None:
        """The gateway attached pixels for this turn, without an auxiliary call."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_native_image_input"):
            return
        with session._stream_lock:
            if not session.accepts_stream_updates:
                return
            previous_status = self._loading_hint_status(session)
            session._has_native_image_input = True
            if self._loading_hint_status(session) != previous_status:
                self._schedule_linear_flush(session, force=True)

    def on_image_analysis_update(
        self, *, message_id: str, request_id: object, active: bool,
    ) -> None:
        """Track gateway image preprocessing separately from model/tool activity."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_image_analysis_update"):
            return
        with session._stream_lock:
            if not session.accepts_stream_updates:
                return
            previous_status = self._loading_hint_status(session)
            if active:
                session._image_analysis_requests.add(request_id)
            else:
                session._image_analysis_requests.discard(request_id)
            if (
                session._response_phase == "waiting"
                and self._loading_hint_status(session) != previous_status
            ):
                self._schedule_linear_flush(session, force=True)

    def on_compression_started(
        self, *, message_id: str, source: str = "context compression started",
    ) -> None:
        """Show that Hermes is compacting the conversation before the next call."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_compression_started"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return

            # Hermes can emit a start heartbeat more than once.  Preserve the
            # original phase and avoid scheduling a CardKit update for every beat.
            if session._response_phase == "compression":
                return

            session._compression_previous_phase = session._response_phase
            session._response_phase = "compression"
            _logger.info(
                "HLS: context compression started msg=%s source=%s previous_phase=%s",
                (message_id or "?")[:12],
                source,
                session._compression_previous_phase,
            )
            # ``force`` is important when the card is still being created: the
            # transition is retained in _pending_flush and the initial snapshot
            # opens directly on 上下文压缩中... .
            self._schedule_linear_flush(session, force=True)

    def on_compression_completed(
        self, *, message_id: str, source: str = "context compression completed",
    ) -> None:
        """Leave the temporary compression phase unless model output won the race."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_compression_completed"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return

            # A first stream/reasoning/answer callback may have moved the session
            # forward while Hermes was sending its final compression heartbeat. In
            # that case the model state is authoritative and must not be reverted.
            if session._response_phase != "compression":
                session._compression_previous_phase = None
                return

            previous_phase = session._compression_previous_phase or "waiting"
            if previous_phase not in (
                "waiting", "responding", "thinking", "tool_preparing", "answer", "tool",
            ):
                previous_phase = "waiting"
            session._compression_previous_phase = None
            session._response_phase = previous_phase
            _logger.info(
                "HLS: context compression completed msg=%s source=%s restored_phase=%s",
                (message_id or "?")[:12],
                source,
                previous_phase,
            )
            self._schedule_linear_flush(session, force=True)

    def on_model_activity(self, *, message_id: str, source: str = "stream") -> None:
        """Mark upstream activity that has no user-visible text yet.

        Distinguishes generic upstream activity (``responding``) from tool-call
        argument generation (``tool_preparing``) instead of mislabeling either
        as real chain-of-thought reasoning.
        """
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_model_activity"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return

            previous_phase = session._response_phase

            if source.startswith("tool.generating:"):
                if previous_phase not in (
                    "waiting", "responding", "thinking", "tool", "compression", "tool_preparing",
                ):
                    return
                raw_tool = source.split(":", 1)[1].strip()
                tool_name = raw_tool if raw_tool and raw_tool.lower() != "unknown" else None
                if previous_phase == "tool_preparing" and session._preparing_tool_name == tool_name:
                    return
                session._compression_previous_phase = None
                session._preparing_tool_name = tool_name
                session._response_phase = "tool_preparing"
                if previous_phase in ("waiting", "compression"):
                    _logger.info(
                        "HLS: first upstream activity msg=%s source=%s",
                        (message_id or "?")[:12],
                        source,
                    )
                self._schedule_linear_flush(session, force=True)
                return

            if previous_phase not in ("waiting", "tool", "compression"):
                return

            session._compression_previous_phase = None
            session._preparing_tool_name = None
            session._response_phase = "responding"
            if previous_phase in ("waiting", "compression"):
                _logger.info(
                    "HLS: first upstream activity msg=%s source=%s",
                    (message_id or "?")[:12],
                    source,
                )
            self._schedule_linear_flush(session, force=True)

    def on_reasoning(self, *, message_id: str, text: str, preview: bool = False) -> None:
        """Native model reasoning delta (incremental append)."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_reasoning"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return

            # Detecting model activity is independent from exposing chain-of-thought.
            # Even with show_reasoning=false, the placeholder must stop claiming that
            # Hermes is still waiting for the upstream model.
            phase_changed = session._response_phase != "thinking"
            session._compression_previous_phase = None
            session._preparing_tool_name = None
            session._response_phase = "thinking"

            if self._cfg.show_reasoning:
                # v1.1.0 (Task 1.1+1.2): linear is the only path — session.linear
                # v1.1.1: 真飞书模式下卡片创建可能降级（unified_state=None），加保护
                if session.unified_state is None:
                    _logger.warning(
                        "HLS: on_reasoning but unified_state is None, status only msg=%s",
                        (message_id or "?")[:12],
                    )
                else:
                    if preview:
                        session.unified_state.on_reasoning_preview(text)
                    else:
                        session.unified_state.on_reasoning_delta(text)
            self._schedule_linear_flush(session, force=phase_changed)

    # ── 老大 2026-09-20: 思考块快照（会话封口被回收后，按钮仍要能用）──
    # 快照按 card_msg_id 和 card_id 各存一个键（同一个 dict 对象），所以
    # 一张卡最多占两个槽位；上限按「张」算，只在这一处定义，别处不要各写各的。
    _REASONING_SNAPSHOT_CARDS = 60

    def _rsn_map(self) -> dict:
        m = getattr(self, "_reasoning_snapshots", None)
        if m is None:
            m = {}
            self._reasoning_snapshots = m
        return m

    def _trim_rsn_map(self, m: dict) -> None:
        limit = self._REASONING_SNAPSHOT_CARDS * 2
        while len(m) > limit:
            m.pop(next(iter(m)), None)

    def _remember_reasoning_snapshot(self, session, full: str, text_sizes) -> None:
        if not full:
            return
        m = self._rsn_map()
        key0 = getattr(session, "card_msg_id", None) or getattr(session, "card_id", None)
        prev = m.get(key0) if key0 else None
        snap = dict(prev) if isinstance(prev, dict) else {}
        snap.update({"seq": max(int(snap.get("seq") or 0), int(getattr(session, "sequence", 0) or 0))})
        snap.update({"card_id": getattr(session, "card_id", None), "card_msg_id": getattr(session, "card_msg_id", None),
                     "full": full, "text_sizes": text_sizes})
        for key in (getattr(session, "card_id", None), getattr(session, "card_msg_id", None)):
            if key:
                m[key] = snap
        self._trim_rsn_map(m)

    def _remember_card_snapshot(self, session, card) -> None:
        """整卡快照：会话回收后靠它重渲染（消息卡片不能走 CardKit 元素级接口）。"""
        if not isinstance(card, dict):
            return
        key = getattr(session, "card_msg_id", None)
        if not key:
            return
        m = self._rsn_map()
        snap = m.get(key)
        if not isinstance(snap, dict):
            snap = {}
        snap["card"] = card
        state = session.unified_state
        if state and state.final_panel_snapshot:
            snap["history"], snap["panel"] = state.final_panel_snapshot
        snap["card_msg_id"] = key
        snap["card_id"] = getattr(session, "card_id", None)
        if getattr(session, "text_sizes", None) is not None:
            snap["text_sizes"] = session.text_sizes
        m[key] = snap
        self._trim_rsn_map(m)

    async def _apply_reasoning_snapshot(self, snap: dict, expanded: bool) -> bool:
        if self._client is None:
            return False
        from ..cardkit.budget import (
            CARD_BUDGET_BYTES,
            CARD_ELEMENT_LIMIT,
            card_fits,
            count_elements,
            json_size,
        )
        from ..cardkit.elements import (
            _reasoning_prefix,
            build_pinned_reasoning_elements_from_text,
            strip_reasoning_region,
        )
        from ..cardkit.md import _enforce_markdown_table_budget
        full = snap.get("full") or ""
        msg_id = snap.get("card_msg_id")
        card = snap.get("card")
        # 交互式卡片是「消息卡片」（session.card_id = im:om_xxx），CardKit 元素级接口用不了
        # （会报 99992402 field validation failed）→ 整卡替换，和插件封口用的是同一个接口
        if msg_id and isinstance(card, dict):
            import copy
            new_card = copy.deepcopy(card)
            body = new_card.get("body") or {}
            els = body.get("elements")
            if not isinstance(els, list):
                return False
            new_els = build_pinned_reasoning_elements_from_text(
                full,
                text_sizes=snap.get("text_sizes"),
                expanded=bool(expanded),
                preview=False,
            )
            existing = strip_reasoning_region(els)
            extra_bytes, extra_tags = history_reserve(existing)
            byte_limit = CARD_BUDGET_BYTES - extra_bytes
            element_limit = CARD_ELEMENT_LIMIT - extra_tags
            # Keep the answer's existing Markdown and assign any remaining
            # table budget to the newly opened reasoning text.
            def assemble():
                budgeted = _enforce_markdown_table_budget([*existing, *new_els])[len(existing):]
                body["elements"] = budgeted + existing
                return card_fits(new_card, byte_limit=byte_limit, element_limit=element_limit)

            if not assemble():
                if len(new_els) < 2 or count_elements(new_card) > element_limit:
                    return False
                reasoning_el = new_els[-1]
                raw = reasoning_el["content"]
                available = json_size(raw) - (json_size(new_card) - byte_limit) - 32
                if available < 8:
                    return False
                reasoning_el["content"] = _reasoning_prefix(raw, available, by_bytes=True)
                if not assemble():
                    return False
            await self._client.update_card(msg_id, new_card)
            snap["card"] = new_card
            _logger.info(
                "HLS: reasoning toggle refreshed card msg=%s expanded=%s els=%s",
                msg_id[:12], bool(expanded), len(new_els),
            )
            return True
        # 兜底：真 CardKit 卡片实体才走元素级更新
        card_id = snap.get("card_id") or ""
        if not card_id or card_id.startswith("im:"):
            return False
        from ..cardkit.elements import build_pinned_reasoning_refresh
        els = build_pinned_reasoning_refresh(
            _reasoning_prefix(full, 5_000, by_bytes=True), expanded=bool(expanded), text_sizes=snap.get("text_sizes"),
        )
        actions = [
            {"action": "partial_update_element",
             "params": {"element_id": e["element_id"],
                        "partial_element": {k: v for k, v in e.items() if k not in ("element_id", "tag")}}}
            for e in els
        ]
        for _attempt in (1, 2, 3):
            seq = int(snap.get("seq") or 0) + 1
            snap["seq"] = seq
            try:
                await self._client.cardkit_batch_update(card_id, actions, sequence=seq)
                _logger.info("HLS: reasoning toggle applied via cardkit card=%s expanded=%s seq=%s", card_id[:12], bool(expanded), seq)
                return True
            except Exception as exc:
                if "300317" in str(exc) or "sequence" in str(exc).lower():
                    snap["seq"] = seq + 500
                    continue
                raise
        return False

    async def on_tool_page(self, *, card_msg_id: str, cursor: int, detail: int = -1) -> None:
        """Handle process navigation without sending a tool event back to Hermes."""
        if not self.enabled or not card_msg_id or self._client is None:
            return
        view = PanelView(cursor, detail)
        session = next((s for s in self._sess_values_snapshot() if s.card_msg_id == card_msg_id), None)
        if session is not None:
            if session.seal_task is not None or session.state == COMPLETING:
                return
            state = session.unified_state
            if state is not None and not session.is_terminal_phase:
                with session._stream_lock:
                    if not session.accepts_stream_updates or not state.panel_visible:
                        return
                    state.panel_view = view
                    state.panel_dirty = True
                await session.flush.flush_now(lambda: self._do_unified_flush(session))
                return

        snap = self._rsn_map().get(card_msg_id)
        if not snap or snap.get("card_msg_id") != card_msg_id or not snap.get("history"):
            await self._client.reply_text(card_msg_id, "这张卡片的执行记录已过期，无法再查看详情。")
            return
        if not snap["history"].accepts(view):
            return
        async with snap.setdefault("action_lock", asyncio.Lock()):
            await self._apply_tool_page(snap, view)

    async def _apply_tool_page(self, snap: dict, view: PanelView) -> None:
        from ..cardkit.budget import card_fits
        from ..cardkit.elements import UNIFIED_PANEL_ELEMENT_ID
        from ..cardkit.md import _enforce_markdown_table_budget
        from .linear_mixin import _panel_update_action

        panel = snap["history"].render({**snap["panel"], "expanded": True}, view)
        # Never consume the answer's table slots when switching to older reasoning.
        panel = _enforce_markdown_table_budget([panel], limit=0)[0]
        card = snap.get("card")
        if card is not None:
            body = card["body"]
            elements = list(body["elements"])
            for i, element in enumerate(elements):
                if element.get("element_id") == UNIFIED_PANEL_ELEMENT_ID:
                    elements[i] = panel
                    break
            else:
                return
            updated = {**card, "body": {**body, "elements": elements}}
            if updated == card or not card_fits(updated):
                return
            await self._client.update_card(snap["card_msg_id"], updated)
            snap["card"] = updated
        else:
            # A closed CardKit entity is not an IM card. Patch only its panel.
            action = _panel_update_action(panel)
            action["params"]["partial_element"]["expanded"] = True
            snap["seq"] += 1
            await self._client.cardkit_batch_update(snap["card_id"], [action], sequence=snap["seq"])
        snap["panel"] = panel

    async def on_reasoning_toggle(self, *, card_msg_id: str = "", expanded: bool = True) -> None:
        """卡片上「展开全部思考 / 收起思考」按钮回调（已封卡的会话也能重渲染）。

        只按 card_msg_id 精确匹配 — 多路会话并发时，点一张旧卡的按钮
        不能波及别的活跃会话（v1.4.x 前的兜底广播会误伤）。
        """
        if not self.enabled:
            return
        session = None
        if card_msg_id:
            # 工作线程会并发增删 _sessions，迭代必须拿加锁快照
            for x in self._sess_values_snapshot():
                if (x.card_msg_id or "") == card_msg_id:
                    session = x
                    break
        if session is not None and session.seal_task is not None:
            # Repair owns the final snapshot until it lands. A button PATCH
            # racing it would consume the cooldown or restore an older frame.
            return
        if session is not None and session.unified_state is not None:
            await self._toggle_reasoning_live_session(session, expanded)
            return

        snap = self._rsn_map().get(card_msg_id) if card_msg_id else None
        if snap is None:
            # 快照被挤掉了（或这张卡根本不是本进程发的）：按钮点了没反应会让
            # 人以为坏了，发一条回复说明一下。失败也无所谓，日志已经留了。
            _logger.info(
                "HLS: reasoning toggle — no live session and no snapshot for card=%s",
                (card_msg_id or "?")[:12],
            )
            if self._client is not None:
                try:
                    await self._client.reply_text(
                        card_msg_id, "这张卡片的思考过程已经不在缓存里了，只有最近的卡片能展开。",
                    )
                except Exception:
                    _logger.debug("HLS: reasoning toggle expired-notice reply failed", exc_info=True)
            return
        try:
            async with snap.setdefault("action_lock", asyncio.Lock()):
                if await self._apply_reasoning_snapshot(snap, expanded):
                    snap["expanded"] = bool(expanded)
        except Exception:
            _logger.warning("HLS: reasoning toggle snapshot update failed", exc_info=True)

    async def _toggle_reasoning_live_session(self, session, expanded: bool) -> None:
        """活跃会话上的思考块切换：interactive 卡整卡重渲染即所见即所得。"""
        state = session.unified_state
        if state is None:
            return
        state.reasoning_expanded = bool(expanded)
        _logger.info(
            "HLS: reasoning toggle msg=%s expanded=%s state=%s",
            (session.message_id or "?")[:12], bool(expanded), session.state,
        )
        if session.state == COMPLETING or session.is_terminal_phase:
            # 封口正在进行（或已完成）：这时再 PATCH 一张非 final 的流式卡，
            # 会和封口卡的 PATCH 抢先后，后落地的把带页脚的封口卡盖成
            # "Processing..."。封口卡自己会按 reasoning_expanded 渲染，这里只改标志。
            return
        if getattr(session, "interactive_mode", False) and session.card_msg_id and self._client is not None:
            # Buttons share the stream queue: they must respect its cooldown
            # and be drained before sealing, rather than PATCHing an old frame
            # after the final card has already landed.
            state.panel_dirty = True
            await session.flush.flush_now(lambda: self._do_unified_flush(session))
            return
        # CardKit 实体卡路径目前不渲染思考块按钮；保守起见仍调度一次
        # 元素级刷新，让状态变化在下一轮 flush 里生效。
        self._schedule_linear_flush(session, force=True)

    def on_tool_update(
        self,
        *,
        message_id: str,
        tool_name: str,
        status: str,
        detail: str = "",
        tool_args: dict[str, Any] | None = None,
        tool_call_id: str = '',
    ) -> None:
        """工具调用事件."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_tool_update"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                return

            is_new_tool = status in ("running", "started", "tool.started")
            if is_new_tool:
                session._compression_previous_phase = None
                session._preparing_tool_name = None
                session._response_phase = "tool"
                session.tool_use.record_start(tool_name, detail, args=tool_args, call_id=tool_call_id)
            else:
                is_error = status in ("error", "failed")
                session.tool_use.record_end(
                    tool_name,
                    error=detail if is_error else "",
                    output="" if is_error else detail,
                    is_error=is_error,
                    call_id=tool_call_id,
                    args=tool_args,
                )

            if session.unified_state is None:
                _logger.warning("HLS: on_tool_update but unified_state is None, skipping msg=%s", (message_id or "?")[:12])
                return
            session.unified_state.on_tool_event(is_new_tool=is_new_tool)
            self._sync_tool_heartbeat(session)
            self._schedule_linear_flush(session)

    def on_answer(self, *, message_id: str, text: str) -> None:
        """答案文本增量（流式）."""
        if not self.enabled:
            return

        # v1.4.0 fix (问题3 根因1 — delegate_task 后卡片降级纯文本):
        if text:
            new_id = self._maybe_reactivate_for_continuation(message_id)
            if new_id is not None:
                _logger.info(
                    "HLS: on_answer routed to continuation session "
                    "old_msg=%s new_msg=%s text_len=%d",
                    (message_id or "?")[:12],
                    new_id[:12],
                    len(text),
                )
                message_id = new_id

        session = self._get_active_session(message_id)
        if session is None or session.guard.should_skip("on_answer"):
            return

        with session._stream_lock:
            if not session.accepts_stream_updates:
                _logger.debug(
                    "HLS: late answer ignored after seal boundary msg=%s len=%d",
                    (message_id or "?")[:12], len(text or ""),
                )
                return

            # 2026-09-20 (老大要求): 流式文本里带的思考段（<think>/<thinking>/"Reasoning:"）
            # 不再丢弃，抽出来喂给推理面板顶部固定块；正文照旧只留可见答案。
            # 标签对可能劈在两个 chunk 之间 — 按会话保住开合状态，跨块正确分流。
            splitter = session._reasoning_splitter
            if splitter is None:
                splitter = session._reasoning_splitter = ReasoningStreamSplitter()
            _thinking_text, answer_text = splitter.split(text)
            if _thinking_text and self._cfg.show_reasoning and session.unified_state is not None:
                session.unified_state.on_reasoning_delta(_thinking_text)
            if text:
                # Only real reasoning deltas or an open <think> block enter
                # ``thinking``; visible answer chunks enter ``answer``, and
                # invisible non-thinking chunks (e.g. leading newline or
                # closing ``</think>``) move to ``responding`` unless already
                # streaming an answer.
                in_real_thinking = bool(_thinking_text) or splitter._in_think
                if answer_text.strip():
                    session._compression_previous_phase = None
                    session._preparing_tool_name = None
                    session._response_phase = "answer"
                else:
                    if in_real_thinking:
                        next_phase = "thinking"
                    elif session._response_phase == "answer":
                        next_phase = "answer"
                    else:
                        next_phase = "responding"
                    phase_changed = session._response_phase != next_phase
                    session._compression_previous_phase = None
                    session._preparing_tool_name = None
                    session._response_phase = next_phase

                if not answer_text.strip():
                    # Whitespace-only chunks carry Markdown paragraph/table boundaries.
                    if answer_text and session.unified_state is not None:
                        session.unified_state.on_answer_delta(answer_text)
                    self._schedule_linear_flush(session, force=phase_changed)
                    return

                if session.unified_state is None:
                    _logger.warning("HLS: on_answer but unified_state is None, skipping msg=%s", (message_id or "?")[:12])
                    return
                session.unified_state.on_answer_delta(answer_text)
                self._schedule_linear_flush(session)

    def on_aborted(self, *, message_id: str) -> None:
        """用户 /stop 导致消息被中断."""
        if not self.enabled:
            return
        session = self._get_active_session(message_id)
        if session is None:
            return

        # ── Hotfix: skip abort if session is in COMPLETING state ──
        # Same race condition as on_interrupted: if the session is already
        # would cancel the flush mid-drain, dropping the last answer chunk,
        # and cause a double-complete race.
        if session.state == COMPLETING:
            _logger.info(
                "on_aborted: skip abort for msg=%s (session in COMPLETING, "
                "let _do_linear_complete finish naturally)",
                (message_id or "?")[:12],
            )
            # Mark _was_aborted so the seal shows "stopped" state
            session._was_aborted = True
            return

        session._was_aborted = True
        session.state = ABORTED
        session.flush.mark_completed()
        _logger.info("on_aborted: msg=%s state=ABORTED", (message_id or "?")[:12])

        self._complete_session(session)

    def _abort_session_now(self, session: CardSession, message_id: str, *, note: str = "") -> None:
        """Immediate abort bookkeeping shared by the on_interrupted paths."""
        session.state = ABORTED
        session.flush.mark_completed()
        _logger.info("on_interrupted: abort old msg=%s%s", message_id[:12], note)
        self._complete_session(session)

    def on_interrupted(
        self,
        *,
        old_message_id: str,
        new_message_id: str,
        chat_id: str,
        anchor_id: str | None = None,
    ) -> None:
        """用户发送新消息导致前一条消息被中断 — abort A + create B."""
        if not self.enabled:
            return

        # Prefer a busy continuation alias over a concurrently-created direct
        # session; otherwise the old id would resolve to the continuation and
        # this lifecycle callback could abort the fresh destination card.
        new_session = self._continuation_session_for(new_message_id) or self._sess_get(new_message_id)
        old_session = self._get_active_session(old_message_id)
        if (not chat_id or old_message_id == new_message_id
                or any(s.chat_id != chat_id for s in (old_session, new_session) if s is not None)):
            return
        # When busy won the race, both ids already route to the new card.
        # That card is the destination of this interrupt, not its victim.
        if old_session is not None and old_session is not new_session:
            # ── Hotfix: skip abort if session is in COMPLETING state ──
            if old_session.state == COMPLETING:
                _logger.info(
                    "on_interrupted: skip abort for msg=%s (session in COMPLETING, "
                    "let _do_linear_complete finish naturally)",
                    old_message_id[:12],
                )
            else:
                old_session._was_aborted = True
                old_session.error_message = "Interrupted by new message"

                if old_session.flush._flush_in_progress:
                    loop = self._get_loop()
                    if loop is not None:
                        async def _wait_and_abort():
                            try:
                                await asyncio.wait_for(
                                    old_session.flush.wait_for_flush(),
                                    timeout=3.0,
                                )
                            except TimeoutError:
                                _logger.debug(
                                    "on_interrupted: flush wait timed out for msg=%s",
                                    old_message_id[:12],
                                )
                            except Exception:
                                _logger.debug(
                                    "on_interrupted: flush wait failed for msg=%s",
                                    old_message_id[:12],
                                    exc_info=True,
                                )
                            # v1.3.2 fix (B3-01): re-check COMPLETING after the
                            if old_session.state == COMPLETING:
                                _logger.info(
                                    "on_interrupted: skip abort for msg=%s (session transitioned to COMPLETING during flush wait)",
                                    old_message_id[:12],
                                )
                                return
                            self._abort_session_now(
                                old_session, old_message_id, note=" (after flush wait)",
                            )
                        self._fire_and_forget(_wait_and_abort(), loop)
                    else:
                        # No loop — immediate abort (best effort)
                        self._abort_session_now(
                            old_session, old_message_id, note=" (no loop, immediate)",
                        )
                else:
                    # No flush in progress — immediate abort
                    self._abort_session_now(old_session, old_message_id)

        if self._sess_get(new_message_id) is None:
            existing_continuation = self._continuation_session_for(new_message_id)
            if existing_continuation is not None:
                _logger.info(
                    "on_interrupted: continuation already exists msg=%s -> msg=%s",
                    (new_message_id or "?")[:12],
                    existing_continuation.message_id[:12],
                )
            else:
                loop = self._get_loop()
                if loop is not None:
                    reply_anchor_id = anchor_id if anchor_id and anchor_id != new_message_id else None
                    session = CardSession(new_message_id, chat_id, loop)
                    session.anchor_id = reply_anchor_id
                    winner = self._sess_put_if_absent(new_message_id, session)
                    if winner is not None:
                        _logger.info(
                            "on_interrupted: session published concurrently, reusing msg=%s",
                            new_message_id[:12],
                        )
                    else:
                        if reply_anchor_id:
                            self._sess_put_if_absent(reply_anchor_id, session)
                        _logger.info(
                            "on_interrupted: create new msg=%s chat=%s anchor=%s",
                            new_message_id[:12],
                            chat_id[:12],
                            (reply_anchor_id or new_message_id)[:12],
                        )
                        # v1.1.0 (Task 1.1+1.2): linear is the only creation path now.
                        self._fire_and_forget(self._do_create_linear_card(session), loop)

        if old_session is None or old_session is new_session or not self._sess_get(new_message_id):
            return
        # v1.3.0: protect _interrupt_map with its own lock (separate from
        # _sessions_lock to avoid holding both locks simultaneously → deadlock risk)
        with self._interrupt_map_lock:
            self._interrupt_map[old_message_id] = new_message_id
            for key, val in list(self._interrupt_map.items()):
                if val == old_message_id:
                    self._interrupt_map[key] = new_message_id
            # Prevent unbounded growth: keep only the most recent entries
            if len(self._interrupt_map) > _INTERRUPT_MAP_MAX:
                # Remove oldest entries (first inserted)
                excess = len(self._interrupt_map) - _INTERRUPT_MAP_MAX
                for old_key in list(self._interrupt_map.keys())[:excess]:
                    self._interrupt_map.pop(old_key, None)

    def on_completed(
        self,
        *,
        message_id: str | None,
        answer: str = "",
        turn_reasoning: list[tuple[int, str]] | None = None,
        duration: float = 0.0,
        model: str = "",
        tokens: dict | None = None,
        context: dict | None = None,
        api_calls: int = 0,
        history_offset: int = 0,
        compression_exhausted: bool = False,
        aborted: bool = False,
        error_message: str = "",
        reasoning_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        cost_status: str = "unknown",
    ) -> bool:
        """消息处理完成 — 构建终端卡片."""
        if not self.enabled:
            return False

        if not message_id:
            _logger.warning("on_completed: missing message_id, skipping")
            return False

        # v1.6.37: busy 打断后的续写映射不能被「旧回合的收尾」消费掉 ——
        # 那张新卡属于紧随其后的新回合，旧回合的 aborted 收尾不该把它封了。
        # （正常收尾仍走下面的 pop：那张新卡就是这一轮该封的卡。）
        if aborted and self._resolve_continuation_id(message_id) is not None:
            _logger.info(
                "on_completed: keep continuation for msg=%s "
                "(aborted turn; the new card belongs to the next turn)",
                (message_id or "?")[:12],
            )
            return True

        # v1.4.0 fix (问题3 根因1): 如果已为该 message_id 重激活过 continuation
        cont_id = self._pop_continuation_id(message_id)
        if cont_id is not None:
            _logger.info(
                "on_completed: redirect to continuation msg=%s -> msg=%s",
                (message_id or "?")[:12],
                cont_id[:12],
            )
            message_id = cont_id

        direct_session = self._sess_get(message_id)
        if direct_session is not None and direct_session.state in (COMPLETING, COMPLETED):
            _logger.info(
                "on_completed: idempotent, msg=%s state=%s",
                (message_id or "?")[:12],
                direct_session.state,
            )
            return True

        session = self._get_active_session(message_id)
        if session is None:
            with self._interrupt_map_lock:
                redirected_id = self._interrupt_map.pop(message_id, None)
            if redirected_id is not None:
                if aborted:
                    return bool(direct_session and direct_session._was_aborted)
                # 也检查重定向的 session 是否已在完成中
                redir_session = self._sess_get(redirected_id)
                if (direct_session is None or redir_session is None
                        or redir_session.chat_id != direct_session.chat_id):
                    return False
                if redir_session is not None and redir_session.state in (COMPLETING, COMPLETED):
                    _logger.info(
                        "on_completed: idempotent (redirected), msg=%s -> %s state=%s",
                        (message_id or "?")[:12],
                        redirected_id[:12],
                        redir_session.state,
                    )
                    return True
                session = self._get_active_session(redirected_id)
                _logger.info(
                    "on_completed: redirect msg=%s -> msg=%s",
                    (message_id or "?")[:12],
                    redirected_id[:12],
                )
            if session is None:
                return False
            message_id = redirected_id or message_id

        # Reconcile the authoritative completion answer and enter COMPLETING
        # under the same lock used by worker-thread stream callbacks. This
        # prevents a stale length snapshot from appending the same final delta
        # twice when on_answer races on_completed.
        with session._stream_lock:
            if session.state in (COMPLETING, COMPLETED):
                return True
            if not session.accepts_stream_updates:
                return False

            # 流结束时 splitter 可能还压着半个标签/半截前缀 — 先按当前
            # 开合状态吐出来，下面的全量对账才有干净的 streamed 前缀可比。
            _splitter = session._reasoning_splitter
            if _splitter is not None:
                _pend_rsn, _pend_answer = _splitter.flush()
                if (_pend_rsn or _pend_answer) and session.unified_state is not None:
                    if _pend_rsn and self._cfg.show_reasoning:
                        session.unified_state.on_reasoning_delta(_pend_rsn)
                    if _pend_answer:
                        session.unified_state.on_answer_delta(_pend_answer)

            # v1.3.0 P1-06: normal-path completion log downgraded to DEBUG (fires
            # The yield-to-gateway log above stays INFO (edge case, useful for debugging).
            if answer:
                session.text.on_deliver(answer)
                if (
                    session.linear
                    and session.unified_state is not None
                ):
                    clean_answer = strip_reasoning_tags(answer)
                    if clean_answer:
                        _existing_len = len(session.unified_state.answer_text)
                        _clean_len = len(clean_answer)
                        # ``None`` means the completion contradicts what was
                        # streamed — keep the more complete version.
                        _merged = _merge_streamed_answer(session.unified_state, clean_answer)
                        if _merged is None:
                            _logger.warning(
                                "on_completed: linear answer MISMATCH existing_len=%d clean_len=%d msg=%s "
                                "existing_head=%r clean_head=%r — replacing with on_completed answer",
                                _existing_len, _clean_len, (message_id or "?")[:12],
                                session.unified_state.answer_text[:60], clean_answer[:60],
                            )
                            session.unified_state.answer_text = clean_answer
                            session.unified_state.answer_dirty = True
                        elif _merged:
                            _logger.info(
                                "on_completed: linear answer extended, existing=%d added=%d msg=%s",
                                _existing_len, len(_merged), (message_id or "?")[:12],
                            )

            state = session.unified_state
            if state is not None and turn_reasoning and not aborted and not error_message and self._cfg.show_reasoning:
                before = state.total_reasoning_count
                state.reconcile_reasoning(turn_reasoning)
                _logger.info(
                    "HLS: reasoning trace=%s live_rounds=%d returned=%d final_rounds=%d chars=%d",
                    session.card_trace_id, before, len(turn_reasoning), state.total_reasoning_count,
                    sum(len(r.text) for r in state.reasoning_rounds),
                )
            session.state = COMPLETING

        # ── 保存错误/中断消息 ──
        # 用于在卡片正文中展示（而非仅页脚）
        if error_message:
            session.error_message = error_message

        if aborted:
            session._was_aborted = True

        session.footer = {
            "duration": duration,
            "model": model,
            **({"input_tokens": tokens.get("input_tokens")} if tokens else {}),
            **({"output_tokens": tokens.get("output_tokens")} if tokens else {}),
            **({
                key: value for key, value in tokens.items()
                if key.startswith("speed_")
            } if tokens else {}),
            **({"cache_read_tokens": tokens.get("cache_read_tokens")} if tokens and tokens.get("cache_read_tokens") else {}),
            **({"cache_write_tokens": tokens.get("cache_write_tokens")} if tokens and tokens.get("cache_write_tokens") else {}),
            **({"context_used": context.get("used_tokens")} if context else {}),
            **({"context_max": context.get("max_tokens")} if context else {}),
            **({"api_calls": api_calls} if api_calls else {}),
            **({"history_offset": history_offset} if history_offset else {}),
            **({"compression_exhausted": compression_exhausted} if compression_exhausted else {}),
            **({"reasoning_tokens": reasoning_tokens} if reasoning_tokens else {}),
            **({"estimated_cost_usd": estimated_cost_usd} if estimated_cost_usd else {}),
            **({"cost_status": cost_status} if cost_status and cost_status != "unknown" else {}),
        }

        self._complete_session(session)
        return True

    def defer_background_review(
        self,
        *,
        message_id: str,
        text: str,
        sender: Callable[[str], Any],
        chat_id: str = "",
    ) -> bool:
        """Keep reviews in the live seal, or deliver a separate static card."""
        if not self.enabled or not text or not callable(sender):
            return False
        session = self._get_active_session(message_id) or self._sess_get(message_id)
        if session is not None:
            accepted = False
            with session._stream_lock:
                if session.accepts_stream_updates and session.linear and session.unified_state:
                    session.unified_state.on_background_review(text)
                    accepted = True
            if accepted:
                self._schedule_linear_flush(session)
                return True
            chat_id = session.chat_id
        loop = self._get_loop()
        if not chat_id or loop is None or not loop.is_running() or loop.is_closed():
            return False
        self._fire_and_forget(self._send_background_review_card(chat_id, text), loop)
        return True

    async def _send_background_review_card(self, chat_id: str, text: str) -> None:
        """Late reviews get their own card, never an old final-card PATCH."""
        from ..cardkit import (
            build_answer_elements,
            build_interactive_card_v2,
            card_visible_text,
            paginate_card,
        )
        from ..cardkit.budget import split_plain_text
        from ..cardkit.md import render_answer_markdown
        from ..feishu.client import MessageDeliveryUncertain

        visible_text = strip_reasoning_tags(text).strip()
        if not visible_text:
            return
        try:
            await self._ensure_init()
            assert self._client is not None
            sizes = self._cfg.text_sizes
            card = build_interactive_card_v2(
                elements=build_answer_elements(
                    content=render_answer_markdown(visible_text, final=True), text_sizes=sizes,
                ),
                summary=visible_text[:120], text_sizes=sizes,
            )
            pages = paginate_card(card)
        except Exception:
            pages = []
            _logger.warning("background review card preparation failed", exc_info=True)
        if self._client is None:
            return
        if not pages:
            for part in split_plain_text(visible_text):
                await self._client.send_text_to_chat(chat_id, part)
            return
        for page in pages:
            try:
                await self._client.send_card_to_chat(chat_id, page)
            except MessageDeliveryUncertain:
                _logger.warning("background review page delivery is uncertain")
            except Exception:
                _logger.warning("background review card page failed, trying plain text", exc_info=True)
                try:
                    for part in split_plain_text(visible_text if len(pages) == 1 else card_visible_text(page)):
                        await self._client.send_text_to_chat(chat_id, part)
                except Exception:
                    _logger.warning("background review text fallback failed", exc_info=True)

    def _cleanup(self, message_id: str) -> None:
        with self._sessions_lock:
            session = self._sessions.pop(message_id, None)
            ids = {message_id}
            if session is not None:
                for key in (getattr(session, 'message_id', None), getattr(session, 'anchor_id', None)):
                    if key and self._sessions.get(key) is session:
                        ids.add(key)
                        del self._sessions[key]
        with self._interrupt_map_lock:
            stale_keys = [k for k, v in self._interrupt_map.items() if k in ids or v in ids]
            for k in stale_keys:
                del self._interrupt_map[k]
        # v1.4.0 fix: 清理 _continuation_map 中以本 message_id 为 old 或 new 的条目。
        with self._continuation_map_lock:
            stale_cont_keys = [k for k, v in self._continuation_map.items() if k in ids or v in ids]
            for k in stale_cont_keys:
                del self._continuation_map[k]
        if session is not None:
            self._dispose_session(session)

    def _release_session_data(self, session: CardSession) -> None:
        """完成后释放重数据，仅保留最小元数据供 TTL 追踪."""
        cancel = getattr(session, "cancel_tool_heartbeat", None)
        if callable(cancel):
            cancel()
        session.unified_state = None
        session._streamed_answer = None
        session._interactive_last_ack = None
        if session.text is not None:
            session.text = TextState()  # type: ignore[assignment]
        session.tool_use = ToolUseTracker()  # type: ignore[assignment]
        session.footer = {}
        session.text_sizes = {}

    def _complete_session(self, session: CardSession) -> None:
        """根据 session 线性/非线性选择完成路径."""
        if session.linear and session.unified_state:
            self._fire_and_forget(self._do_linear_complete_with_fallback(session), session._loop)
        else:
            # path so the card still completes (rather than deadlocking).
            _logger.warning(
                "_complete_session: non-linear session dispatched to linear "
                "completer (non-linear path removed in v1.1.0), msg=%s",
                (session.message_id or "?")[:12],
            )
            self._fire_and_forget(self._do_linear_complete_with_fallback(session), session._loop)

    async def _do_linear_complete_with_fallback(self, session: CardSession) -> None:
        """Complete once, preferring a static result card over plain text."""
        with session._stream_lock:
            if session._completion_started or session._disposed:
                return
            session._completion_started = True
        # Snapshot fallback text before _do_linear_complete potentially releases it
        _fallback_text = ""
        if session.unified_state and session.unified_state.answer_text:
            _fallback_text = session.unified_state.answer_text
        elif session.error_message:
            _fallback_text = session.error_message
        elif session.text and session.text.display_text:
            _fallback_text = session.text.display_text

        # Handed to the seal repair as well: if the repair never lands it
        # sends this snapshot, and the answer is released from the session by
        # then.
        session._seal_recovery_fallback_text = _fallback_text
        try:
            if _fallback_text.strip():
                from ..cardkit import build_answer_elements, build_interactive_card_v2
                from ..cardkit.md import render_answer_markdown
                session.fallback_card = build_interactive_card_v2(
                    elements=build_answer_elements(
                        content=render_answer_markdown(_fallback_text, final=True),
                        text_sizes=session.text_sizes,
                    ),
                    summary=_fallback_text[:120],
                    text_sizes=session.text_sizes,
                )
            result = await self._do_linear_complete(session)
            if result or session._final_delivery_unconfirmed:
                session.fallback_card = None
                session._seal_recovery_fallback_text = ""
                return
            # A rate-limited seal hands delivery to its bounded repair: the
            # repair card and a static reply carry the same answer, so sending
            # the reply now put both on screen as soon as the repair landed
            # (DXP4800, 2026-10-20: reply at +39s, original sealed at +59s).
            if session.seal_task is not None:
                return
            session._seal_recovery_fallback_text = ""
            await self._send_card_or_text_fallback(
                session, fallback_text=_fallback_text,
            )
        except Exception:
            _logger.warning(
                "linear complete with fallback failed: msg=%s",
                (session.message_id or "?")[:12],
                exc_info=True,
            )
            if session.seal_task is not None:
                # The seal already scheduled its repair before failing here;
                # it owns delivery now.
                return
            if session._final_delivery_unconfirmed:
                session.fallback_card = None
                session._seal_recovery_fallback_text = ""
                return
            if not session.is_terminal_phase:
                # Otherwise the session stays COMPLETING forever: only
                # terminal sessions are pruned.
                self._fail_creation(session, "_do_linear_complete_with_fallback")
                self._release_session_data_safe(session, context="failed-complete ")
            session._seal_recovery_fallback_text = ""
            await self._send_card_or_text_fallback(
                session, fallback_text=_fallback_text,
            )

    async def _send_card_or_text_fallback(
        self, session: CardSession, *, fallback_text: str = "",
    ) -> None:
        """Reply with the final static card before falling back to plain text."""
        from ..cardkit import paginate_card

        if session._disposed or session.state == TERMINATED or session.guard.should_skip("fallback"):
            session.fallback_card = None
            session.continuation_cards.clear()
            return
        card = session.fallback_card
        session.fallback_card = None
        continuations = session.continuation_cards
        session.continuation_cards = []
        if self._client and card:
            await self._deliver_final_pages(session, [*paginate_card(card), *continuations], fallback_text=fallback_text)
            return
        await self._send_text_fallback(session, fallback_text=fallback_text)

    async def _deliver_final_pages(
        self, session: CardSession, pages: list[dict], *, fallback_text: str = "",
    ) -> bool:
        from ..cardkit import card_visible_text
        from ..feishu.client import MessageDeliveryUncertain

        if not self._client:
            return not pages
        confirmed = True
        for index, card in enumerate(pages):
            if session._disposed or session.state == TERMINATED or session.guard.should_skip("final_page"):
                return False
            try:
                if session.standalone:
                    fallback_id = await self._client.send_card_to_chat(session.chat_id, card)
                else:
                    reply_id = session.anchor_id or session.message_id
                    fallback_id = await self._client.reply_card(reply_id, card)
                original = self._rsn_map().get(session.card_msg_id)
                if (
                    not index and isinstance(fallback_id, str) and fallback_id and isinstance(original, dict)
                    and any(element.get("element_id") in ("rsn_toggle", "agent_process_panel")
                            for element in card["body"]["elements"])
                ):
                    # The replacement reply has its own reasoning buttons and
                    # must not redirect them to the original, still-frozen card.
                    self._rsn_map()[fallback_id] = {
                        **original, "card": card, "card_msg_id": fallback_id,
                        "card_id": "im:" + fallback_id,
                    }
                    self._trim_rsn_map(self._rsn_map())
                _logger.info(
                    "final card page sent: msg=%s",
                    (session.message_id or "?")[:12],
                )
            except MessageDeliveryUncertain:
                confirmed = False
                _logger.warning("final card page delivery is uncertain: msg=%s", (session.message_id or "?")[:12])
            except Exception:
                _logger.warning(
                    "final card page failed, trying plain text: msg=%s",
                    (session.message_id or "?")[:12],
                    exc_info=True,
                )
                page_text = (fallback_text if len(pages) == 1 else "") or card_visible_text(card)
                if page_text.strip():
                    if not await self._send_text_fallback(session, fallback_text=page_text):
                        confirmed = False
                else:
                    confirmed = False
        return confirmed

    async def _send_text_fallback(self, session: CardSession, *, fallback_text: str = "") -> bool:
        """卡片不可用时，通过飞书 API 发送文本回复作为兜底."""
        from ..cardkit.budget import split_plain_text

        if not self._client:
            return False
        try:
            # 优先使用调用方传入的 fallback_text（在 _release_session_data 前快照的）
            # 其次从 session 读取（用于 _do_linear_complete_with_fallback 以外的调用路径）
            text = fallback_text or session.error_message or (session.text.display_text if session.text else "") or ""
            text = strip_reasoning_tags(text)
            if not text.strip():
                return False
            for part in split_plain_text(text):
                if session.standalone:
                    await self._client.send_text_to_chat(session.chat_id, part)
                else:
                    reply_id = session.anchor_id or session.message_id
                    await self._client.reply_text(reply_id, part)
            _logger.info(
                "text fallback sent: msg=%s len=%d",
                (session.message_id or "?")[:12],
                len(text),
            )
            return True
        except Exception:
            _logger.warning("text fallback failed: msg=%s", (session.message_id or "?")[:12], exc_info=True)
            return False

    def _prune_stale_sessions(self) -> None:
        """v1.1.1: 只清理已终态的过期 session，保护活跃 session."""
        now = time.time()
        # v1.3.0 P1-05: show longer msg_id in prune logs for easier log correlation.
        # v1.3.0 P1-01: use thread-safe snapshot to avoid RuntimeError.
        ttl = self._session_ttl
        for mid, s in self._sess_items_snapshot():
            if mid is None or now - s.created_at <= ttl:
                continue
            repair = getattr(s, "seal_task", None)
            if repair is not None and not repair.done():
                # A failed seal stops streaming, but its bounded repair still
                # owns final delivery while waiting out a provider cooldown.
                continue
            if s.is_terminal_phase:
                _logger.warning("pruning stale terminal session: msg=%s", (mid or "?")[:20])
                self._cleanup(mid)
            else:
                # 活跃 session 超 TTL 只打日志，不清理（避免 AI 回调丢失）
                _logger.warning(
                    "HLS: active session over TTL but not terminal, skip cleanup: msg=%s",
                    (mid or "?")[:20],
                )

    @staticmethod
    def _on_bg_task_done(fut: ConcurrentFuture) -> None:
        try:
            fut.result()
        except asyncio.CancelledError:
            # A card can finish while a queued cross-thread flush is still
            # waiting. Cancellation is expected during teardown; do not turn
            # it into a noisy warning (or make it look like the first update
            # failed).
            return
        except Exception:
            _logger.warning("background task failed", exc_info=True)

# One controller per served profile home.  Under multiplex a single process
# serves several profiles, and each profile owns its own config/credentials and
# its own card sessions — sharing one controller would cross the two.  Keyed by
# resolved home so a re-entered profile reuses its controller (and its
# FeishuClient); a plain single-profile process keeps exactly one entry.
#
# The dict itself must be shared across the plugin's per-profile module copies
# (see ``runtime_globals``): two copies each holding their own controller for the
# same home would both create a card for the same message.
_LOCAL_CONTROLLERS: dict[str, StreamCardController] = {}
_controllers: dict[str, StreamCardController] = shared_dict(
    "lark_streaming.controllers", _LOCAL_CONTROLLERS
)
_controller_lock = shared_object("lark_streaming.controllers.lock", threading.Lock)

def get_controller(profile_home: Path | None = None) -> StreamCardController:
    """Return the controller for ``profile_home`` (default: the current home)."""
    home = (Path(profile_home) if profile_home is not None else hermes_home()).resolve()
    key = str(home)
    with _controller_lock:
        controller = _controllers.get(key)
        if controller is None:
            controller = StreamCardController(home)
            _controllers[key] = controller
        return controller

def reset_controllers() -> None:
    """Drop cached controllers (tests / unregister)."""
    with _controller_lock:
        _controllers.clear()
