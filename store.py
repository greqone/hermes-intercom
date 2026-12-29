"""Read-only SQLite session store discovery, target resolution, and hop parsing."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any

# Minimum accepted session_id prefix length for target resolution.
MIN_ID_PREFIX_LEN = 6

# Characters that must never reach a Desktop agent card sender label: quotes/brackets,
# CR/LF/TAB and control chars, lone UTF-16 surrogates (which cannot be UTF-8 encoded), and
# bidi/zero-width formatting characters that can visually reorder a rendered card. The
# format-control set matches _BODY_FORMAT_CONTROLS_RE so labels and bodies agree.
_SENDER_STRIP_RE = re.compile(
    r"['\"\[\]\r\n\t\x00-\x1f\x7f]"
    r"|[\ud800-\udfff\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)

# Cards/tags are parsed only at the START of the text (never inside a user-supplied body).
INTERCOM_CARD_PREFIX_RE = re.compile(
    r"^\s*\[Message from agent '[^'\[\]\r\n]{1,64}'\]\s+"
    r"\[intercom\s+from=([^\s\]]+)\s+hop=(\d+)/(\d+)\s+mode=(reply|fyi)\]"
)
BARE_INTERCOM_TAG_RE = re.compile(
    r"^\s*\[intercom\s+from=([^\s\]]+)\s+hop=(\d+)/(\d+)\s+mode=(reply|fyi)\]"
)
# Shared chats prefix the turn with the host's ``[Name] `` label (gateway/session.py
# label_shared_sender). The host drops brackets and newlines from the name, so one bracket pair
# directly before a card is that label. A name made only of dropped characters leaves ``[] ``.
_SHARED_SENDER_LABEL_RE = re.compile(r"\[[^\[\]\r\n]*\] (?=\[Message from agent ')")
# A host wrapper fills its whole line. Text after the closing bracket is a person typing.
_HOST_WRAPPER_LINE_RE = re.compile(r"\[(?:Queued prompt|STILL IN PROGRESS)[^\[\]]*\]\s*")
# Backwards-compatible alias for the primary (full card) pattern.
INTERCOM_TAG_RE = INTERCOM_CARD_PREFIX_RE

# Columns optional in ``sessions``; a partial/older ``state.db`` projects them as ``NULL AS <col>``.
_SESSION_OPTIONAL_COLUMNS = (
    "source",
    "created_source",
    "model",
    "parent_session_id",
    "started_at",
    "ended_at",
    "end_reason",
    "message_count",
    "cwd",
    "title",
    "archived",
    "hidden",
    "session_key",
    "last_activity_at",
    "user_id",
)

# End reasons that mark a session segment as a superseded compression ancestor.
_COMPRESSED_END_REASONS = frozenset({"compression", "compressed"})
# A row ended for any of these is a conversation the host will not resume. Naming it delivers into
# the conversation that inherited its key while the result still quotes the old id (R5-S01).
# The set is the host's own, from hermes_state_common.py: the reset reasons plus 'new_session',
# which is how the CLI ends the predecessor on /new.
_BOUNDARY_END_REASONS = frozenset({
    "session_reset", "session_switch", "idle", "daily", "suspended",
    "resume_pending_expired", "new_session",
})
_AUTOMATIC_END_REASONS = frozenset({
    "agent_close", "ws_orphan_reap", "superseded_by_resume", "startup_orphan_reap",
    "tui_shutdown", "ws_disconnect", "idle_timeout", "lru_evict",
})



class StoreReadError(RuntimeError):
    """state.db exists but could not be read. Distinct from an empty result."""


class UserBoundaryError(RuntimeError):
    """A shared profile has no caller principal, so no session may be disclosed."""


def resolve_home(ctx: Any = None) -> Path:
    """Read the profile bound by the host to this tool/hook through its public API."""
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()).resolve()


def profile_namespace(ctx: Any = None) -> str:
    name = "default"
    if ctx is not None and hasattr(ctx, "profile_name"):
        try:
            name = str(ctx.profile_name or "default")
        except Exception:
            name = "default"
    if name in ("", "default"):
        return "main"
    if name == "main":
        return "main~"
    return name


def calling_session_key() -> str:
    try:
        from gateway.session_context import get_session_env
        return get_session_env("HERMES_SESSION_KEY", "") or ""
    except Exception:
        return ""


def calling_user_id() -> str:
    """Principal of the person who asked this turn, from the host session context.

    ``HERMES_SESSION_ACTOR_ID`` is who asked. ``HERMES_SESSION_USER_ID`` is the session
    route and is used only when the actor id is empty; on a 1:1 chat it is the same
    principal ``sessions.user_id`` stores. Empty means the host named nobody, which
    fails closed on a shared profile. Tool arguments are never read.
    """
    try:
        from gateway.session_context import get_session_env
    except Exception:
        return ""
    actor = str(get_session_env("HERMES_SESSION_ACTOR_ID", "") or "").strip()
    if actor:
        return actor
    return str(get_session_env("HERMES_SESSION_USER_ID", "") or "").strip()


def _principal(value: Any) -> str:
    return str(value or "").strip()


def _multiple_users(con: sqlite3.Connection) -> bool:
    """True when ``sessions.user_id`` holds more than one distinct non-empty principal."""
    columns = {name.lower() for name in _column_names(con, "sessions")}
    if "user_id" not in columns:
        return False
    row = con.execute(
        "SELECT COUNT(*) AS n FROM ("
        " SELECT DISTINCT TRIM(user_id) AS principal FROM sessions"
        " WHERE user_id IS NOT NULL AND TRIM(user_id) != ''"
        ")"
    ).fetchone()
    return _safe_int(_row_get(row, "n") if row is not None else 0, 0) > 1


def _begin_read(con: sqlite3.Connection) -> None:
    """Keep every later statement on this connection's first-read snapshot.

    Autocommit would let a second principal commit between the user count and the
    session read that is supposed to obey it.
    """
    con.execute("BEGIN")


def _note_shared(con: sqlite3.Connection, box: list[bool] | None) -> None:
    """Record whether this snapshot holds more than one principal."""
    if box is None:
        return
    flag = _multiple_users(con)
    if box:
        box[0] = flag
    else:
        box.append(flag)


def session_owned_by(item: dict[str, Any], caller_user_id: str) -> bool:
    """True when ``item``'s stored principal is the caller's and neither is empty."""
    caller = _principal(caller_user_id)
    owner = _principal(item.get("_user_id"))
    return bool(caller) and owner == caller


def sanitize_utf8_text(text: str) -> str:
    """Return ``text`` with any lone UTF-16 surrogate replaced so it can be UTF-8 encoded.

    ``hashlib.sha256``, ``json.dumps`` and SQLite all raise ``UnicodeEncodeError`` on a lone
    surrogate (a real risk when text arrives from a Desktop/CLI paste), so every string that
    leaves the plugin passes through here first.
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    try:
        return text.encode("utf-8", "replace").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):  # pragma: no cover - defensive
        return text.encode("utf-8", "replace").decode("utf-8", "replace")


def _safe_int(val: Any, default: int = 0) -> int:
    """Coerce a SQLite cell to int; text such as ``'false'``/``'many'`` yields ``default``."""
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    """Coerce a SQLite cell to a finite float; NaN/inf/text yields ``default``."""
    if isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    """Read one column from a ``sqlite3.Row`` (or plain tuple) without ever raising."""
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return default


