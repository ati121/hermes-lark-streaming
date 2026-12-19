"""Display-only shell examples: no subprocess, filesystem or network access."""

import pytest
from hermes_lark_streaming.state.tooluse import (
    ToolUseTracker,
    _tool_brand,
    _tool_display_names,
    _tool_emoji,
)


@pytest.mark.parametrize("command", [
    "python3 - <<'EOF' from PIL import Ima...",
    "python3 - <<'EOF'\nfrom PIL import Image\n# gh pr list\nEOF",
    'python3.12 -u <<-"PY"\n\tprint(42)\n\tPY',
    "cd /app && sudo -u runner python << PY\nph ls\nPY",
    "env X=1 uv run --with pillow python3 - <<EOF\ngh pr list\nEOF",
    "python3 - <<'EOF'\npython gpt_image_gen.py test\nEOF",
    "bash -lc 'python3 - <<PY\nprint(1)\nPY'",
    "python3 -",
])
def test_python_stdin(command):
    assert _tool_display_names("terminal", command) == ("Python · Inline script", "Python · 内联脚本")
    assert _tool_emoji("terminal", command) == "🐍"
    assert _tool_brand("terminal", command) is None


def test_inline_script_history_uses_full_arguments_and_explicit_image_metadata():
    command = "python3 - <<'EOF'\nfrom PIL import Image\nprint(Image.__name__)\nEOF"
    tracker = ToolUseTracker()
    tracker.record_start("terminal", "python3 - <<'EOF' from PIL import Ima...", args={"command": command})
    step = tracker.build_display_steps()[0]
    assert tracker.status_tool_names[1] == step["title_zh"] == "Python · 内联脚本"
    assert step["full_detail"] == command
    assert "print(Image.__name__)" in step["detail"]
    args = {"command": command, "_hls_image_generate": True, "model": "zimage"}
    assert _tool_display_names("terminal", args=args)[1] == "Zimage · 生成图片"


@pytest.mark.parametrize("args", [None, {"command": "ls -la"}, {"command": "ls -la\nwhile true; do sleep 1; done"}])
def test_merged_preview_labels_first_command_only(args):
    tracker = ToolUseTracker()
    tracker.record_start("terminal", "ls -la + 6 commands", args=args)
    names = ("Browse directory", "浏览目录")
    assert tracker.status_tool_names == names
    assert tracker.status_tool_emoji == "📂"
    tracker.record_end("terminal", output="ok")
    step = tracker.build_display_steps()[0]
    assert step["title_zh"].startswith(names[1])
    assert "另有" not in step["title_zh"] and "more command" not in step["title"]
    assert step["detail"].startswith("ls -la") and "+ 6 commands" not in step["detail"]
    if args and "\n" in args["command"]:
        assert step["full_detail"] == args["command"]


def test_directory_detail_keeps_the_basename_and_full_path():
    tracker = ToolUseTracker()
    tracker.record_start("terminal", "ls /opt/docker/")
    step = tracker.build_display_steps()[0]
    assert step["detail"] == "ls docker"
    assert step["full_detail"] == "ls /opt/docker/"


def test_merged_metadata_is_not_part_of_the_brand_or_cached_command():
    assert _tool_brand("terminal", "gh pr list + 1 command") == "github"
    assert _tool_display_names("terminal", "gh pr list + 1 command") == ("GitHub", "GitHub")
    assert _tool_display_names("terminal", "gh pr list") == ("GitHub", "GitHub")
    args = {"command": "ls -la /opt/docker && pwd"}
    assert _tool_display_names("terminal", "ls -la /opt/do... + 1 command", args)[1] == "浏览目录 · docker"
    assert _tool_display_names("terminal", "ls -la | head -5")[1] == "浏览目录"
    assert _tool_display_names("terminal", "ls # + 6 commands")[1] == "浏览目录"


@pytest.mark.parametrize("command", [
    "for spec in a b; do\n gh api repos\n done",
    "for x in $(seq 3); do rm file; done",
    "while read line; do\n python gpt_image_gen.py example\ndone",
    "until false; do ph ls; done",
    "bash -lc 'for f in *.py; do cat $f; done'",
    "cd /app && for f in *.py; do cat $f; done",
])
def test_loops_describe_the_outer_action(command):
    assert _tool_display_names("terminal", command) == ("Loop", "循环执行")
    assert _tool_emoji("terminal", command) == "🔄"


