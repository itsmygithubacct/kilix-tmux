"""tmux control mode client. Standard library only.

The client attaches with ``tmux -C`` on an explicit socket. It parses
notifications and ``%begin``/``%end``/``%error`` replies, decodes pane
output, sends bytes with ``send-keys -H``, sets per-window sizes, and
parses and generates layout strings including the checksum.

Output escapes (tmux 3.5a ``control_write_output``): a byte below ASCII
32, and backslash, is written as three-digit octal ``\\ooo``. Every
other byte, including DEL and bytes above 127, is raw. Newlines inside
pane output are therefore ``\\012`` and cannot split a protocol line.

``pause-after`` is the client flag of that name, in whole seconds.
When a pane is that far behind, tmux sends ``%pause``, drops what it
had queued for that pane, and sends nothing more until
``refresh-client -A PANE:continue``. Bytes written while the pane is
paused are not delivered after continue; the caller redraws from
``capture-pane``. ``subscribe`` is ``refresh-client -A PANE:on`` and
``unsubscribe`` is ``:off``. Output produced while a pane is off is
held and delivered when it is turned back on.

tmux 3.5a can place the ``%pause`` or ``%continue`` caused by that
command inside the command's own ``%begin``/``%end`` block. Those
known notifications are reported as events, not as reply text.

A layout string is ``checksum,body``. The checksum is tmux's 16-bit
rotate-and-add over the body, printed as four lower-case hex digits.
Horizontal and vertical splits consume one extra cell for the border:
the parent span is the sum of the child spans plus one per gap.
``select-layout`` checks that and assigns panes in creation order; the
pane numbers in the string are recorded here and ignored by tmux when
it applies the layout.
"""

from __future__ import annotations

import os
import re
import select
import subprocess
import time

_SESSION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}\Z")
_PANE = re.compile(r"%[0-9]+\Z")
_WINDOW = re.compile(r"@[0-9]+\Z")
_CELL = re.compile(r"(\d+)x(\d+),(\d+),(\d+)")
_GUARD = re.compile(rb"%((?:begin)|(?:end)|(?:error)) (\d+) (\d+) (-?\d+)\Z")
_HEX4 = re.compile(r"[0-9a-fA-F]{4}")


class ControlModeError(Exception):
    """The control client could not complete an operation."""

    def __init__(self, message, reply=None):
        super().__init__(message)
        self.reply = reply


class ProtocolError(ControlModeError):
    """A byte stream was not a tmux control-mode stream."""


class LayoutError(ControlModeError):
    """A layout string is not one tmux can apply."""


class Reply:
    """One command's ``%begin``/``%end`` or ``%begin``/``%error`` block."""

    def __init__(self, timestamp, number, flags, ok, lines):
        self.timestamp = timestamp
        self.number = number
        self.flags = flags
        self.ok = ok
        self.lines = lines

    @property
    def text(self):
        return b"\n".join(self.lines).decode("utf-8", "replace")


class Output:
    """Pane bytes from ``%output`` or ``%extended-output``."""

    def __init__(self, raw, pane, data, *, extended, age_ms, extra):
        self.raw = raw
        self.pane = pane
        self.data = data
        self.extended = extended
        self.age_ms = age_ms
        self.extra = extra


class LayoutChange:
    """``%layout-change`` with both layout strings parsed."""

    def __init__(self, raw, window, layout, visible_layout, flags, tree, visible_tree):
        self.raw = raw
        self.window = window
        self.layout = layout
        self.visible_layout = visible_layout
        self.flags = flags
        self.tree = tree
        self.visible_tree = visible_tree


class SessionChanged:
    def __init__(self, raw, session_id, name):
        self.raw = raw
        self.session_id = session_id
        self.name = name


class WindowAdded:
    def __init__(self, raw, window):
        self.raw = raw
        self.window = window


class WindowClosed:
    def __init__(self, raw, window):
        self.raw = raw
        self.window = window


class WindowRenamed:
    def __init__(self, raw, window, name):
        self.raw = raw
        self.window = window
        self.name = name


class WindowPaneChanged:
    def __init__(self, raw, window, pane):
        self.raw = raw
        self.window = window
        self.pane = pane


class PanePaused:
    def __init__(self, raw, pane):
        self.raw = raw
        self.pane = pane


