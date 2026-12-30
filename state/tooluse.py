"""工具调用追踪与可视化 — 与 openclaw-lark 工具展示对齐."""

from __future__ import annotations

__all__ = [
    "ToolStep",
    "ToolSession",
    "ToolUseTracker",
    "redact_inline_secrets",
    "_basename_only",
    "_build_display_block",
    "_fenced_block",
    "_format_duration_label",
    "_humanize_tool_name",
    "_magpie_mcp_spec",
    "_redact_paths",
    "_resolve_tool_descriptor",
    "_sanitize_detail",
    "_tool_emoji",
    "_tool_brand",
    "_TOOL_DESCRIPTORS",
    "_SENSITIVE_NAME_RE",
    "_INLINE_ASSIGNMENT_RE",
    "_AUTH_HEADER_RE",
    "_SECRET_FLAG_RE",
]

import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from ..cardkit.md import _longest_backtick_run
from .code_labels import code_operations
from .terminal_files import _FILE_LABELS, file_operation


@dataclass
class ToolStep:
    name: str
    status: str  # running | pending | success | error
    detail: str = ""
    output: str = ""
    error: str = ""
    result_block: dict[str, Any] | None = None  # {"language": "json"|"text", "content": str}
    error_block: dict[str, Any] | None = None
    started_at: float | None = None
    elapsed_ms: float = 0.0
    # Display-redacted tool arguments from Hermes's tool.started event. The
    # preview Hermes builds is capped by display.tool_preview_length (40 on
    # Feishu) and skips keys like ``uri``; the full arguments let the row
    # identify a script by name or a Viking URI by prefix.
    args: dict[str, Any] | None = None
    passive: bool = False  # Completed preparation records never own the spinner.
    display_detail: tuple[str, str] | None = None  # Immutable started arguments, formatted once.
    call_id: str = ''
    archived: dict[str, Any] | None = None

@dataclass(frozen=True)
class _CodeLabel:
    en: str
    zh: str
    emoji: str
    detail: str = ""
    brand: str | None = None


@dataclass
class ToolSession:
    steps: list[ToolStep] = field(default_factory=list)
    started_at: float | None = None

_SENSITIVE_NAME_RE = re.compile(
    r"token|secret|password|api[_-]?key|authorization|cookie|credential"
    r"|bearer|session[_-]?id|client[_-]?secret|access[_-]?key",
    re.IGNORECASE,
)

_INLINE_ASSIGNMENT_RE = re.compile(r'(^|[\s"\'`])([A-Za-z_][A-Za-z0-9_]*)(=(?:"[^"]*"|\'[^\']*\'|[^\s"\'`]+))')
_AUTH_HEADER_RE = re.compile(
    r"(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\'\"\s]+)",
    re.IGNORECASE,
)
_SECRET_FLAG_RE = re.compile(
    r'(^|[\s"\'`])(--?[A-Za-z0-9][A-Za-z0-9-]*)(=|\s+)("(?:[^"]*)"|\'(?:[^\']*)\'|[^\s"\'`]+)'
)

def redact_inline_secrets(value: str) -> str:
    """脱敏 key=secret、Authorization header、--flag secret 模式."""

    def _redact_assign(m: re.Match) -> str:
        key = str(m.group(2))
        if _SENSITIVE_NAME_RE.search(key):
            return f"{m.group(1)}{key}=[redacted]"
        return str(m.group(0))

    def _redact_flag(m: re.Match) -> str:
        flag = re.sub(r"^-+", "", str(m.group(2)))
        if _SENSITIVE_NAME_RE.search(flag):
            return f"{m.group(1)}{m.group(2)}{m.group(3)}[redacted]"
        return str(m.group(0))

    return _SECRET_FLAG_RE.sub(
        _redact_flag,
        _AUTH_HEADER_RE.sub(r"\1[redacted]", _INLINE_ASSIGNMENT_RE.sub(_redact_assign, value)),
    )

def _sanitize_detail(text: str, sanitizer: str | None) -> str:
    """根据 sanitizer 类型清洗 detail 文本."""
    if not text or not sanitizer:
        return text
    cleaned = re.sub(r"<[^>]+>", "", text).strip()
    if not cleaned:
        return text
    if sanitizer == "command":
        cleaned = redact_inline_secrets(cleaned)
        return _redact_paths(cleaned)
    if sanitizer == "path":
        return _basename_only(re.sub(r"^(?:from|file|path)\s+", "", cleaned, flags=re.IGNORECASE).strip())
    if sanitizer == "search":
        return cleaned.strip("'\"")
    if sanitizer == "url":
        if cleaned.lower().startswith("from "):
            return cleaned.strip("'\"").replace("from ", "", 1)
        return cleaned.strip("'\"")
    return cleaned

def _redact_paths(text: str) -> str:
    """命令中路径只保留 basename."""
    return re.sub(
        r'(^|[\s=\'"()])([~./][^\s\'"()]+)',
        lambda m: f"{m.group(1)}{_basename_only(m.group(2))}",
        text,
    )

def _basename_only(text: str) -> str:
    if not text:
        return text
    return os.path.basename(text.replace("\\", "/").rstrip("/"))

# ── Exact-match specs for real Hermes tool names ───────────────────────────
# Hermes hands the model's raw ``function_name`` to the progress callback
# (agent/tool_executor.py), so these keys are the literal strings we receive.
# Format: name → (zh title, en title, icon, sanitizer, no_result)
_TOOL_SPECS: dict[str, tuple[str, str, str, str | None, bool]] = {
    # Shell / files
    "terminal": ("终端命令", "Terminal", "setting_outlined", "command", False),
    "close_terminal": ("关闭终端", "Close terminal", "setting_outlined", None, True),
    "read_terminal": ("读取终端", "Read terminal", "setting_outlined", None, False),
    "read_file": ("读取文件", "Read", "file-link-text_outlined", "path", True),
    "write_file": ("写入文件", "Edit", "edit_outlined", "path", True),
    "patch": ("修改文件", "Patch", "edit_outlined", "path", True),
    "search_files": ("搜索文件", "Search files", "doc-search_outlined", "search", False),
    "execute_code": ("执行代码", "Execute code", "setting_outlined", None, False),
    # Web
    "web_search": ("联网搜索", "Search", "search_outlined", "search", False),
    "web_extract": ("抓取网页", "Fetch web page", "language_outlined", "url", True),
    "x_search": ("X 搜索", "X search", "search_outlined", "search", False),
    # Skills
    "skill_view": ("查看技能", "View skill", "app-default_outlined", None, False),
    "skill_manage": ("管理技能", "Manage skill", "app-default_outlined", None, False),
    "skills_list": ("技能列表", "List skills", "app-default_outlined", None, False),
    "setup_mcp": ("配置 MCP", "Set up MCP", "setting-inter_outlined", None, False),
    # Memory — keep the provider visible in both locales.
    "memory": ("Hermes · 内置记忆", "Hermes · Built-in memory", "time_outlined", None, False),
    "session_search": ("Hermes · 会话检索", "Hermes · Search sessions", "doc-search_outlined", "search", False),
    "hindsight_retain": ("Hindsight · 记忆写入", "Hindsight · Retain memory", "time_outlined", None, True),
    "hindsight_recall": ("Hindsight · 记忆检索", "Hindsight · Recall memory", "time_outlined", "search", False),
    "hindsight_reflect": ("Hindsight · 记忆反思", "Hindsight · Reflect on memory", "time_outlined", "search", False),
    # OpenViking memory provider — Hermes exposes six literal viking_* names.
    # Search/read/browse also cover knowledge resources in the memory store.
    "viking_search": ("OpenViking · 检索记忆", "OpenViking · Search memory", "doc-search_outlined", None, False),
    "viking_read": ("OpenViking · 读取记忆", "OpenViking · Read memory", "file-link-text_outlined", None, False),
    "viking_browse": ("OpenViking · 浏览记忆库", "OpenViking · Browse memory store", "folder_outlined", None, False),
    "viking_remember": ("OpenViking · 记住信息", "OpenViking · Remember information", "time_outlined", None, False),
    "viking_forget": ("OpenViking · 删除记忆", "OpenViking · Delete memory", "time_outlined", None, False),
    "viking_add_resource": ("OpenViking · 导入资料", "OpenViking · Import resources", "file-link-text_outlined", None, False),
    # Delegation / planning
    "delegate_task": ("派发子任务", "Delegate task", "robot_outlined", None, False),
    "todo": ("待办清单", "Todo", "list-check_outlined", None, True),
    "clarify": ("追问确认", "Clarify", "list-check_outlined", None, True),
    "cronjob": ("定时任务", "Cron job", "time_outlined", None, False),
    # Tool discovery
    "tool_search": ("工具检索", "Search tools", "doc-search_outlined", "search", False),
    "tool_describe": ("工具说明", "Describe tool", "setting-inter_outlined", None, False),
    "tool_call": ("调用工具", "Call tool", "setting-inter_outlined", None, False),
    # Media
    "vision_analyze": ("图像分析", "Analyze image", "report_outlined", None, False),
    "video_analyze": ("视频分析", "Analyze video", "report_outlined", None, False),
    "image_generate": ("生成图片", "Generate image", "report_outlined", None, True),
    "video_generate": ("生成视频", "Generate video", "report_outlined", None, True),
    "text_to_speech": ("语音合成", "Text to speech", "report_outlined", None, True),
    # Browser
    "browser_navigate": ("浏览器跳转", "Browser navigate", "browser-mac_outlined", "url", True),
    "browser_click": ("浏览器点击", "Browser click", "browser-mac_outlined", None, True),
    "browser_type": ("浏览器输入", "Browser type", "browser-mac_outlined", None, True),
    "browser_snapshot": ("浏览器快照", "Browser snapshot", "browser-mac_outlined", None, True),
    "browser_exec": ("浏览器执行", "Browser exec", "browser-mac_outlined", None, True),
    "browser_vision": ("浏览器视觉", "Browser vision", "browser-mac_outlined", None, True),
    "browser_scroll": ("浏览器滚动", "Browser scroll", "browser-mac_outlined", None, True),
    "browser_back": ("浏览器返回", "Browser back", "browser-mac_outlined", None, True),
    "browser_press": ("浏览器按键", "Browser press", "browser-mac_outlined", None, True),
    "browser_console": ("浏览器控制台", "Browser console", "browser-mac_outlined", None, False),
    "browser_dialog": ("浏览器弹窗", "Browser dialog", "browser-mac_outlined", None, True),
    "browser_get_images": ("浏览器取图", "Browser images", "browser-mac_outlined", None, True),
    "browser_cdp": ("浏览器 CDP", "Browser CDP", "browser-mac_outlined", None, False),
    # Projects / panes
    "project_create": ("创建项目", "Create project", "folder_outlined", None, True),
    "project_list": ("项目列表", "List projects", "folder_outlined", None, False),
    "project_switch": ("切换项目", "Switch project", "folder_outlined", None, True),
    "focus_pane": ("聚焦窗格", "Focus pane", "folder_outlined", None, True),
    "open_preview": ("打开预览", "Open preview", "folder_outlined", None, True),
    "read_preview": ("读取预览", "Read preview", "folder_outlined", None, False),
    "read_window_below": ("读取下方窗口", "Read window below", "folder_outlined", None, False),
    # Messaging
    "send_message": ("发送消息", "Send message", "app-default_outlined", None, True),
    "react_to_message": ("消息回应", "React to message", "app-default_outlined", None, True),
    # Feishu docs / drive
    "feishu_doc_read": ("读取飞书文档", "Read Feishu doc", "file-link-text_outlined", None, False),
    "feishu_drive_list_comments": ("飞书评论列表", "List Feishu comments", "app-default_outlined", None, False),
    "feishu_drive_add_comment": ("飞书添加评论", "Add Feishu comment", "app-default_outlined", None, True),
    "feishu_drive_reply_comment": ("飞书回复评论", "Reply Feishu comment", "app-default_outlined", None, True),
    "feishu_drive_list_comment_replies": ("飞书评论回复", "List comment replies", "app-default_outlined", None, False),
    # Home Assistant
    "ha_call_service": ("智能家居调用", "Call HA service", "setting-inter_outlined", None, True),
    "ha_get_state": ("智能家居状态", "Get HA state", "setting-inter_outlined", None, False),
    "ha_list_entities": ("智能家居设备", "List HA entities", "setting-inter_outlined", None, False),
    "ha_list_services": ("智能家居服务", "List HA services", "setting-inter_outlined", None, False),
    # ── Hermes tool names added after the original table (v1.6.29) ────────
    # The table above was written against older Hermes builds; the live
    # names are todo_list / cronjob_manage / process_manage. Anything not
    # listed here falls through to _humanize_tool_name and renders English
    # in a zh_cn card. Exact specs also win over the prefix aliases in
    # _TOOL_DESCRIPTORS, which is what stops browser_vault_* from collapsing
    # into the bare "Browser" row.
    #
    # Background-process manager for terminal(background=true)
    # (poll/wait/kill/log/write/submit/close/handoff) — processes, not flows.
    "process_manage": ("进程管理", "Manage processes", "setting-inter_outlined", None, False),
    "todo_list": ("待办清单", "Todo list", "list-check_outlined", None, True),
    "cronjob_manage": ("定时任务", "Cron job", "time_outlined", None, False),
    "manage_connections": ("管理连接账户", "Manage connections", "app-default_outlined", None, False),
    "computer_use": ("电脑操作", "Computer use", "setting_outlined", None, False),
    # Browser credential vault — five distinct labels so the card says which
    # half of the flow ran (list / unlock / fill / save / one-time code).
    "browser_vault_list": ("浏览器 · 凭据列表", "Browser vault list", "browser-mac_outlined", None, False),
    "browser_vault_unlock": ("浏览器 · 解锁凭据", "Unlock browser vault", "browser-mac_outlined", None, True),
    "browser_vault_fill": ("浏览器 · 填充凭据", "Fill browser credential", "browser-mac_outlined", None, True),
    "browser_vault_save_login": ("浏览器 · 保存登录", "Save browser login", "browser-mac_outlined", None, True),
    "browser_vault_enter_code": ("浏览器 · 输入验证码", "Enter browser code", "browser-mac_outlined", None, True),
    # Kanban multi-agent coordination (kanban_* in toolsets.py).
    "kanban_show": ("看板 · 查看任务", "Show task", "list-check_outlined", None, False),
    "kanban_list": ("看板 · 任务列表", "List tasks", "list-check_outlined", None, False),
    "kanban_complete": ("看板 · 完成任务", "Complete task", "list-check_outlined", None, True),
    "kanban_block": ("看板 · 阻塞任务", "Block task", "list-check_outlined", None, True),
    "kanban_request_review": ("看板 · 请求审查", "Request review", "report_outlined", None, True),
    "kanban_request_changes": ("看板 · 驳回修改", "Request changes", "report_outlined", None, True),
    "kanban_heartbeat": ("看板 · 心跳", "Heartbeat", "time_outlined", None, True),
    "kanban_comment": ("看板 · 评论", "Comment", "app-default_outlined", None, True),
    "kanban_create": ("看板 · 新建任务", "Create task", "list-check_outlined", None, True),
    "kanban_link": ("看板 · 关联任务", "Link tasks", "app-default_outlined", None, True),
    "kanban_unblock": ("看板 · 解除阻塞", "Unblock task", "list-check_outlined", None, True),
    "kanban_attach": ("看板 · 添加附件", "Attach file", "file-link-text_outlined", None, True),
    "kanban_attach_url": ("看板 · 添加链接", "Attach URL", "file-link-text_outlined", None, True),
    "kanban_attachments": ("看板 · 附件列表", "List attachments", "folder_outlined", None, False),
    # Spotify playback (spotify_* in toolsets.py).
    "spotify_playback": ("音乐 · 播放控制", "Playback control", "app-default_outlined", None, False),
    "spotify_devices": ("音乐 · 播放设备", "List devices", "app-default_outlined", None, False),
    "spotify_queue": ("音乐 · 播放队列", "Queue", "app-default_outlined", None, False),
    "spotify_search": ("音乐 · 搜索", "Search music", "search_outlined", "search", False),
    "spotify_playlists": ("音乐 · 播放列表", "Playlists", "app-default_outlined", None, False),
    "spotify_albums": ("音乐 · 专辑", "Albums", "app-default_outlined", None, False),
    "spotify_library": ("音乐 · 音乐库", "Library", "folder_outlined", None, False),
    # Discord read/admin.
    "discord": ("Discord · 消息", "Discord messages", "app-default_outlined", None, False),
    "discord_admin": ("Discord · 服务器管理", "Discord admin", "setting-inter_outlined", None, False),
    # Yuanbao (yb_*) platform tools.
    "yb_query_group_info": ("元宝 · 群信息", "Group info", "app-default_outlined", None, False),
    "yb_query_group_members": ("元宝 · 群成员", "Group members", "app-default_outlined", None, False),
    "yb_send_dm": ("元宝 · 发送私聊", "Send DM", "app-default_outlined", None, True),
    "yb_search_sticker": ("元宝 · 搜索表情", "Search sticker", "doc-search_outlined", "search", False),
    "yb_send_sticker": ("元宝 · 发送表情", "Send sticker", "app-default_outlined", None, True),
    # Desktop GUI affordances (desktop_ui toolset — GUI sessions only).
    "annotate_preview": ("标注预览", "Annotate preview", "edit_outlined", None, True),
    "apply_layout": ("应用布局", "Apply layout", "report_outlined", None, True),
    "close_preview": ("关闭预览", "Close preview", "folder_outlined", None, True),
    "desktop_preview": ("桌面预览", "Desktop preview", "folder_outlined", None, True),
    "desktop_project": ("桌面项目", "Desktop project", "folder_outlined", None, False),
    "drive_preview": ("云盘预览", "Drive preview", "folder_outlined", None, True),
    "gui_tour": ("界面导览", "GUI tour", "robot_outlined", None, False),
    "show_tip": ("显示提示", "Show tip", "info_outlined", None, False),
    # xAI video generation variants (video_gen toolset).
    "xai_video_edit": ("视频编辑", "Edit video", "report_outlined", None, True),
    "xai_video_extend": ("视频延长", "Extend video", "report_outlined", None, True),
    # Hermes-internal schemas. They rarely reach a card, but an English row is
    # worse than a translated one when they do.
    "allowlist": ("域名白名单", "Domain allowlist", "setting-inter_outlined", None, False),
    "secrets": ("密钥规则", "Secret rules", "setting-inter_outlined", None, False),
    "session_title": ("会话标题", "Session title", "app-default_outlined", None, False),
    "example_tool": ("示例工具", "Example tool", "app-default_outlined", None, False),
    "plugin_structured_output": ("插件结构化输出", "Plugin structured output", "app-default_outlined", None, False),
}

