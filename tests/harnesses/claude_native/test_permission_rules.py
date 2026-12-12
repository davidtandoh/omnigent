"""Tests for Claude Code agent-spec permission lint."""

import pytest

from omnigent.errors import OmnigentError
from omnigent.harnesses.claude_native.permission_rules import parse_allowed_tools


@pytest.mark.parametrize(
    "rule",
    [
        "Bash(. *)",
        "Bash(source *)",
        "PowerShell(pwsh *)",
        "PowerShell(Invoke-Command *)",
        "PowerShell(Start-Process *)",
        "Bash(uvx *)",
        "Bash(bunx *)",
        "Bash(npm exec *)",
        "Bash(pnpm dlx *)",
        "Bash(yarn dlx *)",
        "Bash(docker run *)",
        "Bash(docker exec *)",
        "Bash(tmux *)",
        "Bash(screen *)",
        "Bash(go run *)",
        "Bash(cargo run *)",
        "Bash(git *)",
        "Bash(git:*)",
        "Bash(git -C /example *)",
        "Bash(git * status)",
        "Bash(git st*)",
        "Bash(git push:*)",
        "Bash(cat <(date))",
        "Bash(cat >(date))",
        "Edit(//Users/**)",
        "Write(//home/**)",
        "MultiEdit(//private/**)",
        "NotebookEdit(//var/**)",
        "Edit(//./Users//**)",
        "Edit(../**)",
        "Edit(/../**)",
        "Edit(./../**)",
        "Edit(**/../**)",
        "Edit(src/file..bak)",
    ],
)
def test_rejects_unsafe_permission_rule(rule: str) -> None:
    with pytest.raises(OmnigentError, match="allow_unsafe_tools"):
        parse_allowed_tools([rule])

    assert parse_allowed_tools([rule], allow_unsafe=True) == (rule,)


def test_accepts_scoped_permission_rules() -> None:
    rules = [
        "Edit(/example/worktree/**)",
        "Edit(//desk/data/**)",
        "Edit(//Users/example/worktree/**)",
        "Bash(git status:*)",
        "Bash(git diff *)",
        "Bash(git -C /example log *)",
        "Bash(git -C /example status)",
        "Bash(npm list *)",
        "Bash(docker ps *)",
        "Bash(go version)",
        "Bash(cargo check *)",
    ]

    assert parse_allowed_tools(rules) == tuple(rules)
