"""Refuse worker-session operations aimed at the production runtime checkout.

A self-hosted deployment can run two checkouts of hermes-agent side by side:

  runtime   ``<hermes root>/hermes-agent``        the tree the gateway boots as
                                              its own ``sys.path[0]``; it must
                                              sit exactly at the deployment
                                              base ref, clean.
  dev loop  ``<hermes root>/hermes-agent-main``   the checkout where work on
                                              hermes-agent itself happens:
                                              branch, PR, then a runtime-base
                                              flip moves the production tree.

The kanban dispatcher pins every worker's cwd to the task workspace, but the
pin was advisory: a worker could still ``cd`` into the runtime checkout, leave
it on a working branch, or write files into it. Each such edit dirties or moves
the tree the gateway is running from, flips the runtime-base gate RED and mints
a full-model rescue fire to repair what the worker broke.

This module enforces the pin for sessions the dispatcher spawned
(``HERMES_KANBAN_TASK`` in the environment — exactly the population whose cwd
is workspace-pinned): their terminal commands may READ the runtime checkout
but never cd into it, git-mutate it, or write into it, and their file tools
refuse writes resolving inside it. The refusal message names the dev-loop
checkout, the tree the work belongs in. Interactive sessions are untouched,
and the runtime updater — a plain shell script, never a worker terminal
session — is unaffected by construction.

The command analysis reuses the shell/git parsing machinery from
:mod:`tools.self_repo_guard` (command starts, quote/scope tracking, ``cd``
resolution, heredoc masking, git global options, aliases) so the two guards
parse commands identically instead of maintaining two grammars.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from hermes_constants import get_default_hermes_root
from tools.approval_detection import (
    _deobfuscate_shell_word_for_detection, _read_shell_word)
from tools.approval_parser_budget import _scan_shell
from tools.self_repo_guard import (
    _KNOWN_GIT_BUILTINS, _MAX_RECURSION, _SHELL_EXECUTABLES, _cd_target,
    _command_parts, _consume_options, _executable_name, _git_target_and_subcommand,
    _inspect_git_worktree, _inspect_github_cli, _is_within, _iter_shell_command_starts,
    _mask_heredocs, _mutates_worktree, _operator_before, _read_git_alias, _resolve,
    _scope_keys, _shell_consumes_heredoc, _shell_script_arg, _shell_words_at)

RUNTIME_CHECKOUT_ENV = "HERMES_RUNTIME_CHECKOUT"
DEV_CHECKOUT_ENV = "HERMES_DEV_CHECKOUT"
WORKER_TASK_ENV = "HERMES_KANBAN_TASK"


def runtime_checkout_root() -> Path | None:
    """Resolved production runtime checkout, or None when it does not exist.

    Env-overridable (``HERMES_RUNTIME_CHECKOUT``, the same variable the
    runtime-base gate uses) so tests and fixtures can drive the guard against
    throwaway trees. Defaults to ``<hermes root>/hermes-agent`` — the path the
    gateway service boots, regardless of which tree this process runs from.
    """
    raw = os.environ.get(RUNTIME_CHECKOUT_ENV, "").strip()
    try:
        root = Path(raw).expanduser() if raw else get_default_hermes_root() / "hermes-agent"
        root = root.resolve()
        return root if root.is_dir() else None
    except (OSError, ValueError):
        return None


def dev_loop_root() -> Path:
    """Resolved dev-loop checkout. Existence is not required — it is guidance
    in the refusal message, and the message must name it even mid-provision."""
    raw = os.environ.get(DEV_CHECKOUT_ENV, "").strip()
    root = Path(raw).expanduser() if raw else get_default_hermes_root() / "hermes-agent-main"
    try:
        return root.resolve()
    except OSError:
        return root


def worker_session_active() -> bool:
    """True when this process is a session the kanban dispatcher launched.

    The dispatcher pins ``HERMES_KANBAN_TASK`` (and the workspace cwd) on every
    worker it spawns; children a worker delegates to inherit it. That is
    exactly the population whose workspace pin this guard enforces. Rescue
    fires and the runtime updater are launched by plain shell scripts and never
    carry it, so they keep write access — the watchdog must stay able to repair
    the runtime tree until the updater is its only writer.
    """
    return bool(os.environ.get(WORKER_TASK_ENV, "").strip())


def guard_active() -> bool:
    """The exec guard applies to dispatcher-spawned worker sessions only."""
    return worker_session_active() and runtime_checkout_root() is not None


def refusal_message(operation: str, root: Path, dev: Path | None) -> str:
    dev_hint = (
        f" Do this work in the dev-loop checkout {dev} instead: branch there, push, "
        "open a PR against the fork, and let the runtime-base flip move the production tree."
        if dev is not None else ""
    )
    return (
        f"Refused: `{operation}` targets the production runtime checkout {root} — the tree "
        "hermes-gateway.service boots as its own sys.path[0], which must sit exactly at the "
        "deployment base, clean. Worker edits there flip the runtime-base gate RED and mint "
        f"full-model rescue fires.{dev_hint} Reads of the runtime checkout are fine; cd, "
        "git-mutations and writes are not."
    )


# ── Write-command operand grammar ───────────────────────────────────────────
# Commands whose POSITIONAL arguments name written paths. Value: the per-command
# options that consume an argument, and the index of the first path positional
# (chmod/chown/chgrp carry a mode/owner argument first; sed carries its script).
_POSITIONAL_WRITES: dict[str, tuple[frozenset[str], int]] = {
    "chmod": (frozenset({"--reference"}), 1),
    "chgrp": (frozenset({"--reference"}), 1),
    "chown": (frozenset({"--from", "--to", "--reference"}), 1),
    "mkdir": (frozenset({"-m", "--mode"}), 0),
    "rm": (frozenset(), 0),
    "rmdir": (frozenset(), 0),
    "tee": (frozenset(), 0),
    "touch": (frozenset({"-d", "--date", "-t", "-r", "--reference"}), 0),
    "truncate": (frozenset({"-o", "--io-blocks", "-r", "--reference", "-s", "--size"}), 0),
    "unlink": (frozenset(), 0),
    # sed's `-i` carries an ATTACHED suffix (`-i.bak`), never a separate
    # argument — listing it arg-taking would make _consume_options swallow the
    # sed script itself and the file operands would never be checked.
    "sed": (frozenset({"-e", "--expression", "-f", "--file", "-n",
                       "--quiet", "--silent", "-s", "--separate", "-z", "--null-data",
                       "--debug"}), 1),
}

# Commands whose DESTINATION is the last positional argument (or the value of a
# ``-t/--target-directory`` flag). rsync's destination is always its last
# positional — its ``-t`` means preserve-times, so it is not a dest flag here.
_DEST_WRITES: dict[str, frozenset[str]] = {
    "cp": frozenset({"-t", "--target-directory"}),
    "link": frozenset(),
    "ln": frozenset({"-t", "--target-directory"}),
    "mv": frozenset({"-t", "--target-directory"}),
    "rsync": frozenset(),
}


def _flag_value(args: list[str], names: tuple[str, ...]) -> str | None:
    """Value of the first *names* flag — separate (``-C dir``), short-attached
    (``-Cdir``) or long-attached (``--directory=dir``) form."""
    for index, arg in enumerate(args):
        if arg in names:
            return args[index + 1] if index + 1 < len(args) else None
        for name in names:
            if name.startswith("--"):
                if arg.startswith(f"{name}="):
                    return arg[len(name) + 1:]
            elif arg.startswith(name) and len(arg) > len(name) and arg[len(name)] != "-":
                return arg[len(name):]
    return None


def _sed_in_place(args: list[str]) -> bool:
    for arg in args:
        if arg.startswith("--in-place"):
            return True
        if arg.startswith("-") and not arg.startswith("--") and "i" in arg[1:]:
            return True
    return False


def _tar_extracts(args: list[str]) -> bool:
    for arg in args:
        if arg in ("--extract", "--get"):
            return True
        if arg.startswith("-") and not arg.startswith("--") and "x" in arg[1:]:
            return True
    return False


def _write_violation(name: str, args: list[str], current_dir: Path, root: Path) -> str | None:
    """First operand of write command *name* that resolves inside *root*."""
    candidates: list[str] = []
    if name in _POSITIONAL_WRITES:
        options, first_path = _POSITIONAL_WRITES[name]
        if name == "sed" and not _sed_in_place(args):
            return None
        index = _consume_options(args, 0, options)
        candidates.extend(args[index + first_path:])
    elif name in _DEST_WRITES:
        options = _DEST_WRITES[name]
        destination = _flag_value(args, ("-t", "--target-directory"))
        index = _consume_options(args, 0, options)
        positionals = args[index:]
        if destination is not None:
            candidates.append(destination)
        elif positionals:
            candidates.append(positionals[-1])
    elif name == "install":
        candidates.extend(filter(None, (
            _flag_value(args, ("-t", "--target-directory")),
            _flag_value(args, ("-d", "--directory")))))
        index = _consume_options(args, 0, frozenset({
            "-d", "--directory", "-g", "--group", "-m", "--mode",
            "-o", "--owner", "-t", "--target-directory"}))
        positionals = args[index:]
        if positionals:
            candidates.append(positionals[-1])
    elif name == "dd":
        candidates.extend(arg[3:] for arg in args if arg.startswith("of="))
    elif name == "tar":
        if _tar_extracts(args):
            value = _flag_value(args, ("-C", "--directory"))
            if value:
                candidates.append(value)
    elif name == "unzip":
        value = _flag_value(args, ("-d",))
        if value:
            candidates.append(value)
    elif name == "patch":
        candidates.extend(filter(None, (
            _flag_value(args, ("-d", "--directory")),
            _flag_value(args, ("-o", "--output")))))
        index = _consume_options(args, 0, frozenset({
            "-b", "--backup", "-d", "--directory", "-D", "--ifdef", "-E",
            "--remove-empty-files", "-F", "--fuzz", "-g", "--get", "-i", "--input",
            "-n", "--normal", "-o", "--output", "-p", "-R", "--reverse",
            "-r", "--reject-file", "-s", "--quiet", "--silent", "-t", "--batch",
            "-T", "--force", "-u", "--unified", "-V", "--version-control",
            "-z", "--suffix", "--binary", "--posix", "--no-backup-if-mismatch"}))
        candidates.extend(args[index:index + 2])
    for raw in candidates:
        if not raw:
            continue
        resolved = _resolve(raw, current_dir)
        if _is_within(resolved, root):
            return f"{name} {resolved}"
    return None


# ── Redirect targets ────────────────────────────────────────────────────────

def _redirect_violation(command: str, root: Path) -> str | None:
    """First ``>``-redirect in *command* (quote-aware) whose target resolves
    inside *root*.

    Only absolute / ``~`` targets are considered: a worker's cwd is pinned
    outside the runtime checkout (spawn pin + cd refusal + workdir refusal),
    so a relative redirect cannot land inside it. Runs on the heredoc-masked
    command so redirect-like text inside a heredoc body is scanned as a script
    by the heredoc recursion instead, and quote tracking keeps mentions inside
    string literals from being mistaken for redirects.
    """
    events = [(index, command[index], quote)
              for kind, index, _end, quote in _scan_shell(command, comments=True)
              if kind == "char"]
    for position, (index, char, quote) in enumerate(events):
        if char != ">" or quote is not None:
            continue
        previous = events[position - 1] if position else None
        if previous is not None and previous[1] == ">" and previous[2] is None:
            continue  # the second '>' of '>>': one operator, read once
        cursor = index + 1
        if cursor < len(command) and command[cursor] == ">":
            cursor += 1
        while cursor < len(command) and command[cursor] in " \t":
            cursor += 1
        _start, _end, raw_word = _read_shell_word(command, cursor)
        if _start == _end:
            continue
        target = _deobfuscate_shell_word_for_detection(raw_word)
        if not (target.startswith("/") or target.startswith("~")):
            continue
        resolved = _resolve(target, Path("/"))
        if _is_within(resolved, root):
            return f"> {resolved}"
    return None


# ── Git mutations of the runtime checkout ───────────────────────────────────

def _mutates_runtime(subcommand: str, args: list[str]) -> bool:
    """The self-repo git guard's mutations, plus the moves that leave the tree
    clean but flip the runtime-base gate: a ``commit`` moves the branch off the
    deployment base; ``apply``/``am`` dirty tracked files. Report-only and
    check-only spellings of ``apply`` and ``commit --dry-run`` are excused."""
    if subcommand in ("am",):
        return True
    if subcommand == "commit":
        return "--dry-run" not in args
    if subcommand == "apply":
        return not any(a in ("--check", "--stat", "--numstat", "--summary") for a in args)
    return _mutates_worktree(subcommand, args)


def _inspect_git_runtime(
    executable: str, args: list[str], current_dir: Path, env: dict[str, str], root: Path, depth: int,
) -> str | None:
    target, subcommand, sub_args, inline_aliases = _git_target_and_subcommand(
        args, current_dir, env)
    if subcommand is None:
        return None
    if subcommand == "worktree":  # names its victim as an argument: the cwd check does not apply
        return _inspect_git_worktree(sub_args, target, root)
    if not _is_within(target, root):
        return None
    if _mutates_runtime(subcommand, sub_args):
        return f"git {subcommand}"
    if subcommand in _KNOWN_GIT_BUILTINS or depth >= _MAX_RECURSION:
        return None
    alias = (inline_aliases[subcommand] if subcommand in inline_aliases
             else _read_git_alias(executable, target, subcommand))
    if not alias:
        return None
    if alias.startswith("!"):  # shell alias: scan it as a command
        return _find_violation(alias[1:], target, root, depth + 1)
    try:
        alias_args = shlex.split(alias, posix=True)
    except ValueError:
        return None
    return _inspect_git_runtime(executable, [*alias_args, *sub_args], target, {}, root, depth + 1)


# ── The walk ────────────────────────────────────────────────────────────────

def _find_violation(command: str, cwd: Path, root: Path, depth: int = 0) -> str | None:
    """Name of the first operation in *command* that would cd into, git-mutate
    or write *root*, else None."""
    if depth > _MAX_RECURSION or not command:
        return None
    masked_command, heredocs = _mask_heredocs(command)
    starts = sorted(set(_iter_shell_command_starts(masked_command)))
    scopes = _scope_keys(masked_command, [*starts, *(heredoc.opener for heredoc in heredocs)])
    # Bodies a bare shell reads (`bash <<EOF`, `cat <<EOF | bash`) are scripts: scan them.
    for heredoc in heredocs:
        if _shell_consumes_heredoc(masked_command, starts, scopes, heredoc.opener):
            operation = _find_violation("".join(heredoc.body), cwd, root, depth + 1)
            if operation:
                return operation
    redirect = _redirect_violation(masked_command, root)
    if redirect:
        return redirect
    # cwd per subshell scope; `cd` applies to the NEXT command only via `&&`, `;`, newline.
    cwd_by_scope: dict[tuple[int, ...], Path] = {(): cwd}
    pending_cd: dict[tuple[int, ...], Path] = {}
    for start in starts:
        scope = scopes[start]
        cwd_by_scope.setdefault(scope, cwd_by_scope.get(scope[:-1], cwd))
        pending = pending_cd.pop(scope, None)
        if pending is not None and _operator_before(masked_command, start) in {"&&", ";", "\n"}:
            cwd_by_scope[scope] = pending
        env, executable, args = _command_parts(_shell_words_at(masked_command, start))
        if executable is None:
            continue
        name = _executable_name(executable)
        current_dir = cwd_by_scope[scope]
        if name in {"cd", "pushd"}:
            target = _cd_target(executable, args, current_dir)
            if target is None:
                continue
            if _is_within(target, root):
                return f"cd {target}"
            pending_cd[scope] = target
            continue
        if name == "git":
            operation = _inspect_git_runtime(executable, args, current_dir, env, root, depth)
        elif name in ("gh", "hub"):
            operation = _inspect_github_cli(executable, args, current_dir, env, root, depth)
        elif name in _SHELL_EXECUTABLES:
            script = _shell_script_arg(args)
            operation = _find_violation(script, current_dir, root, depth + 1) if script else None
        else:
            operation = _write_violation(name, args, current_dir, root)
        if operation:
            return operation
    return None


# ── Public API ──────────────────────────────────────────────────────────────

def detect_runtime_checkout_violation(
    command: str, cwd: str | None,
    *, runtime_root: Path | None = None, dev_root: Path | None = None,
) -> tuple[bool, str | None]:
    """-> (blocked, message): whether *command* would cd into, git-mutate or
    write the production runtime checkout. Reads are never blocked."""
    root = runtime_checkout_root() if runtime_root is None else _resolve(str(runtime_root), Path("/"))
    if root is None or not command:
        return False, None
    operation = _find_violation(command, _resolve(cwd or "/", Path("/")), root)
    if operation is None:
        return False, None
    return True, refusal_message(operation, root, dev_root if dev_root is not None else dev_loop_root())


def file_write_refusal(path: str, task_id: str = "default") -> str | None:
    """Refusal message when a worker-session file tool write resolves inside
    the runtime checkout, else None. Resolution mirrors file_tools' own task
    anchor so a relative path sneaking in via ``../`` is caught too."""
    if not guard_active():
        return None
    root = runtime_checkout_root()
    raw = str(path or "")
    if root is None or not raw:
        return None
    if _resolve_file_target(raw, task_id, root) is not None:
        return refusal_message(f"write_file {raw}", root, dev_loop_root())
    return None


def _resolve_file_target(raw: str, task_id: str, root: Path) -> Path | None:
    resolved: str | None = None
    try:
        from tools.file_tools import _resolve_or_none
        resolved = _resolve_or_none(raw, task_id)
    except Exception:
        resolved = None
    candidates: list[Path] = [Path(resolved)] if resolved else []
    if raw.startswith(("/", "~")):
        candidates.append(_resolve(raw, Path("/")))
    for candidate in candidates:
        if _is_within(candidate, root):
            return candidate
    return None


def assert_worker_workspace_outside_runtime(workspace: str) -> None:
    """Spawn-side enforcement of the workspace pin: refuse to launch a worker
    whose cwd resolves inside the production runtime checkout.

    Runs in the DISPATCHER process, which carries no ``HERMES_KANBAN_TASK``
    env — the pin is enforced unconditionally, not gated on worker env.
    """
    root = runtime_checkout_root()
    if root is None or not workspace:
        return
    if _is_within(_resolve(str(workspace), Path("/")), root):
        raise RuntimeError(refusal_message(f"worker workspace {workspace}", root, dev_loop_root()))
