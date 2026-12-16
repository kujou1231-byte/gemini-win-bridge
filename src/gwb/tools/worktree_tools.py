"""Git worktree isolation tools (gwb/<Name> branches under .gwb-worktrees)."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

from gwb.context import AppContext
from gwb.tools.dispatcher import Handler, ToolError, opt_bool, text

_WORKTREE_DIR = ".gwb-worktrees"
_BRANCH_PREFIX = "gwb/"
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_REF_RE = re.compile(r"^[A-Za-z0-9._/~^@-]{1,120}$")
_MAX_DIFF_CHARS = 24000


def _valid_ref(raw: object) -> str:
    ref = str(raw or "HEAD").strip() or "HEAD"
    if ref.startswith("-") or not _REF_RE.match(ref):
        raise ToolError(f"Invalid BaseRef: {ref!r}")
    return ref


def _valid_name(raw: object) -> str:
    if not isinstance(raw, str):
        raise ToolError("Name is required")
    name = raw.strip()
    if not name or not _NAME_RE.match(name) or ".." in name:
        raise ToolError("Name must match ^[A-Za-z0-9._-]{1,40}$ without '..'")
    return name


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise ToolError(f"git {' '.join(args[:2])} failed: {detail}")
    return proc


def _resolve_repo(ctx: AppContext, raw_repo: object) -> Path:
    if not isinstance(raw_repo, str) or not raw_repo.strip():
        raise ToolError("RepoPath is required")
    repo = Path(ctx.guard.resolve_read(raw_repo.strip()))
    if not repo.is_dir():
        raise ToolError(f"RepoPath is not a directory: {repo}")
    proc = _run_git(repo, ["rev-parse", "--show-toplevel"], check=False)
    if proc.returncode != 0:
        raise ToolError(f"RepoPath is not a Git repository: {repo}")
    return Path((proc.stdout or "").strip() or str(repo))


def _ensure_exclude(repo: Path) -> None:
    exclude = repo / ".git" / "info" / "exclude"
    if not exclude.parent.is_dir():
        return
    try:
        existing = exclude.read_text(encoding="utf-8", errors="replace") if exclude.is_file() else ""
        if _WORKTREE_DIR not in existing.splitlines() and f"{_WORKTREE_DIR}/" not in existing.splitlines():
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            exclude.write_text(f"{existing}{sep}{_WORKTREE_DIR}/\n", encoding="utf-8")
    except OSError:
        pass


def _wt_path(repo: Path, name: str) -> Path:
    return repo / _WORKTREE_DIR / name


def _branch_name(name: str) -> str:
    return f"{_BRANCH_PREFIX}{name}"


def _create_worktree(ctx: AppContext, args: dict) -> str:
    repo = _resolve_repo(ctx, args.get("RepoPath"))
    name = _valid_name(args.get("Name"))
    base_ref = _valid_ref(args.get("BaseRef"))
    wt_dir = _wt_path(repo, name)
    branch = _branch_name(name)
    if wt_dir.exists():
        raise ToolError(f"Worktree already exists: {wt_dir}")
    _ensure_exclude(repo)
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _run_git(repo, ["worktree", "prune"], check=False)
    branch_exists = _run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False).returncode == 0
    if branch_exists:
        porcelain = _run_git(repo, ["worktree", "list", "--porcelain"], check=False).stdout or ""
        if f"branch refs/heads/{branch}" in porcelain:
            raise ToolError(f"Branch {branch} is already checked out in another worktree")
        _run_git(repo, ["worktree", "add", "-B", branch, str(wt_dir), base_ref])
    else:
        _run_git(repo, ["worktree", "add", "-b", branch, str(wt_dir), base_ref])
    return (
        f"Created isolated worktree:\n"
        f"- WorktreePath: {wt_dir}\n"
        f"- Branch: {branch}\n"
        f"- BaseRef: {base_ref}"
    )


def _list_worktrees(ctx: AppContext, args: dict) -> str:
    repo = _resolve_repo(ctx, args.get("RepoPath"))
    proc = _run_git(repo, ["worktree", "list", "--porcelain"])
    raw = (proc.stdout or "").strip()
    return raw or "No worktrees found."


def _diff_worktree(ctx: AppContext, args: dict) -> str:
    repo = _resolve_repo(ctx, args.get("RepoPath"))
    name = _valid_name(args.get("Name"))
    wt_dir = _wt_path(repo, name)
    branch = _branch_name(name)
    if not wt_dir.is_dir():
        raise ToolError(f"Worktree does not exist: {wt_dir}")
    status = (_run_git(wt_dir, ["status", "--short"]).stdout or "").strip()
    head_branch = (_run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout or "HEAD").strip()
    stat = (_run_git(wt_dir, ["diff", "--stat", head_branch], check=False).stdout or "").strip()
    full_diff = (_run_git(wt_dir, ["diff", head_branch], check=False).stdout or "").strip()
    uncommitted = (_run_git(wt_dir, ["diff"], check=False).stdout or "").strip()
    combined_diff = full_diff or uncommitted
    if len(combined_diff) > _MAX_DIFF_CHARS:
        combined_diff = combined_diff[:_MAX_DIFF_CHARS] + "\n...(diff truncated)"
    return "\n".join(
        [
            f"Worktree: {wt_dir} (branch {branch})",
            f"Status:\n{status or '(clean)'}",
            f"Diff stat vs {head_branch}:\n{stat or '(no committed diff)'}",
            f"Diff:\n{combined_diff or '(empty)'}",
        ]
    )


def _merge_worktree(ctx: AppContext, args: dict) -> str:
    repo = _resolve_repo(ctx, args.get("RepoPath"))
    name = _valid_name(args.get("Name"))
    wt_dir = _wt_path(repo, name)
    branch = _branch_name(name)
    if not wt_dir.is_dir():
        raise ToolError(f"Worktree does not exist: {wt_dir}")

    auto_commit = opt_bool(args, "AutoCommit", True)
    commit_msg = str(args.get("CommitMessage") or f"gwb: worktree {name}").strip()

    status = (_run_git(wt_dir, ["status", "--porcelain"]).stdout or "").strip()
    if status:
        if not auto_commit:
            raise ToolError(f"Worktree {name} has uncommitted changes and AutoCommit=false")
        _run_git(wt_dir, ["add", "-A"])
        _run_git(wt_dir, ["commit", "-m", commit_msg])

    if (repo / ".git" / "MERGE_HEAD").exists():
        raise ToolError("Main repository has an unfinished merge; resolve or abort it first.")
    if _run_git(repo, ["diff", "--cached", "--quiet"], check=False).returncode != 0:
        raise ToolError(
            "Main repository has staged changes; commit or unstage them before merging worktree."
        )

    merge_proc = _run_git(repo, ["merge", "--no-ff", branch, "-m", commit_msg], check=False)
    if merge_proc.returncode != 0:
        conflicts = (_run_git(repo, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout or "").strip()
        if (repo / ".git" / "MERGE_HEAD").exists():
            _run_git(repo, ["merge", "--abort"], check=False)
        raise ToolError(
            f"Merge conflict aborted safely; main branch untouched.\n"
            f"Details: {(merge_proc.stderr or merge_proc.stdout or '').strip()}\n"
            f"Conflicting files:\n{conflicts or '(unknown)'}"
        )

    _run_git(repo, ["worktree", "remove", "--force", str(wt_dir)])
    _run_git(repo, ["branch", "-d", branch], check=False)
    return f"Merged branch {branch} into main repo and cleaned up {wt_dir}."


def _discard_worktree(ctx: AppContext, args: dict) -> str:
    repo = _resolve_repo(ctx, args.get("RepoPath"))
    name = _valid_name(args.get("Name"))
    wt_dir = _wt_path(repo, name)
    branch = _branch_name(name)
    if wt_dir.exists():
        _run_git(repo, ["worktree", "remove", "--force", str(wt_dir)])
    _run_git(repo, ["worktree", "prune"], check=False)
    _run_git(repo, ["branch", "-D", branch], check=False)
    return f"Discarded worktree {wt_dir} and deleted branch {branch}."


async def _handle_git_worktree(ctx: AppContext, args: dict) -> list[dict]:
    action = str(args.get("Action") or "list").strip().lower()
    if action == "list":
        return [text(await asyncio.to_thread(_list_worktrees, ctx, args))]
    if action == "diff":
        return [text(await asyncio.to_thread(_diff_worktree, ctx, args))]
    if ctx.config.emergency_readonly:
        raise ToolError("emergency read-only mode is active")
    if action == "create":
        return [text(await asyncio.to_thread(_create_worktree, ctx, args))]
    if action == "merge":
        return [text(await asyncio.to_thread(_merge_worktree, ctx, args))]
    if action == "discard":
        return [text(await asyncio.to_thread(_discard_worktree, ctx, args))]
    raise ToolError("Action must be one of: create, list, diff, merge, discard")


def handlers() -> dict[str, Handler]:
    return {"git_worktree": _handle_git_worktree}
