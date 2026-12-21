#!/usr/bin/env python3
"""
show the terminal's 256-color palette and light/dark mode on one screen.

The output is made for a screenshot that an agent reads: it fits in about
100 columns x 40 rows, and every swatch carries its index and the exact
hex color that the terminal reports for it (OSC 4).

Queries (sent in one batch, DA1 last as the "all replies are in" sentinel,
with a short timeout; an unanswered query shows "no reply"):
    OSC 4;0..255;?          palette colors
    OSC 10/11/12;?          default foreground / background / cursor
    OSC 17/19;?             selection background / foreground
    CSI ?996n               color scheme report (CSI ?997;1n dark, ?997;2n light)
    CSI >0q                 XTVERSION (terminal name and version)
    CSI c                   DA1 (primary device attributes)
Environment: TERM, TERM_PROGRAM(_VERSION), COLORTERM, COLORFGBG, TMUX, STY.

usage:
    show-terminal-palette.py [--timeout SECONDS]

Python 3 standard library only; Linux and macOS.
"""

from __future__ import annotations

import argparse
import os
import re
import select
import signal
import sys
import termios
import time
from dataclasses import dataclass, field

ANSI_NAMES = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"]
SPECIAL_NAMES = {10: "fg", 11: "bg", 12: "cursor", 17: "sel-bg", 19: "sel-fg"}

# xterm's default palette 0-15; used only to pick a label color for a swatch
# that the terminal did not report.
XTERM_16 = [
    "000000", "cd0000", "00cd00", "cdcd00", "0000ee", "cd00cd", "00cdcd", "e5e5e5",
    "7f7f7f", "ff0000", "00ff00", "ffff00", "5c5cff", "ff00ff", "00ffff", "ffffff",
]
CUBE_LEVELS = [0, 95, 135, 175, 215, 255]

ESC = "\x1b"
ST = ESC + "\\"
SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

# Replies. Strings come from the reply bytes decoded as UTF-8.
OSC_RE = re.compile(r"\x1b\](\d+);([^\x07\x1b]*)(?:\x07|\x1b\\)")
XTVERSION_RE = re.compile(r"\x1bP>\|([^\x1b]*)\x1b\\")
MODE_RE = re.compile(r"\x1b\[\?997;(\d+)n")
DA1_RE = re.compile(r"\x1b\[\?([\d;]*)c")

RGB_RE = re.compile(r"rgb:([0-9a-f]{1,4})/([0-9a-f]{1,4})/([0-9a-f]{1,4})", re.I)
RGBA_RE = re.compile(r"rgba:([0-9a-f]{1,4})/([0-9a-f]{1,4})/([0-9a-f]{1,4})/[0-9a-f]{1,4}", re.I)
HASH_RE = re.compile(r"#((?:[0-9a-f]{3}){1,4})", re.I)

WIDTH = 100  # target screen size, also checked by the tests
CELL = 11  # one palette swatch: " 196 ff0000"
PER_LINE = 9  # swatches per line in the cube and grayscale grids


@dataclass
class Replies:
    palette: dict[int, str] = field(default_factory=dict)  # index -> "rrggbb"
    special: dict[int, str] = field(default_factory=dict)  # OSC 10/11/12/17/19 -> "rrggbb"
    mode_report: int | None = None  # Ps of CSI ?997;Ps n
    xtversion: str | None = None
    da1: str | None = None


# --- parsing ---------------------------------------------------------------


def _scale(digits: str) -> int:
    """Scale a 1-4 digit hex channel (X11 rgb: form) to 0-255."""
    return round(int(digits, 16) * 255 / (16 ** len(digits) - 1))


def parse_color(spec: str) -> str | None:
    """Parse an X11 color reply (rgb:R/G/B, rgba:R/G/B/A, #RGB...) to "rrggbb"."""
    spec = spec.strip()
    m = RGB_RE.fullmatch(spec) or RGBA_RE.fullmatch(spec)
    if m:
        chans = [_scale(c) for c in m.groups()]
    else:
        m = HASH_RE.fullmatch(spec)
        if not m:
            return None
        h = m.group(1)
        n = len(h) // 3
        # "#" form keeps the most significant bits: #f00 is f0/00/00.
        chans = [int(h[k * n : k * n + n].ljust(2, "0")[:2], 16) for k in range(3)]
    return "".join(f"{c:02x}" for c in chans)


