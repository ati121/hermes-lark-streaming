"""Find display hints in Hermes Python snippets without running any of their code."""

from __future__ import annotations

import ast
import re
import shlex
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_CODE_CHARS = 16_384


@dataclass(frozen=True)
class Operation:
    name: str
    target: str = ""


def _argument(call: ast.Call, index: int, *names: str) -> ast.expr | None:
    if index < len(call.args):
        return call.args[index]
    return next((kw.value for kw in call.keywords if kw.arg in names), None)


def _domain(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https"):
            return parsed.hostname or ""
    except ValueError:
        pass
    return ""


class _Calls(ast.NodeVisitor):
    def __init__(self, browser: bool, *, parent: _Calls | None = None,
                 functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] | None = None,
                 active: frozenset[str] = frozenset(), depth: int = 0) -> None:
        self.browser = browser
        self.tools: dict[str, str] = dict(parent.tools) if parent else {}
        self.values: dict[str, ast.expr] = dict(parent.values) if parent else {}
        self.shadowed: set[str] = set(parent.shadowed) if parent else set()
        self.calls: list[Operation] = []
        self.functions = functions if functions is not None else {}
        self.active = active
        self.depth = depth

    def _forget(self, name: str) -> None:
        self.tools.pop(name, None)
        self.values.pop(name, None)
        self.shadowed.add(name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            name = alias.asname or alias.name
            self._forget(name)
            if node.module == "hermes_tools" and not node.level:
                self.tools[name] = alias.name

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.asname or alias.name.split('.')[0]
            self._forget(name)
            if alias.name == "hermes_tools":
                self.tools[name] = "hermes_tools"

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        # A definition alone is not evidence that a helper ran. Remember it so
        # a call elsewhere in the snippet can supply its literal arguments.
        self.functions[node.name] = node
        self.tools.pop(node.name, None)
        self.values.pop(node.name, None)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._forget(node.name)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        pass

    def visit_If(self, node: ast.If) -> None:
        if isinstance(node.test, ast.Constant):
            for stmt in node.body if node.test.value else node.orelse:
                self.visit(stmt)
        else:
            self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._forget(node.id)

    def _resolve(self, node: ast.expr | None) -> ast.expr | None:
        return self.values.get(node.id) if isinstance(node, ast.Name) else node

    def _text(self, node: ast.expr | None) -> str:
        value = self._resolve(node)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
        return ""

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        value = self._resolve(node.value)
        for target in node.targets:
            self.visit(target)
            if isinstance(target, ast.Name) and isinstance(value, (ast.Constant, ast.List, ast.Tuple, ast.Dict)):
                self.values[target.id] = value

    def visit_For(self, node: ast.For) -> None:
        # The first literal is a representative target. Never unroll the loop.
        self.visit(node.iter)
        target, seq = node.target, node.iter
        if isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == 2 and isinstance(seq, ast.Call):
            if isinstance(seq.func, ast.Name) and seq.func.id == "enumerate" and seq.args:
                target, seq = target.elts[1], seq.args[0]
            elif isinstance(seq.func, ast.Attribute) and seq.func.attr == "items":
                target, seq = target.elts[1], seq.func.value
        value = self._resolve(seq)
        self.visit(node.target)
        if isinstance(target, ast.Name):
            if isinstance(value, (ast.List, ast.Tuple)) and value.elts:
                self.values[target.id] = value.elts[0]
            elif isinstance(value, ast.Dict) and value.values and seq is not node.iter:
                self.values[target.id] = value.values[0]
        for stmt in node.body:
            self.visit(stmt)
        self.visit(node.target)
        for stmt in node.orelse:
            self.visit(stmt)

    def _command(self, node: ast.expr | None) -> str:
        if not isinstance(node, ast.JoinedStr):
            return self._text(node)
        # Only trust a literal program. Keep substitutions inside their argument,
        # so a query containing shell syntax cannot introduce another operation.
        first = node.values[0] if node.values else None
        if not isinstance(first, ast.Constant) or not re.match(r"^\s*[\w./-]+\s", first.value):
            return ""
        parts = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                parts.append(part.value)
            elif isinstance(part, ast.FormattedValue):
                text = self._text(part.value)
                parts.append(text if text and not re.search(r'''["'`$;|&<>\\\r\n]''', text) else "…")
        return "".join(parts)

    def _dotted(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = self._dotted(node.value)
            return f"{parent}.{node.attr}" if parent else ""
        return ""

    def _call_helper(self, call: ast.Call, name: str) -> None:
        if self.depth >= 3 or name in self.active or name in self.shadowed:
            return
        function = self.functions.get(name)
        if function is None:
            return
        child = _Calls(self.browser, parent=self, functions=self.functions,
                       active=self.active | {name}, depth=self.depth + 1)
        params = [*function.args.posonlyargs, *function.args.args]
        for param in params:
            child.values.pop(param.arg, None)
        for param, value in zip(params, call.args):
            resolved = self._resolve(value)
            if isinstance(resolved, (ast.Constant, ast.List, ast.Tuple, ast.Dict)):
                child.values[param.arg] = resolved
        for keyword in call.keywords:
            if keyword.arg is None:
                continue
            child.values.pop(keyword.arg, None)
            resolved = self._resolve(keyword.value)
            if isinstance(resolved, (ast.Constant, ast.List, ast.Tuple, ast.Dict)):
                child.values[keyword.arg] = resolved
        for stmt in function.body:
            child.visit(stmt)
        self.calls.extend(child.calls)

    def _operation(self, call: ast.Call) -> Operation | None:
        func = call.func
        dotted = self._dotted(func)
        if isinstance(func, ast.Name):
            direct = func.id if func.id not in self.shadowed else ""
            tool = self.tools.get(func.id)
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
              and self.tools.get(func.value.id) == "hermes_tools"):
            direct, tool = "", func.attr
        else:
            direct, tool = "", None
        if self.browser:
            if direct in ("new_tab", "navigate", "goto"):
                return Operation("navigate", _domain(self._text(_argument(call, 0, "url"))))
            if direct == "js" and re.fullmatch(
                r"document\.(?:title|URL|body\.(?:innerText|textContent|innerHTML))\s*;?",
                self._text(_argument(call, 0, "script")).strip(),
            ):
                return Operation("page")
        elif tool == "web_search":
            return Operation(tool, self._text(_argument(call, 0, "query", "q")))
        elif tool == "web_extract":
            urls = self._resolve(_argument(call, 0, "urls", "url"))
            url = urls.elts[0] if isinstance(urls, (ast.List, ast.Tuple)) and urls.elts else urls
            return Operation(tool, _domain(self._text(url)))
        elif tool == "terminal":
            return Operation(tool, self._command(_argument(call, 0, "command")))
        elif direct == "open" or tool == "read_file":
            mode = _argument(call, 1, "mode")
            if direct == "open" and mode is not None and self._text(mode) not in {"r", "rb", "rt", "br", "tr"}:
                return None
            return Operation("read_file", self._text(_argument(call, 0, "file", "path", "file_path")))
        if not self.browser and dotted in {
            "subprocess.run", "subprocess.check_call", "subprocess.check_output", "subprocess.Popen",
        }:
            argv = self._resolve(_argument(call, 0, "args"))
            if isinstance(argv, (ast.List, ast.Tuple)) and argv.elts:
                tokens = [self._text(item) or "…" for item in argv.elts]
                return Operation("terminal", shlex.join(tokens))
            if text := self._text(argv):
                return Operation("terminal", text)
        if not self.browser and dotted in {"urllib.request.Request", "urllib.request.urlopen"}:
            return Operation("http", _domain(self._text(_argument(call, 0, "url"))))
        return None

    def visit_Call(self, node: ast.Call) -> None:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name):
            self._call_helper(node, node.func.id)
        if op := self._operation(node):
            self.calls.append(op)


def code_operations(code: str, *, browser: bool) -> list[Operation]:
    """Collect candidate calls in evaluation order, within a fixed parsing budget."""
    if not code or len(code) > MAX_CODE_CHARS or code.rstrip().endswith(("...", "…")):
        return []
    try:
        tree = ast.parse(code)
        if sum(1 for _ in ast.walk(tree)) > 3000:
            return []
        visitor = _Calls(browser)
        visitor.visit(tree)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return []
    # Local scratch reads support the main operation. Show them only on their own.
    return [op for op in visitor.calls if op.name != "read_file"] or visitor.calls[:1]
