"""List correctness regressions (P1/P2/P4).

All stores are synthetic, disposable SQLite databases. No live session,
network or external process is touched.
"""
from __future__ import annotations

import importlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest


def _plugin():
    return importlib.import_module("hermes_intercom_plugin")


def _create_db(home: Path) -> None:
    home.mkdir()
    con = sqlite3.connect(str(home / "state.db"))
    con.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            user_id TEXT,
            model TEXT,
            parent_session_id TEXT,
            started_at REAL,
            ended_at REAL,
            end_reason TEXT,
            message_count INTEGER,
            cwd TEXT,
            title TEXT,
            archived INTEGER DEFAULT 0,
            hidden INTEGER DEFAULT 0,
            session_key TEXT,
            last_activity_at REAL
        )
        """
    )
    con.execute("CREATE TABLE gateway_routing (session_key TEXT PRIMARY KEY, entry_json TEXT)")
    con.commit()
    con.close()


def _insert(home: Path, rows: list[dict[str, Any]]) -> None:
    defaults: dict[str, Any] = {
        "source": "local",
        "user_id": None,
        "model": "test-model",
        "parent_session_id": None,
        "started_at": 1.0,
        "ended_at": None,
        "end_reason": None,
        "message_count": 1,
        "cwd": "/synthetic",
        "title": "",
        "archived": 0,
        "hidden": 0,
        "session_key": None,
        "last_activity_at": None,
    }
    con = sqlite3.connect(str(home / "state.db"))
    columns = ["id", *defaults]
    sql = (
        f"INSERT INTO sessions ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})"
    )
    for row in rows:
        merged = {**defaults, **row}
        con.execute(sql, [merged[col] for col in columns])
        if merged["session_key"]:
            con.execute(
                "INSERT OR REPLACE INTO gateway_routing (session_key, entry_json) VALUES (?, ?)",
                (merged["session_key"], json.dumps({"session_id": merged["id"]})),
            )
    con.commit()
    con.close()


class _Ctx:
    _intercom_test_context = True

    def __init__(self, home: Path) -> None:
        self.home_path = home

    def session_surface(self) -> str:
        return "desktop"

    def get_config(self, key: str, default: Any = None) -> Any:
        return default


def _list(home: Path, **args: Any) -> dict[str, Any]:
    plugin = _plugin()
    raw = plugin.delivery.tool_session_list(args, ctx=_Ctx(home), session_id="local-caller")
    return json.loads(raw)


def _row(sid: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": sid,
        "source": "local",
        "title": sid,
        "message_count": 1,
        "session_key": f"agent:main:local:dm:{sid}",
        "last_activity_at": 1.0,
    }
    base.update(extra)
    return base


def test_non_empty_control_is_listed(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(home, [_row("local-control-0001", last_activity_at=10.0)])
    found = _plugin().store.query_sessions(home, limit=20)
    assert [r["session_id"] for r in found] == ["local-control-0001"]
    assert _list(home, limit=20)["count"] == 1


def test_empty_rows_do_not_crowd_a_valid_older_result(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    rows = [
        _row(
            f"local-empty-{i:04d}",
            title="",
            message_count=0,
            last_activity_at=10_000.0 - i,
        )
        for i in range(600)
    ]
    rows.append(_row("local-valid-0001", title="Valid session", last_activity_at=1.0))
    _insert(home, rows)

    found = _plugin().store.query_sessions(home, limit=20)
    assert [r["session_id"] for r in found] == ["local-valid-0001"]

    listed = _list(home, limit=20)
    assert listed["ok"] is True
    assert [s["session_id"] for s in listed["sessions"]] == ["local-valid-0001"]
    assert listed["truncated"] is False


def test_zero_and_null_activity_fall_back_to_started_at_before_scan_limit(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    rows = [
        _row(
            f"local-busy-{i:04d}",
            started_at=0.0,
            last_activity_at=1.0,
        )
        for i in range(500)
    ]
    rows.extend(
        [
            _row("local-zero-fallback", started_at=5000.0, last_activity_at=0.0),
            _row("local-null-fallback", started_at=4000.0, last_activity_at=None),
        ]
    )
    _insert(home, rows)

    found = _plugin().store.query_sessions(home, limit=2)
    assert [r["session_id"] for r in found] == ["local-zero-fallback", "local-null-fallback"]
    assert [r["last_activity_at"] for r in found] == [5000.0, 4000.0]


def test_positive_activity_control_beats_started_at(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(
        home,
        [
            _row("local-newer-start", started_at=9000.0, last_activity_at=5.0),
            _row("local-newer-activity", started_at=1.0, last_activity_at=50.0),
        ],
    )
    found = _plugin().store.query_sessions(home, limit=20)
    assert [r["session_id"] for r in found] == ["local-newer-activity", "local-newer-start"]


def test_activity_ties_have_a_deterministic_order(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(
        home,
        [
            _row("local-tie-b", last_activity_at=100.0),
            _row("local-tie-a", last_activity_at=100.0),
        ],
    )
    found = _plugin().store.query_sessions(home, limit=20)
    assert [r["session_id"] for r in found] == ["local-tie-a", "local-tie-b"]


def test_query_and_source_filters_share_unicode_casefold(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(
        home,
        [
            _row("local-case-0001", title="Straße notes", source="local"),
            _row("local-case-0002", title="Other", source="Straße"),
        ],
    )
    store = _plugin().store
    assert [r["session_id"] for r in store.query_sessions(home, query="STRASSE", limit=20)] == [
        "local-case-0001",
        "local-case-0002",
    ]
    assert [r["session_id"] for r in store.query_sessions(home, source="STRASSE", limit=20)] == [
        "local-case-0002"
    ]
    # ASCII case-insensitive control.
    assert [r["session_id"] for r in store.query_sessions(home, query="OTHER", limit=20)] == [
        "local-case-0002"
    ]


def test_list_reports_truncated_for_limit_cut_and_complete_result(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(
        home,
        [
            _row("local-three-0001", last_activity_at=3.0),
            _row("local-three-0002", last_activity_at=2.0),
            _row("local-three-0003", last_activity_at=1.0),
        ],
    )
    cut = _list(home, limit=2)
    assert cut["ok"] is True
    assert len(cut["sessions"]) == 2
    assert cut["truncated"] is True

    complete = _list(home, limit=3)
    assert complete["ok"] is True
    assert len(complete["sessions"]) == 3
    assert complete["truncated"] is False


def test_list_reports_truncated_when_raw_scan_cap_is_reached(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    shared_key = "agent:main:local:dm:local-shared"
    rows = [
        _row(
            f"local-dup-{i:04d}",
            title=f"Dup {i}",
            session_key=shared_key,
            last_activity_at=2000.0 - i,
        )
        for i in range(500)
    ]
    rows.append(_row("local-old-target", last_activity_at=1.0))
    _insert(home, rows)

    listed = _list(home, limit=20)
    assert listed["ok"] is True
    assert listed["count"] < 20
    assert listed["truncated"] is True


def test_query_sessions_keeps_list_return_and_exposes_truncated_box(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(
        home,
        [
            _row("local-box-0001", last_activity_at=3.0),
            _row("local-box-0002", last_activity_at=2.0),
        ],
    )
    box: list[bool] = []
    result = _plugin().store.query_sessions(home, limit=1, _truncated=box)
    assert isinstance(result, list)
    assert [r["session_id"] for r in result] == ["local-box-0001"]
    assert box == [True]

    box2: list[bool] = []
    result2 = _plugin().store.query_sessions(home, limit=2, _truncated=box2)
    assert isinstance(result2, list)
    assert len(result2) == 2
    assert box2 == [False]
