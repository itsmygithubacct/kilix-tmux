"""Exact tmux targets, literal I/O and bounded capture.

Derived from tmux-cli lib/sessions.py and lib/targeting.py, MIT licensed.
See PROVENANCE.md and LICENSE for the source revision and copyright.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

SCHEMA = "kilix.tmux/v1"
REQUEST_SCHEMA = "kilix.tmux.request/v1"
KEYS = frozenset("Enter Tab Escape BSpace Space Up Down Left Right Home End "
                 "PageUp PageDown Delete C-c C-d C-u C-a C-e C-l".split())
FIELDS = {
    "list": set(), "new": {"name", "cwd"}, "read": {"target", "lines", "since", "max_bytes"},
    "send": {"target", "text"}, "type": {"target", "text", "wait", "max_bytes"},
    "key": {"target", "keys"}, "rename": {"target", "new_name"},
    "close": {"target"},
}
MAX_WAIT = 600
WAIT_MAX_BYTES = 10000  # default output cap for type with wait
_CURSOR = re.compile(r"(\d{1,10}):(\d{1,10}):([0-9a-f]{8})\Z")
EXITS = {"EUSAGE": 2, "ENOENT": 3, "EEXIST": 4, "ETIMEDOUT": 5,
         "ENOSERVER": 6, "ETMUX": 7, "EAMBIGUOUS": 8}
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}\Z")
_SESSION_ID = re.compile(r"\$[0-9]+\Z")
_PANE_ID = re.compile(r"%[0-9]+\Z")
_INDEX_TARGET = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_-]{0,127}):(\d+)\.(\d+)\Z")
_NO_SERVER = ("no server running", "error connecting", "failed to connect to server")


class ControlError(Exception):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.details = details


def _usage(message):
    raise ControlError("EUSAGE", message)


def _name(value, field):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        _usage(f"{field} must be an exact session name: letters, digits, underscore or hyphen")


def _validate(request):
    if not isinstance(request, dict):
        _usage("request must be an object")
    op = request.get("operation")
    if not isinstance(op, str) or op not in FIELDS:
        _usage("operation must be list/new/read/send/type/key/rename/close")
    if set(request) - (FIELDS[op] | {"schema", "operation", "socket", "dry_run"}):
        _usage("request contains unsupported fields")
    if "schema" in request and request["schema"] != REQUEST_SCHEMA:
        _usage(f"request schema must be {REQUEST_SCHEMA}")
    socket = request.get("socket")
    if (not isinstance(socket, str) or not socket or not os.path.isabs(socket)
            or any(ord(c) < 32 or ord(c) == 127 for c in socket)):
        _usage("socket must be an explicit absolute path")
    if "dry_run" in request and type(request["dry_run"]) is not bool:
        _usage("dry_run must be a boolean")
    req = dict(request, dry_run=request.get("dry_run", False))
    if op == "new":
        _name(req.get("name"), "name")
        if "cwd" in req:
            cwd = req["cwd"]
            if (not isinstance(cwd, str) or not os.path.isabs(cwd)
                    or any(ord(c) < 32 or ord(c) == 127 for c in cwd)):
                _usage("cwd must be an existing absolute directory")
            # A socket passed as --cwd is the usual mix-up with --socket.
            # Name that mistake instead of the generic "not a directory".
            if not Path(cwd).is_dir():
                if cwd == socket or Path(cwd).is_socket():
                    _usage("cwd is a socket path; use socket/--socket for the server. "
                           "Omit --cwd (or the cwd field) unless a working directory was requested")
                _usage("cwd must be an existing absolute directory")
    if op not in {"list", "new"}:
        target = req.get("target")
        if (not isinstance(target, str) or not (
                _NAME.fullmatch(target) or _SESSION_ID.fullmatch(target)
                or (op not in {"close", "rename"} and (
                    _PANE_ID.fullmatch(target) or _INDEX_TARGET.fullmatch(target))))):
            _usage("target must be an exact session name/ID or an explicit I/O pane target")
    if op == "read":
        if "since" in req:
            if "lines" in req:
                _usage("since and lines are mutually exclusive")
            if not isinstance(req["since"], str) or not _CURSOR.fullmatch(req["since"]):
                _usage("since must be a cursor returned by an earlier read or type")
        else:
            lines = req.get("lines", 80)
            if type(lines) is not int or not 1 <= lines <= 2000:
                _usage("lines must be an integer from 1 to 2000")
            req["lines"] = lines
    if "max_bytes" in req:
        if type(req["max_bytes"]) is not int or not 256 <= req["max_bytes"] <= 1048576:
            _usage("max_bytes must be an integer from 256 to 1048576")
        if op == "type" and "wait" not in req:
            _usage("max_bytes on type requires wait")
    if op == "type" and "wait" in req:
        wait = req["wait"]
        if type(wait) not in (int, float) or not 0 < wait <= MAX_WAIT:
            _usage(f"wait must be a number of seconds above 0 and at most {MAX_WAIT}")
    if op in {"send", "type"}:
        value = req.get("text")
        if (not isinstance(value, str) or not value or len(value) > 65536
                or any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in value)):
            _usage("text must be nonempty literal text, at most 65536 characters, without control characters except tab")
        if op == "type" and "wait" in req and len(_with_sentinel(value, "0" * 16)) > 65536:
            _usage("text is too long to append the completion sentinel")
    if op == "key":
        keys = req.get("keys")
        if (not isinstance(keys, list) or not 1 <= len(keys) <= 16
                or any(not isinstance(k, str) or k not in KEYS for k in keys)):
            _usage("keys must contain 1 to 16 allowed named keys")
    if op == "rename":
        _name(req.get("new_name"), "new_name")
    return req


def tmux_program():
    """tmux, or the compatible program the caller chose for its server."""
    return os.environ.get("KILIX_TMUX_PROGRAM") or "tmux"


def _run(socket, *args, allow_absent=False, input_text=None):
    # Never inherit a client context, and never choose a server from TMUX.
    env = dict(os.environ)
    env.pop("TMUX", None)
    try:
        io = {"stdin": subprocess.DEVNULL} if input_text is None else {"input": input_text}
        result = subprocess.run([tmux_program(), "-S", socket, *args],
                                capture_output=True, text=True,
                                errors="replace", timeout=5,
                                env=env, **io)
    except FileNotFoundError:
        raise ControlError("ETMUX", "tmux executable not found") from None
    except subprocess.TimeoutExpired:
        raise ControlError("ETIMEDOUT", "tmux exceeded its 5 second deadline") from None
    except OSError as exc:
        raise ControlError("ETMUX", f"cannot invoke tmux: {exc}") from None
    if result.returncode:
        error = (result.stderr or result.stdout).strip()
        absent = any(marker in error.lower() for marker in _NO_SERVER)
        if absent and allow_absent:
            return None
        raise ControlError("ENOSERVER" if absent else "ETMUX", error or "tmux command failed")
    return result.stdout


def _send_literal(socket, target, text):
    # Derived from tmux-cli paste_buffer. tmux's command parser strips a
    # trailing semicolon even from send-keys -l argv. Stdin buffer loading
    # keeps payload bytes out of that parser. Never share the latest buffer.
    buffer = f"kilix-tmux-{os.getpid()}-{secrets.token_hex(16)}"
    _run(socket, "load-buffer", "-b", buffer, "-", input_text=text)
    try:
        _run(socket, "paste-buffer", "-d", "-b", buffer, "-t", target)
    except ControlError:
        try:
            _run(socket, "delete-buffer", "-b", buffer)
        except ControlError:
            pass
        raise


def _limit(text, max_bytes):
    # Keep the first and last halves, as Terminus-2 does for observations;
    # an agent needs the command echo and the final lines most.
    raw = text.encode("utf-8")
    if max_bytes is None or len(raw) <= max_bytes:
        return text, 0
    half = max_bytes // 2
    omitted = len(raw) - 2 * half
    head = raw[:half].decode("utf-8", "ignore")
    tail = raw[-half:].decode("utf-8", "ignore")
    return f"{head}\n[... {omitted} bytes omitted by kilix-tmux ...]\n{tail}", omitted


# The last five are what a shell with marks (OSC 133) told about its commands. tmux leaves
# at least the count empty, kmux knows them all.
_STATE = ("#{history_size}\t#{history_limit}\t#{cursor_y}\t#{alternate_on}\t#{pane_height}\t#{version}\t"
          "#{pane_command_count}\t#{pane_command_running}\t"
          # Whether the shell marks its commands. fish says so only at its prompt before the first one.
          "#{?#{pane_command_end_time},1,#{&&:#{pane_last_prompt_time},#{==:#{pane_current_command},fish}}}\t"
          "#{pane_command_status}\t"
          "#{pane_command_output_start}")
_OLD = re.compile(r"(?:[0-2]\.|3\.[0-3](?!\d))")  # their capture-pane takes no format for a line


def _state(text):
    try:
        *numbers, version, count, running, ended, status, output = text.rstrip("\n").split("\t")
        hist, limit, cursor_y, alternate, height = (int(v) for v in numbers)
    except ValueError:
        raise ControlError("ETMUX", f"invalid pane state: {text.strip()!r}") from None
    return {"hist": hist, "limit": limit, "cy": cursor_y, "alt": bool(alternate), "height": height,
            "version": version, "count": count, "running": running == "1", "ended": ended == "1",
            "status": status, "output": output}


def _look(socket, pane, captures):
    """The state of a pane and what each capture-pane prints. captures(row, cursor)
    returns their arguments: row(n) is the line at an absolute position (history rows
    first, then the screen), cursor(n) the line n below the cursor. Every capture but
    the last must be one row. A single client runs all of it, and tmux takes no output
    of the pane in between, so the state and the texts belong together."""
    def run(row, cursor):
        args = ["display-message", "-p", "-t", pane, _STATE]
        wanted = captures(row, cursor)
        for capture in wanted:
            args += [";", "capture-pane", "-p", "-t", pane, *capture]
        head, *texts = _run(socket, *args).split("\n", len(wanted))
        return _state(head), texts

    state, texts = run(lambda n: f"#{{e|-|:{n},#{{history_size}}}}", lambda n: f"#{{e|+|:#{{cursor_y}},{n}}}")
    if not _OLD.match(state["version"]):
        return state, texts
    for _ in range(3):  # these need plain numbers, which must still be right when they are used
        was = state
        state, texts = run(lambda n: str(n - was["hist"]), lambda n: str(was["cy"] + n))
        if (state["hist"], state["cy"]) == (was["hist"], was["cy"]):
            return state, texts
    raise ControlError("ETMUX", "pane kept scrolling while reading; read again")


def _anchor(row):
    return hashlib.sha256((row or "").rstrip().encode()).hexdigest()[:8]


def _one(line):
    return "-S", line, "-E", line


def _cursor(state, above):
    # A cursor names the cursor row by absolute position, the history size
    # then, and a hash of the complete row above it. Clearing, history
    # trimming at history-limit and reflow change one of them, so a stale
    # cursor is detected instead of silently skipping or repeating lines.
    absolute = state["hist"] + state["cy"]
    return f"{absolute}:{state['hist']}:{_anchor(above if absolute else None)}"


_ECHO = re.compile(r" ?;? printf '\\n__KT_%s_%s__\\n' [0-9a-f]{16} \"\$\?\"")
_MARK = re.compile(r"__KT_[0-9a-f]{16}_\d+__\Z")


def _trim(text):
    kept = text.split("\n")
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def _clean(rows):
    # Remove this module's own completion artefacts (the sentinel appended to
    # echoed command lines, and each marker row with the blank row before it)
    # and the trailing padding full-screen programs write to every row.
    kept = []
    for row in rows:
        if _MARK.fullmatch(row.strip()):
            if kept and not kept[-1].strip():
                kept.pop()
            continue
        kept.append(_ECHO.sub("", row).rstrip())
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def _since(socket, pane, cursor):
    """New rows from a cursor's row to the current cursor row, or the visible
    screen with a reason when rows cannot be located reliably."""
    absolute, hist_then, anchor = _CURSOR.fullmatch(cursor).groups()
    absolute, hist_then = int(absolute), int(hist_then)
    state, (before, above, text) = _look(socket, pane, lambda row, cursor: (
        _one(row(absolute - 1)), _one(cursor(-1)), ("-J", "-S", row(absolute), "-E", cursor(0))))
    if state["alt"]:
        reason = "alternate_screen"
    elif (state["hist"] < hist_then or absolute > state["hist"] + state["cy"]
          or _anchor(before if absolute else None) != anchor):
        reason = "cursor_lost"
    else:
        return {"kind": "since", "rows": _trim(text), "cursor": _cursor(state, above)}
    state, (above, text) = _look(socket, pane, lambda row, cursor: (_one(cursor(-1)), ("-J",)))
    return {"kind": "screen", "reason": reason, "rows": _trim(text), "cursor": _cursor(state, above)}


def _with_sentinel(text, token):
    # Appended to a single command line for a POSIX shell. A line ending in
    # one & is already terminated and `& ;` is a syntax error; so is `;;`.
    body = text.rstrip()
    separator = " " if (body.endswith("&") and not body.endswith("&&")) or body.endswith(";") else "; "
    return f"{body}{separator}printf '\\n__KT_%s_%s__\\n' {token} \"$?\""


def _wait(socket, pane, start, token, deadline):
    # The shell's echo of the typed line holds the token and a %s format,
    # never token_digits, so only the printed marker matches. If the command
    # cleared the screen, _since falls back to the visible screen, which is
    # where the marker then appears.
    marker = re.compile(rf"__KT_{token}_(\d+)__")
    pause = .05
    while True:
        result = _since(socket, pane, start)
        for index, row in enumerate(result["rows"]):
            found = marker.search(row)
            if found:
                return int(found[1]), result, index
        if time.monotonic() >= deadline:
            return None, result, None
        time.sleep(pause)
        pause = min(pause * 2, .25)


def _wait_for_shell(socket, pane, start, count, deadline):
    # The shell itself says when a command ends, and the server counts. Until then only
    # the cursor row is read, then exactly what the command wrote.
    waiting = f"#{{==:#{{pane_command_count}},{count}}}"
    first = f"#{{?{waiting},#{{cursor_y}},#{{?#{{==:#{{pane_command_output_start}},-}},0,#{{pane_command_output_start}}}}}}"
    last = f"#{{?{waiting},#{{cursor_y}},#{{pane_command_output_end}}}}"
    pause = .05
    while True:
        state, (above, text) = _look(socket, pane, lambda row, cursor: (
            _one(cursor(-1)), ("-J", "-S", first, "-E", last)))
        if state["count"] != count:
            break
        if time.monotonic() >= deadline:
            return "timeout", None, _since(socket, pane, start)
        time.sleep(pause)
        pause = min(pause * 2, .25)
    if int(state["count"]) != int(count) + 1 or state["running"]:
        # Somebody else typed one more, and only the last command is known.
        return "unknown", None, _since(socket, pane, start)
    result = {"kind": "since", "rows": _trim(text) if state["output"] else [], "cursor": _cursor(state, above)}
    if state["output"] == "-":
        result.update(kind="screen", reason="cursor_lost")
    return "done", int(state["status"]), result


def _type_and_wait(socket, pane, req, data):
    token = secrets.token_hex(8)
    state, (above,) = _look(socket, pane, lambda row, cursor: (_one(cursor(-1)),))
    start = _cursor(state, above)
    # At its prompt, and it reports how commands end. In a shell inside this one, or
    # after ssh, a command is running as far as the marks go.
    marks = bool(state["count"]) and state["ended"] and not state["running"]
    began = time.monotonic()
    _send_literal(socket, pane, req["text"] if marks else _with_sentinel(req["text"], token))
    data.update(sent=len(req["text"]), submitted=False)
    try:
        _run(socket, "send-keys", "-t", pane, "Enter")
    except ControlError as exc:
        exc.details = dict(data, completion="unknown")
        raise
    data["submitted"] = True
    if marks:
        completion, exit_code, result = _wait_for_shell(socket, pane, start, state["count"], began + req["wait"])
    else:
        exit_code, result, index = _wait(socket, pane, start, token, began + req["wait"])
        completion = "timeout" if exit_code is None else "done"
    rows = result["rows"]
    data.update(completion=completion, kind=result["kind"])
    if exit_code is None:
        if result["kind"] == "since":
            rows = rows[1:]  # the echoed command line
    else:
        data["exit_code"] = exit_code
    if exit_code is not None and not marks:
        rows = rows[1 if result["kind"] == "since" else 0:index]
        if rows and not rows[-1].strip():
            rows = rows[:-1]  # the newline printed ahead of the marker
    if result.get("reason"):
        data["reason"] = result["reason"]
    rows = _clean(rows)
    output, omitted = _limit("\n".join(rows) + ("\n" if rows else ""), req.get("max_bytes", WAIT_MAX_BYTES))
    data.update(output=output, truncated=bool(omitted), omitted_bytes=omitted,
                seconds=round(time.monotonic() - began, 2), cursor=result["cursor"])
    return data


def _snapshot(socket):
    # Adapted from tmux-cli list_sessions/list_panes. IDs are authoritative;
    # malformed snapshots fail rather than silently hiding work.
    text = _run(socket, "list-sessions", "-F",
                "#{session_id}\t#{session_name}\t#{session_windows}\t#{session_attached}",
                allow_absent=True)
    if text is None:
        return []
    sessions = []
    try:
        for line in text.splitlines():
            ident, name, windows, attached = line.split("\t")
            if not _SESSION_ID.fullmatch(ident):
                raise ValueError("invalid session ID")
            sessions.append({"id": ident, "name": name, "windows": int(windows),
                             "attached": int(attached), "panes": []})
        by_id = {row["id"]: row for row in sessions}
        panes = _run(socket, "list-panes", "-a", "-F",
                     "#{session_id}\t#{window_index}\t#{pane_index}\t#{pane_id}\t#{pane_pid}")
        for line in panes.splitlines():
            session, window, pane, ident, pid = line.split("\t")
            if not _PANE_ID.fullmatch(ident):
                raise ValueError("invalid pane ID")
            by_id[session]["panes"].append({"id": ident, "window": int(window),
                                           "index": int(pane), "pid": int(pid)})
    except (ValueError, KeyError) as exc:
        raise ControlError("ETMUX", f"invalid or changed tmux snapshot: {exc}") from None
    return sorted(sessions, key=lambda s: s["name"])


def _resolve(sessions, target, io):
    if _PANE_ID.fullmatch(target):
        for session in sessions:
            for pane in session["panes"]:
                if pane["id"] == target:
                    return pane["id"], session
        raise ControlError("ENOENT", f"no exact pane: {target}")
    indexed = _INDEX_TARGET.fullmatch(target)
    name = indexed[1] if indexed else target
    matches = [s for s in sessions if s["id"] == name or s["name"] == name]
    if not matches:
        raise ControlError("ENOENT", f"no exact session: {name}")
    if len(matches) != 1:
        raise ControlError("EAMBIGUOUS", f"multiple exact sessions: {name}")
    session = matches[0]
    if not io:
        return session["id"], session
    panes = session["panes"]
    if indexed:
        panes = [p for p in panes if p["window"] == int(indexed[2])
                 and p["index"] == int(indexed[3])]
    if not panes:
        raise ControlError("ENOENT", f"no exact pane: {target}")
    if len(panes) != 1:
        raise ControlError("EAMBIGUOUS", f"session {name} has multiple panes; use a stable %ID or NAME:WINDOW.PANE")
    return panes[0]["id"], session


def _execute(req):
    op, socket = req["operation"], req["socket"]
    sessions = _snapshot(socket)
    data = {"operation": op, "dry_run": req["dry_run"]}
    if op == "list":
        return dict(data, sessions=sessions)
    resolved = None
    session = None
    if op == "new":
        if any(s["name"] == req["name"] for s in sessions):
            raise ControlError("EEXIST", f"session already exists: {req['name']}")
    else:
        if not sessions:
            # Distinguish an absent server from an absent target on a live one.
            _run(socket, "list-sessions")
        resolved, session = _resolve(sessions, req["target"], op not in {"rename", "close"})
        if op == "rename" and any(s["name"] == req["new_name"] for s in sessions):
            raise ControlError("EEXIST", f"session already exists: {req['new_name']}")
    if req["dry_run"]:
        data["request"] = req
        if resolved is not None:
            data["target"] = resolved
        return data
    if op == "new":
        args = ["new-session", "-d", "-s", req["name"], "-x", "200", "-y", "50",
                "-P", "-F", "#{session_id}"]
        if "cwd" in req:
            args.extend(["-c", req["cwd"]])
        ident = _run(socket, *args).strip()
        fresh = _snapshot(socket)
        created = next((s for s in fresh if s["id"] == ident), None)
        if created is None:
            raise ControlError("ETMUX", "created session disappeared before verification")
        return dict(data, session=created)
    if op == "close":
        _run(socket, "kill-session", "-t", resolved)
        return dict(data, closed=resolved)
    if op == "rename":
        _run(socket, "rename-session", "-t", resolved, req["new_name"])
        return dict(data, session=dict(session, name=req["new_name"]))
    data["target"] = resolved
    if op == "read":
        if "since" in req:
            result = _since(socket, resolved, req["since"])
            kept = _clean(result["rows"])
            data.update(kind=result["kind"], cursor=result["cursor"])
            if "reason" in result:
                data["reason"] = result["reason"]
        else:
            state, (above, text) = _look(socket, resolved, lambda row, cursor: (
                _one(cursor(-1)), ("-J", "-S", f"-{req['lines']}")))
            # tmux-cli bounded capture: remove blank viewport padding and retain
            # the requested final lines, including a trailing newline if nonempty.
            kept = _clean(_trim(text))[-req["lines"]:]
            data.update(lines=req["lines"], kind="lines", alternate_screen=state["alt"],
                        cursor=_cursor(state, above))
        text, omitted = _limit("\n".join(kept) + ("\n" if kept else ""), req.get("max_bytes"))
        return dict(data, text=text, truncated=bool(omitted), omitted_bytes=omitted)
    if op == "type" and "wait" in req:
        return _type_and_wait(socket, resolved, req, data)
    if op in {"send", "type"}:
        _send_literal(socket, resolved, req["text"])
        data.update(sent=len(req["text"]), submitted=False)
        if op == "type":
            try:
                _run(socket, "send-keys", "-t", resolved, "Enter")
            except ControlError as exc:
                exc.details = dict(data, completion="unknown")
                raise
            data.update(submitted=True, completion="unknown")
        return data
    _run(socket, "send-keys", "-t", resolved, "--", *req["keys"])
    return dict(data, keys=req["keys"], submitted="Enter" in req["keys"], completion="unknown")


def dispatch(request):
    """Return a versioned JSON-compatible response; never select a socket."""
    try:
        return {"schema": SCHEMA, "ok": True, "data": _execute(_validate(request))}
    except ControlError as exc:
        result = {"schema": SCHEMA, "ok": False, "error": str(exc),
                  "code": exc.code, "exit": EXITS[exc.code]}
        if exc.details is not None:
            result["details"] = exc.details
        return result
