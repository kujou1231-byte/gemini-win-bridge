import pytest

from gwb.codemode.protocol import dump, load
from gwb.codemode.sandbox import (
    EXCEPTION_NAMES,
    SAFE_BUILTINS,
    WHITELIST,
    SnippetRejected,
    Validator,
    parse_snippet,
)

TOOLS = ("read_file", "write_file")


def ok(code, tools=TOOLS):
    Validator(tools).validate(parse_snippet(code))


def bad(code, tools=TOOLS):
    with pytest.raises(SnippetRejected):
        Validator(tools).validate(parse_snippet(code))


def test_match_class_keyword_escape_is_rejected():
    bad("g = None\nfn = type(print)\nmatch print:\n    case fn(__globals__=g):\n        pass\nreturn g")


class TestWhitelist:
    def test_matches_design_doc(self):
        assert set(SAFE_BUILTINS) == WHITELIST
        assert len(WHITELIST) == 42

    def test_dangerous_names_absent(self):
        for name in ("open", "print", "eval", "Exception"):
            assert name not in SAFE_BUILTINS

    def test_exception_names(self):
        for name in ("Exception", "ValueError", "KeyError", "StopAsyncIteration"):
            assert name in EXCEPTION_NAMES
        assert "int" not in EXCEPTION_NAMES


class TestAllowed:
    @pytest.mark.parametrize("code", [
        'text = await tools.read_file({"Path": "C:/x"})\nprint(text)\nreturn text',
        "items = [i * 2 for i in range(3)]",
        # plan lists the f-string scenario directly after the `items` assignment;
        # `items` must be in-scope for the load to be accepted (name rule)
        'items = [i * 2 for i in range(3)]\nreturn f"{len(items)} items"',
        'd = json.loads("[1,2]")\nreturn json.dumps(d)',
        '"a".upper()',
        "[1, 2].copy()",
        '{}.get("k")',
        "isinstance({}, dict)",
        # builtin format(value, spec) does not walk attributes, unlike str.format
        'format(1, "d")',
    ])
    def test_snippet(self, code):
        ok(code)

    def test_control_flow(self):
        ok("for i in range(3):\n    if i == 1:\n        continue\n"
           "while False:\n    break\n"
           "try:\n    int(\"x\")\n"
           "except (ValueError, KeyError) as e:\n    print(e)\n"
           "finally:\n    pass\n"
           'raise RuntimeError("done")')

    def test_print(self):
        ok("print(6*7)")

    def test_lineno_restoration(self):
        tree = parse_snippet("print(6*7)\nreturn 1")
        stmts = tree.body[0].body
        assert stmts[0].lineno == 1
        assert stmts[0].col_offset == 0
        assert stmts[1].lineno == 2

    def test_col_offset_restoration(self):
        tree = parse_snippet("  x = 1")
        assert tree.body[0].body[0].col_offset == 2


class TestRejected:
    @pytest.mark.parametrize("code", [
        "import os",
        "from json import loads",
        'open("x")',
        'eval("1")',
        'exec("1")',
        'compile("1","f","eval")',
        '__import__("os")',
        'getattr(x, "y")',
        "globals()",
        "vars()",
        "locals()",
        "input()",
        "help",
        "exit()",
        "breakpoint()",
        "dir()",
        "super",
        "object",
        "memoryview",
    ])
    def test_dynamic_execution(self, code):
        bad(code)

    @pytest.mark.parametrize("code", [
        "x.__class__",
        "x._private",
        "json.__dict__",
        "json.tool",
        "tools.not_a_tool",
    ])
    def test_private_or_unknown_attr(self, code):
        bad(code)

    def test_tool_not_in_list(self):
        bad("tools.read_file", tools=("write_file",))

    def test_type_mro(self):
        bad("type(1).mro()")

    @pytest.mark.parametrize("code", [
        "await asyncio.sleep(1)",
        "await foo()",
        "await tools.read_file",
    ])
    def test_bad_await(self, code):
        bad(code)

    @pytest.mark.parametrize("code", [
        '"{0.__class__}".format(x)',
        '"{0}".format_map(x)',
        "tools = json\nreturn tools",
        # with the argument assigned in-snippet, only the format ban can
        # reject these — proving the check fires, not the undefined-name rule
        'x = 1\nreturn "{0.__class__}".format(x)',
        'x = {}\nreturn "{0}".format_map(x)',
        # value position (map arg / sorted key): the Call-based rule never sees
        # these attribute loads; with x assigned, only the _attr ban rejects them
        'list(map("{0.__class__}".format, [x]))',
        'sorted([x], key="{0.__class__}".format)',
        'x = 1\nlist(map("{0.__class__}".format, [x]))',
        'x = {}\nsorted([x], key="{0.__class__}".format)',
    ])
    def test_format_string_channel_and_injected_rebinding(self, code):
        bad(code)

    @pytest.mark.parametrize("code", [
        "def f(): pass",
        "lambda: 1",
        "class X: pass",
        'with open("x"): pass',
        "x.y = 1",
        "x[0] = 1",
        "del x[0]",
        "global x",
        "yield 1",
        "async with x: pass",
        "async for i in x: pass",
    ])
    def test_structure(self, code):
        bad(code)


class TestNameRule:
    def test_undefined_name(self):
        bad("return undefined_name")

    def test_assigned_name(self):
        ok("x = 1\nreturn x")

    def test_underscore_name(self):
        bad("_x = 1\nreturn _x")

    def test_exception_alias(self):
        ok("try:\n    pass\nexcept ValueError as e:\n    pass\nreturn e")


class TestSyntaxErrors:
    def test_garbage(self):
        with pytest.raises(SyntaxError):
            parse_snippet("def (")

    def test_empty(self):
        with pytest.raises(IndentationError):
            parse_snippet("")


class TestProtocol:
    def test_round_trip(self):
        obj = {"op": "log", "line": None, "text": "héllo\nwörld"}
        assert load(dump(obj)) == obj

    def test_compact_and_newline(self):
        assert dump({"id": 1, "ok": True}) == '{"id":1,"ok":true}\n'

    def test_load_bytes(self):
        assert load(b'{"op": "call", "id": 2}') == {"op": "call", "id": 2}
