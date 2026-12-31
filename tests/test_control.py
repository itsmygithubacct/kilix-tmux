import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from kilix_tmux import dispatch

ROOT = Path(__file__).resolve().parents[1]


class ValidationTests(unittest.TestCase):
    def test_cwd_socket_is_named_instead_of_a_missing_directory(self):
        socket = "/tmp/kt-not-a-server.sock"
        missing = "/tmp/kt-does-not-exist"
        with patch("kilix_tmux.control.subprocess.run") as run:
            swapped = dispatch({"operation": "new", "socket": socket,
                                "name": "fixture", "cwd": socket})
            absent = dispatch({"operation": "new", "socket": socket,
                               "name": "fixture", "cwd": missing})
        self.assertEqual(swapped["code"], "EUSAGE")
        self.assertIn("socket path", swapped["error"])
        self.assertIn("--socket", swapped["error"])
        self.assertEqual(absent["code"], "EUSAGE")
        self.assertNotIn("socket path", absent["error"])
        self.assertIn("existing absolute directory", absent["error"])
        run.assert_not_called()

    def test_invalid_requests_never_invoke_tmux(self):
        base = {"operation": "send", "socket": "/tmp/unused", "target": "fixture", "text": "hello"}
        requests = [None, [], {}, dict(base, operation=[]),
                    {k: v for k, v in base.items() if k != "socket"},
                    dict(base, socket="relative"), dict(base, target="fix*"),
                    dict(base, target="-x"), dict(base, target="fixture:window"),
                    dict(base, text=""), dict(base, text="line\nEnter"),
                    dict(base, text="\x1b[31m"), dict(base, text="x" * 65537),
                    dict(base, dry_run="false"), dict(base, schema="v2"),
                    dict(base, command="extra"),
                    {"operation": "read", "socket": "/tmp/unused", "target": "fixture", "lines": True},
                    {"operation": "read", "socket": "/tmp/unused", "target": "fixture", "lines": 2001},
                    {"operation": "key", "socket": "/tmp/unused", "target": "fixture", "keys": ["Enter", "-l"]},
                    {"operation": "key", "socket": "/tmp/unused", "target": "fixture", "keys": []},
                    {"operation": "read", "socket": "/tmp/unused", "target": "fixture", "since": "1:0:00000000", "lines": 5},
                    {"operation": "read", "socket": "/tmp/unused", "target": "fixture", "since": "12"},
                    {"operation": "read", "socket": "/tmp/unused", "target": "fixture", "since": 12},
                    {"operation": "read", "socket": "/tmp/unused", "target": "fixture", "max_bytes": 10},
                    dict(base, operation="type", wait=0), dict(base, operation="type", wait=601),
                    dict(base, operation="type", wait=True), dict(base, operation="type", wait="5"),
                    dict(base, operation="type", max_bytes=1000),
                    dict(base, operation="type", wait=1, text="x" * 65530),
                    dict(base, wait=1)]
        with patch("kilix_tmux.control.subprocess.run") as run:
            for request in requests:
                with self.subTest(request=str(request)[:100]):
                    self.assertEqual(dispatch(request)["code"], "EUSAGE")
            run.assert_not_called()

    def test_timeout_and_missing_executable_are_errors(self):
        req = {"operation": "list", "socket": "/tmp/unused"}
        for exc, code in [(FileNotFoundError(), "ETMUX"),
                          (subprocess.TimeoutExpired("tmux", 5), "ETIMEDOUT")]:
            with patch("kilix_tmux.control.subprocess.run", side_effect=exc):
                self.assertEqual(dispatch(req)["code"], code)

    def test_type_partial_failure_reports_sent_but_not_submitted(self):
        from kilix_tmux.control import ControlError
        sessions = [{"id": "$1", "name": "fixture", "panes": [{"id": "%2"}]}]
        with patch("kilix_tmux.control._snapshot", return_value=sessions), \
             patch("kilix_tmux.control._send_literal") as send, \
             patch("kilix_tmux.control._run", side_effect=ControlError("ETMUX", "lost pane")) as run:
            response = dispatch({"operation": "type", "socket": "/tmp/unused", "target": "fixture", "text": "hello"})
        self.assertFalse(response["ok"])
        self.assertEqual(response["details"]["sent"], 5)
        self.assertFalse(response["details"]["submitted"])
        send.assert_called_once_with("/tmp/unused", "%2", "hello")
        self.assertEqual(run.call_args.args[-1], "Enter")

    def test_sentinel_keeps_the_command_line_valid(self):
        from kilix_tmux.control import _with_sentinel
        tail = " printf '\\n__KT_%s_%s__\\n' abc \"$?\""
        self.assertEqual(_with_sentinel("make test", "abc"), "make test;" + tail)
        self.assertEqual(_with_sentinel("server &  ", "abc"), "server &" + tail)
        self.assertEqual(_with_sentinel("a && b", "abc"), "a && b;" + tail)
        self.assertEqual(_with_sentinel("cd /tmp;", "abc"), "cd /tmp;" + tail)

    def test_limit_keeps_head_and_tail(self):
        from kilix_tmux.control import _limit
        text = "".join(f"{n}\n" for n in range(1, 1001))
        self.assertEqual(_limit(text, None), (text, 0))
        cut, omitted = _limit(text, 300)
        self.assertTrue(cut.startswith("1\n2\n"))
        self.assertTrue(cut.endswith("999\n1000\n"))
        self.assertIn(f"[... {omitted} bytes omitted by kilix-tmux ...]", cut)
        self.assertEqual(omitted, len(text.encode()) - 300)

    def test_buffer_failure_cleans_up_and_does_not_enter(self):
        from kilix_tmux.control import ControlError, _send_literal
        with patch("kilix_tmux.control._run", side_effect=["", ControlError("ETMUX", "lost pane"), ""]) as run:
            with self.assertRaises(ControlError):
                _send_literal("/tmp/unused", "%2", "literal;")
        self.assertEqual(run.call_args_list[0].kwargs["input_text"], "literal;")
        self.assertEqual(run.call_args_list[0].args[1], "load-buffer")
        self.assertEqual(run.call_args_list[-1].args[1], "delete-buffer")


