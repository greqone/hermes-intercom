"""Public send handler outcomes and operation-cache contract (offline).

Every case drives ``delivery.tool_session_send`` through a disposable home and a
scripted host boundary (``inject_message``). No live session, CLI, network or
real data is involved. The contract under test:

* strict outcome classification: literal ``True`` schedules, literal ``False``
  refuses, an exception or non-boolean is uncertain;
* an uncertain outcome is retained per request id and replays without another
  transport call, keeping duplicate and conflict guards;
* in-flight claims never expire or evict; uncertain outcomes are protected for
  120s after settlement; successful operations are bounded by the 4096/120s
  contract anchored at settlement;
* a refusal never invokes a CLI and leaves no retry state.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import threading
from pathlib import Path

import pytest

from hermes_intercom_plugin import delivery

_SPEC = importlib.util.spec_from_file_location(
    "_ic_outcome_helpers", Path(__file__).with_name("test_round5.py")
)
_HELPERS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_HELPERS)
_pair = _HELPERS._pair
_send = _HELPERS._send
RecordingContext = _HELPERS.RecordingContext

TARGET = "local-target-0001"
CALLER = "local-caller-0001"


class ScriptedContext(RecordingContext):
    """Host double with a scripted inject outcome and an optional first-call hold."""

    def __init__(self, home: Path, *, mode: str = "true", block_first: bool = False) -> None:
        super().__init__(home)
        self.mode = mode
        self.block_first = block_first
        self.calls: list[dict] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def inject_message(self, content, role="user", *, session_key=None, origin=None):
        self.calls.append({"content": content, "role": role, "session_key": session_key})
        if self.block_first and len(self.calls) == 1:
            self.entered.set()
            assert self.release.wait(5), "test gate was never released"
        if self.mode == "true":
            return super().inject_message(content, role, session_key=session_key, origin=origin)
        if self.mode == "false":
            return False
        if self.mode == "raise":
            raise RuntimeError("synthetic host transport failure")
        if self.mode == "none":
            return None
        if self.mode == "one":
            return 1
        if self.mode == "zero":
            return 0
        if self.mode == "string":
            return "true"
        raise AssertionError(f"unknown mode {self.mode!r}")


def _keys() -> set:
    with delivery._LOCK:
        return set(delivery._OPERATIONS)


def _run_blocked(ctx: ScriptedContext, **kwargs) -> dict:
    """Run one send in a worker thread, pause it inside the first inject call."""
    results: list[dict] = []
    worker = threading.Thread(
        target=lambda: results.append(_send(ctx, **kwargs)), daemon=True
    )
    worker.start()
    assert ctx.entered.wait(5), "worker never entered inject_message"
    return {"results": results, "worker": worker}


def _finish_blocked(run: dict) -> dict:
    run["worker"].join(10)
    assert not run["worker"].is_alive(), "blocked send worker did not finish"
    assert len(run["results"]) == 1, run["results"]
    return run["results"][0]


@pytest.fixture
def cli_spy(monkeypatch):
    """Record any attempt to start a process or shell while the test runs."""
    calls: list = []

    def record(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, record)
    monkeypatch.setattr(os, "system", record)
    for name in (
        "spawnl", "spawnle", "spawnlp", "spawnlpe",
        "spawnv", "spawnve", "spawnvp", "spawnvpe", "startfile",
    ):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, record)
    return calls


def test_inject_classifies_strict_outcomes() -> None:
    class FakeCtx:
        def __init__(self, result=None, exc=None, surface="desktop"):
            self.result = result
            self.exc = exc
            self.surface = surface

        def session_surface(self):
            return self.surface

        def inject_message(self, payload, *, session_key=None):
            if self.exc is not None:
                raise self.exc
            return self.result

    assert delivery._inject(FakeCtx(result=True), "p", "k") == "started"
    assert delivery._inject(FakeCtx(result=False), "p", "k") == "unavailable"
    assert delivery._inject(FakeCtx(result=None), "p", "k") == "unconfirmed"
    assert delivery._inject(FakeCtx(result=1), "p", "k") == "unconfirmed"
    assert delivery._inject(FakeCtx(result="true"), "p", "k") == "unconfirmed"
    assert delivery._inject(FakeCtx(result=0), "p", "k") == "unconfirmed"
    assert delivery._inject(FakeCtx(exc=RuntimeError("boom")), "p", "k") == "unconfirmed"
    assert delivery._inject(FakeCtx(result=True, surface="cli"), "p", "k") == "unavailable"


def test_exception_is_uncertain_retained_and_replayed_without_redispatch(
    tmp_path: Path, cli_spy: list
) -> None:
    home, _ = _pair(tmp_path)
    ctx = ScriptedContext(home, mode="raise")

    first = _send(ctx, target=TARGET, message="hello", request_id="unc-1")
    assert first["ok"] is False and first["error"] == "injection_unconfirmed", first
    assert first["delivery_method"] == "inject_message"
    assert first.get("replayed") is not True
    assert len(ctx.calls) == 1 and ctx.injected == [] and cli_spy == []

    retry = _send(ctx, target=TARGET, message="hello", request_id="unc-1")
    assert retry["ok"] is False and retry["error"] == "injection_unconfirmed", retry
    assert retry.get("replayed") is True
    assert len(ctx.calls) == 1 and ctx.injected == [] and cli_spy == []

    record = delivery._OPERATIONS[(str(home), "unc-1")]
    assert record["uncertain"] is True and record["delivered"] is False
    assert record["result"]["error"] == "injection_unconfirmed"


@pytest.mark.parametrize(
    ("mode", "expected_return"),
    [("none", None), ("one", 1), ("zero", 0), ("string", "true")],
)
def test_nonboolean_injection_results_are_uncertain_and_replayed(
    tmp_path: Path, mode: str, expected_return
) -> None:
    home, _ = _pair(tmp_path)
    ctx = ScriptedContext(home, mode=mode)
    assert ctx.inject_message("probe", session_key="k") == expected_return

    first = _send(ctx, target=TARGET, message="hello", request_id=f"nb-{mode}")
    assert first["ok"] is False and first["error"] == "injection_unconfirmed", first
    assert first["delivery_method"] == "inject_message"
    assert first.get("replayed") is not True

    retry = _send(ctx, target=TARGET, message="hello", request_id=f"nb-{mode}")
    assert retry["ok"] is False and retry["error"] == "injection_unconfirmed", retry
    assert retry.get("replayed") is True
    # One probe call outside the handler plus exactly one handler call; retry did not call again.
    assert len(ctx.calls) == 2
    assert delivery._OPERATIONS[(str(home), f"nb-{mode}")]["uncertain"] is True


def test_false_refusal_is_clean_and_never_invokes_cli(
    tmp_path: Path, cli_spy: list
) -> None:
    home, _ = _pair(tmp_path)
    ctx = ScriptedContext(home, mode="false")

    # Public baseline: no CLI wake hook and no CLI setting belong to the send surface.
    assert not hasattr(delivery, "_wake_via_cli")
    assert set(delivery.read_settings(ctx)) == {
        "max_hops", "dedup_window_seconds", "burst_window_seconds", "max_messages_per_window",
    }

    refused = _send(ctx, target=TARGET, message="refused body", request_id="ref-1")
    assert refused["ok"] is False and refused["error"] == "injection_refused", refused
    assert refused.get("replayed") is not True
    assert len(ctx.calls) == 1 and ctx.injected == [] and cli_spy == []
    assert _keys() == set()
    assert delivery._RECENT_SENDS == {} and delivery._BUCKET_HORIZON == {}

    # Control: the same request id and body are a fresh operation after the refusal.
    ctx.mode = "true"
    retry = _send(ctx, target=TARGET, message="refused body", request_id="ref-1")
    assert retry["ok"] is True and retry.get("replayed") is not True, retry
    assert len(ctx.injected) == 1 and cli_spy == []


def test_uncertain_keeps_duplicate_and_conflict_guards(tmp_path: Path) -> None:
    home, _ = _pair(tmp_path)
    ctx = ScriptedContext(home, mode="raise")

    first = _send(ctx, target=TARGET, message="hello", request_id="dup-1")
    assert first["error"] == "injection_unconfirmed" and len(ctx.calls) == 1

    duplicate = _send(ctx, target=TARGET, message="hello")
    assert duplicate["ok"] is False and duplicate["error"] == "duplicate_message", duplicate
    duplicate_other = _send(ctx, target=TARGET, message="hello", request_id="dup-2")
    assert duplicate_other["ok"] is False and duplicate_other["error"] == "duplicate_message", duplicate_other
    conflict = _send(ctx, target=TARGET, message="different body", request_id="dup-1")
    assert conflict["ok"] is False and conflict["error"] == "request_conflict", conflict
    conflict_expect = _send(
        ctx, target=TARGET, message="hello", request_id="dup-1", expect_reply=True
    )
    assert conflict_expect["ok"] is False and conflict_expect["error"] == "request_conflict", conflict_expect
    assert len(ctx.calls) == 1

    replay = _send(ctx, target=TARGET, message="hello", request_id="dup-1")
    assert replay["error"] == "injection_unconfirmed" and replay.get("replayed") is True
    assert len(ctx.calls) == 1
    assert _keys() == {(str(home), "dup-1")}


def test_uncertain_early_replay_precedes_hop_guard(tmp_path: Path) -> None:
    home, _ = _pair(tmp_path)
    ctx = ScriptedContext(home, mode="raise")
    first = _send(ctx, target=TARGET, message="hello", request_id="early-1")
    assert first["error"] == "injection_unconfirmed"

    with delivery._LOCK:
        delivery._TURN_HOP[(str(home), CALLER)] = (4, 3, delivery.time.monotonic())

    replay = _send(ctx, target=TARGET, message="hello", request_id="early-1")
    assert replay["error"] == "injection_unconfirmed" and replay.get("replayed") is True, replay
    assert len(ctx.calls) == 1

    control = _send(ctx, target=TARGET, message="brand new", request_id="early-new")
    assert control["ok"] is False and control["error"] == "max_hops_exceeded", control
    assert len(ctx.calls) == 1


def test_success_expiry_is_anchored_at_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _pair(tmp_path)
    clock = {"now": 1000.0}
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock["now"])
    ctx = ScriptedContext(home, mode="true", block_first=True)

    run = _run_blocked(ctx, target=TARGET, message="slow success", request_id="slow-ok")
    clock["now"] = 1050.0
    ctx.release.set()
    first = _finish_blocked(run)
    assert first["ok"] is True, first
    record = delivery._OPERATIONS[(str(home), "slow-ok")]
    assert record["claimed_at"] == 1000.0 and record["delivered"] is True

    clock["now"] = 1000.0 + delivery._OPERATION_TTL - 0.001
    replay = _send(ctx, target=TARGET, message="slow success", request_id="slow-ok")
    assert replay["ok"] is True and replay.get("replayed") is True, replay
    assert len(ctx.calls) == 1

    # A slow host must not consume the advertised replay interval.
    for now in (1000.0 + delivery._OPERATION_TTL, 1050.0 + delivery._OPERATION_TTL - 0.001):
        clock["now"] = now
        replay = _send(ctx, target=TARGET, message="slow success", request_id="slow-ok")
        assert replay["ok"] is True and replay.get("replayed") is True, replay
        assert len(ctx.calls) == 1
    clock["now"] = 1050.0 + delivery._OPERATION_TTL
    fresh = _send(ctx, target=TARGET, message="slow success", request_id="slow-ok")
    assert fresh["ok"] is True and fresh.get("replayed") is not True, fresh
    assert len(ctx.calls) == 2


def test_uncertain_expiry_is_anchored_at_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _pair(tmp_path)
    clock = {"now": 1000.0}
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock["now"])
    ctx = ScriptedContext(home, mode="raise", block_first=True)

    run = _run_blocked(ctx, target=TARGET, message="slow uncertain", request_id="slow-unc")
    clock["now"] = 1050.0
    ctx.release.set()
    first = _finish_blocked(run)
    assert first["ok"] is False and first["error"] == "injection_unconfirmed", first
    record = delivery._OPERATIONS[(str(home), "slow-unc")]
    assert record["claimed_at"] == 1000.0 and record["settled_at"] == 1050.0
    assert record["uncertain"] is True and record["delivered"] is False

    # Past claimed_at + TTL, but only 70s after settlement: still protected.
    clock["now"] = 1000.0 + delivery._OPERATION_TTL
    mid = _send(ctx, target=TARGET, message="slow uncertain", request_id="slow-unc")
    assert mid["error"] == "injection_unconfirmed" and mid.get("replayed") is True, mid
    assert len(ctx.calls) == 1

    clock["now"] = 1050.0 + delivery._OPERATION_TTL - 0.001
    edge = _send(ctx, target=TARGET, message="slow uncertain", request_id="slow-unc")
    assert edge["error"] == "injection_unconfirmed" and edge.get("replayed") is True, edge
    assert len(ctx.calls) == 1

    # At settlement + TTL the uncertain entry expires and the retry is a fresh operation.
    ctx.mode = "true"
    clock["now"] = 1050.0 + delivery._OPERATION_TTL
    fresh = _send(ctx, target=TARGET, message="slow uncertain", request_id="slow-unc")
    assert fresh["ok"] is True and fresh.get("replayed") is not True, fresh
    assert len(ctx.calls) == 2


def test_expiry_helper_boundaries_and_live_entries() -> None:
    assert delivery._OPERATION_TTL == 120.0
    assert delivery._OPERATION_MAX == 4096
    ttl = delivery._OPERATION_TTL
    now = 5000.0
    finished_old = {"delivered": True, "result": {"ok": True}, "claimed_at": now - ttl - 1.0}
    finished_edge = {"delivered": True, "result": {"ok": True}, "claimed_at": now - ttl}
    finished_fresh = {"delivered": True, "result": {"ok": True}, "claimed_at": now - ttl + 1.0}
    uncertain_old = {
        "delivered": False, "uncertain": True, "result": {"ok": False},
        "claimed_at": now - ttl - 100.0, "settled_at": now - ttl - 1.0,
    }
    uncertain_edge = {
        "delivered": False, "uncertain": True, "result": {"ok": False},
        "claimed_at": now - ttl - 100.0, "settled_at": now - ttl,
    }
    uncertain_fresh = {
        "delivered": False, "uncertain": True, "result": {"ok": False},
        "claimed_at": now - ttl - 100.0, "settled_at": now - ttl + 1.0,
    }
    inflight_old = {
        "delivered": False, "result": {}, "_inflight": True, "claimed_at": now - ttl - 100.0,
    }
    claimed_old = {"delivered": False, "result": {}, "claimed_at": now - ttl - 100.0}

    assert delivery._operation_is_expired(finished_old, now) is True
    assert delivery._operation_is_expired(finished_edge, now) is True
    assert delivery._operation_is_expired(finished_fresh, now) is False
    assert delivery._operation_is_expired(uncertain_old, now) is True
    assert delivery._operation_is_expired(uncertain_edge, now) is True
    assert delivery._operation_is_expired(uncertain_fresh, now) is False
    assert delivery._operation_is_expired(inflight_old, now) is False
    assert delivery._operation_is_expired(claimed_old, now) is False
    assert delivery._operation_is_expired({"delivered": True, "result": {"ok": True}}, now) is False

    assert delivery._operation_is_live(inflight_old) is True
    assert delivery._operation_is_live(claimed_old) is True
    assert delivery._operation_is_live(finished_fresh) is False
    assert delivery._operation_is_live(uncertain_fresh) is False
    assert delivery._operation_is_live("not-a-record") is False
    assert delivery._operation_is_replayable(finished_fresh) is True
    assert delivery._operation_is_replayable(uncertain_fresh) is True
    assert delivery._operation_is_replayable(inflight_old) is False

    with delivery._LOCK:
        delivery._OPERATIONS.clear()
        for name, record in {
            "finished-old": finished_old, "finished-fresh": finished_fresh,
            "uncertain-old": uncertain_old, "uncertain-fresh": uncertain_fresh,
            "inflight-old": inflight_old, "claimed-old": claimed_old,
        }.items():
            delivery._OPERATIONS[("h", name)] = record
        delivery._evict_expired_operations(now)
        remaining = set(delivery._OPERATIONS)

    assert ("h", "finished-old") not in remaining
    assert ("h", "uncertain-old") not in remaining
    for kept in ("finished-fresh", "uncertain-fresh", "inflight-old", "claimed-old"):
        assert ("h", kept) in remaining


def test_capacity_protects_uncertain_entries_and_refuses_when_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _pair(tmp_path)
    monkeypatch.setattr(delivery, "_OPERATION_MAX", 2)
    clock = {"now": 2000.0}
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock["now"])
    ctx = ScriptedContext(home, mode="raise")
    ctx._settings.update(dedup_window_seconds=0)

    for rid in ("u-a", "u-b"):
        sent = _send(ctx, target=TARGET, message=f"body {rid}", request_id=rid)
        assert sent["error"] == "injection_unconfirmed", sent
    assert {key[1] for key in _keys()} == {"u-a", "u-b"}

    blocked = _send(ctx, target=TARGET, message="fresh work", request_id="c-1")
    assert blocked["ok"] is False and blocked["error"] == "operation_capacity", blocked
    assert {key[1] for key in _keys()} == {"u-a", "u-b"}
    assert len(ctx.calls) == 2

    clock["now"] = 2000.0 + delivery._OPERATION_TTL - 0.001
    still_blocked = _send(ctx, target=TARGET, message="fresh work", request_id="c-1")
    assert still_blocked["error"] == "operation_capacity", still_blocked
    assert {key[1] for key in _keys()} == {"u-a", "u-b"}

    clock["now"] = 2000.0 + delivery._OPERATION_TTL
    ctx.mode = "true"
    admitted = _send(ctx, target=TARGET, message="fresh work", request_id="c-1")
    assert admitted["ok"] is True and admitted.get("replayed") is not True, admitted
    assert {key[1] for key in _keys()} == {"c-1"}
    assert len(ctx.calls) == 3


def test_capacity_evicts_finished_success_but_keeps_protected_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _pair(tmp_path)
    monkeypatch.setattr(delivery, "_OPERATION_MAX", 2)
    clock = {"now": 3000.0}
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock["now"])
    ctx = ScriptedContext(home, mode="raise")
    ctx._settings.update(dedup_window_seconds=0)

    uncertain = _send(ctx, target=TARGET, message="uncertain body", request_id="u-1")
    assert uncertain["error"] == "injection_unconfirmed", uncertain

    ctx.mode = "true"
    first = _send(ctx, target=TARGET, message="success one", request_id="s-1")
    second = _send(ctx, target=TARGET, message="success two", request_id="s-2")
    assert first["ok"] is True and second["ok"] is True
    assert {key[1] for key in _keys()} == {"u-1", "s-2"}
    assert len(ctx.calls) == 3

    # The protected uncertain entry still replays even though it is the oldest.
    ctx.mode = "raise"
    replay = _send(ctx, target=TARGET, message="uncertain body", request_id="u-1")
    assert replay["error"] == "injection_unconfirmed" and replay.get("replayed") is True, replay
    assert len(ctx.calls) == 3

    # Another uncertain entry evicts the last success; with both slots protected, new
    # work is refused rather than evicting an uncertain outcome.
    third = _send(ctx, target=TARGET, message="uncertain two", request_id="u-2")
    assert third["error"] == "injection_unconfirmed", third
    assert {key[1] for key in _keys()} == {"u-1", "u-2"}
    refused = _send(ctx, target=TARGET, message="success three", request_id="s-3")
    assert refused["ok"] is False and refused["error"] == "operation_capacity", refused
    assert {key[1] for key in _keys()} == {"u-1", "u-2"}
    assert len(ctx.calls) == 4


def test_inflight_claim_survives_past_ttl_and_blocks_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _pair(tmp_path)
    monkeypatch.setattr(delivery, "_OPERATION_MAX", 1)
    clock = {"now": 4000.0}
    monkeypatch.setattr(delivery.time, "monotonic", lambda: clock["now"])
    ctx = ScriptedContext(home, mode="true", block_first=True)
    ctx._settings.update(dedup_window_seconds=0)

    run = _run_blocked(ctx, target=TARGET, message="slow work", request_id="slow")
    try:
        clock["now"] = 4000.0 + delivery._OPERATION_TTL + 50.0
        same = _send(ctx, target=TARGET, message="slow work", request_id="slow")
        assert same["ok"] is False and same["error"] == "request_in_flight", same
        other = _send(ctx, target=TARGET, message="different work", request_id="other")
        assert other["ok"] is False and other["error"] == "operation_capacity", other
        assert len(ctx.calls) == 1 and ctx.injected == []
        assert {key[1] for key in _keys()} == {"slow"}
    finally:
        ctx.release.set()
    finished = _finish_blocked(run)
    assert finished["ok"] is True, finished
    assert len(ctx.injected) == 1
