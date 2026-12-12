"""Agent-spec permission rules passed to Claude Code's native CLI."""

import re
import shlex

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.builtins._shell import is_shell_interpreter, spawns_gated_command_as_child

_TOOL_RULE = re.compile(r"([A-Za-z][A-Za-z0-9_*-]*)(?:\((.*)\))?")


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


def _unsafe_rule(tool: str, scope: str | None) -> bool:
    tool = tool.casefold()
    if tool in {"write", "edit", "multiedit", "notebookedit"}:
        return scope is None or not scope.strip(" *?:") or scope.strip() == "//**"
    if tool == "mcp__omnigent":
        return True
    prefix, wildcard, _ = tool.partition("*")
    namespace = "mcp__omnigent__"
    if wildcard and (prefix.startswith(namespace) or namespace.startswith(prefix)):
        return True
    if tool not in {"bash", "powershell"}:
        return False
    if scope is None or any(marker in scope for marker in (";", "&", "|", "$(", "`")):
        return True
    try:
        command, *_ = shlex.split(scope.strip().removesuffix(":*"))
    except ValueError:
        return True
    executable = re.split(r"[/\\\\]", command)[-1].casefold().removesuffix(".exe")
    return (
        re.fullmatch(r"[\w./-]+", command) is None
        or executable.startswith("python")
        or executable in {"node", "env", "eval", "exec", "command"}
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
