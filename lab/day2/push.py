"""Day-2 config push over eAPI using an EOS configure session with a commit timer.

FULL REPLACE: the session starts with `rollback clean-config`, so the intended config REPLACES the whole running
config. Anything not in it is removed. It must therefore carry management, AAA/users and a
`management api http-commands` block, or the switch loses eAPI; an intended config without that block is refused.

Flow: refuse if any session on the node has a pending commit timer -> refuse if any maintenance unit is not active
(`show maintenance | json`; a full replace drops the drain lines, so it would silently undrain a switch left drained
by a failed upgrade or drain, or one in its on-boot window) -> load intended config into a uniquely named
session -> read the diff -> commit with a timer -> run the caller's verify -> confirm (commit) or leave unconfirmed
so EOS rolls back when the timer expires -> after a confirm, save running-config to startup-config and check that
startup equals running (`show running-config diffs` empty). A session commit changes running-config only (EOS
configuration sessions guide; the session table shows saveToStartupConfigOnCommit false), so without the save a reload
brings the old config back (lab: DC2-POD01-L8 rebooted with its old storm-control). A confirmed push whose save or
startup check fails is `failed` with the switch running the new config: it is never reported as rolled back.
session_name (a PREFIX) and commit_timer come from Infrahub (FabricDesign); there are no defaults here. Each push
uses `<prefix>-<UTC yyyymmddHHMMSS>-<4 hex>`.
Transport: anything with run(node, cmds, fmt) and eos_text(node, cmd) (EapiTransport).
"""
from __future__ import annotations

import re
import secrets
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from lab.eos_transport import TransportError

SESSION_RE = re.compile(r"[A-Za-z0-9_-]+")
TIMER_RE = re.compile(r"\d{1,2}:[0-5]\d:[0-5]\d")
MGMT_API_RE = re.compile(r"^management api http-commands\s*$", re.IGNORECASE)
_SESSION_BREAKERS = {"end", "abort", "commit", "exit"}
LIST_CMD = "show configuration sessions"
SAVE_CMD = "copy running-config startup-config"     # EOS-documented save (Arista switch quick start guides)
STARTUP_DIFF_CMD = "show running-config diffs"      # running vs startup-config; empty output = equal
MAINT_CMD = "show maintenance"                      # eAPI json; shape: top-level "units" map, each with "state"
MAINT_ACTIVE = "active"

STATUSES = ("pushed", "no-change", "dry-run", "rolled-back-pending", "failed", "refused", "unknown-check-session")


@dataclass
class PushResult:
    node: str
    status: str
    diff: str = ""
    message: str = ""
    session: str = ""


def intended_lines(intended: str) -> list[str]:
    """Config lines to load: trailing whitespace and blank lines dropped; '!' comments kept.

    A config file ends with an unindented 'end' (show running-config and rendered configs do); that one terminator
    is dropped here because the engine adds its own. Any other 'end' still counts as a session-control line.
    """
    lines = [ln.rstrip() for ln in intended.splitlines() if ln.strip()]
    if lines and lines[-1].lower() == "end":
        lines = lines[:-1]
    return lines


CODE_RE = re.compile(r"^code(\s+unit\s+\S+)?$")
CODE_END = "EOF"


def load_commands(lines: list[str]) -> list:
    """eAPI commands for config lines: every RCF `code ... EOF` block becomes ONE command with multi-line input.

    EOS takes an RCF code block only as one command whose input is the block text ending in EOF (seen on
    cEOS 4.36.2F); sent line by line, `function NAME() {` is an invalid command.
    The body is dedented so its own relative indentation is kept. Other lines pass through as strings. A code line
    with no EOF is an error (ValueError), never a silent partial load.
    """
    out, i = [], 0
    while i < len(lines):
        ln = lines[i]
        if CODE_RE.match(ln.strip()):
            body, j = [], i + 1
            while j < len(lines) and lines[j].strip() != CODE_END:
                body.append(lines[j])
                j += 1
            if j == len(lines):
                raise ValueError(f"code block opened by {ln.strip()!r} has no {CODE_END} line")
            text = textwrap.dedent("\n".join(body)).strip("\n")
            out.append({"cmd": ln.strip(), "input": f"{text}\n{CODE_END}\n"})
            i = j + 1
        else:
            out.append(ln)
            i += 1
    return out


def _abort(transport, node: str, name: str) -> bool:
    try:
        transport.run(node, [f"configure session {name} abort"], "json")
        return True
    except TransportError:
        return False


