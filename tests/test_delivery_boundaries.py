"""Card delivery across final snapshots, internal IDs and background tasks."""

from __future__ import annotations

import asyncio
import json
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hermes_lark_streaming.controller import CardSession, StreamCardController
from hermes_lark_streaming.feishu import FeishuAPIError, FeishuClient
from hermes_lark_streaming.patching import _msg_ctx, _patched_feishu_classes
from hermes_lark_streaming.patching.adapter import _wrap_feishu_adapter_send
from hermes_lark_streaming.patching.callbacks import _maybe_wrap_callbacks
from hermes_lark_streaming.patching.gateway import _wrap_run_background_task
from hermes_lark_streaming.state.linear import UnifiedLinearState


async def settle(ctrl):
    while ctrl._pending_tasks:
        await asyncio.gather(*tuple(ctrl._pending_tasks))


@pytest.fixture
async def delivery_card(tmp_path):
    ctrl = StreamCardController(tmp_path)
    ctrl._cfg._raw = {
        "hermes_lark_streaming": {"enabled": True},
        "feishu": {"app_id": "mock-app", "app_secret": "mock-secret"},
    }
    ctrl._initialized = True
    ctrl._client = AsyncMock(spec=FeishuClient)
    ctrl._client.reply_card.return_value = "om_fallback"
    ctrl._client.send_card_to_chat.return_value = "om_notification"
    ctrl._client.send_card_by_id_to_chat.return_value = "om_task_card"
    ctrl._client.cardkit_create.return_value = "entity_task_card"
    session = CardSession("om_question", "test-chat", asyncio.get_running_loop())
    session.linear = True
    session.interactive_mode = True
    session.unified_state = UnifiedLinearState()
    session.unified_state.on_answer_delta("final visible answer")
    session.card_msg_id = "om_original_card"
    session.card_id = "im:" + session.card_msg_id
    session.state = "streaming"
    session._card_ready.set()
    session.flush.set_card_message_ready(True)
    ctrl._sess_put(session.message_id, session)
    yield ctrl, session
    await settle(ctrl)
    ctrl._sess_clear()


@pytest.mark.asyncio
async def test_review_after_final_snapshot_is_a_separate_card(delivery_card):
    ctrl, session = delivery_card
    entered, release = asyncio.Event(), asyncio.Event()
    sender = Mock()

    async def patch_card(message_id, card, **kwargs):
        entered.set()
        await release.wait()

    ctrl._client.update_card.side_effect = patch_card
    assert ctrl.on_completed(message_id=session.message_id, answer="final visible answer")
    await entered.wait()
    try:
        assert ctrl.defer_background_review(
            message_id=session.message_id, text="late review notice", sender=sender,
        )
    finally:
        release.set()
    await settle(ctrl)
    assert session.state == "completed"
    assert "late review notice" not in json.dumps(ctrl._client.update_card.await_args.args[1])
    ctrl._client.update_card.assert_awaited_once()
    ctrl._client.send_card_to_chat.assert_awaited_once()
    chat_id, notice = ctrl._client.send_card_to_chat.await_args.args
    assert chat_id == session.chat_id
    assert "late review notice" in json.dumps(notice)
    assert "hls_loading" not in json.dumps(notice)
    sender.assert_not_called()
    ctrl._client.send_text_to_chat.assert_not_awaited()
    ctrl._client.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_before_sealing_stays_in_original_card(delivery_card, monkeypatch):
    ctrl, session = delivery_card
    sender = Mock()
    schedule = Mock()
    monkeypatch.setattr(ctrl, "_schedule_linear_flush", schedule)
    assert ctrl.defer_background_review(
        message_id=session.message_id, text="early review notice", sender=sender,
    )
    schedule.assert_called_once_with(session)
    assert ctrl.on_completed(message_id=session.message_id, answer="final visible answer")
    await settle(ctrl)
    assert "early review notice" in json.dumps(ctrl._client.update_card.await_args.args[1])
    ctrl._client.send_card_to_chat.assert_not_awaited()
    sender.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["completed", "creation_failed", "missing"])
