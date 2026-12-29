"""Concurrency characterization for the real send handler (P3, tests only).

Every case drives ``delivery.tool_session_send`` through a disposable home and a
recording host boundary (``inject_message``). Threads are synchronized with
``threading.Event``/``threading.Barrier`` so the interleaving under test is
deterministic; no live gateway, CLI, network or real session is involved.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from hermes_intercom_plugin import delivery

_spec = importlib.util.spec_from_file_location(
    "_ic_concurrent_helpers", Path(__file__).with_name("test_round5.py")
)
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
_pair_home, send, RecordingContext = _helpers._pair, _helpers._send, _helpers.RecordingContext

TARGET = "local-target-0001"
TARGET_KEY = f"agent:main:local:dm:{TARGET}"


class ConcurrentRecordingContext(RecordingContext):
    """Host double: records every injection attempt and can hold or refuse a body."""

    def __init__(self, home: Path, settings: dict | None = None) -> None:
        super().__init__(home, settings=settings)
        self._record = threading.Lock()
        self._gates: dict[str, tuple[threading.Event, threading.Event]] = {}
        self._refused: set[str] = set()
        self.calls: list[dict] = []

    def hold(self, body: str) -> tuple[threading.Event, threading.Event]:
        entered, release = threading.Event(), threading.Event()
        self._gates[body] = (entered, release)
        return entered, release

    def refuse(self, body: str) -> None:
        self._refused.add(body)

    def allow(self, body: str) -> None:
        self._refused.discard(body)

    def inject_message(self, content, role="user", *, session_key=None, origin=None):
        body = content.rsplit("\n\n", 1)[-1]
        gate = self._gates.get(body)
        if gate is not None:
            gate[0].set()
            assert gate[1].wait(5), f"gate for {body!r} was never released"
        refused = body in self._refused
        with self._record:
            self.calls.append({"body": body, "session_key": session_key, "refused": refused})
            if not refused:
                self.injected.append(
                    {"content": content, "role": role, "session_key": session_key, "origin": origin}
                )
        return not refused


def _pair(tmp_path: Path) -> tuple[Path, ConcurrentRecordingContext]:
    home, _ = _pair_home(tmp_path)
    return home, ConcurrentRecordingContext(home)


def _bucket_key(home: Path) -> tuple[str, str]:
    return (str(Path(home).resolve()), TARGET_KEY)


def _entries(home: Path) -> list[tuple]:
    return list(delivery._RECENT_SENDS.get(_bucket_key(home), []))


def _start(fn):
    box: dict = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # surfaced by _finish
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


def _finish(thread: threading.Thread, box: dict) -> dict:
    thread.join(10)
    assert not thread.is_alive(), "send worker did not finish"
    assert "error" not in box, box.get("error")
    return box["value"]


def _concurrent_calls(ctx: ConcurrentRecordingContext, count: int, build) -> list[dict]:
    """Run ``count`` sends released together from a barrier; return their results in order."""
    barrier = threading.Barrier(count)
    outcomes: list[dict | None] = [None] * count
    errors: list[BaseException] = []

    def attempt(index: int) -> None:
        try:
            barrier.wait(5)
            outcomes[index] = send(ctx, **build(index))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=attempt, args=(i,), daemon=True) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive(), "send worker did not finish"
    assert not errors, errors
    return outcomes  # type: ignore[return-value]


def _wait_any(events: list[threading.Event], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(event.is_set() for event in events):
            return True
        time.sleep(0.01)
    return False


# --- same request_id, concurrent attempts ----------------------------------


def test_same_request_id_inflight_duplicate_is_refused_and_consumes_nothing(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    entered, release = ctx.hold("same body")
    thread, box = _start(lambda: send(ctx, target=TARGET, message="same body", request_id="req-same"))
    assert entered.wait(5)
    try:
        duplicate = send(ctx, target=TARGET, message="same body", request_id="req-same")
        assert duplicate["ok"] is False and duplicate["error"] == "request_in_flight"
        assert duplicate["request_id"] == "req-same"
        assert ctx.injected == []
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is True and first["status"] == "scheduled"
    assert first["request_id"] == "req-same"
    assert [entry[3] for entry in _entries(home)] == ["req-same"]
    assert len(ctx.injected) == 1 and len(ctx.calls) == 1
    replay = send(ctx, target=TARGET, message="same body", request_id="req-same")
    assert replay["ok"] is True and replay.get("replayed") is True
    assert len(ctx.injected) == 1
    assert [entry[3] for entry in _entries(home)] == ["req-same"]


def test_same_request_id_inflight_conflicting_body_is_refused(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    entered, release = ctx.hold("first body")
    thread, box = _start(
        lambda: send(ctx, target=TARGET, message="first body", request_id="req-conflict")
    )
    assert entered.wait(5)
    try:
        conflict = send(ctx, target=TARGET, message="second body", request_id="req-conflict")
        assert conflict["ok"] is False and conflict["error"] == "request_conflict"
        assert conflict["request_id"] == "req-conflict"
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is True
    assert [call["body"] for call in ctx.calls] == ["first body"]
    after = send(ctx, target=TARGET, message="second body", request_id="req-conflict")
    assert after["ok"] is False and after["error"] == "request_conflict"
    assert len(ctx.injected) == 1
    assert [entry[3] for entry in _entries(home)] == ["req-conflict"]


def test_same_request_id_barrier_race_has_one_delivery(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    entered, release = ctx.hold("race body")
    barrier = threading.Barrier(2)
    outcomes: list[dict | None] = [None, None]
    done = [threading.Event(), threading.Event()]
    errors: list[BaseException] = []

    def attempt(index: int) -> None:
        try:
            barrier.wait(5)
            outcomes[index] = send(ctx, target=TARGET, message="race body", request_id="req-race")
        except BaseException as exc:
            errors.append(exc)
        finally:
            done[index].set()

    threads = [threading.Thread(target=attempt, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    assert entered.wait(5)
    try:
        # One attempt is held inside inject; the other must have returned while it is in flight.
        assert _wait_any(done), "the competing attempt never returned while the first was in flight"
    finally:
        release.set()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()
    assert not errors, errors
    assert len(ctx.injected) == 1 and len(ctx.calls) == 1
    winners = [o for o in outcomes if o["ok"] and not o.get("replayed")]
    losers = [o for o in outcomes if not o["ok"]]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1 and losers[0]["error"] == "request_in_flight", outcomes
    assert [entry[3] for entry in _entries(home)] == ["req-race"]
    assert len(delivery._OPERATIONS) == 1


def test_same_id_retry_after_concurrent_failure_is_not_stuck(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    ctx.refuse("flaky body")
    entered, release = ctx.hold("flaky body")
    thread, box = _start(
        lambda: send(ctx, target=TARGET, message="flaky body", request_id="req-flaky")
    )
    assert entered.wait(5)
    try:
        duplicate = send(ctx, target=TARGET, message="flaky body", request_id="req-flaky")
        assert duplicate["ok"] is False and duplicate["error"] == "request_in_flight"
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is False and first["error"] == "injection_refused"
    assert "req-flaky" not in delivery._OPERATIONS
    assert not delivery._RECENT_SENDS and not delivery._BUCKET_HORIZON
    ctx.allow("flaky body")
    retry = send(ctx, target=TARGET, message="flaky body", request_id="req-flaky")
    assert retry["ok"] is True and not retry.get("replayed")
    assert len(ctx.injected) == 1
    assert [entry[3] for entry in _entries(home)] == ["req-flaky"]


# --- different request_ids, concurrent sends --------------------------------


def test_different_request_ids_deliver_while_first_is_in_flight(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    entered, release = ctx.hold("body one")
    thread, box = _start(lambda: send(ctx, target=TARGET, message="body one", request_id="req-one"))
    assert entered.wait(5)
    try:
        second = send(ctx, target=TARGET, message="body two", request_id="req-two")
        assert second["ok"] is True and second["request_id"] == "req-two"
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is True and first["request_id"] == "req-one"
    assert sorted(call["body"] for call in ctx.calls) == ["body one", "body two"]
    assert len(ctx.injected) == 2
    assert sorted(entry[3] for entry in _entries(home)) == ["req-one", "req-two"]
    assert len(delivery._OPERATIONS) == 2


def test_different_request_ids_same_body_concurrently_deliver_once(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    entered, release = ctx.hold("identical body")
    thread, box = _start(
        lambda: send(ctx, target=TARGET, message="identical body", request_id="req-a")
    )
    assert entered.wait(5)
    try:
        twin = send(ctx, target=TARGET, message="identical body", request_id="req-b")
        assert twin["ok"] is False and twin["error"] == "duplicate_message"
        assert "req-b" not in delivery._OPERATIONS
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is True
    assert len(ctx.injected) == 1
    assert [entry[3] for entry in _entries(home)] == ["req-a"]
    again = send(ctx, target=TARGET, message="identical body", request_id="req-b")
    assert again["ok"] is False and again["error"] == "duplicate_message"
    assert len(ctx.injected) == 1
    assert len(delivery._OPERATIONS) == 1


def test_concurrent_distinct_ids_never_exceed_burst_limit(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(max_messages_per_window=3, dedup_window_seconds=0, burst_window_seconds=600)
    outcomes = _concurrent_calls(
        ctx,
        6,
        lambda i: {"target": TARGET, "message": f"burst body {i}", "request_id": f"req-burst-{i}"},
    )
    accepted = [o for o in outcomes if o["ok"]]
    limited = [o for o in outcomes if not o["ok"]]
    assert len(accepted) == 3 and all(o["status"] == "scheduled" for o in accepted)
    assert [o["error"] for o in limited] == ["rate_limited"] * 3
    assert len({o["request_id"] for o in accepted}) == 3
    assert len(ctx.injected) == 3
    assert sorted(entry[3] for entry in _entries(home)) == sorted(o["request_id"] for o in accepted)
    assert len(delivery._OPERATIONS) == 3


def test_concurrent_retries_do_not_spend_extra_slots(tmp_path: Path) -> None:
    home, ctx = _pair(tmp_path)
    ctx._settings.update(max_messages_per_window=1, dedup_window_seconds=120, burst_window_seconds=600)
    entered, release = ctx.hold("only body")
    thread, box = _start(
        lambda: send(ctx, target=TARGET, message="only body", request_id="req-once")
    )
    assert entered.wait(5)
    try:
        in_flight = _concurrent_calls(
            ctx, 4, lambda i: {"target": TARGET, "message": "only body", "request_id": "req-once"}
        )
        assert all(o["ok"] is False and o["error"] == "request_in_flight" for o in in_flight)
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is True
    replayed = _concurrent_calls(
        ctx, 4, lambda i: {"target": TARGET, "message": "only body", "request_id": "req-once"}
    )
    assert all(o["ok"] is True and o.get("replayed") is True for o in replayed)
    assert len(ctx.injected) == 1
    assert [entry[3] for entry in _entries(home)] == ["req-once"]
    other = send(ctx, target=TARGET, message="another body", request_id="req-other")
    assert other["ok"] is False and other["error"] == "rate_limited"
    assert len(ctx.injected) == 1 and len(delivery._OPERATIONS) == 1


# --- rollback with identical timestamps and count effects -------------------


@pytest.mark.parametrize("fault", ["injection_refused", "route_unverified"])
def test_rollback_at_same_timestamp_keeps_concurrent_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    home, ctx = _pair(tmp_path)
    # Two slots: the failing operation must be admitted beside the in-flight one.
    ctx._settings.update(max_messages_per_window=2, dedup_window_seconds=120, burst_window_seconds=600)
    # Every reservation in this test shares one timestamp.
    monkeypatch.setattr(delivery.time, "monotonic", lambda: 500.0)
    if fault == "injection_refused":
        ctx.refuse("blocked body")
    entered, release = ctx.hold("delivered body")
    thread, box = _start(
        lambda: send(ctx, target=TARGET, message="delivered body", request_id="req-ok")
    )
    assert entered.wait(5)
    try:
        if fault == "route_unverified":
            with sqlite3.connect(home / "state.db") as con:
                con.execute("DELETE FROM gateway_routing")
        failed = send(ctx, target=TARGET, message="blocked body", request_id="req-fail")
        assert failed["ok"] is False and failed["error"] == fault
        assert "req-fail" not in delivery._OPERATIONS
        entries = _entries(home)
        assert [entry[3] for entry in entries] == ["req-ok"]
        assert all(entry[0] == 500.0 for entry in entries)
        assert _bucket_key(home) in delivery._BUCKET_HORIZON
        if fault == "route_unverified":
            with sqlite3.connect(home / "state.db") as con:
                con.execute(
                    "INSERT INTO gateway_routing (session_key, entry_json) VALUES (?, ?)",
                    (TARGET_KEY, json.dumps({"session_id": TARGET})),
                )
    finally:
        release.set()
    first = _finish(thread, box)
    assert first["ok"] is True
    expected_calls = [("delivered body", False)]
    if fault == "injection_refused":
        expected_calls.insert(0, ("blocked body", True))
    assert [(call["body"], call["refused"]) for call in ctx.calls] == expected_calls
    assert len(ctx.injected) == 1
    # The delivered operation's reservation survives at the shared timestamp.
    entries = _entries(home)
    assert [entry[3] for entry in entries] == ["req-ok"] and entries[0][0] == 500.0
    assert send(ctx, target=TARGET, message="delivered body", request_id="req-dup")["error"] == "duplicate_message"
    # The rolled-back operation left no dedup entry and no claim: the same id and body
    # are judged fresh and take the second burst slot instead of meeting a stale refusal.
    ctx.allow("blocked body")
    retried = send(ctx, target=TARGET, message="blocked body", request_id="req-fail")
    assert retried["ok"] is True and not retried.get("replayed")
    entries = _entries(home)
    assert sorted(entry[3] for entry in entries) == ["req-fail", "req-ok"]
    assert all(entry[0] == 500.0 for entry in entries)
    # Both slots are now spent, so a third distinct operation is rate limited.
    third = send(ctx, target=TARGET, message="third body", request_id="req-third")
    assert third["ok"] is False and third["error"] == "rate_limited"
    assert len(ctx.injected) == 2
    assert len(delivery._OPERATIONS) == 2


def test_concurrent_refusals_roll_back_every_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, ctx = _pair(tmp_path)
    # Two slots so both concurrent operations are admitted and reach the host boundary.
    ctx._settings.update(max_messages_per_window=2, dedup_window_seconds=120, burst_window_seconds=600)
    monkeypatch.setattr(delivery.time, "monotonic", lambda: 700.0)
    ctx.refuse("refused one")
    ctx.refuse("refused two")
    outcomes = _concurrent_calls(
        ctx,
        2,
        lambda i: {
            "target": TARGET,
            "message": f"refused {'one' if i == 0 else 'two'}",
            "request_id": f"req-refused-{i}",
        },
    )
    assert all(o["ok"] is False and o["error"] == "injection_refused" for o in outcomes)
    assert ctx.injected == [] and len(ctx.calls) == 2
    assert not delivery._RECENT_SENDS and not delivery._BUCKET_HORIZON
    assert len(delivery._OPERATIONS) == 0
    # Both burst slots and dedup entries were released by the rollbacks.
    recovered = send(ctx, target=TARGET, message="recovered body", request_id="req-recovered")
    second = send(ctx, target=TARGET, message="second body", request_id="req-second")
    assert recovered["ok"] is True and second["ok"] is True
    entries = _entries(home)
    assert sorted(entry[3] for entry in entries) == ["req-recovered", "req-second"]
    assert all(entry[0] == 700.0 for entry in entries)
    assert send(ctx, target=TARGET, message="recovered body", request_id="req-dup")["error"] == "duplicate_message"
    assert send(ctx, target=TARGET, message="other body", request_id="req-other")["error"] == "rate_limited"
    assert len(ctx.injected) == 2
    assert len(delivery._OPERATIONS) == 2
