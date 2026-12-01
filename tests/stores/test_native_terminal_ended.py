"""The native-terminal ended record shares the session-state document."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_ENDED_AT = 1_796_030_868
_TODOS = [{"content": "Verify the example", "status": "in_progress", "activeForm": "Verifying"}]


@pytest.fixture
def store(tmp_path: Path) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'native-ended.db'}")


def test_a_new_session_has_no_ended_record(store: SqlAlchemyConversationStore) -> None:
    conv = store.create_conversation(title="Native ended fixture")

    loaded = store.get_conversation(conv.id)

    assert loaded is not None and loaded.native_terminal_ended_at is None


def test_ended_record_round_trips_and_clears(store: SqlAlchemyConversationStore) -> None:
    conv = store.create_conversation(title="Native ended fixture")

    assert store.set_native_terminal_ended_at(conv.id, _ENDED_AT) is True
    ended = store.get_conversation(conv.id)
    assert ended is not None and ended.native_terminal_ended_at == _ENDED_AT

    # A replacement terminal makes the session live again.
    assert store.set_native_terminal_ended_at(conv.id, None) is True
    live = store.get_conversation(conv.id)
    assert live is not None and live.native_terminal_ended_at is None


def test_ended_record_survives_policy_and_plan_writes(
    store: SqlAlchemyConversationStore,
) -> None:
    """Policy state and the Plan snapshot share the document; neither may drop the record."""
    conv = store.create_conversation(title="Native ended fixture")
    store.set_session_state(conv.id, {"policy_counter": 1})
    assert store.set_session_todos(conv.id, _TODOS)

    assert store.set_native_terminal_ended_at(conv.id, _ENDED_AT) is True
    store.set_session_state(conv.id, {"policy_counter": 2})
    assert store.set_session_todos(conv.id, [])

    loaded = store.get_conversation(conv.id)
    assert loaded is not None
    assert loaded.native_terminal_ended_at == _ENDED_AT
    # The record is not policy state: policies never see or overwrite it.
    assert loaded.session_state == {"policy_counter": 2}
    assert loaded.session_todos == []


def test_ended_record_for_a_missing_session_is_refused(
    store: SqlAlchemyConversationStore,
) -> None:
    assert store.set_native_terminal_ended_at("0" * 32, _ENDED_AT) is False