async def test_review_after_session_finishes_keeps_card_transport(delivery_card, phase):
    ctrl, session = delivery_card
    session.state = phase
    session.unified_state = None
    if phase == "missing":
        ctrl._cleanup(session.message_id)
    assert ctrl.defer_background_review(
        message_id=session.message_id, chat_id=session.chat_id,
        text="post-turn notice", sender=Mock(),
    )
    await settle(ctrl)
    assert "post-turn notice" in json.dumps(ctrl._client.send_card_to_chat.await_args.args[1])
    ctrl._client.update_card.assert_not_awaited()
    ctrl._client.send_text_to_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_notification_text_only_after_card_failure_and_without_reasoning(delivery_card):
    ctrl, _ = delivery_card
    ctrl._client.send_card_to_chat.side_effect = OSError("card unavailable")
    await ctrl._send_background_review_card("test-chat", "<think>private reasoning</think>visible notice")
    ctrl._client.send_card_to_chat.assert_awaited_once()
    ctrl._client.send_text_to_chat.assert_awaited_once_with("test-chat", "visible notice")
    ctrl._client.reply_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mid", ["hls-recovery-internal-turn", "background-task-id"])
@pytest.mark.parametrize("card_fails", [False, True])
async def test_internal_seal_fallback_sends_to_chat(delivery_card, mid, card_fails):
    ctrl, session = delivery_card
    ctrl._sessions.clear()
    session.message_id = mid
    session.standalone = True
    ctrl._sess_put(mid, session)
    ctrl._client.update_card.side_effect = FeishuAPIError("seal rejected", code=300312)
    if card_fails:
        ctrl._client.send_card_to_chat.side_effect = OSError("static card unavailable")
    assert ctrl.on_completed(message_id=mid, answer="final visible answer")
    await settle(ctrl)
    ctrl._client.send_card_to_chat.assert_awaited_once()
    assert ctrl._client.send_card_to_chat.await_args.args[0] == session.chat_id
    assert "final visible answer" in json.dumps(ctrl._client.send_card_to_chat.await_args.args[1])
    ctrl._client.reply_card.assert_not_awaited()
    ctrl._client.reply_text.assert_not_awaited()
    if card_fails:
        ctrl._client.send_text_to_chat.assert_awaited_once_with(session.chat_id, "final visible answer")
    else:
        ctrl._client.send_text_to_chat.assert_not_awaited()


class Platform(Enum):
    FEISHU = "feishu"


@pytest.mark.asyncio
@pytest.mark.parametrize("interactive", [False, True])
async def test_background_tasks_keep_cards_and_do_not_replace_shared_send(delivery_card, monkeypatch, interactive):
    ctrl, foreground = delivery_card
    if interactive:
        ctrl._cfg._raw["hermes_lark_streaming"]["text_sizes"] = {"body": "normal"}
    monkeypatch.setattr("hermes_lark_streaming.patching.hooks.get_controller", lambda: ctrl)
    monkeypatch.setattr("hermes_lark_streaming.controller.get_controller", lambda: ctrl)
    original_send = AsyncMock()

    class Adapter:
        send = _wrap_feishu_adapter_send(original_send)

    adapter = Adapter()
    shared_send = Adapter.send
    _patched_feishu_classes.add(Adapter)
    source = SimpleNamespace(platform=Platform.FEISHU, chat_id=foreground.chat_id)
    runner = SimpleNamespace(adapters={source.platform: adapter})
    all_started, release = asyncio.Event(), asyncio.Event()
    started = []

    async def host_run(self, prompt, source, task_id):
        session = ctrl._sess_get(task_id)
        await session._card_ready.wait()
        started.append(task_id)
        if len(started) == 2:
            all_started.set()
        await release.wait()
        agent = SimpleNamespace(session_id=task_id, stream_delta_callback=None)
        _maybe_wrap_callbacks(agent)
        agent.stream_delta_callback("task visible answer")
        await adapter.send(source.chat_id, "task visible answer")
        return {"final_response": "task visible answer"}

    context_token = _msg_ctx.set(None)
    try:
        wrapped = _wrap_run_background_task(host_run)
        tasks = [asyncio.create_task(wrapped(runner, "prompt", source, task_id)) for task_id in ("task-A", "task-B")]
        await all_started.wait()
        assert Adapter.send is shared_send
        assert "send" not in adapter.__dict__
        assert foreground.state == "streaming"
        release.set()
        results = await asyncio.gather(*tasks)
        await settle(ctrl)
        assert all(result["_hls_card_sent"] for result in results)
        assert _msg_ctx.get() is None
        assert foreground.state == "streaming"
        assert ctrl._sess_get("task-A").state == "completed"
        assert ctrl._sess_get("task-B").state == "completed"
        assert "send" not in adapter.__dict__
        original_send.assert_not_awaited()
        ctrl._client.reply_card.assert_not_awaited()
        ctrl._client.reply_card_by_id.assert_not_awaited()
        ctrl._client.reply_text.assert_not_awaited()
        if interactive:
            assert ctrl._client.send_card_to_chat.await_count == 2
        else:
            assert ctrl._client.send_card_by_id_to_chat.await_count == 2
    finally:
        release.set()
        _msg_ctx.reset(context_token)
        _patched_feishu_classes.discard(Adapter)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["gateway", "clarify"])
