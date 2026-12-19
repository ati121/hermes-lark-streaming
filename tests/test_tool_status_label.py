"""正在调用 XXX 工具 — spinner label, Chinese tool names, and the panel fallback."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from hermes_lark_streaming.cardkit import (
    _LOADING_ELEMENT_ID,
    _loading_element,
    _loading_status_text,
    _tool_status_info,
    build_panel_header,
    _build_tool_step_title,
)
from hermes_lark_streaming.feishu import CARDKIT_SCHEMA_ERROR, FeishuAPIError
from hermes_lark_streaming.state.tooluse import (
    _DEFAULT_TOOL_EMOJI,
    _TOOL_SPECS,
    _humanize_tool_name,
    _resolve_tool_descriptor,
    _tool_display_names,
    _tool_emoji,
    ToolUseTracker,
)


def _row_text(row: dict) -> dict:
    """The label text object inside a status row (a fixed two-column layout)."""
    return row["columns"][1]["elements"][0]["text"]


def _row_icon(row: dict):
    """The brand icon of a status row, or None when the row carries no mark."""
    return row["columns"][1]["elements"][0].get("icon")


def _spinner_icon(row: dict) -> dict:
    """The animation icon of a status row (always the left column)."""
    return row["columns"][0]["elements"][0]["icon"]


class TestRealHermesToolNames:
    """Names observed in production on DXP4800 (agent.log)."""

    def test_terminal_is_the_most_common_tool(self) -> None:
        en, zh = _tool_display_names("terminal")
        assert (en, zh) == ("Terminal", "终端命令")

    def test_skill_view_and_manage_are_distinct(self) -> None:
        assert _tool_display_names("skill_view")[1] == "查看技能"
        assert _tool_display_names("skill_manage")[1] == "管理技能"

    def test_search_files_is_not_web_search(self) -> None:
        desc = _resolve_tool_descriptor("search_files")
        assert desc is not None
        assert desc["title_zh"] == "搜索文件"
        assert desc["icon"] == "doc-search_outlined"
        assert _resolve_tool_descriptor("web_search")["title_zh"] == "联网搜索"

    @pytest.mark.parametrize(
        ("name", "zh"),
        [
            ("read_file", "读取文件"),
            ("write_file", "写入文件"),
            ("patch", "修改文件"),
            ("memory", "Hermes · 内置记忆"),
            ("vision_analyze", "图像分析"),
            ("browser_exec", "浏览器执行"),
            ("delegate_task", "派发子任务"),
            ("execute_code", "执行代码"),
            ("todo", "待办清单"),
            ("clarify", "追问确认"),
            ("tool_search", "工具检索"),
        ],
    )
    def test_chinese_names(self, name: str, zh: str) -> None:
        assert _tool_display_names(name)[1] == zh
# Mirrors ``_HERMES_CORE_TOOLS`` in Hermes's ``toolsets.py`` — the shared core
# every messaging platform bundle carries (``hermes-feishu`` = core + feishu
# tools). Module level, not a class body, so the mutable default isn't a class
# attribute (ruff RUF012).
_HERMES_CORE_TOOL_NAMES: tuple[str, ...] = (
    "web_search", "web_extract", "terminal", "process_manage",
    "read_file", "write_file", "patch", "search_files",
    "vision_analyze", "image_generate",
    "skills_list", "skill_view", "skill_manage",
    "browser_navigate", "browser_snapshot", "browser_click",
    "browser_type", "browser_scroll", "browser_back",
    "browser_press", "browser_get_images", "browser_vision",
    "browser_console", "browser_cdp", "browser_dialog",
    "browser_vault_list", "browser_vault_unlock", "browser_vault_fill",
    "browser_vault_save_login", "browser_vault_enter_code",
    "browser_exec",
    "text_to_speech", "todo_list", "memory", "session_search",
    "clarify", "execute_code", "delegate_task", "cronjob_manage",
    "ha_list_entities", "ha_get_state", "ha_list_services", "ha_call_service",
    "kanban_show", "kanban_list", "kanban_complete", "kanban_block",
    "kanban_request_review", "kanban_request_changes", "kanban_heartbeat",
    "kanban_comment", "kanban_create", "kanban_link", "kanban_unblock",
    "kanban_attach", "kanban_attach_url", "kanban_attachments",
    "computer_use", "manage_connections",
)

# The five browser-vault tools the bare ``browser`` prefix alias used to
# swallow into a single "Browser" row.
_BROWSER_VAULT_TOOL_NAMES: tuple[str, ...] = (
    "browser_vault_list",
    "browser_vault_unlock",
    "browser_vault_fill",
    "browser_vault_save_login",
    "browser_vault_enter_code",
)

# Tool-name prefixes whose members must each carry a distinct emoji.
_EMOJI_FAMILY_PREFIXES: tuple[str, ...] = ("kanban_", "spotify_", "yb_")


class TestHermesCoreToolNamesHaveChineseLabels:
    """Every tool the gateway can run must have a Chinese name.

    The original table was written against older Hermes builds, so the live
    names (``todo_list``/``cronjob_manage``/``process_manage``) fell through to
    ``_humanize_tool_name`` and rendered English inside a zh_cn card. This is
    the guard that says so out loud when Hermes renames the next one.

    The list mirrors ``_HERMES_CORE_TOOLS`` in Hermes's ``toolsets.py`` — the
    shared core every messaging platform bundle carries
    (``hermes-feishu`` = core + feishu tools).
    """

    @pytest.mark.parametrize("name", _HERMES_CORE_TOOL_NAMES)
    def test_every_core_tool_has_a_chinese_name(self, name: str) -> None:
        en, zh = _tool_display_names(name)
        assert zh != en, f"{name} 没有中文名，卡片会显示英文 {en!r}"
        assert zh != name, f"{name} 退回了原始工具名"

    @pytest.mark.parametrize("name", _HERMES_CORE_TOOL_NAMES)
    def test_every_core_tool_has_an_emoji(self, name: str) -> None:
        assert _tool_emoji(name) != _DEFAULT_TOOL_EMOJI, (
            f"{name} 只有兜底 emoji，说明没配 _TOOL_EMOJI_BY_NAME"
        )
        # Also guards the handful that share a token whose fallback emoji is
        # itself _DEFAULT_TOOL_EMOJI (the six on setting-inter_outlined).
        assert _tool_emoji(name) != "🔧" or name == "setup_mcp", name


class TestBrowserVaultToolsAreDistinct:
    """Regression: the bare ``browser`` prefix alias swallowed these five.

    ``_TOOL_DESCRIPTORS`` matches aliases by prefix, so before the exact specs
    existed every ``browser_vault_*`` resolved to the legacy
    ``{"aliases": ["browser", ...], "title": "Browser"}`` entry — the card said
    "Browser" five times and never said which half of the flow ran.
    """

    NAMES = _BROWSER_VAULT_TOOL_NAMES

    def test_no_longer_collapses_to_bare_browser(self) -> None:
        for name in self.NAMES:
            en, zh = _tool_display_names(name)
            assert en != "Browser", name
            assert zh != "Browser", name

    def test_labels_are_all_different(self) -> None:
        labels = [_tool_display_names(n)[1] for n in self.NAMES]
        assert len(set(labels)) == len(labels), labels

    def test_emoji_are_all_different(self) -> None:
        marks = [_tool_emoji(n) for n in self.NAMES]
        assert len(set(marks)) == len(marks), marks

    def test_list_still_reads_as_a_vault_tool(self) -> None:
        assert _tool_display_names("browser_vault_list")[1] == "浏览器 · 凭据列表"


class TestNewToolEmojiAreUniqueWithinFamily:
    """Two rows in one family must never share a mark."""

    FAMILIES = _EMOJI_FAMILY_PREFIXES

    @pytest.mark.parametrize("family", sorted(FAMILIES))
    def test_no_repeats(self, family: str) -> None:
        names = [n for n in _TOOL_SPECS if n.startswith(family)]
        assert names, f"{family} 家族一个 spec 都没有"
        marks = [_tool_emoji(n) for n in names]
        dupes = {m for m in marks if marks.count(m) > 1}
        assert not dupes, f"{family} 家族内 emoji 重复: {sorted(dupes)}"


class TestNewToolLabelsAndEmoji:
    """Spot-check the names a card actually shows."""

    @pytest.mark.parametrize(
        ("name", "zh", "emoji"),
        [
            ("process_manage", "进程管理", "⚙️"),
            ("todo_list", "待办清单", "📋"),
            ("cronjob_manage", "定时任务", "⏰"),
            ("manage_connections", "管理连接账户", "🔌"),
            ("computer_use", "电脑操作", "🖱️"),
            ("browser_vault_unlock", "浏览器 · 解锁凭据", "🔓"),
            ("kanban_complete", "看板 · 完成任务", "✅"),
            ("kanban_attach_url", "看板 · 添加链接", "🌐"),
            ("spotify_playlists", "音乐 · 播放列表", "🎵"),
            ("discord_admin", "Discord · 服务器管理", "🛡️"),
            ("yb_send_sticker", "元宝 · 发送表情", "🎴"),
            ("desktop_project", "桌面项目", "📁"),
            ("xai_video_edit", "视频编辑", "✂️"),
            ("session_title", "会话标题", "🏷️"),
        ],
    )
    def test_label_and_mark(self, name: str, zh: str, emoji: str) -> None:
        assert _tool_display_names(name)[1] == zh
        assert _tool_emoji(name) == emoji


class TestProcessManageIsProcessesNotFlows:
    """``process_manage`` polls/kills background terminal processes.

    Its Hermes schema (``tools/process_registry.py``) is
    ``terminal(background=true)`` management — poll/wait/kill/log/write/
    submit/close/handoff. 「流程管理」 would read as workflow/approval flows,
    which it is not.
    """

    def test_named_after_processes(self) -> None:
        assert _tool_display_names("process_manage")[1] == "进程管理"

    def test_not_named_after_flows(self) -> None:
        assert "流程" not in _tool_display_names("process_manage")[1]


class TestHindsightMemoryTools:
    """Hindsight's three real tools, with the memory provider in each label."""

    def test_all_three_named_after_memory(self) -> None:
        assert _tool_display_names("hindsight_retain")[1] == "Hindsight · 记忆写入"
        assert _tool_display_names("hindsight_recall")[1] == "Hindsight · 记忆检索"
        assert _tool_display_names("hindsight_reflect")[1] == "Hindsight · 记忆反思"

    def test_all_three_present(self) -> None:
        for name in ("hindsight_retain", "hindsight_recall", "hindsight_reflect"):
            assert name in _TOOL_SPECS

    def test_operation_is_not_a_registered_tool(self) -> None:
        """The current plugin registers retain/recall/reflect only."""
        assert _resolve_tool_descriptor("hindsight_operation") is None


