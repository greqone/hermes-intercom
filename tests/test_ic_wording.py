"""Truncated-list wording contract: public docs must match observed list behavior.

Behavioral controls run against a synthetic disposable SQLite profile. The wording
checks require README, the bundled skill and the tool schema to describe `truncated`
as an additional match beyond the requested limit or a scan-cap cut, never as exact
equality with the limit. No live session, network or external process is touched.
"""
from __future__ import annotations

import importlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from hermes_intercom_plugin.schemas import SESSION_LIST_SCHEMA

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
SKILL = (ROOT / "skills" / "hermes-intercom" / "SKILL.md").read_text(encoding="utf-8")
SCHEMAS_SOURCE = (ROOT / "schemas.py").read_text(encoding="utf-8")

# Exact-equality claims: "hit/reached the limit" is not what sets truncated.
TRUNCATED_ON_LIMIT_EQUALITY = re.compile(
    r"\bhit(?:s|ting)?\b[^.\n]{0,40}\blimit\b|\breach(?:es|ed|ing)?\b[^.\n]{0,40}\blimit\b",
    re.IGNORECASE,
)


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


def _row(sid: str, activity: float) -> dict[str, Any]:
    return {
        "id": sid,
        "source": "local",
        "title": sid,
        "message_count": 1,
        "session_key": f"agent:main:local:dm:{sid}",
        "last_activity_at": activity,
    }


# --- behavioral controls: what actually sets truncated -----------------------


def test_control_exact_limit_matches_are_not_truncated(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    _insert(home, [_row(f"local-exact-{i:04d}", 10.0 - i) for i in range(3)])

    exact = _list(home, limit=3)
    assert exact["ok"] is True
    assert exact["count"] == 3
    assert exact["truncated"] is False

    cut = _list(home, limit=2)
    assert cut["ok"] is True
    assert cut["count"] == 2
    assert cut["truncated"] is True


def test_control_scan_cap_cut_is_truncated(tmp_path: Path) -> None:
    home = tmp_path / "hermes_home"
    _create_db(home)
    shared_key = "agent:main:local:dm:local-shared"
    rows = [
        {
            "id": f"local-dup-{i:04d}",
            "source": "local",
            "title": f"Dup {i}",
            "message_count": 1,
            "session_key": shared_key,
            "last_activity_at": 2000.0 - i,
        }
        for i in range(500)
    ]
    rows.append(_row("local-old-target", 1.0))
    _insert(home, rows)

    listed = _list(home, limit=20)
    assert listed["ok"] is True
    assert listed["count"] < 20
    assert listed["truncated"] is True


# --- wording: docs describe the observed trigger, not exact equality ---------


def _truncated_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if "truncated" in line.lower()]


def test_control_documents_actually_discuss_truncation() -> None:
    assert _truncated_lines(README)
    assert _truncated_lines(SKILL)
    assert "truncated" in SESSION_LIST_SCHEMA["description"].lower()
    assert "truncated" in SCHEMAS_SOURCE.lower()


def test_readme_wording_matches_beyond_limit_or_scan_cap() -> None:
    lines = _truncated_lines(README)
    assert lines
    line = next((l for l in lines if "beyond" in l.lower()), lines[0])
    assert "beyond" in line.lower() and "limit" in line.lower(), line
    assert "scan cap" in line.lower(), line
    assert not TRUNCATED_ON_LIMIT_EQUALITY.search(line), line


def test_skill_wording_matches_beyond_limit_or_scan_cap() -> None:
    lines = _truncated_lines(SKILL)
    assert lines
    line = next((l for l in lines if "beyond" in l.lower()), lines[0])
    assert "beyond" in line.lower() and "limit" in line.lower(), line
    assert "scan cap" in line.lower(), line
    assert not TRUNCATED_ON_LIMIT_EQUALITY.search(line), line


def test_schema_wording_matches_beyond_limit_or_scan_cap() -> None:
    desc = SESSION_LIST_SCHEMA["description"]
    assert "beyond" in desc.lower() and "limit" in desc.lower(), desc
    assert "scan cap" in desc.lower(), desc
    assert not TRUNCATED_ON_LIMIT_EQUALITY.search(desc), desc
