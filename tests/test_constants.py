"""Verify every constant value in gwb.constants matches the specification.

A single test, with assertion groups mirroring the rows of the constants
table in the plan, so a failure message names the offending group.
"""

from gwb import constants as C

MIB = 1024 * 1024


def test_constants_match_spec():
    # Identity
    assert C.APP_NAME == "gemini-win-bridge"
    assert C.PACKAGE == "gwb"
    assert C.SCOPE == "gemini-win-bridge"

    # Transport
    assert C.DEFAULT_PORT == 7676
    assert C.MAX_PORT_ATTEMPTS == 10

    # Hold / wait
    assert C.HOLD_MS_DEFAULT == 45000
    assert C.HOLD_MS_MIN == 500
    assert C.HOLD_MS_MAX == 55000
    assert C.WAIT_MS_DEFAULT == 1000
    assert C.WAIT_MS_MIN == 500
    assert C.WAIT_MS_MAX == 10000

    # Read
    assert C.READ_MAX_LINES == 800
    assert C.READ_MAX_BYTES == 46080
    assert C.READ_FILE_MAX_BYTES == 100 * MIB
    assert C.IMAGE_MAX_BYTES == 5 * MIB
    assert C.BINARY_SNIFF_BYTES == 8192

    # Search
    assert C.LIST_DIR_MAX == 500
    assert C.GREP_MAX_HITS == 100
    assert C.GREP_FILE_MAX_BYTES == 10 * MIB
    assert C.GREP_LINE_MAX_CHARS == 240
    assert C.FIND_MAX_HITS == 100

    # Command execution
    assert C.CMD_OUTPUT_MAX_BYTES == 10240
    assert C.TASKS_KEEP == 20

    # Audit
    assert C.AUDIT_MAX == 200
    assert C.AUDIT_ARG_CHARS == 500
    assert C.AUDIT_OUT_CHARS == 1500

    # Code-mode
    assert C.CODEMODE_MAX_CALLS == 500
    assert C.CODEMODE_MAX_CONCURRENT == 6
    assert C.CODEMODE_TIMEOUT_S == 300
    assert C.CODEMODE_KEEP == 32
    assert C.CODEMODE_LOG_MAX == 200
    assert C.CODEMODE_LOG_CHARS == 2000
    assert C.CODEMODE_OUTPUT_BYTES == 10 * MIB

    # Approvals / sessions
    assert C.APPROVAL_TTL_S == 300
    assert C.APPROVAL_MAX == 64
    assert C.SESSION_IDLE_S == 7200

    # Parsing
    assert C.PARSE_MAX_DEPTH == 4
    assert C.BRACE_MAX == 64

    # Traversal / shells
    assert C.SKIP_DIRS == frozenset(
        {".git", "node_modules", ".venv", "__pycache__", "dist"}
    )
    assert C.SHELLS == ("git-bash", "powershell", "cmd")