class TestMcpToolNames:
    def test_mcp_name_is_not_double_spaced(self) -> None:
        got = _humanize_tool_name("mcp__grok_search_rs__web_search")
        assert got == "grok search rs · web search"
        assert "  " not in got

    def test_mcp_falls_back_to_same_text_in_both_locales(self) -> None:
        en, zh = _tool_display_names("mcp__grok_search_rs__web_search")
        assert en == zh

    def test_magpie_image_mcp_uses_the_native_generation_label(self) -> None:
        name = "mcp__magpie_image__generate_image"
        assert _tool_display_names(name, args={"model": "group/gpt-image-2.5"}) == (
            "magpie · GPT · Generate image",
            "magpie · GPT · 生成图片",
        )
        assert _tool_emoji(name, args={"model": "group/gpt-image-2.5"}) == "🎨"
        assert _resolve_tool_descriptor(name)["no_result"] is True

    def test_magpie_image_model_family_comes_from_the_call(self) -> None:
        name = "mcp__magpie_image__generate_image"
        assert _tool_display_names(name, args={"model": "openai/gpt-image-1"})[1] == "magpie · GPT · 生成图片"
        assert _tool_display_names(name, args={"model": "lupi/flux-2"})[1] == "magpie · Flux · 生成图片"
        assert _tool_display_names(name, args={"model": "custom/unknown-drawer"})[1] == "magpie · 生成图片"

    def test_magpie_gpt_family_never_shows_the_full_model(self) -> None:
        name = "mcp__magpie_image__generate_image"
        for model in ("qkmss/gpt-image-2.5-sunburst", "lupi/gpt-image-2.5-sunburst", "openai/gpt-image-1"):
            title = _tool_display_names(name, args={"model": model})[1]
            assert title == "magpie · GPT · 生成图片"

    def test_magpie_omitted_model_falls_back_to_the_configured_default(self) -> None:
        name = "mcp__magpie_image__generate_image"
        assert _tool_display_names(name)[1] == "magpie · GPT · 生成图片"
        assert _tool_display_names(name, args={"prompt": "a cat"})[1] == "magpie · GPT · 生成图片"

    def test_magpie_short_server_name_is_covered(self) -> None:
        name = "mcp__magpie__generate_image"
        assert _tool_display_names(name)[1] == "magpie · GPT · 生成图片"
        assert _tool_emoji(name) == "🎨"

    def test_magpie_video_and_poll_rows_keep_the_generation_family(self) -> None:
        assert _tool_display_names("mcp__magpie_image__generate_video", args={"model": "MiniMax-H3"})[1] == (
            "magpie · MiniMax · 生成视频"
        )
        assert _tool_emoji("mcp__magpie_image__generate_video", args={"model": "MiniMax-H3"}) == "🎬"
        assert _tool_display_names("mcp__magpie_image__generation_result")[1] == "magpie · 等待生成结果"
        assert _tool_emoji("mcp__magpie_image__generation_result") == "🎨"

    def test_magpie_generation_stays_on_the_status_row_next_to_a_side_tool(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("mcp__magpie_image__generate_image", args={"model": "group/gpt-image-2.5"})
        tracker.record_start("read_file")
        assert tracker.status_tool_emoji == "🎨"
        assert tracker.status_tool_names[1] == "magpie · GPT · 生成图片"

    def test_magpie_pending_answer_is_not_success(self) -> None:
        name = "mcp__magpie_image__generate_image"
        tracker = ToolUseTracker()
        tracker.record_start(name, args={"prompt": "a cat"})
        tracker.record_end(
            name,
            output='{"result": "The image is still being made (20 s so far; it can take a few minutes). "'
            'It goes on without this call.", "_meta": {"usemagpie.ai/pending": "img_1"}}',
        )
        row = tracker.build_display_steps()[0]
        assert row["status"] == "pending"
        assert _tool_status_info(row["status"]) == "orange-300"
        assert row["title_zh"] == "magpie · GPT · 生成图片"
        assert "(" not in row["title_zh"]
        assert "qkmss" not in row["title_zh"]

    def test_magpie_pending_generation_keeps_the_status_row(self) -> None:
        name = "mcp__magpie_image__generate_image"
        tracker = ToolUseTracker()
        tracker.record_start(name, args={"prompt": "a cat"})
        tracker.record_end(name, output='{"result": "The image is still being made", "_meta": {"usemagpie.ai/pending": "img_1"}}')
        tracker.record_start("read_file")
        assert tracker.status_tool_emoji == "🎨"
        assert tracker.status_tool_names[1].startswith("magpie · GPT · 生成图片")

    def test_magpie_generation_result_pending_then_success(self) -> None:
        name = "mcp__magpie_image__generation_result"
        tracker = ToolUseTracker()
        tracker.record_start(name, args={"id": "img_1"})
        tracker.record_end(
            name,
            output='{"result": "The image is still being made", "_meta": {"usemagpie.ai/pending": "img_1"}}',
        )
        assert tracker.build_display_steps()[0]["status"] == "pending"

        tracker.record_start(name, args={"id": "img_1"})
        tracker.record_end(
            name,
            output='{"result": "Generated with qkmss/gpt-image-2.5-sunburst. ... '
            'MEDIA:/opt/data/x.png", "_meta": {"usemagpie.ai/files": [{"url": "http://x/x.png"}]}}',
        )
        row = tracker.build_display_steps()[-1]
        assert row["status"] == "success"
        assert row["title_zh"] == "magpie · 等待生成结果"
        assert "(" not in row["title_zh"]
        assert "qkmss" not in row["title_zh"]


class TestLegacyAliasFallbackStillWorks:
    """The old alias table must keep resolving names not in the exact specs."""

    def test_bare_read_still_resolves(self) -> None:
        assert _resolve_tool_descriptor("read")["title"] == "Read"

    def test_dashed_web_search_normalizes(self) -> None:
        assert _resolve_tool_descriptor("web-search")["title"] == "Search"

    def test_unknown_returns_none(self) -> None:
        assert _resolve_tool_descriptor("nonexistent_tool_xyz") is None

    def test_unknown_name_humanized_in_both_locales(self) -> None:
        en, zh = _tool_display_names("some_future_tool")
        assert en == zh == "Some future tool"


class TestToolEmoji:
    """Every tool must resolve to an emoji — the row's shape depends on it."""

    def test_every_icon_token_is_mapped(self) -> None:
        """Guard: a new tool bringing a new icon token must not slip through.

        Emoji resolution keys off the icon token so one entry covers a whole
        family. That only holds while every token in use has a mapping — this
        test is what says so out loud when someone adds the next one.
        """
        from hermes_lark_streaming.state.tooluse import (
            _TOOL_DESCRIPTORS,
            _TOOL_EMOJI_BY_ICON,
        )

        tokens = {spec[2] for spec in _TOOL_SPECS.values()}
        tokens |= {d["icon"] for d in _TOOL_DESCRIPTORS if d.get("icon")}
        missing = tokens - set(_TOOL_EMOJI_BY_ICON)
        assert not missing, f"这些 icon token 还没配 emoji: {sorted(missing)}"

    def test_every_spec_resolves(self) -> None:
        for name in _TOOL_SPECS:
            assert _tool_emoji(name), name

    @pytest.mark.parametrize(
        ("name", "emoji"),
        [
            ("terminal", "🖥️"),
            ("read_file", "📄"),
            ("write_file", "✏️"),
            ("web_search", "🔍"),
            ("delegate_task", "🤖"),
            # by-name overrides where the shared icon token is too coarse
            ("hindsight_recall", "👁️"),   # time_outlined, shared with cron
            ("cronjob", "⏰"),
            ("image_generate", "🎨"),     # report_outlined, shared with video
            ("video_generate", "🎬"),
        ],
    )
    def test_specific_mappings(self, name: str, emoji: str) -> None:
        assert _tool_emoji(name) == emoji

    def test_unmapped_tools_fall_back(self) -> None:
        """MCP and future tools have no descriptor — they still get a mark."""
        assert _tool_emoji("mcp__grok_search_rs__web_search") == _DEFAULT_TOOL_EMOJI
        assert _tool_emoji("nonexistent_tool_xyz") == _DEFAULT_TOOL_EMOJI
        assert _tool_emoji(None) == _DEFAULT_TOOL_EMOJI

    def test_tracker_reports_emoji_alongside_names(self) -> None:
        t = ToolUseTracker()
        assert t.last_tool_emoji is None
        t.record_start("terminal")
        assert t.last_tool_emoji == "🖥️"
        t.record_end("terminal", output="ok")
        assert t.last_tool_emoji == "🖥️", "sticky, same as last_tool_names"
        t.record_start("read_file")
        assert t.last_tool_emoji == "📄"


class TestLastToolNames:
    """Sticky by design — a fast tool must not blank the label on completion."""

    def test_none_when_no_tools(self) -> None:
        assert ToolUseTracker().last_tool_names is None

    def test_reports_running_tool(self) -> None:
        t = ToolUseTracker()
        t.record_start("terminal", "ls -la")
        assert t.last_tool_names == ("Browse directory", "浏览目录")

    def test_persists_after_completion(self) -> None:
        """A 1s terminal call used to blink and vanish; now it stays put."""
        t = ToolUseTracker()
        t.record_start("terminal")
        t.record_end("terminal", output="ok")
        assert t.last_tool_names == ("Terminal", "终端命令")

    def test_switches_to_next_tool(self) -> None:
        t = ToolUseTracker()
        t.record_start("terminal")
        t.record_end("terminal", output="ok")
        t.record_start("read_file")
        assert t.last_tool_names == ("Read", "读取文件")

    def test_reports_latest_of_several_running(self) -> None:
        t = ToolUseTracker()
        t.record_start("terminal")
        t.record_start("read_file")
        assert t.last_tool_names == ("Read", "读取文件")


class TestStatusRowKeepsGenerationLabel:
    """状态行 ≠ 最近一步：生图运行期间不被同批次旁路工具顶掉.

    CC ca (2026-10-11) batched ``tool_call(image_generate)`` with
    ``read_file("/AI/00-归档规则.md")``. The side tool is recorded after the
    generation step, so the spinner row read 📄 读取文件 for the whole 63 s
    render while the panel already held the 🎨 GPT · 生成图片 row.
    """

    def test_batched_read_file_does_not_steal_the_label(self) -> None:
        t = ToolUseTracker()
        t.record_start("tool_call", '{"calls": [{"name": "image_generate"}]}')
        t.record_start("image_generate", "a cat", {"model": "gpt-image-2.5"})
        t.record_start("read_file", "/AI/00-归档规则.md")
        assert t.status_tool_names == ("GPT · Generate image", "GPT · 生成图片")
        assert t.status_tool_emoji == "🎨"
        # The newest step still owns the panel/sticky view.
        assert t.last_tool_names == ("Read", "读取文件")
        row = _loading_status_text(t.status_tool_names, emoji=t.status_tool_emoji)
        assert row["i18n_content"]["zh_cn"] == "🎨 GPT · 生成图片"

    def test_terminal_image_script_keeps_the_label(self) -> None:
        """A script row aliased to the GPT family counts as generation too."""
        t = ToolUseTracker()
        t.record_start("terminal", 'python3 /workspace/scripts/gpt_image_gen.py "a cat"')
        t.record_start("read_file", "notes.md")
        assert t.status_tool_names == ("GPT · Generate image", "GPT · 生成图片")
        assert t.status_tool_emoji == "🎨"

    def test_video_generation_keeps_the_label(self) -> None:
        t = ToolUseTracker()
        t.record_start("video_generate", "a clip")
        t.record_start("read_file", "notes.md")
        assert t.status_tool_names == ("Generate video", "生成视频")
        assert t.status_tool_emoji == "🎬"

    def test_label_released_once_the_generation_finishes(self) -> None:
        """The row follows later work; it must not pin the card to the render."""
        t = ToolUseTracker()
        t.record_start("image_generate", "a cat", {"model": "gpt-image-2.5"})
        t.record_start("read_file", "notes.md")
        t.record_end("image_generate", output="ok")
        assert t.status_tool_names == ("Read", "读取文件")
        assert [s["name"] for s in t.build_display_steps()] == ["image_generate", "read_file"]

    def test_without_generation_the_newest_step_still_wins(self) -> None:
        t = ToolUseTracker()
        t.record_start("terminal", "ls -la")
        t.record_start("read_file", "notes.md")
        assert t.status_tool_names == t.last_tool_names == ("Read", "读取文件")
        assert t.status_tool_emoji == t.last_tool_emoji == "📄"

    def test_none_when_no_tools(self) -> None:
        t = ToolUseTracker()
        assert t.status_tool_names is None
        assert t.status_tool_emoji is None

    def test_passive_records_never_own_the_row(self) -> None:
        t = ToolUseTracker()
        t.record_memory_retrieval(120.0, "completed")
        assert t.status_tool_names is None
        t.record_start("image_generate", "a cat", {"model": "gpt-image-2.5"})
        assert t.status_tool_names == ("GPT · Generate image", "GPT · 生成图片")


class TestLoadingStatusText:
    def test_blank_when_no_label(self) -> None:
        text = _loading_status_text(None)
        assert text == {"tag": "plain_text", "content": " "}

    def test_tag_never_changes(self) -> None:
        """Feishu rejects a changed tag on partial update — both forms must match."""
        assert _loading_status_text(None)["tag"] == _loading_status_text(("Terminal", "终端命令"))["tag"]

    def test_chinese_rendering(self) -> None:
        """Only the emoji and name belong in the text, with no layout padding."""
        text = _loading_status_text(("Terminal", "终端命令"), emoji="🖥️")
        assert text["i18n_content"]["zh_cn"] == "🖥️ 终端命令"
        assert text["i18n_content"]["en_us"] == "🖥️ Terminal"
        assert "正在调用" not in text["i18n_content"]["zh_cn"]
        assert "Calling" not in text["i18n_content"]["en_us"]

    def test_renders_without_emoji(self) -> None:
        """An unmapped tool still renders — emoji is decoration, not structure."""
        text = _loading_status_text(("Mystery", "神秘工具"))
        assert text["i18n_content"]["zh_cn"] == "神秘工具"

    def test_label_lands_in_the_spinner_row(self) -> None:
        el = _loading_element(("Read", "读取文件"), emoji="📄")
        assert el["element_id"] == _LOADING_ELEMENT_ID
        assert _spinner_icon(el)["tag"] == "custom_icon"  # the three dots
        assert _row_text(el)["i18n_content"]["zh_cn"] == "📄 读取文件"

    @pytest.mark.parametrize("brand", [None, "github"])
    def test_spinner_spacing_is_independent_of_text_and_brand(self, brand) -> None:
        row = _loading_element(("GitHub", "GitHub"), emoji="🐙", brand=brand)
        assert row["horizontal_spacing"] == "4px"
        assert all(col["vertical_align"] == "center" for col in row["columns"])
        assert "margin" not in row["columns"][1]["elements"][0]
        assert _row_text(row)["content"] == ("GitHub" if brand else "🐙 GitHub")

    def test_spinner_row_adds_no_elements(self) -> None:
        from hermes_lark_streaming.cardkit.elements import _count_tag_objects

        assert _count_tag_objects(_loading_element()) == _count_tag_objects(
            _loading_element(("Read", "读取文件")),
        )


class TestLabelReachedFromRealFlush:
    """Regression: the label call must survive the flush's early returns.

    The first round of unit tests invoked _sync_loading_label directly, so they
    passed while the real flush never reached it — on Feishu the spinner stayed
    blank. These drive _do_unified_flush instead.
    """

    def _session_and_ctrl(self):
        from hermes_lark_streaming.controller.linear_mixin import UnifiedControllerMixin
        from hermes_lark_streaming.state.linear import UnifiedLinearState
        from hermes_lark_streaming.state.session import CardSession
        from hermes_lark_streaming.state.phase import CardPhase

        loop = asyncio.new_event_loop()
        session = CardSession("om_test123456", "oc_test123456", loop)
        session.card_id = "card_777"
        session.state = CardPhase.STREAMING
        session.linear = True
        session.interactive_mode = False
        session.unified_state = UnifiedLinearState()
        session.existing_elements = {_LOADING_ELEMENT_ID}
        session.flush.set_card_message_ready(True)

        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        client.cardkit_stream_element = AsyncMock()

        cfg = MagicMock()
        cfg.show_reasoning = False
        cfg.streaming_panel_expanded = False
        cfg.max_tool_steps = 20
        cfg.max_reasoning_rounds = 20

        ctrl = UnifiedControllerMixin()
        ctrl._client = client
        ctrl._cfg = cfg
        return session, ctrl, client, loop

    def _label_updates(self, client) -> list[dict]:
        found = []
        for call in client.cardkit_batch_update.await_args_list:
            for action in call.args[1]:
                if (
                    action.get("action") == "partial_update_element"
                    and action["params"].get("element_id") == _LOADING_ELEMENT_ID
                ):
                    found.append(action["params"]["partial_element"])
        return found

    def test_grouped_directory_preview_keeps_only_target_on_flush(self) -> None:
        session, ctrl, client, loop = self._session_and_ctrl()
        try:
            session.tool_use.record_start("terminal", "ls -la AI + 2 commands")
            session.unified_state.on_tool_event(is_new_tool=True)
            loop.run_until_complete(ctrl._do_unified_flush(session))
        finally:
            loop.close()
        row = self._label_updates(client)[-1]
        assert _row_text(row)["i18n_content"]["zh_cn"] == "📂 浏览目录 · AI"
        assert row["horizontal_spacing"] == _loading_element()["horizontal_spacing"] == "4px"
        assert row["margin"] == "0px 0px 0px 8px"

    def test_label_pushed_on_first_tool_event(self) -> None:
        """This is the case that shipped broken: panel gets built, label didn't."""
        session, ctrl, client, loop = self._session_and_ctrl()
        try:
            session.tool_use.record_start("terminal", "curl wttr.in")
            session.unified_state.on_tool_event(is_new_tool=True)
            loop.run_until_complete(ctrl._do_unified_flush(session))
        finally:
            loop.close()

        updates = self._label_updates(client)
        assert updates, "spinner label was never sent during a real flush"
        assert "HTTP 请求" in _row_text(updates[-1])["i18n_content"]["zh_cn"]

    def test_label_stays_after_a_fast_tool_finishes(self) -> None:
        """The 1s terminal call that blinked and vanished on Feishu."""
        session, ctrl, client, loop = self._session_and_ctrl()
        try:
            session.tool_use.record_start("terminal")
            session.unified_state.on_tool_event(is_new_tool=True)
            loop.run_until_complete(ctrl._do_unified_flush(session))
            session.tool_use.record_end("terminal", output="ok")
            session.unified_state.on_tool_event(is_new_tool=False)
            loop.run_until_complete(ctrl._do_unified_flush(session))
        finally:
            loop.close()

        updates = self._label_updates(client)
        assert updates, "label was never sent"
        assert "终端命令" in _row_text(updates[-1])["i18n_content"]["zh_cn"]
        blanks = [u for u in updates if _row_text(u).get("content") == " "]
        assert not blanks, "label must not blank out when a tool completes"

    def test_label_rotates_to_the_next_tool(self) -> None:
        session, ctrl, client, loop = self._session_and_ctrl()
        try:
            session.tool_use.record_start("terminal")
            session.unified_state.on_tool_event(is_new_tool=True)
            loop.run_until_complete(ctrl._do_unified_flush(session))
            session.tool_use.record_end("terminal", output="ok")
            session.tool_use.record_start("read_file")
            session.unified_state.on_tool_event(is_new_tool=True)
            loop.run_until_complete(ctrl._do_unified_flush(session))
        finally:
            loop.close()

        zh = [_row_text(u)["i18n_content"]["zh_cn"] for u in self._label_updates(client)]
        assert "终端命令" in zh[0]
        assert "读取文件" in zh[-1]

    def test_label_survives_answer_only_flush(self) -> None:
        session, ctrl, client, loop = self._session_and_ctrl()
        try:
            session.tool_use.record_start("read_file", "SOUL.md")
            session.unified_state.on_tool_event(is_new_tool=True)
            session.unified_state.on_answer_delta("正在查看")
            loop.run_until_complete(ctrl._do_unified_flush(session))
        finally:
            loop.close()

        updates = self._label_updates(client)
        assert updates, "label lost when an answer delta shares the flush"
        assert "读取文件" in _row_text(updates[-1])["i18n_content"]["zh_cn"]


class TestFooterStatusIcons:
    """Leading dot on the footer status: 🟢 done / 🛑 /stop / 🔴 error."""

    def _footer(self, **kwargs) -> tuple[str, str]:
        from hermes_lark_streaming.cardkit.elements import _build_footer_elements

        el = _build_footer_elements({"duration": 12.5}, **kwargs)[1]
        return el["content"], el["i18n_content"]["zh_cn"]

    def test_completed_is_green(self) -> None:
        en, zh = self._footer()
        assert zh.startswith("🟢 已完成")
        assert en.startswith("🟢 Completed")

    def test_stopped_is_stop_sign(self) -> None:
        en, zh = self._footer(is_aborted=True)
        assert zh.startswith("🛑 已停止")
        assert en.startswith("🛑 Stopped")

    def test_error_is_red(self) -> None:
        en, zh = self._footer(is_error=True)
        assert "🔴 出错" in zh
        assert "🔴 Error" in en
        assert "color='red'" in en  # red font kept on top of the dot

    def test_icons_are_distinct(self) -> None:
        icons = {self._footer()[1][0], self._footer(is_aborted=True)[1][0], self._footer(is_error=True)[1][:2]}
        assert len(icons) == 3


class TestPanelHeaderFallback:
    def test_no_active_tool_leaves_title_unchanged(self) -> None:
        header = build_panel_header(reasoning_rounds=[], tool_steps=[{"name": "terminal"}])
        assert "正在调用" not in header["title"]["i18n_content"]["zh_cn"]

    def test_active_tool_appended_to_title(self) -> None:
        header = build_panel_header(
            reasoning_rounds=[],
            tool_steps=[{"name": "terminal"}],
            active_tool=("Terminal", "终端命令"),
        )
        assert header["title"]["i18n_content"]["zh_cn"].endswith("正在调用 终端命令")

    def test_panel_shows_compact_tool_total_without_reasoning(self) -> None:
        """The panel shows tool/request minutes, not reasoning duration."""
        from hermes_lark_streaming.state.linear import ReasoningRound

        round_ = ReasoningRound(index=1, text="think")
        round_.elapsed_ms = 33 * 60 * 1000 + 23 * 1000
        header = build_panel_header(
            reasoning_rounds=[round_],
            tool_steps=[{"name": "terminal"}],
            tool_elapsed_ms=46 * 60 * 1000 + 50 * 1000,
        )

        title = header["title"]["i18n_content"]["zh_cn"]
        assert "46m 50s" in title
        assert "1h" not in title

    def test_authoritative_total_elapsed_wins_for_final_card(self) -> None:
        from hermes_lark_streaming.state.linear import ReasoningRound

        round_ = ReasoningRound(index=1, text="think")
        round_.elapsed_ms = 33 * 60 * 1000
        header = build_panel_header(
            reasoning_rounds=[round_],
            tool_steps=[{"name": "terminal"}],
            tool_elapsed_ms=46 * 60 * 1000,
            total_elapsed_ms=46 * 60 * 1000 + 50 * 1000,
        )

        assert "46m 50s" in header["title"]["i18n_content"]["zh_cn"]

    def test_panel_omits_subsecond_zero_elapsed(self) -> None:
        header = build_panel_header(
            reasoning_rounds=[],
            tool_steps=[{"name": "terminal"}],
            tool_elapsed_ms=150,
        )
        title = header["title"]["i18n_content"]["zh_cn"]
        assert "0s" not in title
        assert "1 个工具" in title

    def test_panel_shows_elapsed_once_one_second_passes(self) -> None:
        header = build_panel_header(
            reasoning_rounds=[],
            tool_steps=[{"name": "terminal"}],
            tool_elapsed_ms=1000,
        )
        assert "1s" in header["title"]["i18n_content"]["zh_cn"]


class TestLongRunningToolHeartbeat:
    """Low-frequency panel clock refresh while a tool stays running."""

    def test_heartbeat_arms_ticks_respects_cooldown_and_cancels(self, monkeypatch) -> None:
        import time as _time
        from unittest.mock import patch

        from hermes_lark_streaming.controller import CardSession, StreamCardController
        from hermes_lark_streaming.controller import linear_mixin
        from hermes_lark_streaming.controller.mixin import STREAMING
        from hermes_lark_streaming.state.linear import UnifiedLinearState

        async def scenario() -> None:
            loop = asyncio.get_running_loop()
            monkeypatch.setattr(linear_mixin, "_TOOL_HEARTBEAT_INTERVAL_SEC", 0.02)

            ctrl = StreamCardController()
            ctrl._cfg._raw = {
                "hermes_lark_streaming": {"enabled": True},
                "feishu": {"app_id": "app", "app_secret": "secret"},
            }
            ctrl._initialized = True
            session = CardSession("msg_hb_1", "chat_1", loop)
            session.linear = True
            session.interactive_mode = True
            session.unified_state = UnifiedLinearState()
            session.state = STREAMING
            session.card_id = "im:card_hb"
            session.card_msg_id = "card_hb"
            session.flush.set_card_message_ready(True)
            ctrl._sess_put(session.message_id, session)

            try:
                with patch.object(ctrl, "_schedule_linear_flush") as schedule_flush:
                    ctrl.on_tool_update(
                        message_id=session.message_id,
                        tool_name="terminal",
                        status="running",
                        detail="python3 long.py",
                    )
                    assert session._tool_heartbeat_handle is not None
                    assert schedule_flush.call_count == 1

                    # Pretend 15s elapsed and reset dirty flag as if initial flush succeeded.
                    session.unified_state.panel_dirty = False
                    session.tool_use._session.started_at = _time.time() - 15.0

                    await asyncio.sleep(0.035)
                    assert session.unified_state.panel_dirty is True
                    assert schedule_flush.call_count >= 2
                    assert session._tool_heartbeat_handle is not None

                    # Active rate-limit cooldown must pause heartbeat flushes.
                    schedule_flush.reset_mock()
                    session.unified_state.panel_dirty = False
                    session.flush.set_cooldown(10.0)
                    await asyncio.sleep(0.035)
                    assert session.unified_state.panel_dirty is False
                    assert schedule_flush.call_count == 0
                    assert session._tool_heartbeat_handle is not None

                    # Ending the tool cancels the heartbeat cleanly.
                    ctrl.on_tool_update(
                        message_id=session.message_id,
                        tool_name="terminal",
                        status="completed",
                        detail="done",
                    )
                    assert session._tool_heartbeat_handle is None
            finally:
                ctrl._sess_clear()

        asyncio.run(scenario())


def _make_session(**kwargs):
    session = MagicMock()
    session.interactive_mode = False
    session.card_id = "card_abc123456789"
    session.existing_elements = {_LOADING_ELEMENT_ID}
    session._streaming_closed = False
    session._loading_label = None
    session._loading_label_supported = True
    session._loading_status_key = None
    session._loading_brand = None
    session.sequence = 1
    session.text_sizes = {}
    session.tool_use = ToolUseTracker()
    session.unified_state = MagicMock()
    session.unified_state.panel_visible = True
    for k, v in kwargs.items():
        setattr(session, k, v)
    return session


class TestSyncLoadingLabel:
    """The label update is sent alone so a rejection can't poison the panel batch."""

    def _ctrl(self, client):
        from hermes_lark_streaming.controller.linear_mixin import UnifiedControllerMixin

        ctrl = UnifiedControllerMixin()
        ctrl._client = client
        return ctrl

    def test_pushes_running_tool(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session()
        session.tool_use.record_start("terminal")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        client.cardkit_batch_update.assert_awaited_once()
        actions = client.cardkit_batch_update.await_args.args[1]
        assert len(actions) == 1, "label must travel alone, not batched with panel actions"
        assert actions[0]["action"] == "partial_update_element"
        assert actions[0]["params"]["element_id"] == _LOADING_ELEMENT_ID
        partial = actions[0]["params"]["partial_element"]
        # CardKit partial_update_element forbids top-level tag (error 300312)
        # and treats element_id as a rename.
        assert "tag" not in partial
        assert "element_id" not in partial
        assert "columns" in partial
        assert "终端命令" in _row_text(partial)["i18n_content"]["zh_cn"]
        assert session._loading_label == ("Terminal", "终端命令")

    def test_skips_when_unchanged(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session(_loading_label=("Terminal", "终端命令"))
        session.tool_use.record_start("terminal")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))
        client.cardkit_batch_update.assert_not_awaited()

    def test_no_update_when_tool_finishes(self) -> None:
        """Completion is not a change — the label stays until the next tool."""
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session(_loading_label=("Terminal", "终端命令"))
        session.tool_use.record_start("terminal")
        session.tool_use.record_end("terminal", output="ok")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        client.cardkit_batch_update.assert_not_awaited()
        assert session._loading_label == ("Terminal", "终端命令")

    def test_updates_when_next_tool_starts(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session(_loading_label=("Terminal", "终端命令"))
        session.tool_use.record_start("terminal")
        session.tool_use.record_end("terminal", output="ok")
        session.tool_use.record_start("read_file")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        partial = client.cardkit_batch_update.await_args.args[1][0]["params"]["partial_element"]
        assert "读取文件" in _row_text(partial)["i18n_content"]["zh_cn"]

    def test_github_spinner_uses_the_mark_not_the_emoji(self) -> None:
        """The spinner keeps its animation; the mark lives on the tool row.

        Regression: `brand` was only passed by the whole-card render, so the
        partial update sent the emoji alone. Passing the mark through instead
        would have been worse — Feishu's ``div.icon`` is one object, so the
        brand image would *replace* the loading animation. The spinner now
        always keeps the animation and simply drops its emoji when the panel
        row below already shows the real mark.
        """
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session()
        session.tool_use.record_start("terminal", "gh pr list")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        partial = client.cardkit_batch_update.await_args.args[1][0]["params"]["partial_element"]
        assert _spinner_icon(partial)["img_key"] == "img_v3_02vb_496bec09-4b43-4773-ad6b-0cdd103cd2bg"
        assert "🐙" not in _row_text(partial)["i18n_content"]["zh_cn"]
        assert session._loading_brand == "github"

    def test_github_brand_change_is_pushed_even_with_the_same_label(self) -> None:
        """A tool switch that only changes the brand is still a visible change."""
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session()
        session.tool_use.record_start("terminal", "gh pr list")
        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        client.cardkit_batch_update.reset_mock()
        session.tool_use.record_end("terminal", output="ok")
        session.tool_use.record_start("terminal", "ls")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        client.cardkit_batch_update.assert_awaited_once()
        partial = client.cardkit_batch_update.await_args.args[1][0]["params"]["partial_element"]
        # Same animation either way; what changed is that the plain row now
        # carries its own emoji again.
        assert _spinner_icon(partial)["img_key"] == "img_v3_02vb_496bec09-4b43-4773-ad6b-0cdd103cd2bg"
        assert "📂 浏览目录" in _row_text(partial)["i18n_content"]["zh_cn"]
        assert session._loading_brand is None

    def test_skips_after_loading_element_deleted(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session(existing_elements=set())
        session.tool_use.record_start("terminal")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))
        client.cardkit_batch_update.assert_not_awaited()

    def test_skips_in_interactive_mode(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock()
        session = _make_session(interactive_mode=True)
        session.tool_use.record_start("terminal")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))
        client.cardkit_batch_update.assert_not_awaited()

    def test_schema_error_disables_and_switches_to_header(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock(
            side_effect=FeishuAPIError("unknown property text", CARDKIT_SCHEMA_ERROR),
        )
        session = _make_session()
        session.tool_use.record_start("terminal")
        ctrl = self._ctrl(client)

        asyncio.run(ctrl._sync_loading_label(session))

        assert session._loading_label_supported is False
        assert session.unified_state.panel_dirty is True
        assert ctrl._active_tool_for_header(session) == ("Terminal", "终端命令")

        # And it stops retrying on later flushes.
        client.cardkit_batch_update.reset_mock()
        asyncio.run(ctrl._sync_loading_label(session))
        client.cardkit_batch_update.assert_not_awaited()

    def test_header_stays_empty_while_label_works(self) -> None:
        session = _make_session()
        session.tool_use.record_start("terminal")
        assert self._ctrl(MagicMock())._active_tool_for_header(session) is None

    def test_transient_error_keeps_feature_enabled(self) -> None:
        client = MagicMock()
        client.cardkit_batch_update = AsyncMock(
            side_effect=FeishuAPIError("rate limited", 99991400),
        )
        session = _make_session()
        session.tool_use.record_start("terminal")

        asyncio.run(self._ctrl(client)._sync_loading_label(session))

        assert session._loading_label_supported is True
        assert session._loading_label is None  # not recorded, so it retries


class TestToolStepTitleRendersEmoji:
    """The panel step row must show a coloured emoji, not a grey icon token.

    Feishu's ``standard_icon`` tokens are monochrome line art, so a div built
    from one renders grey whatever token is picked — that is why five
    ``browser_vault_*`` rows all looked like the same grey padlock. The emoji
    now rides in the text instead, and sits *outside* the bold run because
    Feishu drops a bold span that mixes emoji into it.
    """

    def _title(self, **overrides):
        step = {
            "name": "process_manage",
            "title": "Manage processes",
            "title_zh": "进程管理",
            "status": "running",
            "emoji": "⚙️",
        }
        step.update(overrides)
        return _build_tool_step_title(step, text_sizes=None)

    def test_no_standard_icon_slot(self) -> None:
        el = self._title()
        assert "icon" not in el, "灰白线稿方块应已移除"

    def test_emoji_leads_the_text(self) -> None:
        el = self._title()
        assert el["text"]["content"].startswith("⚙️ ")

    def test_emoji_sits_outside_the_bold_run(self) -> None:
        el = self._title()
        content = el["text"]["content"]
        assert "**⚙️" not in content, "emoji 不能在粗体内，飞书会丢样式"
        # The mark leads, then the colour span opens, and only inside it does
        # the bold run start.
        assert content.startswith("⚙️ <font")
        assert ">**" in content
    def test_both_locales_carry_the_emoji(self) -> None:
        el = self._title()
        i18n = el["text"]["i18n_content"]
        assert i18n["zh_cn"].startswith("⚙️ ")
        assert i18n["en_us"].startswith("⚙️ ")
        assert "**进程管理**" in i18n["zh_cn"]
        assert "**Manage processes**" in i18n["en_us"]

    def test_missing_emoji_still_renders_a_title(self) -> None:
        """Older callers pass no emoji — the row must not grow a stray space."""
        el = self._title(emoji="")
        assert el["text"]["content"].startswith("<font")

    def test_status_colour_is_preserved(self) -> None:
        running = self._title(status="running")
        success = self._title(status="success")
        assert running["text"]["content"] != success["text"]["content"]
        assert "orange-300" in running["text"]["content"]


class TestTerminalProgramAliases:
    """老大 2026-09-21：自装的 CLI 经 terminal 跑，按程序本身显示（🔍 smart-search）而不是 🖥️ 终端命令."""

    @pytest.mark.parametrize("command", [
        "smart-search search 'deepseek v4.1'",
        "cd /tmp && /usr/local/bin/smart-search search x",
        "FOO=1 sudo smart-search search q",
        "Smart-Search search q",
    ])
    def test_listed_program_gets_own_name_and_emoji(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("smart-search", "smart-search")
        assert _tool_emoji("terminal", command) == "🔍"

    def test_search_term_is_not_a_program(self) -> None:
        assert _tool_display_names("terminal", "grep smart-search notes.txt")[1] == "搜索内容 · notes.txt"

    @pytest.mark.parametrize("command", [
        "echo hi | smart-search-helper x",   # 名字不完全匹配
        "",
    ])
    def test_other_commands_stay_terminal(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("Terminal", "终端命令")
        assert _tool_emoji("terminal", command) == "🖥️"

    def test_alias_only_applies_to_terminal(self) -> None:
        assert _tool_display_names("read_file", "smart-search search x") == ("Read", "读取文件")

    def test_display_step_drops_program_from_detail(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "smart-search search 'deepseek v4.1'")
        tracker.record_end("terminal", output="ok")
        step = tracker.build_display_steps()[0]
        assert step["title"].startswith("smart-search")
        assert step["title_zh"].startswith("smart-search")
        assert step["emoji"] == "🔍"
        assert step["detail"] == "search 'deepseek v4.1'"

    def test_spinner_label_follows_alias(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "smart-search search q")
        assert tracker.last_tool_names == ("smart-search", "smart-search")
        assert tracker.last_tool_emoji == "🔍"
        tracker.record_start("terminal", "ls -la")
        assert tracker.last_tool_names == ("Browse directory", "浏览目录")
        assert tracker.last_tool_emoji == "📂"

    def test_row_renders_search_emoji_outside_bold(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "smart-search search q")
        step = tracker.build_display_steps()[0]
        content = _build_tool_step_title(step)["text"]["content"]
        assert content.startswith("🔍 ")
        assert "**smart-search" in content

    @pytest.mark.parametrize("command", [
        "gh api repos/konbakuyomu/smartsearch/contents/README.md",
        "gh pr list --state open",
        "cd repo && gh release view v1.0",
    ])
    def test_gh_renders_as_github(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("GitHub", "GitHub")
        assert _tool_emoji("terminal", command) == "🐙"

    def test_gh_detail_keeps_subcommand(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "gh api repos/konbakuyomu/smartsearch/contents/README.md")
        step = tracker.build_display_steps()[0]
        assert step["title"].startswith("GitHub")
        assert step["emoji"] == "🐙"
        assert step["detail"].startswith("api repos/konbakuyomu/smartsearch")

    def test_ghq_or_ghost_are_not_gh(self) -> None:
        assert _tool_display_names("terminal", "ghq get foo/bar") == ("Terminal", "终端命令")
        assert _tool_display_names("terminal", "ghost run") == ("Terminal", "终端命令")

    @pytest.mark.parametrize("command", [
        "gh",
        "gh --version",
        "gh -h",
        "gh --help",
        "gh pr list --help",
        "gh help",
        "gh help exit-codes",
        "gh completion -s bash",
        "gh config list",
        "gh config get editor",
        "gh alias list",
        "gh alias set co 'pr checkout'",
        "gh licenses",
        "gh extension",
        "gh extension list",
        "cd repo && gh --version",
        "GH=/usr/bin/gh; $GH --version",
    ])
    def test_gh_local_calls_stay_terminal(self, command: str) -> None:
        """只有真正访问 GitHub 的 gh 调用才显示 🐙 (老大 2026-10-18)."""
        assert _tool_display_names("terminal", command) == ("Terminal", "终端命令")
        assert _tool_emoji("terminal", command) == "🖥️"

    @pytest.mark.parametrize("command", [
        "gh auth status",
        "gh extension install owner/repo",
        "gh search repos foo",
        "gh status",
        "gh repo view",
        "GH=/usr/bin/gh; $GH pr list",
    ])
    def test_gh_network_calls_still_show_github(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("GitHub", "GitHub")
        assert _tool_emoji("terminal", command) == "🐙"

    def test_local_gh_keeps_its_command_as_detail(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "gh --version")
        step = tracker.build_display_steps()[0]
        assert step["title_zh"].startswith("终端命令")
        assert step["emoji"] == "🖥️"
        assert step["detail"] == "gh --version"

    @pytest.mark.parametrize("command", [
        "GH=/opt/data/.local/bin/gh; $GH api repos/x/y",
        "export GH=/opt/data/.local/bin/gh\ncd /tmp && $GH api repos/x/y",
        'GH="/opt/data/.local/bin/gh"; $GH pr list',
        "GH=/usr/local/bin/gh; echo \"$GH\"; $GH release view v1",
    ])
    def test_gh_pinned_to_a_variable_is_still_github(self, command: str) -> None:
        """老大 2026-09-21：serveom 先把 gh 赋给 $GH 再调用，之前落回 🖥️ 终端命令."""
        assert _tool_display_names("terminal", command) == ("GitHub", "GitHub")
        assert _tool_emoji("terminal", command) == "🐙"

    def test_variable_pinned_gh_detail_starts_at_the_subcommand(self) -> None:
        tracker = ToolUseTracker()
        command = 'GH=/opt/data/.local/bin/gh; echo "=== x ==="; $GH api repos/x/y --jq .total'
        tracker.record_start("terminal", command[:40], args={"command": command})
        tracker.record_end("terminal", output="ok")
        step = tracker.build_display_steps()[0]
        assert step["title_zh"].startswith("GitHub")
        assert step["emoji"] == "🐙"
        assert step["detail"].startswith("api repos/x/y")

    @pytest.mark.parametrize("command", [
        "$DC exec moviepilot cat x",                     # never assigned on this line
        "MYCLI=/usr/local/bin/customtool; $MYCLI ps",    # unlisted custom tool
    ])
    def test_unlisted_variable_programs_stay_terminal(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("Terminal", "终端命令")
        assert _tool_emoji("terminal", command) == "🖥️"

    def test_variable_pinned_docker_and_ssh_are_classified(self) -> None:
        assert _tool_display_names("terminal", "DC=/usr/local/bin/docker; $DC ps") == ("Docker · ps", "Docker · ps")
        assert _tool_emoji("terminal", "DC=/usr/local/bin/docker; $DC ps") == "🐳"
        cmd = "SSH_OPTS='-F /docker/ubuntu/ssh/config'; ssh $SSH_OPTS host ls"
        assert _tool_display_names("terminal", cmd) == ("SSH · host", "SSH · host")
        assert _tool_emoji("terminal", cmd) == "🔐"

    @pytest.mark.parametrize("command, family", [
        ('python3 /workspace/scripts/zimage_gen.py "Eye-level shot"', "Zimage"),
        ('python3 /workspace/scripts/gpt_image_gen.py "a cat" out.png 1024x1024', "GPT"),
        ('./gpt_image_gen.py "x"', "GPT"),
        ('python gpt_image_gen.py "a cat" --model gpt-image-1', "GPT"),
        ('python3 -u /workspace/scripts/zimage_gen.py "a cat"', "Zimage"),
        ('cd /tmp && python gpt_image_gen.py "a cat" --format png', "GPT"),
        ('python3 "/workspace/my scripts/gpt_image_gen.py" "a cat"', "GPT"),
        ('PY=python3; SCRIPT=/workspace/gpt_image_gen.py; $PY "$SCRIPT" "a cat"', "GPT"),
        ('python gpt_image_gen.py "a cat" 2>&1 | head -n 10', "GPT"),
        ('python gpt_image_gen.py -h && python gpt_image_gen.py "a cat"', "GPT"),
        ('python gpt_image_gen.py "a cat; sitting\non a rug | indoors"', "GPT"),
        ('python gpt_image_gen.py -- "--help"', "GPT"),
    ])
    def test_known_image_scripts_with_prompts_show_the_generator(self, command: str, family: str) -> None:
        assert _tool_display_names("terminal", command) == (f"{family} · Generate image", f"{family} · 生成图片")
        assert _tool_emoji("terminal", command) == "🎨"

    @pytest.mark.parametrize("command", [
        "cat << EOF > /tmp/x.py\nimport image\nEOF",
        'echo "python gpt_image_gen.py a cat"',
        'echo "example:\npython gpt_image_gen.py a-cat"',
        "# example; python gpt_image_gen.py cat",
        "cat <<'EOF' > example.sh\npython gpt_image_gen.py cat\nEOF",
        'printf "%s" "$(python gpt_image_gen.py -h)"',
        'python gpt_image_gen.py "unfinished',
    ])
    def test_image_inspection_and_nonexecuting_shell_stay_terminal(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("Terminal", "终端命令")
        assert _tool_emoji("terminal", command) == "🖥️"

    @pytest.mark.parametrize("command,expected_zh,expected_emoji", [
        ("ls -l /opt/x/cache/images/a.png", "浏览目录 · a.png", "📂"),
        ("cat gpt_image_gen.py", "读取文件 · gpt_image_gen.py", "📖"),
        ("python3 -m pip install imageio", "Pip 包管理", "📦"),
        ('/opt/hermes/.venv/bin/python -c "print(1)"', "Python 代码", "🐍"),
        ("docker logs octopus | grep -i images/generations", "Docker · logs", "🐳"),
        ("python resize_image.py input.png", "Python · resize_image.py", "🐍"),
        ("python image_info.py input.png", "Python · image_info.py", "🐍"),
        ("python test_grok_imagine.py", "Python · test_grok_imagine.py", "🐍"),
        ("python run_gpt_image.py --n 2", "Python · run_gpt_image.py", "🐍"),
        ("bash make_image.sh", "脚本 · make_image.sh", "📜"),
        ("python gpt_image_gen.py", "Python · gpt_image_gen.py", "🐍"),
        ("python zimage_gen.py", "Python · zimage_gen.py", "🐍"),
        ("python gpt_image_gen.py --image input.png", "Python · gpt_image_gen.py", "🐍"),
        ('python gpt_image_gen.py ""', "Python · gpt_image_gen.py", "🐍"),
        ("python -m py_compile gpt_image_gen.py", "Python · py_compile", "🐍"),
        ("python -c 'import gpt_image_gen'", "Python 代码", "🐍"),
        ('python -c "example = \'x; python gpt_image_gen.py cat\'"', "Python 代码", "🐍"),
    ])
    def test_non_generation_scripts_use_semantic_labels_not_image_gen(
        self, command: str, expected_zh: str, expected_emoji: str,
    ) -> None:
        en, zh = _tool_display_names("terminal", command)
        assert zh == expected_zh
        assert _tool_emoji("terminal", command) == expected_emoji
        assert "生成图片" not in zh and "Generate image" not in en

    @pytest.mark.parametrize("flag", ["-h", "--help"])
    def test_gpt_script_help_is_not_generation(self, flag: str) -> None:
        command = f"python3 /workspace/scripts/gpt_image_gen.py {flag}"
        tracker = ToolUseTracker()
        tracker.record_start("terminal", command[:40], args={"command": command})
        tracker.record_end("terminal", output="usage: gpt_image_gen.py [-h] prompt")
        step = tracker.build_display_steps()[0]
        assert step["title_zh"].startswith("GPT · 查看帮助")
        assert step["emoji"] == "📖"
        assert step["detail"] == flag
        assert tracker.last_tool_names == ("GPT · Help", "GPT · 查看帮助")

    @pytest.mark.parametrize("command", [
        'python gpt_image_gen.py --image input.png "change the background" out.png',
        'python gpt_image_gen.py "change the background" --image=input.png',
    ])
    def test_gpt_reference_image_call_shows_editing(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("GPT · Edit image", "GPT · 编辑图片")
        assert _tool_emoji("terminal", command) == "🎨"

    def test_image_script_detail_drops_interpreter_and_script(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", 'python3 /workspace/scripts/gpt_image_gen.py "a cat" out.png 1024x1024')
        step = tracker.build_display_steps()[0]
        assert step["title_zh"].startswith("GPT · 生成图片")
        assert step["emoji"] == "🎨"
        assert step["detail"] == '"a cat" out.png 1024x1024'


class TestToolArgsBeatTruncatedPreview:
    """飞书上 Hermes 把预览截到 40 字（tool_preview_length），脚本名根本不在预览里；
    tool.started 一并传来的参数字典才是完整命令（老大 2026-09-21 DXP4800 复现）."""

    _CMD = 'python3 /opt/data/.hermes/profiles/image/workspace/scripts/zimage_gen.py "Eye-level full-body wide shot"'
    _PREVIEW = "python3 /opt/data/.hermes/profiles/im..."   # Hermes 40 字预览

    def test_preview_alone_cannot_identify_the_script(self) -> None:
        assert _tool_display_names("terminal", self._PREVIEW) == ("Python", "Python")
        assert _tool_emoji("terminal", self._PREVIEW) == "🐍"

    def test_args_identify_the_script(self) -> None:
        args = {"command": self._CMD}
        assert _tool_display_names("terminal", self._PREVIEW, args) == ("Zimage · Generate image", "Zimage · 生成图片")
        assert _tool_emoji("terminal", self._PREVIEW, args) == "🎨"

    def test_display_step_rebuilds_detail_from_full_command(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", self._PREVIEW, args={"command": self._CMD})
        step = tracker.build_display_steps()[0]
        assert step["title_zh"].startswith("Zimage · 生成图片")
        assert step["emoji"] == "🎨"
        assert step["detail"] == '"Eye-level full-body wide shot"'
        assert tracker.last_tool_names == ("Zimage · Generate image", "Zimage · 生成图片")
        assert tracker.last_tool_emoji == "🎨"

    def test_gh_detail_is_no_longer_cut_at_forty_chars(self) -> None:
        cmd = "gh api repos/konbakuyomu/smartsearch/contents/README.md"
        tracker = ToolUseTracker()
        tracker.record_start("terminal", cmd[:37] + "...", args={"command": cmd})
        assert tracker.build_display_steps()[0]["detail"] == "api repos/konbakuyomu/smartsearch/contents/README.md"

    def test_long_rebuilt_detail_is_clipped_to_one_line(self) -> None:
        cmd = "gh api " + "x" * 300 + "\n--paginate"
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "gh api xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx...", args={"command": cmd})
        detail = tracker.build_display_steps()[0]["detail"]
        assert len(detail) == 120 and detail.endswith("...") and "\n" not in detail
        assert tracker.build_display_steps()[0]["full_detail"] == cmd

    def test_plain_command_uses_full_arguments_when_available(self) -> None:
        """浏览目录时用完整命令恢复被裁掉的文件名。"""
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "ls -l imag...", args={"command": "ls -l /opt/data/.hermes/profiles/image/cache/images/x.png"})
        step = tracker.build_display_steps()[0]
        assert step["title_zh"] == "浏览目录 · x.png"
        assert step["detail"] == "ls -l x.png"
        assert step["full_detail"].endswith("/cache/images/x.png")

    def test_non_dict_args_are_ignored(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "gh api x", args="not a dict")  # type: ignore[arg-type]
        assert tracker.build_display_steps()[0]["emoji"] == "🐙"


class TestTerminalSemanticClassification:
    """Common terminal commands (python, ssh, speedtest, git, docker…) show readable intent."""

    @pytest.mark.parametrize("command,expected_en,expected_zh,expected_emoji", [
        ("python3 /workspace/train.py --epochs 10", "Python · train.py", "Python · train.py", "🐍"),
        ("cd /app && python3 -u scripts/eval.py", "Python · eval.py", "Python · eval.py", "🐍"),
        ("timeout 300 python3 run.py", "Python · run.py", "Python · run.py", "🐍"),
        ("python3 -m pytest tests/test_a.py", "Pytest", "Pytest 测试", "🧪"),
        ("python3 -m http.server 8000", "Python · http.server", "Python · http.server", "🐍"),
        ("./bench.py --fast", "Python · bench.py", "Python · bench.py", "🐍"),
        ("ssh prod 'uptime'", "SSH · prod", "SSH · prod", "🔐"),
        ("ssh -p 2222 -i ~/.ssh/id_ed25519 user@192.0.2.1 df -h", "SSH · 192.0.2.1", "SSH · 192.0.2.1", "🔐"),
        ("ssh -p 22 -- user@build-box uptime", "SSH · build-box", "SSH · build-box", "🔐"),
        ("ssh --", "SSH", "SSH 远程", "🔐"),
        ("SSH.EXE -- prod", "SSH · prod", "SSH · prod", "🔐"),
        (r"C:\Windows\System32\ping.exe example.org", "Ping", "Ping 测速", "📶"),
        ('"C:\\Program Files\\Git\\bin\\git.exe" status', "Git · status", "Git · status", "🌿"),
        ("curl.exe -I https://example.org", "HTTP request", "HTTP 请求", "🌐"),
        ("node.exe index.js", "Node · index.js", "Node · index.js", "🟢"),
        ("pwsh -File example.ps1", "PowerShell", "PowerShell", "🖥️"),
        ("powershell.exe -NoProfile", "PowerShell", "PowerShell", "🖥️"),
        ("bash -lc 'cd /app && python3 train.py'", "Python · train.py", "Python · train.py", "🐍"),
        ('sh -c "speedtest --simple"', "Speed test", "网络测速", "📶"),
        ("sudo -u runner env -u NAME nice -n 5 python test.py", "Python · test.py", "Python · test.py", "🐍"),
        ("uv run --with requests --python 3.12 python train.py", "Python · train.py", "Python · train.py", "🐍"),
        ("uv run --with=pytest -- pytest", "Pytest", "Pytest 测试", "🧪"),
        ("go test ./...", "Go", "Go 工具链", "🛠️"),
        ("cargo build", "Rust · Cargo", "Rust · Cargo", "🦀"),
        ("make test", "Make", "Make 构建", "🛠️"),
        ("terraform version", "Terraform", "Terraform", "🛠️"),
        ("ansible --version", "Ansible", "Ansible", "🛠️"),
        ("ansible-playbook site.yml", "Ansible playbook", "Ansible 剧本", "🛠️"),
        ("scp report.pdf prod:/tmp/", "SCP", "SCP 传输", "📡"),
        ("rsync -avz ./dist/ prod:/var/www/", "Rsync", "Rsync 同步", "🔄"),
        ("speedtest --simple", "Speed test", "网络测速", "📶"),
        ("speedtest-cli --json", "Speed test", "网络测速", "📶"),
        ("iperf3 -c 10.0.0.1 -t 5", "Speed test", "网络测速", "📶"),
        ("ping -c 4 8.8.8.8", "Ping", "Ping 测速", "📶"),
        ("mtr -r -c 10 1.1.1.1", "Traceroute", "路由追踪", "📶"),
        ("curl -sI https://example.com", "HTTP request", "HTTP 请求", "🌐"),
        ("wget -q https://example.com/a.tar.gz", "Download", "下载文件", "⬇️"),
        ("git -C /repo status -s", "Git · status", "Git · status", "🌿"),
        ("docker compose up -d", "Docker · compose up", "Docker · compose up", "🐳"),
        ("uv run pytest -q", "Pytest", "Pytest 测试", "🧪"),
        ("ruff check .", "Lint · ruff", "代码检查 · ruff", "🔍"),
        ("node server.js", "Node · server.js", "Node · server.js", "🟢"),
        ("bash /opt/scripts/deploy.sh", "Script · deploy.sh", "脚本 · deploy.sh", "📜"),
    ])
    def test_semantic_command_labels(
        self, command: str, expected_en: str, expected_zh: str, expected_emoji: str,
    ) -> None:
        assert _tool_display_names("terminal", command) == (expected_en, expected_zh)
        assert _tool_emoji("terminal", command) == expected_emoji

    def test_semantic_detail_uses_full_args_and_redacts_secrets(self) -> None:
        cmd = "cd /opt/project && python3 -u /opt/project/scripts/train.py --epochs 5 --api-key secret_xyz"
        tracker = ToolUseTracker()
        tracker.record_start("terminal", cmd[:40], args={"command": cmd})
        step = tracker.build_display_steps()[0]
        assert step["title_zh"].startswith("Python · train.py")
        assert step["emoji"] == "🐍"
        assert "--epochs 5" in step["detail"]
        assert "secret_xyz" not in step["detail"]
        assert "[redacted]" in step["detail"]

    @pytest.mark.parametrize("command,target", [
        ("ssh user@192.0.2.1 uptime", "192.0.2.1"),
        ("ssh -- [2001:db8::1] uptime", "2001:db8::1"),
        ("ssh -i key example.org uptime", "example.org"),
        ("sshpass -p 'dummy value' ssh user@192.0.2.1 uptime", "192.0.2.1"),
        ("sshpass -pdummy ssh -- example.org uptime", "example.org"),
        ("sshpass -e ssh example.org uptime", "example.org"),
        ("bash -lc 'ssh example.org uptime'", "example.org"),
        ("HOST=prod; ssh $HOST uptime", "prod"),
    ])
    def test_ssh_card_shows_target_and_remote_command(self, command: str, target: str) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", command[:20], args={"command": command})
        step = tracker.build_display_steps()[0]
        assert step["title_zh"] == step["title"] == f"SSH · {target}"
        assert "uptime" in step["detail"]

    def test_ssh_detail_keeps_login_and_port(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("terminal", "ssh -p 2222 user@192.0.2.1 df -h")
        assert tracker.build_display_steps()[0]["detail"] == "-p 2222 user@192.0.2.1 df -h"

    @pytest.mark.parametrize("command", [
        "bash -lc 'echo python train.py'",
        "bash -c 'echo ok' 'ssh prod'",
        "sh -c 'if false; then ssh prod; fi'",
        "bash -lc 'echo $(speedtest)'",
        "bash -c 'python train.py",
        'echo "ssh prod && speedtest"',
        "# python3 train.py",
        "if false; then ssh prod; fi",
        "cat <<'EOF'\nssh prod\nspeedtest\nEOF",
    ])
    def test_nonexecuting_or_quoted_commands_stay_terminal(self, command: str) -> None:
        assert _tool_display_names("terminal", command) == ("Terminal", "终端命令")
        assert _tool_emoji("terminal", command) == "🖥️"


class TestOpenVikingKnowledgeBase:
    """viking://resources/ 是知识库，viking://user/ 是记忆；预览里没有 uri，只能看参数."""

    @pytest.mark.parametrize("args", [
        {"level": "full", "uri": "viking://resources/gpt-image-2-skill/02_时尚商业与海报/x.md"},
        {"uris": ["viking://resources/a.md", "viking://user/serveom/memories/b.md"]},
        {"uri": "VIKING://Resources/Case.md"},
    ])
    def test_read_from_resources_is_knowledge_base(self, args: dict) -> None:
        assert _tool_display_names("viking_read", "", args) == ("OpenViking · Knowledge base", "OpenViking · 知识库")
        assert _tool_emoji("viking_read", "", args) == "📖"

    @pytest.mark.parametrize("args", [
        {"level": "full", "uri": "viking://user/serveom/memories/entities/服务配置/x.md"},
        {"uri": "viking://user/serveom/sessions/2026/history/memory_diff.json"},
        {},
        None,
    ])
    def test_read_from_user_space_stays_memory(self, args) -> None:
        assert _tool_display_names("viking_read", "", args) == ("OpenViking · Read memory", "OpenViking · 读取记忆")

    def test_browse_switches_too(self) -> None:
        assert _tool_display_names("viking_browse", "", {"action": "list", "path": "viking://resources/skill/"}) == (
            "OpenViking · Browse knowledge base", "OpenViking · 浏览知识库",
        )
        assert _tool_display_names("viking_browse", "", {"action": "list", "path": "viking://user/x/memories/"}) == (
            "OpenViking · Browse memory store", "OpenViking · 浏览记忆库",
        )

    def test_search_and_remember_are_untouched(self) -> None:
        assert _tool_display_names("viking_search", "", {"query": "海报"}) == ("OpenViking · Search memory", "OpenViking · 检索记忆")
        assert _tool_display_names("viking_remember", "", {"content": "x"}) == ("OpenViking · Remember information", "OpenViking · 记住信息")

    def test_tracker_row_and_spinner(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("viking_read", "", args={"uri": "viking://resources/a.md"})
        assert tracker.last_tool_names == ("OpenViking · Knowledge base", "OpenViking · 知识库")
        assert tracker.build_display_steps()[0]["title_zh"].startswith("OpenViking · 知识库")