def _abort_note(ok: bool, name: str) -> str:
    return f"session {name} aborted" if ok else f"ABORT FAILED, session {name} may still be pending"


def _table(transport, node: str) -> dict:
    """Full `show configuration sessions` reply (shape observed on cEOS 4.36.2F)."""
    res = transport.run(node, [LIST_CMD], "json")[0]
    if not isinstance(res, dict) or not isinstance(res.get("sessions"), dict):
        raise TransportError(f"{node}: unexpected {LIST_CMD!r} reply")
    return res


def _timer_session(table: dict) -> str:
    """Name of the session whose commit timer is running ('' if none): only top-level commitTimerSessionName says so."""
    return str(table.get("commitTimerSessionName") or "")


def maintenance_blockers(reply) -> list[str] | None:
    """Maintenance units that are not active, from a `show maintenance | json` reply.

    cEOS 4.36.2F returns a top-level "units" map, each unit with "state" ("active", "underMaintenance",
    "maintenanceModeEnter", "maintenanceModeExit") and "onBootMaintenance". [] = no units or every unit active;
    None = unexpected shape (no "units" map, a unit without a string state): the caller refuses, never assumes active.
    """
    if not isinstance(reply, dict) or not isinstance(reply.get("units"), dict):
        return None
    out = []
    for name, unit in sorted(reply["units"].items()):
        state = unit.get("state") if isinstance(unit, dict) else None
        if not isinstance(state, str) or not state:
            return None
        if state != MAINT_ACTIVE:
            out.append(f"unit {name} is {state}" + (" (on-boot maintenance)" if unit.get("onBootMaintenance") else ""))
    return out


def _observe(transport, node: str, name: str) -> tuple[bool, str, str]:
    """(observed, text, kind); kind: timer-pending, uncommitted, gone or other-timer. observed False if unreadable."""
    try:
        table = _table(transport, node)
    except TransportError as e:
        return False, f"could not read session state: {e}", ""
    timer, entry = _timer_session(table), table["sessions"].get(name)
    if timer == name:
        return True, f"session {name} observed committed with its commit timer running", "timer-pending"
    kind = "other-timer" if timer else ""
    if isinstance(entry, dict) and entry.get("state") == "pending":
        return True, f"session {name} observed pending (uncommitted)", "uncommitted"
    if entry is None:
        return True, f"session {name} not listed, no commit timer for it (confirmed or gone)", kind or "gone"
    return True, f"session {name} observed {entry!r}", kind or "gone"