_TOOL_DESCRIPTORS: list[dict[str, Any]] = [
    {"aliases": ["skill"], "icon": "app-default_outlined", "title": "Load skill", "sanitizer": None},
    {
        "aliases": ["read", "open"],
        "icon": "file-link-text_outlined",
        "title": "Read",
        "sanitizer": "path",
        "no_result": True,
    },
    {
        "aliases": ["write", "edit"],
        "icon": "edit_outlined",
        "title": "Edit",
        "sanitizer": "path",
        "no_result": True,
    },
    {
        "aliases": ["web_search", "web-search", "search"],
        "icon": "search_outlined",
        "title": "Search",
        "sanitizer": "search",
    },
    {
        "aliases": ["web_fetch", "web-fetch", "fetch"],
        "icon": "language_outlined",
        "title": "Fetch web page",
        "sanitizer": "url",
        "no_result": True,
    },
    {"aliases": ["grep"], "icon": "doc-search_outlined", "title": "Search text", "sanitizer": "search"},
    {"aliases": ["glob"], "icon": "folder_outlined", "title": "Search files", "sanitizer": "path"},
    {
        "aliases": ["exec", "bash", "command", "run"],
        "icon": "setting_outlined",
        "title": "Run command",
        "sanitizer": "command",
    },
    {
        "aliases": ["browser", "playwright", "navigate"],
        "icon": "browser-mac_outlined",
        "title": "Browser",
        "no_result": True,
    },
    {"aliases": ["agent", "task", "spawn"], "icon": "robot_outlined", "title": "Run sub-agent"},
    {"aliases": ["check", "determine", "verify"], "icon": "list-check_outlined", "title": "Check"},
    {"aliases": ["summarize", "analyze", "prepare"], "icon": "report_outlined", "title": "Analyze"},
]

def _normalize_tool_name(name: str) -> str:
    return name.strip().lower().replace("-", "_")

# ── Magpie MCP image channel ───────────────────────────────────────────────
# Magpie exposes its image pipeline as MCP tools, so Hermes hands us names
# like ``mcp__magpie_image__generate_image``. Without a rule those render as
# the generic 🔧 "magpie image · generate image" row. The tool takes an
# optional ``model`` argument (``provider/model``, or a routing group) that
# Hermes passes through in the started-args dict; reduce it to the family
# the card names, the way native image_generate does. When the call omits
# it, Magpie's Settings → Images model draws — the default constants below
# mirror this deployment (image ``group/gpt-image-2.5``, video MiniMax-H3).
# Accept both the ``magpie_image`` server and the shorter ``magpie`` alias.
_MAGPIE_MCP_IMAGE_RE = re.compile(
    r"^mcp__magpie(?:[_-]image)?__(?P<tool>generate_image|generation_result|generate_video)$"
)
_MAGPIE_DEFAULT_IMAGE_FAMILY = "GPT"
_MAGPIE_DEFAULT_VIDEO_FAMILY = "MiniMax"
_MAGPIE_MODEL_FAMILIES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"gpt[-_ .]?image"), "GPT"),
    (re.compile(r"dall[-_ .]?e"), "DALL·E"),
    (re.compile(r"zimage"), "Zimage"),
    (re.compile(r"seedream"), "Seedream"),
    (re.compile(r"qwen[-_ .]?image"), "Qwen"),
    (re.compile(r"nano[-_ .]?banana|gemini"), "Gemini"),
    (re.compile(r"flux"), "Flux"),
    (re.compile(r"grok"), "Grok"),
    (re.compile(r"minimax"), "MiniMax"),
    (re.compile(r"hunyuan"), "Hunyuan"),
    (re.compile(r"\bwan[0-9._-]"), "Wan"),
    (re.compile(r"kling"), "Kling"),
    (re.compile(r"sora"), "Sora"),
    (re.compile(r"veo"), "Veo"),
    (re.compile(r"ideogram"), "Ideogram"),
    (re.compile(r"recraft"), "Recraft"),
    (re.compile(r"imagen"), "Imagen"),
    (re.compile(r"stable[-_ .]?diffusion|sdxl"), "Stable Diffusion"),
)


def _magpie_model_family(model: Any) -> str:
    """Short family name for a Magpie ``provider/model`` reference."""
    leaf = str(model or "").strip().rsplit("/", 1)[-1].lower()
    if not leaf:
        return ""
    for pattern, family in _MAGPIE_MODEL_FAMILIES:
        if pattern.search(leaf):
            return family
    return ""


def _magpie_label(action_zh: str, action_en: str, family: str, emoji: str) -> tuple[str, str, str]:
    prefix = f"magpie · {family}" if family else "magpie"
    return f"{prefix} · {action_zh}", f"{prefix} · {action_en}", emoji


def _magpie_mcp_spec(name: str | None, args: dict[str, Any] | None = None) -> tuple[str, str, str] | None:
    """``(zh, en, emoji)`` for Magpie's MCP image/video tools."""
    if not name:
        return None
    match = _MAGPIE_MCP_IMAGE_RE.match(_normalize_tool_name(name))
    if match is None:
        return None
    tool = match.group("tool")
    if tool == "generation_result":
        return "magpie · 等待生成结果", "magpie · Wait for generation", "🎨"
    model = str((args or {}).get("model") or "").strip()
    family = _magpie_model_family(model)
    if not model:
        family = _MAGPIE_DEFAULT_VIDEO_FAMILY if tool == "generate_video" else _MAGPIE_DEFAULT_IMAGE_FAMILY
    if tool == "generate_video":
        return _magpie_label("生成视频", "Generate video", family, "🎬")
    return _magpie_label("生成图片", "Generate image", family, "🎨")


# Magpie answers a generate call that outlived its 20 s wait with an id and
# ``isError=false``, and generation_result with the same shape while the
# image is still being drawn. Hermes therefore reports both as a completed
# tool, which used to turn a pending render into a green success. The text
# is the only signal the progress callback carries, so read it.
_MAGPIE_PENDING_MARKERS = ("still being made", "usemagpie.ai/pending")
_MAGPIE_SUCCESS_MARKERS = ("generated with", "usemagpie.ai/files", "media:")


def _magpie_media_status(name: str | None, output: str | None) -> str | None:
    """Status a Magpie tool result implies: ``pending``, ``success`` or None."""
    if not name or _magpie_mcp_spec(name) is None:
        return None
    text = (output or "").lower()
    if any(marker in text for marker in _MAGPIE_PENDING_MARKERS):
        return "pending"
    if any(marker in text for marker in _MAGPIE_SUCCESS_MARKERS):
        return "success"
    return None