def parse_replies(data: str) -> Replies:
    """Parse everything the terminal sent back. Unknown bytes are ignored."""
    r = Replies()
    for m in OSC_RE.finditer(data):
        code, payload = int(m.group(1)), m.group(2)
        if code == 4:
            # "N;spec" and, in some terminals, "N;spec;M;spec;..."
            parts = payload.split(";")
            for idx, spec in zip(parts[0::2], parts[1::2]):
                color = parse_color(spec)
                if idx.isdigit() and int(idx) < 256 and color:
                    r.palette[int(idx)] = color
        elif code in SPECIAL_NAMES:
            color = parse_color(payload)
            if color:
                r.special[code] = color
    if m := XTVERSION_RE.search(data):
        r.xtversion = m.group(1)
    if m := MODE_RE.search(data):
        r.mode_report = int(m.group(1))
    if m := DA1_RE.search(data):
        r.da1 = m.group(1)
    return r


# --- color math ------------------------------------------------------------


def luminance(hexcolor: str) -> float:
    """WCAG relative luminance of "rrggbb", 0 (black) to 1 (white)."""

    def lin(c: int) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hexcolor[k : k + 2], 16) for k in (0, 2, 4))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def is_light(hexcolor: str) -> bool:
    """True when black text has more contrast on this color than white text."""
    return luminance(hexcolor) > 0.179


def mode_from_luminance(bg: str | None) -> str | None:
    return None if bg is None else ("light" if is_light(bg) else "dark")


def mode_from_report(ps: int | None) -> str | None:
    return {1: "dark", 2: "light"}.get(ps)


def xterm_default(i: int) -> str:
    if i < 16:
        return XTERM_16[i]
    if i < 232:
        i -= 16
        return "".join(f"{CUBE_LEVELS[v]:02x}" for v in (i // 36, i // 6 % 6, i % 6))
    v = 8 + 10 * (i - 232)
    return f"{v:02x}" * 3


# --- terminal queries --------------------------------------------------------


def build_queries() -> str:
    q = [f"{ESC}]4;{i};?{ST}" for i in range(256)]
    q += [f"{ESC}]{n};?{ST}" for n in SPECIAL_NAMES]
    q += [f"{ESC}[?996n", f"{ESC}[>0q", f"{ESC}[c"]  # DA1 last: the sentinel
    return "".join(q)


# Signals whose default action would kill the process past the finally block
# that restores the terminal.
QUERY_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


class _Signaled(BaseException):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _on_signal(signum, frame):
    raise _Signaled(signum)


def query_terminal(timeout: float, path: str = "/dev/tty") -> str:
    """Send all queries to the terminal and return its replies.

    The terminal is in non-canonical, no-echo mode only while querying, and
    its settings are always restored (pending input, such as late replies,
    is flushed then). Reading stops at the DA1 reply plus a short grace
    period for out-of-order replies, or at the timeout.

    SIGTERM, SIGHUP and SIGQUIT (unless ignored) are caught while querying:
    the terminal is restored, then the signal is sent again with the
    previous handler back in place.
    """
    buf = b""
    signum = None
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    try:
        old = termios.tcgetattr(fd)
        handlers = {}
        try:
            try:
                for s in QUERY_SIGNALS:
                    if signal.getsignal(s) is not signal.SIG_IGN:
                        handlers[s] = signal.signal(s, _on_signal)
                new = termios.tcgetattr(fd)
                new[3] &= ~(termios.ICANON | termios.ECHO)
                new[6][termios.VMIN] = 0
                new[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, new)

                out = build_queries().encode()
                while out:
                    out = out[os.write(fd, out) :]

                deadline = time.monotonic() + timeout
                grace_end = None
                while True:
                    now = time.monotonic()
                    end = deadline if grace_end is None else min(deadline, grace_end)
                    if now >= end:
                        break
                    ready, _, _ = select.select([fd], [], [], end - now)
                    if not ready:
                        continue
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    buf += chunk
                    if DA1_RE.search(buf.decode("utf-8", "replace")):
                        grace_end = time.monotonic() + 0.05
            except _Signaled as e:
                signum = e.signum
        finally:
            # No signal handler may interrupt the restore.
            signal.pthread_sigmask(signal.SIG_BLOCK, handlers)
            termios.tcsetattr(fd, termios.TCSAFLUSH, old)
            for s, h in handlers.items():
                signal.signal(s, h)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, handlers)
    finally:
        os.close(fd)
    if signum is not None:
        os.kill(os.getpid(), signum)
        sys.exit(128 + signum)  # the previous handler did not end the process
    return buf.decode("utf-8", "replace")


# --- rendering ---------------------------------------------------------------


def _swatch(i: int, text: str, r: Replies, truecolor: bool) -> str:
    """Text on palette color i, in black or white, whichever reads better."""
    light = is_light(r.palette.get(i) or xterm_default(i))
    if truecolor:
        fg = "38;2;0;0;0" if light else "38;2;255;255;255"
    else:
        fg = "38;5;16" if light else "38;5;231"
    return f"{ESC}[48;5;{i};{fg}m{text}{ESC}[0m"


def _hex(r: Replies, i: int) -> str:
    return r.palette.get(i, "------")


def _grid(first: int, last: int, r: Replies, truecolor: bool) -> list[str]:
    cells = [_swatch(i, f" {i:>3} {_hex(r, i)}", r, truecolor) for i in range(first, last + 1)]
    return ["".join(cells[k : k + PER_LINE]) for k in range(0, len(cells), PER_LINE)]


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 3] + "..."


