"""P8 size check: oversized bodies are refused before body sanitation runs."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from hermes_intercom_plugin import store

_spec = importlib.util.spec_from_file_location(
    '_size_helpers', Path(__file__).with_name('test_round5.py')
)
helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(helpers)
pair, send = helpers._pair, helpers._send

LIMIT = 32_768


def _record_body_sanitizer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = store.sanitize_body_text

    def recording(message):
        calls.append(message)
        return real(message)

    monkeypatch.setattr(store, 'sanitize_body_text', recording)
    return calls


def _record_utf8_sanitizer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = store.sanitize_utf8_text

    def recording(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(store, 'sanitize_utf8_text', recording)
    return calls


@pytest.mark.parametrize('size', [LIMIT + 1, 40_000])
def test_oversized_body_is_rejected_without_body_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    _, ctx = pair(tmp_path)
    calls = _record_body_sanitizer(monkeypatch)
    result = send(ctx, target='local-target-0001', message='x' * size)
    assert result['ok'] is False, result
    assert result['error'] == 'message_too_large', result
    assert result['max_chars'] == LIMIT, result
    assert ctx.injected == []
    assert calls == []


def test_oversized_body_is_rejected_before_utf8_body_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ctx = pair(tmp_path)
    calls = _record_utf8_sanitizer(monkeypatch)
    result = send(ctx, target='local-target-0001', message='x' * 40_000)
    assert result['ok'] is False and result['error'] == 'message_too_large', result
    assert ctx.injected == []
    assert all(len(text) <= LIMIT for text in calls), [len(text) for text in calls]


def test_at_limit_body_is_still_accepted_and_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ctx = pair(tmp_path)
    calls = _record_body_sanitizer(monkeypatch)
    message = 'x' * LIMIT
    result = send(ctx, target='local-target-0001', message=message)
    assert result['ok'] is True, result
    assert calls and calls[0] == message
    assert ctx.injected[0]['content'].split('\n\n', 1)[1] == message


def test_normal_body_still_goes_through_body_sanitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ctx = pair(tmp_path)
    calls = _record_body_sanitizer(monkeypatch)
    message = 'see @file:notes.md and @custom:value'
    result = send(ctx, target='local-target-0001', message=message)
    assert result['ok'] is True, result
    assert calls and calls[0] == message
    body = ctx.injected[0]['content'].split('\n\n', 1)[1]
    assert body == 'see file:notes.md and custom:value'


def test_blank_body_is_still_rejected_before_sanitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ctx = pair(tmp_path)
    calls = _record_body_sanitizer(monkeypatch)
    result = send(ctx, target='local-target-0001', message='   \n\t')
    assert result['ok'] is False and result['error'] == 'empty_message', result
    assert ctx.injected == []
    assert calls == []


@pytest.mark.parametrize(
    'raw, expected',
    [
        ('plain text', 'plain text'),
        ('@file:notes.md', 'file:notes.md'),
        ('@@folder:src', 'folder:src'),
        ('@git:main', 'git:main'),
        ('@url:https://example.test/x', 'url:https://example.test/x'),
        ('@diff:staged', 'diff:staged'),
        ('@diff', 'diff:'),
        ('@staged next', 'staged: next'),
        ('@custom_tag-1:v', 'custom_tag-1:v'),
        ('user@host:25', 'userhost:25'),
        ('@DIFF end', 'DIFF: end'),
        ('@@@not a directive', '@@@not a directive'),
        ('@file', '@file'),
    ],
)
def test_directive_neutralization_semantics_on_normal_inputs(raw: str, expected: str) -> None:
    assert store.neutralize_directives(raw) == expected
