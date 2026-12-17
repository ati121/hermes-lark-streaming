"""End-to-end offline checks for tool navigation, from callback values to card writes."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from hermes_lark_streaming.cardkit.budget import card_fits, count_elements, json_size
from hermes_lark_streaming.cardkit.cards import paginate_card
from hermes_lark_streaming.cardkit.elements import UNIFIED_PANEL_ELEMENT_ID
from hermes_lark_streaming.cardkit.history import (
    PANEL_BYTES,
    PANEL_TAGS,
    PanelHistory,
    PanelView,
)
from hermes_lark_streaming.controller import CardSession, StreamCardController
from hermes_lark_streaming.controller.mixin import COMPLETING, STREAMING
from hermes_lark_streaming.feishu import FeishuClient
from hermes_lark_streaming.state.linear import UnifiedLinearState
from hermes_lark_streaming.state.tooluse import ToolUseTracker


def pipeline(count=9, *, interactive=True):
    ctrl = StreamCardController()
    ctrl._cfg._raw = {"hermes_lark_streaming": {"enabled": True}, "feishu": {"app_id": "app", "app_secret": "secret"}}
    ctrl._initialized = True
    ctrl._client = AsyncMock(spec=FeishuClient)
    session = CardSession("turn", "chat", asyncio.get_running_loop())
    session.linear = True
    session.unified_state = UnifiedLinearState()
    session.card_msg_id = "om_card"
    session.card_id = "im:om_card" if interactive else "entity"
    session.state = STREAMING
    session.interactive_mode = interactive
    session._creation_stages.update({"panel", "answer", "hint_removed"})
    session._card_ready.set()
    session.flush.set_card_message_ready(True)
    ctrl._sessions[session.message_id] = session
    for i in range(count):
        session.tool_use.record_start("write_file", "ca...", args={"path": f"/app/config/cache_{i}.yaml", "content": "not a detail"})
        session.tool_use.record_end("write_file")
        session.unified_state.on_tool_event()
    session.unified_state.on_answer_delta("original reply")
    return ctrl, session


def panel(card):
    return next(item for item in card["body"]["elements"] if item.get("element_id") == UNIFIED_PANEL_ELEMENT_ID)


def callback(row):
    action = row["behaviors"][0]
    assert action["type"] == "callback"
    assert set(action["value"]) == {"hls_action", "cursor", "detail"}
    return {key: action["value"][key] for key in ("cursor", "detail")}


@pytest.mark.parametrize("tool,key", [("write_file", "path"), ("read_file", "file_path"), ("patch", "filename")])
def test_file_detail_uses_only_the_full_path_argument(tool, key):
    tracker = ToolUseTracker()
    tracker.record_start(tool, "ca...", args={key: r"C:\files\cache_config.yaml", "content": "ignored"})
    step = tracker.build_display_steps()[0]
    assert step["detail"] == "cache_config.yaml"
    assert step["full_detail"] == r"C:\files\cache_config.yaml"
    assert "ignored" not in str(step)


@pytest.mark.asyncio
async def test_live_then_sealed_page_navigation_and_detail_return():
    ctrl, session = pipeline()
    latest = panel(ctrl._build_interactive_linear_card(session))
    earlier = latest["elements"][0]
    assert earlier["tag"] == "button" and "4 次工具调用" in earlier["text"]["content"]
    assert "cache_8.yaml" in str(latest) and "cache_3.yaml" not in str(latest)
    await ctrl.on_tool_page(card_msg_id="om_card", **callback(earlier))
    live = ctrl._client.update_card.await_args.args[1]
    assert panel(live)["expanded"] and "cache_0.yaml" in str(live)
    assert "cache_8.yaml" not in str(live)
    assert await ctrl._do_interactive_linear_complete(session)
    assert session.unified_state is None
    sealed = ctrl._client.update_card.await_args.args[1]
    rows = panel(sealed)["elements"]
    detail = next(r for r in rows if r["tag"] == "interactive_container")
    assert detail["hover_tips"] == {"tag": "plain_text", "content": "/app/config/cache_0.yaml"}
    assert detail["elements"][0]["text"]["content"] == "cache_0.yaml"
    await ctrl.on_tool_page(card_msg_id="om_card", **callback(detail))
    opened = ctrl._client.update_card.await_args.args[1]
    assert "/app/config/cache_0.yaml" in str(opened) and "not a detail" not in str(opened)
    assert opened["body"]["elements"][1:] == sealed["body"]["elements"][1:]
    await ctrl.on_tool_page(card_msg_id="om_card", **callback(panel(opened)["elements"][0]))
    restored = ctrl._client.update_card.await_args.args[1]
    assert panel(restored) == panel(sealed)
    newer = next(r for r in rows if r.get("text", {}).get("content") == "下一页")
    await ctrl.on_tool_page(card_msg_id="om_card", **callback(newer))
    assert "cache_8.yaml" in str(panel(ctrl._client.update_card.await_args.args[1]))
    ctrl._client.cardkit_batch_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_sealed_page_updates_only_existing_panel():
    ctrl, session = pipeline(interactive=False)
    await ctrl._do_linear_complete(session)
    assert session.unified_state is None
    seq = session.sequence
    ctrl._client.reset_mock()
    await ctrl.on_tool_page(card_msg_id="om_card", cursor=4)
    call = ctrl._client.cardkit_batch_update.await_args
    assert call.args[0] == "entity" and call.kwargs["sequence"] == seq + 1
    assert len(call.args[1]) == 1
    params = call.args[1][0]["params"]
    assert params["element_id"] == UNIFIED_PANEL_ELEMENT_ID
    assert set(params["partial_element"]) == {"header", "expanded", "elements"}
    assert "cache_0.yaml" in str(params) and "original reply" not in str(params)
    ctrl._client.update_card.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_or_sealing_card_does_not_change_another_turn():
    ctrl, session = pipeline()
    await ctrl.on_tool_page(card_msg_id="expired", cursor=4)
    ctrl._client.reply_text.assert_awaited_once()
    session.state = COMPLETING
    await ctrl.on_tool_page(card_msg_id="om_card", cursor=4)
    assert session.unified_state.panel_view is None
    ctrl._client.update_card.assert_not_awaited()


@pytest.mark.asyncio
async def test_pagination_reserves_room_for_long_detail_without_changing_answer():
    ctrl, session = pipeline(0)
    command = "for item in " + "汉" * 7000
    session.tool_use.record_start("terminal", "for ...", args={"command": command})
    session.unified_state.on_tool_event()
    session.unified_state.answer_text = "字" * 7200
    card = ctrl._build_interactive_linear_card(session, final=True)
    first, *other = paginate_card(card)
    assert other and all(card_fits(page) for page in [first, *other])
    detail = next(r for r in panel(first)["elements"] if r["tag"] == "interactive_container")
    assert json_size(detail["hover_tips"]["content"]) <= 768
    assert detail["hover_tips"]["content"].endswith("…")
    ctrl._sessions.clear()
    await ctrl.on_tool_page(card_msg_id="om_card", **callback(detail))
    updated = ctrl._client.update_card.await_args.args[1]
    assert card_fits(updated) and updated["body"]["elements"][1:] == first["body"]["elements"][1:]


@pytest.mark.asyncio
async def test_native_live_click_uses_shared_stream_queue():
    ctrl, session = pipeline(interactive=False)
    session.unified_state.answer_dirty = False
    await ctrl.on_tool_page(card_msg_id="om_card", cursor=4)
    actions = ctrl._client.cardkit_batch_update.await_args.args[1]
    assert "cache_0.yaml" in str(actions) and "cache_8.yaml" not in str(actions)
    assert not session.unified_state.panel_dirty
    ctrl._client.update_card.assert_not_awaited()


@pytest.mark.asyncio
async def test_short_name_has_no_hover_and_long_file_keeps_extension():
    ctrl, session = pipeline(0)
    filename = "a" * 150 + ".yaml"
    for path in ("short.txt", f"/config/{filename}"):
        session.tool_use.record_start("read_file", "ca...", args={"path": path})
        session.unified_state.on_tool_event()
    rows = panel(ctrl._build_interactive_linear_card(session))["elements"]
    assert rows[1]["tag"] == "div" and rows[1]["text"]["content"] == "short.txt"
    assert rows[3]["elements"][0]["text"]["content"] == filename
    assert rows[3]["hover_tips"]["content"] == f"/config/{filename}"


@pytest.mark.asyncio
async def test_history_and_reasoning_callbacks_preserve_each_other():
    ctrl, session = pipeline()
    ctrl._cfg._reload_cached = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}
    session.unified_state.on_reasoning_delta("推理快照")
    assert await ctrl._do_interactive_linear_complete(session)
    await ctrl.on_reasoning_toggle(card_msg_id="om_card", expanded=True)
    await ctrl.on_tool_page(card_msg_id="om_card", cursor=4)
    card = ctrl._client.update_card.await_args.args[1]
    assert "推理快照" in str(card) and "cache_0.yaml" in str(panel(card))
    await ctrl.on_reasoning_toggle(card_msg_id="om_card", expanded=False)
    after = ctrl._client.update_card.await_args.args[1]
    assert "推理快照" not in str(after) and panel(after) == panel(card)
    await ctrl.on_tool_page(card_msg_id="om_card", cursor=9999)
    assert ctrl._client.update_card.await_args.args[1] is after


def test_all_steps_reachable_under_byte_pressure_without_orphan_rows():
    tracker = ToolUseTracker()
    for i in range(15):
        tracker.record_start("terminal", f"cmd-{i} " + "x" * 150)
        tracker.record_end("terminal", error="错" * 3000)
    history = PanelHistory(tracker.build_display_steps(), [], "", [], 20, 20, {})
    view = PanelView()
    visited = []
    while True:
        current = history.render({"tag": "collapsible_panel"}, view)
        assert json_size(current) <= PANEL_BYTES and count_elements(current) <= PANEL_TAGS
        rows = current["elements"]
        assert sum(r["tag"] == "div" for r in rows) == sum(r["tag"] == "interactive_container" for r in rows)
        visited.extend(callback(r)["detail"] for r in rows if r["tag"] == "interactive_container")
        older = next((r for r in rows if r.get("text", {}).get("content", "").startswith("查看更早")), None)
        if not older:
            break
        view = PanelView(**callback(older))
        assert len(visited) <= 15
    assert sorted(visited) == list(range(15))
