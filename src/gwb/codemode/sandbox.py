import ast
import builtins as _builtins
from collections.abc import Iterable

WHITELIST = frozenset("""abs all any ascii bin bool bytes callable chr dict divmod enumerate filter float
format frozenset hex int isinstance issubclass iter len list map max min next oct ord pow range repr
reversed round set slice sorted str sum tuple type zip""".split())
INJECTED = ("tools", "json", "print")
JSON_ATTRS = {"loads", "dumps"}
_METHOD_TYPES = (str, list, dict, set, tuple, int, float, bytes)
_REJECTED = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
              ast.With, ast.AsyncWith, ast.AsyncFor, ast.Global, ast.Nonlocal, ast.Yield, ast.YieldFrom,
              ast.Match)  # match-class keyword patterns read attributes (e.g. __globals__) without ast.Attribute

EXCEPTION_NAMES = frozenset(n for n in dir(_builtins)
                             if isinstance(getattr(_builtins, n), type)
                             and issubclass(getattr(_builtins, n), BaseException))
SAFE_BUILTINS = {name: getattr(_builtins, name) for name in WHITELIST}
PUBLIC_METHODS = frozenset(n for t in _METHOD_TYPES for n in dir(t) if not n.startswith("_"))


class SnippetRejected(Exception):
    pass


def parse_snippet(code: str) -> ast.Module:
    """Wrap the snippet in an async def and restore the original line and column numbers."""
    indented = "".join(("    " + line) if line.strip() else line for line in code.splitlines(keepends=True))
    tree = ast.parse("async def __snippet__():\n" + indented)
    fn = tree.body[0]
    for node in ast.walk(tree):
        if node is fn:
            continue
        for attr in ("lineno", "end_lineno"):
            if getattr(node, attr, None) is not None:
                setattr(node, attr, getattr(node, attr) - 1)
        for attr in ("col_offset", "end_col_offset"):
            if getattr(node, attr, None) is not None:
                setattr(node, attr, getattr(node, attr) - 4)
    return ast.fix_missing_locations(tree)


class Validator:
    def __init__(self, tool_names: Iterable[str]):
        self.tools = frozenset(tool_names)
        self.assigned: set[str] = set()

    def validate(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                self.assigned.add(node.id)
            if isinstance(node, ast.ExceptHandler) and node.name:
                self.assigned.add(node.name)
        for stmt in tree.body[0].body:
            for node in ast.walk(stmt):
                self._check(node)

    def _check(self, node) -> None:
        if isinstance(node, _REJECTED):
            raise SnippetRejected(f"{type(node).__name__} is not allowed")
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            raise SnippetRejected("assignment to attributes or subscripts is not allowed")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("format", "format_map"):
            raise SnippetRejected("str.format/format_map are not available; use f-strings")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in INJECTED:
            raise SnippetRejected(f"name {node.id!r} is reserved")
        if isinstance(node, ast.Attribute):
            self._attr(node)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id.startswith("_") or not (node.id in self.assigned or node.id in INJECTED
                                               or node.id in SAFE_BUILTINS or node.id in EXCEPTION_NAMES):
                raise SnippetRejected(f"name {node.id!r} is not available")
        elif isinstance(node, ast.Await):
            if not (isinstance(node.value, ast.Call) and self._is_tool(node.value.func)):
                raise SnippetRejected("await is only allowed on tools.<name>(...) calls")

    def _is_tool(self, func) -> bool:
        return (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                and func.value.id == "tools" and func.attr in self.tools)

    def _attr(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_"):
            raise SnippetRejected("private names are not available")
        if node.attr in ("format", "format_map"):
            raise SnippetRejected("str.format/format_map are not available; use f-strings")
        if isinstance(node.value, ast.Name):
            if node.value.id == "json" and node.attr in JSON_ATTRS:
                return
            if node.value.id == "tools" and node.attr in self.tools:
                return
        if node.attr not in PUBLIC_METHODS:
            raise SnippetRejected(f"attribute {node.attr!r} is not available")