def push_config(transport, node: str, intended: str, *, session_name: str, commit_timer: str,
                verify: Callable[[str], bool], dry_run: bool, clock: Callable[[], datetime] | None = None,
                token: Callable[[], str] | None = None,
                pre_load: Callable[[], tuple[str, str] | None] | None = None) -> PushResult:
    """pre_load: optional step run after every refusal check passed and right before the session is loaded (the
    eAPI certificate copy). It returns None to go on, or (status, message) to stop with nothing loaded."""
    if not SESSION_RE.fullmatch(session_name or ""):
        return PushResult(node, "refused", message=f"bad session name prefix {session_name!r}")
    if not TIMER_RE.fullmatch(commit_timer or ""):
        return PushResult(node, "refused", message=f"bad commit timer {commit_timer!r}, want hh:mm:ss")
    if not any(int(p) for p in commit_timer.split(":")):
        return PushResult(node, "refused", message="commit timer 00:00:00 would roll back immediately")
    now = (clock or (lambda: datetime.now(UTC)))()
    name = f"{session_name}-{now.strftime('%Y%m%d%H%M%S')}-{(token or (lambda: secrets.token_hex(2)))()}"
    if not SESSION_RE.fullmatch(name):
        return PushResult(node, "refused", message=f"bad generated session name {name!r}")
    lines = intended_lines(intended)
    try:
        cmds = load_commands(lines)
    except ValueError as e:
        return PushResult(node, "refused", message=f"intended config: {e}")
    bad = [c for c in cmds if isinstance(c, str) and c.strip().lower() in _SESSION_BREAKERS]
    if not lines or bad:
        return PushResult(node, "refused", message=f"intended config empty or has session-control lines {bad}")
    if not any(MGMT_API_RE.match(ln.strip()) for ln in lines):
        return PushResult(node, "refused", message="intended config has no 'management api http-commands' block; "
                          "full replace would cut eAPI")
    try:
        pending = _timer_session(_table(transport, node))
    except TransportError as e:
        return PushResult(node, "failed", session=name, message=f"cannot list sessions, nothing loaded: {e}")
    if pending:
        return PushResult(node, "refused", session=name,
                          message=f"session with a pending commit timer on the node: {pending}")
    try:
        blockers = maintenance_blockers(transport.run(node, [MAINT_CMD], "json")[0])
    except (TransportError, IndexError) as e:
        return PushResult(node, "failed", session=name, message=f"cannot read {MAINT_CMD!r}, nothing loaded: {e}")
    if blockers is None:
        return PushResult(node, "failed", session=name,
                          message=f"unexpected {MAINT_CMD!r} reply shape, nothing loaded")
    if blockers:
        return PushResult(node, "refused", session=name,
                          message=f"not out of maintenance: {'; '.join(blockers)}; nothing pushed (a full replace would "
                          "undrain it), end the maintenance first")
    if pre_load is not None:
        stop = pre_load()
        if stop is not None:
            return PushResult(node, stop[0], session=name, message=stop[1])
    try:
        transport.run(node, [f"configure session {name}", "rollback clean-config", *cmds, "end"], "json")
    except TransportError as e:
        return PushResult(node, "failed", session=name,
                          message=f"load failed: {e}; {_abort_note(_abort(transport, node, name), name)}")
    try:
        rc, diff = transport.eos_text(node, f"show session-config named {name} diffs")
    except TransportError as e:
        return PushResult(node, "failed", session=name,
                          message=f"diff failed: {e}; {_abort_note(_abort(transport, node, name), name)}")
    if rc != 0:
        return PushResult(node, "failed", session=name,
                          message=f"diff rc={rc}; {_abort_note(_abort(transport, node, name), name)}")
    diff = diff.strip()
    if not diff:
        ok = _abort(transport, node, name)
        return PushResult(node, "no-change", session=name, message=_abort_note(ok, name))
    if dry_run:
        ok = _abort(transport, node, name)
        return PushResult(node, "dry-run", diff=diff, session=name, message=_abort_note(ok, name))
    try:
        transport.run(node, [f"configure session {name}", f"commit timer {commit_timer}"], "json")
    except TransportError as e:
        seen, text, kind = _observe(transport, node, name)
        if not seen:  # state unknown (e.g. the push cut management): never claim aborted or rolled back
            return PushResult(node, "unknown-check-session", diff=diff, session=name,
                              message=f"commit timer call failed: {e}; {text}")
        note = ""
        if kind == "uncommitted":
            note = "; " + _abort_note(_abort(transport, node, name), name)
        elif kind == "timer-pending":
            note = "; timer is running and unconfirmed, EOS rolls back at expiry"
        return PushResult(node, "failed", diff=diff, session=name,
                          message=f"commit timer call failed: {e}; {text}{note}")
    try:
        ok = bool(verify(node))
        why = "verify returned False"
    except Exception as e:  # a crashing verify is a failed verify
        ok, why = False, f"verify raised {type(e).__name__}: {e}"
    if not ok:
        return PushResult(node, "rolled-back-pending", diff=diff, session=name,
                          message=f"{why}; not confirmed, EOS rolls back when timer {commit_timer} expires")
    try:
        transport.run(node, [f"configure session {name} commit"], "json")
    except TransportError as e:
        seen, text, _kind = _observe(transport, node, name)
        return PushResult(node, "failed" if seen else "unknown-check-session", diff=diff, session=name,
                          message=f"confirm call failed: {e}; {text}")
    return _save(transport, node, name, diff)


def _save(transport, node: str, name: str, diff: str) -> PushResult:
    """Save the confirmed config to startup-config and check startup equals running; `pushed` only when both pass."""
    head = f"session {name} confirmed and running"
    try:
        transport.run(node, [SAVE_CMD], "text")      # text: also plain over docker exec Cli (no `| json`)
    except TransportError as e:
        return PushResult(node, "failed", diff=diff, session=name,
                          message=f"{head}, but {SAVE_CMD} failed: {e}; startup-config not saved, a reload loses it")
    try:
        rc, text = transport.eos_text(node, STARTUP_DIFF_CMD)
    except TransportError as e:
        return PushResult(node, "failed", diff=diff, session=name,
                          message=f"{head}, saved, but could not compare startup-config with running-config: {e}")
    if rc != 0:
        return PushResult(node, "failed", diff=diff, session=name,
                          message=f"{head}, saved, but could not compare startup-config with running-config: rc={rc}")
    if text.strip():
        return PushResult(node, "failed", diff=diff, session=name,
                          message=f"{head}, saved, but startup-config differs from running-config:\n{text.strip()[:400]}")
    return PushResult(node, "pushed", diff=diff, session=name)
