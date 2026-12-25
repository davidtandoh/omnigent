"""Bounds and blast-radius policies for the coding orchestrator.

Each public function is a :class:`FunctionPolicy` *factory*: it takes the
YAML ``factory_params`` as keyword arguments and returns an evaluator
callable ``fn(event[, config]) -> {"result": ..., "reason": ...}``.
The evaluators run runner-side at tool dispatch
(``omnigent/runner/policy.py``) and add no server routes.
"""

from __future__ import annotations

import logging
import ntpath
import posixpath
import re
import shlex
import stat
import sys
from collections.abc import Callable, Collection
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeAlias

from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_INTERPRETERS,
    SHELL_TOOLS,
    UnsupportedShellSyntax,
    is_unresolved_invocation,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
)
from omnigent.policies.builtins.safety import (
    ACP_FS_WRITE_TOOLS,
    CODEX_NATIVE_WRITE_TOOLS,
    NATIVE_WRITE_TOOLS,
    apply_patch_targets,
)

_logger = logging.getLogger(__name__)

# Heterogeneous JSON-shaped maps — the V0 policy event + decision payloads.
_Json: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# A ready ALLOW decision (the common case — most tool calls pass).
_ALLOW: _Json = {"result": "ALLOW"}

_SPAWN_BOUNDS_STATE_KEY = "_policy_spawn_bounds_dispatches"


def _decision(result: str, reason: str) -> _Json:
    """
    Build a Service-Policies-V0 decision dict.

    :param result: One of ``"ALLOW"``, ``"DENY"``, ``"ASK"``.
    :param reason: Human-readable explanation surfaced to the user
        (shown on ASK prompts and DENY messages), e.g.
        ``"git push is gated; approve to proceed."``.
    :returns: A decision dict, e.g.
        ``{"result": "ASK", "reason": "..."}``.
    """
    return {"result": result, "reason": reason}


def _tool_call(event: _Json, tool_names: Collection[str]) -> _Json | None:
    """
    Return the args dict of a matching ``tool_call`` event, else ``None``.

    :param event: A V0 event dict with ``type`` and ``data`` keys. For a
        tool call, ``data`` is ``{"name": "<name>", "arguments": {...}}``.
    :param tool_names: Tool names this policy acts on, e.g.
        ``{"sys_os_write", "sys_os_edit"}``.
    :returns: The ``args`` dict when *event* is a ``tool_call`` for one
        of *tool_names*, otherwise ``None`` (caller should ALLOW).
    """
    if event.get("type") != "tool_call":
        return None
    data = event.get("data")
    if not isinstance(data, dict) or data.get("name") not in tool_names:
        return None
    args = data.get("arguments")
    return args if isinstance(args, dict) else {}


# Catastrophic, effectively-irreversible commands — always DENY. ``rm`` and
# ``git push`` are NOT here: a single regex missed split/long flag forms
# (``rm -r -f``, ``rm --recursive --force``), root children (``rm -rf /etc``),
# and force/delete refspecs (``git push origin +main`` / ``--delete``). They are
# classified by the flag/refspec-robust helpers below instead.
_DENY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgit\b.*\breset\s+--hard\s+\w+/"),  # hard-reset to a remote ref
)

# Outward / destructive but recoverable — ASK the human first.
_ASK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh\s+(pr\s+merge|release|repo\s+delete)\b"),
    re.compile(r"\b(kubectl|helm|terraform|databricks)\b.*\b(apply|deploy|destroy|delete)\b"),
)

# Recursive-force ``rm`` of one of these (the directory itself) is catastrophic.
_RM_CRITICAL_DIRS: frozenset[str] = frozenset(
    {
        "/",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/var",
        "/boot",
        "/root",
        "/home",
        "/opt",
        "/dev",
        "/proc",
        "/sys",
    }
)
# Recursive-force ``rm`` of a path UNDER one of these system dirs is also
# catastrophic (system files). ``/home`` / ``/opt`` / ``/root`` are excluded: a
# path under them is scoped/recoverable and is gated at the ASK tier instead.
_RM_SYSTEM_PARENTS: frozenset[str] = frozenset(
    {"/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/var", "/boot", "/dev", "/proc", "/sys"}
)
# Common sudo options that consume the following argv token as their value.
_SUDO_VALUE_OPTS: frozenset[str] = frozenset(
    {
        "-C",
        "-D",
        "-g",
        "-h",
        "-p",
        "-R",
        "-r",
        "-T",
        "-t",
        "-U",
        "-u",
        "--chdir",
        "--chroot",
        "--close-from",
        "--command-timeout",
        "--group",
        "--host",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
        "--user",
    }
)
_GIT_GLOBAL_VALUE_OPTS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)
_PUSH_LONG_VALUE_OPTS = {
    "--repo",
    "--receive-pack",
    "--exec",
    "--push-option",
    "--recurse-submodules",
}
_PUSH_DENIED_LONG_OPTS = {"--mirror", "--prune", "--tags", "--follow-tags", "--force"}
_DEFAULT_PROTECTED_BRANCHES = ("main", "master", "dev", "develop", "trunk")
_ENV_ASSIGNMENT_RE: re.Pattern[str] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_SHELL_TOOLS: frozenset[str] = SHELL_TOOLS


