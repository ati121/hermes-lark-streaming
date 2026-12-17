"""Static labels for Hermes execute_code and browser_exec scripts."""

from __future__ import annotations

import pytest
from hermes_lark_streaming.cardkit.elements import build_unified_panel
from hermes_lark_streaming.cardkit.history import PanelHistory, PanelView
from hermes_lark_streaming.state.code_labels import MAX_CODE_CHARS
from hermes_lark_streaming.state.tooluse import (
    ToolUseTracker,
    _tool_brand,
    _tool_display_names,
    _tool_emoji,
)


def labels(code: str, name: str = "execute_code") -> tuple[str, str, str]:
    args = {"code": code}
    return (*_tool_display_names(name, code, args), _tool_emoji(name, code, args))


def test_only_called_web_search_is_labelled_search() -> None:
    code = (
        'from hermes_tools import web_search, web_extract\n'
        'for q in ["first query", "second query"]:\n'
        "    web_search(q)\n"
    )
    assert labels(code) == ("Search", "联网搜索", "🔍")
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", code, args={"code": code})
    step = tracker.build_display_steps()[0]
    assert step["detail"] == "first query"
    assert step["full_detail"] == code


def test_web_extract_shows_domain_and_mixed_calls_keep_two_operations() -> None:
    code = (
        'from hermes_tools import web_search, web_extract\n'
        'web_search("first query")\n'
        'web_extract(["https://example.com/a", "https://other.test/b"])\n'
    )
    assert labels(code) == ("Search + Fetch web page", "联网搜索 + 抓取网页", "🔍")
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", code, args={"code": code})
    assert tracker.build_display_steps()[0]["detail"] == "first query"


def test_terminal_wrapper_reuses_existing_command_labels() -> None:
    code = (
        'from hermes_tools import terminal, web_extract\n'
        'terminal("gh repo view owner/repo")\n'
        'web_extract(["https://example.com/page"])\n'
    )
    assert labels(code) == ("GitHub + Fetch web page", "GitHub + 抓取网页", "🐙")
    assert _tool_brand("execute_code", code, {"code": code}) == "github"
    single = 'from hermes_tools import terminal\nterminal("gh repo view owner/repo")\n'
    assert labels(single) == ("GitHub", "GitHub", "🐙")
    assert _tool_brand("execute_code", single, {"code": single}) == "github"
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", single, args={"code": single})
    step = tracker.build_display_steps()[0]
    assert step["detail"] == "repo view owner/repo"
    assert step["brand"] == "github"


def test_subprocess_helper_uses_first_bound_query_without_duplicate_labels() -> None:
    code = (
        "import subprocess\n"
        "def search(q, out):\n"
        '    subprocess.run(["smart-search", "search", q], stdout=open(out, "w"))\n'
        'for i, q in enumerate(["first query", "second query"]):\n'
        '    search(q, f"/tmp/out-{i}.json")\n'
    )
    assert labels(code) == ("smart-search", "smart-search", "🔍")
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", code, args={"code": code})
    step = tracker.build_display_steps()[0]
    assert "first query" in step["detail"]
    assert "second query" not in step["detail"]
    assert step["full_detail"] == code


def test_urllib_helper_is_an_http_request() -> None:
    code = (
        "import json, urllib.request\n"
        "def get(url):\n"
        "    request = urllib.request.Request(url)\n"
        "    return json.load(urllib.request.urlopen(request))\n"
        'data = get("https://api.github.com/repos/example/project")\n'
    )
    assert labels(code) == ("HTTP request", "HTTP 请求", "🌐")
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", code, args={"code": code})
    step = tracker.build_display_steps()[0]
    assert step["detail"] == "api.github.com"
    assert step["full_detail"] == code


def test_local_file_read_has_filename_and_full_code() -> None:
    code = 'import json\ndata = json.load(open("/tmp/cache/result.json"))\nprint(data)\n'
    assert labels(code) == ("Read", "读取文件", "📄")
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", code, args={"code": code})
    step = tracker.build_display_steps()[0]
    assert step["detail"] == "result.json"
    assert step["full_detail"] == code


def test_browser_operations_and_fallback() -> None:
    navigate = (
        'new_tab("https://example.com/article")\n'
        'wait_for_load()\n'
        'print(js("document.body.innerText"))\n'
    )
    assert labels(navigate, "browser_exec") == ("Browser · Open page", "浏览器 · 打开网页", "🌐")
    tracker = ToolUseTracker()
    tracker.record_start("browser_exec", navigate, args={"code": navigate})
    assert tracker.build_display_steps()[0]["detail"] == "example.com"
    page = 'print(js("document.title"))\n'
    assert labels(page, "browser_exec") == ("Browser · Read page", "浏览器 · 读取页面", "🌐")
    assert labels("wait_for_load()\n", "browser_exec") == ("Browser exec", "浏览器执行", "🌐")


@pytest.mark.parametrize("code", [
    "import math\nprint(math.sqrt(2))\n",
    'from hermes_tools import web_search\nweb_search("unused")...\n',
    "this is not valid Python\n",
    'from hermes_tools import web_search\ndef helper():\n    web_search("unused")\nprint("ok")\n',
    "import math\n" + "x = 1\n" * (MAX_CODE_CHARS // 4),
])
def test_unknown_truncated_or_unused_code_keeps_generic_label(code: str) -> None:
    assert labels(code) == ("Execute code", "执行代码", "⚡")


def test_analysis_never_executes_the_script(tmp_path) -> None:
    marker = tmp_path / "must-not-exist"
    code = f'from pathlib import Path\nPath({str(marker)!r}).write_text("executed")\n'
    assert labels(code) == ("Execute code", "执行代码", "⚡")
    assert not marker.exists()


def test_history_shows_target_and_opens_full_code() -> None:
    code = (
        'from hermes_tools import web_search\n'
        'query = "first query"\n'
        "for item in [1, 2]:\n"
        "    web_search(query)\n"
    )
    tracker = ToolUseTracker()
    tracker.record_start("execute_code", code, args={"code": code})
    tracker.record_end("execute_code", output="ok")
    steps = tracker.build_display_steps()
    history = PanelHistory(steps, [], "", [("tool", 0)], 20, 20, None)
    panel = build_unified_panel(reasoning_rounds=[], tool_steps=[], history=history)
    rendered = history.render(panel, PanelView())
    assert "联网搜索" in str(rendered) and "first query" in str(rendered)
    history.prepare_snapshot()
    detail = history.render(panel, PanelView(detail=0))
    assert "from hermes_tools import web_search" in str(detail)
