"""Run with uv run --with tomlkit --python 3.14 python -B -m unittest discover -s tests."""

import importlib.util
import os
import re
import select
import sys
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "bin/show-terminal-palette.py"
spec = importlib.util.spec_from_file_location("show_terminal_palette", SCRIPT)
stp = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = stp  # dataclasses looks the module up
spec.loader.exec_module(stp)

SGR = re.compile(r"\x1b\[[0-9;]*m")
BEL, ST = "\x07", "\x1b\\"


def visible(line):
    return SGR.sub("", line)


class ParseColorTests(unittest.TestCase):
    def test_rgb_digit_counts(self):
        cases = {
            "rgb:ffff/0000/0000": "ff0000",
            "rgb:cdcd/0000/0000": "cd0000",
            "rgb:1e1e/1e1e/2e2e": "1e1e2e",
            "rgb:ff/80/00": "ff8000",
            "rgb:fff/000/800": "ff0080",
            "rgb:f/0/8": "ff0088",
            "RGB:FFFF/8080/0000": "ff8000",
        }
        for spec, want in cases.items():
            with self.subTest(spec=spec):
                self.assertEqual(stp.parse_color(spec), want)

    def test_rgba_and_hash(self):
        self.assertEqual(stp.parse_color("rgba:ffff/0000/0000/ffff"), "ff0000")
        self.assertEqual(stp.parse_color("#1e1e2e"), "1e1e2e")
        self.assertEqual(stp.parse_color("#f00"), "f00000")
        self.assertEqual(stp.parse_color("#ffff00000000"), "ff0000")

    def test_invalid(self):
        for spec in ("", "?", "rgb:ff/00", "rgb:fffff/0/0", "red", "rgb:gg/00/00"):
            with self.subTest(spec=spec):
                self.assertIsNone(stp.parse_color(spec))


class ParseRepliesTests(unittest.TestCase):
    def test_mixed_replies(self):
        data = (
            f"\x1b]4;0;rgb:0000/0000/0000{BEL}"
            f"\x1b]4;1;rgb:ff/55/55{ST}"
            "junk typed by the user"
            f"\x1b]4;196;rgb:ffff/0000/0000{ST}"
            f"\x1b]10;rgb:cdcd/d6d6/f4f4{BEL}"
            f"\x1b]11;rgb:1e1e/1e1e/2e2e{ST}"
            f"\x1b]12;#f5e0dc{BEL}"
            "\x1b[?997;1n"
            f"\x1bP>|fake-term 1.2 ✓{ST}"
            "\x1b[?62;22c"
        )
        r = stp.parse_replies(data)
        self.assertEqual(r.palette, {0: "000000", 1: "ff5555", 196: "ff0000"})
        self.assertEqual(r.special, {10: "cdd6f4", 11: "1e1e2e", 12: "f5e0dc"})
        self.assertEqual(r.mode_report, 1)
        self.assertEqual(r.xtversion, "fake-term 1.2 ✓")
        self.assertEqual(r.da1, "62;22")

    def test_multi_pair_osc4_and_bad_entries(self):
        data = f"\x1b]4;2;rgb:00/ff/00;3;rgb:ff/ff/00{ST}\x1b]4;300;rgb:ff/ff/ff{ST}\x1b]4;5;?{ST}"
        r = stp.parse_replies(data)
        self.assertEqual(r.palette, {2: "00ff00", 3: "ffff00"})

    def test_partial_reply_is_ignored(self):
        r = stp.parse_replies(f"\x1b]4;7;rgb:e5e5/e5e5/e5e5{ST}\x1b]4;8;rgb:7f7f/7f")
        self.assertEqual(r.palette, {7: "e5e5e5"})

    def test_nothing(self):
        r = stp.parse_replies("")
        self.assertEqual((r.palette, r.special, r.mode_report, r.xtversion, r.da1), ({}, {}, None, None, None))