# ── Terminal programs that deserve a row of their own ─────────────────────
# Hermes reports a CLI the owner installed as a tool through ``terminal``,
# with the command line as the preview. Listed programs render as themselves
# (own title and emoji) instead of a generic 🖥️ 终端命令 row, and the
# program name is dropped from the detail line so it is not printed twice.
# program or script basename → (zh title, en title, emoji)
_TERMINAL_PROGRAM_SPECS: dict[str, tuple[str, str, str]] = {
    "smart-search": ("smart-search", "smart-search", "🔍"),
    # Unicode has no GitHub glyph; the octopus is the usual Octocat stand-in.
    "gh": ("GitHub", "GitHub", "🐙"),
}

# ParseHub (``ph``) aggregates a share link from the social platforms it knows
# and can pull the media down in the same call. Hermes reports it through
# ``terminal``, so the whole pipeline used to render as one 🖥️ 终端命令 row and
# the card never said whether it parsed or downloaded (老大 2026-11-02).
# Titles split by subcommand; the spider is the brand mark for every ph row.
_PARSEHUB_PROGRAMS = frozenset({"ph", "parsehub"})
_PARSEHUB_DEFAULT_SPEC: tuple[str, str, str] = ("ParseHub", "ParseHub", "🕷️")
_PARSEHUB_HELP_FLAGS = frozenset({"-h", "--help"})
_PARSEHUB_ACTIONS: tuple[tuple[frozenset[str], tuple[str, str, str]], ...] = (
    (
        frozenset({"d", "dl", "download"}),
        ("ParseHub · 解析并下载", "ParseHub · Parse and download", "🕷️"),
    ),
    (frozenset({"p", "parse"}), ("ParseHub · 解析链接", "ParseHub · Parse link", "🕷️")),
    (frozenset({"ls", "platforms"}), ("ParseHub · 支持平台", "ParseHub · Platforms", "🗂️")),
    (frozenset({"set"}), ("ParseHub · 平台设置", "ParseHub · Platform settings", "⚙️")),
)


_PARSEHUB_VERBS = frozenset().union(*(aliases for aliases, _spec in _PARSEHUB_ACTIONS))


def _strip_parsehub_verb(detail: str) -> str:
    """Drop the subcommand the title already states, so the row reads once.

    ``ph ls`` renders as "ParseHub · 支持平台 / ls"; the verb in the detail is
    the same word the title just spent, so it goes. Text after it survives.
    """
    head, _sep, tail = (detail or "").lstrip().partition(" ")
    if head.lower() in _PARSEHUB_VERBS:
        return tail.lstrip()
    return detail


def _parsehub_spec(rest: list[str]) -> tuple[str, str, str]:
    """``(zh, en, emoji)`` for one ``ph`` call, keyed by its subcommand.

    ``rest`` is the argument list after the program name. Flags are skipped so
    ``ph -v d link`` still names the download; an unrecognised or absent verb
    keeps the plain ParseHub row, because the CLI prints its help for those.
    """
    if any(token in _PARSEHUB_HELP_FLAGS for token in rest):
        return "ParseHub · 查看帮助", "ParseHub · Help", "📖"
    words = [token for token in rest if not token.startswith("-")]
    if not words:
        # Bare ``ph`` / ``ph -v`` print usage or the version, not a parse.
        return "ParseHub · 查看帮助", "ParseHub · Help", "📖"
    verb = words[0].lower()
    for aliases, spec in _PARSEHUB_ACTIONS:
        if verb in aliases:
            return spec
    return _PARSEHUB_DEFAULT_SPEC


# ``gh`` is the GitHub CLI, but some of its calls never leave the machine.
# Those rows stay 🖥️ 终端命令 so 🐙 means "this talked to GitHub", not merely
# "this ran gh" (老大 2026-10-18).
_GH_LOCAL_COMMANDS = frozenset({"help", "completion", "config", "alias", "licenses"})
_GH_LOCAL_FLAGS = frozenset({"--help", "-h", "--version"})


def _gh_is_local_only(tokens: list[str]) -> bool:
    """True when a ``gh`` invocation cannot reach GitHub.

    Covers bare ``gh``, help/version flags anywhere, the help topic command,
    and the local-only tables (completion scripts, config, aliases, licenses,
    installed extensions). ``gh extension install`` and everything else still
    counts as a GitHub call.
    """
    if not tokens:
        return True  # bare ``gh`` prints its help text
    if any(token in _GH_LOCAL_FLAGS for token in tokens):
        return True
    words = [token for token in tokens if not token.startswith("-")]
    if not words:
        return True
    if words[0] in _GH_LOCAL_COMMANDS:
        return True
    # ``gh extension`` prints help; ``gh extension list`` reads the local dir.
    if words[0] == "extension":
        return len(words) == 1 or words[1] == "list"
    return False

# Only known entry points identify image generation. Inspecting a script or
# running its help is not generation, even when its filename contains image.
_IMAGE_SCRIPTS = {"gpt_image_gen.py": "GPT", "zimage_gen.py": "Zimage"}
_PYTHON_SCRIPT_FLAGS = frozenset({"-u", "-B", "-E", "-s", "-S", "-I", "-O", "-OO"})
_SHELL_PART_RE = re.compile(
    r"'[^']*'|\"(?:\\[\s\S]|[^\"\\])*\"|\\[\s\S]|(?<!\S)\#[^\n]*"
    r"|(?P<unsupported><<|`|\$\()|(?P<separator>&&|\|\||[;|\n])"
)
_IMAGE_HEREDOC_LIMIT = 128 * 1024
_LITERAL_CAT_HEREDOC_RE = re.compile(
    r"[ \t]*cat[ \t]+>[ \t]*"
    r"(?:'[A-Za-z0-9_./ -]+'|\"[A-Za-z0-9_./ -]+\"|[A-Za-z0-9_./-]+)"
    r"[ \t]+<<[ \t]*(?P<quote>['\"])(?P<delimiter>[A-Za-z_][A-Za-z0-9_]{0,63})"
    r"(?P=quote)[ \t]*"
)
_LITERAL_IMAGE_PATH_RE = re.compile(r"[A-Za-z0-9_./ -]+")
_IMAGE_HEREDOC_FLOW_RE = re.compile(r"(?<!>)&(?!&)")

# Words that can precede the real program on a command line.
_COMMAND_WRAPPERS = frozenset({"sudo", "env", "nohup", "time", "exec", "command", "nice"})
# Interpreters: the *next* token names the script the row should be about.
_SCRIPT_INTERPRETER_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|py|bash|sh|zsh|node|perl|ruby)(?:\.exe)?$", re.IGNORECASE)
_COMMAND_SEGMENT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\r?\n)\s*")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A CLI is often pinned to a variable on the same line — ``GH=/usr/local/bin/gh``
# or ``export GH=…`` — and then called as ``$GH api …``. Read literally the
# program name never appears, so those rows fell back to 🖥️ 终端命令
# (老大 2026-09-21).
_VAR_ASSIGN_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_VAR_REF_RE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")


def _shell_variables(command: str) -> dict[str, str]:
    """``NAME → value`` for every ``NAME=value`` / ``export NAME=value`` on the line."""
    variables: dict[str, str] = {}
    for token in (command or "").split():
        match = _VAR_ASSIGN_RE.match(token.rstrip(";"))
        if match is None:
            continue
        value = match.group(2).strip("'\"")
        # ``$(…)`` is a command substitution, not a program path.
        if value and not value.startswith("$("):
            variables[match.group(1)] = value
    return variables


def _resolve_var_token(token: str, variables: dict[str, str]) -> str:
    """``$GH`` / ``${GH}`` → its assigned value; anything else is returned unchanged."""
    ref = _VAR_REF_RE.match(token or "")
    if ref is None:
        return token
    value = variables.get(ref.group(1))
    if not value:
        return token
    # ``SSH_OPTS="-F /path"`` carries several words; only the first names a program.
    return value.split()[0]


def _listed_program_spec(
    raw_prog: str, rest: list[str], variables: dict[str, str],
) -> tuple[list[str], tuple[str, str, str]] | None:
    """Use the same shell tokens for branded tools as for ordinary commands."""
    entry = [raw_prog]
    if _SCRIPT_INTERPRETER_RE.fullmatch(raw_prog) and rest and not rest[0].startswith("-"):
        entry.append(os.path.basename(_resolve_var_token(rest[0], variables).replace("\\", "/")))
        rest = rest[1:]
    program = entry[-1].lower().removesuffix(".exe")
    if program in _PARSEHUB_PROGRAMS:
        return entry, _parsehub_spec(rest)
    spec = _TERMINAL_PROGRAM_SPECS.get(program)
    if spec is None or (program == "gh" and _gh_is_local_only(rest)):
        return None
    return entry, spec


def _command_segments_with_separators(command: str) -> list[tuple[str, list[str]]]:
    """Tokenize simple shell calls alongside the separator before each segment.

    Heredocs and command substitutions require a real shell parser; leave
    those as terminal work instead of guessing from their embedded text.
    """
    raw_segments: list[tuple[str, str]] = []
    start = 0
    sep_before = ""
    for match in _SHELL_PART_RE.finditer(command):
        if match.lastgroup == "unsupported":
            return []
        if match.lastgroup == "separator":
            raw_segments.append((sep_before, command[start:match.start()]))
            sep_before = match.group("separator")
            start = match.end()
    raw_segments.append((sep_before, command[start:]))
    result: list[tuple[str, list[str]]] = []
    try:
        for sep, segment in raw_segments:
            tokens = shlex.split(segment, comments=True)
            result.append((sep, tokens))
    except ValueError:
        return []  # Truncated previews or incomplete quoting are not evidence.
    return result


def _image_command_segments(command: str) -> list[list[str]]:
    """Tokenize simple shell calls without treating quoted code as commands.

    Heredocs and command substitutions require a real shell parser; leave
    those as terminal work instead of guessing from their embedded text.
    """
    return [tokens for _sep, tokens in _command_segments_with_separators(command)]


def _image_script_action(script: str, args: list[str]) -> tuple[str, str, str] | None:
    family = _IMAGE_SCRIPTS[script]
    if script == "zimage_gen.py":
        # Zimage's entry point consumes positional arguments, without argparse.
        if args and args[0].strip() and not args[0].startswith("-"):
            return f"{family} · 生成图片", f"{family} · Generate image", "🎨"
        return None

    positionals = []
    image = False
    options = True
    i = 0
    while i < len(args):
        arg = args[i]
        if options and arg == "--":
            options = False
        elif options and arg in ("-h", "--help"):
            return f"{family} · 查看帮助", f"{family} · Help", "📖"
        elif options and arg.startswith("-"):
            option, sep, value = arg.partition("=")
            if option not in ("--image", "--background", "--format", "--model"):
                return None
            if not sep:
                i += 1
                if i >= len(args) or args[i].startswith("-"):
                    return None
                value = args[i]
            if not value:
                return None
            image = image or option == "--image"
        else:
            positionals.append(arg)
        i += 1
    if not positionals or not positionals[0].strip() or len(positionals) > 4:
        return None
    if image:
        return f"{family} · 编辑图片", f"{family} · Edit image", "🎨"
    return f"{family} · 生成图片", f"{family} · Generate image", "🎨"