@pytest.mark.parametrize("command", [
    "cat <<'EOF'\ngh api repos\nrm -r example\nEOF",
    "cat <<EOF\npython3 - <<PY\nph ls\nPY\nEOF",
    "echo 'python3 - <<EOF'", "echo 'ls -la + 6 commands'", "echo 'test; gh api x'",
    "# ls; ph ls", "if false; then\nrm example\ngh pr list\nfi",
    "if false; then\npython gpt_image_gen.py test\nfi",
    "python3 - <<'unclosed", "echo 'for i in words; do rm file; done'",
    "bash -c 'echo ok' 'rm -rf example'", "ls 'unfinished",
])
def test_data_or_uncertain_syntax_does_not_promote_a_nested_command(command):
    assert _tool_display_names("terminal", command) == ("Terminal", "终端命令")


@pytest.mark.parametrize(("command", "zh"), [
    ("ls -la /opt/docker/", "浏览目录 · docker"),
    (r"dir C:\data\reports", "浏览目录 · reports"),
    ("tree -L 2 '项目/我的 目录'", "浏览目录 · 我的 目录"),
    ("cd /app", "切换目录 · app"), ("cd /app && ls", "浏览目录"), ("pwd", "查看当前目录"),
    ("find . -type f -name '*.py'", "查找文件 · *.py"), ("fd -t f '*.txt'", "查找文件 · *.txt"),
    ("locate report.txt", "查找文件 · report.txt"), ("cat /app/config.yaml", "读取文件 · config.yaml"),
    ("less app.log", "读取文件 · app.log"), ("head -n 5 /tmp/output.txt", "读取文件 · output.txt"),
    ("tail -f -n 10 logs/app.log", "读取文件 · app.log"), ("grep -n 'rm test' data.md", "搜索内容 · data.md"),
    ("rg -g '*.py' -e token src", "搜索内容 · src"), ("rg 'pattern'", "搜索内容"),
    ("touch -r original new.txt", "创建文件 · new.txt"), ("mkdir -p -m 755 backups/", "创建目录 · backups"),
    ("cp -a /src/settings.yaml /dest/", "复制文件 · settings.yaml"),
    ("mv -t /dest old.txt", "移动或重命名 · old.txt"), ("rm cache.json", "删除文件 · cache.json"),
    ("unlink old.link", "删除文件 · old.link"), ("sudo rm -fr /tmp/build/", "删除目录 · build"),
    ("rm -R -- foo", "删除目录 · foo"), ("rm --recursive folder", "删除目录 · folder"),
    ("rm --help", "rm · 查看帮助"), ("chmod --version", "chmod · 查看版本"),
    ("rm -- --help", "删除文件 · --help"), ("rm example -r", "删除目录 · example"),
    ("rm -- -rf", "删除文件 · -rf"), ("rm -f cache.json 2>/dev/null", "删除文件 · cache.json"),
    ("rmdir /tmp/old", "删除目录 · old"), ("chmod -R 755 scripts", "修改权限 · scripts"),
    ("chmod --reference=old new", "修改权限 · new"), ("chown -R user:group ./data", "修改权限 · data"),
    ("ln -s a b", "创建链接 · a"), ("du -d 1 /var/log", "查看磁盘空间 · log"), ("df -h", "查看磁盘空间"),
    ("stat -c %s data.txt", "查看文件属性 · data.txt"), ("file out.png", "查看文件属性 · out.png"),
    ("tar -czf archive.tar.gz src", "打包压缩 · archive.tar.gz"), ("tar xvf data.tar", "解压文件 · data.tar"),
    ("tar --extract --file=data.tar", "解压文件 · data.tar"), ("tar -tf data.tar", "查看归档 · data.tar"),
    ("zip -r src.zip src", "打包压缩 · src.zip"), ("unzip -d dest src.zip", "解压文件 · src.zip"),
    ("diff -u a.txt b.txt", "比较文件 · a.txt"), ("cmp a b", "比较文件 · a"),
    ("sed -n '1,2p' f", "文本处理"), ("awk '{print $1}' data", "文本处理"),
    ("ls -l /opt/imag...", "浏览目录"), ("ls $DIR", "浏览目录"), ("ls 2>/dev/null", "浏览目录"),
    ("python3 script.py <<EOF\ninput\nEOF", "Python · script.py"),
    ("ps aux", "查看进程"), ("top", "查看进程"), ("htop", "查看进程"), ("kill 123", "终止进程"),
    ("pkill example", "终止进程"), ("free -m", "查看内存"), ("uname -a", "系统信息"),
    ("hostname", "系统信息"), ("date", "系统时间"), ("uptime", "运行状态"), ("sleep 5", "等待"),
])
def test_terminal_operations(command, zh):
    en, actual = _tool_display_names("terminal", command)
    assert actual == zh
    assert en != "Terminal"