def _column_names(con: sqlite3.Connection, table: str) -> list[str]:
    """Column names of ``table`` via ``PRAGMA table_info``; empty when the table is absent."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table or ""):
        return []
    try:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.DatabaseError:
        # A file that is not a database is a read failure, not a table that happens to
        # have no columns. Callers turn this into store_unreadable instead of "no sessions".
        raise
    except sqlite3.Error:
        return []
    names: list[str] = []
    for row in rows:
        name = _row_get(row, "name")
        if name is None:
            name = _row_get(row, 1)
        text = str(name or "").strip()
        if text:
            names.append(text)
    return names


def _projection(columns: set[str], wanted: tuple[str, ...]) -> str:
    """Build a SELECT list aliasing absent columns as ``NULL`` so older schemas never fail."""
    return ", ".join(
        f"{col} AS {col}" if col in columns else f"NULL AS {col}" for col in wanted
    )


def _sqlite_uri(db_path: Path) -> str:
    """Percent-encoded ``file:`` URI for a read-only open of ``state.db``.

    Encoding keeps ``#``, ``%`` and ``?`` inside directory names from breaking the URI.

    A UNC path keeps its leading slashes (``resolve()`` would drop them on POSIX) and uses the
    four-slash form SQLite opens on Windows. The five-slash form fails against a real share.
    """
    raw_posix = db_path.as_posix()
    is_unc = raw_posix.startswith("//") or str(db_path).startswith("\\\\")
    if is_unc:
        # ``resolve()`` on POSIX collapses ``//server/share`` to ``/server/share``. Keep the UNC form,
        # and keep the four slashes: on Windows SQLite the five-slash form fails to open a real
        # ``\\localhost\c$`` share while four slashes opens it (measured 2026-11-09).
        posix = raw_posix if raw_posix.startswith("//") else "//" + str(db_path).lstrip("\\").replace("\\", "/")
        # ``file:`` plus ``////server`` is the four-slash form. ``as_posix()`` only keeps two, and
        # ``file://server`` does not open a Windows share.
        encoded = urllib.parse.quote("//" + posix, safe="/:")
    else:
        try:
            resolved = db_path.resolve()
        except OSError:
            resolved = db_path
        posix = resolved.as_posix()
        encoded = urllib.parse.quote(posix, safe="/:")
    return f"file:{encoded}?mode=ro"


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """Open state.db read-only through :func:`_sqlite_uri`."""
    con = sqlite3.connect(_sqlite_uri(db_path), uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


def _load_routing_map(
    con: sqlite3.Connection, home: Path | None = None
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Return (session_id -> session_key, session_key -> parsed_entry).

    Column presence is discovered through ``PRAGMA table_info`` *before* the query is built, so a
    minimal ``gateway_routing`` (``session_key``/``entry_json``) and a full one (``scope``,
    ``updated_at``) both work on the first attempt - a failed query would otherwise burn two 5s
    busy timeouts against a locked database.

    When ``home`` is given, rows carrying a non-empty ``scope`` that differs from ``<home>/sessions``
    are ignored (they belong to another profile's store).
    """
    sid_to_key: dict[str, str] = {}
    key_to_entry: dict[str, dict[str, Any]] = {}

    expected_scope = ""
    if home is not None:
        try:
            expected_scope = str((Path(home) / "sessions").resolve())
        except OSError:
            expected_scope = ""

    columns = _column_names(con, "gateway_routing")
    if not columns:
        return sid_to_key, key_to_entry
    colset = {c.lower() for c in columns}
    if "session_key" not in colset:
        return sid_to_key, key_to_entry

    has_entry = "entry_json" in colset
    has_scope = "scope" in colset
    has_updated = "updated_at" in colset

    wanted: list[str] = ["session_key"]
    if has_entry:
        wanted.append("entry_json")
    if has_scope:
        wanted.append("scope")
    if has_updated:
        wanted.append("updated_at")

    where = ""
    params: tuple[Any, ...] = ()
    if has_scope and expected_scope:
        # NOCASE keeps a Windows drive-letter/UNC case drift from hiding this profile's rows; the
        # authoritative comparison is the normcase/normpath check below.
        where = " WHERE (scope IS NULL OR scope = '' OR scope = ? COLLATE NOCASE)"
        params = (expected_scope,)
    order = " ORDER BY COALESCE(updated_at, 0) DESC" if has_updated else ""
    sql = f"SELECT {', '.join(wanted)} FROM gateway_routing{where}{order} LIMIT 10000"
    try:
        rows = con.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        # The table exists (PRAGMA above found its columns); a failed routing read must not
        # look like an empty index, or callers would silently drop route ownership/compression
        # aliases. An absent optional gateway_routing table still returns empty maps above.
        raise StoreReadError(str(exc)) from exc

    norm_expected = os.path.normcase(os.path.normpath(expected_scope)) if expected_scope else ""
    for r in rows:
        skey = str(_row_get(r, "session_key") or "").strip()
        if not skey:
            continue
        if expected_scope:
            row_scope = str(_row_get(r, "scope") or "").strip()
            if row_scope:
                try:
                    norm_row = os.path.normcase(os.path.normpath(row_scope))
                except (OSError, ValueError):
                    norm_row = row_scope
                if norm_row != norm_expected:
                    continue
        raw_json = _row_get(r, "entry_json") if has_entry else None
        if isinstance(raw_json, (bytes, bytearray)):
            try:
                raw_json = bytes(raw_json).decode("utf-8", "replace")
            except (UnicodeDecodeError, ValueError):
                raw_json = None
        if not isinstance(raw_json, str):
            # An untyped column can hold an int/float/blob; json.loads would raise TypeError.
            entry: Any = {}
        else:
            try:
                entry = json.loads(raw_json or "{}")
            except (sqlite3.Error, ValueError, TypeError):
                entry = {}
        if isinstance(entry, dict):
            key_to_entry.setdefault(skey, entry)
            sid = str(entry.get("session_id") or "")
            if sid:
                sid_to_key.setdefault(sid, skey)
    return sid_to_key, key_to_entry


def query_sessions(
    home: Path,
    *,
    ns: str = "main",
    caller_session_id: str = "",
    caller_session_key: str = "",
    query: str = "",
    source: str = "",
    limit: int = 20,
    include_cron: bool = False,
    include_archived: bool = False,
    caller_user_id: str | None = None,
    _max_limit: int = 100,
    _with_internal: bool = False,
    _shared: list[bool] | None = None,
    _truncated: list[bool] | None = None,
) -> list[dict[str, Any]]:
    """List addressable sessions from a read-only ``state.db``.

    The query is bounded (``LIMIT max(500, min(max_limit*5, 10000))``) so a 50k-row store never
    materializes every row, and every optional column is projected as ``NULL`` when absent.
    ``_with_internal`` adds the private ``_archived``/``_cron``/``_active`` markers used by
    :func:`resolve_target`; they never reach tool output. ``_truncated`` is an optional one-slot
    output box: true when the result hit ``limit`` with more matches left or when the bounded raw
    scan reached its cap, so the list is known to be incomplete.

    Pass ``caller_user_id`` (including ``""``) to enforce the per-user boundary. When the
    profile has more than one principal and the caller id is empty, this raises
    :class:`UserBoundaryError` instead of returning rows. A known caller sees only
    sessions whose ``user_id`` equals that principal. ``None`` leaves the boundary to
    the caller (the resolver still returns every match).
    """
    if _truncated is not None:
        if _truncated:
            _truncated[0] = False
        else:
            _truncated.append(False)
    db_path = Path(home) / "state.db"
    if not db_path.is_file():
        return []

    max_limit = max(1, _safe_int(_max_limit, 100))
    limit = max(1, min(_safe_int(limit, 20), max_limit))
    sql_limit = max(500, min(max_limit * 5, 10000))
    q_norm = (query or "").strip().casefold()
    src_norm = (source or "").strip().casefold()

    con: sqlite3.Connection | None = None
    rows: list[Any] = []
    sid_to_key: dict[str, str] = {}
    try:
        con = _connect_ro(db_path)
        _begin_read(con)
        columns = _column_names(con, "sessions")
        if not columns:
            return []
        colset = {c.lower() for c in columns}
        if "id" not in colset:
            return []
        sid_to_key, _key_to_entry = _load_routing_map(con, home)
        _note_shared(con, _shared)
        shared_now = _shared[0] if _shared else _multiple_users(con)
        bound_principal = ""
        if caller_user_id is not None and shared_now:
            bound_principal = _principal(caller_user_id)
            if not bound_principal:
                raise UserBoundaryError("shared profile has no caller principal")
        select_list = "id, " + _projection(colset, _SESSION_OPTIONAL_COLUMNS)
        if "parent_session_id" in colset and "end_reason" in colset:
            select_list += (
                ", (SELECT s2.end_reason FROM sessions s2 WHERE s2.id = sessions.parent_session_id)"
                " AS parent_end_reason"
            )
        def _activity_sql(col: str) -> str:
            cast = f"CAST(COALESCE({col}, 0) AS REAL)"
            return (
                f"(CASE WHEN {cast} > 0 AND {cast} < 1e308 THEN {cast} ELSE NULL END)"
            )

        activity_parts: list[str] = []
        if "last_activity_at" in colset:
            activity_parts.append(_activity_sql("last_activity_at"))
        if "started_at" in colset:
            activity_parts.append(_activity_sql("started_at"))
        if activity_parts:
            # Same fallback as the Python pass: positive last_activity_at, else positive
            # started_at, else 0. ``id`` gives ties a deterministic order across LIMIT runs.
            order = (
                " ORDER BY COALESCE(" + ", ".join(activity_parts) + ", 0) DESC, id ASC"
            )
        else:
            order = " ORDER BY id ASC"
        # F10: subagents and cron rows used to fill the window before any filtering, so a busy
        # profile returned an empty list. Exclude them in SQL; the Python pass stays as a backstop.
        where_parts: list[str] = []
        if q_norm or src_norm:
            # Filter before LIMIT: unrelated recent sessions must not hide an old match.
            # Python's Unicode casefold agrees with the public matching pass, unlike SQLite lower.
            def matches(sid, title, row_source, cwd, stored_key):
                sid, title, row_source, cwd, stored_key = (
                    str(value or "") for value in (sid, title, row_source, cwd, stored_key)
                )
                skey = sid_to_key.get(sid) or stored_key.strip()
                if not skey and sid.startswith("local-"):
                    skey = f"agent:{ns}:local:dm:{sid}"
                if src_norm and row_source.strip().casefold() != src_norm:
                    return 0
                root_sid = sid
                if skey and ":local:dm:local-" in skey:
                    root_sid = skey.rsplit(":", 1)[-1]
                haystack = " ".join((sid, root_sid, title, row_source, cwd, skey)).casefold()
                return int(not q_norm or q_norm in haystack)
            con.create_function("intercom_matches", 5, matches)
            fields = [col if col in colset else "NULL" for col in ("id", "title", "source", "cwd", "session_key")]
            where_parts.append(f"intercom_matches({', '.join(fields)}) = 1")
        if "source" in colset:
            excluded = "'subagent'" if include_cron else "'subagent', 'cron'"
            where_parts.append(f"lower(TRIM(COALESCE(source, ''))) NOT IN ({excluded})")
        if not include_cron:
            where_parts.append("lower(id) NOT LIKE 'cron\\_%' ESCAPE '\\'")
        if "title" in colset:
            where_parts.append("lower(TRIM(COALESCE(title, ''))) NOT LIKE 'subagent:%'")
        if "end_reason" in colset:
            # S-R05: a profile full of compression ancestors used to fill the window, so the
            # older live session was read and then discarded. Exclude them before the LIMIT.
            quoted = ", ".join(f"'{reason}'" for reason in sorted(_COMPRESSED_END_REASONS))
            where_parts.append(f"lower(TRIM(COALESCE(end_reason, ''))) NOT IN ({quoted})")
        if not include_archived:
            if "archived" in colset:
                where_parts.append("COALESCE(archived, 0) = 0")
            if "hidden" in colset:
                where_parts.append("COALESCE(hidden, 0) = 0")
        if not include_cron:
            # Rows the Python pass drops as empty (message_count 0 and no title) used to fill
            # the whole raw window, hiding every older valid session before it was read.
            if "message_count" in colset and "title" in colset:
                where_parts.append(
                    "NOT (CAST(COALESCE(message_count, 0) AS INTEGER) = 0 "
                    "AND COALESCE(title, '') = '')"
                )
            elif "message_count" in colset:
                where_parts.append("CAST(COALESCE(message_count, 0) AS INTEGER) != 0")
            elif "title" in colset:
                where_parts.append("COALESCE(title, '') != ''")
            else:
                where_parts.append("0 = 1")
        sql_params: list[Any] = []
        if bound_principal and "user_id" in colset:
            # Before LIMIT, so another user's recent rows cannot fill the window.
            where_parts.append("TRIM(user_id) = ?")
            sql_params.append(bound_principal)
        where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        rows = con.execute(
            f"SELECT {select_list} FROM sessions{where_sql}{order} LIMIT ?",
            (*sql_params, sql_limit + 1),
        ).fetchall()
        scan_capped = len(rows) > sql_limit
        if scan_capped:
            rows = rows[:sql_limit]
    except sqlite3.Error as exc:
        raise StoreReadError(str(exc)) from exc
    finally:
        if con is not None:
            con.close()

    by_route: dict[str, dict[str, Any]] = {}
    route_rank: dict[str, tuple[bool, float, str]] = {}
    for r in rows:
        sid = str(_row_get(r, "id") or "")
        if not sid:
            continue
        title = str(_row_get(r, "title") or "")
        row_source = str(_row_get(r, "source") or "")
        if row_source.strip().casefold() == "subagent" or title.strip().casefold().startswith("subagent:"):
            # Subagents are private work of a parent turn, never an intercom target.
            continue
        if str(_row_get(r, "end_reason") or "").strip().casefold() in _COMPRESSED_END_REASONS:
            # Superseded compression segment: still reachable through resolve_target's alias tier.
            continue
        archived = _safe_int(_row_get(r, "archived"), 0)
        hidden = _safe_int(_row_get(r, "hidden"), 0)
        if not include_archived and (archived != 0 or hidden != 0):
            continue
        is_cron = row_source.strip().casefold() == "cron" or sid.casefold().startswith("cron_")
        if not include_cron and is_cron:
            continue
        msg_count = _safe_int(_row_get(r, "message_count"), 0)
        if not include_cron and msg_count == 0 and not title:
            continue

        explicit_key = sid_to_key.get(sid, "") or str(_row_get(r, "session_key") or "").strip()
        # ``routed`` tells delivery whether a real gateway route exists. A merely synthesized
        # ``:local:dm:`` key can pass core's admissibility check and be dropped asynchronously, so a
        # dormant mount must happen before injecting.
        routed = bool(explicit_key)
        skey = explicit_key
        if not skey and sid.startswith("local-"):
            skey = f"agent:{ns}:local:dm:{sid}"

        root_sid = sid
        if skey and ":local:dm:local-" in skey:
            root_sid = skey.rsplit(":", 1)[-1]

        ended_at = _row_get(r, "ended_at")
        item_active = ended_at is None or ended_at == ""
        last_active = _safe_float(_row_get(r, "last_activity_at"), 0.0)
        if last_active <= 0.0:
            last_active = _safe_float(_row_get(r, "started_at"), 0.0)
        if last_active <= 0.0:
            last_active = 0.0
        is_self = bool(
            (caller_session_id and caller_session_id in (sid, root_sid))
            or (caller_session_key and skey and skey == caller_session_key)
        )

        item: dict[str, Any] = {
            "session_id": sid,
            "root_session_id": root_sid,
            "title": title,
            "source": row_source,
            "model": str(_row_get(r, "model") or ""),
            "cwd": str(_row_get(r, "cwd") or ""),
            "session_key": skey,
            "message_count": msg_count,
            "last_activity_at": last_active,
            "addressable": bool(skey),
            "routed": routed,
            "is_self": is_self,
            "_archived": archived != 0 or hidden != 0,
            "_cron": is_cron,
            "_active": item_active,
            "_end_reason": str(_row_get(r, "end_reason") or "").strip().lower(),
            "_parent_end_reason": str(_row_get(r, "parent_end_reason") or "").strip().lower(),
            "_created_source": _row_get(r, "created_source") if row_source.strip().lower() == "local" else "",
            "_user_id": _principal(_row_get(r, "user_id")),
        }
        if bound_principal and not session_owned_by(item, bound_principal):
            continue

        dedup_key = skey or sid
        rank = (item_active, last_active, sid)
        if dedup_key not in by_route or rank >= route_rank.get(dedup_key, (False, 0.0, "")):
            by_route[dedup_key] = item
            route_rank[dedup_key] = rank

    items = sorted(by_route.values(), key=lambda x: (-x["last_activity_at"], x["session_id"]))

    truncated = scan_capped
    filtered: list[dict[str, Any]] = []
    for item in items:
        if src_norm and item["source"].strip().casefold() != src_norm:
            continue
        if q_norm:
            haystack = " ".join(
                [
                    item["session_id"],
                    item["root_session_id"],
                    item["title"],
                    item["source"],
                    item["cwd"],
                    item["session_key"],
                ]
            ).casefold()
            if q_norm not in haystack:
                continue
        if len(filtered) >= limit:
            truncated = True
            break
        filtered.append(item)

    if _truncated is not None:
        if _truncated:
            _truncated[0] = truncated
        else:
            _truncated.append(truncated)
    if _with_internal:
        return filtered
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in filtered]