def _quote_blind_statements(command: str) -> list[list[str]]:
    """
    Split a command line on ``;`` ``&&`` ``||`` ``|`` and newlines, ignoring quotes.

    Each piece is tokenized with :func:`shlex.split`, falling back to a
    whitespace split on a quoting error. Unlike the shared parser, this split
    still reaches text inside command substitutions, here-documents and quoted
    command strings (``watch "date; git push --force"``).

    :param command: A shell command string, e.g. ``"cd repo && rm -rf build"``.
    :returns: One token list per piece, e.g.
        ``[["cd", "repo"], ["rm", "-rf", "build"]]``.
    """
    statements: list[list[str]] = []
    for piece in re.split(r"&&|\|\||[;|\n]", command):
        piece = piece.strip()
        if not piece:
            continue
        try:
            argv = shlex.split(piece)
        except ValueError:
            argv = piece.split()
        if argv:
            statements.append(argv)
    return statements


def _interpreter_command_string(tokens: list[str]) -> tuple[str | None, bool] | None:
    """
    Resolve the ``-c`` command string of a shell interpreter and whether it runs.

    Shells take the command string from the first non-option operand, so
    ``bash -c -e '...'`` and ``bash -c -- '...'`` hide it after the flag. Options
    apply in order, so ``+n`` / ``+o noexec`` switch no-execute back off.
    Interactive shells ignore ``-n``, so ``i`` (or ``-o interactive``) never
    yields a syntax-only result; anything unclear is treated as executing.

    :param tokens: Resolved invocation tokens, e.g. ``["bash", "-n", "-c", "x"]``.
    :returns: ``None`` when *tokens* is not a shell interpreter. Otherwise
        ``(command string, syntax_only)``, where the string is ``None`` when the
        interpreter runs a script or stdin (``bash ./x.sh -c ...`` passes ``-c``
        to the script as an argument).
    """
    if tokens[0].rsplit("/", 1)[-1] not in SHELL_INTERPRETERS:
        return None
    noexec = interactive = has_c = False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in ("-o", "+o"):
            name = tokens[i + 1] if i + 1 < len(tokens) else ""
            if name == "noexec":
                noexec = tok[0] == "-"
            interactive = interactive or (tok[0] == "-" and name == "interactive")
            i += 2  # the option name is not an operand
            continue
        if tok in ("-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if re.fullmatch(r"[-+][A-Za-z]+", tok):
            if "n" in tok:
                noexec = tok[0] == "-"
            interactive = interactive or (tok[0] == "-" and "i" in tok)
            has_c = has_c or (tok[0] == "-" and "c" in tok)
            i += 1
            continue
        if tok.startswith("--"):
            i += 1
            continue
        break
    if not has_c or i >= len(tokens):
        return None, False
    return tokens[i], noexec and not interactive


def _shell_statements(command: str, _depth: int = 0) -> list[list[str]]:
    """
    Best-effort split of a shell command line into per-statement token lists.

    Reuses the shared shell parser: statements are split on every unquoted
    separator (``;`` ``&`` ``&&`` ``||`` ``|`` newline, subshell parentheses),
    env-assignment and wrapper prefixes (``sudo``, ``env``, ``nohup`` ...) are
    stripped, the command head is reduced to its
    basename (``/bin/rm`` -> ``rm``), and ``bash -c`` / ``eval`` / ``env -S``
    bodies are unwrapped recursively up to ``MAX_SHELL_NESTING``. The
    :func:`_quote_blind_statements` split is always included as well, so syntax
    the shared parser skips (``$(...)``, here-documents) is classified no more
    leniently than by that split alone. This is a heuristic safety net against
    accidental or obvious damage, not a security boundary (that is sandboxing).

    :param command: A shell command string, e.g. ``"cd repo && rm -rf build"``.
    :param _depth: Internal recursion guard for nested shell wrappers.
    :returns: One token list per statement, e.g.
        ``[["cd", "repo"], ["rm", "-rf", "build"]]``.
    """
    statements = _quote_blind_statements(command)
    if _depth > MAX_SHELL_NESTING:
        return statements
    try:
        segments = split_command_segments(command)
    except UnsupportedShellSyntax as exc:
        segments = exc.completed_segments
    for segment in segments:
        try:
            argv = shlex.split(segment)
        except ValueError:
            argv = segment.split()
        statements.extend(_argv_statements(argv, _depth))
    return statements


def _argv_statements(argv: list[str], depth: int) -> list[list[str]]:
    """
    Classify one already-tokenized invocation, unwrapping what it really runs.

    Shell interpreters (``bash -c BODY``) and ``eval`` run source text, so the
    body is re-segmented. ``env -S STRING`` only splits STRING into argv, so
    ``&`` / ``;`` in it are literal words and it stays one invocation.

    :param argv: Tokens of one statement, e.g. ``["env", "-S", "rm -rf /etc"]``.
    :param depth: Recursion depth of the enclosing :func:`_shell_statements`.
    :returns: Token lists to classify, e.g. ``[["rm", "-rf", "/etc"]]``.
    """
    resolved = real_invocation_tokens(argv)
    while resolved and resolved[0] == "--":
        # ``nohup -- rm ...``: ``--`` only ends the wrapper's options.
        resolved = real_invocation_tokens(resolved[1:])
    # A leading option means a wrapper's own flags were not modelled; keep
    # the raw tokens so the sudo-aware prefix parsing below still applies.
    if not resolved or is_unresolved_invocation(resolved):
        resolved = argv
    if not resolved:
        return []
    parsed = _interpreter_command_string(resolved)
    if parsed is None:
        # Not an interpreter: ``eval`` / ``env -S`` still use the shared parser.
        inner = unwrap_shell_command(resolved)
        if inner is not None:
            if resolved[0].rsplit("/", 1)[-1] == "env":
                if depth > MAX_SHELL_NESTING:
                    return [[resolved[0].rsplit("/", 1)[-1], *resolved[1:]]]
                try:
                    split_argv = shlex.split(inner)
                except ValueError:
                    split_argv = inner.split()
                return _argv_statements(split_argv, depth + 1)
            return _shell_statements(inner, depth + 1)
    else:
        body, syntax_only = parsed
        if body is not None and not syntax_only:
            return _shell_statements(body, depth + 1)
    return [[resolved[0].rsplit("/", 1)[-1], *resolved[1:]]]


def _rm_target_is_catastrophic(target: str) -> bool:
    """
    Whether ``rm -rf`` of *target* would be catastrophic / irreversible.

    Catastrophic = root, the whole home dir, a top-level critical dir itself
    (:data:`_RM_CRITICAL_DIRS`), or any path under a system dir
    (:data:`_RM_SYSTEM_PARENTS`, e.g. ``/etc/...``). A scoped path under
    ``/home`` / ``/opt`` / ``/tmp`` or a relative path is NOT catastrophic here
    (recoverable / the worker's own tree) — those fall to the ASK tier.

    :param target: A single tokenized ``rm`` argument, e.g. ``"/etc"``,
        ``"~"``, ``"build"``.
    :returns: ``True`` if deleting *target* recursively is catastrophic.
    """
    norm = target.rstrip("/") or "/"
    if norm in ("~", "$HOME", "${HOME}"):
        return True
    if target == "/*" or target.startswith("/*"):
        return True
    if norm in _RM_CRITICAL_DIRS:
        return True
    if target.startswith("/"):
        top = "/" + target.lstrip("/").split("/", 1)[0]
        if top in _RM_SYSTEM_PARENTS:
            return True
    return False


def _skip_shell_assignments(argv: list[str], start: int) -> int:
    """
    Return the first index after leading shell-style env assignments.

    Shell statements may prefix a command with temporary environment variables,
    e.g. ``CI=1 git push ...``. Those tokens are not the command itself and
    should not hide the destructive command from classification.

    :param argv: One statement's tokens, e.g. ``["CI=1", "git", "push"]``.
    :param start: Index where assignment scanning begins, e.g. ``0``.
    :returns: The first non-assignment index at or after *start*.
    """
    i = start
    while i < len(argv) and _ENV_ASSIGNMENT_RE.fullmatch(argv[i]):
        i += 1
    return i


def _command_index_after_shell_prefixes(argv: list[str]) -> int:
    """
    Return the command index after env assignments and optional ``sudo``.

    Parses shell-style env assignments plus common sudo flags so
    ``CI=1 sudo -n rm ...`` and ``sudo -u root rm ...`` classify the underlying
    command the same way as bare ``rm ...``.

    :param argv: One statement's tokens, e.g. ``["sudo", "-n", "rm", "-rf", "/"]``.
    :returns: The argv index of the command after any supported prefixes.
    """
    i = _skip_shell_assignments(argv, 0)
    if i >= len(argv) or argv[i] != "sudo":
        return i
    i += 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return _skip_shell_assignments(argv, i + 1)
        if tok.startswith("--"):
            i += 2 if tok in _SUDO_VALUE_OPTS and "=" not in tok and i + 1 < len(argv) else 1
            continue
        if tok.startswith("-") and tok != "-":
            value_opt_pos = next(
                (pos for pos, opt in enumerate(tok[1:]) if f"-{opt}" in _SUDO_VALUE_OPTS),
                None,
            )
            if value_opt_pos is None:
                i += 1
                continue
            value_is_attached = value_opt_pos < len(tok[1:]) - 1
            i += 1 if value_is_attached else 2
            continue
        return _skip_shell_assignments(argv, i)
    return len(argv)


def _rm_severity(argv: list[str]) -> str | None:
    """
    Classify a single ``rm`` statement by blast radius (flag-form robust).

    Detects a recursive ``rm`` in any spelling — combined (``-rf``, ``-Rf``),
    short (``-r``), or long (``--recursive``) — and a leading ``sudo`` wrapper,
    which the previous single regex matched only narrowly. Recursion is the
    blast-radius signal (mass deletion); ``-f`` does not change the verdict
    (matching the prior policy, which gated recursion with force optional). A
    recursive ``rm`` of a catastrophic target (:func:`_rm_target_is_catastrophic`)
    is ``"DENY"``; of any other target it is ``"ASK"``. A non-recursive ``rm``
    (single-file delete) returns ``None``.

    :param argv: One statement's tokens, e.g. ``["rm", "-rf", "/etc"]``.
    :returns: ``"DENY"``, ``"ASK"``, or ``None``.
    """
    i = _command_index_after_shell_prefixes(argv)
    if i >= len(argv) or argv[i] != "rm":
        return None
    recursive = False
    targets: list[str] = []
    positional_only = False  # everything after a bare ``--`` is a filename, not a flag
    for tok in argv[i + 1 :]:
        if positional_only:
            targets.append(tok)
        elif tok == "--":
            positional_only = True
        elif tok == "--force":
            continue
        elif tok == "--recursive":
            recursive = True
        elif tok.startswith("-") and len(tok) > 1 and not tok.startswith("--"):
            recursive = recursive or "r" in tok[1:] or "R" in tok[1:]
        elif not tok.startswith("-"):
            targets.append(tok)
    if not recursive:
        return None
    return "DENY" if any(_rm_target_is_catastrophic(t) for t in targets) else "ASK"


def _normalize_branch_name(branch: str) -> str:
    return "/".join(part for part in branch.strip().casefold().split("/") if part not in {"", "."})


def _is_deletable_branch_ref(ref: str, protected_branches: frozenset[str]) -> bool:
    # Unqualified refs can resolve to tags on the remote, even with --delete.
    if not ref.startswith("refs/heads/"):
        return False
    branch = _normalize_branch_name(ref.removeprefix("refs/heads/"))
    return (
        bool(branch)
        and branch not in protected_branches
        and not any(char in branch for char in ":$*?[")
    )


def _push_severity(argv: list[str], protected_branches: frozenset[str]) -> str | None:
    """Classify a git push, including deletions that always need a decision."""
    i = _command_index_after_shell_prefixes(argv)
    if i >= len(argv) or argv[i] != "git":
        return None
    j = i + 1
    while j < len(argv) and argv[j].startswith("-"):
        j += 2 if argv[j] in _GIT_GLOBAL_VALUE_OPTS and j + 1 < len(argv) else 1
    if j >= len(argv) or argv[j] != "push":
        return None

    delete = False
    options_ended = False
    operands: list[str] = []
    args = iter(argv[j + 1 :])
    for token in args:
        if options_ended or token == "-" or not token.startswith("-"):
            operands.append(token)
        elif token == "--":
            options_ended = True
        elif token.startswith("--"):
            option, equals, _ = token.partition("=")
            if option.startswith("--force") or any(
                denied.startswith(option) for denied in _PUSH_DENIED_LONG_OPTS
            ):
                return "DENY"
            if "--delete".startswith(option) and len(option) >= len("--de"):
                delete = True
            elif not equals and option in _PUSH_LONG_VALUE_OPTS:
                next(args, None)
        else:
            # The first -o consumes the rest of the bundle or a separate value.
            flags, push_option, value = token[1:].partition("o")
            if "f" in flags:
                return "DENY"
            delete = delete or "d" in flags
            if push_option and not value:
                next(args, None)

    refspecs = operands[1:]
    if any(
        ref.startswith("+")
        or ref == "tag"
        or any(part.startswith(("refs/tags/", "tags/")) for part in ref.split(":"))
        for ref in refspecs
    ):
        return "DENY"
    if delete:
        if refspecs and all(_is_deletable_branch_ref(ref, protected_branches) for ref in refspecs):
            return "DELETE_BRANCH"
        return "DENY"
    if any(ref.startswith(":") and ref != ":" for ref in refspecs):
        # Keep mixed updates and deletions denied even if the deletes name branches.
        if all(
            ref.startswith(":") and _is_deletable_branch_ref(ref[1:], protected_branches)
            for ref in refspecs
        ):
            return "DELETE_BRANCH"
        return "DENY"
    return "ASK"


def blast_radius(
    *,
    gate_pushes: bool = True,
    risky_action: str = "ASK",
    deny_reason: str = "Blocked by the blast-radius policy.",
    protected_branches: Collection[str] = _DEFAULT_PROTECTED_BRANCHES,
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: gate high-blast-radius shell commands by reversibility.

    Catastrophic, irreversible commands (force-push, ``rm -rf /``,
    hard-reset to a remote ref) are DENIED. Outward or destructive but
    recoverable commands (``git push``, ``gh pr merge``, ``rm -rf`` of a
    path, infra deploy/destroy) return ``risky_action``. Everything else
    — reads, tests, edits, and local git (commit / merge / worktree) — is
    ALLOWED.

    :param gate_pushes: When ``True`` (default), recoverable-but-outward
        commands return ``risky_action``. When ``False``, the
        catastrophic DENY set and the remote branch deletion gate still
        apply. Use only for trusted unattended batch runs.
    :param risky_action: Verdict for recoverable-but-outward commands:
        ``"ASK"`` (default) or ``"DENY"``.
    :param deny_reason: Reason text surfaced on a DENY decision.
    :param protected_branches: Branch names whose remote deletion is always denied.
        Defaults to main, master, dev, develop, and trunk. The comparison ignores
        case, surrounding whitespace, duplicate or trailing slashes, and dot segments.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    :raises ValueError: If ``risky_action`` is not ``"ASK"`` or ``"DENY"``.
    """
    if isinstance(protected_branches, str):
        raise ValueError("blast_radius: protected_branches must be a collection of branch names")
    normalized_protected_branches = frozenset(
        _normalize_branch_name(branch).removeprefix("refs/heads/") for branch in protected_branches
    )
    normalized_risky_action = risky_action.strip().upper()
    if normalized_risky_action not in {"ASK", "DENY"}:
        raise ValueError(
            f"blast_radius: risky_action must be 'ASK' or 'DENY', got {risky_action!r}"
        )

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Classify a ``sys_os_shell`` command by blast radius.

        :param event: V0 ``tool_call`` event for ``sys_os_shell``.
        :param config: Runtime config dict (unused; bounds come from the
            factory params).
        :returns: ALLOW / ASK / DENY decision dict.
        """
        # Native harnesses use different names for the same command-shaped
        # shell tool; all are normalized to a ``command`` argument.
        args = _tool_call(event, _SHELL_TOOLS)
        if args is None:
            return _ALLOW
        command = args.get("command")
        # A Bash / sys_os_shell call always carries a string ``command`` by
        # contract; a non-str is a malformed payload no pattern can classify, so
        # there is nothing to gate.
        if not isinstance(command, str):
            return _ALLOW
        # rm + git push are classified by flag/refspec-robust helpers (a regex
        # missed split/long rm flags, root children, and force/delete refspecs);
        # the remaining regex patterns cover git-reset / gh / infra tools.
        statements = _shell_statements(command)
        severities = {
            severity
            for statement in statements
            for severity in (
                _rm_severity(statement),
                _push_severity(statement, normalized_protected_branches),
            )
        }
        if "DENY" in severities or any(p.search(command) for p in _DENY_PATTERNS):
            return _decision("DENY", f"{deny_reason} (irreversible: {command!r})")
        if "DELETE_BRANCH" in severities or (
            gate_pushes and ("ASK" in severities or any(p.search(command) for p in _ASK_PATTERNS))
        ):
            reason = (
                "High-blast-radius command needs approval"
                if normalized_risky_action == "ASK"
                else deny_reason
            )
            return _decision(normalized_risky_action, f"{reason}: {command!r}")
        return _ALLOW

    return _evaluate


def spawn_bounds(
    *,
    max_dispatches_per_turn: int = 5,
    dispatch_tools: tuple[str, ...] = ("sys_session_send",),
) -> Callable[[_Json], _Json]:
    """
    Factory: cap how many workers the orchestrator may dispatch per turn.

    Counts the *dispatch_tools* tool calls within a single orchestrator turn
    and DENIES once *max_dispatches_per_turn* is exceeded, forcing fan-out in
    bounded waves rather than an unbounded fleet. The count is persisted in
    ``session_state`` because the deployed server rebuilds its policy engine
    for every tool call. Every request-phase event resets the persisted count
    — that is each inbound user-role message, including a sub-agent wake
    notice — so a wave collected by a wake gets a fresh budget. The closure
    remains the runner-local fallback, reset through ``reset_turn``.

    :param max_dispatches_per_turn: Maximum worker dispatches allowed in one
        turn, e.g. ``5``.
    :param dispatch_tools: Tool names that count as a worker dispatch, e.g.
        ``("sys_session_send",)``. A YAML list is accepted (coerced to a set).
    :returns: A stateful evaluator ``fn(event)`` carrying a ``reset_turn``
        attribute, returning a V0 decision dict.
    """
    counted = set(dispatch_tools)
    state = {"count": 0}

    def _evaluate(event: _Json) -> _Json:
        """
        Count and bound worker dispatches in the current turn.

        :param event: V0 event; a dispatch is a ``tool_call`` whose
            ``data["name"]`` is one of *dispatch_tools*.
        :returns: ALLOW, or DENY once the per-turn cap is exceeded.
        """
        if event.get("type") == "request":
            state["count"] = 0
            return {
                "result": "ALLOW",
                "state_updates": [
                    {"key": _SPAWN_BOUNDS_STATE_KEY, "action": "set", "value": 0},
                ],
            }
        if _tool_call(event, counted) is None:
            return _ALLOW
        session_state = event.get("session_state") or {}
        persisted = session_state.get(_SPAWN_BOUNDS_STATE_KEY, 0)
        persisted_count = persisted if isinstance(persisted, int) else 0
        # A fresh server engine starts the closure at 0 and reads the
        # persisted count; the runner gate has no session_state and keeps
        # counting in the closure. max() serves both without double counting.
        state["count"] = max(state["count"], persisted_count) + 1
        result: _Json = (
            _decision(
                "DENY",
                f"Exceeded {max_dispatches_per_turn} worker dispatches this turn; "
                "fan out in waves (collect the running batch before dispatching more).",
            )
            if state["count"] > max_dispatches_per_turn
            else {"result": "ALLOW"}
        )
        # Increment rather than set: an ASK from another policy defers this
        # write until approval, and replaying an absolute count would wind
        # back the dispatches counted in between.
        result["state_updates"] = [
            {"key": _SPAWN_BOUNDS_STATE_KEY, "action": "increment", "value": 1},
        ]
        return result

    def reset_turn() -> None:
        """
        Reset the closure's per-turn dispatch counter at each turn boundary.

        Clears only the runner-local closure; the persisted count in
        ``session_state`` is reset by the request-phase event instead.

        :returns: ``None``.
        """
        state["count"] = 0

    # FunctionPolicy looks for this attribute to reset per-turn state.
    _evaluate.reset_turn = reset_turn  # type: ignore[attr-defined]
    return _evaluate


def headless_subagent_purpose_guard(
    *,
    allowed_purposes: tuple[str, ...] = ("implement", "review", "explore", "search"),
    deny_reason: str = (
        "Every sys_session_send must declare what kind of work it is. Set "
        "args.purpose to one of `implement` (write product code — any code "
        "change, however small), `review` (judge a diff against its contract), "
        "or `explore` / `search` (read-only investigation). All sub-agents "
        "(`claude_code`, `codex`, `pi`) accept all of these."
    ),
) -> Callable[[_Json], _Json]:
    """
    Factory: require every ``sys_session_send`` to declare its ``args.purpose``.

    The orchestrator delegates all work through sub-agents, so each dispatch must be
    tagged with an explicit ``args.purpose`` drawn from *allowed_purposes*.
    The policy fails loud on an unmarked or out-of-set purpose, keeping
    dispatches intentional rather than letting the model spawn a sub-agent
    with no declared role.

    :param allowed_purposes: Explicit ``args.purpose`` values accepted for a
        sub-agent dispatch, e.g. ``"review"`` or ``"implement"``.
    :param deny_reason: Human-facing reason returned on DENY.
    :returns: An evaluator ``fn(event)`` returning DENY for unmarked or
        out-of-set ``sys_session_send`` calls.
    """
    allowed = set(allowed_purposes)

    def _evaluate(event: _Json) -> _Json:
        """
        Deny unmarked or disallowed sub-agent dispatches.

        :param event: V0 ``tool_call`` event for ``sys_session_send``.
        :returns: ALLOW when ``args.purpose`` is allowed, DENY otherwise.
        """
        args = _tool_call(event, {"sys_session_send"})
        if args is None:
            return _ALLOW
        child_args = args.get("args")
        if not isinstance(child_args, dict):
            return _decision("DENY", f"{deny_reason} Missing object args with purpose.")
        purpose = child_args.get("purpose")
        if not isinstance(purpose, str) or purpose not in allowed:
            return _decision(
                "DENY",
                f"{deny_reason} Set args.purpose to one of {sorted(allowed)!r} "
                "when this is a legitimate sub-agent task.",
            )
        return _ALLOW

    return _evaluate


@lru_cache(maxsize=256)
def _canonical_extra_root(root: Path) -> Path:
    canonical = root.resolve(strict=True)
    if not canonical.is_dir():
        raise ValueError("extra_roots entries must be directories")
    if canonical != root:
        # Accept the system alias without trusting links below it on policy rebuilds.
        if (
            sys.platform != "darwin"
            or not root.is_relative_to("/tmp")
            or canonical != Path("/private/tmp") / root.relative_to("/tmp")
        ):
            raise ValueError("extra_roots entries must be canonical directories")
        _logger.warning("Normalized worktree_guard extra root %s to %s", root, canonical)
    return canonical


def _worktree_extra_roots(values: list[str] | None) -> tuple[Path, ...]:
    """Pin exact directories while rejecting broad roots and traversal."""
    if not values:
        return ()
    home = Path.home()
    home_paths = (home, home.resolve())
    roots: list[Path] = []
    for value in values:
        root = Path(value)
        if (
            not root.is_absolute()
            or root == Path(root.anchor)
            or any(home_path.is_relative_to(root) for home_path in home_paths)
            or str(root) != value
            or ".." in root.parts
            or any(char in value for char in "*?[]\\")
        ):
            raise ValueError("extra_roots entries must be exact absolute subdirectories")
        try:
            canonical = _canonical_extra_root(root)
        except (OSError, RuntimeError, ValueError) as exc:
            _logger.warning("Skipping worktree_guard extra root %s: %s", root, exc)
            continue
        if any(home_path.is_relative_to(canonical) for home_path in home_paths):
            raise ValueError("extra_roots entries must be exact absolute subdirectories")
        roots.append(canonical)
    return tuple(roots)


def _is_real_directory(root: Path) -> bool:
    """Confirm the pinned directory and its ancestors still exist without symlinks."""
    try:
        return all(stat.S_ISDIR(path.lstat().st_mode) for path in (*reversed(root.parents), root))
    except OSError:
        return False


def _pin_workspace(location: object) -> Path | None:
    if isinstance(location, str):
        workspace = Path(location)
        try:
            if workspace.is_absolute() and workspace.resolve(strict=True) == workspace:
                return workspace if workspace.is_dir() else None
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def _safe_worktree_path(path: str, workspace: Path, extra_roots: tuple[Path, ...]) -> bool:
    """Resolve filesystem traversal after rejecting unsupported path spellings."""
    normalized = posixpath.normpath(path)
    if not path or "\\" in path or normalized.startswith(("//", "~")):
        return False
    if re.match(r"^[A-Za-z]:", normalized):
        return False
    try:
        target = (workspace / path).resolve()
        return target.is_relative_to(workspace) or any(
            target.is_relative_to(root) and _is_real_directory(root) for root in extra_roots
        )
    except (OSError, RuntimeError, ValueError):
        return False


# A drive-qualified Windows path such as ``C:\\work`` or ``C:/work``.
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\\\/]")


def _relative_to_cwd(path: str, cwd: object) -> str:
    """
    Rewrite an absolute *path* inside the trusted *cwd* as a relative path.

    :param path: A tool's target path, e.g. ``"/work/.worktrees/w1/a.py"``.
    :param cwd: The session cwd from the event, e.g. ``"/work/.worktrees/w1"``,
        or ``None`` when the caller forwarded none.
    :returns: The path relative to *cwd* when it is absolute and lies inside an
        absolute *cwd* (``"a.py"``), else *path* unchanged.
    """
    if not isinstance(cwd, str):
        return path
    if _WINDOWS_ABSOLUTE.match(cwd) and _WINDOWS_ABSOLUTE.match(path):
        root = ntpath.normcase(ntpath.normpath(cwd)).rstrip("\\")
        target = ntpath.normcase(ntpath.normpath(path))
        # A drive root ("C:") vouches for nothing, as "/" doesn't below.
        if root.endswith(":") or not target.startswith(root + "\\"):
            return path
        return target[len(root) + 1 :].replace("\\", "/")
    if not posixpath.isabs(cwd) or not posixpath.isabs(path):
        return path
    if "\\" in path or "\\" in cwd:
        return path
    root = posixpath.normpath(cwd)
    target = posixpath.normpath(path)
    if root == "/" or not target.startswith(root + "/"):
        return path
    return posixpath.relpath(target, root)


def worktree_guard(
    *,
    allowed_root: str = ".worktrees",
    extra_roots: list[str] | None = None,
    session_workspace: str | None = None,
    deny_reason: str = "Worker writes must stay inside its worktree.",
) -> Callable[[_Json, _Json], _Json]:
    """
    Confine file-writing tools to the session workspace and extra directories.

    :param allowed_root: Label for the worktree in the denial message.
    :param extra_roots: Exact absolute directories for this session, such as
        its scratchpad or a desk output directory.
    :param session_workspace: Recorded workspace supplied by the policy engine
        when building for a specific session.
    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning a V0 decision.
    """
    roots = _worktree_extra_roots(extra_roots)
    pinned_workspace = _pin_workspace(session_workspace)

    # Match Omnigent built-in OS write/edit, every Claude/Codex native write
    # tool (surfaced via the PreToolUse hook, Codex's ``apply_patch`` included),
    # Pi's native lowercase write/edit (surfaced via the pi ``tool_call`` hook)
    # and the ACP ``write_text_file`` goose and qwen delegate. Pi and ACP use the
    # same ``path`` argument key as the Omnigent tools.
    write_tools = (
        NATIVE_WRITE_TOOLS
        | CODEX_NATIVE_WRITE_TOOLS
        | ACP_FS_WRITE_TOOLS
        | {"sys_os_write", "sys_os_edit", "write", "edit"}
    )

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """Deny write targets that cannot be resolved inside an allowed root."""
        args = _tool_call(event, write_tools)
        if args is None:
            return _ALLOW
        workspace = pinned_workspace
        if session_workspace is None:
            workspace = _pin_workspace((event.get("context") or {}).get("workspace"))
        cwd_tool = event["data"].get("name") in CODEX_NATIVE_WRITE_TOOLS | ACP_FS_WRITE_TOOLS
        if workspace is None:
            if session_workspace is not None or not cwd_tool or roots:
                return _decision("DENY", f"{deny_reason} (workspace unavailable)")
        elif not _is_real_directory(workspace):
            return _decision("DENY", f"{deny_reason} (workspace unavailable)")

        # Inspect all path fields because the tool may ignore a decoy field.
        paths = [
            value
            for key in ("path", "file_path", "notebook_path")
            if isinstance(value := args.get(key), str)
        ]
        # An ACP edit or move can name several filesystem targets; the executor
        # collects them all into ``paths``, and each must pass.
        normalized_paths = args.get("paths")
        if isinstance(normalized_paths, list):
            paths.extend(path for path in normalized_paths if isinstance(path, str))
        if event["data"].get("name") in CODEX_NATIVE_WRITE_TOOLS:
            # A patch can touch several files: check each, so an in-tree first file
            # cannot vouch for an escaping later one, and refuse one we cannot read.
            paths = apply_patch_targets(event["data"].get("arguments"))
            if not paths:
                return _decision(
                    "DENY", f"{deny_reason} (no readable file targets in apply_patch)"
                )
        # Codex and the ACP agents (goose, qwen) name files by absolute path. Their
        # hook or executor forwards the session cwd, which the model cannot move, so
        # an absolute path inside it is checked as the relative path it stands for.
        # Claude's hook cwd follows a ``cd`` in Bash, so it is not used.
        cwd = event["data"].get("cwd") if cwd_tool else None
        for raw_path in paths:
            if workspace is not None:
                # Resolve the original path before any lexical normalization.
                target = raw_path
                if isinstance(cwd, str) and posixpath.isabs(cwd):
                    target = posixpath.join(cwd, raw_path)
                if not _safe_worktree_path(target, workspace, roots):
                    return _decision(
                        "DENY", f"{deny_reason} (outside {allowed_root}/: {raw_path!r})"
                    )
                continue
            path = _relative_to_cwd(raw_path, cwd)
            # Backslashes are not valid in POSIX paths and could confuse
            # downstream processing into treating them as separators, slipping a
            # ``..\\`` past the split-on-'/' traversal check.
            if "\\" in path:
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {raw_path!r})")
            # posixpath, NOT os.path: the tool contract is POSIX-shaped, and
            # ntpath.normpath rewrites "/" to "\", which makes the leading-"/" test
            # below inert on a Windows runner (absolute paths would ALLOW there).
            # normpath collapses ``..``/``.``/repeated slashes and pushes every
            # upward traversal to the front, so a single startswith catches every
            # escape form (e.g. "a/../../escape" → "../../escape").
            normalized = posixpath.normpath(path)
            if normalized.startswith(("/", "~", "..")):
                missing_cwd = (
                    " (no session cwd was forwarded)"
                    if event["data"].get("name") in CODEX_NATIVE_WRITE_TOOLS | ACP_FS_WRITE_TOOLS
                    and not isinstance(cwd, str)
                    else ""
                )
                return _decision(
                    "DENY", f"{deny_reason} (outside {allowed_root}/: {raw_path!r}){missing_cwd}"
                )
            # A drive-qualified path ("C:/Windows/x") is absolute on Windows but
            # reads as an ordinary relative dir named "C:" to posixpath, so the test
            # above misses it. Checked on the NORMALIZED path, not the raw one:
            # normpath strips a leading "./" (and collapses "a/../C:/..."), which
            # would otherwise hide the drive letter from a raw-string check. UNC
            # ("//server/share") keeps its leading slashes and is caught above.
            # ASCII-only: Windows drives are [A-Za-z], but str.isalpha() is
            # Unicode-aware and would also reject a relative dir named e.g. "Ω:".
            drive = normalized[:1]
            if drive.isascii() and drive.isalpha() and normalized[1:2] == ":":
                return _decision("DENY", f"{deny_reason} (outside {allowed_root}/: {raw_path!r})")
        return _ALLOW

    return _evaluate