class PaneContinued:
    def __init__(self, raw, pane):
        self.raw = raw
        self.pane = pane


class ExitNotice:
    def __init__(self, raw, reason):
        self.raw = raw
        self.reason = reason


class Notice:
    """A notification this client does not interpret further."""

    def __init__(self, raw, kind, text):
        self.raw = raw
        self.kind = kind
        self.text = text


class LayoutLeaf:
    """One pane cell. ``pane`` is the numeric id, or None when the string omitted it."""

    def __init__(self, width, height, x, y, pane=None):
        self.width = int(width)
        self.height = int(height)
        self.x = int(x)
        self.y = int(y)
        self.pane = None if pane is None else int(pane)
        self.horizontal = None
        self.children = ()

    def __eq__(self, other):
        return (isinstance(other, LayoutLeaf) and self.width == other.width
                and self.height == other.height and self.x == other.x
                and self.y == other.y and self.pane == other.pane)

    def __repr__(self):
        return (f"LayoutLeaf({self.width}x{self.height}@{self.x},{self.y}"
                f" pane={self.pane})")


class LayoutSplit:
    """A ``{ }`` (horizontal) or ``[ ]`` (vertical) cell."""

    def __init__(self, horizontal, width, height, x, y, children):
        self.horizontal = bool(horizontal)
        self.width = int(width)
        self.height = int(height)
        self.x = int(x)
        self.y = int(y)
        self.pane = None
        self.children = tuple(children)
        if len(self.children) < 2:
            raise LayoutError("a split needs at least two children")

    def __eq__(self, other):
        return (isinstance(other, LayoutSplit) and self.horizontal == other.horizontal
                and self.width == other.width and self.height == other.height
                and self.x == other.x and self.y == other.y
                and self.children == other.children)

    def __repr__(self):
        kind = "h" if self.horizontal else "v"
        return (f"LayoutSplit({kind} {self.width}x{self.height}@{self.x},{self.y} "
                f"{self.children!r})")


def layout_checksum(body):
    """Four lower-case hex digits, tmux ``layout_checksum`` over ``body``."""
    if not isinstance(body, str):
        raise LayoutError("layout body must be a string")
    try:
        raw = body.encode("ascii")
    except UnicodeEncodeError as exc:
        raise LayoutError("layout body must be ASCII") from exc
    csum = 0
    for byte in raw:
        csum = (csum >> 1) + ((csum & 1) << 15)
        csum = (csum + byte) & 0xFFFF
    return f"{csum:04x}"


def layout_panes(node):
    """Leaves in the order ``select-layout`` assigns panes."""
    if isinstance(node, LayoutLeaf):
        yield node
        return
    if not isinstance(node, LayoutSplit):
        raise LayoutError("layout node is not a leaf or a split")
    for child in node.children:
        yield from layout_panes(child)


def layout_fits(node):
    """True when child spans plus one border cell per gap equal the parent.

    This is tmux ``layout_check``. A string can still be parsed when this
    is false; ``select-layout`` then rejects it or rewrites the outer size.
    """
    if isinstance(node, LayoutLeaf):
        return node.width > 0 and node.height > 0 and node.x >= 0 and node.y >= 0
    if not isinstance(node, LayoutSplit):
        return False
    if not node.children or any(not layout_fits(child) for child in node.children):
        return False
    if node.horizontal:
        if any(child.height != node.height for child in node.children):
            return False
        span = sum(child.width + 1 for child in node.children) - 1
        return span == node.width
    if any(child.width != node.width for child in node.children):
        return False
    span = sum(child.height + 1 for child in node.children) - 1
    return span == node.height


def format_layout(node, *, checksum=True):
    """Serialize a layout. The default form is what ``select-layout`` accepts."""
    body = _format_body(node)
    if not checksum:
        return body
    return f"{layout_checksum(body)},{body}"


def parse_layout(text):
    """Parse a checksummed layout string, or a bare body."""
    if not isinstance(text, str) or not text:
        raise LayoutError("layout must be a non-empty string")
    body = text
    if _HEX4.fullmatch(text[:4] or "") and len(text) >= 5 and text[4] == ",":
        claimed = text[:4].lower()
        body = text[5:]
        actual = layout_checksum(body)
        if claimed != actual:
            raise LayoutError(f"layout checksum {claimed} does not match {actual}")
    node, index = _parse_cell(body, 0)
    if index != len(body):
        raise LayoutError("trailing data after layout")
    return node


