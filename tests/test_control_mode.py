"""Control-mode parser and a real tmux on a private socket. No Kilix."""

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from kilix_tmux.control_mode import (
    ControlClient, ControlModeError, ControlParser, LayoutChange, LayoutError,
    LayoutLeaf, LayoutSplit, Output, PaneContinued, PanePaused, ProtocolError,
    Reply, SessionChanged, WindowAdded, WindowPaneChanged, escape_output,
    format_layout, layout_checksum, layout_fits, layout_panes, parse_layout,
    unescape_output,
)


class EscapeTests(unittest.TestCase):
    def test_octal_covers_controls_and_backslash_only(self):
        raw = bytes([0, 1, 9, 10, 13, 27, 31, 32, 0x5C, 0x7F, 0x80, 0xFF, 0xC3, 0xA9])
        escaped = escape_output(raw)
        self.assertEqual(unescape_output(escaped), raw)
        self.assertIn(b"\\000", escaped)
        self.assertIn(b"\\012", escaped)
        self.assertIn(b"\\134", escaped)
        self.assertIn(bytes([0x7F, 0x80, 0xFF, 0xC3, 0xA9]), escaped)
        self.assertNotIn(b"\n", escaped)

    def test_bad_escape_is_an_error(self):
        for value in (b"abc\\", b"abc\\12", b"abc\\128", b"abc\\x"):
            with self.subTest(value=value):
                with self.assertRaises(ProtocolError):
                    unescape_output(value)


class ParserTests(unittest.TestCase):
    def test_reply_and_error_blocks_keep_interior_lines(self):
        parser = ControlParser()
        events = parser.feed(
            b"%begin 10 2 1\n"
            b"hello\n"
            b"%end 10 2 1\n"
            b"%begin 11 3 1\n"
            b"%end 99 3 1\n"
            b"still inside\n"
            b"%error 11 3 1\n")
        self.assertEqual(len(events), 2)
        self.assertIsInstance(events[0], Reply)
        self.assertTrue(events[0].ok)
        self.assertEqual(events[0].lines, [b"hello"])
        self.assertFalse(events[1].ok)
        self.assertEqual(events[1].lines, [b"%end 99 3 1", b"still inside"])

    def test_notification_between_blocks_is_not_part_of_the_reply(self):
        events = ControlParser().feed(
            b"%begin 1 4 0\n%end 1 4 0\n"
            b"%session-changed $3 demo\n"
            b"%output %7 hi\\012\n")
        self.assertIsInstance(events[0], Reply)
        self.assertEqual(events[0].flags, 0)
        self.assertIsInstance(events[1], SessionChanged)
        self.assertEqual((events[1].session_id, events[1].name), ("$3", "demo"))
        self.assertIsInstance(events[2], Output)
        self.assertEqual(events[2].data, b"hi\n")
        self.assertFalse(events[2].extended)

    def test_pause_inside_a_reply_block_is_an_event(self):
        events = ControlParser().feed(b"%begin 10 2 1\n%pause %0\n%end 10 2 1\n")
        self.assertIsInstance(events[0], PanePaused)
        self.assertEqual(events[0].pane, "%0")
        self.assertIsInstance(events[1], Reply)
        self.assertEqual(events[1].lines, [])
        self.assertTrue(events[1].ok)

    def test_extended_output_keeps_age_and_future_fields(self):
        line = b"%extended-output %4 15 later : a \\134 b"
        event = ControlParser().feed(line + b"\n")[0]
        self.assertTrue(event.extended)
        self.assertEqual(event.pane, "%4")
        self.assertEqual(event.age_ms, 15)
        self.assertEqual(event.extra, (b"later",))
        self.assertEqual(event.data, b"a \\ b")

    def test_partial_lines_wait_for_a_newline(self):
        parser = ControlParser()
        self.assertEqual(parser.feed(b"%output %1 ab"), [])
        events = parser.feed(b"c\n")
        self.assertEqual(events[0].data, b"abc")

    def test_a_line_outside_a_reply_must_be_a_notification(self):
        with self.assertRaises(ProtocolError):
            ControlParser().feed(b"not a notification\n")