def _literal_cat_heredoc_tail(command: str) -> str | None:
    """Discard one literal prompt preparation, never treating its body as code.

    Only an initial ``cat > literal-path <<'DELIMITER'`` followed by one
    static known generator is supported. Optional ``cd &&`` and a head/tail
    output pipe cover the observed terminal shape; other flow stays unknown.
    The shared shell tokenizer and native-handler script detection stay intact.
    """
    if len(command) > _IMAGE_HEREDOC_LIMIT:
        return command  # The existing tokenizer rejects the unstripped heredoc.
    opener, newline, body = command.partition("\n")
    match = _LITERAL_CAT_HEREDOC_RE.fullmatch(opener.removesuffix("\r"))
    if not newline or match is None:
        return command
    closing = re.search(r"(?m)^" + re.escape(match["delimiter"]) + r"\r?(?:\n|\Z)", body)
    if closing is None:
        return None
    tail = body[closing.end():].strip(" \t\r\n")
    segments = _image_command_segments(tail)
    if not segments or any(not tokens for tokens in segments):
        return None
    separators = []
    start = 0
    for part in _SHELL_PART_RE.finditer(tail):
        if _IMAGE_HEREDOC_FLOW_RE.search(tail[start:part.start()]):
            return None
        if part.lastgroup == "separator":
            separators.append(part.group("separator"))
        start = part.end()
    if _IMAGE_HEREDOC_FLOW_RE.search(tail[start:]):
        return None
    if segments[0][0] == "cd":
        directory = segments[0][1:]
        if directory and directory[0] == "--":
            directory = directory[1:]
        if (len(directory) != 1 or not _LITERAL_IMAGE_PATH_RE.fullmatch(directory[0])
                or not separators or separators[0] != "&&"):
            return None
        segments, separators = segments[1:], separators[1:]
    if not segments or len(segments) > 2:
        return None
    if len(segments) == 2:
        if separators != ["|"] or segments[1][0] not in {"head", "tail"}:
            return None
    elif separators:
        return None
    tokens = segments[0]
    i = 0
    while i < len(tokens) and _ENV_ASSIGN_RE.match(tokens[i]):
        i += 1
    if i >= len(tokens) or not _LITERAL_IMAGE_PATH_RE.fullmatch(tokens[i]):
        return None
    program = os.path.basename(tokens[i])
    i += 1
    if re.fullmatch(r"(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?", program, re.IGNORECASE):
        while i < len(tokens) and tokens[i] in _PYTHON_SCRIPT_FLAGS:
            i += 1
        if i >= len(tokens) or not _LITERAL_IMAGE_PATH_RE.fullmatch(tokens[i]):
            return None
        program = os.path.basename(tokens[i])
    if program not in _IMAGE_SCRIPTS:
        return None
    return tail


def _terminal_image_spec(command: str) -> tuple[list[str], tuple[str, str, str]] | None:
    command = _literal_cat_heredoc_tail(command)
    if command is None:
        return None
    variables: dict[str, str] = {}
    help_match = None
    for tokens in _image_command_segments(command):
        i = 0
        if tokens and tokens[0] == "export":
            for token in tokens[1:]:
                if _ENV_ASSIGN_RE.match(token):
                    key, _, value = token.partition("=")
                    variables[key] = value
            continue
        while i < len(tokens):
            token = tokens[i]
            if _ENV_ASSIGN_RE.match(token):
                key, _, value = token.partition("=")
                variables[key] = value
            elif token not in _COMMAND_WRAPPERS:
                break
            i += 1
        if i >= len(tokens):
            continue
        program = os.path.basename(_resolve_var_token(tokens[i], variables).replace("\\", "/"))
        leading = [program]
        i += 1
        if re.fullmatch(r"(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?", program, re.IGNORECASE):
            while i < len(tokens) and tokens[i] in _PYTHON_SCRIPT_FLAGS:
                i += 1
            if i >= len(tokens):
                continue
            script = os.path.basename(_resolve_var_token(tokens[i], variables).replace("\\", "/"))
            leading.append(script)
            i += 1
        else:
            script = program
        if script not in _IMAGE_SCRIPTS:
            continue
        # Redirections/background markers are shell syntax, not prompt args.
        args = []
        while i < len(tokens):
            token = tokens[i]
            if re.match(r"^\d*(?:>>?|<)", token):
                if re.fullmatch(r"\d*(?:>>?|<)", token):
                    i += 1
            elif token != "&":
                args.append(token)
            i += 1
        action = _image_script_action(script, args)
        if action is not None:
            if action[2] == "🎨":
                return leading, action
            help_match = (leading, action)
    return help_match


# Shell boilerplate segments that set up environment/directory before the real
# work begins; skip them when deciding which program represents the command.
_TERMINAL_PREFIX_SEGMENTS = frozenset({
    "export", "set", "unset", "umask", "ulimit", "source", ".", "pushd", "popd",
})
# Control-flow keywords / function definitions whose body may not execute.
_SHELL_CONTROL_KEYWORDS = frozenset({
    "if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done",
    "case", "esac", "function", "select", "{", "}",
})
_PYTHON_BIN_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?$", re.IGNORECASE)
_PYTHON_ARG_FLAGS = frozenset({"-W", "-X"})
_SSH_ARG_FLAGS = frozenset({
    "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l",
    "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
})
_GIT_ARG_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"})
_DOCKER_ARG_FLAGS = frozenset({"-H", "--host", "--context", "--config", "-l", "--log-level"})
_SAFE_LABEL_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:@\-]{1,48}$")
_SAFE_SUBCMD_RE = re.compile(r"^[a-z][a-z0-9-]{0,20}$")

# Simple program -> (zh, en, emoji) mapping for common non-wrapper CLI tools.
_TERMINAL_SIMPLE_SPECS: dict[str, tuple[str, str, str]] = {
    # Local system and text operations. Their arguments are not file names.
    "pwd": ("查看当前目录", "Working directory", "📍"),
    "sed": ("文本处理", "Process text", "📝"),
    "awk": ("文本处理", "Process text", "📝"),
    "ps": ("查看进程", "List processes", "📊"),
    "top": ("查看进程", "List processes", "📊"),
    "htop": ("查看进程", "List processes", "📊"),
    "kill": ("终止进程", "Stop process", "🛑"),
    "pkill": ("终止进程", "Stop process", "🛑"),
    "free": ("查看内存", "Memory usage", "💾"),
    "uname": ("系统信息", "System information", "🖥️"),
    "hostname": ("系统信息", "System information", "🖥️"),
    "date": ("系统时间", "System time", "🕐"),
    "uptime": ("运行状态", "Uptime", "🕐"),
    "sleep": ("等待", "Wait", "⏳"),
    # Network speed / probe / diagnostics
    "speedtest": ("网络测速", "Speed test", "📶"),
    "speedtest-cli": ("网络测速", "Speed test", "📶"),
    "librespeed-cli": ("网络测速", "Speed test", "📶"),
    "fast": ("网络测速", "Speed test", "📶"),
    "iperf": ("网络测速", "Speed test", "📶"),
    "iperf3": ("网络测速", "Speed test", "📶"),
    "ookla": ("网络测速", "Speed test", "📶"),
    "ping": ("Ping 测速", "Ping", "📶"),
    "ping6": ("Ping 测速", "Ping", "📶"),
    "fping": ("Ping 测速", "Ping", "📶"),
    "tcping": ("Ping 测速", "Ping", "📶"),
    "mtr": ("路由追踪", "Traceroute", "📶"),
    "traceroute": ("路由追踪", "Traceroute", "📶"),
    "tracepath": ("路由追踪", "Traceroute", "📶"),
    "tracert": ("路由追踪", "Traceroute", "📶"),
    "dig": ("网络诊断 · dig", "Network · dig", "🌐"),
    "nslookup": ("网络诊断 · nslookup", "Network · nslookup", "🌐"),
    "whois": ("网络诊断 · whois", "Network · whois", "🌐"),
    "nmap": ("网络诊断 · nmap", "Network · nmap", "🌐"),
    "nc": ("网络诊断 · nc", "Network · nc", "🌐"),
    "netcat": ("网络诊断 · netcat", "Network · netcat", "🌐"),
    "ss": ("网络诊断 · ss", "Network · ss", "🌐"),
    "netstat": ("网络诊断 · netstat", "Network · netstat", "🌐"),
    # Remote transfer & HTTP
    "scp": ("SCP 传输", "SCP", "📡"),
    "sftp": ("SFTP 传输", "SFTP", "📡"),
    "rsync": ("Rsync 同步", "Rsync", "🔄"),
    "curl": ("HTTP 请求", "HTTP request", "🌐"),
    "http": ("HTTP 请求", "HTTP request", "🌐"),
    "xh": ("HTTP 请求", "HTTP request", "🌐"),
    "wget": ("下载文件", "Download", "⬇️"),
    "aria2c": ("下载文件", "Download", "⬇️"),
    # Shells, builds and deployment
    "pwsh": ("PowerShell", "PowerShell", "🖥️"),
    "powershell": ("PowerShell", "PowerShell", "🖥️"),
    "go": ("Go 工具链", "Go", "🛠️"),
    "cargo": ("Rust · Cargo", "Rust · Cargo", "🦀"),
    "make": ("Make 构建", "Make", "🛠️"),
    "terraform": ("Terraform", "Terraform", "🛠️"),
    "ansible": ("Ansible", "Ansible", "🛠️"),
    "ansible-playbook": ("Ansible 剧本", "Ansible playbook", "🛠️"),
    # Testing / linting
    "pytest": ("Pytest 测试", "Pytest", "🧪"),
    "vitest": ("Vitest 测试", "Vitest", "🧪"),
    "jest": ("Jest 测试", "Jest", "🧪"),
    "ruff": ("代码检查 · ruff", "Lint · ruff", "🔍"),
    "flake8": ("代码检查 · flake8", "Lint · flake8", "🔍"),
    "mypy": ("代码检查 · mypy", "Lint · mypy", "🔍"),
    "pyright": ("代码检查 · pyright", "Lint · pyright", "🔍"),
    "eslint": ("代码检查 · eslint", "Lint · eslint", "🔍"),
    "tsc": ("类型检查 · tsc", "Typecheck · tsc", "🔍"),
    # Package managers
    "pip": ("Pip 包管理", "Pip", "📦"),
    "pip3": ("Pip 包管理", "Pip", "📦"),
    "poetry": ("包管理 · poetry", "Package · poetry", "📦"),
    "conda": ("包管理 · conda", "Package · conda", "📦"),
    "npm": ("包管理 · npm", "Package · npm", "📦"),
    "pnpm": ("包管理 · pnpm", "Package · pnpm", "📦"),
    "yarn": ("包管理 · yarn", "Package · yarn", "📦"),
    "brew": ("包管理 · brew", "Package · brew", "📦"),
    "apt": ("包管理 · apt", "Package · apt", "📦"),
    "apt-get": ("包管理 · apt-get", "Package · apt-get", "📦"),
    "apk": ("包管理 · apk", "Package · apk", "📦"),
    # Containers / orchestration
    "docker-compose": ("Docker Compose", "Docker Compose", "🐳"),
    "kubectl": ("Kubernetes", "Kubernetes", "☸️"),
    "helm": ("Helm", "Helm", "☸️"),
    # Media / database / services
    "ffmpeg": ("媒体处理 · ffmpeg", "Media · ffmpeg", "🎬"),
    "ffprobe": ("媒体处理 · ffprobe", "Media · ffprobe", "🎬"),
    "yt-dlp": ("媒体下载 · yt-dlp", "Download · yt-dlp", "🎬"),
    "magick": ("图像处理 · magick", "Image · magick", "🖼️"),
    "sqlite3": ("数据库 · sqlite3", "Database · sqlite3", "🗄️"),
    "psql": ("数据库 · psql", "Database · psql", "🗄️"),
    "mysql": ("数据库 · mysql", "Database · mysql", "🗄️"),
    "redis-cli": ("数据库 · redis", "Database · redis", "🗄️"),
    "mongosh": ("数据库 · mongo", "Database · mongo", "🗄️"),
    "systemctl": ("服务管理 · systemctl", "Service · systemctl", "⚙️"),
    "journalctl": ("服务日志 · journalctl", "Logs · journalctl", "⚙️"),
    "pm2": ("服务管理 · pm2", "Service · pm2", "⚙️"),
    "supervisorctl": ("服务管理 · supervisor", "Service · supervisor", "⚙️"),
}


_WRAPPER_VALUE_FLAGS = {
    "sudo": {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "-D"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "sshpass": {"-p", "-f", "-d", "-P"},
}
_UV_RUN_VALUE_FLAGS = {
    "--with", "--with-editable", "--with-requirements", "--python", "-p", "--project",
    "--directory", "--package", "--group", "--extra", "--env-file", "--index", "--index-url",
}


def _skip_options(tokens: list[str], i: int, value_flags: set[str]) -> int:
    """Skip known separate values as well as attached options and the -- separator."""
    while i < len(tokens) and tokens[i].startswith("-"):
        flag = tokens[i]
        i += 1
        if flag == "--":
            break
        if flag in value_flags:
            i += 1
    return i


def _strip_program_wrappers(tokens: list[str], variables: dict[str, str]) -> int:
    """Advance past leading env assignments and wrapper commands (sudo/env/timeout)."""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _ENV_ASSIGN_RE.match(token):
            key, _, value = token.partition("=")
            variables[key] = value
            i += 1
            continue
        base = os.path.basename(_resolve_var_token(token, variables).replace("\\", "/")).lower().removesuffix(".exe")
        if base not in _COMMAND_WRAPPERS and base not in _WRAPPER_VALUE_FLAGS:
            break
        i = _skip_options(tokens, i + 1, _WRAPPER_VALUE_FLAGS.get(base, set()))
        if base == "timeout" and i < len(tokens) and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tokens[i]):
            i += 1
    return i