def escape_output(data):
    """Encode pane bytes the way tmux writes ``%output`` values."""
    if not isinstance(data, (bytes, bytearray)):
        raise ProtocolError("output must be bytes")
    out = bytearray()
    for byte in data:
        if byte < 32 or byte == 0x5C:
            out.extend(f"\\{byte:03o}".encode("ascii"))
        else:
            out.append(byte)
    return bytes(out)


def unescape_output(value):
    """Decode a ``%output`` value. Every backslash starts an octal byte."""
    if not isinstance(value, (bytes, bytearray)):
        raise ProtocolError("escaped output must be bytes")
    out = bytearray()
    index = 0
    size = len(value)
    while index < size:
        if value[index] != 0x5C:
            out.append(value[index])
            index += 1
            continue
        digits = value[index + 1:index + 4]
        if len(digits) != 3 or any(digit not in b"01234567" for digit in digits):
            raise ProtocolError("truncated or non-octal output escape")
        out.append(int(digits, 8))
        index += 4
    return bytes(out)


class ControlParser:
    """Incremental parser. Notifications never arrive inside a reply block."""

    def __init__(self):
        self._buf = bytearray()
        self._guard = None

    def feed(self, data):
        if not isinstance(data, (bytes, bytearray)):
            raise ProtocolError("control stream must be bytes")
        self._buf.extend(data)
        events = []
        while True:
            newline = self._buf.find(b"\n")
            if newline < 0:
                return events
            line = bytes(self._buf[:newline])
            del self._buf[:newline + 1]
            if line.endswith(b"\r"):
                line = line[:-1]
            event = self._line(line)
            if event is not None:
                events.append(event)

    def _line(self, line):
        if self._guard is not None:
            guard = _guard_fields(line)
            opened = (self._guard[0], self._guard[1])
            if guard is not None and guard[0] != "begin" and (guard[1], guard[2]) == opened:
                timestamp, number, flags, lines = self._guard
                self._guard = None
                return Reply(timestamp, number, flags, guard[0] == "end", lines)
            notice = _known_notice(line)
            if notice is not None:
                return notice
            self._guard[3].append(line)
            return None
        if line.startswith(b"%begin "):
            guard = _guard_fields(line)
            if guard is None or guard[0] != "begin":
                raise ProtocolError(f"malformed %begin: {line!r}")
            self._guard = [guard[1], guard[2], guard[3], []]
            return None
        if not line.startswith(b"%"):
            raise ProtocolError(f"control line outside a reply: {line!r}")
        return _parse_notice(line)


