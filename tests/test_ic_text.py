"""P2/4 body formatting and body validation: ZWJ emoji, invisible-only rejection, limits."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from hermes_intercom_plugin import store

spec = importlib.util.spec_from_file_location('_text_helpers', Path(__file__).with_name('test_round5.py'))
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
pair, send = helpers._pair, helpers._send

ZWJ = '\u200d'


def _body(card: str) -> str:
    return card.split('\n\n', 1)[1]


def _format(message: str) -> str:
    return store.format_intercom_message(
        sender_card_name='Peer', sender_session_id='peer-001', hop=1, max_hops=3,
        expect_reply=False, message=message,
    )


@pytest.mark.parametrize('emoji', ['👩‍💻', '👨‍👩‍👧‍👦', '🏳️‍🌈', '❤️‍🔥', '👩🏽‍🤝‍👨'])
def test_zwj_emoji_sequences_survive_body_formatting(emoji: str) -> None:
    message = f'Status: {emoji} ok'
    assert _body(_format(message)) == message


def test_body_sanitation_strips_invisible_controls_but_keeps_emoji_zwj() -> None:
    message = '\u200b\ufeff👩‍💻\u202e deploy\ufeff\u2060'
    assert _body(_format(message)) == '👩‍💻 deploy'


def test_lone_or_word_zwj_is_still_removed_from_the_body() -> None:
    assert _body(_format('a\u200db \u200d')) == 'ab '


def test_zwj_stays_out_of_sender_label_and_session_id() -> None:
    assert ZWJ not in store.sanitize_card_sender('Ev' + ZWJ + 'e')
    assert ZWJ not in store.sanitize_card_session_id('peer' + ZWJ + '-1')


@pytest.mark.parametrize('body', [
    '\u200b', '\u200c', '\u200d', '\u200e', '\u200f', '\u202e', '\ufeff',
    '\u00ad', '\u034f', '\u061c', '\u180e', '\u2060', '\u2066', '\ufe0f',
    '\u200b\u200d\u202e\ufeff', ' \u200b\t\u200d\n\ufeff',
])
def test_invisible_only_body_is_rejected_after_sanitation(tmp_path: Path, body: str) -> None:
    _, ctx = pair(tmp_path)
    result = send(ctx, target='local-target-0001', message=body)
    assert result['ok'] is False, result
    assert result['error'] == 'empty_message', result
    assert ctx.injected == []


def test_emoji_body_is_accepted_end_to_end_with_indentation(tmp_path: Path) -> None:
    _, ctx = pair(tmp_path)
    message = '  👩‍💻\n    indented ok'
    result = send(ctx, target='local-target-0001', message=message)
    assert result['ok'] is True and result['status'] == 'scheduled', result
    assert _body(ctx.injected[0]['content']) == message


def test_body_keeps_indentation_and_neutralizes_directives(tmp_path: Path) -> None:
    message = '    code()\n        @file:notes.md next\n'
    assert _body(_format(message)) == '    code()\n        file:notes.md next\n'
    _, ctx = pair(tmp_path)
    result = send(ctx, target='local-target-0001', message=message)
    assert result['ok'] is True, result
    assert _body(ctx.injected[0]['content']) == '    code()\n        file:notes.md next\n'


def test_body_limits_are_unchanged(tmp_path: Path) -> None:
    _, ctx = pair(tmp_path)
    too_big = send(ctx, target='local-target-0001', message='x' * 40_000)
    assert too_big['ok'] is False and too_big['error'] == 'message_too_large', too_big
    assert ctx.injected == []
    at_limit = send(ctx, target='local-target-0001', message='x' * 32_768)
    assert at_limit['ok'] is True, at_limit
    assert _body(ctx.injected[0]['content']) == 'x' * 32_768