async def test_gateway_reactions_preserve_original_payload(delivery_card, monkeypatch, kind):
    from hermes_lark_streaming.cardkit import build_clarify_card
    from hermes_lark_streaming.patching.adapter import (
        _register_gateway_card,
        _unregister_gateway_card,
        _wrap_feishu_adapter_add_reaction,
        _wrap_feishu_adapter_delete_reaction,
    )

    ctrl, session = delivery_card
    monkeypatch.setattr("hermes_lark_streaming.controller.get_controller", lambda: ctrl)
    monkeypatch.setattr("hermes_lark_streaming.patching.adapter._get_config", lambda: ctrl._cfg)
    message_id = "om_status_" + kind
    if kind == "gateway":
        ctrl._client.send_card_to_chat.return_value = message_id
        await ctrl._do_gateway_deliver(session.chat_id, "original message", category="system")
        original = ctrl._client.send_card_to_chat.await_args.args[1]
        # The send wrapper registers metadata again after the controller sent it.
        _register_gateway_card(message_id, chat_id=session.chat_id, card_id=None, category="system")
    else:
        original = build_clarify_card(question="choose one", choices=["first", "second"], clarify_id="test-clarify")
        _register_gateway_card(message_id, chat_id=session.chat_id, card_id=None, category="clarify", card=original)
    original_send = AsyncMock()
    try:
        await _wrap_feishu_adapter_add_reaction(original_send)(object(), message_id, "👀")
        after_add = ctrl._client.update_card.await_args.args[1]
        assert after_add["body"]["elements"][1:] == original["body"]["elements"]
        assert after_add["config"] == original["config"]
        await _wrap_feishu_adapter_delete_reaction(original_send)(object(), message_id, "👀")
        assert ctrl._client.update_card.await_args.args[1] == original
        original_send.assert_not_awaited()
    finally:
        _unregister_gateway_card(message_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply_to", "metadata", "expected"), [
    ("om_explicit", {"reply_to_message_id": "om_other"}, "om_explicit"),
    (None, {"reply_to_message_id": "om_target"}, "om_target"),
    (None, {"thread_id": "omt_topic", "reply_to_message_id": "om_topic"}, "om_topic"),
])
async def test_gateway_send_and_new_edit_pages_share_original_target(
    delivery_card, monkeypatch, reply_to, metadata, expected,
):
    from hermes_lark_streaming.patching.adapter import _unregister_gateway_card

    ctrl, session = delivery_card
    monkeypatch.setattr("hermes_lark_streaming.controller.get_controller", lambda: ctrl)
    monkeypatch.setattr("hermes_lark_streaming.patching.adapter._get_config", lambda: ctrl._cfg)
    monkeypatch.setattr("hermes_lark_streaming.patching.adapter._send_result", SimpleNamespace)
    native_send = AsyncMock()
    adapter_type = type("Adapter", (), {})
    _patched_feishu_classes.add(adapter_type)
    ids = iter(f"om_reply_page_{index}" for index in range(100))
    ctrl._client.reply_card.side_effect = lambda *args, **kwargs: next(ids)
    token = _msg_ctx.set(None)
    try:
        result = await _wrap_feishu_adapter_send(native_send)(
            adapter_type(), session.chat_id, "长正文🙂\n" * 3000, reply_to=reply_to, metadata=metadata,
        )
        assert result.message_id == "om_reply_page_0"
        initial_count = ctrl._client.reply_card.await_count
        assert initial_count > 1
        assert await ctrl._do_gateway_card_update(
            chat_id=session.chat_id, card_msg_id=result.message_id, content="长正文🙂\n" * 6000,
        )
        assert ctrl._client.reply_card.await_count > initial_count
        for call in ctrl._client.reply_card.await_args_list:
            assert call.args[0] == expected
            assert call.kwargs.get("reply_in_thread", False) == bool(metadata.get("thread_id"))
        ctrl._client.send_card_to_chat.assert_not_awaited()
        native_send.assert_not_awaited()
    finally:
        _msg_ctx.reset(token)
        _unregister_gateway_card("om_reply_page_0")
        _patched_feishu_classes.discard(adapter_type)