def _is_usable_label_token(token: str) -> bool:
    if not token or token.startswith(("-", "$")) or token.endswith("..."):
        return False
    return bool(_SAFE_LABEL_TOKEN_RE.fullmatch(token))


def _classify_python_call(
    raw_prog: str, rest: list[str], variables: dict[str, str],
) -> tuple[list[str], tuple[str, str, str]]:
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in _PYTHON_SCRIPT_FLAGS:
            i += 1
            continue
        if tok in _PYTHON_ARG_FLAGS:
            i += 2
            continue
        if tok == "-m" and i + 1 < len(rest):
            mod = rest[i + 1].strip()
            mod_lower = mod.lower()
            if mod_lower == "pytest":
                return [raw_prog, mod], ("Pytest 测试", "Pytest", "🧪")
            if mod_lower in ("pip", "pip3"):
                return [raw_prog, mod], ("Pip 包管理", "Pip", "📦")
            if mod_lower == "unittest":
                return [raw_prog, mod], ("单元测试", "Unittest", "🧪")
            if _is_usable_label_token(mod):
                return [raw_prog, mod], (f"Python · {mod}", f"Python · {mod}", "🐍")
            return [raw_prog], ("Python", "Python", "🐍")
        if tok == "-":
            return [], ("Python · 内联脚本", "Python · Inline script", "🐍")
        if tok == "-c":
            return [raw_prog], ("Python 代码", "Python inline", "🐍")
        if tok.startswith("-"):
            return [raw_prog], ("Python", "Python", "🐍")
        resolved = _resolve_var_token(tok, variables)
        if resolved.startswith("$") or resolved.endswith("..."):
            return [raw_prog], ("Python", "Python", "🐍")
        script = os.path.basename(resolved.replace("\\", "/"))
        if _is_usable_label_token(script):
            return [raw_prog, script], (f"Python · {script}", f"Python · {script}", "🐍")
        return [raw_prog], ("Python", "Python", "🐍")
    return [raw_prog], ("Python", "Python", "🐍")


def _classify_ssh_call(
    raw_prog: str, rest: list[str], variables: dict[str, str],
) -> tuple[list[str], tuple[str, str, str]]:
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("$"):
            resolved = _resolve_var_token(tok, variables)
            if resolved.startswith("-"):
                i += 1
                continue
            tok = resolved
        if tok == "--":
            i += 1
            if i >= len(rest):
                break
            tok = _resolve_var_token(rest[i], variables)
        elif tok in _SSH_ARG_FLAGS:
            i += 2
            continue
        elif tok.startswith("-"):
            i += 1
            continue
        target = tok.rsplit("@", 1)[-1].strip("[]")
        if _is_usable_label_token(target):
            return [raw_prog], (f"SSH · {target}", f"SSH · {target}", "🔐")
        break
    return [raw_prog], ("SSH 远程", "SSH", "🔐")


def _classify_subcommand_cli(
    raw_prog: str,
    rest: list[str],
    *,
    brand: str,
    emoji: str,
    arg_flags: frozenset[str],
    compose_two_words: bool = False,
) -> tuple[list[str], tuple[str, str, str]]:
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in arg_flags:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        sub = tok.lower()
        if _SAFE_SUBCMD_RE.fullmatch(sub):
            if compose_two_words and sub == "compose":
                j = i + 1
                while j < len(rest) and rest[j].startswith("-"):
                    j += 1
                if j < len(rest) and _SAFE_SUBCMD_RE.fullmatch(rest[j].lower()):
                    sub = f"compose {rest[j].lower()}"
            label = f"{brand} · {sub}"
            return [raw_prog], (label, label, emoji)
        break
    return [raw_prog], (brand, brand, emoji)


def _classify_node_call(
    raw_prog: str, prog_lower: str, rest: list[str], variables: dict[str, str],
) -> tuple[list[str], tuple[str, str, str]]:
    brand = {"node": "Node", "tsx": "TSX", "ts-node": "ts-node", "bun": "Bun", "deno": "Deno"}.get(prog_lower, "Node")
    for tok in rest:
        if tok.startswith("-"):
            continue
        resolved = _resolve_var_token(tok, variables)
        script = os.path.basename(resolved.replace("\\", "/"))
        if _is_usable_label_token(script) and script.lower().endswith((".js", ".mjs", ".cjs", ".ts", ".mts")):
            return [raw_prog, script], (f"{brand} · {script}", f"{brand} · {script}", "🟢")
        break
    return [raw_prog], (brand, brand, "🟢")


def _classify_shell_script(
    raw_prog: str, rest: list[str], variables: dict[str, str],
) -> tuple[list[str], tuple[str, str, str]] | None:
    for tok in rest:
        if tok in ("-c", "-s"):
            return None
        if tok.startswith("-"):
            continue
        resolved = _resolve_var_token(tok, variables)
        script = os.path.basename(resolved.replace("\\", "/"))
        if _is_usable_label_token(script) and script.lower().endswith((".sh", ".bash", ".zsh")):
            return [raw_prog, script], (f"脚本 · {script}", f"Script · {script}", "📜")
        return None
    return None


def _classify_segment_tokens(
    tokens: list[str], variables: dict[str, str], *, depth: int = 0, heredoc: bool = False,
) -> tuple[list[str], tuple[str, str, str]] | None:
    if not tokens or depth > 4:
        return None
    if tokens[0] in _SHELL_CONTROL_KEYWORDS or tokens[0].endswith("()"):
        return None
    if tokens[0] == "export":
        for tok in tokens[1:]:
            if _ENV_ASSIGN_RE.match(tok):
                key, _, value = tok.partition("=")
                variables[key] = value
        return None
    i = _strip_program_wrappers(tokens, variables)
    if i >= len(tokens):
        return None
    resolved_prog = _resolve_var_token(tokens[i], variables)
    if resolved_prog.startswith("$"):
        return None
    raw_prog = os.path.basename(resolved_prog.replace("\\", "/"))
    prog = raw_prog.lower().removesuffix(".exe")
    if not prog or prog in _TERMINAL_PREFIX_SEGMENTS:
        return None
    rest = tokens[i + 1:]
    if heredoc and prog != "uv" and not _PYTHON_BIN_RE.fullmatch(prog):
        return None
    listed = _listed_program_spec(raw_prog, rest, variables)
    if listed is not None:
        return listed

    if _PYTHON_BIN_RE.fullmatch(prog):
        # Without an explicit script/module, Python reads the here-document as '-'.
        return _classify_python_call(raw_prog, [*rest, "-"] if heredoc else rest, variables)
    if prog.endswith(".py") and _is_usable_label_token(raw_prog):
        return [raw_prog], (f"Python · {raw_prog}", f"Python · {raw_prog}", "🐍")
    if prog == "ssh":
        return _classify_ssh_call(raw_prog, rest, variables)
    if prog == "git":
        return _classify_subcommand_cli(raw_prog, rest, brand="Git", emoji="🌿", arg_flags=_GIT_ARG_FLAGS)
    if prog in ("docker", "podman"):
        return _classify_subcommand_cli(
            raw_prog, rest, brand="Docker" if prog == "docker" else "Podman",
            emoji="🐳", arg_flags=_DOCKER_ARG_FLAGS, compose_two_words=True,
        )
    if prog == "uv":
        if rest and rest[0] == "run" and len(rest) > 1:
            start = _skip_options(rest, 1, _UV_RUN_VALUE_FLAGS)
            inner = _classify_segment_tokens(rest[start:], variables, depth=depth + 1, heredoc=heredoc)
            if inner is not None:
                return [raw_prog, "run", *inner[0]], inner[1]
        return [raw_prog], ("包管理 · uv", "Package · uv", "📦")
    if prog in ("node", "tsx", "ts-node", "bun", "deno"):
        return _classify_node_call(raw_prog, prog, rest, variables)
    if prog in ("bash", "sh", "zsh"):
        # Only -c's next argument is executable shell text, not the positional
        # arguments after it. Never evaluate the string or expand substitutions.
        for index, flag in enumerate(rest):
            if flag in ("--login", "--noprofile", "--norc"):
                continue
            if not re.fullmatch(r"-[leuxic]+", flag):
                break
            if "c" in flag:
                if index + 1 >= len(rest):
                    return None
                return _terminal_semantic_spec(rest[index + 1], depth=depth + 1)
        return _classify_shell_script(raw_prog, rest, variables)
    if prog.endswith((".sh", ".bash", ".zsh")) and _is_usable_label_token(raw_prog):
        return [raw_prog], (f"脚本 · {raw_prog}", f"Script · {raw_prog}", "📜")
    operation = file_operation(prog, rest)
    if operation is not None:
        # The translated action does not identify the original executable.
        return [], operation
    simple = _TERMINAL_SIMPLE_SPECS.get(prog)
    if simple is not None:
        return [raw_prog], simple
    return None


_LOOP_SPEC = ("循环执行", "Loop", "🔄")
_HEREDOC_START = re.compile(r"<<-?[ \t]*(['\"]?)[A-Za-z_][\w.-]*\1(?=\s|[;|<>]|$)")
_MORE_COMMANDS = re.compile(r" \+ ([1-9][0-9]{0,5}) commands?\s*$")
_SEQUENTIAL_SEPARATORS = frozenset({"&&", ";", "\n"})
# Quick filesystem prep/cleanup commands that often precede a long-running task
# in one chained shell call (e.g. ``rm -f old.png && python3 gen.py``).
_PREP_FILE_OPS = frozenset({
    "rm", "unlink", "rmdir", "mkdir", "touch", "cp", "mv", "ln", "chmod", "chown",
})
_ARCHIVE_FILE_OPS = frozenset({"tar", "zip", "unzip"})
_TRIVIAL_FOLLOWUP_OPS = frozenset({
    "pwd", "date", "uname", "hostname", "uptime", "free", "ps",
})


def _segment_program(tokens: list[str], variables: dict[str, str]) -> tuple[str, list[str]]:
    """Resolved basename and remaining args after env assignments and wrappers."""
    preview_vars = dict(variables)
    i = _strip_program_wrappers(tokens, preview_vars)
    if i >= len(tokens):
        return "", []
    resolved = _resolve_var_token(tokens[i], preview_vars)
    if resolved.startswith("$"):
        return "", []
    raw_prog = os.path.basename(resolved.replace("\\", "/"))
    return raw_prog.lower().removesuffix(".exe"), tokens[i + 1:]


def _is_substantive_followup(prog: str, spec: tuple[list[str], tuple[str, str, str]]) -> bool:
    """True when ``prog`` is a real workload worth promoting after a prep file op."""
    if not prog or prog in _PREP_FILE_OPS or prog in _TRIVIAL_FOLLOWUP_OPS:
        return False
    if prog in _ARCHIVE_FILE_OPS:
        return True
    if prog in _FILE_LABELS:
        return False
    if prog in ("bash", "sh", "zsh") and not spec[0]:
        return False
    return True


def _terminal_semantic_spec(command: str, *, depth: int = 0) -> tuple[list[str], tuple[str, str, str]] | None:
    """Classify the outer invocation, never commands embedded in data or loop bodies."""
    if depth > 4:
        return None
    if re.match(r"\s*(?:for|while|until)\s+\S", command):
        return [], _LOOP_SPEC
    heredoc = False
    if "<<" in command:
        for part in _SHELL_PART_RE.finditer(command):
            if part.lastgroup != "unsupported":
                continue
            if not _HEREDOC_START.match(command, part.start()):
                return None
            # Only the existing, tightly validated cat + generator form may
            # look past a delimiter. Otherwise discard even a truncated body.
            if _LITERAL_CAT_HEREDOC_RE.match(command):
                return _terminal_image_spec(command)
            command = command[:part.start()]
            heredoc = True
            break
    # POSIX shlex would otherwise eat backslashes in unquoted Windows paths.
    command = re.sub(r"(?<!\S)[A-Za-z]:\\[^\s;|&'\"]+", lambda m: m[0].replace("\\", "/"), command)
    segments = [
        (sep, tokens)
        for sep, tokens in _command_segments_with_separators(command)
        if tokens
    ]
    if not segments:
        return None
    for _sep, tokens in segments:
        if tokens[0] in ("for", "while", "until"):
            return [], _LOOP_SPEC
        if tokens[0] in _SHELL_CONTROL_KEYWORDS or tokens[0].endswith("()"):
            return None
    if not heredoc and any(script in command for script in _IMAGE_SCRIPTS):
        image = _terminal_image_spec(command)
        if image is not None:
            return image
    variables: dict[str, str] = {}
    prep_spec: tuple[list[str], tuple[str, str, str]] | None = None
    for index, (sep_before, tokens) in enumerate(segments):
        last = index == len(segments) - 1
        if prep_spec is not None and sep_before not in _SEQUENTIAL_SEPARATORS:
            return prep_spec
        if tokens[0] == "cd" and not last:
            continue  # cd is only setup in 'cd /app && python train.py'.
        prog, rest = _segment_program(tokens, variables)
        spec = _classify_segment_tokens(tokens, variables, depth=depth, heredoc=heredoc and last)
        if spec is None:
            continue
        if prep_spec is None:
            if (
                not last
                and prog in _PREP_FILE_OPS
                and not (rest and rest[0] in ("--help", "--version"))
            ):
                prep_spec = spec
                continue
            return spec
        if _is_substantive_followup(prog, spec):
            main_zh, main_en, main_emoji = spec[1]
            if " → " in main_zh:
                return spec
            prep_zh, prep_en, _ = prep_spec[1]
            short_zh = prep_zh.split(" · ", 1)[0]
            short_en = prep_en.split(" · ", 1)[0]
            return spec[0], (f"{short_zh} → {main_zh}", f"{short_en} → {main_en}", main_emoji)
        if prog in _PREP_FILE_OPS:
            continue
        return prep_spec
    return prep_spec