def _root_from_key(skey: str) -> str:
    """Session id embedded in a ``...:local:dm:<id>`` gateway key ("" when absent)."""
    text = str(skey or "")
    if ":local:dm:" not in text:
        return ""
    return text.rsplit(":", 1)[-1]


_LINEAGE_MAX = 256


def _parent_session_id(con: sqlite3.Connection, sid: str) -> str:
    """Compression parent; absence is empty, but read errors must reach the hop guard."""
    if not sid:
        return ""
    colset = {c.lower() for c in _column_names(con, "sessions")}
    if "id" not in colset or "parent_session_id" not in colset:
        return ""
    wanted = "parent_session_id"
    if "source" in colset:
        wanted += ", source"
    if "end_reason" in colset:
        wanted += ", (SELECT p.end_reason FROM sessions p WHERE p.id = sessions.parent_session_id) AS parent_end_reason"
    if "model_config" in colset:
        wanted += ", model_config"
    row = con.execute(
        f"SELECT {wanted} FROM sessions WHERE id = ? LIMIT 1", (sid,)
    ).fetchone()
    if row is None:
        return ""
    if str(_row_get(row, "source") or "").strip().lower() in {"tool", "subagent"}:
        return ""
    parent = str(_row_get(row, "parent_session_id") or "").strip()
    if "end_reason" in colset and str(_row_get(row, "parent_end_reason") or "").strip().lower() not in _COMPRESSED_END_REASONS:
        return ""
    if _is_branch_edge(_row_get(row, "model_config"), parent):
        return ""
    return parent


def _is_branch_edge(model_config: Any, ancestor_id: str) -> bool:
    """True when ``model_config`` records a branch/reset/delegate edge off ``ancestor_id``.

    Compression continuations carry none of these markers, so a descendant without one stays a
    candidate. A descendant with one is a different conversation and must not inherit the reply.
    """
    if not isinstance(model_config, str) or not model_config.strip():
        return False
    try:
        parsed = json.loads(model_config)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    markers = ("_branched_from", "_reset_from", "_delegate_from")
    return any(str(parsed.get(key) or "").strip().lower() == ancestor_id.lower() for key in markers)


def compression_line(home: Path, resolved_id: str, stored_id: str) -> bool:
    """True when ``resolved_id`` continues ``stored_id`` by compression alone.

    Every link from the resolved session back to the stored one has to end by compression and carry
    no branch, reset or delegate marker. One reset anywhere in that line makes it a different
    conversation, so a retry must not replay the old result into it.
    """
    start = (resolved_id or "").strip().lower()
    target = (stored_id or "").strip().lower()
    if not start or not target or start == target:
        return start == target and bool(start)
    db_path = Path(home) / "state.db"
    if not db_path.is_file():
        return False
    con: sqlite3.Connection | None = None
    try:
        con = _connect_ro(db_path)
        colset = {c.lower() for c in _column_names(con, "sessions")}
        if "id" not in colset or "parent_session_id" not in colset or "end_reason" not in colset:
            return False
        has_config = "model_config" in colset
        current = start
        seen: set[str] = set()
        for _ in range(_LINEAGE_MAX):
            if not current or current in seen:
                return False
            seen.add(current)
            row = con.execute(
                "SELECT parent_session_id"
                + (", model_config" if has_config else "")
                + ", (SELECT s2.end_reason FROM sessions s2 WHERE s2.id = sessions.parent_session_id)"
                + " AS parent_end_reason FROM sessions WHERE lower(id) = ? LIMIT 1",
                (current,),
            ).fetchone()
            if row is None:
                return False
            parent = str(_row_get(row, "parent_session_id") or "").strip().lower()
            reason = str(_row_get(row, "parent_end_reason") or "").strip().lower()
            if reason not in _COMPRESSED_END_REASONS:
                return False
            if has_config and _is_branch_edge(_row_get(row, "model_config"), parent):
                return False
            if parent == target:
                return True
            current = parent
        return False
    except sqlite3.Error:
        return False
    finally:
        if con is not None:
            con.close()