def render(r: Replies, env: dict[str, str], elapsed: float, truecolor: bool) -> list[str]:
    lines = []

    def envval(k: str) -> str:
        return _clip(env[k], 22) if k in env else "(unset)"

    prog = envval("TERM_PROGRAM")
    if "TERM_PROGRAM_VERSION" in env:
        prog = _clip(f"{prog} {env['TERM_PROGRAM_VERSION']}", 22)
    lines.append(_clip(
        f"TERM={envval('TERM')}  TERM_PROGRAM={prog}  "
        f"COLORTERM={envval('COLORTERM')}  COLORFGBG={envval('COLORFGBG')}",
        WIDTH - 1,
    ))

    reported = mode_from_report(r.mode_report)
    bg = r.special.get(11)
    computed = mode_from_luminance(bg)
    mode = reported or computed or "unknown"
    if bg:
        bgtext = f"OSC 11 bg #{bg} luminance {luminance(bg):.3f}: {computed}"
    else:
        bgtext = "OSC 11 bg: no reply"
    line = f"{ESC}[1mmode: {mode}{ESC}[0m   CSI ?996n report: {reported or 'no reply'}   {bgtext}"
    if reported and computed and reported != computed:
        line += "  (differ)"
    lines.append(line)

    lines.append(
        "  ".join(
            f"{name}({n}) " + (f"#{r.special[n]}" if n in r.special else "no reply")
            for n, name in SPECIAL_NAMES.items()
        )
    )
    xtv = _clip(r.xtversion, 34) if r.xtversion is not None else "no reply"
    da1 = _clip(f"?{r.da1}c", 16) if r.da1 is not None else "no reply"
    lines.append(_clip(
        f"XTVERSION: {xtv}   DA1: {da1}   OSC 4: {len(r.palette)}/256 replied   {elapsed:.2f}s",
        WIDTH - 1,
    ))
    if "TMUX" in env or "STY" in env:
        mux = "tmux" if "TMUX" in env else "screen"
        lines.append(f"inside {mux}: {mux} answers these queries with its own palette, not the outer terminal's")

    # 0-15: two rows of 8, each swatch two lines tall (name, then hex).
    for label, base in (("normal", 0), ("bright", 8)):
        top = "".join(
            _swatch(i, f" {i:>2} {ANSI_NAMES[i - base]}".ljust(CELL), r, truecolor)
            for i in range(base, base + 8)
        )
        bottom = "".join(
            _swatch(i, (f" #{r.palette[i]}" if i in r.palette else " no reply").ljust(CELL), r, truecolor)
            for i in range(base, base + 8)
        )
        lines.append(f"{label:<8}{top}")
        lines.append(f"{f'{base}-{base + 7}':<8}{bottom}")

    lines.append("cube 16-231 (16 + 36*r + 6*g + b), each swatch: index rrggbb (------: no reply)")
    lines += _grid(16, 231, r, truecolor)
    lines.append("grayscale 232-255, each swatch: index rrggbb")
    lines += _grid(232, 255, r, truecolor)
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Show the terminal's 256-color palette and light/dark mode, for a screenshot."
    )
    ap.add_argument(
        "--timeout", type=float, default=1.0, help="seconds to wait for replies (default 1.0)"
    )
    args = ap.parse_args()

    if not sys.stdout.isatty():
        print("error: stdout is not a terminal; run this in the terminal to inspect", file=sys.stderr)
        return 1

    start = time.monotonic()
    try:
        data = query_terminal(args.timeout)
    except OSError as e:
        print(f"error: cannot query the terminal through /dev/tty: {e}", file=sys.stderr)
        return 1
    elapsed = time.monotonic() - start

    env = {k: v for k, v in os.environ.items() if k in (
        "TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION", "COLORTERM", "COLORFGBG", "TMUX", "STY"
    )}
    truecolor = env.get("COLORTERM", "").lower() in ("truecolor", "24bit")
    print("\n".join(render(parse_replies(data), env, elapsed, truecolor)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
