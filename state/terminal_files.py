"""File operation labels from shell tokens only; never probe the filesystem."""

from __future__ import annotations

import re

_Label = tuple[str, str, str]  # zh, en, emoji
_BROWSE = ("浏览目录", "Browse directory", "📂")
_READ = ("读取文件", "Read file", "📖")
_FIND = ("查找文件", "Find files", "🔍")
_SEARCH = ("搜索内容", "Search content", "🔎")
_REMOVE_DIR = ("删除目录", "Remove directory", "🗑️")
_PERMISSIONS = ("修改权限", "Change permissions", "🔐")
_DISK = ("查看磁盘空间", "Disk usage", "💾")
_INFO = ("查看文件属性", "File information", "📑")
_COMPARE = ("比较文件", "Compare files", "🔀")
_PACK = ("打包压缩", "Create archive", "📦")
_UNPACK = ("解压文件", "Extract archive", "📂")
_FILE_LABELS: dict[str, _Label] = {
    "ls": _BROWSE, "dir": _BROWSE, "tree": _BROWSE,
    "cd": ("切换目录", "Change directory", "📁"),
    "find": _FIND, "fd": _FIND, "locate": _FIND,
    "cat": _READ, "less": _READ, "head": _READ, "tail": _READ,
    "grep": _SEARCH, "rg": _SEARCH,
    "touch": ("创建文件", "Create file", "📄"),
    "mkdir": ("创建目录", "Create directory", "📁"),
    "cp": ("复制文件", "Copy file", "📋"),
    "mv": ("移动或重命名", "Move or rename", "📦"),
    "rm": ("删除文件", "Remove file", "🗑️"),
    "unlink": ("删除文件", "Remove file", "🗑️"),
    "rmdir": _REMOVE_DIR,
    "chmod": _PERMISSIONS, "chown": _PERMISSIONS,
    "ln": ("创建链接", "Create link", "🔗"),
    "du": _DISK, "df": _DISK, "stat": _INFO, "file": _INFO,
    "zip": _PACK, "unzip": _UNPACK, "diff": _COMPARE, "cmp": _COMPARE,
}

# Skip options that take a separate value before looking for a path operand.
_VALUE_FLAGS = {
    "ls": {"-I", "--ignore", "--hide", "--sort", "--time-style", "-w", "--width"},
    "tree": {"-L", "-P", "-I", "-o", "--filelimit", "--sort"},
    "head": {"-n", "-c", "--lines", "--bytes"},
    "tail": {"-n", "-c", "--lines", "--bytes", "-s", "--sleep-interval", "--pid"},
    "mkdir": {"-m", "--mode"},
    "touch": {"-t", "-d", "-r", "--date", "--reference"},
    "cp": {"-t", "--target-directory", "-S", "--suffix"},
    "mv": {"-t", "--target-directory", "-S", "--suffix"},
    "ln": {"-t", "--target-directory", "-S", "--suffix"},
    "chmod": {"--reference"}, "chown": {"--reference", "--from"},
    "du": {"-d", "--max-depth", "-B", "--block-size", "--exclude", "-X"},
    "df": {"-t", "-x", "--type", "--exclude-type", "-B", "--block-size"},
    "stat": {"-c", "--format", "--printf"}, "file": {"-F", "-m", "-e", "-P"},
    "diff": {"-U", "-C", "-I", "-x", "-X", "--exclude", "--label"},
    "cmp": {"-i", "-n", "--ignore-initial", "--bytes"},
    "fd": {"-t", "--type", "-e", "--extension", "-d", "--max-depth", "-E", "--exclude"},
    "locate": {"-d", "--database", "-l", "--limit"},
    "zip": {"-P", "-b"}, "unzip": {"-P", "-d"},
}
_SEARCH_FLAGS = {"-e", "--regexp", "-f", "--file"}
_SEARCH_VALUES = _SEARCH_FLAGS | {
    "-A", "-B", "-C", "-m", "--after-context", "--before-context", "--context", "--max-count",
    "-g", "--glob", "-t", "--type", "-T", "--type-not", "--include", "--exclude", "--exclude-dir",
}


def _with_target(label: _Label, path: str) -> _Label:
    name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if (name in {".", "..", "-"} or name.endswith(("...", "…"))
            or not re.fullmatch(r"[\w .@+*?()-]{1,64}", name)):
        return label
    zh, en, icon = label
    return f"{zh} · {name}", f"{en} · {name}", icon


def _tar_label(args: list[str]) -> _Label:
    label = ("归档管理", "Archive", "📦")
    archive = ""
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            break
        if arg in {"-C", "--directory", "-T", "--files-from", "--exclude"}:
            i += 1
            continue
        if arg in {"--extract", "--get"}:
            label = _UNPACK
        elif arg == "--create":
            label = _PACK
        elif arg == "--list":
            label = ("查看归档", "List archive", "📦")
        elif arg.startswith("--file="):
            archive = arg.partition("=")[2]
        elif arg == "--file" and i < len(args):
            archive = args[i]
            i += 1
        elif (arg.startswith("-") or i == 1) and re.fullmatch(r"-?[a-zA-Z]+", arg):
            if "x" in arg:
                label = _UNPACK
            elif "c" in arg:
                label = _PACK
            elif "t" in arg:
                label = ("查看归档", "List archive", "📦")
            if arg.endswith("f") and i < len(args):
                archive = args[i]
                i += 1
    return _with_target(label, archive)


def file_operation(prog: str, args: list[str]) -> _Label | None:
    if prog == "tar":
        return _tar_label(args)
    label = _FILE_LABELS.get(prog)
    if label is None:
        return None
    # An informational call must not look like a deletion or permission change.
    if args and args[0] == "--help":
        return f"{prog} · 查看帮助", f"{prog} · Help", "📖"
    if args and args[0] == "--version":
        return f"{prog} · 查看版本", f"{prog} · Version", "📑"
    if prog == "find":
        for i, arg in enumerate(args[:-1]):
            if arg in {"-exec", "-execdir", "-ok", "-okdir"}:
                break
            if arg in {"-name", "-iname", "-path", "-ipath"}:
                return _with_target(label, args[i + 1])
        return _with_target(label, args[0]) if args and not args[0].startswith("-") else label

    search = prog in {"grep", "rg"}
    values = _SEARCH_VALUES if search else _VALUE_FLAGS.get(prog, ())
    # The first positional may be a pattern, mode or owner, not a path.
    skip_first = search or prog in {"chmod", "chown"}
    options = True
    target = ""
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if re.match(r"\d*[<>]|&", arg):
            break
        if options and arg == "--":
            options = False
            continue
        if options and arg.startswith("-") and arg != "-":
            if prog == "rm" and (arg in {"--recursive", "--dir"} or re.fullmatch(r"-[a-zA-Z]*[rRd][a-zA-Z]*", arg)):
                label = _REMOVE_DIR
            flag = arg.partition("=")[0]
            if (search and flag in _SEARCH_FLAGS) or flag == "--reference":
                skip_first = False
            if prog == "chmod" and re.fullmatch(r"-[rwxXst]+", arg):
                skip_first = False
            if arg in values:
                i += 1
            continue
        if skip_first:
            skip_first = False
            continue
        target = target or arg
        # rm accepts recursive flags after a path too.
        if prog != "rm" or not options:
            break
    return _with_target(label, target)
