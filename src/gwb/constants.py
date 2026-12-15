"""Project-wide constants and limits.

Every module in this package imports its tunable values from here; no other
module should hard-code these numbers.
"""

MIB = 1024 * 1024

# --- Identity ---------------------------------------------------------------
APP_NAME = "gemini-win-bridge"
PACKAGE = "gwb"
SCOPE = "gemini-win-bridge"

# --- Transport --------------------------------------------------------------
DEFAULT_PORT = 7676
MAX_PORT_ATTEMPTS = 10

# --- Desktop automation ----------------------------------------------------
HOLD_MS_DEFAULT = 45000
HOLD_MS_MIN = 500
HOLD_MS_MAX = 55000

WAIT_MS_DEFAULT = 1000
WAIT_MS_MIN = 500
WAIT_MS_MAX = 10000

# --- Path normalization ------------------------------------------------------
# Paths at or above this length get the extended-length \\?\ prefix.
LONG_PATH_MIN = 240

# --- File reading ----------------------------------------------------------
READ_MAX_LINES = 800
READ_MAX_BYTES = 46080
READ_FILE_MAX_BYTES = 100 * MIB

IMAGE_MAX_BYTES = 5 * MIB
BINARY_SNIFF_BYTES = 8192

# --- Search / listing ------------------------------------------------------
LIST_DIR_MAX = 500
GREP_MAX_HITS = 100
GREP_FILE_MAX_BYTES = 10 * MIB
GREP_LINE_MAX_CHARS = 240
FIND_MAX_HITS = 100
SEARCH_TIME_BUDGET_S = 20.0

# --- Command execution ----------------------------------------------------
CMD_OUTPUT_MAX_BYTES = 10240
TASKS_KEEP = 20
# Task listings: characters kept of a task's summary and command.
TASK_FIELD_CHARS = 200

# --- Audit log -------------------------------------------------------------
AUDIT_MAX = 200
AUDIT_ARG_CHARS = 500
AUDIT_OUT_CHARS = 1500
# Dispatcher audit summaries: characters kept per text content block.
AUDIT_SUMMARY_CHARS = 200
AUDIT_RETENTION_DAYS = 14
AUDIT_FILE_MAX_BYTES = 10 * MIB

# --- Code-mode (funnel) ----------------------------------------------------
CODEMODE_MAX_CALLS = 500
CODEMODE_MAX_CONCURRENT = 6
CODEMODE_TIMEOUT_S = 300
CODEMODE_KEEP = 32
CODEMODE_LOG_MAX = 200
CODEMODE_LOG_CHARS = 2000
CODEMODE_OUTPUT_BYTES = 10 * MIB

# --- Approvals and sessions ------------------------------------------------
APPROVAL_TTL_S = 300
APPROVAL_MAX = 64
SESSION_IDLE_S = 7200
CLAIM_LEASE_S = 24 * 3600

# --- Argument parsing ------------------------------------------------------
PARSE_MAX_DEPTH = 4
BRACE_MAX = 64

# --- Workspace memory & instructions ---------------------------------------
MEMORY_MAX_BYTES = 32 * 1024
INSTRUCTIONS_VERSION = "gwb-instructions v2"
IDLE_STALE_WARN_S = 1800

# --- Traversal and shells --------------------------------------------------
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "dist"})
SHELLS = ("git-bash", "powershell", "cmd")

# --- Web turn-limit auto-continue ------------------------------------------
TURN_CALL_WARN_AT = 5
TURN_AUTO_CONTINUE_AT = 1
TURN_WINDOW_GAP_S = 300.0
TURN_AUTO_CONTINUE_DEBOUNCE_S = 25.0
TURN_AUTO_CONTINUE_MAX_HOPS = 30
# Re-check after the model's last tool call: the final reply and cross-device sync can lag well past one debounce.
TURN_AUTO_CONTINUE_RETRY_DELAYS_S = (35.0, 50.0, 90.0)
# Wake the chat when a background run_command/execute it left running finishes (daemons never count).
TURN_BG_POLL_S = 2.0
TURN_BG_WAIT_MAX_S = 1800.0
