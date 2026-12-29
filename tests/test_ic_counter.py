"""Counter admission and rollback identity for intercom sends (offline, synthetic).

``request_id`` is the public replay key. Each admission attempt needs its own counter
identity: once an operation expires or is evicted for capacity, reusing its request id
is new work that must face the full dedup and burst windows, and a refused attempt may
release only its own reservation, never an earlier attempt's history.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from hermes_intercom_plugin import delivery

_spec = importlib.util.spec_from_file_location(
    "_ic_counter_helpers", Path(__file__).with_name("test_round5.py")
)
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
_pair, send, RecordingContext = _helpers._pair, _helpers._send, _helpers.RecordingContext

TARGET = "local-target-0001"
TARGET_KEY = f"agent:main:local:dm:{TARGET}"
TTL = 120.0


def _entries(home: Path) -> list[tuple]:
    return list(delivery._RECENT_SENDS.get((str(Path(home).resolve()), TARGET_KEY), []))


def _clock(monkeypatch: pytest.MonkeyPatch) -> dict:
    clock = {"now": 1000.0}
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock["now"])
    return clock


def test_expired_request_reuse_is_duplicate_inside_longer_dedup_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(
        dedup_window_seconds=600, burst_window_seconds=600, max_messages_per_window=10
    )
    clock = _clock(monkeypatch)

    first = send(ctx, target=TARGET, message="hello", request_id="reuse-dup")
    assert first["ok"] is True and first.get("replayed") is not True, first
    assert len(ctx.injected) == 1

    # The 120s replay window is over; the 600s dedup window is not.
    clock["now"] = 1000.0 + TTL
    reused = send(ctx, target=TARGET, message="hello", request_id="reuse-dup")
    assert reused["ok"] is False and reused["error"] == "duplicate_message", reused
    assert len(ctx.injected) == 1
    assert len(_entries(home)) == 1

    # Control: at the dedup window edge the same request id is new work again.
    clock["now"] = 1000.0 + 600.0
    fresh = send(ctx, target=TARGET, message="hello", request_id="reuse-dup")
    assert fresh["ok"] is True and fresh.get("replayed") is not True, fresh
    assert len(ctx.injected) == 2


def test_expired_request_reuse_spends_burst_slot_and_is_rate_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(
        dedup_window_seconds=0, burst_window_seconds=600, max_messages_per_window=1
    )
    clock = _clock(monkeypatch)

    first = send(ctx, target=TARGET, message="first body", request_id="reuse-burst")
    assert first["ok"] is True, first

    clock["now"] = 1000.0 + TTL
    reused = send(ctx, target=TARGET, message="second body", request_id="reuse-burst")
    assert reused["ok"] is False and reused["error"] == "rate_limited", reused
    assert len(ctx.injected) == 1
    assert len(_entries(home)) == 1

    # The expired request freed no slot: a different id is limited too.
    other = send(ctx, target=TARGET, message="third body", request_id="other-id")
    assert other["ok"] is False and other["error"] == "rate_limited", other

    # Once the burst window passes, the reused id is admitted and spends a fresh slot.
    clock["now"] = 1000.0 + 600.0
    admitted = send(ctx, target=TARGET, message="second body", request_id="reuse-burst")
    assert admitted["ok"] is True and admitted.get("replayed") is not True, admitted
    assert len(ctx.injected) == 2
    after = send(ctx, target=TARGET, message="fourth body", request_id="fourth-id")
    assert after["ok"] is False and after["error"] == "rate_limited", after


def test_capacity_evicted_request_reuse_counts_as_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ctx = _pair(tmp_path)
    monkeypatch.setattr(delivery, "_OPERATION_MAX", 1)
    ctx._settings.update(
        dedup_window_seconds=0, burst_window_seconds=600, max_messages_per_window=2
    )
    clock = _clock(monkeypatch)

    first = send(ctx, target=TARGET, message="alpha", request_id="evict-1")
    assert first["ok"] is True, first
    clock["now"] = 1001.0
    second = send(ctx, target=TARGET, message="beta", request_id="evict-2")
    assert second["ok"] is True, second
    assert (str(Path(home).resolve()), "evict-1") not in delivery._OPERATIONS

    # "evict-1" was evicted for capacity, so this is a new attempt against a full window.
    clock["now"] = 1002.0
    reused = send(ctx, target=TARGET, message="gamma", request_id="evict-1")
    assert reused["ok"] is False and reused["error"] == "rate_limited", reused
    assert len(ctx.injected) == 2
    assert len(_entries(home)) == 2

    # Control: with one more slot the reused id is admitted as fresh work and counts.
    ctx._settings.update(max_messages_per_window=3)
    clock["now"] = 1003.0
    admitted = send(ctx, target=TARGET, message="gamma", request_id="evict-1")
    assert admitted["ok"] is True and admitted.get("replayed") is not True, admitted
    assert len(ctx.injected) == 3
    assert len(_entries(home)) == 3
    full = send(ctx, target=TARGET, message="delta", request_id="evict-3")
    assert full["ok"] is False and full["error"] == "rate_limited", full


def test_refusal_keeps_earlier_attempts_dedup_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(
        dedup_window_seconds=600, burst_window_seconds=600, max_messages_per_window=10
    )
    clock = _clock(monkeypatch)

    first = send(ctx, target=TARGET, message="kept body", request_id="reuse-refuse")
    assert first["ok"] is True, first

    # The expired request id is reused for different, refused work.
    clock["now"] = 1000.0 + TTL
    ctx._allow_inject = False
    refused = send(ctx, target=TARGET, message="blocked body", request_id="reuse-refuse")
    assert refused["ok"] is False and refused["error"] == "injection_refused", refused
    assert len(ctx.injected) == 1
    assert len(_entries(home)) == 1

    # The refusal released only its own slot: the earlier attempt still dedups its body.
    ctx._allow_inject = True
    clock["now"] = 1000.0 + TTL + 1.0
    duplicate = send(ctx, target=TARGET, message="kept body", request_id="reuse-refuse")
    assert duplicate["ok"] is False and duplicate["error"] == "duplicate_message", duplicate
    assert len(ctx.injected) == 1

    # Control: the refused body itself left no history and can be sent fresh.
    retry = send(ctx, target=TARGET, message="blocked body", request_id="reuse-refuse")
    assert retry["ok"] is True and retry.get("replayed") is not True, retry
    assert len(ctx.injected) == 2
    assert len(_entries(home)) == 2


def test_refusal_keeps_earlier_attempts_burst_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(
        dedup_window_seconds=0, burst_window_seconds=600, max_messages_per_window=2
    )
    clock = _clock(monkeypatch)

    first = send(ctx, target=TARGET, message="one", request_id="reuse-burst-refuse")
    assert first["ok"] is True, first

    clock["now"] = 1000.0 + TTL
    ctx._allow_inject = False
    refused = send(ctx, target=TARGET, message="two", request_id="reuse-burst-refuse")
    assert refused["ok"] is False and refused["error"] == "injection_refused", refused

    ctx._allow_inject = True
    clock["now"] = 1000.0 + TTL + 1.0
    second = send(ctx, target=TARGET, message="three", request_id="second-id")
    assert second["ok"] is True, second
    third = send(ctx, target=TARGET, message="four", request_id="third-id")
    assert third["ok"] is False and third["error"] == "rate_limited", third
    assert len(ctx.injected) == 2
    assert len(_entries(home)) == 2


def test_active_request_still_replays_and_conflicts_with_one_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(
        dedup_window_seconds=600, burst_window_seconds=600, max_messages_per_window=1
    )
    clock = _clock(monkeypatch)

    first = send(ctx, target=TARGET, message="active body", request_id="active-id")
    assert first["ok"] is True and first.get("replayed") is not True, first

    clock["now"] = 1000.0 + TTL - 0.001
    replay = send(ctx, target=TARGET, message="active body", request_id="active-id")
    assert replay["ok"] is True and replay.get("replayed") is True, replay
    assert len(ctx.injected) == 1

    conflict = send(ctx, target=TARGET, message="different body", request_id="active-id")
    assert conflict["ok"] is False and conflict["error"] == "request_conflict", conflict
    assert len(_entries(home)) == 1
    assert len(ctx.injected) == 1
