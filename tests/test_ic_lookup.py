"""Routing-index read faults in compressed-key and live-owner resolution.

Disposable SQLite stores only; no live gateway, host session or network.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import sqlite3
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "_ic_lookup_helpers", Path(__file__).with_name("test_regression_phase2.py")
)
_HELPERS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_HELPERS)
_create_state_db = _HELPERS._create_state_db
_load_plugin = _HELPERS._load_plugin
_routed_pair = _HELPERS._routed_pair
_send = _HELPERS._send

KEY = "agent:main:local:dm:local-parent"


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes_home"
    home.mkdir()
    _create_state_db(home / "state.db")
    return home


def _row(
    sid: str,
    *,
    parent: str | None = None,
    ended: float | None = None,
    reason: str | None = None,
    key: str | None = None,
    activity: float = 1.0,
    title: str = "Session",
) -> tuple:
    return (
        sid, "local", "m", parent, 1.0, ended, reason, 1, title, 0, key, activity,
    )


def _insert(home: Path, rows: list[tuple], *, routes: dict[str, str] | None = None) -> None:
    con = sqlite3.connect(str(home / "state.db"))
    for row in rows:
        con.execute(
            "INSERT INTO sessions (id, source, model, parent_session_id, started_at, "
            "ended_at, end_reason, message_count, title, archived, session_key, last_activity_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    for key, sid in (routes or {}).items():
        con.execute(
            "INSERT INTO gateway_routing (session_key, entry_json) VALUES (?, ?)",
            (key, json.dumps({"session_id": sid})),
        )
    con.commit()
    con.close()


class _RoutingSelectFault:
    """Wrap a real SQLite connection; only ``SELECT ... FROM gateway_routing`` faults."""

    def __init__(self, con: sqlite3.Connection, faults: list[str]) -> None:
        self.con = con
        self.faults = faults

    def execute(self, sql: str, *args, **kwargs):
        if sql.startswith("SELECT ") and " FROM gateway_routing" in sql:
            self.con.set_progress_handler(lambda: 1, 1)
            try:
                return self.con.execute(sql, *args, **kwargs)
            except sqlite3.OperationalError as exc:
                self.faults.append(str(exc))
                raise
            finally:
                self.con.set_progress_handler(None, 0)
        return self.con.execute(sql, *args, **kwargs)

    def close(self) -> None:
        self.con.close()


def _install_routing_select_fault(monkeypatch, store, *, only_direct_send: bool = False):
    real_connect = store._connect_ro
    faults: list[str] = []

    def connect(path):
        con = real_connect(path)
        if only_direct_send and inspect.currentframe().f_back.f_code.co_name != "tool_session_send":
            return con
        return _RoutingSelectFault(con, faults)

    monkeypatch.setattr(store, "_connect_ro", connect)
    return faults


def test_routing_map_select_fault_is_store_read_error(tmp_path, monkeypatch) -> None:
    home = _home(tmp_path)
    _insert(home, [_row("local-parent", key=KEY)], routes={KEY: "local-parent"})
    store = _load_plugin().store

    with store._connect_ro(home / "state.db") as healthy:
        sid_to_key, entries = store._load_routing_map(healthy, home)
    assert sid_to_key == {"local-parent": KEY}
    assert set(entries) == {KEY}

    faults = _install_routing_select_fault(monkeypatch, store)
    con = store._connect_ro(home / "state.db")
    try:
        with pytest.raises(store.StoreReadError):
            store._load_routing_map(con, home)
    finally:
        con.close()
    assert faults == ["interrupted"], faults


def test_compressed_key_check_propagates_routing_select_fault(tmp_path, monkeypatch) -> None:
    home = _home(tmp_path)
    # The routing index, not the sessions column, is the only exact-key owner link.
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", activity=2.0),
            _row("local-child", parent="local-parent", activity=5.0, title="Live child"),
        ],
        routes={KEY: "local-parent"},
    )
    store = _load_plugin().store

    assert store._compressed_key_ancestor_ids(home, KEY) == ["local-parent"]

    faults = _install_routing_select_fault(monkeypatch, store)
    with pytest.raises(store.StoreReadError):
        store._compressed_key_ancestor_ids(home, KEY)
    assert faults == ["interrupted"], faults


def test_live_owner_check_propagates_routing_select_fault(tmp_path, monkeypatch) -> None:
    home = _home(tmp_path)
    # Only the routing index links this live row to the queried key.
    _insert(
        home,
        [_row("local-left", activity=6.0, title="Left")],
        routes={KEY: "local-left"},
    )
    store = _load_plugin().store
    kwargs = dict(ns="main", caller_session_id="", caller_session_key="")

    live = store._exact_key_live_rows(home, KEY, **kwargs)
    assert [item["session_id"] for item in live] == ["local-left"]

    faults = _install_routing_select_fault(monkeypatch, store)
    with pytest.raises(store.StoreReadError):
        store._exact_key_live_rows(home, KEY, **kwargs)
    assert faults == ["interrupted"], faults


def test_absent_gateway_routing_table_stays_a_legitimate_empty_index(tmp_path) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-child", parent="local-parent", key=KEY, activity=5.0, title="Live child"),
        ],
    )
    con = sqlite3.connect(str(home / "state.db"))
    con.execute("DROP TABLE gateway_routing")
    con.commit()
    con.close()

    store = _load_plugin().store
    with store._connect_ro(home / "state.db") as healthy:
        assert store._load_routing_map(healthy, home) == ({}, {})
    assert store._compressed_key_ancestor_ids(home, KEY) == ["local-parent"]
    live = store._exact_key_live_rows(
        home, KEY, ns="main", caller_session_id="", caller_session_key="",
    )
    assert [item["session_id"] for item in live] == ["local-child"]


def test_public_tools_report_store_unreadable_on_routing_select_fault(
    tmp_path, monkeypatch
) -> None:
    home, ctx = _routed_pair(tmp_path)
    plugin = _load_plugin()
    store = plugin.store

    faults = _install_routing_select_fault(monkeypatch, store)
    listed = json.loads(
        plugin.delivery.tool_session_list({}, ctx=ctx, session_id="local-caller-0001")
    )
    assert listed["ok"] is False and listed["error"] == "store_unreadable", listed

    sent = _send(ctx, target="local-target-0001", message="hello", request_id="lookup-fault")
    assert sent["ok"] is False and sent["error"] == "store_unreadable", sent
    assert faults and ctx.injected == []


def test_post_claim_routing_select_fault_is_store_unavailable_and_releases(
    tmp_path, monkeypatch
) -> None:
    home, ctx = _routed_pair(tmp_path)
    plugin = _load_plugin()
    store = plugin.store

    faults = _install_routing_select_fault(monkeypatch, store, only_direct_send=True)
    result = _send(ctx, target="local-target-0001", message="hello", request_id="post-claim-fault")
    assert result["ok"] is False and result["error"] == "store_unavailable", result
    assert faults == ["interrupted"], faults
    assert ctx.injected == []
    assert "post-claim-fault" not in plugin.delivery._OPERATIONS

    monkeypatch.undo()
    retried = _send(ctx, target="local-target-0001", message="hello", request_id="post-claim-fault")
    assert retried["ok"] is True, retried
    assert len(ctx.injected) == 1
