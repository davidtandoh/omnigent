"""Tests for optional ``args.workspace`` sub-agent placement on ``sys_session_send``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner import app as runner_app
from omnigent.runner import subagent_work
from omnigent.runner.tool_dispatch import _subagent_workspace_from_args, execute_tool
from omnigent.spec.types import AgentSpec, ExecutorSpec, LLMConfig, ToolsConfig


def test_workspace_from_args_absent_or_plain_string() -> None:
    assert _subagent_workspace_from_args({"args": "plain string"}) is None
    assert _subagent_workspace_from_args({"args": {"input": "hi"}}) is None
    assert _subagent_workspace_from_args({"args": {"input": "hi", "workspace": None}}) is None


def test_workspace_from_args_resolves_directory_and_symlink(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    link = tmp_path / "repo-link"
    link.symlink_to(target, target_is_directory=True)

    assert _subagent_workspace_from_args(
        {"args": {"input": "hi", "workspace": str(target)}}
    ) == str(target.resolve())
    assert _subagent_workspace_from_args({"args": {"input": "hi", "workspace": str(link)}}) == str(
        target.resolve()
    )


@pytest.mark.parametrize(
    "bad_workspace",
    [
        123,
        "",
        "   ",
        " /tmp",
        "/tmp ",
        "/tmp\n",
        "~/repo",
        "relative/path",
        "/path/with\nnewline",
        "/" + "a" * 4097,
    ],
)
def test_workspace_from_args_rejects_invalid_values(bad_workspace: object) -> None:
    with pytest.raises(ValueError):
        _subagent_workspace_from_args({"args": {"input": "hi", "workspace": bad_workspace}})


def test_workspace_boundary_enforces_subagent_os_env_cwd(tmp_path: Path) -> None:
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.runner.tool_dispatch import _validate_subagent_workspace_boundary

    allowed_root = tmp_path / "allowed"
    inside = allowed_root / "repo"
    inside.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    bounded_child = AgentSpec(
        spec_version=1,
        name="bounded",
        description="bounded",
        os_env=OSEnvSpec(type="caller_process", cwd=str(allowed_root)),
    )
    subdir_child = AgentSpec(
        spec_version=1,
        name="needs_sub",
        description="needs_sub",
        os_env=OSEnvSpec(type="caller_process", cwd="./packages"),
    )
    parent = AgentSpec(
        spec_version=1,
        name="supervisor",
        sub_agents=[bounded_child, subdir_child],
    )

    assert _validate_subagent_workspace_boundary(str(inside), "bounded", parent) is None
    err_outside = _validate_subagent_workspace_boundary(str(outside), "bounded", parent)
    assert err_outside is not None and "outside" in err_outside

    err_missing_sub = _validate_subagent_workspace_boundary(str(inside), "needs_sub", parent)
    assert err_missing_sub is not None and "packages" in err_missing_sub
    (inside / "packages").mkdir()
    assert _validate_subagent_workspace_boundary(str(inside), "needs_sub", parent) is None


def test_workspace_from_args_rejects_missing_or_file(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ValueError, match="does not exist"):
        _subagent_workspace_from_args({"args": {"input": "hi", "workspace": str(missing)}})

    regular_file = tmp_path / "note.txt"
    regular_file.write_text("hello")
    with pytest.raises(ValueError, match="not a directory"):
        _subagent_workspace_from_args({"args": {"input": "hi", "workspace": str(regular_file)}})


def _parent_spec() -> AgentSpec:
    child = AgentSpec(
        spec_version=1,
        name="worker",
        description="worker",
        llm=LLMConfig(model="openai/gpt-5.4"),
        executor=ExecutorSpec(max_iterations=20, config={"harness": "claude-sdk"}),
    )
    return AgentSpec(
        spec_version=1,
        name="supervisor",
        llm=LLMConfig(model="openai/gpt-5.4"),
        executor=ExecutorSpec(max_iterations=40, config={"harness": "claude-sdk"}),
        tools=ToolsConfig(agents=["worker"]),
        sub_agents=[child],
    )


@pytest.mark.asyncio
async def test_sys_session_send_forwards_workspace_on_fresh_create(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "projects" / "quota-axi"
    target.mkdir(parents=True)

    monkeypatch.setattr(runner_app, "get_session_agent_id", lambda _sid: "ag_parent")
    create_bodies: list[dict[str, Any]] = []
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "GET"
            and request.url.path == "/v1/sessions/conv_parent/child_sessions"
        ):
            return httpx.Response(200, json={"data": []})
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(200, json={"id": "conv_parent", "agent_id": "ag_parent"})
        if request.method == "POST" and request.url.path == "/v1/sessions":
            create_bodies.append(json.loads(request.content))
            return httpx.Response(201, json={"id": "conv_child_ws"})
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_child_ws/events":
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(404, json={"error": str(request.url)})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_server_handler),
        base_url="http://server",
    ) as server_client:
        try:
            output = await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {
                        "agent": "worker",
                        "title": "repo-task",
                        "args": {"input": "check pwd", "workspace": str(target)},
                    }
                ),
                server_client=server_client,
                conversation_id="conv_parent",
                agent_spec=_parent_spec(),
                task_id="t1",
                session_inbox=session_inbox,
            )
        finally:
            subagent_work.unregister_subagent_work("conv_child_ws")
            subagent_work._session_inboxes_ref.pop("conv_parent", None)

    assert "Error:" not in output
    assert len(create_bodies) == 1
    assert create_bodies[0]["workspace"] == str(target.resolve())


@pytest.mark.asyncio
async def test_sys_session_send_omits_workspace_when_unspecified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_app, "get_session_agent_id", lambda _sid: "ag_parent")
    create_bodies: list[dict[str, Any]] = []
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "GET"
            and request.url.path == "/v1/sessions/conv_parent/child_sessions"
        ):
            return httpx.Response(200, json={"data": []})
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_parent":
            return httpx.Response(200, json={"id": "conv_parent", "agent_id": "ag_parent"})
        if request.method == "POST" and request.url.path == "/v1/sessions":
            create_bodies.append(json.loads(request.content))
            return httpx.Response(201, json={"id": "conv_child_inherit"})
        if (
            request.method == "POST"
            and request.url.path == "/v1/sessions/conv_child_inherit/events"
        ):
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(404, json={"error": str(request.url)})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_server_handler),
        base_url="http://server",
    ) as server_client:
        try:
            output = await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {
                        "agent": "worker",
                        "title": "inherit-task",
                        "args": {"input": "check pwd"},
                    }
                ),
                server_client=server_client,
                conversation_id="conv_parent",
                agent_spec=_parent_spec(),
                task_id="t1",
                session_inbox=session_inbox,
            )
        finally:
            subagent_work.unregister_subagent_work("conv_child_inherit")
            subagent_work._session_inboxes_ref.pop("conv_parent", None)

    assert "Error:" not in output
    assert len(create_bodies) == 1
    assert "workspace" not in create_bodies[0]


@pytest.mark.asyncio
async def test_sys_session_send_rejects_workspace_on_continuations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    monkeypatch.setattr(runner_app, "get_session_agent_id", lambda _sid: "ag_parent")
    posts: list[str] = []

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
        if (
            request.method == "GET"
            and request.url.path == "/v1/sessions/conv_parent/child_sessions"
        ):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "conv_existing",
                            "title": "worker:repo-task",
                            "sub_agent_name": "worker",
                            "status": "idle",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": str(request.url)})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_server_handler),
        base_url="http://server",
    ) as server_client:
        session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        try:
            by_id = await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {
                        "session_id": "conv_existing",
                        "args": {"input": "follow up", "workspace": str(target)},
                    }
                ),
                server_client=server_client,
                conversation_id="conv_parent",
                agent_spec=_parent_spec(),
                task_id="t1",
                session_inbox=session_inbox,
            )
            by_name = await execute_tool(
                tool_name="sys_session_send",
                arguments=json.dumps(
                    {
                        "agent": "worker",
                        "title": "repo-task",
                        "args": {"input": "follow up", "workspace": str(target)},
                    }
                ),
                server_client=server_client,
                conversation_id="conv_parent",
                agent_spec=_parent_spec(),
                task_id="t2",
                session_inbox=session_inbox,
            )
        finally:
            subagent_work._session_inboxes_ref.pop("conv_parent", None)

    assert "applies only when a sub-agent session is first created" in by_id
    assert "applies only when a sub-agent session is first created" in by_name
    assert posts == []
