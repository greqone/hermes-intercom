"""Target-resolution continuation tests for route keys and compression lineage.

Synthetic SQLite only; no live gateway or host session.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "_ic_routes_helpers", Path(__file__).with_name("test_intercom.py")
)
_HELPERS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_HELPERS)
_create_state_db = _HELPERS._create_state_db
_load_plugin = _HELPERS._load_plugin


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
    archived: int = 0,
    source: str = "local",
) -> tuple:
    return (
        sid, source, "m", parent, 1.0, ended, reason, 1, title, archived, key, activity,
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


def _set_model_config(home: Path, sid: str, payload: dict) -> None:
    con = sqlite3.connect(str(home / "state.db"))
    con.execute("ALTER TABLE sessions ADD COLUMN model_config TEXT")
    con.execute(
        "UPDATE sessions SET model_config = ? WHERE id = ?",
        (json.dumps(payload), sid),
    )
    con.commit()
    con.close()


KEY = "agent:main:local:dm:local-parent"


@pytest.mark.parametrize("route_owner", [None, "local-parent"])
def test_key_target_follows_unique_unkeyed_compression_continuation(tmp_path: Path, route_owner) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-child", parent="local-parent", activity=5.0, title="Live child"),
        ],
        routes={KEY: route_owner} if route_owner else None,
    )
    store = _load_plugin().store

    control, control_ambiguity = store.resolve_target(home, "local-parent")
    assert control is not None and control["session_id"] == "local-child", control
    assert control_ambiguity == []

    resolved, ambiguity = store.resolve_target(home, KEY)
    assert ambiguity == []
    assert resolved is not None and resolved["session_id"] == "local-child", resolved


@pytest.mark.parametrize("marker", ["_branched_from", "_reset_from", "_delegate_from"])
def test_key_target_does_not_cross_branch_or_reset_marker(tmp_path: Path, marker) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-child", parent="local-parent", activity=5.0, title="Different line"),
        ],
    )
    _set_model_config(home, "local-child", {marker: "local-parent"})
    store = _load_plugin().store

    control_home = tmp_path / "control_home"
    control_home.mkdir()
    _create_state_db(control_home / "state.db")
    _insert(
        control_home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-child", parent="local-parent", activity=5.0, title="Live child"),
        ],
    )
    control, control_ambiguity = store.resolve_target(control_home, "local-parent")
    assert control_ambiguity == []
    assert control is not None and control["session_id"] == "local-child", control

    resolved, ambiguity = store.resolve_target(home, KEY)
    assert resolved is None and ambiguity == [], (resolved, ambiguity)


def test_key_target_does_not_cross_legacy_branched_reason(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-middle", parent="local-parent", ended=3.0, reason="branched", activity=3.0),
            _row("local-leaf", parent="local-middle", activity=5.0, title="Branch leaf"),
        ],
    )
    store = _load_plugin().store
    resolved, ambiguity = store.resolve_target(home, KEY)
    assert resolved is None and ambiguity == [], (resolved, ambiguity)


def test_key_target_reports_ambiguous_compression_continuations(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-left", parent="local-parent", activity=6.0, title="Left"),
            _row("local-right", parent="local-parent", activity=7.0, title="Right"),
        ],
    )
    store = _load_plugin().store

    control, control_ambiguity = store.resolve_target(home, "local-parent")
    assert control is None
    assert {item["session_id"] for item in control_ambiguity} == {"local-left", "local-right"}

    resolved, ambiguity = store.resolve_target(home, KEY)
    assert resolved is None
    assert {item["session_id"] for item in ambiguity} == {"local-left", "local-right"}


def test_shared_route_key_does_not_pick_between_ambiguous_live_siblings(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-left", parent="local-parent", key=KEY, activity=6.0, title="Left"),
            _row("local-right", parent="local-parent", key=KEY, activity=7.0, title="Right"),
        ],
        routes={KEY: "local-left"},
    )
    store = _load_plugin().store
    resolved, ambiguity = store.resolve_target(home, KEY)
    assert resolved is None, resolved
    assert {item["session_id"] for item in ambiguity} == {"local-left", "local-right"}


def test_shared_route_key_reset_control_still_resolves_live_successor(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-old", ended=2.0, reason="session_reset", key=KEY, activity=2.0),
            _row("local-new", key=KEY, activity=5.0, title="New"),
        ],
        routes={KEY: "local-new"},
    )
    store = _load_plugin().store
    resolved, ambiguity = store.resolve_target(home, KEY)
    assert ambiguity == []
    assert resolved is not None and resolved["session_id"] == "local-new", resolved


def test_key_target_follows_compression_ancestor_with_padded_end_reason(tmp_path: Path) -> None:
    """A stored end_reason with surrounding whitespace is still a compression end."""
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason=" Compression ", key=KEY, activity=2.0),
            _row("local-child", parent="local-parent", activity=5.0, title="Live child"),
        ],
    )
    store = _load_plugin().store

    control, control_ambiguity = store.resolve_target(home, "local-parent")
    assert control_ambiguity == []
    assert control is not None and control["session_id"] == "local-child", control

    resolved, ambiguity = store.resolve_target(home, KEY)
    assert ambiguity == []
    assert resolved is not None and resolved["session_id"] == "local-child", resolved


def test_shared_route_key_read_fault_propagates_store_read_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read fault while counting key owners must not look like a single live owner.

    Real SQLite raises ``interrupted`` on the owner query only; the exact-id read that
    precedes it stays healthy, so the fault lands inside the shared-key ambiguity check.
    """
    home = _home(tmp_path)
    _insert(
        home,
        [
            _row("local-parent", ended=2.0, reason="compression", key=KEY, activity=2.0),
            _row("local-left", parent="local-parent", key=KEY, activity=6.0, title="Left"),
            _row("local-right", parent="local-parent", key=KEY, activity=7.0, title="Right"),
        ],
        routes={KEY: "local-left"},
    )
    store = _load_plugin().store
    real_connect = store._connect_ro
    faults: list[str] = []

    class FaultConnection:
        def __init__(self, con: sqlite3.Connection) -> None:
            self.con = con

        def execute(self, sql: str, *args, **kwargs):
            if (
                sql.startswith("SELECT id, ")
                and " FROM sessions WHERE lower(COALESCE(session_key, '')) = ?" in sql
                and "lower(id) = ?" not in sql
            ):
                self.con.set_progress_handler(lambda: 1, 1)
                try:
                    return self.con.execute(sql, *args, **kwargs)
                except sqlite3.OperationalError as exc:
                    faults.append(str(exc))
                    raise
                finally:
                    self.con.set_progress_handler(None, 0)
            return self.con.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self.con.close()

    monkeypatch.setattr(store, "_connect_ro", lambda path: FaultConnection(real_connect(path)))
    with pytest.raises(store.StoreReadError):
        store.resolve_target(home, KEY)
    assert faults == ["interrupted"], faults