@lru_cache(maxsize=512)
def _cached_terminal_program_spec(command: str) -> tuple[tuple[str, ...], tuple[str, str, str]] | None:
    """Memoised shell analysis for one command line.

    ``build_display_steps`` resolves every row four times (title, emoji,
    brand, alias stripping) and each resolution re-runs ``shlex.split`` and
    the segment walker. Profiling 20 terminal rows showed ~2.5 ms per render,
    45 % of it inside ``shlex``. The command string is the only input that
    affects the result, so caching by it makes repeat renders free.
    """
    spec = _terminal_semantic_spec(command)
    if spec is None:
        return None
    entry, resolved = spec
    return tuple(entry), resolved


def _terminal_program_spec(name: str | None, detail: str | None, args: dict[str, Any] | None = None) -> tuple[list[str], tuple[str, str, str]] | None:
    """Cached terminal-program resolution (memoised by command line).

    Returns a fresh list for ``leading_tokens`` so callers cannot corrupt the
    cached tuple.
    """
    if not name or _normalize_tool_name(name) != "terminal":
        return None
    if isinstance(args, dict) and args.get("_hls_image_generate") is True:
        en, zh = _tool_display_names("image_generate", args=args)
        return [], (zh, en, "🎨")
    command = _terminal_command_text(name, detail, args)
    if not command:
        return None
    if merged := _merged_preview(detail):
        # Keep the first operation for grouped previews, but preserve a
        # confirmed cleanup → workload pair when full arguments are available.
        first = merged.string[:merged.start()]
        if command == detail or (command.startswith(first) and re.match(r"[ \t]*(?:[;|\r\n]|&&)", command[len(first):])):
            if command != detail:
                pair = _cached_terminal_program_spec(command)
                if pair and " → " in pair[1][0]:
                    return list(pair[0]), pair[1]
            command = first
    cached = _cached_terminal_program_spec(command)
    if cached is None:
        return None
    entry, resolved = cached
    return list(entry), resolved


_CODE_TOOL_NAMES = frozenset({"execute_code", "browser_exec"})
_CODE_OP_LABELS: dict[str, tuple[str, str, str]] = {
    "web_search": ("Search", "联网搜索", "🔍"),
    "web_extract": ("Fetch web page", "抓取网页", "🌐"),
    "read_file": ("Read", "读取文件", "📄"),
    "http": ("HTTP request", "HTTP 请求", "🌐"),
    "navigate": ("Browser · Open page", "浏览器 · 打开网页", "🌐"),
    "page": ("Browser · Read page", "浏览器 · 读取页面", "🌐"),
}


def _code_source(name: str | None, detail: str | None, args: dict[str, Any] | None) -> str:
    if not name or _normalize_tool_name(name) not in _CODE_TOOL_NAMES:
        return ""
    if isinstance(args, dict):
        for key in ("code", "script"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return detail if isinstance(detail, str) else ""


def _code_terminal_label(command: str) -> tuple[str, str, str, str, bool]:
    alias = _terminal_program_spec("terminal", command, {"command": command}) if command else None
    if alias is not None:
        zh, en, emoji = alias[1]
        detail, _ = _step_detail(
            ToolStep(name="terminal", status="running", detail=command, args={"command": command}), "command",
        )
        return en, zh, emoji, detail or _oneline_clip(command, _DETAIL_MAX_CHARS), en == "GitHub" or en.endswith(" → GitHub")
    return "Terminal", "终端命令", "🖥️", _oneline_clip(command, _DETAIL_MAX_CHARS), False


@lru_cache(maxsize=256)
def _cached_code_label(normalized: str, code: str) -> _CodeLabel | None:
    operations = tuple(code_operations(code, browser=normalized == "browser_exec"))
    if not operations:
        return None
    if normalized == "browser_exec":
        chosen = next((op for op in operations if op.name == "navigate"), None)
        if chosen is None:
            chosen = next((op for op in operations if op.name == "page"), None)
        if chosen is None:
            return None
        en, zh, emoji = _CODE_OP_LABELS[chosen.name]
        return _CodeLabel(en, zh, emoji, chosen.target)

    entries: list[tuple[str, str, str, str, str | None]] = []
    kinds: dict[str, int] = {}
    for op in operations:
        if op.name == "terminal":
            en, zh, emoji, detail, github = _code_terminal_label(op.target)
            entry = (en, zh, emoji, detail, "github" if github else None)
        elif op.name in _CODE_OP_LABELS:
            en, zh, emoji = _CODE_OP_LABELS[op.name]
            target = _basename_only(op.target) if op.name == "read_file" else op.target
            entry = (en, zh, emoji, target, None)
        else:
            continue
        index = kinds.get(op.name)
        if index is None:
            if len(entries) == 2:
                continue
            kinds[op.name] = len(entries)
            entries.append(entry)
        elif op.name == "terminal" and entries[index][0] == "Terminal" and entry[0] != "Terminal":
            entries[index] = entry  # Prefer a concrete inner command over an unknown one.
    if not entries:
        return None
    if len(entries) == 1:
        en, zh, emoji, detail, brand = entries[0]
        return _CodeLabel(en, zh, emoji, detail, brand)
    first, second = entries
    def short(title: str) -> str:
        return title.split(" · ", 1)[0]
    detail = first[3] or second[3]
    return _CodeLabel(
        f"{short(first[0])} + {short(second[0])}", f"{short(first[1])} + {short(second[1])}",
        first[2], detail, first[4] or second[4],
    )


def _code_label(name: str | None, detail: str | None = None, args: dict[str, Any] | None = None) -> _CodeLabel | None:
    if not name:
        return None
    normalized = _normalize_tool_name(name)
    code = _code_source(name, detail, args)
    return _cached_code_label(normalized, code) if code else None


def _merged_preview(detail: str | None) -> re.Match[str] | None:
    """Hermes reports extra commands in its one-line preview, not in shell syntax."""
    if not detail or " + " not in detail or "\n" in detail or "<<" in detail or " #" in detail:
        return None
    return _MORE_COMMANDS.search(detail)


def _terminal_command_text(name: str | None, detail: str | None, args: dict[str, Any] | None) -> str:
    """The full command line when Hermes handed over the arguments, else the preview."""
    if isinstance(args, dict) and name and _normalize_tool_name(name) == "terminal":
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            return command
    return detail or ""


_DETAIL_MAX_CHARS = 120
_FULL_DETAIL_MAX_CHARS = 2400


def _oneline_clip(text: str, limit: int = _DETAIL_MAX_CHARS) -> str:
    """Collapse whitespace and tail-truncate with ``...`` (mirrors Hermes's preview shape)."""
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(limit - 3, 0)] + "..."


# ── OpenViking: knowledge base vs. memories ───────────────────────────────
# ``viking://resources/…`` is the imported knowledge base; everything under
# ``viking://user/…`` is memory. Hermes's preview never carries ``uri`` (it
# is not a preview key), so this needs the arguments too.
_VIKING_RESOURCE_PREFIX = "viking://resources/"
_VIKING_KNOWLEDGE_SPECS: dict[str, tuple[str, str, str]] = {
    "viking_read": ("OpenViking · 知识库", "OpenViking · Knowledge base", "📖"),
    "viking_browse": ("OpenViking · 浏览知识库", "OpenViking · Browse knowledge base", "📖"),
}