class ModeTests(unittest.TestCase):
    def test_mode_from_luminance(self):
        for bg, want in {
            "000000": "dark", "1e1e2e": "dark", "282c34": "dark", "002b36": "dark",
            "ffffff": "light", "eff1f5": "light", "fdf6e3": "light", "c0c0c0": "light",
        }.items():
            with self.subTest(bg=bg):
                self.assertEqual(stp.mode_from_luminance(bg), want)
        self.assertIsNone(stp.mode_from_luminance(None))

    def test_mode_from_report(self):
        self.assertEqual(stp.mode_from_report(1), "dark")
        self.assertEqual(stp.mode_from_report(2), "light")
        self.assertIsNone(stp.mode_from_report(0))
        self.assertIsNone(stp.mode_from_report(None))
        r = stp.parse_replies("\x1b[?997;2n")
        self.assertEqual(stp.mode_from_report(r.mode_report), "light")

    def test_xterm_default(self):
        self.assertEqual(stp.xterm_default(1), "cd0000")
        self.assertEqual(stp.xterm_default(16), "000000")
        self.assertEqual(stp.xterm_default(196), "ff0000")
        self.assertEqual(stp.xterm_default(231), "ffffff")
        self.assertEqual(stp.xterm_default(232), "080808")
        self.assertEqual(stp.xterm_default(255), "eeeeee")