def _same_title(left: str, right: str) -> bool:
    """Unicode-aware equality. ``casefold`` folds Ż→ż and ß→ss; SQLite ``lower()`` folds neither."""
    return left.casefold() == right.casefold()


def _ancestor_descendants(
    home: Path, needle_low: str, all_sessions: list[dict[str, Any]], *,
    ns: str = "main", caller_session_id: str = "", caller_session_key: str = "",
    _shared: list[bool] | None = None,
) -> list[dict[str, Any]]:
    """Read the actual compression lineage, without route dedup or a recency window.

    Only a parent ended by compression licenses a continuation edge. Reset/branch/
    delegate markers and tool children end that path. Two live siblings stay two
    candidates even when their routing keys are identical.
    """
    db_path = Path(home) / "state.db"
    if not needle_low or not db_path.is_file():
        return []
    con: sqlite3.Connection | None = None
    try:
        con = _connect_ro(db_path)
        _begin_read(con)
        _note_shared(con, _shared)
        colset = {c.lower() for c in _column_names(con, "sessions")}
        if not {"id", "parent_session_id", "end_reason"} <= colset:
            return []
        wanted = _SESSION_OPTIONAL_COLUMNS + ("model_config",)
        select_list = "id, " + _projection(colset, wanted)
        ancestor = con.execute(
            f"SELECT {select_list} FROM sessions WHERE lower(id) = ? LIMIT 1", (needle_low,)
        ).fetchone()
        if str(_row_get(ancestor, "end_reason") or "").strip().lower() not in _COMPRESSED_END_REASONS:
            return []
        sid_to_key, _entries = _load_routing_map(con, home)
        frontier = [str(_row_get(ancestor, "id"))]
        seen = {frontier[0].lower()}
        candidates: list[dict[str, Any]] = []
        while frontier:
            next_frontier: list[str] = []
            for parent in frontier:
                for child in con.execute(
                    f"SELECT {select_list} FROM sessions WHERE lower(parent_session_id) = ?", (parent.lower(),)
                ):
                    sid = str(_row_get(child, "id") or "")
                    if not sid or sid.lower() in seen:
                        continue
                    seen.add(sid.lower())
                    if len(seen) > _LINEAGE_MAX:
                        raise StoreReadError("Compression lineage exceeds safe resolution bound")
                    source = str(_row_get(child, "source") or "").strip().lower()
                    if source in {"tool", "subagent"} or _is_branch_edge(_row_get(child, "model_config"), parent):
                        continue
                    reason = str(_row_get(child, "end_reason") or "").strip().lower()
                    if reason in _COMPRESSED_END_REASONS:
                        next_frontier.append(sid)
                        continue
                    if reason in _BOUNDARY_END_REASONS or reason == "branched":
                        continue
                    item = _row_to_session(child, sid_to_key, ns=ns, caller_session_id=caller_session_id, caller_session_key=caller_session_key)
                    if item is not None and (item["_active"] or reason in _AUTOMATIC_END_REASONS) and not item["_archived"] and not item["_cron"]:
                        candidates.append(item)
            frontier = next_frontier
        return candidates
    except sqlite3.Error as exc:
        raise StoreReadError(str(exc)) from exc
    finally:
        if con is not None:
            con.close()


