"""P3 restart characterization: process-local caches, cold reads, and window horizons.

The delivery guards are intentionally process-local. Clearing the plugin caches is the
test stand-in for a fresh process: dedup, rate and operation replay state disappear,
while hop accounting is recovered by a cold read of the stored transcript. Window edges
are exercised with a fake monotonic clock so the tests are deterministic.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "_restart_helpers", Path(__file__).resolve().parent / "test_intercom.py"
)
_HELPERS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_HELPERS)
RecordingContext = _HELPERS.RecordingContext
_create_state_db = _HELPERS._create_state_db
_load_plugin = _HELPERS._load_plugin

CALLER = "local-caller-0001"
TARGET = "local-target-0001"
THIRD = "local-third-0001"


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes_home"
    home.mkdir()
    _create_state_db(home / "state.db")
    return home


def _insert_sessions(home: Path, rows: list[tuple[str, str, float]]) -> None:
    con = sqlite3.connect(str(home / "state.db"))
    for sid, title, activity in rows:
        con.execute(
            "INSERT INTO sessions (id, source, model, parent_session_id, started_at, "
            "ended_at, end_reason, message_count, title, archived, session_key, last_activity_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid, "local", "m", None, 1.0, None, None, 1, title, 0,
                f"agent:main:local:dm:{sid}", activity,
            ),
        )
        con.execute(
            "INSERT OR REPLACE INTO gateway_routing (session_key, entry_json) VALUES (?, ?)",
            (f"agent:main:local:dm:{sid}", json.dumps({"session_id": sid})),
        )
    con.commit()
    con.close()


def _pair(tmp_path: Path, **settings: Any):
    home = _home(tmp_path)
    _insert_sessions(home, [(CALLER, "Caller", 9.0), (TARGET, "Target", 8.0)])
    return home, RecordingContext(home, settings=settings)


def _send(ctx: RecordingContext, **kwargs: Any) -> dict[str, Any]:
    plugin = _load_plugin()
    caller = str(kwargs.pop("caller", CALLER))
    return json.loads(plugin.delivery.tool_session_send(kwargs, ctx=ctx, session_id=caller))


def _message(home: Path, sid: str, text: str, timestamp: float) -> None:
    con = sqlite3.connect(str(home / "state.db"))
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', ?, ?)",
        (sid, text, timestamp),
    )
    con.commit()
    con.close()


@pytest.fixture
def restart():
    """Simulate a fresh plugin process by dropping every in-memory delivery cache."""
    plugin = _load_plugin()
    delivery = plugin.delivery

    def _clear() -> None:
        with delivery._LOCK:
            delivery._RECENT_SENDS.clear()
            delivery._TURN_HOP.clear()
            delivery._OPERATIONS.clear()
            delivery._BUCKET_HORIZON.clear()

    return _clear


def test_restart_forgets_in_process_dedup_window(tmp_path: Path, monkeypatch, restart) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=120, burst_window_seconds=600, max_messages_per_window=10
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="same body")
    duplicate = _send(ctx, target=TARGET, message="same body")
    assert first["ok"] is True, first
    assert duplicate["ok"] is False and duplicate["error"] == "duplicate_message", duplicate
    assert len(ctx.injected) == 1

    restart()
    assert not plugin.delivery._RECENT_SENDS and not plugin.delivery._BUCKET_HORIZON

    after = _send(ctx, target=TARGET, message="same body")
    assert after["ok"] is True, after
    assert "replayed" not in after
    assert len(ctx.injected) == 2


def test_restart_forgets_in_process_rate_window(tmp_path: Path, monkeypatch, restart) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=0, burst_window_seconds=600, max_messages_per_window=1
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="one")
    limited = _send(ctx, target=TARGET, message="two")
    assert first["ok"] is True, first
    assert limited["ok"] is False and limited["error"] == "rate_limited", limited
    assert len(ctx.injected) == 1

    restart()
    after = _send(ctx, target=TARGET, message="two")
    assert after["ok"] is True, after
    assert len(ctx.injected) == 2


def test_restart_forgets_process_local_operation_replay_and_conflict(
    tmp_path: Path, monkeypatch, restart
) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=0, burst_window_seconds=600, max_messages_per_window=10
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="one", request_id="op-1")
    replay = _send(ctx, target=TARGET, message="one", request_id="op-1")
    conflict = _send(ctx, target=TARGET, message="two", request_id="op-1")
    assert first["ok"] is True, first
    assert replay["ok"] is True and replay.get("replayed") is True, replay
    assert conflict["ok"] is False and conflict["error"] == "request_conflict", conflict
    assert len(ctx.injected) == 1

    restart()
    assert not plugin.delivery._OPERATIONS
    after = _send(ctx, target=TARGET, message="two", request_id="op-1")
    assert after["ok"] is True, after
    assert "replayed" not in after
    assert len(ctx.injected) == 2


@pytest.mark.parametrize(
    ("card_hop", "card_max", "expected_error"),
    [(1, 3, None), (2, 2, "max_hops_exceeded"), (1, 1, "max_hops_exceeded")],
)
def test_restart_recovers_hop_and_budget_from_stored_card(
    tmp_path: Path, restart, card_hop: int, card_max: int, expected_error: str | None
) -> None:
    home, ctx = _pair(tmp_path, max_hops=3, dedup_window_seconds=0)
    plugin = _load_plugin()
    card = plugin.store.format_intercom_message(
        sender_card_name="Peer", sender_session_id="local-peer-0001",
        hop=card_hop, max_hops=card_max, expect_reply=True, message="incoming",
    )
    _message(home, CALLER, card, 5.0)

    # Warm the in-memory hop the way the host hook would, then drop it like a restart.
    note = plugin.delivery.on_pre_llm_call(session_id=CALLER, user_message=card, ctx=ctx)
    assert note is not None
    assert any(key[1] == CALLER for key in plugin.delivery._TURN_HOP)
    restart()
    assert not plugin.delivery._TURN_HOP

    result = _send(ctx, target=TARGET, message="reply")
    if expected_error is None:
        assert result["ok"] is True, result
        assert (result["hop"], result["max_hops"]) == (card_hop + 1, card_max)
        assert len(ctx.injected) == 1
    else:
        assert result["ok"] is False, result
        assert result["error"] == expected_error
        assert (result["hop"], result["max_hops"]) == (card_hop + 1, card_max)
        assert not ctx.injected


def test_restart_cold_read_treats_later_human_turn_as_reset(tmp_path: Path, restart) -> None:
    home, ctx = _pair(tmp_path, max_hops=3, dedup_window_seconds=0)
    plugin = _load_plugin()
    card = plugin.store.format_intercom_message(
        sender_card_name="Peer", sender_session_id="local-peer-0001",
        hop=2, max_hops=3, expect_reply=True, message="incoming",
    )
    _message(home, CALLER, card, 5.0)
    _message(home, CALLER, "Let's switch to a new topic.", 6.0)

    restart()
    result = _send(ctx, target=TARGET, message="fresh")
    assert result["ok"] is True, result
    assert (result["hop"], result["max_hops"]) == (1, 3)


def test_restart_session_list_reads_store_cold(tmp_path: Path, restart) -> None:
    home, ctx = _pair(tmp_path)
    plugin = _load_plugin()
    plugin.register(ctx)
    list_fn = ctx.tools["session_list"]["handler"]

    initial = json.loads(list_fn({}, session_id=CALLER))
    assert initial["ok"] is True and initial["count"] == 2, initial
    assert {item["title"] for item in initial["sessions"]} == {"Caller", "Target"}

    con = sqlite3.connect(str(home / "state.db"))
    con.execute("UPDATE sessions SET title = ? WHERE id = ?", ("Target renamed", TARGET))
    con.commit()
    con.close()
    _insert_sessions(home, [(THIRD, "Third", 7.0)])

    restart()
    after = json.loads(list_fn({}, session_id=CALLER))
    assert after["ok"] is True and after["count"] == 3, after
    assert {item["title"] for item in after["sessions"]} == {"Caller", "Target renamed", "Third"}
    assert not ctx.injected


def test_dedup_window_boundary_is_strictly_inside_window(
    tmp_path: Path, monkeypatch
) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=120, burst_window_seconds=600, max_messages_per_window=10
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="hello")
    assert first["ok"] is True, first

    clock["now"] = 1119.999
    inside = _send(ctx, target=TARGET, message="hello")
    assert inside["ok"] is False and inside["error"] == "duplicate_message", inside
    assert len(ctx.injected) == 1

    clock["now"] = 1120.0
    at_edge = _send(ctx, target=TARGET, message="hello")
    assert at_edge["ok"] is True, at_edge
    assert len(ctx.injected) == 2


def test_rate_window_boundary_is_strictly_inside_window(
    tmp_path: Path, monkeypatch
) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=0, burst_window_seconds=600, max_messages_per_window=1
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="one")
    assert first["ok"] is True, first

    clock["now"] = 1599.999
    inside = _send(ctx, target=TARGET, message="two")
    assert inside["ok"] is False and inside["error"] == "rate_limited", inside
    assert len(ctx.injected) == 1

    clock["now"] = 1600.0
    at_edge = _send(ctx, target=TARGET, message="two")
    assert at_edge["ok"] is True, at_edge
    assert len(ctx.injected) == 2


def test_short_window_keeps_retained_history_through_600s_floor(
    tmp_path: Path, monkeypatch
) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=0, burst_window_seconds=1, max_messages_per_window=10
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="first")
    assert first["ok"] is True, first

    # A short-window send near the floor must not erase the retained entry.
    clock["now"] = 1599.999
    probe = _send(ctx, target=TARGET, message="probe")
    assert probe["ok"] is True, probe

    ctx._settings.update(burst_window_seconds=3600, dedup_window_seconds=3600)
    clock["now"] = 1599.9995
    duplicate = _send(ctx, target=TARGET, message="first")
    assert duplicate["ok"] is False and duplicate["error"] == "duplicate_message", duplicate
    assert len(ctx.injected) == 2


def test_short_window_history_is_forgotten_at_exact_600s_floor(
    tmp_path: Path, monkeypatch
) -> None:
    home, ctx = _pair(
        tmp_path, dedup_window_seconds=0, burst_window_seconds=1, max_messages_per_window=10
    )
    plugin = _load_plugin()
    clock = {"now": 1000.0}
    monkeypatch.setattr(plugin.delivery.time, "monotonic", lambda: clock["now"])

    first = _send(ctx, target=TARGET, message="first")
    assert first["ok"] is True, first

    clock["now"] = 1600.0
    probe = _send(ctx, target=TARGET, message="probe")
    assert probe["ok"] is True, probe

    ctx._settings.update(burst_window_seconds=3600, dedup_window_seconds=3600)
    clock["now"] = 1600.5
    after_floor = _send(ctx, target=TARGET, message="first")
    assert after_floor["ok"] is True, after_floor
    assert len(ctx.injected) == 3