@pytest.mark.asyncio
async def test_gateway_topic_without_anchor_uses_native_lookup_once(delivery_card, monkeypatch):
    ctrl, session = delivery_card
    monkeypatch.setattr("hermes_lark_streaming.controller.get_controller", lambda: ctrl)
    native_send = AsyncMock(side_effect=OSError("native failure"))
    adapter_type = type("Adapter", (), {})
    _patched_feishu_classes.add(adapter_type)
    metadata = {"thread_id": "omt_topic"}
    token = _msg_ctx.set(None)
    try:
        with pytest.raises(OSError, match="native failure"):
            await _wrap_feishu_adapter_send(native_send)(adapter_type(), session.chat_id, "notice", metadata=metadata)
        native_send.assert_awaited_once()
        assert native_send.await_args.kwargs["metadata"] is metadata
        ctrl._client.send_card_to_chat.assert_not_awaited()
    finally:
        _msg_ctx.reset(token)
        _patched_feishu_classes.discard(adapter_type)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [230011, 231003])
async def test_withdrawn_anchor_only_falls_back_after_definite_flat_reply_failure(delivery_card, code):
    from hermes_lark_streaming.controller.mixin import send_static_card
    from hermes_lark_streaming.feishu import MessageDeliveryUncertain

    ctrl, session = delivery_card
    client = ctrl._client
    client.reply_card.side_effect = FeishuAPIError("withdrawn", code=code)
    with pytest.raises(FeishuAPIError):
        await send_static_card(client, session.chat_id, {}, reply_to="om_gone", reply_in_thread=True)
    client.send_card_to_chat.assert_not_awaited()
    assert await send_static_card(client, session.chat_id, {}, reply_to="om_gone", reply_in_thread=False) == "om_notification"
    client.reply_card.side_effect = MessageDeliveryUncertain("lost response", code=code)
    with pytest.raises(MessageDeliveryUncertain):
        await send_static_card(client, session.chat_id, {}, reply_to="om_gone", reply_in_thread=False)
    client.send_card_to_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_gateway_status_uses_latest_edited_content(delivery_card):
    from hermes_lark_streaming.patching.adapter import _unregister_gateway_card

    ctrl, session = delivery_card
    ctrl._client.send_card_to_chat.return_value = "om_edited_status"
    message_id, _ = await ctrl._do_gateway_deliver(session.chat_id, "old content")
    try:
        assert await ctrl._do_gateway_card_update(
            chat_id=session.chat_id, card_msg_id=message_id, content="new content",
        )
        assert await ctrl._do_gateway_card_status(card_msg_id=message_id, status_label="Done", emoji="👍")
        payload = json.dumps(ctrl._client.update_card.await_args.args[1])
        assert "new content" in payload
        assert "old content" not in payload
    finally:
        _unregister_gateway_card(message_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_first", [True, False])
async def test_concurrent_gateway_status_and_content_keep_both_updates(delivery_card, status_first):
    from hermes_lark_streaming.patching.adapter import _unregister_gateway_card

    ctrl, session = delivery_card
    ctrl._client.send_card_to_chat.return_value = "om_concurrent_edit"
    message_id, _ = await ctrl._do_gateway_deliver(session.chat_id, "old content")
    first_patch, release_patch, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def patch_card(*args, **kwargs):
        if not first_patch.is_set():
            first_patch.set()
            await release_patch.wait()

    async def edit_content():
        return await ctrl._do_gateway_card_update(
            chat_id=session.chat_id, card_msg_id=message_id, content="new content",
        )

    async def edit_status():
        return await ctrl._do_gateway_card_status(card_msg_id=message_id, status_label="Done", emoji="👍")

    async def start_second():
        second_started.set()
        return await (edit_content() if status_first else edit_status())

    ctrl._client.update_card.side_effect = patch_card
    first = asyncio.create_task(edit_status() if status_first else edit_content())
    second = asyncio.create_task(start_second())
    try:
        await second_started.wait()
        assert ctrl._client.update_card.await_count == 1
        release_patch.set()
        assert await asyncio.gather(first, second) == [True, True]
        payload = ctrl._client.update_card.await_args.args[1]
        elements = payload["body"]["elements"]
        assert elements[0]["text"]["content"] == "👍 Done"
        assert elements[1]["content"] == "new content"
    finally:
        release_patch.set()
        await asyncio.gather(first, second, return_exceptions=True)
        _unregister_gateway_card(message_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [True, False], ids=["cron", "gateway"])
@pytest.mark.parametrize("uncertain", [False, True], ids=["refused", "unconfirmed"])
async def test_static_partial_delivery_falls_back_only_after_definite_refusal(
    delivery_card, monkeypatch, cron, uncertain,
):
    from hermes_lark_streaming.cardkit import build_cron_cards, build_gateway_cards
    from hermes_lark_streaming.feishu import MessageDeliveryUncertain
    from hermes_lark_streaming.patching import _cron_delivery_ctx

    ctrl, session = delivery_card
    monkeypatch.setattr("hermes_lark_streaming.controller.get_controller", lambda: ctrl)
    monkeypatch.setattr("hermes_lark_streaming.patching.adapter._get_config", lambda: ctrl._cfg)
    monkeypatch.setattr("hermes_lark_streaming.patching.adapter._send_result", SimpleNamespace)

    text = "先到\n\n" + "长正文🙂\n" * 3000 + "\n最后一行"
    pages = (build_cron_cards if cron else build_gateway_cards)(text)
    assert len(pages) > 1
    error = MessageDeliveryUncertain("response lost") if uncertain else FeishuAPIError("card refused")
    ctrl._client.send_card_to_chat.side_effect = ["om_first_page", error]
    orig_send = AsyncMock()
    adapter_type = type("Adapter", (), {})
    _patched_feishu_classes.add(adapter_type)
    adapter = adapter_type()
    token = _cron_delivery_ctx.set({"job_id": "test"} if cron else None)
    msg_token = _msg_ctx.set(None)
    try:
        result = await _wrap_feishu_adapter_send(orig_send)(adapter, session.chat_id, text)
        if uncertain:
            assert not result.success
            assert result.raw_response == {"ambiguous": True}
            orig_send.assert_not_awaited()
        else:
            orig_send.assert_awaited_once_with(
                adapter, session.chat_id, text[len(pages[0][0]):], reply_to=None, metadata=None,
            )
        assert ctrl._client.send_card_to_chat.await_count == 2
    finally:
        _msg_ctx.reset(msg_token)
        _cron_delivery_ctx.reset(token)
        _patched_feishu_classes.discard(adapter_type)


@pytest.mark.asyncio
async def test_editing_a_split_gateway_card_clears_its_obsolete_pages(delivery_card):
    from hermes_lark_streaming.patching.adapter import _unregister_gateway_card

    ctrl, session = delivery_card
    ids = iter(f"om_gateway_page_{i}" for i in range(100))
    ctrl._client.send_card_to_chat.side_effect = lambda *args: next(ids)
    message_id, _ = await ctrl._do_gateway_deliver(session.chat_id, "长正文🙂\n" * 3000)
    count = ctrl._client.send_card_to_chat.await_count
    delete_message = AsyncMock(return_value=True)
    assert count > 1
    try:
        assert await ctrl._do_gateway_card_update(
            chat_id=session.chat_id, card_msg_id=message_id, content="finished", delete_message=delete_message,
        )
        assert ctrl._client.update_card.await_args.args[0] == message_id
        assert "finished" in json.dumps(ctrl._client.update_card.await_args.args[1])
        assert [call.args for call in delete_message.await_args_list] == [
            (session.chat_id, f"om_gateway_page_{i}") for i in reversed(range(1, count))
        ]
    finally:
        _unregister_gateway_card(message_id)