@pytest.mark.parametrize(("command", "en", "zh", "emoji", "brand"), [
    (
        'rm -f "/AI/out/old.png" && cd /tmp && python3 /tmp/comfy_krea_ref.py --seed 1 "new.png"',
        "Remove file → Python · comfy_krea_ref.py",
        "删除文件 → Python · comfy_krea_ref.py",
        "🐍",
        None,
    ),
    (
        "rm -f a.png && rm -f b.jpg && python3 /tmp/comfy_krea_ref.py out.png",
        "Remove file → Python · comfy_krea_ref.py",
        "删除文件 → Python · comfy_krea_ref.py",
        "🐍",
        None,
    ),
    (
        "mkdir -p /tmp/out && curl -s https://example.com/health",
        "Create directory → HTTP request",
        "创建目录 → HTTP 请求",
        "🌐",
        None,
    ),
    (
        "rm -f out.tar.gz && tar -czf out.tar.gz src",
        "Remove file → Create archive · out.tar.gz",
        "删除文件 → 打包压缩 · out.tar.gz",
        "📦",
        None,
    ),
    (
        "rm -f tmp.json && gh pr list",
        "Remove file → GitHub",
        "删除文件 → GitHub",
        "🐙",
        "github",
    ),
    (
        "rm -f old.png && python3 - <<'EOF'\nprint(1)\nEOF",
        "Remove file → Python · Inline script",
        "删除文件 → Python · 内联脚本",
        "🐍",
        None,
    ),
    (
        "rm -f old.png && python3 /tmp/comfy_krea_ref.py out.png 2>&1 | tail -5",
        "Remove file → Python · comfy_krea_ref.py",
        "删除文件 → Python · comfy_krea_ref.py",
        "🐍",
        None,
    ),
])
def test_prep_file_op_chained_with_workload_keeps_both(command, en, zh, emoji, brand):
    assert _tool_display_names("terminal", command) == (en, zh)
    assert _tool_emoji("terminal", command) == emoji
    assert _tool_brand("terminal", command) == brand


def test_grouped_cleanup_preview_shows_following_script():
    args = {"command": "rm old.png && cd /tmp && python3 render.py"}
    assert _tool_display_names("terminal", "rm old.png + 2 commands", args)[1] == "删除文件 → Python · render.py"


def test_prep_file_op_chained_with_workload_detail_and_full_command():
    command = 'rm -f "/AI/out/old.png" && cd /tmp && python3 /tmp/comfy_krea_ref.py --seed 1 "new.png"'
    tracker = ToolUseTracker()
    tracker.record_start("terminal", command[:40], args={"command": command})
    assert tracker.status_tool_names == (
        "Remove file → Python · comfy_krea_ref.py",
        "删除文件 → Python · comfy_krea_ref.py",
    )
    assert tracker.status_tool_emoji == "🐍"
    step = tracker.build_display_steps()[0]
    assert step["detail"] == '--seed 1 "new.png"'
    assert step["full_detail"] == command


@pytest.mark.parametrize(("command", "zh"), [
    ("rm -f a.png || python3 fallback.py", "删除文件 · a.png"),
    ("rm -f a.png && rm -f b.jpg", "删除文件 · a.png"),
    ("rm -f a.png && ls -la /tmp", "删除文件 · a.png"),
    ("rm -f a.png && pwd", "删除文件 · a.png"),
    ("rm -f a.png && echo done", "删除文件 · a.png"),
    ("rm --help && python3 foo.py", "rm · 查看帮助"),
    ("ls -la /opt/docker && pwd", "浏览目录 · docker"),
])
def test_non_substantive_or_fallback_followups_keep_first_label(command, zh):
    assert _tool_display_names("terminal", command)[1] == zh