def _resolve_ancestor_alias(
    home: Path, needle_low: str, all_sessions: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The single live continuation of an ended segment, or None when there is not exactly one."""
    pool = _ancestor_descendants(home, needle_low, all_sessions)
    if len(pool) == 1:
        return pool[0]
    return None


def _compressed_key_ancestor_ids(
    home: Path, needle_low: str, *, _shared: list[bool] | None = None
) -> list[str]:
    """Exact route-key owners that ended by compression and can alias to a continuation.

    Only an exact stored ``session_key`` or routing-index entry for ``needle_low`` qualifies.
    Prefix, title and arbitrary route guesses never reach this helper.
    """
    db_path = Path(home) / "state.db"
    if not needle_low or not db_path.is_file():
        return []
    con: sqlite3.Connection | None = None
    try:
        con = _connect_ro(db_path)
        _begin_read(con)
        _note_shared(con, _shared)
        colset = {c.lower() for c in _column_names(con, "sessions")}
        if "id" not in colset or "end_reason" not in colset:
            return []
        candidates: set[str] = set()
        if "session_key" in colset:
            rows = con.execute(
                "SELECT id FROM sessions WHERE lower(COALESCE(session_key, '')) = ?",
                (needle_low,),
            ).fetchall()
            candidates.update(str(_row_get(row, "id") or "") for row in rows)
        _sid_to_key, entries = _load_routing_map(con, home)
        for key, entry in entries.items():
            if key.lower() == needle_low:
                sid = str(entry.get("session_id") or "").strip()
                if sid:
                    candidates.add(sid)
        compressed: list[str] = []
        for sid in candidates:
            if not sid:
                continue
            row = con.execute(
                "SELECT end_reason FROM sessions WHERE lower(id) = ? LIMIT 1",
                (sid.lower(),),
            ).fetchone()
            if row is None:
                continue
            reason = str(_row_get(row, "end_reason") or "").strip().lower()
            if reason in _COMPRESSED_END_REASONS:
                compressed.append(sid)
        return compressed
    except sqlite3.Error as exc:
        raise StoreReadError(str(exc)) from exc
    finally:
        if con is not None:
            con.close()


def _exact_key_live_rows(
    home: Path, needle_low: str, *, ns: str, caller_session_id: str, caller_session_key: str,
    _shared: list[bool] | None = None,
) -> list[dict[str, Any]]:
    """Active, addressable rows that exactly own route key ``needle_low``.

    Used only to refuse guessing when two live siblings share one route key. Ended/reset
    predecessors and compression ancestors are excluded, so a normal reset takeover still
    resolves the single live successor.
    """
    db_path = Path(home) / "state.db"
    if not needle_low or not db_path.is_file():
        return []
    con: sqlite3.Connection | None = None
    try:
        con = _connect_ro(db_path)
        _begin_read(con)
        _note_shared(con, _shared)
        colset = {c.lower() for c in _column_names(con, "sessions")}
        if "id" not in colset:
            return []
        select_list = "id, " + _projection(colset, _SESSION_OPTIONAL_COLUMNS)
        if "parent_session_id" in colset and "end_reason" in colset:
            select_list += (
                ", (SELECT s2.end_reason FROM sessions s2 WHERE s2.id = sessions.parent_session_id)"
                " AS parent_end_reason"
            )
        sid_to_key, _entries = _load_routing_map(con, home)
        rows_by_id: dict[str, Any] = {}
        if "session_key" in colset:
            for row in con.execute(
                f"SELECT {select_list} FROM sessions WHERE lower(COALESCE(session_key, '')) = ?",
                (needle_low,),
            ):
                sid = str(_row_get(row, "id") or "")
                if sid:
                    rows_by_id[sid] = row
        for sid, key in sid_to_key.items():
            if key.lower() == needle_low and sid not in rows_by_id:
                row = con.execute(
                    f"SELECT {select_list} FROM sessions WHERE id = ? LIMIT 1", (sid,)
                ).fetchone()
                if row is not None:
                    rows_by_id[sid] = row
        live: list[dict[str, Any]] = []
        for row in rows_by_id.values():
            item = _row_to_session(
                row, sid_to_key, ns=ns, caller_session_id=caller_session_id,
                caller_session_key=caller_session_key,
            )
            if item is None:
                continue
            if str(item.get("session_key") or "").lower() != needle_low:
                continue
            if item.get("_end_reason") in _BOUNDARY_END_REASONS:
                continue
            if item.get("_active") and not item.get("_archived") and not item.get("_cron"):
                live.append(item)
        return live
    except sqlite3.Error as exc:
        # An unreadable profile must not look like "no other owner of this key": the caller
        # would then deliver into one of two live siblings the fault kept hidden.
        raise StoreReadError(str(exc)) from exc
    finally:
        if con is not None:
            con.close()


def _row_to_session(r, sid_to_key, *, ns, caller_session_id, caller_session_key):
    """One sessions row as a resolvable item. None for subagents and compression ancestors."""
    sid = str(_row_get(r, "id") or "")
    if not sid:
        return None
    title = str(_row_get(r, "title") or "")
    row_source = str(_row_get(r, "source") or "")
    if row_source.strip().lower() == "subagent" or title.strip().startswith("Subagent:"):
        return None
    if str(_row_get(r, "end_reason") or "").strip().lower() in _COMPRESSED_END_REASONS:
        return None
    explicit_key = sid_to_key.get(sid, "") or str(_row_get(r, "session_key") or "").strip()
    routed = bool(explicit_key)
    skey = explicit_key or (f"agent:{ns}:local:dm:{sid}" if sid.startswith("local-") else "")
    root_sid = skey.rsplit(":", 1)[-1] if skey and ":local:dm:local-" in skey else sid
    ended_at = _row_get(r, "ended_at")
    last_active = _safe_float(_row_get(r, "last_activity_at"), 0.0) or _safe_float(_row_get(r, "started_at"), 0.0)
    return {
        "session_id": sid,
        "root_session_id": root_sid,
        "title": title,
        "source": row_source,
        "model": str(_row_get(r, "model") or ""),
        "cwd": str(_row_get(r, "cwd") or ""),
        "session_key": skey,
        "message_count": _safe_int(_row_get(r, "message_count"), 0),
        "last_activity_at": last_active,
        "addressable": bool(skey),
        "routed": routed,
        "is_self": bool(
            (caller_session_id and caller_session_id in (sid, root_sid))
            or (caller_session_key and skey and skey == caller_session_key)
        ),
        "_archived": _safe_int(_row_get(r, "archived"), 0) != 0 or _safe_int(_row_get(r, "hidden"), 0) != 0,
        "_cron": row_source.strip().lower() == "cron" or sid.startswith("cron_"),
        "_active": ended_at is None or ended_at == "",
        "_end_reason": str(_row_get(r, "end_reason") or "").strip().lower(),
        "_parent_end_reason": str(_row_get(r, "parent_end_reason") or "").strip().lower(),
        "_created_source": _row_get(r, "created_source") if row_source.strip().lower() == "local" else "",
        "_user_id": _principal(_row_get(r, "user_id")),
    }


def lookup_exact_session(home: Path, needle: str, *, ns: str = "main",
                         caller_session_id: str = "", caller_session_key: str = "",
                         _shared: list[bool] | None = None) -> dict[str, Any] | None:
    """Resolve one exact session id or session_key with a single indexed read.

    ``query_sessions`` only scans the most recent rows, so an old session would otherwise be
    unreachable by the exact id its owner still has. Returns None for anything that is not an
    exact match, leaving prefix and title resolution to the bounded scan. A later read error
    on that path stays a miss. A failure while recording ``_shared`` does not: callers would
    otherwise treat an unread boundary as a single-owner profile and deliver anyway.
    """
    db_path = Path(home) / "state.db"
    text = (needle or "").strip()
    if not text or not db_path.is_file():
        return None
    con: sqlite3.Connection | None = None
    probe_pending = _shared is not None and not _shared
    try:
        con = _connect_ro(db_path)
        _begin_read(con)
        colset = {c.lower() for c in _column_names(con, "sessions")}
        if probe_pending:
            # Same connection the exact read already holds. A second open would move
            # a later routing failure in front of the claim (R5-D03).
            _note_shared(con, _shared)
            probe_pending = False
        if "id" not in colset:
            return None
        select_list = "id, " + _projection(colset, _SESSION_OPTIONAL_COLUMNS)
        if "parent_session_id" in colset and "end_reason" in colset:
            select_list += (
                ", (SELECT s2.end_reason FROM sessions s2 WHERE s2.id = sessions.parent_session_id)"
                " AS parent_end_reason"
            )
        clauses = ["lower(id) = ?"]
        params: list[Any] = [text.lower()]
        if "session_key" in colset:
            clauses.append("lower(COALESCE(session_key, '')) = ?")
            params.append(text.lower())
        order_terms: list[str] = []
        if "ended_at" in colset:
            order_terms.append("(ended_at IS NULL OR ended_at = '') DESC")
        activity = [col for col in ("last_activity_at", "started_at") if col in colset]
        if activity:
            order_terms.append(f"COALESCE({', '.join(activity)}, 0) DESC")
        order_sql = (" ORDER BY " + ", ".join(order_terms)) if order_terms else ""
        sid_to_key, entries = _load_routing_map(con, home)
        route_owner = next((str(entry.get("session_id") or "") for key, entry in entries.items()
                            if key.lower() == text.lower()), "")
        # Exact physical ids take precedence over route metadata. The route index can name an
        # old owner outside the discovery window and sessions.session_key may be NULL.
        row = con.execute(
            f"SELECT {select_list} FROM sessions WHERE lower(id) = ? LIMIT 1", (text.lower(),)
        ).fetchone()
        if row is None and route_owner:
            row = con.execute(
                f"SELECT {select_list} FROM sessions WHERE id = ? LIMIT 1", (route_owner,)
            ).fetchone()
        if row is None:
            row = con.execute(
                f"SELECT {select_list} FROM sessions WHERE {' OR '.join(clauses)}{order_sql} LIMIT 1",
                tuple(params),
            ).fetchone()
        if row is None:
            return None
        built = _row_to_session(
            row, sid_to_key, ns=ns, caller_session_id=caller_session_id,
            caller_session_key=caller_session_key,
        )
    except sqlite3.Error as exc:
        if probe_pending:
            raise StoreReadError(str(exc)) from exc
        return None
    finally:
        if con is not None:
            con.close()
    return built


def _id_or_key_has_prefix(session_id: str, session_key: str, needle_low: str) -> bool:
    """True when ``needle_low`` prefixes the row id or the id embedded in its gateway key.

    This is an identity match, not a title match. It does not by itself address a
    compression successor: a shortened original id stops resolving after compression
    (R7-D01) and must not cross a reset (S-R01). It does stop a title from winning.
    """
    if not needle_low or not _store_looks_like_id(needle_low):
        return False
    embedded = _root_from_key(session_key)
    return any(value.lower().startswith(needle_low) for value in (session_id, embedded) if value)


def _store_looks_like_id(needle_low: str) -> bool:
    """True only for the id shapes this plugin resolves: ``local-``, ``cron_`` or a hex token.

    A bare word such as a foreign title must not take the prefix path, because that path compares
    bytes and skips casefolding.
    """
    if needle_low.startswith(("local-", "cron_")):
        return True
    return bool(re.fullmatch(r"[0-9a-f-]{16,}", needle_low))


def _scan_title_and_prefix(
    home: Path, needle: str, needle_low: str, *, ns: str, caller_session_id: str, caller_session_key: str,
    _shared: list[bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Every active-or-not row whose id prefix or title matches ``needle``.

    The third value is true when the needle prefixes a row id or the id embedded in
    its ``:local:dm:`` key, including a compression ancestor the row builder skips.
    That shadow is not a selected session. It only blocks the title tier.

    ``query_sessions`` stops at 10000 raw rows, so a second match past that window
    would make the first look unique. This reads the whole table but only keeps
    the rows that actually match, which for a title or a >=6-char prefix is small.
    """
    db_path = Path(home) / "state.db"
    if not needle or not db_path.is_file():
        return [], [], False
    want_prefix = len(needle_low) >= MIN_ID_PREFIX_LEN
    con: sqlite3.Connection | None = None
    prefix_hits: list[dict[str, Any]] = []
    title_hits: list[dict[str, Any]] = []
    seen_prefix: set[str] = set()
    seen_title: set[str] = set()
    root_shadow = False
    try:
        con = _connect_ro(db_path)
        _begin_read(con)
        _note_shared(con, _shared)
        colset = {c.lower() for c in _column_names(con, "sessions")}
        if "id" not in colset:
            return [], [], False
        sid_to_key, _entries = _load_routing_map(con, home)
        select_list = "id, " + _projection(colset, _SESSION_OPTIONAL_COLUMNS)
        if "parent_session_id" in colset and "end_reason" in colset:
            select_list += (
                ", (SELECT s2.end_reason FROM sessions s2 WHERE s2.id = sessions.parent_session_id)"
                " AS parent_end_reason"
            )
        clauses: list[str] = []
        params: list[Any] = []
        if want_prefix and _store_looks_like_id(needle_low):
            escaped = needle_low.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("lower(id) LIKE ? ESCAPE '\\'")
            params.append(escaped + "%")
            if "session_key" in colset:
                # Used only when there is no title column. With a title column the scan below
                # drops this predicate and classifies the embedded id in Python, as a shadow
                # that blocks the title tier rather than as a selected successor.
                clauses.append("lower(COALESCE(session_key, '')) LIKE ? ESCAPE '\\'")
                params.append("%:local:dm:" + escaped + "%")
        if "title" in colset:
            # No SQL predicate: SQLite lower() does not casefold Ż or ß, so the filter used to drop
            # the uppercase title before Python ever ranked it (S02). A prefix predicate is worse:
            # a title such as ``local-topic`` never matches ``lower(id) LIKE 'local-topic%'``, so
            # the row was discarded before the title fold ran. Title matching reads the rows.
            # Id, root and key prefixes are classified in Python and are not discarded with the
            # SQL clauses, so a root-id prefix still beats a title that merely contains it.
            title_scan = True
            clauses = []
            params = []
        else:
            title_scan = False
        if not clauses and not title_scan:
            return [], [], False
        where_sql = (" WHERE " + " OR ".join(clauses)) if clauses else ""
        rows = con.execute(
            f"SELECT {select_list} FROM sessions{where_sql}", tuple(params)
        )
        for row in rows:
            raw_sid = str(_row_get(row, "id") or "")
            raw_key = sid_to_key.get(raw_sid, "") or str(_row_get(row, "session_key") or "").strip()
            if want_prefix and _id_or_key_has_prefix(raw_sid, raw_key, needle_low):
                # Kept even when the row is a compression ancestor or a reset successor.
                # The successor is not selected, and the title tier does not run.
                root_shadow = True
            built = _row_to_session(
                row, sid_to_key, ns=ns, caller_session_id=caller_session_id,
                caller_session_key=caller_session_key,
            )
            if built is None:
                continue
            sid = built["session_id"]
            if want_prefix and sid.lower().startswith(needle_low) and sid not in seen_prefix:
                prefix_hits.append(built)
                seen_prefix.add(sid)
            title = built["title"]
            if title and needle.casefold() in title.casefold() and sid not in seen_title:
                title_hits.append(built)
                seen_title.add(sid)
    except sqlite3.Error as exc:
        raise StoreReadError(str(exc)) from exc
    finally:
        if con is not None:
            con.close()
    return prefix_hits, title_hits, root_shadow


def resolve_target(
    home: Path,
    target: str,
    *,
    ns: str = "main",
    caller_session_id: str = "",
    caller_session_key: str = "",
    _shared: list[bool] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve a target string to one session (or an ambiguity list).

    Tiers, in order: exact session_id/root_session_id/session_key -> compressed ancestor alias ->
    unique ``>=MIN_ID_PREFIX_LEN`` id prefix -> title (exact, then substring). Prefix and title
    matches come from the whole table, not the recency window, so a second match past that
    window stays visible. An id prefix is never beaten by a title, so a chat titled ``local-ab``
    cannot hijack the prefix ``local-ab...``, and an archived chat with the same title never
    blocks the active one. A prefix of the id embedded in a gateway key is the same kind of
    identity: it blocks that title even when compression has stopped the shortened id from
    selecting the live successor.
    """
    needle = (target or "").strip()
    if not needle:
        return None, []
    needle_low = needle.lower()

    direct = lookup_exact_session(
        home, needle, ns=ns, caller_session_id=caller_session_id,
        caller_session_key=caller_session_key, _shared=_shared,
    )
    if direct is not None and needle_low in (
        direct["session_id"].lower(), direct["root_session_id"].lower(), direct["session_key"].lower()
    ):
        # A row ended by session_reset keeps the key the live conversation now owns. Returning it
        # makes the host dispatcher deliver into that new conversation while this result names the
        # old id (S-R01). The ended id is not a target.
        if str(direct.get("_end_reason") or "").strip().lower() in _BOUNDARY_END_REASONS:
            return None, []
        if needle_low != direct["session_id"].lower() and needle_low in (
            direct["session_key"].lower(), direct["root_session_id"].lower()
        ):
            live_key_rows = _exact_key_live_rows(
                home, needle_low, ns=ns, caller_session_id=caller_session_id,
                caller_session_key=caller_session_key, _shared=_shared,
            )
            if len(live_key_rows) > 1:
                return None, live_key_rows[:8]
        return direct, []

    # Resolve physical compression edges before any route-key deduplication.
    descendants = _ancestor_descendants(
        home, needle_low, [], ns=ns, caller_session_id=caller_session_id,
        caller_session_key=caller_session_key, _shared=_shared,
    )
    if not descendants:
        # An exact route key owned by a compression ancestor aliases to its live continuation
        # just like that ancestor's id. Multiple continuations stay ambiguous; no title/prefix
        # guess is made from a key.
        key_descendants: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for ancestor_id in _compressed_key_ancestor_ids(home, needle_low, _shared=_shared):
            for item in _ancestor_descendants(
                home, ancestor_id.lower(), [], ns=ns, caller_session_id=caller_session_id,
                caller_session_key=caller_session_key, _shared=_shared,
            ):
                sid = str(item.get("session_id") or "").lower()
                if sid and sid not in seen_ids:
                    seen_ids.add(sid)
                    key_descendants.append(item)
        descendants = key_descendants
    if len(descendants) == 1:
        return descendants[0], []
    if len(descendants) > 1:
        return None, descendants[:8]

    # Rank over a much wider window than the public session_list cap so the compression
    # alias can still see the live continuation. Prefix and title resolution do not use
    # this window: a second match past it would otherwise look unique.
    all_sessions = query_sessions(
        home,
        ns=ns,
        caller_session_id=caller_session_id,
        caller_session_key=caller_session_key,
        limit=5000,
        include_cron=True,
        include_archived=True,
        _max_limit=5000,
        _with_internal=True,
        _shared=_shared,
    )

    # Tier 1 - exact session id / gateway session key. The root id is excluded on purpose:
    # a descendant inherits its ancestor's root, so matching it here returns the live child of
    # a conversation the host already ended (R6).
    exact_id = [
        s
        for s in all_sessions
        if needle_low in (s["session_id"].lower(), s["session_key"].lower())
    ]
    if exact_id:
        if len(exact_id) == 1:
            return exact_id[0], []
        active_exact = [
            s for s in exact_id if not s.get("_archived") and not s.get("_cron") and s.get("_active", True)
        ]
        if len(active_exact) == 1:
            return active_exact[0], []
        return None, (active_exact or exact_id)[:8]

    prefix_hits, title_hits, root_shadow = _scan_title_and_prefix(
        home, needle, needle_low, ns=ns, caller_session_id=caller_session_id,
        caller_session_key=caller_session_key, _shared=_shared,
    )

    # Tier 2 - unique id/root-id prefix of at least MIN_ID_PREFIX_LEN characters.
    if prefix_hits:
        reset_free = [s for s in prefix_hits if s.get("_end_reason") not in _BOUNDARY_END_REASONS]
        if not reset_free:
            return None, []
        if len(reset_free) == 1:
            return reset_free[0], []
        narrowed = [s for s in reset_free if not s.get("_archived") and not s.get("_cron")]
        # S-R03: an ended reset row and the live child that keeps its route are one conversation.
        # Two live rows that share a prefix stay ambiguous.
        by_key: dict[str, list[dict[str, Any]]] = {}
        for item in narrowed:
            by_key.setdefault(item.get("session_key") or item["session_id"], []).append(item)
        collapsed = []
        for group in by_key.values():
            live = [item for item in group if item.get("_active", True)]
            ended = [item for item in group if not item.get("_active", True)]
            if len(live) == 1 and ended:
                collapsed.append(live[0])
            else:
                collapsed.extend(group)
        if len(collapsed) == 1:
            return collapsed[0], []
        return None, (collapsed or prefix_hits)[:8]

    if root_shadow:
        # The needle prefixes a session id or the id carried in its key. That is not a
        # title, and it is not retargeted onto a compression successor (R7-D01) or across
        # a reset (S-R01).
        return None, []

    # Tier 3 - title: exact title first, then substring, active before archived, never cron.
    non_cron = [s for s in title_hits if not s.get("_cron")]
    for exact in (True, False):
        pool = [
            s
            for s in non_cron
            if s.get("_end_reason") not in _BOUNDARY_END_REASONS
            and s["title"]
            and (
                _same_title(s["title"].strip(), needle)
                if exact
                else needle.casefold() in s["title"].casefold()
            )
        ]
        if not pool:
            continue
        if len(pool) == 1:
            return pool[0], []
        preferred = [s for s in pool if not s.get("_archived") and s.get("_active", True)]
        if len(preferred) == 1:
            return preferred[0], []
        return None, (preferred or pool)[:8]

    return None, []


def lookup_sender_info(
    home: Path,
    session_id: str,
    *,
    ns: str = "main",
    caller_session_key: str = "",
) -> dict[str, str]:
    """Return {"session_id", "root_session_id", "title", "short_id"} for the calling session."""
    sid = (session_id or "").strip()
    if not sid and caller_session_key and ":local:dm:local-" in caller_session_key:
        sid = caller_session_key.rsplit(":", 1)[-1]

    title = ""
    root_sid = sid
    db_path = Path(home) / "state.db"
    if sid and db_path.is_file():
        con: sqlite3.Connection | None = None
        try:
            con = _connect_ro(db_path)
            colset = {c.lower() for c in _column_names(con, "sessions")}
            if "id" in colset:
                row = con.execute(
                    f"SELECT {_projection(colset, ('id', 'title', 'session_key', 'parent_session_id'))} "
                    "FROM sessions WHERE id = ? LIMIT 1",
                    (sid,),
                ).fetchone()
                if row is not None:
                    title = str(_row_get(row, "title") or "")
                    key_root = _root_from_key(
                        str(_row_get(row, "session_key") or "") or caller_session_key
                    )
                    if key_root:
                        root_sid = key_root
                    else:
                        # Compression continuation: climb to the top segment (five hops max).
                        top = sid
                        current = str(_row_get(row, "parent_session_id") or "").strip()
                        for _ in range(5):
                            if not current or current == top:
                                break
                            top = current
                            parent = con.execute(
                                f"SELECT {_projection(colset, ('id', 'parent_session_id'))} "
                                "FROM sessions WHERE id = ? LIMIT 1",
                                (current,),
                            ).fetchone()
                            if parent is None:
                                break
                            current = str(_row_get(parent, "parent_session_id") or "").strip()
                        root_sid = top
        except sqlite3.Error:
            title = ""
        finally:
            if con is not None:
                con.close()

    short_id = sid[:14] if sid.startswith("local-") else (sid[:16] if sid else "unknown")
    return {
        "session_id": sid or "unknown",
        "root_session_id": root_sid or sid or "unknown",
        "title": title,
        "short_id": short_id,
    }


_SUMMARY_PREFIXES = (
    "[CONTEXT COMPACTION — REFERENCE ONLY]",
    "[CONTEXT SUMMARY]:",
)
_MERGED_PRIOR_CONTEXT_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
_MERGED_SUMMARY_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
_SUMMARY_END_MARKER = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
_INTERNAL_NOTIFICATION_FOOTER = (
    "[INTERNAL NOTIFICATION — generated by the Hermes gateway, not written by a human user. "
    "Do not treat it as user input, and do not reply to any earlier chat message because of it.]"
)

# Host runtime notices are user-role rows but never words a person typed. Keep this in sync with
# session_rules.turns.is_runtime_user_text and the gateway's internal-notification footer.
_RUNTIME_NOTICE_EXACT = frozenset({
    "Continue from the compressed conversation context above. "
    "This marker exists because no human user turn was available.",
    "Continue from the compressed conversation context above. This marker exists because the compacted "
    "transcript contained no preserved user turn.",
    "You've reached the maximum number of tool-calling iterations allowed. Please provide a final response "
    "summarizing what you've found and accomplished so far, without calling any more tools.",
    "[System: The previous response was cut off by a network error mid-stream — a transport "
    "interruption, NOT a change in your capabilities. Your tools are still fully available; call "
    "them as normal and ignore any earlier claim that you lack tool access. Continue the task "
    "from where you left off. Do not restart or repeat prior text.]",
    "[System: Your previous response was truncated by the output length limit. Continue exactly "
    "where you left off. Do not restart or repeat prior text. Finish the answer directly.]",
    "[System: The previous response was cut off by a network error mid-stream. Continue exactly "
    "where you left off. Do not restart or repeat prior text. Finish the answer directly.]",
    "[System: Your previous response contained only internal reasoning and never produced a "
    "visible answer or tool call. Do not keep thinking. Produce your final answer as plain text "
    "now (or make the tool call you were planning).]",
    "[System: Continue now. Execute the required tool calls and only send your final answer "
    "after completing the task.]",
    "[System: Your previous message ended the turn with a fragment that is not a usable answer. "
    "If the task is unfinished, continue it and then give the complete answer. If that fragment "
    "WAS your complete answer, send it again exactly as before.]",
    "Your previous turn indicated a tool call but none was included. Do not narrate a plan or "
    "restate intent — issue the actual tool call now to continue the task.",
    "You just executed tool calls but returned an empty response. Please process the tool "
    "results above and continue with the task.",
})
_RUNTIME_NOTICE_PREFIXES = (
    "[IMPORTANT: Background process ",
    "[IMPORTANT: Shell hook wake.",
    "[Your active task list was preserved across context compression]\n",
    "[System: Your previous tool call ",
    "[System: The active model for this chat has changed to ",
    "Cronjob Response: ",
    "[System note: the language server reported problems in files you edited this turn,",
    "[ASYNC DELEGATION",
    "[Planning state preserved",
)
_RUNTIME_NOTICE_RE = re.compile(
    r"\[IMPORTANT: [0-9]+ background (?:process results arrived while this session was busy\."
    r"|processes completed(?: for this session)?\.|subagent delegations completed for this session\.)"
    r"|\[Background process \S+ heartbeat #\S+ — still running after "
)
_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\[(?:(?P<dow>[A-Z][a-z]{2}) (?P<date>\d{4}-\d{2}-\d{2}) (?P<time>\d{2}:\d{2}:\d{2})"
    r"(?: (?P<tz>[^\]\r\n]+))?|(?P<iso>\d{4}-\d{2}-\d{2}T[^\]\r\n]+))\]\s*"
)


def _strip_timestamp_prefixes(text: str) -> str:
    while (match := _TIMESTAMP_PREFIX_RE.match(text)) is not None:
        text = text[match.end():]
    return text


def _unwrap_carrier(text: str) -> str:
    """The live part of a merged compression carrier, or the text itself when it is not one.

    The host folds a summary into a carried row two ways (agent/context_compressor.py): the prior
    context leads and the summary follows the delimiter, or the summary leads and the live text
    follows the end marker. Either way the card that decides the hop sits outside the summary, and
    reading the wrapped string finds no leading card, so an exhausted chain sends again at hop 1.
    A standalone summary with no live part unwraps to the empty string.
    """
    stripped = text.lstrip()
    # Delimiters inside an ordinary card or human quotation are body text, not host structure.
    if stripped.startswith(_MERGED_PRIOR_CONTEXT_HEADER):
        live, sep, _summary = stripped[len(_MERGED_PRIOR_CONTEXT_HEADER):].partition(
            _MERGED_SUMMARY_DELIMITER
        )
        return live.strip() if sep else text
    if stripped.startswith(_SUMMARY_PREFIXES):
        if _SUMMARY_END_MARKER in stripped:
            # Match the host projector: a later literal marker belongs to the live body.
            return stripped.split(_SUMMARY_END_MARKER, 1)[1].strip()
        return ""
    return text


def _presentation_of(raw: Any) -> str:
    """The ``presentation`` marker in a stored ``display_metadata`` JSON blob, lower-cased."""
    metadata = raw
    if isinstance(raw, str) and raw.strip():
        try:
            metadata = json.loads(raw)
        except (ValueError, TypeError):
            return ""
    if not isinstance(metadata, dict):
        return ""
    value = metadata.get("presentation")
    return value.strip().lower() if isinstance(value, str) else ""


def _is_pure_summary_text(text: str) -> bool:
    stripped = text.lstrip()
    if stripped.startswith(_SUMMARY_PREFIXES):
        return not _unwrap_carrier(text).strip()
    if stripped.startswith(_MERGED_PRIOR_CONTEXT_HEADER) and _MERGED_SUMMARY_DELIMITER in stripped:
        return not _unwrap_carrier(text).strip()
    return False


def _has_leading_intercom_envelope(text: str) -> bool:
    """True when ``text`` starts with a valid intercom card or bare hop tag.

    Shared-chat sender labels and host queued-prompt lines may precede the card, exactly as
    :func:`parse_intercom_tag` accepts them. A card later in the body is only a quotation.
    """
    stripped = text.lstrip()
    if BARE_INTERCOM_TAG_RE.match(stripped) is not None:
        return True
    return _match_intercom_card(stripped) is not None


def _is_runtime_notice_text(text: str) -> bool:
    """True for host scaffolding / ordinary notices, never a human turn or an intercom card."""
    stripped = _strip_timestamp_prefixes(text.lstrip()).strip()
    if not stripped:
        return True
    if _has_leading_intercom_envelope(stripped):
        return False
    if stripped in _RUNTIME_NOTICE_EXACT or stripped.endswith(_INTERNAL_NOTIFICATION_FOOTER):
        return True
    return _RUNTIME_NOTICE_RE.match(stripped) is not None or stripped.startswith(_RUNTIME_NOTICE_PREFIXES)


def is_synthetic_turn_text(text: str | None) -> bool:
    """True when a pre_llm user_message cannot establish a fresh human turn.

    Covers missing input, pure host summaries in every carrier shape, compression continuation
    placeholders and ordinary runtime notices. A merged carrier whose live part is a card or a
    human ask is not synthetic.
    """
    if not isinstance(text, str) or not text.strip():
        return True
    if _is_pure_summary_text(text):
        return True
    live = _unwrap_carrier(text).strip()
    if not live:
        return True
    return _is_runtime_notice_text(live)


def parse_intercom_tag(text: str | None) -> tuple[int, int]:
    """Return ``(hop, sender_max_hops)`` for the inbound intercom card in ``text``.

    The card must be the first thing in the message, or — when a queued prompt was prepended in
    front of it — start its own line. A shared-chat sender label may sit directly before the card.
    The first card found is the envelope. A later card is the body
    quoting one, so it never raises the hop or lowers the sender's budget.

    The line fallback used to run ``^\\s*`` under ``re.MULTILINE``, which re-scans the whole tail at
    every blank line. The walk below is one pass.
    """
    if not text or not isinstance(text, str):
        return 0, 0
    text = _unwrap_carrier(text)
    return _tag_ints(BARE_INTERCOM_TAG_RE.match(text) or _match_intercom_card(text))


def _match_intercom_card(text: str) -> re.Match[str] | None:
    for line in text.split("\n"):
        stripped = line.lstrip()
        if not stripped:
            continue
        label = _SHARED_SENDER_LABEL_RE.match(stripped)
        if label:
            return INTERCOM_CARD_PREFIX_RE.match(stripped[label.end():])
        if stripped.startswith("[Message from agent "):
            return INTERCOM_CARD_PREFIX_RE.match(text) or INTERCOM_CARD_PREFIX_RE.match(stripped)
        # Only a host queued-prompt marker may precede the card. Real text means the card is a quote.
        if not _HOST_WRAPPER_LINE_RE.fullmatch(stripped):
            break
    return None


def intercom_card_sender(text: str) -> tuple[str, str] | None:
    """Read the ID and display label from a full queued carrier, not a bare hop tag."""
    card = _match_intercom_card(_unwrap_carrier(text))
    if card is None:
        return None
    return card[1], card[0].lstrip().split("'", 2)[1]


def _tag_ints(match: re.Match[str] | None) -> tuple[int, int]:
    if match is None:
        return 0, 0
    try:
        return max(0, int(match.group(2))), max(0, int(match.group(3)))
    except (TypeError, ValueError):
        return 0, 0


def parse_hop_from_text(text: str | None) -> int:
    """Read the hop counter from an intercom card (never from a tag quoted inside a body)."""
    return parse_intercom_tag(text)[0]


# Stock session_rules/turns.py recognizes both spellings by content. The reply-anchor
# path can persist this placeholder without setting a display kind, even in new databases.
_COMPRESSION_CONTINUATION_ROWS = frozenset({
    "Continue from the compressed conversation context above. "
    "This marker exists because no human user turn was available.",
    "Continue from the compressed conversation context above. This marker exists because the compacted "
    "transcript contained no preserved user turn.",
})


def _stored_turn_tag(
    text: str, *, has_display_kind: bool, display_kind: Any = "", display_metadata: Any = None,
) -> tuple[int, int] | None:
    """Tag for one stored user row, or None when the row is scaffolding/summary/notice."""
    live = _unwrap_carrier(text).strip()
    if not live or live in _COMPRESSION_CONTINUATION_ROWS:
        return None
    if not has_display_kind and (
        live.startswith("[OUT-OF-BAND USER MESSAGE") and live.endswith("[/OUT-OF-BAND USER MESSAGE]")
    ):
        return None
    kind = str(display_kind or "").strip().lower()
    # A stock Hermes plugin-injected peer card is persisted as internal_notification (with
    # presentation=user in display_metadata); every other nonempty kind is display-only/synthetic.
    if kind and kind != "internal_notification":
        return None
    presentation = _presentation_of(display_metadata)
    if presentation == "notice":
        return None
    if kind == "internal_notification" and presentation != "user":
        # An undeclared internal notification is gateway/background machinery; only a leading
        # peer card (plugin injection) carries a hop.
        return parse_intercom_tag(text) if intercom_card_sender(text) is not None else None
    if presentation != "user" and _is_runtime_notice_text(live):
        return None
    return parse_intercom_tag(text)


def latest_user_message_tag(home: Path, session_id: str) -> tuple[int, int]:
    """Fallback tag reader: ``(hop, sender_max_hops)`` for the latest stored turn opener.

    ``(-1, 0)`` means the store could not be read, which is not an untagged turn.

    Right after context compression the caller's ``session_id`` is a fresh continuation segment
    with no messages yet. Verified compression parents are checked up to a bounded limit;
    exhaustion or a cycle fails closed.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return 0, 0
    db_path = Path(home) / "state.db"
    if not db_path.is_file():
        return 0, 0
    con: sqlite3.Connection | None = None
    try:
        con = _connect_ro(db_path)
        msg_cols = {c.lower() for c in _column_names(con, "messages")}
        if "content" not in msg_cols or "session_id" not in msg_cols:
            return 0, 0
        has_role = "role" in msg_cols
        has_display_kind = "display_kind" in msg_cols
        has_display_metadata = "display_metadata" in msg_cols
        order_col = "id" if "id" in msg_cols else ("timestamp" if "timestamp" in msg_cols else "rowid")
        select_cols = "content"
        if has_display_kind:
            select_cols += ", display_kind"
        if has_display_metadata:
            select_cols += ", display_metadata"
        current = sid
        seen: set[str] = set()
        for _ in range(_LINEAGE_MAX):
            if not current:
                return 0, 0
            if current in seen:
                return -1, 0
            seen.add(current)
            where = "session_id = ?" + (" AND role = 'user'" if has_role else "")
            # Stock Hermes persists a plugin-injected peer card as internal_notification; other
            # nonempty kinds are display-only/synthetic (standalone summaries are hidden, mid-turn
            # follow-ups steer). Ordinary notices in internal_notification are filtered below.
            if has_display_kind:
                where += " AND COALESCE(display_kind, '') IN ('', 'internal_notification')"
            elif "_compressed_summary" in msg_cols and "_compressed_summary_has_user_turn" in msg_cols:
                where += (
                    " AND (COALESCE(_compressed_summary, 0) = 0"
                    " OR COALESCE(_compressed_summary_has_user_turn, 0) != 0)"
                )
            # A rewind leaves the withdrawn row in place with active=0. Reading it hides the card
            # the host still shows (R5-S02). A store without the column keeps the old query.
            if "active" in msg_cols:
                where += " AND COALESCE(active, 1) = 1"
            rows = con.execute(
                f"SELECT {select_cols} FROM messages WHERE {where} ORDER BY {order_col} DESC",
                (current,),
            )
            try:
                for row in rows:
                    tag = _stored_turn_tag(
                        str(_row_get(row, "content") or ""),
                        has_display_kind=has_display_kind,
                        display_kind=_row_get(row, "display_kind") if has_display_kind else "",
                        display_metadata=_row_get(row, "display_metadata") if has_display_metadata else None,
                    )
                    if tag is not None:
                        return tag
            finally:
                rows.close()
            current = _parent_session_id(con, current)
        # A truncated/cyclic history is unknown, never permission to restart at hop one.
        return (-1, 0) if current else (0, 0)
    except sqlite3.Error:
        return -1, 0
    finally:
        if con is not None:
            con.close()
    return 0, 0


def latest_user_message_hop(home: Path, session_id: str) -> int:
    """Hop of the latest user message; 0 when the store is unreadable or the turn is untagged."""
    hop, _max_hops = latest_user_message_tag(home, session_id)
    return max(0, hop)


def clean_card_sender(raw_label: str) -> str:
    """Sanitize a sender display name without the blank fallback or the 60-char cap.

    Strips quotes, brackets, CR/LF/TAB and control chars, lone surrogates and bidi/zero-width
    formatting controls, then collapses whitespace. Returns "" when nothing readable remains.
    """
    cleaned = sanitize_utf8_text(str(raw_label or ""))
    cleaned = _SENDER_STRIP_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def sanitize_card_sender(raw_label: str) -> str:
    """Format a sender name guaranteed to match Desktop's AGENT_MESSAGE_RE.

    Strips quotes, brackets, CR/LF/TAB and control chars, lone surrogates and bidi controls,
    collapses whitespace, falls back to "Hermes Session", and caps the result at 60 chars.
    """
    cleaned = clean_card_sender(raw_label) or "Hermes Session"
    if len(cleaned) > 60:
        cleaned = cleaned[:59].rstrip() + "\u2026"
    return cleaned


# The host expands these anywhere in the card, including the sender label
# (agent/context_references.py). Built-ins are file/folder/git/url/diff/staged.
# A registered provider is any @word:value the built-in pattern did not claim.
# ``(?<!@)`` pins each attempt to the start of an ``@`` run: any match inside a run is
# also found at its start, so skipping mid-run positions preserves semantics and keeps
# scanning linear (no per-character retry across a long run).
_DIRECTIVE_RE = re.compile(
    r"(?<!@)@+(file|folder|diff|git|url):|(?<!@)@+(diff|staged)\b|(?<!@)@+([a-zA-Z][a-zA-Z0-9_-]*):",
    re.IGNORECASE,
)


def neutralize_directives(text: str) -> str:
    """Break ``@file:`` and registered ``@kind:`` so the target session cannot expand them.

    The readable value stays. Only the ``@`` that makes it a directive is removed.
    """
    return _DIRECTIVE_RE.sub(lambda m: (m.group(1) or m.group(2) or m.group(3) or "ref") + ":", text)


# Keep in sync with stock Hermes' agent/prompt_builder.py CONTROL_FRAME_OPENERS.
_CONTROL_FRAME_OPENERS = (
    "/?OUT-OF-BAND USER MESSAGE", "CONTEXT COMPACTION", "CONTEXT SUMMARY]", "PRIOR CONTEXT", "Runtime note:",
    "System note:", "System:", "SYSTEM]", "IMPORTANT:", "Planning state preserved", "ASYNC DELEGATION",
)
_CONTROL_FRAME_RE = re.compile(
    r"\[(?=" + "|".join(opener.replace("]", r"\]") for opener in _CONTROL_FRAME_OPENERS) + ")",
    re.IGNORECASE,
)
_BODY_FORMAT_CONTROLS_RE = re.compile(
    r"[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)

# Codepoints that can sit on either side of a U+200D ZWJ inside an emoji sequence
# (pictographs, symbols, modifiers, variation selectors, keycap marks).
_EMOJI_PIECE_RANGES = (
    (0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2300, 0x23FF), (0x2B00, 0x2BFF),
    (0x2190, 0x21FF), (0x25A0, 0x25FF), (0xFE00, 0xFE0F),
)
_EMOJI_PIECES = frozenset({0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x20E3, 0x2934, 0x2935, 0x3030, 0x303D, 0x3297, 0x3299})


def _is_emoji_piece(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return cp in _EMOJI_PIECES or any(low <= cp <= high for low, high in _EMOJI_PIECE_RANGES)


def _strip_body_format_controls(text: str) -> str:
    """Drop invisible formatting controls from a body, keeping ZWJ only inside emoji."""
    if not _BODY_FORMAT_CONTROLS_RE.search(text):
        return text
    kept: list[str] = []
    length = len(text)
    for index, ch in enumerate(text):
        if ch == "\u200d":
            before = text[index - 1] if index > 0 else ""
            after = text[index + 1] if index + 1 < length else ""
            if _is_emoji_piece(before) and _is_emoji_piece(after):
                kept.append(ch)
            continue
        if _BODY_FORMAT_CONTROLS_RE.fullmatch(ch):
            continue
        kept.append(ch)
    return "".join(kept)


def sanitize_body_text(message: Any) -> str:
    """Return the body exactly as it is formatted into an intercom card.

    UTF-8 safe, invisible formatting controls removed (emoji ZWJ kept), directives
    neutralized, and stock control-frame openers relabeled as peer quotes.
    """
    safe = _strip_body_format_controls(sanitize_utf8_text("" if message is None else str(message)))
    return _CONTROL_FRAME_RE.sub("[peer-quoted ", neutralize_directives(safe))


def body_has_visible_content(text: Any) -> bool:
    """True when ``text`` has at least one character a reader can actually see."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    for ch in text:
        if ch.isspace():
            continue
        if unicodedata.category(ch) in ("Cc", "Cf", "Mn", "Me", "Zl", "Zp", "Zs"):
            continue
        cp = ord(ch)
        if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF or 0xE0000 <= cp <= 0xE007F:
            continue
        if cp in (0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0):
            continue
        return True
    return False


def sanitize_card_session_id(session_id: str) -> str:
    cleaned = _SENDER_STRIP_RE.sub("", sanitize_utf8_text(str(session_id or "")))
    cleaned = re.sub(r"[\s`]+", "", cleaned)
    return neutralize_directives(cleaned) or "unknown"


def format_intercom_message(
    *,
    sender_card_name: str,
    sender_session_id: str,
    hop: int,
    max_hops: int,
    expect_reply: bool,
    message: str,
) -> str:
    card_name = neutralize_directives(sanitize_card_sender(sender_card_name))
    safe_sid = sanitize_card_session_id(sender_session_id)
    safe_body = sanitize_body_text(message)
    mode = "reply" if expect_reply else "fyi"
    tag = f"[intercom from={safe_sid} hop={hop}/{max_hops} mode={mode}]"
    if expect_reply and hop < max_hops:
        hint = (
            f"Reply requested by session `{safe_sid}` (hop {hop}/{max_hops}). "
            f"When done, send your concise reply with `session_send(target=\"{safe_sid}\", message=\"...\")`."
        )
    elif expect_reply and hop >= max_hops:
        hint = (
            f"Message from session `{safe_sid}` (final autonomous hop {hop}/{max_hops} - "
            f"do not call `session_send` back automatically)."
        )
    else:
        hint = (
            f"FYI from session `{safe_sid}` (hop {hop}/{max_hops}). "
            f"No automatic reply needed unless asked."
        )
    return f"[Message from agent '{card_name}'] {tag}\n{hint}\n\n{safe_body}"