class RenderTests(unittest.TestCase):
    def full_replies(self):
        r = stp.Replies()
        r.palette = {i: stp.xterm_default(i) for i in range(256)}
        r.special = {10: "cdd6f4", 11: "eff1f5", 12: "f5e0dc", 17: "585b70", 19: "cdd6f4"}
        r.mode_report = 1
        r.xtversion = "a very long terminal name and version string 1.2.3-beta+build"
        r.da1 = "62;22;52;4;1;6;9;15;18;21;22;28;29"
        return r

    def test_fits_one_screen(self):
        env = {k: "x" * 40 for k in ("TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "COLORTERM",
                                    "COLORFGBG", "TMUX")}
        lines = stp.render(self.full_replies(), env, 0.123, True)
        self.assertLessEqual(len(lines), 39)
        for line in lines:
            self.assertLessEqual(len(visible(line)), 100, visible(line))
        text = "\n".join(visible(line) for line in lines)
        self.assertIn("mode: dark", text)
        self.assertIn("(differ)", text)
        self.assertIn("inside tmux", text)

    def test_labels(self):
        lines = stp.render(self.full_replies(), {}, 0.1, False)
        text = "\n".join(visible(line) for line in lines)
        for label in (" 0 black", " 9 red", "#ff0000", " 196 ff0000", " 255 eeeeee", "  16 000000"):
            self.assertIn(label, text)
        # every palette index is drawn on its own color
        for i in range(256):
            self.assertIn(f"\x1b[48;5;{i};", "\n".join(lines))
        # label color: black on light swatches, white on dark ones
        self.assertIn("\x1b[48;5;231;38;5;16m", "\n".join(lines))
        self.assertIn("\x1b[48;5;16;38;5;231m", "\n".join(lines))

    def test_no_replies(self):
        lines = stp.render(stp.Replies(), {}, 1.0, False)
        text = "\n".join(visible(line) for line in lines)
        self.assertIn("mode: unknown", text)
        self.assertIn("XTVERSION: no reply", text)
        self.assertIn("OSC 4: 0/256 replied", text)
        self.assertIn(" 196 ------", text)


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "needs a pty")
class LiveTests(unittest.TestCase):
    """Run the script in a pseudo-terminal, with or without a fake terminal."""

    def run_in_pty(self, respond, timeout="0.5", kill_signal=None):
        import pty
        import termios

        probe = (
            "import subprocess, sys, termios\n"
            f"p = subprocess.Popen([sys.executable, {str(SCRIPT)!r}, '--timeout', {timeout!r}])\n"
            "print('PID', p.pid, flush=True)\n"
            "rc = p.wait()\n"
            "a = termios.tcgetattr(0)\n"
            "print('RESULT', rc, bool(a[3] & termios.ICANON), bool(a[3] & termios.ECHO))\n"
        )
        env = {"PATH": os.environ.get("PATH", ""), "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        pid, master = pty.fork()
        if pid == 0:
            try:
                os.execve(sys.executable, [sys.executable, "-B", "-c", probe], env)
            finally:
                os._exit(127)
        out = b""
        answered = killed = False
        start = time.monotonic()
        try:
            while time.monotonic() - start < 10:
                ready, _, _ = select.select([master], [], [], 0.2)
                if not ready:
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
                if respond and not answered and b"\x1b[c" in out:
                    os.write(master, fake_terminal_replies(out.decode()).encode())
                    answered = True
                pid_match = re.search(rb"PID (\d+)", out)
                if kill_signal and not killed and pid_match and b"\x1b[c" in out:
                    # the query batch is out: the script is now waiting for replies
                    os.kill(int(pid_match.group(1)), kill_signal)
                    killed = True
        finally:
            os.close(master)
            _, status = os.waitpid(pid, 0)
        elapsed = time.monotonic() - start
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        text = out.decode("utf-8", "replace").replace("\r\n", "\n")
        # drop the queries the script sent, keep what it printed
        return text.split("\x1b[c", 1)[-1], elapsed

    def test_fake_terminal(self):
        text, elapsed = self.run_in_pty(respond=True, timeout="5")
        self.assertLess(elapsed, 4, "should stop at the DA1 reply, not at the timeout")
        lines = [visible(line) for line in text.splitlines() if line and not line.startswith("RESULT")]
        plain = "\n".join(lines)
        self.assertIn("RESULT 0 True True", text)  # canonical mode and echo restored
        self.assertIn("mode: dark", plain)
        self.assertIn("CSI ?996n report: dark", plain)
        self.assertIn("OSC 11 bg #1e1e2e", plain)
        self.assertIn("fg(10) #cdd6f4", plain)
        self.assertIn("sel-bg(17) no reply", plain)
        self.assertIn("XTVERSION: fake-term 1.0", plain)
        self.assertIn("DA1: ?62;22c", plain)
        self.assertIn("OSC 4: 256/256 replied", plain)
        self.assertIn("  1 red", plain)
        self.assertIn("#ff5555", plain)
        self.assertIn(" 196 ff0000", plain)
        self.assertIn(" 255 eeeeee", plain)
        self.assertLessEqual(len(lines), 40)
        self.assertLessEqual(max(len(line) for line in lines), 100)

    def test_signal_during_query_restores_terminal(self):
        import signal

        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            with self.subTest(signal=sig.name):
                text, elapsed = self.run_in_pty(respond=False, timeout="5", kill_signal=sig)
                self.assertLess(elapsed, 4, "should stop at the signal, not at the timeout")
                # killed by the signal itself, with canonical mode and echo back on
                self.assertIn(f"RESULT {-sig} True True", text)
                self.assertNotIn("Traceback", text)

    def test_no_terminal_replies_times_out(self):
        text, elapsed = self.run_in_pty(respond=False, timeout="0.3")
        self.assertLess(elapsed, 5)
        plain = visible(text)
        self.assertIn("RESULT 0 True True", text)
        self.assertIn("mode: unknown", plain)
        self.assertIn("OSC 4: 0/256 replied", plain)
        self.assertIn("XTVERSION: no reply", plain)


def fake_terminal_replies(sent):
    """Answer the queries in `sent` like a dark-themed terminal would.

    Mixes BEL and ST terminators and 2- and 4-digit channels; never answers
    OSC 17/19.
    """
    palette = {i: stp.xterm_default(i) for i in range(256)}
    palette[1] = "ff5555"
    replies = []
    for m in re.finditer(r"\x1b\]4;(\d+);\?\x1b\\", sent):
        i = int(m.group(1))
        h = palette[i]
        if i % 2:
            replies.append(f"\x1b]4;{i};rgb:{h[0:2]}/{h[2:4]}/{h[4:6]}{ST}")
        else:
            replies.append(f"\x1b]4;{i};rgb:{h[0:2] * 2}/{h[2:4] * 2}/{h[4:6] * 2}{BEL}")
    specials = {"10": "cdcd/d6d6/f4f4", "11": "1e1e/1e1e/2e2e", "12": "f5f5/e0e0/dcdc"}
    for m in re.finditer(r"\x1b\](\d+);\?\x1b\\", sent):
        if m.group(1) in specials:
            replies.append(f"\x1b]{m.group(1)};rgb:{specials[m.group(1)]}{ST}")
    if "\x1b[?996n" in sent:
        replies.append("\x1b[?997;1n")
    if "\x1b[>0q" in sent:
        replies.append(f"\x1bP>|fake-term 1.0{ST}")
    replies.append("\x1b[?62;22c")
    return "".join(replies)


if __name__ == "__main__":
    unittest.main()
