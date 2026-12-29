"""Public documentation contract (0.1.4): statuses, uncertain results, bounded state, truncated list.

These tests read the shipped public guidance (README.md, the bundled skill, the tool
schemas and the plugin manifest) and require the wording an agent needs to act safely.
The public build delivers only through ctx.inject_message, so they also guard that no
local CLI wake path or setting leaks into public text. They never launch a CLI, open a
session, touch the network or call a host service.
"""
from __future__ import annotations

import re
from pathlib import Path

from hermes_intercom_plugin.schemas import SESSION_LIST_SCHEMA, SESSION_SEND_SCHEMA

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
SKILL_PATH = ROOT / "skills" / "hermes-intercom" / "SKILL.md"
SKILL = SKILL_PATH.read_text(encoding="utf-8")
SCHEMAS_SOURCE = (ROOT / "schemas.py").read_text(encoding="utf-8")
PLUGIN_YAML = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
BANNED = ("durable FIFO", "never double", "exactly once")
LOCAL_CLI_TOKENS = (
    "wake_dormant_via_cli",
    "cli_resume",
    "wake_unconfirmed",
    "mounted_dormant: true",
    "hermes chat --resume",
    "gateway-hosted CLI",
)


def _line(text: str, *needles: str) -> bool:
    """True when one line carries every needle (case-insensitive), keeping claims local."""
    wanted = [n.lower() for n in needles]
    return any(all(w in line.lower() for w in wanted) for line in text.splitlines())


# --- controls: the documents and schemas remain structurally valid ----------

def test_control_documents_and_schemas_stay_well_formed() -> None:
    assert README.strip() and SKILL.strip() and PLUGIN_YAML.strip()
    assert SESSION_LIST_SCHEMA["name"] == "session_list"
    assert SESSION_SEND_SCHEMA["name"] == "session_send"
    assert SESSION_SEND_SCHEMA["parameters"]["required"] == ["target", "message"]
    assert SESSION_LIST_SCHEMA["parameters"]["properties"]["limit"]["default"] == 20
    assert "scheduled" in SESSION_SEND_SCHEMA["description"]
    assert "audit.jsonl" in README and "2 MiB" in README
    assert "not an exactly-once guarantee" in SCHEMAS_SOURCE


def test_control_public_text_makes_no_durability_overclaim() -> None:
    blob = "\n".join([README, SKILL, SCHEMAS_SOURCE, PLUGIN_YAML])
    for banned in BANNED:
        assert banned not in blob, banned
    assert "exactly-once guarantee" not in blob.replace("not an exactly-once guarantee", "")


def test_control_public_docs_have_no_local_cli_wake_surface() -> None:
    blob = "\n".join([README, SKILL, SCHEMAS_SOURCE, PLUGIN_YAML])
    for token in LOCAL_CLI_TOKENS:
        assert token not in blob, token


# --- behavior: version, statuses, uncertain results, bounded state, list ----

def test_skill_and_manifest_declare_version_0_1_4() -> None:
    front = SKILL.split("---", 2)[1]
    assert re.search(r"^version:\s*0\.1\.4\s*$", front, re.M), front
    assert re.search(r"^version:\s*0\.1\.4\s*$", PLUGIN_YAML, re.M), PLUGIN_YAML.splitlines()[:4]


def test_readme_documents_public_delivery_statuses() -> None:
    assert _line(README, "`scheduled`", "`injection_refused`")
    assert _line(README, "`injection_unconfirmed`", "exception", "non-boolean")
    assert _line(README, "`injection_refused`", "`False`")
    assert _line(README, "`scheduled`", "not proof")
    assert _line(README, "`scheduled`", "completion")
    assert _line(README, "`delivery_method`", "`inject_message`")


def test_readme_uncertain_results_require_history_check_before_retry() -> None:
    assert _line(README, "`injection_unconfirmed`", "history")
    assert _line(README, "history", "before resending")
    assert _line(README, "`injection_unconfirmed`", "blind")
    assert _line(README, "`injection_unconfirmed`", "new `request_id`")


def test_readme_documents_bounded_process_local_state_and_retention() -> None:
    assert _line(README, "4096", "process-local")
    assert _line(README, "process-local", "restart", "duplicat")
    assert _line(README, "process-local", "restart", "rate")
    assert _line(README, "bounded", "process-local", "restart")
    assert _line(README, "120 seconds", "settle")
    assert _line(README, "120 seconds", "capacity")
    assert _line(README, "active", "protected")
    assert _line(README, "uncertain", "protected", "expir")


def test_readme_documents_truncated_list() -> None:
    assert _line(README, "`truncated`", "true", "more")
    assert _line(README, "`truncated`", "limit")
    assert _line(README, "`truncated`", "scan")
    assert _line(README, "`truncated`", "complete")


def test_readme_keeps_public_inject_only_and_cli_sender_refusal() -> None:
    assert _line(README, "native public", "ctx.inject_message")
    assert _line(README, "only", "`ctx.inject_message`")
    assert _line(README, "`False`", "not proof", "dormant")
    assert _line(README, "CLI", "surface_cannot_route")


def test_skill_guides_statuses_truncation_uncertainty_and_public_delivery() -> None:
    assert _line(SKILL, "truncated", "limit")
    assert _line(SKILL, "`injection_unconfirmed`", "history")
    assert _line(SKILL, "`False`", "not proof", "dormant")
    assert _line(SKILL, "process-local", "4096")
    assert _line(SKILL, "120 seconds", "settle")
    assert _line(SKILL, "active", "protected")
    assert _line(SKILL, "uncertain", "protected")
    assert _line(SKILL, "CLI", "surface_cannot_route")
    assert _line(SKILL, "`scheduled`", "`inject_message`")


def test_schemas_disclose_public_statuses_bounded_state_and_truncated_list() -> None:
    list_desc = SESSION_LIST_SCHEMA["description"]
    send_desc = SESSION_SEND_SCHEMA["description"]
    req_desc = SESSION_SEND_SCHEMA["parameters"]["properties"]["request_id"]["description"]

    assert "truncated" in list_desc and "limit" in list_desc and "scan" in list_desc
    assert "complete" in list_desc
    assert "injection_unconfirmed" in send_desc and "injection_refused" in send_desc
    assert "exception" in send_desc and "non-boolean" in send_desc
    assert "False" in send_desc and "not proof" in send_desc and "dormant" in send_desc
    assert "scheduled" in send_desc and "completion" in send_desc
    assert "4096" in send_desc and "process-local" in send_desc and "restart" in send_desc
    assert "120" in req_desc and "settle" in req_desc and "capacity" in req_desc
    assert "active" in req_desc and "protected" in req_desc
    assert "uncertain" in req_desc and "expir" in req_desc
    assert "4096" in req_desc and "process-local" in req_desc and "restart" in req_desc
    assert "not an exactly-once guarantee" in req_desc
