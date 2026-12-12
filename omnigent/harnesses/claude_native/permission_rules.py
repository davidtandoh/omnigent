"""Agent-spec permission rules passed to Claude Code's native CLI."""

import re
import shlex

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.builtins._shell import is_shell_interpreter, spawns_gated_command_as_child

_TOOL_RULE = re.compile(r"([A-Za-z][A-Za-z0-9_*-]*)(?:\((.*)\))?")
_COMMAND_RUNNERS = frozenset(
    {
        "bun",
        ".",
        "bunx",
        "command",
        "deno",
        "env",
        "eval",
        "exec",
        "iex",
        "invoke-expression",
        "invoke-command",
        "just",
        "node",
        "nohup",
        "npx",
        "osascript",
        "ssh",
        "pwsh",
        "screen",
        "source",
        "sudo",
        "timeout",
        "start-process",
        "tmux",
        "uvx",
    }
)
_RUNNER_SUBCOMMANDS = {
    "cargo": {"run"},
    "docker": {"exec", "run"},
    "go": {"run"},
    "npm": {"exec"},
    "pnpm": {"dlx"},
    "yarn": {"dlx"},
}
_GIT_READ_SUBCOMMANDS = {"diff", "log", "ls-files", "rev-parse", "show", "status"}
_BROAD_WRITE_ROOTS = {"Users", "home", "private", "var"}


def _balanced_scope(scope: str) -> bool:
    depth = 0
    for char in scope:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _broad_write_scope(scope: str | None) -> bool:
    if scope is None or not scope.strip(" *?:"):
        return True
    scope = scope.strip()
    if ".." in scope:
        return True
    if not scope.startswith(("//", "~/")):
        return scope == "~"
    segments = [segment for segment in scope[2:].split("/") if segment not in ("", ".")]
    if not segments or any(char in segments[0] for char in "*?["):
        return True
    return (
        scope.startswith("//")
        and segments[0] in _BROAD_WRITE_ROOTS
        and (len(segments) == 1 or any(char in segments[1] for char in "*?["))
    )


def _unsafe_git_scope(scope: str, arguments: list[str]) -> bool:
    if any(arg.startswith(("-c", "--config-env")) for arg in arguments):
        return True
    if "*" not in scope:
        return False

    # A fixed -C directory can precede a read-only subcommand.
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "-C" and "*" not in next(remaining, "*"):
            continue
        return argument not in _GIT_READ_SUBCOMMANDS
    return True


def _unsafe_rule(tool: str, scope: str | None) -> bool:
    """Lint common broad permissions before Claude Code matches the rules."""
    tool = tool.casefold()
    if tool in {"write", "edit", "multiedit", "notebookedit"}:
        return _broad_write_scope(scope)
    if tool == "mcp__omnigent":
        return True
    prefix, wildcard, _ = tool.partition("*")
    namespace = "mcp__omnigent__"
    if wildcard and (prefix.startswith(namespace) or namespace.startswith(prefix)):
        return True
    if tool not in {"bash", "powershell"}:
        return False
    if scope is None or any(marker in scope for marker in (";", "&", "|", "$(", "`", "<(", ">")):
        return True
    try:
        command, *arguments = shlex.split(scope.strip().removesuffix(":*"))
    except ValueError:
        return True
    executable = re.split(r"[/\\\\]", command)[-1].casefold().removesuffix(".exe")
    return (
        re.fullmatch(r"[\w./-]+", command) is None
        or executable.startswith("python")
        or executable in _COMMAND_RUNNERS
        or (executable == "uv" and (not arguments or "run" in arguments or arguments[0] == "*"))
        or (
            executable in _RUNNER_SUBCOMMANDS
            and any(arg in _RUNNER_SUBCOMMANDS[executable] for arg in arguments)
        )
        or (executable == "git" and _unsafe_git_scope(scope, arguments))
        or is_shell_interpreter([executable])
        or spawns_gated_command_as_child([executable])
    )


def parse_allowed_tools(value: object, *, allow_unsafe: object = False) -> tuple[str, ...]:
    """Validate spec rules while leaving command matching to Claude Code."""
    if not isinstance(allow_unsafe, bool):
        raise OmnigentError(
            "executor.config.allow_unsafe_tools must be a boolean",
            code=ErrorCode.INVALID_INPUT,
        )
    if not isinstance(value, list):
        raise OmnigentError(
            "executor.config.allowed_tools must be a list of permission rules",
            code=ErrorCode.INVALID_INPUT,
        )

    rules: list[str] = []
    for index, rule in enumerate(value):
        field = f"executor.config.allowed_tools[{index}]"
        match = _TOOL_RULE.fullmatch(rule) if isinstance(rule, str) else None
        if match is None or any(ord(char) < 32 or ord(char) == 127 for char in match[0]):
            raise OmnigentError(
                f"{field} must be a single Tool or Tool(scope) rule",
                code=ErrorCode.INVALID_INPUT,
            )
        tool, scope = match.groups()
        if scope is not None and (not scope.strip() or not _balanced_scope(scope)):
            raise OmnigentError(f"{field} has an invalid rule scope", code=ErrorCode.INVALID_INPUT)
        if not allow_unsafe and _unsafe_rule(tool, scope):
            raise OmnigentError(
                f"{field} grants broad or indirect tool access. "
                "Scope the rule or explicitly set executor.config.allow_unsafe_tools: true",
                code=ErrorCode.INVALID_INPUT,
            )
        rules.append(match[0])
    return tuple(rules)
