"""Behavior checks for gateway delivery, operation history and config updates."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from hermes_lark_streaming import aowen, plugin
from hermes_lark_streaming.cardkit import card_visible_text
from hermes_lark_streaming.config import Config
from hermes_lark_streaming.controller import StreamCardController, linear_mixin
from hermes_lark_streaming.feishu import FeishuAPIError, FeishuClient
from hermes_lark_streaming.patching import (
    _msg_ctx,
    _patched_feishu_classes,
    _session_contexts,
    _thread_local_ctx,
    hooks,
)
from hermes_lark_streaming.patching.adapter import _wrap_feishu_adapter_send
from hermes_lark_streaming.patching.callbacks import _maybe_wrap_callbacks
from hermes_lark_streaming.patching.gateway import (
    _wrap_handle_message_with_agent,
    _wrap_run_agent,
    _wrap_run_background_task,
)
from hermes_lark_streaming.state.tooluse import ToolUseTracker


@pytest.fixture
async def ctrl(monkeypatch, tmp_path):
    controller = StreamCardController(tmp_path)
    controller._cfg._raw = {
        'hermes_lark_streaming': {'text_sizes': {'body': 'normal'}},
        'feishu': {'app_id': 'mock', 'app_secret': 'mock'},
    }
    controller._cfg._reload_cached = lambda: {'display': {'show_reasoning': True}}
    controller._initialized = True
    controller._client = AsyncMock(spec=FeishuClient)
    controller._client.reply_card.side_effect = lambda mid, card: 'card-' + mid
    monkeypatch.setattr('hermes_lark_streaming.controller.get_controller', lambda: controller)
    monkeypatch.setattr('hermes_lark_streaming.patching.hooks.get_controller', lambda: controller)
    monkeypatch.setattr(aowen, '_metrics', aowen._fresh_metrics())
    yield controller
    controller._sess_clear()
    await drain(controller)


async def drain(ctrl):
    while ctrl._pending_tasks:
        await asyncio.gather(*tuple(ctrl._pending_tasks))
        await asyncio.sleep(0)


async def invoke(callback, mid='A', platform='feishu'):
    runner = SimpleNamespace(_reply_anchor_for_event=lambda event: None)
    event = SimpleNamespace(message_id=mid)
    source = SimpleNamespace(chat_id='chat-' + mid, platform=SimpleNamespace(value=platform))
    return await _wrap_handle_message_with_agent(callback)(runner, event, source)


async def test_parallel_chats_do_not_redirect_late_completion(ctrl):
    ready = asyncio.Event()
    release = asyncio.Event()

    async def handle(runner, event, source):
        await drain(ctrl)
        if event.message_id == 'B':
            ready.set()
            await release.wait()
            return
        model = AsyncMock(return_value={'final_response': 'A final'})
        await _wrap_run_agent(model)(runner, 'A', '', [], source, 'session-A', event_message_id='A')
        await drain(ctrl)

    b = asyncio.create_task(invoke(handle, 'B'))
    try:
        await ready.wait()
        await invoke(handle)
        assert not ctrl._interrupt_map
        ctrl._sess_get('A').created_at -= ctrl._session_ttl + 1
        ctrl._prune_stale_sessions()
        assert not ctrl.on_completed(message_id='A', answer='late A')
        assert ctrl._sess_get('B').state == 'streaming'
    finally:
        release.set()
        await b
        await drain(ctrl)


async def test_other_platform_keeps_its_reply(ctrl):
    async def handle(runner, event, source):
        model = AsyncMock(return_value={'final_response': 'local answer'})
        result = await _wrap_run_agent(model)(runner, 'A', '', [], source, 'other', event_message_id='A')
        assert not result.get('already_sent')
        return result['final_response']

    assert await invoke(handle, platform='telegram') == 'local answer'
    assert not ctrl._sess_values_snapshot()


async def test_other_platform_cannot_inherit_live_feishu_callbacks(ctrl, monkeypatch):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    await drain(ctrl)
    monkeypatch.setattr(_thread_local_ctx, 'data', {'message_id': 'A'})
    native = Mock()

    async def handle(runner, event, source):
        agent = SimpleNamespace(session_id='other', stream_delta_callback=native)
        _maybe_wrap_callbacks(agent)
        agent.stream_delta_callback('other platform')

    await invoke(handle, mid='B', platform='telegram')
    native.assert_called_once_with('other platform')
    assert not ctrl._sess_get('A').unified_state.answer_text


async def test_returned_text_seals_orphaned_placeholder(ctrl):
    async def handle(runner, event, source):
        await drain(ctrl)
        _msg_ctx.get()['event_message_id'] = 'A'
        return 'missing completion hook'

    assert await invoke(handle) is None
    await drain(ctrl)
    assert ctrl._sess_get('A').state == 'completed'
    ctrl._client.update_card.assert_awaited_once()
    assert 'missing completion hook' in card_visible_text(ctrl._client.update_card.await_args.args[1])


@pytest.mark.parametrize('exc', [RuntimeError, asyncio.CancelledError])
async def test_exception_closes_partial_card_and_releases_it(ctrl, exc):
    async def handle(runner, event, source):
        await drain(ctrl)
        ctrl.on_answer(message_id='A', text='partial')
        raise exc('do not expose this')

    with pytest.raises(exc):
        await invoke(handle)
    await drain(ctrl)
    session = ctrl._sess_get('A')
    assert session.is_terminal_phase and session.unified_state is None
    text = card_visible_text(ctrl._client.update_card.await_args.args[1])
    assert 'partial' in text and 'do not expose this' not in text
    assert _msg_ctx.get() is None
    session.created_at -= ctrl._session_ttl + 1
    ctrl._prune_stale_sessions()
    assert not ctrl._sess_get('A')


@pytest.mark.parametrize('kind', ['answer', 'reasoning'])
@pytest.mark.parametrize('when', ['before', 'during', 'after'])
async def test_first_short_fragment_never_uses_first_update_alone(ctrl, kind, when):
    receive = getattr(ctrl, 'on_' + kind)

    async def create(mid, card):
        assert 'We' not in card_visible_text(card)
        if when == 'during':
            receive(message_id=mid, text='We')
        return 'card-' + mid

    ctrl._client.reply_card.side_effect = create
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    if when == 'before':
        receive(message_id='A', text='We')
    await asyncio.wait_for(ctrl._sess_get('A')._card_ready.wait(), 1)
    if when == 'after':
        receive(message_id='A', text='We')
    await asyncio.sleep(0.01)
    ctrl._client.update_card.assert_not_awaited()
    receive(message_id='A', text=' go!')
    await asyncio.sleep(0)
    ctrl._client.update_card.assert_awaited_once()
    assert 'We go!' in card_visible_text(ctrl._client.update_card.await_args.args[1])
    await drain(ctrl)
    ctrl._client.update_card.assert_awaited_once()


async def test_tool_during_short_reasoning_takes_priority(ctrl):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    await drain(ctrl)
    ctrl.on_reasoning(message_id='A', text='We')
    await asyncio.sleep(0)
    ctrl._client.update_card.assert_not_awaited()
    ctrl.on_tool_update(message_id='A', tool_name='read_file', status='started', detail='first.txt')
    await asyncio.sleep(0)
    assert 'first.txt' in card_visible_text(ctrl._client.update_card.await_args.args[1])


async def test_instant_tool_before_placeholder_is_not_lost(ctrl):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    ctrl.on_tool_update(message_id='A', tool_name='terminal', detail='rm old.txt', status='started')
    ctrl.on_tool_update(message_id='A', tool_name='terminal', status='completed')
    await drain(ctrl)
    ctrl.on_completed(message_id='A', answer='done')
    await drain(ctrl)
    assert 'old.txt' in card_visible_text(ctrl._client.update_card.await_args.args[1])


@pytest.mark.parametrize('finish', ['timeout', 'complete', 'cleanup'])
async def test_short_reasoning_timer_respects_lifecycle(ctrl, finish):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    await drain(ctrl)
    ctrl.on_reasoning(message_id='A', text='先看')
    await asyncio.sleep(0)
    ctrl._client.update_card.assert_not_awaited()
    if finish == 'complete':
        assert ctrl.on_completed(message_id='A', answer='final')
    elif finish == 'cleanup':
        ctrl._cleanup('A')
    await asyncio.wait_for(drain(ctrl), 1)
    if finish == 'cleanup':
        ctrl._client.update_card.assert_not_awaited()
    else:
        ctrl._client.update_card.assert_awaited_once()
        text = card_visible_text(ctrl._client.update_card.await_args.args[1])
        assert ('先看' if finish == 'timeout' else 'final') in text


@pytest.mark.parametrize('use_id', [False, True])
async def test_parallel_events_preserve_their_own_result(ctrl, use_id):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    await drain(ctrl)
    agent = SimpleNamespace(session_id='test', tool_progress_callback=Mock())
    token = _msg_ctx.set({'message_id': 'A'})
    try:
        _maybe_wrap_callbacks(agent)
        for i in [1, 2]:
            opts = {'tool_call_id': str(i)} if use_id else {}
            agent.tool_progress_callback('tool.started', 'read_file', str(i), {'path': str(i)}, **opts)
        opts = {'tool_call_id': '1'} if use_id else {'tool_args': {'path': '1'}}
        agent.tool_progress_callback('tool.completed', 'read_file', '', is_error=True, **opts)
        steps = ctrl._sess_get('A').tool_use.build_display_steps()
        assert [s['status'] for s in steps] == ['error', 'running']
    finally:
        _msg_ctx.reset(token)


def test_long_operation_history_and_status_priority():
    tracker = ToolUseTracker()
    for i in range(150):
        tracker.record_start('read_file', str(i))
        tracker.record_end('read_file', output='long output' * 100)
    tracker.record_start('terminal', 'slow')
    tracker.record_start('read_file', 'fast')
    tracker.record_end('read_file')
    assert tracker.has_running_tool
    assert tracker.status_tool_names[1] != '读取文件'
    rows = tracker.build_display_steps()
    assert len(rows) == 152 and rows[0]['detail'] == '0'
    assert rows[-2]['status'] == 'running' and rows[-1]['status'] == 'success'
    assert not rows[0]['output']


def test_atomic_config_write_and_current_backup(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    monkeypatch.setattr(plugin, '_get_hermes_config_path', lambda: path)
    path.write_text('model: first\n', encoding='utf8')
    plugin._ensure_streaming_config()
    assert 'speed' in Config(tmp_path).footer_fields[0]
    saved = 'model: second\nhermes_lark_streaming: {footer: {fields: [model]}}\n'
    path.write_text(saved, encoding='utf8')
    plugin._ensure_streaming_config()
    assert Config(tmp_path).footer_fields == [['model']]
    with monkeypatch.context() as mp:
        mp.setattr(yaml, 'dump', Mock(side_effect=OSError('simulated write error')))
        plugin._cleanup_config()
    assert path.read_text(encoding='utf8') == saved
    plugin._cleanup_config()
    assert yaml.safe_load(path.read_text(encoding='utf8')) == {'model': 'second'}
    assert saved in [f.read_text(encoding='utf8') for f in tmp_path.glob('config.yaml.*.hermes-lark-streaming')]


def test_bad_reload_preserves_last_good_config_and_updates_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(Config, '_instance', None)
    path = tmp_path / 'config.yaml'
    path.write_text('hermes_lark_streaming: {print_step: 9, card_ttl_sec: 45}', encoding='utf8')
    controller = StreamCardController(tmp_path)
    assert controller._session_ttl == 45 and controller._cfg.print_step == 9
    for broken in ['bad: [', 'hermes_lark_streaming: {text_sizes: {body: wrong}}',
                   'hermes_lark_streaming: {enabled: broken}', 'hermes_lark_streaming: {print_step: bad}',
                   'hermes_lark_streaming: []', 'hermes_lark_streaming: {footer: 1}', '']:
        path.write_text(broken, encoding='utf8')
        assert aowen._handle_config_reload()['header']['template'] == 'red'
        assert controller._cfg.print_step == 9
    path.write_text('hermes_lark_streaming: {print_step: 7, card_ttl_sec: 123}', encoding='utf8')
    assert aowen._handle_config_reload()['header']['template'] == 'green'
    assert controller._session_ttl == 123 and controller._cfg.print_step == 7


@pytest.mark.parametrize('stop', [False, True])
@pytest.mark.parametrize('native', [False, True])
async def test_active_count_ignores_aliases_and_ends_once(ctrl, stop, native):
    if native:
        ctrl._cfg._raw['hermes_lark_streaming']['text_sizes'] = {}
        ctrl._client.cardkit_create.return_value = 'native'
        ctrl._client.reply_card_by_id.return_value = 'card-A'
    ctrl.on_message_started(message_id='A', chat_id='chat-A', anchor_id='alias')
    await drain(ctrl)
    assert ctrl._sess_active_count() == 1
    if stop:
        ctrl.on_aborted(message_id='A')
    else:
        ctrl.on_completed(message_id='A', answer='done')
    await drain(ctrl)
    counts = aowen.get_metrics()
    assert counts['active_sessions'] == 0
    assert counts['cards_aborted'] == int(stop)
    assert counts['cards_completed'] == int(not stop)
    assert counts['cards_created'] == 1 and not counts['cards_failed']


@pytest.mark.parametrize('exc', [RuntimeError, asyncio.CancelledError])
async def test_background_task_abort_closes_only_its_card(ctrl, exc):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    ctrl._client.send_card_to_chat.return_value = 'bg-card'
    source = SimpleNamespace(platform=SimpleNamespace(value='feishu'), chat_id='chat-A')

    async def run(runner, prompt, source, task_id):
        await drain(ctrl)
        ctrl.on_answer(message_id=task_id, text='partial task')
        raise exc('private detail')

    with pytest.raises(exc):
        await _wrap_run_background_task(run)(object(), 'task', source, 'bg')
    await drain(ctrl)
    assert ctrl._sess_get('A').state == 'streaming'
    assert ctrl._sess_get('bg').state == 'aborted'
    assert ctrl._sess_get('bg').unified_state is None
    assert aowen.get_metrics()['active_sessions'] == 1
    text = card_visible_text(ctrl._client.update_card.await_args.args[1])
    assert 'partial task' in text and 'private detail' not in text


@pytest.mark.parametrize('event_id', ['', 'A'])
async def test_direct_native_reply_without_model_is_delivered_once(ctrl, event_id):
    send = AsyncMock(return_value=SimpleNamespace(success=True))

    class Adapter:
        send_message = _wrap_feishu_adapter_send(send)

    async def handle(runner, event, source):
        await drain(ctrl)
        _msg_ctx.get()['event_message_id'] = event_id
        await Adapter().send_message(source.chat_id, 'direct reply')
        return 'direct reply'

    _patched_feishu_classes.add(Adapter)
    try:
        assert await invoke(handle) is None
    finally:
        _patched_feishu_classes.discard(Adapter)
    await drain(ctrl)
    send.assert_awaited_once()
    assert ctrl._sess_get('A').is_terminal_phase


async def test_cleaning_up_interrupted_source_blocks_late_callback(ctrl):
    ctrl.on_message_started(message_id='A', chat_id='chat', anchor_id='alias')
    await drain(ctrl)
    ctrl.on_message_started(message_id='B', chat_id='chat')
    await drain(ctrl)
    assert ctrl._interrupt_map == {'A': 'B'}
    assert aowen.get_metrics()['cards_created'] == 2
    assert aowen.get_metrics()['cards_aborted'] == 1
    ctrl._cleanup('alias')
    assert not ctrl._interrupt_map and not ctrl._sess_get('A')
    assert not ctrl.on_completed(message_id='A', answer='late')
    assert ctrl._sess_get('B').state == 'streaming'


async def test_failed_placeholder_allows_text_and_clears_active_count(ctrl):
    ctrl._client.reply_card.side_effect = OSError('offline')

    async def handle(runner, event, source):
        await drain(ctrl)
        return 'native fallback'

    assert await invoke(handle) == 'native fallback'
    assert aowen.get_metrics()['active_sessions'] == 0
    assert aowen.get_metrics()['cards_failed'] == 1


def test_unrelated_or_repeated_id_cannot_finish_another_operation():
    tracker = ToolUseTracker()
    tracker.record_start('read_file', 'a', call_id='a')
    tracker.record_end('read_file', call_id='b', is_error=True)
    tracker.record_end('read_file', call_id='b')
    assert [s['status'] for s in tracker.build_display_steps()] == ['running', 'error']


def test_failed_atomic_replace_preserves_bytes_and_removes_temp(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    original = b'model: original\r\n'
    path.write_bytes(original)
    monkeypatch.setattr(plugin, '_get_hermes_config_path', lambda: path)
    monkeypatch.setattr(plugin.os, 'replace', Mock(side_effect=OSError('disk full')))
    plugin._ensure_streaming_config()
    assert path.read_bytes() == original
    assert not list(tmp_path.glob('.hls-config-*'))
    assert next(tmp_path.glob('config.yaml.*.hermes-lark-streaming')).read_bytes() == original


@pytest.mark.parametrize('outcome', ['success', 'failed', 'cancelled'])
async def test_only_last_recursive_turn_owns_the_result(ctrl, monkeypatch, outcome):
    complete = Mock(wraps=hooks.on_message_completed)
    monkeypatch.setattr(hooks, 'on_message_completed', complete)
    if outcome == 'failed':
        def create(mid, card):
            if mid == 'C':
                raise OSError('offline')
            return 'card-' + mid
        ctrl._client.reply_card.side_effect = create

    async def model(runner, message, prompt, history, source, sid, **kwargs):
        await drain(ctrl)
        depth = kwargs['_interrupt_depth']
        if depth == 2:
            if outcome == 'cancelled':
                raise asyncio.CancelledError
            return {'final_response': 'terminal answer'}
        mid = 'BC'[depth]
        result = await wrapped(runner, mid, '', [], source, sid, event_message_id=mid, _interrupt_depth=depth+1)
        assert _msg_ctx.get()['message_id'] == message
        return dict(result)

    wrapped = _wrap_run_agent(model)

    async def handle(runner, event, source):
        result = await wrapped(runner, 'A', '', [], source, 'test-recursion', event_message_id='A')
        assert bool(result.get('already_sent')) == (outcome == 'success')
        return result['final_response']

    if outcome == 'cancelled':
        with pytest.raises(asyncio.CancelledError):
            await invoke(handle)
    else:
        assert await invoke(handle) == (None if outcome == 'success' else 'terminal answer')
        owners = [call.kwargs['message_id'] for call in complete.call_args_list if call.kwargs.get('answer')]
        assert owners == ['C']
    await drain(ctrl)
    assert _msg_ctx.get() is None and 'test-recursion' not in _session_contexts
    assert aowen.get_metrics()['active_sessions'] == 0
    assert ctrl._sess_get('A').state == ctrl._sess_get('B').state == 'aborted'
    assert ctrl._sess_get('C').state == {'success': 'completed', 'failed': 'creation_failed', 'cancelled': 'aborted'}[outcome]
    assert [c.args[0] for c in ctrl._client.update_card.await_args_list
            if 'terminal answer' in card_visible_text(c.args[1])] == (['card-C'] if outcome == 'success' else [])


@pytest.mark.parametrize('case', ['ok', 'streamed', 'reject', 'create_failed', 'notice', 'native_failed'])
async def test_background_adapter_only_result_survives_missing_return(ctrl, monkeypatch, case):
    ctrl._client.send_card_to_chat.return_value = 'card-bg'
    source = SimpleNamespace(platform=SimpleNamespace(value='feishu'), chat_id='chat-A')
    native = AsyncMock(return_value=SimpleNamespace(success=case != 'native_failed'))
    answer = 'Missing credentials' if case == 'notice' else 'background result'
    content = 'Task complete:\n' + answer if case == 'streamed' else answer

    class Adapter:
        send = _wrap_feishu_adapter_send(native)

    if case == 'reject':
        monkeypatch.setattr(hooks, 'on_message_completed', Mock(return_value=False))
    if case == 'create_failed':
        ctrl._client.send_card_to_chat.side_effect = OSError('offline')

    async def run(runner, prompt, source, task_id, event_message_id):
        if case != 'native_failed':
            await drain(ctrl)
        if case == 'streamed':
            ctrl.on_answer(message_id=task_id, text=answer)
        await Adapter().send(chat_id=source.chat_id, content=content, metadata={'thread_id': 't'})
        await drain(ctrl)
        # Hermes 1.1.2 sends through the adapter and returns None.

    _patched_feishu_classes.add(Adapter)
    try:
        await _wrap_run_background_task(run)(object(), 'task', source, 'bg', 'inbound')
    finally:
        _patched_feishu_classes.discard(Adapter)
    await drain(ctrl)
    if case in ('reject', 'create_failed', 'native_failed'):
        native.assert_awaited_once()
        assert native.await_args.args[2] == content
        assert native.await_args.kwargs['metadata'] == {'thread_id': 't'}
    else:
        native.assert_not_awaited()
    if case not in ('reject', 'create_failed'):
        text = card_visible_text(ctrl._client.update_card.await_args.args[1])
        assert text.count(answer) == 1 and 'Task complete:' not in text
    assert not aowen.get_metrics()['active_sessions']


def test_other_profile_reload_preserves_invalid_profile_and_cache(tmp_path):
    other = tmp_path / 'other'
    other.mkdir()
    a, b = Config(tmp_path), Config(other)
    paths = [tmp_path / 'config.yaml', other / 'config.yaml']
    for path, step in zip(paths, [1, 2], strict=True):
        path.write_text(f'hermes_lark_streaming: {{print_step: {step}, gateway_cards: false}}', encoding='utf8')
    assert (a.print_step, b.print_step) == (1, 2)
    assert not b.gateway_cards
    paths[1].write_text('hermes_lark_streaming: {print_step: bad}', encoding='utf8')
    paths[0].write_text('hermes_lark_streaming: {print_step: 4}', encoding='utf8')
    a.reload()
    b._reload_cache_at = 0
    assert (a.print_step, b.print_step) == (4, 2)
    assert a.gateway_cards and not b.gateway_cards


async def test_monitor_seal_repair_and_reset(ctrl, monkeypatch):
    monkeypatch.setattr(linear_mixin, '_INTERACTIVE_RECOVERY_DELAYS', (0,))
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    await drain(ctrl)
    ctrl._client.update_card.side_effect = [FeishuAPIError('rate limit', code=230020), None]
    assert ctrl.on_completed(message_id='A', answer='done')
    await drain(ctrl)
    counts = aowen.get_metrics()
    assert counts['cards_completed'] == 1 and not counts['cards_failed'] and not counts['active_sessions']
    ctrl.on_message_started(message_id='B', chat_id='chat-B', anchor_id='alias')
    await drain(ctrl)
    aowen._do_reset()
    assert aowen.get_metrics()['active_sessions'] == 1
    ctrl._sess_clear()
    assert not aowen.get_metrics()['active_sessions']


async def test_repair_across_monitor_reset_cannot_erase_new_failure(ctrl):
    ctrl.on_message_started(message_id='A', chat_id='chat-A')
    await drain(ctrl)
    session = ctrl._sess_get('A')
    session.state = 'creation_failed'
    aowen._do_reset()
    ctrl._client.reply_card.side_effect = OSError('offline')
    ctrl.on_message_started(message_id='B', chat_id='chat-B')
    await drain(ctrl)
    session.state = 'completed'
    assert aowen.get_metrics()['cards_failed'] == 1
