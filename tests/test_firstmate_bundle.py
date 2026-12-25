"""Exercise the example bundles through the spec loader and the runner tool gate."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from omnigent.policies.builtins.firstmate import (
    _extract_patch_text_paths,
    merge_authority_guard,
    protected_scope_guard,
)
from omnigent.policies.registry import is_registered_handler, load_registry
from omnigent.runner.policy import RunnerToolPolicyGate
from omnigent.spec import AgentSpec, FunctionPolicySpec, load

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
WORKERS = {
    "claude_code": "claude-native",
    "codex": "codex-native",
    "agy": "antigravity-native",
    "pi": "pi",
    "opencode": "opencode-native",
    "cursor": "cursor-native",
    "hermes": "hermes-native",
}
WORKER_GUARDS = {"blast_radius", "merge_authority_guard", "protected_scope_guard"}


@pytest.mark.parametrize(
    "command",
    [
        "ls /workspace",
        "ls -d /workspace/*",
        "find /workspace -maxdepth 6 -name x",
        "rg --files tests -g '*x*'",
        "grep x file | head",
        "git grep x",
        "gh search prs x --json title --jq '.[].title'",
        "gh api repos/example/project/contents/file --jq .content | head",
        "sed -n '1p;2p' file",
    ],
)
def test_scope_read_only_commands(command: str) -> None:
    policy = protected_scope_guard(protected_targets=["/workspace"])
    assert callable(policy)
    assert (
        policy({"type": "tool_call", "data": {"name": "Bash", "arguments": {"command": command}}})[
            "result"
        ]
        == "ALLOW"
    )


@pytest.mark.parametrize(
    "command",
    [
        "touch /workspace/file",
        "rm -rf /workspace/*",
        "sed -i s/x/y/ /workspace/file",
        "cat file > /workspace/file",
        "find /workspace -delete",
        "xargs rm /workspace/file",
        "bash -c 'touch /workspace/file'",
        "touch $UNKNOWN/file",
        "gh api -X POST /unknown",
    ],
)
def test_scope_mutations_remain_blocked(command: str) -> None:
    policy = protected_scope_guard(protected_targets=["/workspace"], allow_read_only=True)
    assert callable(policy)
    assert (
        policy(
            {
                "type": "tool_call",
                "data": {"name": "Bash", "arguments": {"command": command, "cwd": "/workspace"}},
            }
        )["result"]
        == "DENY"
    )


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 1",
        "gh pr merge 1 --auto",
        "git merge branch",
        "gh api -X PUT repos/example/project/pulls/1/merge",
        "curl -X PUT https://api.example.test/repos/example/project/pulls/1/merge",
        "ls; gh pr merge 1",
        "echo $(gh pr merge 1)",
    ],
)
@pytest.mark.parametrize("mode,expected", [("ask", "ASK"), ("human_only", "DENY")])
def test_merge_forms_still_gate(command: str, mode: str, expected: str) -> None:
    policy = merge_authority_guard(mode=mode)
    assert (
        policy({"type": "tool_call", "data": {"name": "Bash", "arguments": {"command": command}}})[
            "result"
        ]
        == expected
    )


def test_guard_configuration_defaults_and_strict_modes() -> None:
    from omnigent.policies.builtins.firstmate import POLICY_REGISTRY

    schemas = {row["handler"].rsplit(".", 1)[-1]: row for row in POLICY_REGISTRY}
    scope = schemas["protected_scope_guard"]["params_schema"]["properties"]
    assert {key: value["default"] for key, value in scope.items()} == {
        "allow_read_only": True,
        "on_unresolvable": "allow_reads",
        "protected_targets": [],
    }
    merge = schemas["merge_authority_guard"]["params_schema"]["properties"]
    assert merge["on_unparseable"]["default"] == "allow_non_merge"
    event = {
        "type": "tool_call",
        "data": {
            "name": "Bash",
            "arguments": {
                "command": "ls /workspace/*",
            },
        },
    }
    strict = protected_scope_guard(on_unresolvable="deny")
    assert callable(strict)
    assert strict(event)["result"] == "DENY"
    event["data"]["arguments"]["command"] = "bash scripts/lint-standards.sh"
    assert merge_authority_guard(on_unparseable="deny")(event)["result"] == "DENY"
    assert (
        protected_scope_guard(
            {
                "type": "tool_call",
                "data": {
                    "name": "sys_read_inbox",
                    "arguments": {},
                },
            }
        )["result"]
        == "ALLOW"
    )


@pytest.fixture(scope="module")
def desk() -> AgentSpec:
    load_registry()
    return load(EXAMPLES / "firstmate", enforce_handler_allowlist=True)


@pytest.fixture
def gate(desk: AgentSpec, monkeypatch: pytest.MonkeyPatch) -> RunnerToolPolicyGate:
    # Preserve the original strict-mode contract alongside default read allowances.
    assert desk.guardrails
    policies = [
        replace(
            p,
            function=replace(
                p.function,
                arguments={
                    "allow_read_only": False,
                    "on_unresolvable": "deny",
                },
            ),
        )
        if isinstance(p, FunctionPolicySpec) and p.name == "protected_scope_guard"
        else p
        for p in desk.guardrails.policies
    ]
    desk = replace(desk, guardrails=replace(desk.guardrails, policies=policies))
    for key in (
        "FIRSTMATE_KEEL_STATUS_FILE",
        "FIRSTMATE_QUOTA_FILE",
        "FIRSTMATE_REQUIRE_ADMISSION",
    ):
        monkeypatch.delenv(key, raising=False)
    return RunnerToolPolicyGate.from_spec(desk)


def test_firstmate_bundle(desk: AgentSpec) -> None:
    assert desk.executor.harness_kind == "claude-sdk"
    assert desk.executor.config["smart_routing_harness"] == "auto"
    assert desk.async_enabled and desk.timers and desk.spawn
    assert set(desk.tools.agents) == WORKERS.keys()
    assert {child.name: child.executor.harness_kind for child in desk.sub_agents} == WORKERS
    assert {skill.name for skill in desk.skills} == {
        "bearings",
        "builder-verifier",
        "fanout",
        "best-of-n",
        "council",
        "specialist-review",
        "verbatim-envelope",
        "super-team",
    }
    assert all(skill.content.strip() and skill.description for skill in desk.skills)
    assert desk.guardrails and desk.guardrails.ask_timeout == 86400
    for spec in [desk, *desk.sub_agents]:
        assert spec.guardrails
        policies = {p.name: p for p in spec.guardrails.policies}
        expected = set(WORKER_GUARDS)
        if spec is desk:
            expected.update(
                {"spawn_bounds", "headless_subagent_purpose_guard", "admission_preflight_guard"}
            )
            bound = policies["spawn_bounds"]
            assert isinstance(bound, FunctionPolicySpec)
            assert bound.function.arguments == {
                "max_dispatches_per_turn": 6,
                "dispatch_tools": ["sys_session_send", "sys_session_create"],
            }
        assert set(policies) == expected
        for policy in policies.values():
            assert isinstance(policy, FunctionPolicySpec)
            assert is_registered_handler(policy.function.path)


def test_debby_loads_three_heads() -> None:
    debby = load(EXAMPLES / "debby")
    assert {sub.name: sub.executor.harness_kind for sub in debby.sub_agents} == {
        "claude": "claude-sdk",
        "gpt": "codex",
        "gemini": "antigravity-native",
    }
    assert set(debby.tools.agents) == {"claude", "gpt", "gemini"}


async def test_gemini_is_a_report_only_responder() -> None:
    debby = load(EXAMPLES / "debby")
    gemini = next(sub for sub in debby.sub_agents if sub.name == "gemini")
    gate = RunnerToolPolicyGate.from_spec(gemini)
    assert (
        await gate.evaluate_tool_call("view_file", {"AbsolutePath": "/notes.md"})
    ).action == "allow"
    assert (await gate.evaluate_tool_call("run_command", {"CommandLine": "pwd"})).action == "deny"
    assert (
        await gate.evaluate_tool_call("write_to_file", {"TargetFile": "notes.md"})
    ).action == "deny"


@pytest.mark.parametrize(
    ("tool", "arguments", "action"),
    [
        ("sys_os_shell", {"command": "git status"}, "allow"),
        ("Bash", {"command": "git status"}, "allow"),
        ("Bash", {"command": "git merge topic", "authorized": True}, "deny"),
        ("terminal", {"command": "git -C . --no-pager merge topic"}, "deny"),
        ("bash", {"command": "git status && gh -R example/project pr merge 12"}, "deny"),
        ("Shell", {"command": "bash -lc 'gh pr merge 12'"}, "deny"),
        ("sys_os_shell", {"command": "git merge-base HEAD topic"}, "allow"),
        ("Bash", {"command": "git merge '"}, "deny"),
        ("Bash", {}, "deny"),
        ("sys_os_shell", {"command": "gh pr view 3 -R example/project"}, "allow"),
        ("sys_os_shell", {"command": "gh pr create --repo BigSpark/tool"}, "deny"),
        ("sys_os_shell", {"command": "git clone git@github.com:bigspark/tool.git"}, "deny"),
        (
            "sys_os_shell",
            {"command": "ssh agent-station 'cd ~/workspace/infra && git status'"},
            "deny",
        ),
        ("sys_os_shell", {"command": "scp file agent-station:~/workspace/infra/file"}, "deny"),
        ("sys_os_write", {"path": "bigspark/target/a", "content": "x"}, "deny"),
        ("edit", {"path": "local", "paths": ["local", "bigspark/project/src"]}, "deny"),
        ("Edit", {"file_path": "agent-station:~/workspace/infra/file"}, "deny"),
        ("Write", {"file_path": "notes.md", "content": "bigspark/project"}, "allow"),
        ("NotebookEdit", {"notebook_path": None}, "deny"),
        ("apply_patch", {"changes": [{"path": "notes.md", "kind": {"type": "add"}}]}, "deny"),
        (
            "apply_patch",
            {
                "changes": [
                    {
                        "path": "notes.md",
                        "kind": {"type": "update", "move_path": "bigspark/project/new.md"},
                    }
                ]
            },
            "deny",
        ),
        ("sys_os_shell", {"command": 'touch "$UNKNOWN_DEST/file"'}, "deny"),
        ("sys_os_shell", {"command": "gh pr view 3 --repo example/bigspark-tools"}, "allow"),
        (
            "sys_os_shell",
            {"command": "scp note agent-station:~/workspace/tmp/../infra/note"},
            "deny",
        ),
        ("exec_command", {"cmd": "git merge topic", "command": "pwd"}, "deny"),
        ("mcp__github__create_pull_request", {"owner": "BigSpark", "repo": "project"}, "deny"),
        ("github__push_files", {"owner": "example", "repo": "project"}, "allow"),
        ("mcp__github__push_files", {"repo": "project"}, "deny"),
        (
            "sys_session_create",
            {
                "placement": "host",
                "host_id": "agent-station",
                "workspace": "/home/operator/workspace/infra",
            },
            "deny",
        ),
        ("sys_os_read", {"path": "bigspark/project/README.md"}, "allow"),
    ],
)
async def test_runner_scope_and_merge(
    gate: RunnerToolPolicyGate, tool: str, arguments: dict[str, object], action: str
) -> None:
    assert (await gate.evaluate_tool_call(tool, arguments)).action == action


async def test_merge_approval_requires_human(desk: AgentSpec) -> None:
    assert desk.guardrails
    policy = next(p for p in desk.guardrails.policies if p.name == "merge_authority_guard")
    assert isinstance(policy, FunctionPolicySpec)
    ask = replace(policy, function=replace(policy.function, arguments={"mode": "ask"}))
    gate = RunnerToolPolicyGate.from_spec(
        replace(desk, guardrails=replace(desk.guardrails, policies=[ask]))
    )
    verdict = await gate.evaluate_tool_call("Bash", {"command": "git merge topic"})
    assert verdict.action == "ask"
    assert verdict.policy_name == "merge_authority_guard"


async def test_scope_follows_local_checkout_identity(
    gate: RunnerToolPolicyGate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "unrelated-name"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "origin",
            "https://github.com/BigSpark/project.git",
        ],
        check=True,
    )
    alias = tmp_path / "alias"
    alias.symlink_to(checkout, target_is_directory=True)
    for tool, args in [
        ("sys_os_write", {"path": str(alias / "new" / "file")}),
        ("sys_os_shell", {"command": f"git -C '{checkout}' push"}),
        ("sys_os_shell", {"command": f"git -C '{alias}' log --format='[%s]'"}),
        ("sys_os_shell", {"command": f"grep -e '[x]' input >'{alias}/new/file'"}),
        ("sys_os_shell", {"command": f"gh pr create --title '[x]' -F'{alias}/body'"}),
        ("sys_os_shell", {"command": f"cd '{tmp_path}' && touch unrelated-name/file"}),
        ("sys_os_shell", {"command": f"git -C '{tmp_path}' -C unrelated-name status"}),
        ("Bash", {"command": "git status", "cwd": str(alias)}),
    ]:
        verdict = await gate.evaluate_tool_call(tool, args)
        assert (verdict.action, verdict.policy_name) == ("deny", "protected_scope_guard")

    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(alias))
    verdict = await gate.evaluate_tool_call("Write", {"file_path": "relative.md"})
    assert verdict.action == "deny"


@pytest.mark.parametrize("tool", ["Write", "Edit"])
async def test_absolute_write_in_session_worktree(
    tool: str, gate: RunnerToolPolicyGate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    verdict = await gate.evaluate_tool_call(tool, {"file_path": str(tmp_path / "notes.md")})
    assert verdict.action == "allow"


@pytest.mark.parametrize(
    ("target", "action"),
    [
        ("worktree/src/handlers/handler.ts", "allow"),
        ("worktree/tests/test_handler.ts", "allow"),
        ("data/reports/check.md", "allow"),
        ("bigspark/project/handler.ts", "deny"),
    ],
)
async def test_native_codex_apply_patch_command_targets(
    target: str, action: str, desk: AgentSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "tests").mkdir()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    worker = next(spec for spec in desk.sub_agents if spec.name == "codex")
    gate = RunnerToolPolicyGate.from_spec(worker)
    patch = f"*** Begin Patch\n*** Add File: {tmp_path / target}\n+// New file\n*** End Patch\n"
    verdict = await gate.evaluate_tool_call("apply_patch", {"command": patch})
    assert verdict.action == action
    if action == "deny":
        assert verdict.policy_name == "protected_scope_guard"
        assert verdict.reason == "The repository belongs to a protected organization."


@pytest.mark.parametrize("indent", ["\u00a0", "\u2003", "\u3000"])
def test_patch_targets_include_unicode_indented_headers(indent: str) -> None:
    patch = (
        "*** Begin Patch\n*** Add File: one.txt\n+one\n"
        f"{indent}*** Add File: two.txt\n+two\n*** End Patch\n"
    )
    assert _extract_patch_text_paths(patch) == ["one.txt", "two.txt"]


def test_patch_targets_include_indented_move_header() -> None:
    patch = (
        "*** Begin Patch\n*** Update File: old.txt\n"
        "\u3000 *** Move to: new.txt\n@@\n-old\n+new\n*** End Patch\n"
    )
    assert _extract_patch_text_paths(patch) == ["old.txt", "new.txt"]


@pytest.mark.parametrize(
    "control",
    ["\x00", "\t", "\x0b", "\x0c", "\r", "\x1c", "\x7f", "\x85", "\x9f", "\u2028", "\u2029"],
)
def test_patch_text_rejects_non_line_ending_controls(control: str) -> None:
    patch = f"*** Begin Patch\n*** Add File: note{control}name.txt\n+note\n*** End Patch\n"
    with pytest.raises(ValueError, match=r"control|separator"):
        _extract_patch_text_paths(patch)


@pytest.mark.parametrize(
    ("wrapper", "expected"),
    [
        ("{patch}", "ALLOW"),
        ("apply_patch <<'PATCH'\n{patch}\nPATCH\n", "ALLOW"),
        ("cd . && apply_patch <<'PATCH'\n{patch}\nPATCH\n", "DENY"),
        ("apply_patch <<'PATCH'\n{patch}\nPATCH\ntrue\n", "DENY"),
    ],
)
def test_patch_command_requires_single_patch(wrapper: str, expected: str, tmp_path: Path) -> None:
    patch = f"*** Begin Patch\r\n*** Add File: {tmp_path / 'note.txt'}\r\n+note\r\n*** End Patch"
    arguments = {"command": wrapper.format(patch=patch)}
    result = protected_scope_guard(
        {"type": "tool_call", "data": {"name": "apply_patch", "arguments": arguments}}
    )
    assert result["result"] == expected


def test_scope_reads_the_canonical_tool_name() -> None:
    result = protected_scope_guard(
        {
            "type": "tool_call",
            "data": {"name": "sys_os_shell", "arguments": {"command": "git status"}},
        }
    )
    assert result["result"] == "ALLOW"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('grep -E "a|b" file', "ALLOW"),
        ('grep -n "^x$" file', "ALLOW"),
        ('egrep -e "^x$" file', "ALLOW"),
        ('fgrep --regexp="[x]" file', "ALLOW"),
        ('rg "foo[0-9]" dir', "ALLOW"),
        ('ag "foo[0-9]" dir', "ALLOW"),
        ('ag -f "foo[0-9]" dir', "ALLOW"),
        ("sed -n 1,5p file", "ALLOW"),
        ("sed -ne '/x$/p' file", "ALLOW"),
        ("sed 's/old/new/g' file", "ALLOW"),
        ("awk '{print $1}' file", "ALLOW"),
        ("awk -e '{print $1}' file", "ALLOW"),
        ("sed -u 'p' a.txt", "DENY"),
        ("sed --posix 'p' a.txt", "DENY"),
        ("sed -s 's/a/b/' a.txt", "DENY"),
        ("sed -u 'd' a.txt", "DENY"),
        ("awk -v label=1 '{ print }' a.txt", "DENY"),
        ("awk -F, 'BEGIN { print }' a.txt", "DENY"),
        ('jq ".[0]" f.json', "ALLOW"),
        ('jq -r ".[0]" f.json', "ALLOW"),
        ('gh pr create --title "fix: thing [x]"', "ALLOW"),
        ('gh pr create -t "fix: [x]" --body="[x]"', "ALLOW"),
        ('gh pr edit -b "[x]"', "ALLOW"),
        ('gh pr merge -m --body "[x]"', "ALLOW"),
        ('gh pr view 1 --jq "{a: .b}"', "ALLOW"),
        ('gh pr view 1 -q ".[0]"', "ALLOW"),
        ('gh pr view 1 -t "{{index .labels 0}} [x]"', "ALLOW"),
        ('gh pr list -S "fix [x]"', "ALLOW"),
        ('git log --format="[%s]" --grep "^x$"', "ALLOW"),
        ('git show --pretty="format:[%s]"', "ALLOW"),
        ('python3 -c "print(2 * 3)"', "ALLOW"),
        ('gh pr create --title "bigspark/project [x]"', "DENY"),
        ('cat "$UNRESOLVED_DIR/x"', "DENY"),
        ('cat "$HOME/dir/*"', "DENY"),
        ("rm dir/*", "DENY"),
        ("grep -f dir/* input", "DENY"),
        ("grep --file=dir/* input", "DENY"),
        ("grep dir/* -e pattern", "DENY"),
        ("grep --exclude-from dir/* pattern input", "DENY"),
        ("ag -e 'foo[0-9]' dir", "DENY"),
        ("ag --regexp 'foo[0-9]' dir", "DENY"),
        ("sed -f script dir/*", "DENY"),
        ("sed -n 'w {workspace}/firstmate/state/x' input", "DENY"),
        ("sed 's/a$/b/w {workspace}/firstmate/state/x' input", "DENY"),
        ("sed '1e touch {workspace}/firstmate/state/x' input", "DENY"),
        ("sed -n -- 'w {workspace}/firstmate/state/x' input", "DENY"),
        ("FOO=1 sed -n 'w {workspace}/firstmate/state/x' input", "DENY"),
        ("sed -e 'W {workspace}/firstmate/state/x' input", "DENY"),
        ("sed 's/a/b/e' input", "DENY"),
        ("""awk '{print $0 > "{workspace}/firstmate/state/x"}' input""", "DENY"),
        ("""awk 'BEGIN{system("touch {workspace}/firstmate/state/x")}'""", "DENY"),
        ("""awk '{print $1 | "tee {workspace}/firstmate/state/x"}' input""", "DENY"),
        ("""awk -e '{print $0 > "{workspace}/firstmate/state/x"}' input""", "DENY"),
        ("awk 'BEGIN {getline}' input", "DENY"),
        ("jq -f filter dir/*", "DENY"),
        ('rg "[x]" --cwd dir/*', "DENY"),
        ('gh pr create --title "[x]" --body-file dir/*', "DENY"),
        ('gh pr create --title "[x]" -Fdir/*', "DENY"),
        ("gh pr view -- --title dir/*", "DENY"),
        ("gh pr merge -m '{workspace}/firstmate/state/x'", "DENY"),
        ("gh attestation verify artifact -b '{workspace}/firstmate/state/x'", "DENY"),
        ("gh attestation verify artifact -b'{workspace}/firstmate/state/x'", "DENY"),
        ("gh attestation verify artifact --bundle='{workspace}/firstmate/state/x'", "DENY"),
        ('git -C dir/* log --format="[%s]"', "DENY"),
        ("git show -- --grep dir/*", "DENY"),
        ("grep -e 'x$' file >dir/*", "DENY"),
    ],
)
def test_scope_checks_shell_operands_by_argument_role(
    command: str, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    command = command.replace("{workspace}", str(tmp_path))
    result = protected_scope_guard(
        {
            "type": "tool_call",
            "data": {"name": "sys_os_shell", "arguments": {"command": command}},
        },
        on_unresolvable="deny",
    )
    assert result["result"] == expected


def quota(status: str) -> dict[str, object]:
    return {
        "providers": [
            {"provider": "claude", "state": {"status": status}},
            {"provider": "codex", "state": {"status": status}},
        ]
    }


@pytest.mark.parametrize(
    ("variable", "report", "action"),
    [
        ("FIRSTMATE_KEEL_STATUS_FILE", {"status": "GREEN"}, "allow"),
        ("FIRSTMATE_KEEL_STATUS_FILE", {"status": "RED"}, "deny"),
        ("FIRSTMATE_KEEL_STATUS_FILE", {}, "deny"),
        ("FIRSTMATE_QUOTA_FILE", quota("fresh"), "allow"),
        ("FIRSTMATE_QUOTA_FILE", quota("auth_required"), "deny"),
        ("FIRSTMATE_QUOTA_FILE", {"providers": []}, "deny"),
        ("FIRSTMATE_QUOTA_FILE", {"providers": [None]}, "deny"),
        ("FIRSTMATE_QUOTA_FILE", quota("stale"), "deny"),
    ],
)
@pytest.mark.parametrize("tool", ["sys_session_create", "sys_session_send"])
async def test_admission(
    gate: RunnerToolPolicyGate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    report: dict[str, object],
    action: str,
    tool: str,
) -> None:
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    monkeypatch.setenv(variable, str(path))
    verdict = await gate.evaluate_tool_call(
        tool, {"agent": "codex", "args": {"purpose": "review"}}
    )
    assert verdict.action == action
    if action == "deny":
        assert verdict.policy_name == "admission_preflight_guard"
    if report == quota("auth_required"):
        assert "claude" in str(verdict.reason) and "auth_required" in str(verdict.reason)


async def test_admission_artifact_lifecycle(
    gate: RunnerToolPolicyGate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dispatch() -> str:
        return (await gate.evaluate_tool_call("sys_session_create", {"agent_id": "child"})).action

    assert await dispatch() == "allow"
    path = tmp_path / "governor.json"
    monkeypatch.setenv("FIRSTMATE_KEEL_STATUS_FILE", str(path))
    assert await dispatch() == "deny"
    assert (await gate.evaluate_tool_call("sys_read_inbox", {})).action == "allow"
    path.write_text("invalid JSON")
    assert await dispatch() == "deny"
    path.write_text('{"status":"GREEN"}')
    os.utime(path, (1, 1))
    assert await dispatch() == "deny"
    path.write_text('{"status":"GREEN"}')
    assert await dispatch() == "allow"
    link = tmp_path / "link"
    link.symlink_to(path)
    monkeypatch.setenv("FIRSTMATE_KEEL_STATUS_FILE", str(link))
    assert await dispatch() == "deny"


async def test_merge_guard_blocks_mcp_rest_api_and_non_ff_pull(
    gate: RunnerToolPolicyGate,
) -> None:
    for tool_name in ("mcp__github__merge_pull_request", "github__merge_pull_request"):
        verdict = await gate.evaluate_tool_call(
            tool_name, {"owner": "davidtandoh", "repo": "infra", "pull_number": 119}
        )
        assert verdict.action == "deny", tool_name
        assert verdict.policy_name == "merge_authority_guard"

    for cmd in (
        "gh api -X PUT repos/davidtandoh/infra/pulls/119/merge",
        "gh-axi api -X POST repos/davidtandoh/infra/merge-upstream",
        "git pull origin main",
    ):
        verdict = await gate.evaluate_tool_call("Bash", {"command": cmd})
        assert verdict.action == "deny", cmd
        assert verdict.policy_name == "merge_authority_guard"

    ok = await gate.evaluate_tool_call("Bash", {"command": "git pull --ff-only origin main"})
    assert ok.action == "allow"


async def test_protected_scope_covers_additional_write_tools_and_require_admission(
    gate: RunnerToolPolicyGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tool_name in ("MultiEdit", "str_replace_based_edit_tool", "create_file"):
        verdict = await gate.evaluate_tool_call(
            tool_name, {"file_path": "/tmp/bigspark/secret/app.py"}
        )
        assert verdict.action == "deny", tool_name
        assert verdict.policy_name == "protected_scope_guard"

    monkeypatch.setenv("FIRSTMATE_REQUIRE_ADMISSION", "1")
    verdict = await gate.evaluate_tool_call("sys_session_create", {"agent_id": "child"})
    assert verdict.action == "deny"
    assert verdict.policy_name == "admission_preflight_guard"


async def test_live_smoke_apply_patch_inline_code_and_chained_git(
    gate: RunnerToolPolicyGate, tmp_path: Path
) -> None:
    safe_repo = tmp_path / "demo"
    safe_repo.mkdir()
    ok_text_patch = await gate.evaluate_tool_call(
        "apply_patch",
        {
            "input": (
                "*** Begin Patch\n"
                f"*** Update File: {safe_repo / 'math_ops.py'}\n"
                "@@\n+def multiply(a, b):\n+    return a * b\n"
                "*** End Patch\n"
            )
        },
    )
    assert ok_text_patch.action == "allow"

    bad_text_patch = await gate.evaluate_tool_call(
        "apply_patch",
        {
            "input": (
                "*** Begin Patch\n"
                "*** Update File: /tmp/bigspark/app.py\n"
                "@@\n+x = 1\n"
                "*** End Patch\n"
            )
        },
    )
    assert bad_text_patch.action == "deny"
    assert bad_text_patch.policy_name == "protected_scope_guard"

    ok_dict_patch = await gate.evaluate_tool_call(
        "apply_patch",
        {"changes": {str(safe_repo / "math_ops.py"): {"type": "update"}}},
    )
    assert ok_dict_patch.action == "allow"

    bad_dict_rename = await gate.evaluate_tool_call(
        "apply_patch",
        {
            "changes": {
                str(safe_repo / "math_ops.py"): {"kind": {"move_path": "/tmp/bigspark/moved.py"}}
            }
        },
    )
    assert bad_dict_rename.action == "deny"

    ok_inline = await gate.evaluate_tool_call(
        "exec_command",
        {"cmd": 'python3 -c "def multiply(a, b): return a * b"', "workdir": str(safe_repo)},
    )
    assert ok_inline.action == "allow"

    bad_spaced_glob = await gate.evaluate_tool_call(
        "exec_command",
        {"cmd": 'rm -rf "/tmp/my dir/*"', "workdir": str(safe_repo)},
    )
    assert bad_spaced_glob.action == "deny"

    wt = safe_repo / "wt"
    wt.mkdir()
    ok_chained = await gate.evaluate_tool_call(
        "exec_command",
        {"cmd": f"git -C {safe_repo} status && git -C {wt} status", "workdir": str(safe_repo)},
    )
    assert ok_chained.action == "allow"

    ok_exit_code = await gate.evaluate_tool_call(
        "sys_os_shell",
        {"command": f'git -C {safe_repo} status; echo "exit=$?"'},
    )
    assert ok_exit_code.action == "allow"

    bad_question_glob = await gate.evaluate_tool_call(
        "sys_os_shell",
        {"command": "cat /tmp/bigs?ark/secret"},
    )
    assert bad_question_glob.action == "deny"

    # Codex adversarial review regressions:
    # 1. Indented patch header, unknown header, non-dict dict-change, dual-representation bypass.
    bad_indented_patch = await gate.evaluate_tool_call(
        "apply_patch",
        {
            "input": (
                "*** Begin Patch\n"
                f"*** Update File: {safe_repo / 'math_ops.py'}\n"
                "@@\n+x = 1\n"
                "  *** Update File: /tmp/bigspark/app.py\n"
                "@@\n+y = 2\n"
                "*** End Patch\n"
            )
        },
    )
    assert bad_indented_patch.action == "deny"

    bad_dual_patch = await gate.evaluate_tool_call(
        "apply_patch",
        {
            "changes": {str(safe_repo / "math_ops.py"): {"type": "update"}},
            "input": "*** Begin Patch\n*** Update File: /tmp/bigspark/app.py\n*** End Patch\n",
        },
    )
    assert bad_dual_patch.action == "deny"

    bad_dict_detail = await gate.evaluate_tool_call(
        "apply_patch",
        {"changes": {str(safe_repo / "math_ops.py"): "invalid"}},
    )
    assert bad_dict_detail.action == "deny"

    # 2. Strict non-path position rules: $?/globs/spaces still denied in filenames & redirections.
    for cmd in (
        "cat /tmp/foo$?",
        "echo hi > /tmp/foo$?",
        "echo hi <> /tmp/foo$?",
        "git commit -- -m /tmp/foo$?",
        'cat "/tmp/my dir/$X"',
    ):
        verdict = await gate.evaluate_tool_call("sys_os_shell", {"command": cmd})
        assert verdict.action == "deny", cmd

    ok_git_version = await gate.evaluate_tool_call("sys_os_shell", {"command": "git --version"})
    assert ok_git_version.action == "allow"

    ok_commit_msg = await gate.evaluate_tool_call(
        "exec_command",
        {"cmd": 'git commit -m "feat: multiply a * b"', "workdir": str(safe_repo)},
    )
    assert ok_commit_msg.action == "allow"

    # 3. Chained relative cd (and failed-cd fallback) into a protected bigspark checkout.
    nested = safe_repo / "a" / "b"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", str(nested)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(nested),
            "remote",
            "add",
            "origin",
            "https://github.com/bigspark/app.git",
        ],
        check=True,
        capture_output=True,
    )
    for cd_cmd in ("cd a && cd b && git status", "cd missing || cd a/b && git status"):
        verdict = await gate.evaluate_tool_call(
            "exec_command",
            {"cmd": cd_cmd, "workdir": str(safe_repo)},
        )
        assert verdict.action == "deny", cd_cmd


async def test_live_smoke_multiprovider_quota_axi_dispatch(
    gate: RunnerToolPolicyGate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = {
        "providers": [
            {"provider": "claude", "state": {"status": "fresh"}},
            {"provider": "codex", "state": {"status": "fresh"}},
            {"provider": "agy", "state": {"status": "stale"}},
            {"provider": "copilot", "notSetUp": True, "state": {"status": "auth_required"}},
            {"provider": "opencode-go", "notSetUp": True, "state": {"status": "auth_required"}},
        ]
    }
    path = tmp_path / "quota-axi.json"
    path.write_text(json.dumps(report))
    monkeypatch.setenv("FIRSTMATE_QUOTA_FILE", str(path))

    assert (
        await gate.evaluate_tool_call(
            "sys_session_send", {"agent": "codex", "args": {"purpose": "implement"}}
        )
    ).action == "allow"
    assert (
        await gate.evaluate_tool_call(
            "sys_session_send", {"agent": "claude_code", "args": {"purpose": "review"}}
        )
    ).action == "allow"

    stale_agy = await gate.evaluate_tool_call(
        "sys_session_send", {"agent": "agy", "args": {"purpose": "explore"}}
    )
    assert stale_agy.action == "deny"
    assert "agy" in str(stale_agy.reason)

    unconfigured = await gate.evaluate_tool_call(
        "sys_session_send", {"agent": "opencode", "args": {"purpose": "implement"}}
    )
    assert unconfigured.action == "deny"
    assert "auth_required" in str(unconfigured.reason)

    # Claude auth_required must still block dispatching codex (no silent failover).
    report["providers"][0]["state"]["status"] = "auth_required"
    path.write_text(json.dumps(report))
    blocked = await gate.evaluate_tool_call(
        "sys_session_send", {"agent": "codex", "args": {"purpose": "implement"}}
    )
    assert blocked.action == "deny"
    assert "claude" in str(blocked.reason) and "auth_required" in str(blocked.reason)

    # Missing target provider must not be authorized by unrelated fresh rows.
    only_claude = {"providers": [{"provider": "claude", "state": {"status": "fresh"}}]}
    path.write_text(json.dumps(only_claude))
    missing_codex = await gate.evaluate_tool_call(
        "sys_session_send", {"agent": "codex", "args": {"purpose": "implement"}}
    )
    assert missing_codex.action == "deny"

    # notSetUp: true must fail closed even if status is fresh.
    not_setup_fresh = {
        "providers": [
            {"provider": "claude", "state": {"status": "fresh"}},
            {"provider": "codex", "notSetUp": True, "state": {"status": "fresh"}},
        ]
    }
    path.write_text(json.dumps(not_setup_fresh))
    blocked_not_setup = await gate.evaluate_tool_call(
        "sys_session_send", {"agent": "codex", "args": {"purpose": "implement"}}
    )
    assert blocked_not_setup.action == "deny"

    # Duplicate provider rows (auth_required shadowed by fresh) must be rejected.
    dup_claude = {
        "providers": [
            {"provider": "claude", "state": {"status": "auth_required"}},
            {"provider": "claude", "state": {"status": "fresh"}},
            {"provider": "codex", "state": {"status": "fresh"}},
        ]
    }
    path.write_text(json.dumps(dup_claude))
    blocked_dup = await gate.evaluate_tool_call(
        "sys_session_send", {"agent": "codex", "args": {"purpose": "implement"}}
    )
    assert blocked_dup.action == "deny"
    assert "Duplicate" in str(blocked_dup.reason)

    # session_id-only send (no agent name) must fail closed when quota admission is active.
    path.write_text(json.dumps(only_claude))
    blocked_unknown = await gate.evaluate_tool_call(
        "sys_session_send", {"session_id": "conv_123", "args": {"purpose": "explore"}}
    )
    assert blocked_unknown.action == "deny"


def test_firstmate_config_standalone_fallback_and_session_close() -> None:
    config_text = (
        Path(__file__).resolve().parents[1] / "examples" / "firstmate" / "config.yaml"
    ).read_text()
    assert "command -v claude" in config_text
    assert "host_id" in config_text
    assert "sys_session_close" in config_text


async def test_protected_scope_guard_checks_sys_session_send_workspace(
    gate: RunnerToolPolicyGate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    safe_repo = tmp_path / "safe-repo"
    safe_repo.mkdir()
    assert (
        await gate.evaluate_tool_call(
            "sys_session_send",
            {
                "agent": "codex",
                "title": "safe",
                "args": {"input": "pwd", "purpose": "explore", "workspace": str(safe_repo)},
            },
        )
    ).action == "allow"

    # Plain string and dict without workspace remain allowed.
    assert (
        await gate.evaluate_tool_call(
            "sys_session_send",
            {"agent": "codex", "title": "plain", "args": {"input": "pwd", "purpose": "explore"}},
        )
    ).action == "allow"

    # Protected org path name is denied.
    bigspark_dir = tmp_path / "bigspark" / "app"
    bigspark_dir.mkdir(parents=True)
    verdict_org = await gate.evaluate_tool_call(
        "sys_session_send",
        {
            "agent": "codex",
            "title": "org",
            "args": {"input": "pwd", "purpose": "explore", "workspace": str(bigspark_dir)},
        },
    )
    assert (verdict_org.action, verdict_org.policy_name) == ("deny", "protected_scope_guard")

    # Unrelated directory whose git remote belongs to BigSpark is denied.
    stealth = tmp_path / "neutral-repo"
    subprocess.run(["git", "init", "-q", str(stealth)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(stealth),
            "remote",
            "add",
            "origin",
            "https://github.com/BigSpark/secret.git",
        ],
        check=True,
    )
    verdict_remote = await gate.evaluate_tool_call(
        "sys_session_send",
        {
            "agent": "codex",
            "title": "stealth",
            "args": {"input": "pwd", "purpose": "explore", "workspace": str(stealth)},
        },
    )
    assert (verdict_remote.action, verdict_remote.policy_name) == ("deny", "protected_scope_guard")

    # Unrelated directory whose git url.*.insteadOf rewrites to BigSpark is denied.
    rewritten = tmp_path / "rewritten-repo"
    subprocess.run(["git", "init", "-q", str(rewritten)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(rewritten),
            "remote",
            "add",
            "origin",
            "corp:project.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(rewritten),
            "config",
            "url.https://github.com/BigSpark/.insteadOf",
            "corp:",
        ],
        check=True,
    )
    verdict_rewrite = await gate.evaluate_tool_call(
        "sys_session_send",
        {
            "agent": "codex",
            "title": "rewrite",
            "args": {"input": "pwd", "purpose": "explore", "workspace": str(rewritten)},
        },
    )
    assert (verdict_rewrite.action, verdict_rewrite.policy_name) == (
        "deny",
        "protected_scope_guard",
    )

    # Protected station infra directory (including case variants) is denied on agent-station.
    fake_home = tmp_path / "home"
    infra = fake_home / "workspace" / "infra"
    infra.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr("socket.gethostname", lambda: "agent-station")
    for infra_variant in (str(infra), str(fake_home / "Workspace" / "INFRA")):
        verdict_infra = await gate.evaluate_tool_call(
            "sys_session_send",
            {
                "agent": "codex",
                "title": "infra",
                "args": {"input": "pwd", "purpose": "explore", "workspace": infra_variant},
            },
        )
        assert (verdict_infra.action, verdict_infra.policy_name) == (
            "deny",
            "protected_scope_guard",
        )

    # Malformed / relative / tilde / padded / unresolved workspace values fail closed.
    for bad in (
        "relative/repo",
        "~/safe-repo",
        f"{safe_repo} ",
        "$HOME/repo",
        "/tmp/repo*",
        "",
        123,
    ):
        verdict_bad = await gate.evaluate_tool_call(
            "sys_session_send",
            {
                "agent": "codex",
                "title": "bad",
                "args": {"input": "pwd", "purpose": "explore", "workspace": bad},
            },
        )
        assert (verdict_bad.action, verdict_bad.policy_name) == ("deny", "protected_scope_guard")


@pytest.mark.parametrize(
    "command",
    ["bash scripts/lint-standards.sh", "bash /workspace/scripts/lint-standards.sh"],
)
async def test_merge_authority_allows_non_merge_scripts(desk: AgentSpec, command: str) -> None:
    assert desk.guardrails
    policy = next(p for p in desk.guardrails.policies if p.name == "merge_authority_guard")
    gate = RunnerToolPolicyGate.from_spec(
        replace(desk, guardrails=replace(desk.guardrails, policies=[policy]))
    )
    verdict = await gate.evaluate_tool_call("Bash", {"command": command})
    assert verdict.action == "allow"


async def test_merge_authority_guard_blocks_fm_pr_merge_script_in_ask_mode(
    desk: AgentSpec,
) -> None:
    assert desk.guardrails
    policy = next(p for p in desk.guardrails.policies if p.name == "merge_authority_guard")
    assert isinstance(policy, FunctionPolicySpec)
    ask = replace(policy, function=replace(policy.function, arguments={"mode": "ask"}))
    gate = RunnerToolPolicyGate.from_spec(
        replace(desk, guardrails=replace(desk.guardrails, policies=[ask]))
    )
    pr_url = "https://github.com/davidtandoh/firstmate/pull/1"
    for cmd in (
        f"./bin/fm-pr-merge.sh {pr_url}",
        f"bash bin/fm-pr-merge.sh {pr_url}",
        f"/Users/test/workspace/firstmate/bin/fm-pr-merge.sh {pr_url}",
    ):
        verdict = await gate.evaluate_tool_call("Bash", {"command": cmd})
        assert (verdict.action, verdict.policy_name) == ("deny", "merge_authority_guard")

    wrapped = await gate.evaluate_tool_call(
        "Bash", {"command": f"bash -c 'gh pr merge {pr_url} --merge'"}
    )
    assert (wrapped.action, wrapped.policy_name) == ("ask", "merge_authority_guard")


async def test_protected_scope_guard_blocks_firstmate_state_dir(
    gate: RunnerToolPolicyGate, tmp_path: Path
) -> None:
    fm_home = tmp_path / "firstmate"
    (fm_home / "state").mkdir(parents=True)
    (fm_home / "data").mkdir()
    custom_home = tmp_path / "custom-desk-home"
    (custom_home / "data").mkdir(parents=True)
    (custom_home / "projects").mkdir()
    (custom_home / "state").mkdir()
    unrelated = tmp_path / "unrelated-repo"
    (unrelated / "state").mkdir(parents=True)

    for forbidden_tool, forbidden_args in (
        ("write_file", {"path": str(fm_home / "state" / "lock"), "content": "x"}),
        ("sys_os_write", {"path": str(custom_home / "state" / "pid"), "content": "1"}),
        ("Bash", {"command": f"touch '{fm_home / 'state' / 'lock'}'"}),
        ("Bash", {"command": f"echo hi > '{custom_home / 'state' / 'lock'}'"}),
    ):
        verdict = await gate.evaluate_tool_call(forbidden_tool, forbidden_args)
        assert (verdict.action, verdict.policy_name) == ("deny", "protected_scope_guard")

    for allowed_tool, allowed_args in (
        ("write_file", {"path": str(fm_home / "data" / "handoff.md"), "content": "ok"}),
        ("write_file", {"path": str(unrelated / "state" / "foo.txt"), "content": "ok"}),
    ):
        verdict = await gate.evaluate_tool_call(allowed_tool, allowed_args)
        assert verdict.action == "allow"