def read_only_os(
    *,
    deny_reason: str = (
        "This agent is report-only: it may read files and run shell, but never "
        "write or edit them. Describe the change in your report instead of applying it."
    ),
) -> Callable[[_Json, _Json], _Json]:
    """
    Factory: deny every file-mutating tool call (report-only agents).

    DENIES ``sys_os_write`` / ``sys_os_edit`` and the Claude/Codex/Pi native
    ``Write`` / ``Edit`` / ``MultiEdit`` / ``NotebookEdit`` aliases. Reads, searches, and shell
    commands are left untouched — pair with :func:`blast_radius` to also bound
    shell blast radius. Use on agents whose contract is to investigate and
    report, never to change code (e.g. a security reviewer and its read-only
    sub-agents): unlike prompt discipline alone, an accidental ``sys_os_edit``
    is refused at the policy layer.

    :param deny_reason: Reason text surfaced on a DENY decision.
    :returns: An evaluator ``fn(event, config)`` returning DENY for any
        write/edit tool call, ALLOW otherwise.
    """

    # Match Omnigent built-in OS write/edit, every Claude/Codex native write
    # tool, Pi's native lowercase write/edit and ACP ``write_text_file`` — the
    # same tool set worktree_guard gates, so the two write policies stay in lockstep.
    write_tools = (
        NATIVE_WRITE_TOOLS
        | CODEX_NATIVE_WRITE_TOOLS
        | ACP_FS_WRITE_TOOLS
        | {"sys_os_write", "sys_os_edit", "write", "edit"}
    )

    def _evaluate(event: _Json, config: _Json) -> _Json:  # noqa: ARG001
        """
        Deny any file-mutating tool call.

        :param event: V0 ``tool_call`` event.
        :param config: Runtime config dict (unused).
        :returns: DENY for a write/edit tool, ALLOW otherwise.
        """
        if _tool_call(event, write_tools) is None:
            return _ALLOW
        return _decision("DENY", deny_reason)

    return _evaluate