@unittest.skipUnless(__import__("shutil").which("tmux"), "tmux unavailable")
class PrivateServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kt-test-", ignore_cleanup_errors=True)
        self.directory = Path(self.tmp.name)
        self.socket = str(self.directory / "socket")
        self.env = dict(os.environ, HOME=self.tmp.name, PS1="fixture> ", TERM="xterm-256color")
        self.env.pop("TMUX", None)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "fixture", "-x", "200", "-y", "30",
                  "/bin/bash --noprofile --norc")
        self.tmux("set-option", "-g", "default-shell", "/bin/bash")
        self.tmux("set-option", "-g", "default-command", "/bin/bash --noprofile --norc")

    def tearDown(self):
        try:
            subprocess.run(["tmux", "-S", self.socket, "kill-server"], env=self.env,
                           capture_output=True, timeout=5)
        finally:
            self.tmp.cleanup()

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.socket, *args], env=self.env,
                              capture_output=True, text=True, timeout=5, check=True).stdout

    def call(self, operation, **fields):
        result = dispatch(dict(operation=operation, socket=self.socket, **fields))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["schema"], "kilix.tmux/v1")
        return result["data"]

    def await_receipt(self, path, expected):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if path.exists() and path.read_bytes() == expected.encode():
                return
            time.sleep(.02)
        self.fail(f"no target execution receipt: {path}")

    def test_lifecycle_stable_ids_and_dry_run(self):
        initial = self.call("list")["sessions"]
        self.assertEqual(initial[0]["name"], "fixture")
        self.call("new", name="new_session", cwd=self.tmp.name, dry_run=True)
        self.assertEqual(self.call("list")["sessions"], initial)
        created = self.call("new", name="new_session", cwd=self.tmp.name)["session"]
        self.assertEqual(dispatch(dict(operation="new", socket=self.socket, name="new_session"))["code"], "EEXIST")
        self.call("rename", target=created["id"], new_name="renamed", dry_run=True)
        self.assertIn("new_session", [s["name"] for s in self.call("list")["sessions"]])
        renamed = self.call("rename", target=created["id"], new_name="renamed")["session"]
        self.assertEqual(renamed["id"], created["id"])
        self.call("close", target=created["id"], dry_run=True)
        self.call("close", target="renamed")
        self.assertEqual([s["name"] for s in self.call("list")["sessions"]], ["fixture"])

    def test_no_prefix_or_wildcard_targeting(self):
        self.call("new", name="fixture_longer")
        for op, fields in [("read", {}), ("send", {"text": "hello"}),
                           ("type", {"text": "hello"}), ("key", {"keys": ["Enter"]}),
                           ("rename", {"new_name": "bad"}), ("close", {})]:
            response = dispatch(dict(operation=op, socket=self.socket, target="fixt", **fields))
            self.assertEqual(response["code"], "ENOENT")
        self.assertEqual(len(self.call("list")["sessions"]), 2)

    def test_send_never_submits_and_key_enter_executes_in_target(self):
        receipt = self.directory / "receipt"
        text = f"printf '%s' 'literal $(echo unexpected); \"quotes\"' > {shlex.quote(str(receipt))}"
        pane = self.call("list")["sessions"][0]["panes"][0]["id"]
        result = self.call("send", target=pane, text=text)
        self.assertFalse(result["submitted"])
        time.sleep(.1)
        self.assertFalse(receipt.exists())
        submitted = self.call("key", target=pane, keys=["Enter"])
        self.assertTrue(submitted["submitted"])
        self.await_receipt(receipt, 'literal $(echo unexpected); "quotes"')

    def test_type_returns_submission_and_real_target_receipt(self):
        receipt = self.directory / "receipt"
        self.call("type", target="fixture", text=f"printf '%s' '✓ done' > {shlex.quote(str(receipt))}", dry_run=True)
        self.assertFalse(receipt.exists())
        result = self.call("type", target="fixture", text=f"printf '%s' '✓ done' > {shlex.quote(str(receipt))}")
        self.assertTrue(result["submitted"])
        self.assertEqual(result["completion"], "unknown")
        self.await_receipt(receipt, "✓ done")

    def test_trailing_semicolon_preserved_byte_for_byte_without_enter(self):
        # A raw reader records bytes received by the target, independent of
        # capture-pane rendering or shell echo. No benchmark prompts here.
        receipt = self.directory / "bytes"
        reader = self.directory / "reader.py"
        reader.write_text("import os, tty\nfrom pathlib import Path\ntty.setraw(0)\n"
                          f"p=Path({str(receipt)!r})\np.touch()\n"
                          "while True:\n b=os.read(0,1)\n with p.open('ab') as f: f.write(b)\n")
        pane = self.tmux("new-window", "-d", "-t", "=fixture:", "-P", "-F", "#{pane_id}",
                         f"{shlex.quote(sys.executable)} -u {shlex.quote(str(reader))}").strip()
        self.await_receipt(receipt, "")  # what arrives before it is ready would be lost
        payload = "literal $HOME `never_run` 'quotes' ✓;"
        result = self.call("send", target=pane, text=payload)
        self.assertFalse(result["submitted"])
        self.await_receipt(receipt, payload)
        self.assertEqual(receipt.read_bytes(), payload.encode())
        result = self.call("type", target=pane, text=payload)
        self.assertTrue(result["submitted"])
        self.await_receipt(receipt, payload + payload + "\r")

    def test_ambiguous_session_refused_explicit_panes_work(self):
        self.tmux("split-window", "-d", "-t", "=fixture:", "/bin/bash --noprofile --norc")
        for op, fields in [("read", {}), ("send", {"text": "hello"}),
                           ("type", {"text": "hello"}), ("key", {"keys": ["Enter"]})]:
            result = dispatch(dict(operation=op, socket=self.socket, target="fixture", **fields))
            self.assertEqual(result["code"], "EAMBIGUOUS")
        panes = self.call("list")["sessions"][0]["panes"]
        for pane in panes:
            self.call("read", target=pane["id"], lines=1)
            self.call("read", target=f"fixture:{pane['window']}.{pane['index']}", lines=1)

    def test_read_bound_and_literal_dash(self):
        self.call("send", target="fixture", text="-n does not become a tmux flag")
        time.sleep(.05)
        self.assertIn("-n does not become a tmux flag", self.call("read", target="fixture")["text"])
        self.call("key", target="fixture", keys=["C-u"])
        receipt = self.directory / "done"
        self.call("type", target="fixture", text=f"printf '1\\n2\\n3\\n'; touch {shlex.quote(str(receipt))}")
        self.await_receipt(receipt, "")
        text = self.call("read", target="fixture", lines=2)["text"]
        self.assertLessEqual(len(text.splitlines()), 2)
        self.assertIn("3", text)

    def await_read(self, cursor, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            data = self.call("read", target="fixture", since=cursor)
            if predicate(data) or time.monotonic() > deadline:
                return data
            time.sleep(.05)

    def test_type_wait_reports_exit_code_and_only_command_output(self):
        self.call("type", target="fixture", text="echo before", wait=5)
        result = self.call("type", target="fixture", text="printf 'a\\nb\\n'; (exit 3)", wait=5)
        self.assertEqual((result["completion"], result["exit_code"], result["kind"]), ("done", 3, "since"))
        self.assertEqual(result["output"], "a\nb\n")
        self.assertFalse(result["truncated"])
        result = self.call("type", target="fixture", text="true", wait=5)
        self.assertEqual((result["exit_code"], result["output"]), (0, ""))
        result = self.call("type", target="fixture", text="sleep 1 &", wait=5)
        self.assertEqual((result["completion"], result["exit_code"]), ("done", 0))
        self.assertEqual(self.call("type", target="fixture", text="echo x", wait=5, dry_run=True)["dry_run"], True)

    def test_type_wait_timeout_leaves_command_running_and_since_sees_it_finish(self):
        result = self.call("type", target="fixture", text="sleep 1; echo late", wait=.3)
        self.assertEqual(result["completion"], "timeout")
        self.assertNotIn("exit_code", result)
        self.assertNotIn("late", result["output"])
        later = self.await_read(result["cursor"], lambda d: "late" in d["text"])
        self.assertEqual(later["kind"], "since")
        self.assertIn("late", later["text"])
        self.assertNotIn("__KT_", later["text"])
        self.assertNotIn("printf '\\n", later["text"])

    def test_read_since_returns_only_new_rows_and_caps_bytes(self):
        self.call("type", target="fixture", text="echo old-output", wait=5)
        cursor = self.call("read", target="fixture")["cursor"]
        self.call("type", target="fixture", text="echo new-output", wait=5)
        data = self.call("read", target="fixture", since=cursor)
        self.assertEqual(data["kind"], "since")
        self.assertIn("new-output", data["text"])
        self.assertNotIn("old-output", data["text"])
        again = self.call("read", target="fixture", since=data["cursor"])
        self.assertNotIn("new-output", again["text"])
        result = self.call("type", target="fixture", text="seq 1 500", wait=5, max_bytes=256)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["output"].startswith("1\n2\n"))
        self.assertTrue(result["output"].endswith("499\n500\n"))
        capped = self.call("read", target="fixture", lines=2000, max_bytes=256)
        self.assertTrue(capped["truncated"])
        self.assertLessEqual(len(capped["text"].encode()), 256 + 64)  # plus the omission note

    def test_reads_while_a_program_scrolls_have_no_gap_and_no_repeat(self):
        from kilix_tmux.control import _OLD
        if _OLD.match(self.tmux("display-message", "-p", "#{version}")):
            self.skipTest("this tmux takes no format for a line, so such a read can fail with an error")
        self.tmux("set-option", "-g", "history-limit", "30000")
        pane = self.tmux("new-window", "-d", "-t", "=fixture:", "-P", "-F", "#{pane_id}",
                         "/bin/bash --noprofile --norc").strip()
        self.call("type", target=pane, text="echo ready", wait=5)
        cursor = self.call("read", target=pane)["cursor"]
        self.call("type", target=pane, text="for i in {1..20000}; do echo n$i; ((i % 1000)) || sleep .05; done")
        rows, reads, deadline = [], 0, time.monotonic() + 30
        while "n20000" not in rows[-3:] and time.monotonic() < deadline:
            data = self.call("read", target=pane, since=cursor)
            self.assertEqual((data["kind"], data.get("reason")), ("since", None))
            cursor, new = data["cursor"], data["text"].split("\n")[:-1]
            # A row that was still being written is the first of the next read.
            if rows and new and new[0].startswith(rows[-1]):
                rows.pop()
            rows, reads = rows + new, reads + 1
        self.assertEqual([r for r in rows if r.startswith("n")], [f"n{i}" for i in range(1, 20001)])
        self.assertGreater(reads, 1)
        # A cursor from a read of the last lines fits those lines too.
        self.call("type", target=pane, text="for i in {1..3000}; do echo m$i; done")
        for _ in range(8):
            first = self.call("read", target=pane, lines=2000)
            self.assertEqual(self.call("read", target=pane, since=first["cursor"])["kind"], "since")

    def test_old_tmux_gets_plain_row_numbers(self):
        from kilix_tmux.control import ControlError, _since
        rows = {"hist": 7, "cy": 3}
        calls = []

        def run(socket, *args):
            calls.append(args)
            captures = args.count("capture-pane")
            return f"{rows['hist']}\t2000\t{rows['cy']}\t0\t30\t3.3a\t\t\t\t\t\n" + "\n" * captures
        with patch("kilix_tmux.control._run", side_effect=run):
            result = _since("/tmp/unused", "%1", "9:5:e3b0c442")
        self.assertEqual((result["kind"], len(calls)), ("since", 2))
        starts = [calls[1][i + 1] for i, a in enumerate(calls[1]) if a == "-S"]
        self.assertEqual(starts, ["1", "2", "2"])  # rows 8, above the cursor, and 9

        def scrolling(socket, *args):
            rows["hist"] += 1
            return run(socket, *args)
        with patch("kilix_tmux.control._run", side_effect=scrolling), self.assertRaises(ControlError):
            _since("/tmp/unused", "%1", "9:5:e3b0c442")

    def shell_with_marks(self):
        """A pane whose bash says when a command starts and ends."""
        marks = "printf '\\033]133;D;%s\\007\\033]133;A\\007' \"$?\""
        pane = self.tmux("new-window", "-d", "-t", "=fixture:", "-P", "-F", "#{pane_id}", "-e", r"PS0=\e]133;C\a",
                         "-e", f"PROMPT_COMMAND={marks}", "/bin/bash --noprofile --norc").strip()
        deadline = time.monotonic() + 5
        while "fixture>" not in self.call("read", target=pane)["text"] and time.monotonic() < deadline:
            time.sleep(.02)
        known = self.tmux("display-message", "-p", "-t", pane, "#{pane_command_count}").strip() != ""
        return pane, known

    @unittest.skipUnless(shutil.which("fish"), "fish unavailable")
    def test_type_wait_with_fish_which_marks_its_commands_itself(self):
        pane = self.tmux("new-window", "-d", "-t", "=fixture:", "-P", "-F", "#{pane_id}", "fish --no-config").strip()
        known = self.tmux("display-message", "-p", "-t", pane, "#{pane_command_count}").strip() != ""
        if not known:
            self.skipTest("the typed marker is for POSIX shells")
        deadline = time.monotonic() + 10
        while self.tmux("display-message", "-p", "-t", pane, "#{?pane_last_prompt_time,1,0}").strip() != "1":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        for text, expected in (("sh -c 'printf \"a\\nb\"; exit 3'", (3, "a\nb\n")), ("true", (0, "")), ("seq 1 2", (0, "1\n2\n"))):
            result = self.call("type", target=pane, text=text, wait=10)
            self.assertEqual((result["completion"], result["exit_code"], result["output"]), ("done", *expected))

    def test_type_wait_with_a_shell_that_marks_its_commands(self):
        # With kmux nothing is added to the line. With tmux this is one more pane for the
        # printed marker, and the answers are the same.
        pane, known = self.shell_with_marks()

        def typed(text, **more):
            result = self.call("type", target=pane, text=text, wait=10, **more)
            return result["completion"], result["exit_code"], result["output"], result["kind"]
        with patch("kilix_tmux.control._with_sentinel", wraps=__import__("kilix_tmux.control").control._with_sentinel) as marker:
            self.assertEqual(typed("printf 'a\\nb\\n'; (exit 3)"), ("done", 3, "a\nb\n", "since"))
            self.assertEqual(typed("true"), ("done", 0, "", "since"))
            self.assertEqual(typed("printf 'no newline'"), ("done", 0, "no newline\n", "since"))
            self.assertEqual(typed("seq 1 100")[2], "".join(f"{n}\n" for n in range(1, 101)))
            self.assertEqual(typed("clear; echo after")[:3], ("done", 0, "after\n"))
            self.assertEqual(typed("sleep .3; false")[:2], ("done", 1))
            self.assertEqual(typed("bash --noprofile --norc -c 'exit 7'")[:2], ("done", 7))
            # Typed into nothing but the validation, never into the pane.
            sent = [c for c in marker.call_args_list if c.args[1] != "0" * 16]
            self.assertEqual(bool(sent), not known)
        text = self.call("read", target=pane, lines=2000)["text"]
        self.assertNotIn("__KT_", text)
        # A shell inside that knows nothing of marks still gets the printed marker.
        self.call("type", target=pane, text="PS0= PROMPT_COMMAND= bash --noprofile --norc")
        time.sleep(.5)
        self.assertEqual(typed("echo inner; (exit 4)"), ("done", 4, "inner\n", "since"))

    def test_type_wait_with_marks_times_out_and_goes_on(self):
        pane, _ = self.shell_with_marks()
        result = self.call("type", target=pane, text="echo soon; sleep 1; echo late", wait=.5)
        self.assertEqual((result["completion"], result["output"]), ("timeout", "soon\n"))
        self.assertNotIn("exit_code", result)
        deadline = time.monotonic() + 5
        while "late" not in (data := self.call("read", target=pane, since=result["cursor"]))["text"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        self.assertEqual(data["kind"], "since")

    def test_type_wait_with_marks_when_another_command_follows(self):
        pane, known = self.shell_with_marks()
        if not known:
            self.skipTest("only kmux counts commands")
        # Typed ahead while ours runs. Whether it has started when our end is seen depends on timing.
        ahead = f"tmux -S {self.socket} send-keys -t {pane} 'sleep 2' Enter"
        result = self.call("type", target=pane, text=f"echo mine; {ahead}", wait=10)
        self.assertIn(result["completion"], ("done", "unknown"))
        self.assertEqual("exit_code" in result, result["completion"] == "done")
        self.assertIn("mine", result["output"])

    def test_cleared_screen_makes_cursor_lost_not_wrong(self):
        self.call("type", target="fixture", text="seq 1 8", wait=5)
        cursor = self.call("read", target="fixture")["cursor"]
        self.call("type", target="fixture", text="clear", wait=5)
        self.call("type", target="fixture", text="seq 101 120", wait=5)
        data = self.call("read", target="fixture", since=cursor)
        self.assertEqual((data["kind"], data["reason"]), ("screen", "cursor_lost"))
        self.assertIn("120", data["text"])

    def test_full_screen_programs_read_as_visible_screen(self):
        # Terminus-2's fallback: a scrollback diff is meaningless while a
        # program owns the alternate screen, so read the rendered screen.
        page = self.directory / "page.txt"
        page.write_text("".join(f"page line {n}\n" for n in range(1, 61)))
        for program, quit_text, quit_keys in [(f"less {shlex.quote(str(page))}", "q", None),
                                              (f"vim -u NONE -N -n {shlex.quote(str(page))}", ":q!", ["Enter"])]:
            with self.subTest(program=program.split()[0]):
                before = self.call("read", target="fixture")["cursor"]
                self.call("type", target="fixture", text=program)
                data = self.await_read(before, lambda d: "page line 1" in d["text"] and d["kind"] == "screen")
                self.assertEqual((data["kind"], data["reason"]), ("screen", "alternate_screen"))
                self.assertIn("page line 1\n", data["text"])
                self.assertNotIn("page line 60", data["text"])  # only the 30-row screen
                self.assertTrue(self.call("read", target="fixture")["alternate_screen"])
                self.call("send", target="fixture", text=quit_text)
                if quit_keys:
                    self.call("key", target="fixture", keys=quit_keys)
                after = self.await_read(before, lambda d: d["kind"] == "since")
                self.assertEqual(after["kind"], "since")
                self.assertFalse(self.call("read", target="fixture")["alternate_screen"])
                self.assertNotIn("page line 30", after["text"])
                self.call("key", target="fixture", keys=["C-u"])

    def test_text_naming_a_key_is_typed_not_pressed(self):
        receipt = self.directory / "bytes"
        reader = self.directory / "reader.py"
        reader.write_text("import os, tty\nfrom pathlib import Path\ntty.setraw(0)\n"
                          f"p=Path({str(receipt)!r})\np.touch()\n"
                          "while True:\n b=os.read(0,1)\n with p.open('ab') as f: f.write(b)\n")
        pane = self.tmux("new-window", "-d", "-t", "=fixture:", "-P", "-F", "#{pane_id}",
                         f"{shlex.quote(sys.executable)} -u {shlex.quote(str(reader))}").strip()
        self.await_receipt(receipt, "")  # what arrives before it is ready would be lost
        for name in ("Enter", "C-c", "Escape"):
            self.call("send", target=pane, text=name)
        self.await_receipt(receipt, "EnterC-cEscape")
        self.assertEqual(dispatch(dict(operation="key", socket=self.socket, target=pane, keys=["q"]))["code"], "EUSAGE")

    def test_explicit_other_socket_cannot_reach_fixture(self):
        other = str(self.directory / "other")
        self.assertEqual(dispatch(dict(operation="list", socket=other))["data"]["sessions"], [])
        self.assertEqual(dispatch(dict(operation="close", socket=other, target="fixture"))["code"], "ENOSERVER")
        self.assertEqual(self.call("list")["sessions"][0]["name"], "fixture")

    def test_cli_flags_envelope_exit_codes_and_help(self):
        for argv in [("--socket", self.socket, "--json", "list"),
                     ("list", "--json", "--socket", self.socket)]:
            proc = subprocess.run([sys.executable, "-B", "-m", "kilix_tmux", *argv], cwd=ROOT,
                                  capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])
        proc = subprocess.run([sys.executable, "-B", "-m", "kilix_tmux", "--socket", self.socket, "--json",
                               "type", "fixture", "exit_status_probe() { return 4; }; exit_status_probe",
                               "--wait", "5"], cwd=ROOT, capture_output=True, text=True, timeout=10)
        data = json.loads(proc.stdout)["data"]
        self.assertEqual((data["completion"], data["exit_code"]), ("done", 4))
        proc = subprocess.run([sys.executable, "-B", "-m", "kilix_tmux", "--socket", self.socket, "--json",
                               "read", "fixture", "--since", data["cursor"], "--max-bytes", "300"],
                              cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(json.loads(proc.stdout)["data"]["kind"], "since")
        proc = subprocess.run([str(ROOT / "bin/kilix-tmux"), "--json", "close", "fixture"],
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout)["code"], "EUSAGE")


if __name__ == "__main__":
    unittest.main()