class LayoutTests(unittest.TestCase):
    def test_known_checksum_and_round_trip(self):
        self.assertEqual(layout_checksum("80x24,0,0,0"), "b25d")
        text = "b25d,80x24,0,0,0"
        leaf = parse_layout(text)
        self.assertEqual(leaf, LayoutLeaf(80, 24, 0, 0, 0))
        self.assertEqual(format_layout(leaf), text)
        self.assertTrue(layout_fits(leaf))

    def test_nested_split_borders_and_rejected_checksum(self):
        tree = LayoutSplit(True, 81, 24, 0, 0, [
            LayoutSplit(False, 40, 24, 0, 0, [
                LayoutLeaf(40, 12, 0, 0, 0),
                LayoutLeaf(40, 11, 0, 13, 1),
            ]),
            LayoutLeaf(40, 24, 41, 0, 2),
        ])
        self.assertTrue(layout_fits(tree))
        self.assertEqual([pane.pane for pane in layout_panes(tree)], [0, 1, 2])
        text = format_layout(tree)
        self.assertEqual(parse_layout(text), tree)
        self.assertIn("{", text)
        self.assertIn("[", text)
        broken = "0000" + text[4:]
        with self.assertRaises(LayoutError):
            parse_layout(broken)

    def test_leaf_without_a_pane_id_and_a_bad_border(self):
        leaf = parse_layout("80x24,0,0")
        self.assertIsNone(leaf.pane)
        self.assertEqual(format_layout(leaf, checksum=False), "80x24,0,0")
        bad = LayoutSplit(True, 80, 24, 0, 0, [
            LayoutLeaf(40, 24, 0, 0, 0),
            LayoutLeaf(40, 24, 40, 0, 1),
        ])
        self.assertFalse(layout_fits(bad))

    def test_real_split_string_from_tmux_3_5a(self):
        text = "740d,100x40,0,0{50x40,0,0,0,49x40,51,0,1}"
        self.assertEqual(layout_checksum(text.split(",", 1)[1]), "740d")
        tree = parse_layout(text)
        self.assertTrue(tree.horizontal)
        self.assertTrue(layout_fits(tree))
        self.assertEqual(format_layout(tree), text)
        event = ControlParser().feed(
            f"%layout-change @2 {text} {text} *\n".encode())[0]
        self.assertIsInstance(event, LayoutChange)
        self.assertEqual(event.window, "@2")
        self.assertEqual(event.flags, "*")
        self.assertEqual(event.tree, tree)


