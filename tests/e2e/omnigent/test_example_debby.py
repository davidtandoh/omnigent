"""Loader contract for Debby and its three independent brainstorming heads."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.spec import load
from omnigent.spec.types import AgentSpec

# tests/e2e/omnigent/test_example_debby.py -> repo root is 3 parents up.
_DEBBY_BUNDLE = Path(__file__).resolve().parents[3] / "examples" / "debby"


@pytest.fixture(scope="module")
def debby_spec() -> AgentSpec:
    """Load and validate the debby bundle once for the module."""
    return load(_DEBBY_BUNDLE)


def test_debby_is_three_headed_cross_vendor(debby_spec: AgentSpec) -> None:
    assert debby_spec.name == "debby"
    assert sorted(debby_spec.tools.agents) == ["claude", "gemini", "gpt"]
    assert {a.name: a.executor.harness_kind for a in debby_spec.sub_agents} == {
        "claude": "claude-sdk",
        "gpt": "codex",
        "gemini": "antigravity-native",
    }


def test_debby_heads_are_unpinned(debby_spec: AgentSpec) -> None:
    for head in debby_spec.sub_agents:
        assert head.executor.model is None, head.name
        assert head.executor.profile is None, head.name


def test_debby_debate_skill_present(debby_spec: AgentSpec) -> None:
    """The ``debate`` skill is discovered from skills/debate/SKILL.md."""
    assert sorted(s.name for s in debby_spec.skills) == ["debate"]


def test_debby_has_os_env(debby_spec: AgentSpec) -> None:
    """
    Debby carries an ``os_env`` block so the bridged ``sys_os_*`` tools register
    for the brainstorming surface. The shipped sandbox is ``type: none`` so the
    bundle loads on macOS too. Dropping ``os_env`` would leave the heads with no
    file/shell tools at all.
    """
    assert debby_spec.os_env is not None
    assert debby_spec.os_env.type == "caller_process"
    assert debby_spec.os_env.sandbox is not None
    assert debby_spec.os_env.sandbox.type == "none"