class ControlClient:
    """One ``tmux -C`` attach to a session that already exists.

    The server is not started or killed here. ``close`` detaches this
    client only. Calls are synchronous and not safe from two threads.
    Events observed before the session name arrives are on ``startup``;
    later notifications wait in ``poll``. A ``command`` that is still
    waiting stashes notifications that arrive ahead of its reply.
    """

    def __init__(self, socket, session, *, pause_after=None, size=None):
        if not isinstance(socket, str) or not os.path.isabs(socket):
            raise ControlModeError("socket must be an absolute path")
        if not isinstance(session, str) or not _SESSION.fullmatch(session):
            raise ControlModeError("session must be an exact name of letters, digits, underscore or hyphen")
        if pause_after is not None and (type(pause_after) is not int or pause_after < 0):
            raise ControlModeError("pause_after must be a whole number of seconds, or omitted")
        self.socket = socket
        self.session = session
        self.session_id = None
        self.startup = []
        self._parser = ControlParser()
        self._pending = []
        self._stderr = bytearray()
        self._closed = False
        env = dict(os.environ)
        env.pop("TMUX", None)
        command = [os.environ.get("KILIX_TMUX_PROGRAM") or "tmux", "-S", socket, "-C", "-f", "/dev/null",
                   "attach-session", "-t", session]
        if pause_after is not None:
            command.extend(["-f", f"pause-after={pause_after}"])
        try:
            self._proc = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0, env=env)
        except FileNotFoundError as exc:
            raise ControlModeError("tmux executable not found") from exc
        except OSError as exc:
            raise ControlModeError(f"cannot start tmux control client: {exc}") from exc
        try:
            self._read_startup()
            if size is not None:
                width, height = size
                self.set_size(width, height)
        except Exception:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        if self._closed:
            return
        self._closed = True
        proc = getattr(self, "_proc", None)
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"detach-client\n")
                    proc.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except OSError:
                pass

    def poll(self, timeout=0.0):
        """Return notifications and replies waiting up to ``timeout`` seconds."""
        if timeout < 0:
            raise ControlModeError("timeout must be zero or positive")
        events = list(self._pending)
        self._pending.clear()
        deadline = time.monotonic() + timeout
        while True:
            # A zero timeout still reads bytes already waiting. Returning
            # before that left notifications stuck once command() had
            # taken the reply and nothing was pending yet.
            if events or timeout == 0:
                chunk = self._read_some(0)
                if not chunk:
                    return events
                events.extend(chunk)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return events
            chunk = self._read_some(remaining)
            if not chunk:
                return events
            events.extend(chunk)

    def command(self, line, timeout=5.0):
        """Send one control command and return its reply.

        Notifications that arrive first are kept for ``poll``.
        """
        if not isinstance(line, str) or not line or any(ch in line for ch in "\r\n"):
            raise ControlModeError("command must be one non-empty line")
        self._ensure_running()
        self._proc.stdin.write(line.encode("utf-8") + b"\n")
        self._proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlModeError(f"no reply to command: {line}")
            events = self._read_some(min(0.2, remaining))
            reply = None
            for event in events:
                if reply is None and isinstance(event, Reply):
                    reply = event
                else:
                    self._pending.append(event)
            if reply is not None:
                return reply
            self._ensure_running()

    def subscribe(self, pane):
        """Ask tmux to send this pane's output (``refresh-client -A PANE:on``)."""
        return self._pane_flag(pane, "on")

    def unsubscribe(self, pane):
        """Stop this pane's output (``refresh-client -A PANE:off``)."""
        return self._pane_flag(pane, "off")

    def pause(self, pane):
        return self._pane_flag(pane, "pause")

    def resume(self, pane):
        """Continue a paused pane. Output discarded while paused is not resent."""
        return self._pane_flag(pane, "continue")

    def set_pause_after(self, seconds):
        """Set this client's ``pause-after`` flag, in whole seconds."""
        if type(seconds) is not int or seconds < 0:
            raise ControlModeError("pause-after must be a whole number of seconds")
        return self._ok(self.command(f"refresh-client -f pause-after={seconds}"),
                        "pause-after was rejected")

    def send_bytes(self, pane, data):
        """Deliver raw bytes to a pane with ``send-keys -H``."""
        _check_pane(pane)
        if not isinstance(data, (bytes, bytearray)):
            raise ControlModeError("send_bytes data must be bytes")
        # Short commands stay under tmux's command-line limit.
        step = 128
        view = bytes(data)
        for offset in range(0, len(view), step):
            part = view[offset:offset + step]
            hexes = " ".join(f"{byte:02x}" for byte in part)
            self._ok(self.command(f"send-keys -t {pane} -H {hexes}"),
                     f"send-keys failed for {pane}")

    def set_size(self, width, height, window=None):
        """Set the control client's size, or one window's size (``WxH`` / ``@id:WxH``)."""
        spec = _size_spec(width, height, window)
        return self._ok(self.command(f"refresh-client -C {spec}"),
                        f"refresh-client -C {spec} failed")

    def apply_layout(self, window, layout):
        """``select-layout`` a parsed tree or a checksummed layout string."""
        _check_window(window)
        text = layout if isinstance(layout, str) else format_layout(layout)
        parse_layout(text)
        if any(ch.isspace() or ch in "';\"\\" for ch in text):
            raise LayoutError("layout string has characters the control command cannot quote")
        return self._ok(self.command(f"select-layout -t {window} '{text}'"),
                        "select-layout failed")

    def _pane_flag(self, pane, state):
        _check_pane(pane)
        # The colon form is a single tmux argument. Unquoted, %id:state
        # is a parse error in tmux 3.5a.
        return self._ok(self.command(f"refresh-client -A '{pane}:{state}'"),
                        f"refresh-client -A {pane}:{state} failed")

    def _ok(self, reply, message):
        if not reply.ok:
            detail = reply.text.strip() or message
            raise ControlModeError(detail, reply)
        return reply

    def _ensure_running(self):
        if self._closed or self._proc.poll() is not None:
            err = bytes(self._stderr).decode("utf-8", "replace").strip()
            raise ControlModeError(err or "tmux control client is not running")

    def _read_startup(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            events = self._read_some(0.2)
            if not events:
                self._ensure_running()
                continue
            for index, event in enumerate(events):
                self.startup.append(event)
                if isinstance(event, ExitNotice):
                    raise ControlModeError(event.reason or "control client exited during attach")
                if isinstance(event, Reply) and not event.ok:
                    raise ControlModeError(event.text.strip() or "attach failed")
                if isinstance(event, SessionChanged):
                    if event.name != self.session:
                        raise ControlModeError(f"attached to {event.name}, not {self.session}")
                    self.session_id = event.session_id
                    # The same read can already contain pane output.
                    rest = events[index + 1:]
                    self.startup.extend(rest)
                    self._pending.extend(rest)
                    return
        raise ControlModeError(f"control client did not attach to {self.session}")

    def _read_some(self, timeout):
        self._drain_stderr()
        stream = self._proc.stdout
        if stream is None:
            return []
        try:
            readable, _, _ = select.select([stream], [], [], timeout)
        except (OSError, ValueError) as exc:
            raise ControlModeError(f"control client read failed: {exc}") from exc
        if not readable:
            return []
        try:
            chunk = os.read(stream.fileno(), 65536)
        except OSError as exc:
            raise ControlModeError(f"control client read failed: {exc}") from exc
        if not chunk:
            return []
        try:
            return self._parser.feed(chunk)
        except ProtocolError:
            raise
        except LayoutError as exc:
            raise ProtocolError(str(exc)) from exc

    def _drain_stderr(self):
        stream = self._proc.stderr
        if stream is None:
            return
        try:
            readable, _, _ = select.select([stream], [], [], 0)
        except (OSError, ValueError):
            return
        if not readable:
            return
        try:
            self._stderr.extend(os.read(stream.fileno(), 65536))
        except OSError:
            return


def _format_body(node):
    if isinstance(node, LayoutLeaf):
        text = f"{node.width}x{node.height},{node.x},{node.y}"
        if node.pane is not None:
            return f"{text},{node.pane}"
        return text
    if not isinstance(node, LayoutSplit):
        raise LayoutError("layout node is not a leaf or a split")
    open_b, close_b = ("{", "}") if node.horizontal else ("[", "]")
    inner = ",".join(_format_body(child) for child in node.children)
    return f"{node.width}x{node.height},{node.x},{node.y}{open_b}{inner}{close_b}"


def _parse_cell(text, index):
    match = _CELL.match(text, index)
    if match is None:
        raise LayoutError(f"layout cell is missing at offset {index}")
    width, height, x, y = (int(part) for part in match.groups())
    index = match.end()
    pane = None
    if index < len(text) and text[index] == ",":
        cursor = index + 1
        end = cursor
        while end < len(text) and text[end].isdigit():
            end += 1
        # A following WxH means this comma separates cells. Otherwise the
        # number is the pane id, which tmux writes and then ignores.
        if end > cursor and (end == len(text) or text[end] != "x"):
            pane = int(text[cursor:end])
            index = end
    if index >= len(text) or text[index] not in "{[":
        return LayoutLeaf(width, height, x, y, pane), index
    if pane is not None:
        raise LayoutError("a split cell cannot carry a pane id")
    horizontal = text[index] == "{"
    close = "}" if horizontal else "]"
    index += 1
    children = []
    while True:
        child, index = _parse_cell(text, index)
        children.append(child)
        if index < len(text) and text[index] == ",":
            index += 1
            continue
        break
    if index >= len(text) or text[index] != close:
        raise LayoutError("layout split is not closed")
    return LayoutSplit(horizontal, width, height, x, y, children), index + 1


def _guard_fields(line):
    match = _GUARD.fullmatch(line)
    if match is None:
        return None
    kind, timestamp, number, flags = match.groups()
    return kind.decode("ascii"), int(timestamp), int(number), int(flags)


def _known_notice(line):
    """A notification tmux 3.5a may emit inside a command's reply block."""
    prefixes = (b"%output ", b"%extended-output ", b"%layout-change ",
                b"%session-changed ", b"%window-add ", b"%window-close ",
                b"%window-renamed ", b"%window-pane-changed ", b"%pause ",
                b"%continue ", b"%exit", b"%client-session-changed ",
                b"%client-detached ", b"%subscription-changed ")
    if not any(line.startswith(prefix) for prefix in prefixes):
        return None
    try:
        return _parse_notice(line)
    except ProtocolError:
        return None


def _parse_notice(line):
    if line.startswith(b"%output "):
        pane, payload = _output_parts(line, b"%output ")
        return Output(line, pane, unescape_output(payload), extended=False, age_ms=None, extra=())
    if line.startswith(b"%extended-output "):
        return _extended_output(line)
    if line.startswith(b"%layout-change "):
        return _layout_change(line)
    if line.startswith(b"%session-changed "):
        session_id, _, name = _after(line, b"%session-changed ").partition(b" ")
        return SessionChanged(line, _id(session_id, "$"), _text(name))
    if line.startswith(b"%window-add "):
        return WindowAdded(line, _id(_after(line, b"%window-add "), "@"))
    if line.startswith(b"%window-close "):
        return WindowClosed(line, _id(_after(line, b"%window-close "), "@"))
    if line.startswith(b"%window-renamed "):
        window, _, name = _after(line, b"%window-renamed ").partition(b" ")
        return WindowRenamed(line, _id(window, "@"), _text(name))
    if line.startswith(b"%window-pane-changed "):
        window, _, pane = _after(line, b"%window-pane-changed ").partition(b" ")
        return WindowPaneChanged(line, _id(window, "@"), _id(pane, "%"))
    if line.startswith(b"%pause "):
        return PanePaused(line, _id(_after(line, b"%pause "), "%"))
    if line.startswith(b"%continue "):
        return PaneContinued(line, _id(_after(line, b"%continue "), "%"))
    if line == b"%exit" or line.startswith(b"%exit "):
        reason = _text(line[6:]) if line.startswith(b"%exit ") else ""
        return ExitNotice(line, reason)
    kind, _, text = line.partition(b" ")
    return Notice(line, kind.decode("ascii", "replace"), _text(text))


def _extended_output(line):
    rest = _after(line, b"%extended-output ")
    pane, _, after = rest.partition(b" ")
    marker = after.find(b" : ")
    if marker < 0:
        raise ProtocolError(f"extended output has no value marker: {line!r}")
    meta = after[:marker].split(b" ")
    if not meta or not meta[0].isdigit():
        raise ProtocolError(f"extended output has no age: {line!r}")
    return Output(line, _id(pane, "%"), unescape_output(after[marker + 3:]),
                  extended=True, age_ms=int(meta[0]), extra=tuple(meta[1:]))


def _layout_change(line):
    parts = line.split(b" ")
    if len(parts) < 4:
        raise ProtocolError(f"short layout-change: {line!r}")
    window = _id(parts[1], "@")
    layout = parts[2].decode("ascii")
    visible = parts[3].decode("ascii")
    flags = b" ".join(parts[4:]).decode("ascii")
    return LayoutChange(line, window, layout, visible, flags,
                        parse_layout(layout), parse_layout(visible))


def _output_parts(line, prefix):
    rest = _after(line, prefix)
    pane, _, payload = rest.partition(b" ")
    return _id(pane, "%"), payload


def _after(line, prefix):
    if not line.startswith(prefix):
        raise ProtocolError(f"missing {prefix!r} on {line!r}")
    return line[len(prefix):]


def _id(token, sigil):
    text = token.decode("ascii", "replace")
    if not text.startswith(sigil) or not text[1:].isdigit():
        raise ProtocolError(f"expected {sigil} id, got {token!r}")
    return text


def _text(value):
    return value.decode("utf-8", "replace")


def _check_pane(pane):
    if not isinstance(pane, str) or not _PANE.fullmatch(pane):
        raise ControlModeError("pane must be a %id")


def _check_window(window):
    if not isinstance(window, str) or not _WINDOW.fullmatch(window):
        raise ControlModeError("window must be an @id")


def _size_spec(width, height, window):
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        raise ControlModeError("width and height must be positive integers")
    if width > 10000 or height > 10000:
        raise ControlModeError("width and height must be at most 10000")
    if window is None:
        return f"{width}x{height}"
    _check_window(window)
    return f"{window}:{width}x{height}"