@unittest.skipUnless(__import__("shutil").which("tmux"), "tmux unavailable")
class PrivateSocketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kt-control-")
        self.socket = str(Path(self.tmp.name) / "socket")
        self.env = dict(os.environ)
        self.env.pop("TMUX", None)
        # A cooked pty echoes controls as caret notation and treats DEL as
        # erase. The pane must be raw before byte tests mean anything.
        script = Path(self.tmp.name) / "rawcat.py"
        script.write_text(
            "import os, tty\n"
            "tty.setraw(0)\n"
            "os.write(1, b'READY')\n"
            "while True:\n"
            "    block = os.read(0, 4096)\n"
            "    if not block:\n"
            "        break\n"
            "    os.write(1, block)\n")
        self.tmux("new-session", "-d", "-s", "native", "-x", "80", "-y", "24",
                  f"python3 {script}")

    def tearDown(self):
        subprocess.run(["tmux", "-S", self.socket, "kill-server"], env=self.env,
                       capture_output=True, timeout=5)
        self.tmp.cleanup()

    def tmux(self, *args):
        result = subprocess.run(["tmux", "-S", self.socket, "-f", "/dev/null", *args],
                                env=self.env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def attach(self, **kwargs):
        client = ControlClient(self.socket, "native", **kwargs)
        # Drop the one-shot raw-mode banner if it is still in flight.
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            events = client.poll(0.05)
            if any(isinstance(event, Output) and b"READY" in event.data for event in events):
                break
        client.poll(0)
        return client

    def collect(self, client, timeout, pane="%0"):
        data = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            progressed = False
            for event in client.poll(0.05):
                if isinstance(event, Output) and event.pane == pane:
                    data.extend(event.data)
                    progressed = True
            if data and not progressed:
                break
        return bytes(data)

    def test_poll_zero_reads_bytes_from_another_client(self):
        with self.attach() as client:
            self.tmux("send-keys", "-t", "%0", "-H", "70", "69", "6e", "67")
            deadline = time.monotonic() + 1
            got = b""
            while time.monotonic() < deadline and b"ping" not in got:
                for event in client.poll(0):
                    if isinstance(event, Output) and event.pane == "%0":
                        got += event.data
                if b"ping" not in got:
                    time.sleep(0.01)
            self.assertIn(b"ping", got)

    def test_bytes_round_trip_through_a_real_pane(self):
        blob = bytes([0, 1, 9, 10, 13, 27, 32, 0x5C, 0x7F, 0x80, 0xFF, 0xC3, 0xA9]) * 20
        with self.attach() as client:
            self.assertTrue(any(isinstance(event, SessionChanged) and event.name == "native"
                                for event in client.startup))
            self.assertTrue(client.session_id.startswith("$"))
            # READY is one write after setraw. It can be missed if it
            # happened before this client attached; a raw echo of NUL
            # then proves the line discipline is not cooking the bytes.
            seen = self.collect(client, 0.4)
            if b"READY" not in seen:
                client.send_bytes("%0", b"\x00A")
                self.assertEqual(self.collect(client, 1), b"\x00A")
            client.send_bytes("%0", blob)
            echoed = self.collect(client, 1)
            while echoed.startswith(b"READY"):
                echoed = echoed[5:]
            self.assertEqual(echoed, blob)

    def test_command_error_and_per_window_sizes(self):
        with self.attach() as client:
            failed = client.command("not-a-command")
            self.assertFalse(failed.ok)
            self.assertIn("unknown command", failed.text)
            created = client.command("new-window -d -t native: -n other /bin/cat")
            self.assertTrue(created.ok)
            added = [event for event in client.poll(1) if isinstance(event, WindowAdded)]
            self.assertEqual(len(added), 1)
            listing = client.command(
                "list-windows -t native -F '#{window_id} #{window_width}x#{window_height}'")
            sizes = {}
            for line in listing.text.splitlines():
                window, size = line.split(" ")
                sizes[window] = size
            self.assertEqual(len(sizes), 2)
            first, second = list(sizes)
            client.set_size(90, 30, window=first)
            client.set_size(70, 18, window=second)
            changed = [event for event in client.poll(1) if isinstance(event, LayoutChange)]
            self.assertGreaterEqual(len(changed), 2)
            listing = client.command(
                "list-windows -t native -F '#{window_id} #{window_width}x#{window_height}'")
            got = dict(line.split(" ") for line in listing.text.splitlines())
            self.assertEqual(got[first], "90x30")
            self.assertEqual(got[second], "70x18")
            for event in changed:
                self.assertTrue(layout_fits(event.tree))

    def test_generated_layout_is_applied_and_reported_back(self):
        self.tmux("split-window", "-h", "-t", "native", "/bin/cat")
        with self.attach() as client:
            client.set_size(80, 24)
            client.poll(0.3)
            tree = LayoutSplit(True, 80, 24, 0, 0, [
                LayoutLeaf(30, 24, 0, 0, 0),
                LayoutLeaf(49, 24, 31, 0, 1),
            ])
            self.assertTrue(layout_fits(tree))
            client.apply_layout("@0", tree)
            matched = None
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and matched is None:
                for event in client.poll(0.1):
                    if isinstance(event, LayoutChange) and event.tree == tree:
                        matched = event
            self.assertIsNotNone(matched)
            self.assertEqual(format_layout(matched.tree), format_layout(tree))
            panes = client.command("list-panes -t @0 -F '#{pane_id} #{pane_width}x#{pane_height} #{pane_left}'")
            self.assertEqual(panes.text.splitlines(), ["%0 30x24 0", "%1 49x24 31"])

    def test_subscribe_off_holds_output_until_on(self):
        with self.attach() as client:
            client.unsubscribe("%0")
            client.send_bytes("%0", b"hidden")
            self.assertEqual(self.collect(client, 0.4), b"")
            client.subscribe("%0")
            held = self.collect(client, 1)
            client.send_bytes("%0", b"shown")
            shown = self.collect(client, 1)
            # tmux 3.5a keeps the pty bytes and delivers them on subscribe.
            self.assertIn(b"hidden", held + shown)
            self.assertIn(b"shown", held + shown)

    def test_pause_and_continue_notifications(self):
        with self.attach() as client:
            client.pause("%0")
            paused = [event for event in client.poll(1) if isinstance(event, PanePaused)]
            self.assertEqual([event.pane for event in paused], ["%0"])
            client.send_bytes("%0", b"queued")
            self.assertEqual(self.collect(client, 0.3), b"")
            client.resume("%0")
            continued = [event for event in client.poll(1) if isinstance(event, PaneContinued)]
            self.assertEqual([event.pane for event in continued], ["%0"])
            # tmux resets the pane offset on continue, so the paused bytes are gone.
            self.assertNotIn(b"queued", self.collect(client, 0.3))

    def test_pause_after_pauses_a_pane_that_gets_ahead(self):
        with self.attach(pause_after=1) as client:
            client.command("respawn-pane -k -t %0 yes")
            # Stay quiet longer than pause-after so the pause is queued
            # before the client reads, even when the machine is busy.
            time.sleep(2.2)
            events = []
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not any(isinstance(e, PanePaused) for e in events):
                events.extend(client.poll(0.2))
            paused = [event for event in events if isinstance(event, PanePaused)]
            self.assertTrue(paused, [type(event).__name__ for event in events[-5:]])
            self.assertTrue(any(isinstance(event, Output) and event.extended for event in events))
            client.resume(paused[0].pane)
            continued = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not continued:
                continued = any(isinstance(event, PaneContinued) for event in client.poll(0.2))
            self.assertTrue(continued)

    def test_detach_leaves_the_session_running(self):
        with self.attach() as client:
            client.send_bytes("%0", b"stay")
            echoed = self.collect(client, 2)
            while echoed.startswith(b"READY"):
                echoed = echoed[5:]
            self.assertEqual(echoed, b"stay")
        self.assertIn("native", self.tmux("list-sessions", "-F", "#{session_name}"))
        pane = self.tmux("capture-pane", "-p", "-t", "native")
        self.assertIn("stay", pane)
        self.assertEqual(self.tmux("list-clients"), "")

    def test_missing_session_fails_without_touching_another_server(self):
        with self.assertRaises(ControlModeError) as caught:
            ControlClient(self.socket, "absent")
        self.assertIn("absent", str(caught.exception))
        self.assertIn("native", self.tmux("list-sessions", "-F", "#{session_name}"))

    def test_window_pane_change_is_reported(self):
        self.tmux("split-window", "-v", "-t", "native", "/bin/cat")
        with self.attach() as client:
            client.command("select-pane -t %0")
            client.command("select-pane -t %1")
            changed = [event for event in client.poll(1) if isinstance(event, WindowPaneChanged)]
            self.assertTrue(any(event.pane == "%1" for event in changed))


class NoServerTests(unittest.TestCase):
    def test_bad_arguments_do_not_spawn_tmux(self):
        with self.assertRaises(ControlModeError):
            ControlClient("relative", "native")
        with self.assertRaises(ControlModeError):
            ControlClient("/tmp/kt-unused-socket", "bad name")
        with self.assertRaises(ControlModeError):
            ControlClient("/tmp/kt-unused-socket", "native", pause_after=-1)


if __name__ == "__main__":
    unittest.main()
