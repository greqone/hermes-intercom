"""P4 sender label regressions: display selection (delivery) and label sanitization (store).

Synthetic only: a temporary state.db and the recording context double from test_intercom.py.
No network, CLI, real session or host state is touched.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "_ic_labels_helpers", Path(__file__).resolve().parent / "test_intercom.py"
)
_HELPERS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_HELPERS)
RecordingContext = _HELPERS.RecordingContext
_create_state_db = _HELPERS._create_state_db
_load_plugin = _HELPERS._load_plugin

CALLER = "local-caller-0001"
TARGET = "local-target-0001"
SHORT = "local-caller-0"
SUFFIX = f" ({SHORT})"
PREFIX = "[Message from agent '"


def _home(tmp_path: Path, *, caller_title: str = "Caller", target_title: str = "Target") -> Path:
    home = tmp_path / "hermes_home"
    home.mkdir()
    _create_state_db(home / "state.db")
    con = sqlite3.connect(str(home / "state.db"))
    for sid, title in ((CALLER, caller_title), (TARGET, target_title)):
        key = f"agent:main:local:dm:{sid}"
        con.execute(
            "INSERT INTO sessions (id, source, model, parent_session_id, started_at, ended_at, "
            "end_reason, message_count, title, archived, session_key, last_activity_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, "local", "m", None, 1.0, None, None, 1, title, 0, key, 9.0),
        )
        con.execute(
            "INSERT OR REPLACE INTO gateway_routing (session_key, entry_json) VALUES (?, ?)",
            (key, json.dumps({"session_id": sid})),
        )
    con.commit()
    con.close()
    return home


def _send(ctx: RecordingContext, *, message: str, label: str | None = None) -> dict:
    plugin = _load_plugin()
    args: dict = {"target": TARGET, "message": message}
    if label is not None:
        args["sender_label"] = label
    return json.loads(plugin.delivery.tool_session_send(args, ctx=ctx, session_id=CALLER))


def _label_of(ctx: RecordingContext) -> str:
    assert len(ctx.injected) == 1
    content = ctx.injected[0]["content"]
    assert content.startswith(PREFIX), content
    return content[len(PREFIX):].split("']", 1)[0]


# --- delivery.py sender display selection -----------------------------------


def test_whitespace_title_falls_back_to_short_id_and_keeps_body(tmp_path: Path) -> None:
    home = _home(tmp_path, caller_title="  \t  ")
    ctx = RecordingContext(home)
    body = "  hello \u00e9\nsecond line  "
    result = _send(ctx, message=body)
    assert result["ok"] is True, result
    assert _label_of(ctx) == SHORT
    assert ctx.injected[0]["content"].endswith("\n\n" + body)


def test_valid_title_keeps_name_and_id_and_body(tmp_path: Path) -> None:
    home = _home(tmp_path, caller_title="Caller")
    ctx = RecordingContext(home)
    body = "  hello \u00e9\nsecond line  "
    result = _send(ctx, message=body)
    assert result["ok"] is True, result
    assert _label_of(ctx) == "Caller" + SUFFIX
    assert ctx.injected[0]["content"].endswith("\n\n" + body)


def test_whitespace_only_override_falls_back_to_title(tmp_path: Path) -> None:
    home = _home(tmp_path, caller_title="Caller")
    ctx = RecordingContext(home)
    result = _send(ctx, message="control one", label="   \t ")
    assert result["ok"] is True, result
    assert _label_of(ctx) == "Caller" + SUFFIX


def test_valid_override_with_blank_title_keeps_name_and_id(tmp_path: Path) -> None:
    home = _home(tmp_path, caller_title="   ")
    ctx = RecordingContext(home)
    result = _send(ctx, message="control two", label="Boss")
    assert result["ok"] is True, result
    assert _label_of(ctx) == "Boss" + SUFFIX


@pytest.mark.parametrize("override", ["''''", "[]", "\u200b\u200b", "\u061c", "\u206f"])
def test_override_that_sanitizes_empty_falls_back_to_title(tmp_path: Path, override: str) -> None:
    home = _home(tmp_path, caller_title="Caller")
    ctx = RecordingContext(home)
    result = _send(ctx, message="hello", label=override)
    assert result["ok"] is True, result
    assert _label_of(ctx) == "Caller" + SUFFIX


def test_override_is_sanitized_before_truncation_budget(tmp_path: Path) -> None:
    home = _home(tmp_path, caller_title="Caller")
    ctx = RecordingContext(home)
    # Ten quotes collapse to one space; the visible name still fills the whole label budget.
    override = "Boss" + "'" * 10 + "X" * 40
    result = _send(ctx, message="hello", label=override)
    assert result["ok"] is True, result
    room = 60 - len(SUFFIX)
    expected = ("Boss " + "X" * 40)[:room] + SUFFIX
    assert _label_of(ctx) == expected
    assert len(expected) == 60


# --- store.py sender label ---------------------------------------------------


@pytest.mark.parametrize("ch", ["\u061c", "\u206a", "\u206f", "\u00ad", "\u034f", "\u180e"])
def test_sender_label_strips_bidi_and_format_controls(ch: str) -> None:
    store = _load_plugin().store
    assert store.sanitize_card_sender(f"A{ch}B") == "A B"
    card = store.format_intercom_message(
        sender_card_name=f"A{ch}B",
        sender_session_id="local-x",
        hop=1,
        max_hops=3,
        expect_reply=False,
        message="hi",
    )
    assert ch not in card
    assert _label_of_card(card) == "A B"


def _label_of_card(card: str) -> str:
    assert card.startswith(PREFIX), card
    return card[len(PREFIX):].split("']", 1)[0]


def test_store_sender_label_blank_fallback_cap_and_body_control() -> None:
    store = _load_plugin().store
    assert store.sanitize_card_sender(" \t\n ") == "Hermes Session"
    assert store.sanitize_card_sender("A\u200bB") == "A B"
    capped = store.sanitize_card_sender("N" * 80)
    assert len(capped) == 60 and capped.endswith("\u2026")
    body = "  keep \u00e9 line\nnext  "
    card = store.format_intercom_message(
        sender_card_name="A'B",
        sender_session_id="local-x",
        hop=1,
        max_hops=3,
        expect_reply=False,
        message=body,
    )
    assert _label_of_card(card) == "A B"
    assert card.endswith("\n\n" + body)
