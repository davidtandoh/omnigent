"""Exercise the example bundles through the spec loader and the runner tool gate."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from omnigent.policies.builtins.firstmate import protected_scope_guard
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


@pytest.fixture(scope="module")
def desk() -> AgentSpec:
    load_registry()
    return load(EXAMPLES / "firstmate", enforce_handler_allowlist=True)


@pytest.fixture
def gate(desk: AgentSpec, monkeypatch: pytest.MonkeyPatch) -> RunnerToolPolicyGate:
    for key in ("FIRSTMATE_KEEL_STATUS_FILE", "FIRSTMATE_QUOTA_FILE"):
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
        ("apply_patch", {"changes": [{"path": "notes.md", "kind": {"type": "add"}}]}, "allow"),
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
        ("sys_os_shell", {"command": f"cd '{tmp_path}' && touch unrelated-name/file"}),
        ("sys_os_shell", {"command": f"git -C '{tmp_path}' -C unrelated-name status"}),
        ("Bash", {"command": "git status", "cwd": str(alias)}),
    ]:
        verdict = await gate.evaluate_tool_call(tool, args)
        assert (verdict.action, verdict.policy_name) == ("deny", "protected_scope_guard")

    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(alias))
    verdict = await gate.evaluate_tool_call("Write", {"file_path": "relative.md"})
    assert verdict.action == "deny"


def test_scope_reads_the_canonical_tool_name() -> None:
    result = protected_scope_guard(
        {
            "type": "tool_call",
            "data": {"name": "sys_os_shell", "arguments": {"command": "git status"}},
        }
    )
    assert result["result"] == "ALLOW"


def quota(status: str) -> dict[str, object]:
    return {"providers": [{"provider": "claude", "state": {"status": status}}]}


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