# ── Registry ─────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, object]] = [
    {
        "handler": "omnigent.policies.builtins.orchestration.blast_radius",
        "kind": "factory",
        "name": "Block Dangerous Shell Commands",
        "description": "Allows safe shell commands, applies a configurable ASK or DENY action "
        "to recoverable risky commands, and always denies catastrophic commands such as "
        "force-push or rm -rf /. Supports Omnigent, Claude/Codex, Cursor, Pi, Hermes, and Goose.",
        "params_schema": {
            "type": "object",
            "properties": {
                "gate_pushes": {
                    "type": "boolean",
                    "description": "Controls recoverable risky commands such as ordinary pushes, "
                    "scoped recursive deletes, PR merges, and deployments. True applies "
                    "risky_action; false allows them without prompting. Catastrophic commands "
                    "are always denied.",
                    "default": True,
                },
                "risky_action": {
                    "type": "string",
                    "enum": ["ASK", "DENY"],
                    "description": "Action for recoverable risky commands when gate_pushes is "
                    "true, and for eligible remote branch deletions at either setting. "
                    "ASK prompts the user before execution. DENY blocks the command.",
                    "default": "ASK",
                },
                "protected_branches": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Branch names whose remote deletion is always denied. "
                    "Names are compared case-insensitively after normalizing slashes, "
                    "dot segments, and surrounding whitespace.",
                    "default": list(_DEFAULT_PROTECTED_BRANCHES),
                },
                "deny_reason": {
                    "type": "string",
                    "description": "Message shown when the policy returns DENY, including "
                    "catastrophic commands and recoverable commands blocked by "
                    "risky_action=DENY.",
                    "default": "Blocked by the blast-radius policy.",
                },
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.spawn_bounds",
        "kind": "factory",
        "name": "Limit Sub-Agent Dispatches Per Turn",
        "description": "Limits the number of sub-agent dispatches per turn "
        "to prevent runaway fan-out",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.headless_subagent_purpose_guard",
        "kind": "factory",
        "name": "Require Purpose on Sub-Agent Dispatches",
        "description": "Requires every sub-agent dispatch to declare a purpose "
        "(implement, review, explore, search)",
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.worktree_guard",
        "kind": "factory",
        "name": "Restrict Writes to Git Worktree",
        "description": "Blocks file writes (sys_os_write/edit, Claude/Codex native "
        "Write/Edit/MultiEdit/NotebookEdit, and Pi native write/edit) outside the worker's "
        "git worktree or configured extra roots to prevent cross-branch contamination",
        "params_schema": {
            "type": "object",
            "properties": {
                "allowed_root": {
                    "type": "string",
                    "description": "Label for the worktree in denial messages.",
                },
                "extra_roots": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact absolute directories for this session.",
                },
                "deny_reason": {"type": "string"},
            },
        },
    },
    {
        "handler": "omnigent.policies.builtins.orchestration.read_only_os",
        "kind": "factory",
        "name": "Report-Only (Deny File Writes)",
        "description": "Denies every file-mutating tool (sys_os_write/edit, Claude/Codex "
        "native Write/Edit/MultiEdit/NotebookEdit, and Pi native write/edit) so a "
        "report-only agent can read and run shell but never change code",
    },
]