def _viking_uri(detail: str | None, args: dict[str, Any] | None) -> str:
    if isinstance(args, dict):
        for key in ("uri", "path"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        uris = args.get("uris")
        if isinstance(uris, list):
            for value in uris:
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return (detail or "").strip()


def _viking_knowledge_spec(name: str | None, detail: str | None, args: dict[str, Any] | None) -> tuple[str, str, str] | None:
    """Spec when a Viking read/browse targets the knowledge base rather than memories."""
    if not name:
        return None
    spec = _VIKING_KNOWLEDGE_SPECS.get(_normalize_tool_name(name))
    if spec is None:
        return None
    if not _viking_uri(detail, args).lower().startswith(_VIKING_RESOURCE_PREFIX):
        return None
    return spec


def _matches_program(text: str, program: str, variables: dict[str, str]) -> bool:
    """Does this command token name ``program`` (after resolving ``$VAR``)?"""
    candidate = _resolve_var_token(text.strip("'\"").rstrip(";"), variables)
    return os.path.basename(candidate.replace("\\", "/")).lower() == program.lower()


def _restart_at_program(detail: str, program: str, variables: dict[str, str]) -> str | None:
    """Text after the segment head of the first segment that runs ``program``.

    A command can pin the CLI to a variable and only call it in a later
    segment (``GH=/usr/local/bin/gh; echo …; $GH api …``), so a plain
    left-to-right strip never reaches it.
    """
    for segment in _COMMAND_SEGMENT_RE.split(detail):
        tokens = [t for t in segment.split() if t]
        i = 0
        while i < len(tokens) and (_ENV_ASSIGN_RE.match(tokens[i]) or tokens[i].startswith("-")):
            i += 1
        if i < len(tokens) and _matches_program(tokens[i], program, variables):
            return " ".join(tokens[i + 1:])
    return None


def _strip_leading_program(detail: str, leading: list[str], variables: dict[str, str] | None = None) -> str:
    """Drop the matched program/script tokens from a (sanitised) command line."""
    variables = variables or {}
    rest = (detail or "").lstrip()
    for token in leading:
        head, _sep, tail = rest.partition(" ")
        if _matches_program(head, token, variables):
            rest = tail.lstrip()
            continue
        jumped = _restart_at_program(rest, token, variables)
        if jumped is None:
            return detail
        rest = jumped
    return rest


def _prepared_image_detail(command: str, leading: list[str]) -> str:
    """Keep only generator arguments from a confirmed heredoc tail."""
    if not leading:
        return ""
    for tokens in _image_command_segments(command):
        i = 0
        while i < len(tokens) and _ENV_ASSIGN_RE.match(tokens[i]):
            i += 1
        for program in leading:
            while i < len(tokens) and tokens[i] in _PYTHON_SCRIPT_FLAGS:
                i += 1
            if i >= len(tokens) or not _matches_program(tokens[i], program, {}):
                break
            i += 1
        else:
            return shlex.join(tokens[i:])
    return ""

# ── Emoji shown beside the spinner while a tool runs ──────────────────────
# Resolved in two layers. The icon token already encodes the design's own
# grouping, so keying off it covers both _TOOL_SPECS and the legacy
# _TOOL_DESCRIPTORS without a per-tool entry; the by-name table above it only
# holds the cases where one token spans unrelated tools (memory and cron both
# sit on time_outlined, every media tool on report_outlined).
_TOOL_EMOJI_BY_NAME: dict[str, str] = {
    "memory": "🧠",
    "hindsight_retain": "👁️",
    "hindsight_recall": "👁️",
    "hindsight_reflect": "👁️",
    "viking_search": "📖",
    "viking_read": "📖",
    "viking_browse": "📖",
    "viking_remember": "📖",
    "viking_forget": "📖",
    "viking_add_resource": "📖",
    "cronjob": "⏰",
    "clarify": "❓",
    "todo": "📋",
    "execute_code": "⚡",
    "web_extract": "🌐",
    "vision_analyze": "👁️",
    "video_analyze": "🎬",
    "image_generate": "🎨",
    "video_generate": "🎬",
    "text_to_speech": "🔊",
    "send_message": "💬",
    "react_to_message": "💬",
    # ── v1.6.29: one colourful emoji per tool ─────────────────────────────
    # Feather/Lark standard_icon tokens are monochrome line art, so a row
    # built from them is grey no matter which token is picked. Emoji carry
    # their own colour, and the spinner row has always used them — these
    # entries extend that to every tool so the panel steps match.
    # Grouped by family; within a family no emoji repeats, so two rows are
    # never ambiguous. Values here override _TOOL_EMOJI_BY_ICON.
    # ── Feishu gateway ──
    "process_manage": "⚙️",
    "todo_list": "📋",
    "cronjob_manage": "⏰",
    "manage_connections": "🔌",
    "computer_use": "🖱️",
    # ── Browser credential vault ──
    "browser_vault_list": "🗂️",
    "browser_vault_unlock": "🔓",
    "browser_vault_fill": "⌨️",
    "browser_vault_save_login": "💾",
    "browser_vault_enter_code": "🔢",
    # ── Kanban ──
    "kanban_show": "👀",
    "kanban_list": "🗒️",
    "kanban_complete": "✅",
    "kanban_block": "⛔",
    "kanban_request_review": "📤",
    "kanban_request_changes": "↩️",
    "kanban_heartbeat": "💓",
    "kanban_comment": "🗨️",
    "kanban_create": "➕",
    "kanban_link": "🔗",
    "kanban_unblock": "🔄",
    "kanban_attach": "📎",
    "kanban_attach_url": "🌐",
    "kanban_attachments": "📂",
    # ── Spotify ──
    "spotify_playback": "▶️",
    "spotify_devices": "🔊",
    "spotify_queue": "📜",
    "spotify_search": "🔎",
    "spotify_playlists": "🎵",
    "spotify_albums": "💿",
    "spotify_library": "📚",
    # ── Discord / Yuanbao ──
    "discord": "💬",
    "discord_admin": "🛡️",
    "yb_query_group_info": "👥",
    "yb_query_group_members": "👤",
    "yb_send_dm": "✉️",
    "yb_search_sticker": "😀",
    "yb_send_sticker": "🎴",
    # ── Desktop GUI ──
    "annotate_preview": "📝",
    "apply_layout": "🖼️",
    "close_preview": "✖️",
    "desktop_preview": "🪟",
    "desktop_project": "📁",
    "drive_preview": "☁️",
    "gui_tour": "🧭",
    "show_tip": "💡",
    # ── xAI video ──
    "xai_video_edit": "✂️",
    "xai_video_extend": "➡️",
    # ── Hermes internals ──
    "allowlist": "🚧",
    "secrets": "🔑",
    "session_title": "🏷️",
    "example_tool": "🧪",
    "plugin_structured_output": "🧬",
    # ── Home Assistant / tool discovery ──
    # These sit on setting-inter_outlined, whose 🧩-tier fallback (🔧) is also
    # _DEFAULT_TOOL_EMOJI — without an override they read as "unknown tool".
    "ha_list_entities": "🏠",
    "ha_get_state": "📟",
    "ha_list_services": "🛎️",
    "ha_call_service": "🎛️",
    "setup_mcp": "🛠️",
    "tool_describe": "📖",
    "tool_call": "🎯",
}
_TOOL_EMOJI_BY_ICON: dict[str, str] = {
    "setting_outlined": "🖥️",
    "file-link-text_outlined": "📄",
    "edit_outlined": "✏️",
    "doc-search_outlined": "🔎",
    "search_outlined": "🔍",
    "language_outlined": "🌐",
    "app-default_outlined": "🧩",
    "setting-inter_outlined": "🔧",
    "time_outlined": "⏰",
    "robot_outlined": "🤖",
    "list-check_outlined": "📋",
    "report_outlined": "📊",
    "browser-mac_outlined": "🌐",
    "folder_outlined": "📁",
    "info_outlined": "💡",
}

_DEFAULT_TOOL_EMOJI = "🔧"

# Media-generation rows own the live status line: Hermes can batch a
# generation call with a side tool (``read_file`` / ``terminal``), and the
# side tool is recorded *after* the generation step. The sticky "latest step"
# rule then read 📄 读取文件 for the whole render while the card was really
# waiting on 🎨 GPT · 生成图片 (老大 2026-10-11, CC ca profile).
_GENERATION_EMOJI = frozenset({"🎨", "🎬"})

def _tool_emoji(name: str | None, detail: str | None = None, args: dict[str, Any] | None = None) -> str:
    """Emoji for a raw tool name — never empty, so the row can't jump around.

    ``detail`` is the tool's preview and ``args`` its arguments; for
    ``terminal`` they can promote a listed program to its own emoji.
    """
    if not name:
        return _DEFAULT_TOOL_EMOJI
    code = _code_label(name, detail, args)
    if code is not None:
        return code.emoji
    aliased = _terminal_program_spec(name, detail, args)
    if aliased is not None:
        return aliased[1][2]
    knowledge = _viking_knowledge_spec(name, detail, args)
    if knowledge is not None:
        return knowledge[2]
    magpie = _magpie_mcp_spec(name, args)
    if magpie is not None:
        return magpie[2]
    direct = _TOOL_EMOJI_BY_NAME.get(_normalize_tool_name(name))
    if direct:
        return direct
    desc = _resolve_tool_descriptor(name)
    if desc is not None:
        return _TOOL_EMOJI_BY_ICON.get(str(desc.get("icon") or ""), _DEFAULT_TOOL_EMOJI)
    return _DEFAULT_TOOL_EMOJI

def _tool_brand(name: str | None, detail: str | None = None, args: dict[str, Any] | None = None) -> str | None:
    """Bundled artwork for a tool row, when an emoji is not enough.

    ``gh`` rows get the real GitHub mark instead of 🐙. Resolution mirrors
    :func:`_tool_emoji`, so the artwork only appears on the same calls that
    would have shown the octopus — a local ``gh --version`` keeps 🖥️.
    """
    code = _code_label(name, detail, args)
    if code is not None:
        return code.brand
    aliased = _terminal_program_spec(name, detail, args)
    if aliased is None:
        return None
    # Spec tuple is ``(zh, en, emoji)`` — index rather than unpack so the
    # ordering can't silently drift into the wrong name here.
    if aliased[1][1] == "GitHub" or aliased[1][1].endswith(" → GitHub"):
        return "github"
    return None

def _spec_to_descriptor(name: str, spec: tuple[str, str, str, str | None, bool]) -> dict[str, Any]:
    zh, en, icon, sanitizer, no_result = spec
    return {
        "aliases": [name],
        "icon": icon,
        "title": en,
        "title_zh": zh,
        "sanitizer": sanitizer,
        "no_result": no_result,
    }

def _resolve_tool_descriptor(name: str | None) -> dict[str, Any] | None:
    """Exact spec first, then the legacy alias-prefix table as a fallback."""
    if not name:
        return None
    normalized = _normalize_tool_name(name)
    spec = _TOOL_SPECS.get(normalized)
    if spec is not None:
        return _spec_to_descriptor(normalized, spec)
    magpie = _magpie_mcp_spec(normalized)
    if magpie is not None:
        return {
            "aliases": [normalized],
            "icon": "report_outlined",
            "title": magpie[1],
            "title_zh": magpie[0],
            "sanitizer": None,
            "no_result": True,
        }
    for desc in _TOOL_DESCRIPTORS:
        for alias in desc["aliases"]:
            if normalized == alias or normalized.startswith(f"{alias}_"):
                return desc
    return None

def _humanize_tool_name(name: str) -> str:
    # MCP tools arrive as mcp__<server>__<tool>; the bare underscore split
    # would render "Mcp  server  tool" with doubled spaces.
    if name.startswith("mcp__"):
        parts = [p for p in name[len("mcp__"):].split("__") if p]
        if parts:
            return " · ".join(p.replace("_", " ").strip() for p in parts)
    cleaned = name.replace("-", " ").replace("_", " ").strip()
    if not cleaned:
        return "Tool"
    return cleaned[0].upper() + cleaned[1:]

def _tool_display_names(name: str | None, detail: str | None = None, args: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return ``(en, zh)`` display names for a raw tool name.

    ``detail`` is the tool's preview and ``args`` its arguments; for
    ``terminal`` they can promote a listed program to its own title, and for
    Viking reads a knowledge-base URI switches the label.
    """
    if not name:
        return "Tool", "工具"
    if _normalize_tool_name(name) == "image_generate" and isinstance(args, dict):
        model = str(args.get("model") or "").strip().lower()
        if re.fullmatch(r"(?:[a-z0-9_.-]+/)*z[-_ ]?image(?:[-_. ][a-z0-9]+)*", model):
            return "Zimage · Generate image", "Zimage · 生成图片"
        if re.fullmatch(r"(?:[a-z0-9_.-]+/)*gpt[-_ ]image(?:[-_. ][a-z0-9]+)*", model):
            return "GPT · Generate image", "GPT · 生成图片"
    magpie = _magpie_mcp_spec(name, args)
    if magpie is not None:
        return magpie[1], magpie[0]
    code = _code_label(name, detail, args)
    if code is not None:
        return code.en, code.zh
    aliased = _terminal_program_spec(name, detail, args)
    if aliased is not None:
        _zh, _en, _emoji = aliased[1]
        return _en, _zh
    knowledge = _viking_knowledge_spec(name, detail, args)
    if knowledge is not None:
        return knowledge[1], knowledge[0]
    desc = _resolve_tool_descriptor(name)
    if desc is not None:
        en = desc["title"]
        return en, desc.get("title_zh") or en
    humanized = _humanize_tool_name(name)
    return humanized, humanized

def _format_duration_label(ms: float) -> str:
    return f"{ms:.0f} ms" if ms < 1000 else f"{(ms / 1000):.1f} s"

def _build_display_block(
    value: Any,
    fallback_lang: str = "json",
    *,
    sanitizer: str | None = None,
) -> dict[str, Any] | None:
    """构建结果/错误的显示块 — 返回 {language, content, fenced} 含 markdown 代码围栏."""
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.replace("\r\n", "\n").strip()
        if not normalized:
            return None
        if sanitizer == "command":
            normalized = redact_inline_secrets(normalized)
        if normalized.startswith("{") or normalized.startswith("["):
            try:
                parsed = json.loads(normalized)
                pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
                return _fenced_block("json", pretty)
            except json.JSONDecodeError:
                pass
        return _fenced_block("text" if fallback_lang == "json" else fallback_lang, normalized)
    if isinstance(value, (dict, list)):
        try:
            return _fenced_block("json", json.dumps(value, ensure_ascii=False, indent=2))
        except (TypeError, ValueError):
            pass
    normalized = str(value).strip()
    return _fenced_block("text", normalized) if normalized else None

def _fenced_block(language: str, content: str) -> dict[str, Any]:
    fence = "`" * max(3, _longest_backtick_run(content) + 1)
    return {"language": language, "content": content, "fenced": f"{fence}{language}\n{content}\n{fence}"}


# Tool results are embedded verbatim into the card, and a single ``terminal``
# or ``web_extract`` call can return megabytes. Feishu's card body has a size
# budget well below that, and the whole string is re-serialized on every
# flush, so cap it at storage time rather than at render time.
_TOOL_OUTPUT_MAX_CHARS = 4000


def _clip_tool_output(text: str) -> str:
    """Truncate a stored tool result, marking that it was cut."""
    if not isinstance(text, str) or len(text) <= _TOOL_OUTPUT_MAX_CHARS:
        return text
    omitted = len(text) - _TOOL_OUTPUT_MAX_CHARS
    return f"{text[:_TOOL_OUTPUT_MAX_CHARS]}\n…（已截断 {omitted} 字符）"

def _tail_log(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    tail = text[-(limit - 2):]
    return "…\n" + tail


def terminal_error_summary(result: Any) -> str:
    """Read the terminal envelope before the generic result preview cuts off its tail."""
    data = result
    if isinstance(result, str) and len(result) <= 1_000_000 and result.lstrip().startswith("{"):
        try:
            data = json.loads(result)
        except (ValueError, RecursionError):
            pass
    if isinstance(data, dict):
        lines = []
        for key in ("exit_code", "returncode", "return_code"):
            if data.get(key) is not None:
                lines.append(f"退出码: {str(data[key])[:24]}")
                break
        for key, label in (("error", "错误"), ("message", "消息"), ("stderr", "stderr")):
            value = data.get(key)
            if value:
                lines.append(f"{label}: {_tail_log(str(value).strip(), 220)}")
        output = data.get("output") or data.get("stdout") or data.get("result")
        if output:
            lines.append(_tail_log(str(output).strip(), 480))
        if lines:
            return "\n".join(lines)
    if not result:
        return ""
    text = str(result).strip()
    return text if len(text) <= 800 else text[:160] + "\n" + _tail_log(text, 635)


def _code_step_detail(step: ToolStep, args: dict[str, Any]) -> tuple[str, str]:
    label = _code_label(step.name, step.detail, args)
    code = _code_source(step.name, step.detail, args)
    detail = label.detail if label is not None and label.detail else _sanitize_detail(step.detail, None)
    preview = _oneline_clip(detail, _DETAIL_MAX_CHARS)
    full = code or detail
    if not preview or not full or full == preview:
        return preview, ""
    if len(full) > _FULL_DETAIL_MAX_CHARS:
        full = full[:_FULL_DETAIL_MAX_CHARS - 1] + "…"
    return preview, full


def _step_detail(step: ToolStep, sanitizer: str | None) -> tuple[str, str]:
    """Only take display fields, never the file contents or the complete args dict."""
    args = step.args or {}
    if step.name and _normalize_tool_name(step.name) in _CODE_TOOL_NAMES:
        return _code_step_detail(step, args)
    detail = _sanitize_detail(step.detail, sanitizer)
    full = detail
    if sanitizer == "path":
        path = next((args[k].strip() for k in ("path", "file_path", "filename", "file")
                     if isinstance(args.get(k), str) and args[k].strip()), "")
        if path:
            detail, full = _basename_only(path), path
        elif not step.detail.endswith(("...", "…")) and ("/" in step.detail or "\\" in step.detail):
            full = step.detail
    elif sanitizer == "command":
        command = _terminal_command_text(step.name, step.detail, args)
        alias = _terminal_program_spec(step.name, step.detail, args)
        if command == step.detail and (merged := _merged_preview(step.detail)):
            command = command[:merged.start()]
        api_detail = args.get("_hls_image_detail")
        prepared = _literal_cat_heredoc_tail(command) if alias else None
        if alias and isinstance(api_detail, str) and api_detail.strip():
            detail = full = api_detail
        elif alias and prepared is not None and prepared != command:
            detail = full = _sanitize_detail(_prepared_image_detail(prepared, alias[0]), sanitizer)
        else:
            full = redact_inline_secrets(command)
            detail = _sanitize_detail(command, sanitizer)
            if alias and alias[0]:
                detail = _strip_leading_program(detail, alias[0], _shell_variables(command))
                if any(t.lower().removesuffix(".exe") in _PARSEHUB_PROGRAMS for t in alias[0]):
                    detail = _strip_parsehub_verb(detail)
    preview = _oneline_clip(detail, 255 if sanitizer == "path" else _DETAIL_MAX_CHARS)
    if not preview or not full or full == preview:
        return preview, ""
    if (
        sanitizer == "command"
        and len(full) <= _DETAIL_MAX_CHARS
        and "\n" not in full
        and full.endswith(preview)
        and not (alias and " → " in alias[1][0])
    ):
        return preview, ""
    if len(full) > _FULL_DETAIL_MAX_CHARS:
        full = full[:_FULL_DETAIL_MAX_CHARS - 1] + "…"
    return preview, full


class ToolUseTracker:
    """按 session 隔离，每个会话独立生命周期."""

    def __init__(self, max_steps: int | None = None) -> None:
        self._session: ToolSession | None = None
        self._max_steps = max_steps

    @property
    def elapsed_ms(self) -> float:
        if self._session is None or self._session.started_at is None:
            return 0.0
        preparation_ms = sum(s.elapsed_ms for s in self._session.steps if s.passive)
        if self.only_passive_steps:
            return preparation_ms
        return preparation_ms + (time.time() - self._session.started_at) * 1000

    @property
    def only_passive_steps(self) -> bool:
        return bool(self._session and self._session.steps and all(s.passive for s in self._session.steps))

    @property
    def has_running_tool(self) -> bool:
        if self._session is None:
            return False
        return any(not s.passive and s.status == "running" for s in self._session.steps)

    @property
    def last_tool_names(self) -> tuple[str, str] | None:
        """``(en, zh)`` display names of the most recent tool, running or not.

        Deliberately sticky: the spinner keeps showing this tool until the next
        one takes over, instead of blanking the moment a fast tool returns.
        """
        if self._session is None or not self._session.steps:
            return None
        last = next((s for s in reversed(self._session.steps) if not s.passive), None)
        if last is None:
            return None
        return _tool_display_names(last.name, last.detail, last.args)

    @property
    def last_tool_emoji(self) -> str | None:
        """Emoji for whichever tool ``last_tool_names`` is reporting."""
        if self._session is None or not self._session.steps:
            return None
        last = next((s for s in reversed(self._session.steps) if not s.passive), None)
        if last is None:
            return None
        return _tool_emoji(last.name, last.detail, last.args)

    def _status_step(self) -> ToolStep | None:
        """Step the live spinner row reports.

        A *running or pending* generation step beats anything recorded later:
        one batch can carry ``read_file`` or a shell command next to
        ``image_generate``, and the side tool is appended after it, so the
        sticky "latest step" rule used to replace 🎨 GPT · 生成图片 with
        📄 读取文件 for the whole render. Otherwise show the newest live
        operation, keeping the last label only while nothing is running.
        """
        if self._session is None:
            return None
        steps = [s for s in self._session.steps if not s.passive]
        if not steps:
            return None
        running = None
        for step in reversed(steps):
            if step.status not in ("running", "pending"):
                continue
            if running is None:
                running = step
            if _tool_emoji(step.name, step.detail, step.args) in _GENERATION_EMOJI:
                return step
        return running or steps[-1]

    @property
    def status_tool_names(self) -> tuple[str, str] | None:
        """``(en, zh)`` names for the spinner row — see :meth:`_status_step`."""
        step = self._status_step()
        if step is None:
            return None
        return _tool_display_names(step.name, step.detail, step.args)

    @property
    def status_tool_emoji(self) -> str | None:
        """Emoji for whichever tool ``status_tool_names`` is reporting."""
        step = self._status_step()
        if step is None:
            return None
        return _tool_emoji(step.name, step.detail, step.args)

    @property
    def status_tool_brand(self) -> str | None:
        """Bundled artwork for the spinner row, when the emoji is a stand-in."""
        step = self._status_step()
        if step is None:
            return None
        return _tool_brand(step.name, step.detail, step.args)

    _DETAIL_WINDOW = 128

    def _append(self, step: ToolStep) -> bool:
        assert self._session is not None
        steps = self._session.steps
        if self._max_steps is not None and len(steps) >= self._max_steps:
            return False
        steps.append(step)
        if len(steps) > self._DETAIL_WINDOW:
            self._archive(steps[-self._DETAIL_WINDOW - 1])
        return True

    def _archive(self, step: ToolStep) -> None:
        """Keep a pageable row, releasing potentially large arguments and results."""
        if step.status in ('running', 'pending') or step.archived is not None:
            return
        row = self._display_steps([step])[0]
        row.update(output='', error='', result_block=None, error_block=None, full_detail='')
        step.archived = row
        step.args = step.display_detail = step.result_block = step.error_block = None
        step.detail = row['detail']
        step.output = step.error = ''

    def record_memory_retrieval(self, elapsed_ms: float, outcome: str = "completed") -> bool:
        if self._session is None:
            self._session = ToolSession(started_at=time.time())
        return self._append(ToolStep(
            name="viking_prefetch", status="success" if outcome == "completed" else "error",
            elapsed_ms=elapsed_ms, args={"outcome": outcome}, passive=True,
        ))

    def record_start(self, name: str, detail: str = "", args: dict[str, Any] | None = None,
                     *, call_id: str = '') -> None:
        if self._session is None:
            self._session = ToolSession(started_at=time.time())
        elif self.only_passive_steps:
            self._session.started_at = time.time()
        self._append(
            ToolStep(
                name=name,
                status="running",
                call_id=call_id,
                detail=detail,
                started_at=time.time(),
                args=dict(args) if isinstance(args, dict) else None,
            )
        )

    def record_end(self, name: str, *, error: str = "", output: str = "", is_error: bool = False,
                   call_id: str = '', args: dict[str, Any] | None = None) -> None:
        """Prefer a stable call id, then arguments, then the legacy name match."""
        if self._session is None:
            return
        desc = _resolve_tool_descriptor(name)
        sanitizer = desc.get("sanitizer") if desc else None
        output = _clip_tool_output(output)
        if error and sanitizer == "command" and error.lstrip().startswith("{"):
            error = terminal_error_summary(error) or error
        error = _clip_tool_output(error)
        status = "error" if is_error or error else "success"
        if status == 'success':
            status = _magpie_media_status(name, output) or status
        # Hermes is not consistent about casing between the started and
        # completed events. A strict comparison left the started row stuck at
        # "running" forever, which also pinned the spinner to that tool.
        target = _normalize_tool_name(name)
        steps = self._session.steps
        match = None
        for i in range(len(steps) - 1, -1, -1):
            step = steps[i]
            if call_id and step.call_id:
                if step.call_id != call_id:
                    continue
                if step.status != 'running':
                    return
                match = i
                break
            if step.status != 'running' or _normalize_tool_name(step.name) != target:
                continue
            if args and step.args and not all(k in step.args and step.args[k] == v for k, v in args.items()):
                continue
            if match is None or (args and step.args and not steps[match].args):
                match = i
            if not call_id and (not args or step.args):
                break
        if match is not None:
            step = steps[match]
            step.call_id = call_id or step.call_id
            step.status = status
            step.error = error
            step.output = output
            step.elapsed_ms = (time.time() - step.started_at) * 1000 if step.started_at is not None else 0.0
            if error:
                step.error_block = _build_display_block(error, 'text', sanitizer=sanitizer)
            elif output:
                step.result_block = _build_display_block(output, 'json', sanitizer=sanitizer)
            if match < len(steps) - self._DETAIL_WINDOW:
                self._archive(step)
            return
        self._append(
            ToolStep(
                name=name,
                call_id=call_id,
                status=status,
                detail=error or output,
                output=output,
                error=error,
                started_at=time.time(),
                error_block=_build_display_block(error, "text", sanitizer=sanitizer) if error else None,
                result_block=_build_display_block(output, "json", sanitizer=sanitizer) if output else None,
            )
        )

    def build_display_steps(self) -> list[dict[str, Any]]:
        """构建用于卡片渲染的步骤列表 — 与 openclaw 结构对齐."""
        if self._session is None:
            return []
        return self._display_steps(self._session.steps)

    @staticmethod
    def _display_steps(records: list[ToolStep]) -> list[dict[str, Any]]:
        steps = []
        for s in records:
            if s.archived is not None:
                steps.append(dict(s.archived))
                continue
            desc = _resolve_tool_descriptor(s.name)
            base_title, base_title_zh = _tool_display_names(s.name, s.detail, s.args)
            if s.name == "viking_prefetch":
                outcome = (s.args or {}).get("outcome")
                en, zh = {
                    "completed": ("Memory retrieval completed", "已完成记忆检索"),
                    "timeout": ("Memory retrieval timed out", "记忆检索超时"),
                }.get(outcome, ("Memory retrieval failed", "记忆检索失败"))
                base_title, base_title_zh = f"OpenViking · {en}", f"OpenViking · {zh}"
            if s.elapsed_ms > 0 and _magpie_mcp_spec(s.name) is None:
                # Magpie rows stay as the plain family label: a pending render
                # has no finished duration, and the footer already carries the
                # turn's total elapsed.
                suffix = f" ({_format_duration_label(s.elapsed_ms)})"
                base_title += suffix
                base_title_zh += suffix
            sanitizer = desc.get("sanitizer") if desc else None
            if s.display_detail is None:
                s.display_detail = _step_detail(s, sanitizer)
            detail, full_detail = s.display_detail
            steps.append(
                {
                    "name": s.name,
                    "title": base_title,
                    "title_zh": base_title_zh,
                    "status": s.status,
                    "detail": detail,
                    "full_detail": full_detail,
                    "output": s.output,
                    "error": s.error,
                    # Kept as the emoji-grouping key (_TOOL_EMOJI_BY_ICON);
                    # the card renders ``emoji``, not this token.
                    "icon": desc["icon"] if desc else "setting-inter_outlined",
                    "emoji": _tool_emoji(s.name, s.detail, s.args),
                    "brand": _tool_brand(s.name, s.detail, s.args),
                    "elapsed_ms": s.elapsed_ms,
                    "result_block": None if (desc and desc.get("no_result")) else s.result_block,
                    "error_block": s.error_block,
                }
            )
        return steps
