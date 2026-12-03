"""Offline theme tests. Run with uv run --with textual==8.2.8 this_file.py."""

import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from rich.color import Color
from textual.widgets import Button, Checkbox


spec = importlib.util.spec_from_file_location(
    "update_inputs", Path(__file__).with_name("update-inputs.py")
)
updater = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = updater
spec.loader.exec_module(updater)


class ThemeTests(unittest.IsolatedAsyncioTestCase):
    async def test_themes_mount_and_toggle_without_changing_update_state(self):
        for theme in updater.UPDATE_THEMES:
            with self.subTest(theme=theme):
                app = updater.UpdateInputsApp(
                    {"neru"}, updater.SystemTarget("Linux", "nixvac"), theme=theme
                )
                async with app.run_test(size=(150, 40)) as pilot:
                    self.assertEqual(app.theme, f"subvox-{theme}")
                    self.assertEqual(app.current_theme.dark, theme == "dark")
                    self.assertEqual(app.selected_inputs(), ("neru",))
                    candidate = Path("/unused/candidate.lock")
                    app.candidate = candidate
                    app.validated = True
                    app.set_busy(True)
                    await pilot.press("t")
                    self.assertEqual(
                        app.theme, "subvox-light" if theme == "dark" else "subvox-dark"
                    )
                    self.assertEqual(app.selected_inputs(), ("neru",))
                    self.assertEqual(app.candidate, candidate)
                    self.assertTrue(app.validated)
                    self.assertTrue(app.busy)
                    self.assertTrue(app.query_one("#generate", Button).disabled)
                    self.assertTrue(app.query_one("#input-neru", Checkbox).disabled)
                    await pilot.press("t")
                    self.assertEqual(app.theme, f"subvox-{theme}")

    def test_base_colors_are_in_the_standard_256_palette(self):
        palette = {
            Color.from_ansi(index).get_truecolor().hex for index in range(16, 256)
        }
        for theme in updater.UPDATE_THEMES.values():
            for name in (
                "primary", "secondary", "accent", "foreground", "background",
                "surface", "panel", "success", "warning", "error",
            ):
                self.assertIn(getattr(theme, name), palette, (theme.name, name))
            for color in theme.variables.values():
                self.assertIn(color, palette)

    def test_cli_theme_and_selection(self):
        for theme in updater.UPDATE_THEMES:
            with patch.object(sys, "argv", ["update", "--theme", theme, "core"]):
                with patch.object(updater, "UpdateInputsApp") as app:
                    updater.main()
            self.assertEqual(app.call_args.args[0], set(updater.CORE))
            self.assertEqual(app.call_args.kwargs, {"theme": theme})
            app.return_value.run.assert_called_once_with()

    def test_default_auto_detects(self):
        for mode in updater.UPDATE_THEMES:
            with patch.object(updater, "detect_terminal_theme", return_value=mode):
                app = updater.UpdateInputsApp(
                    set(), updater.SystemTarget("Linux", "nixvac")
                )
            self.assertEqual(app.theme, f"subvox-{mode}")

    def test_explicit_theme_skips_detection(self):
        with patch.object(updater, "detect_terminal_theme") as detect:
            updater.UpdateInputsApp(
                set(), updater.SystemTarget("Linux", "nixvac"), theme="light"
            )
        detect.assert_not_called()

    def test_cli_defaults_to_auto(self):
        with patch.object(sys, "argv", ["update"]):
            with patch.object(updater, "UpdateInputsApp") as app:
                updater.main()
        self.assertEqual(app.call_args.kwargs, {"theme": "auto"})


class DetectionTests(unittest.TestCase):
    def test_terminal_background_takes_priority_over_environment(self):
        for background, expected in (
            ((1, 1, 1), "light"),
            ((0.9, 0.9, 0.8), "light"),
            ((0, 0, 0), "dark"),
            ((0.1, 0.1, 0.2), "dark"),
        ):
            with self.subTest(background=background):
                with patch.object(
                    updater, "query_terminal_background", return_value=background
                ), patch.dict(updater.os.environ, {"COLORFGBG": "0;15"}):
                    self.assertEqual(updater.detect_terminal_theme(), expected)

    def test_environment_fallback(self):
        for value, expected in (
            ("15;0", "dark"), ("0;15", "light"),
            ("0;default;255", "light"), ("15;234", "dark"),
            ("", "dark"), ("invalid", "dark"), ("0;256", "dark"),
            ("0;-1", "dark"),
        ):
            with self.subTest(value=value):
                with patch.object(
                    updater, "query_terminal_background", return_value=None
                ), patch.dict(updater.os.environ, {"COLORFGBG": value}):
                    self.assertEqual(updater.detect_terminal_theme(), expected)

    def query_background(self, response, timeout=False):
        data = io.BytesIO(response)
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stdout, "isatty", return_value=True),
            patch("builtins.open") as open_terminal,
            patch.object(updater.select, "select") as select_input,
            patch.object(updater.termios, "tcgetattr", return_value=["saved"]),
            patch.object(updater.tty, "setcbreak"),
            patch.object(updater.termios, "tcsetattr") as restore,
        ):
            terminal = open_terminal.return_value.__enter__.return_value
            terminal.fileno.return_value = 42
            terminal.read.side_effect = data.read
            # The first select checks for pending user input, before the query.
            calls = iter([([], [], [])])
            select_input.side_effect = lambda *_: next(
                calls, ([], [], []) if timeout else ([42], [], [])
            )
            result = updater.query_terminal_background()
            terminal.write.assert_called_once_with(b"\x1b]11;?\x1b\\")
            restore.assert_called_once_with(42, updater.termios.TCSANOW, ["saved"])
            return result

    def test_query_accepts_both_terminators_and_rgb_widths(self):
        for response, expected in (
            (b"\x1b]11;rgb:ffff/ffff/ffff\x07", (1, 1, 1)),
            (b"\x1b]11;rgb:00/00/00\x1b\\", (0, 0, 0)),
            (b"\x1b]11;rgb:f/0/0\x07", (1, 0, 0)),
        ):
            with self.subTest(response=response):
                self.assertEqual(self.query_background(response), expected)

    def test_query_timeout_and_malformed_reply_restore_terminal(self):
        self.assertIsNone(self.query_background(b"", timeout=True))
        self.assertIsNone(self.query_background(b"not a color\x07"))

    def test_non_interactive_query_does_not_open_terminal(self):
        with patch.object(sys.stdin, "isatty", return_value=False):
            with patch("builtins.open") as open_terminal:
                self.assertIsNone(updater.query_terminal_background())
        open_terminal.assert_not_called()


def tarball_lock(url: str, nar_hash: str) -> dict:
    # Every other direct input stays on the same github rev.
    others = {
        name: {"locked": {"type": "github", "rev": "0123456789abcdef0123"}}
        for name in updater.ALL_INPUTS
        if name != "rex"
    }
    return {
        "nodes": {
            **others,
            "rex": {
                "inputs": {"nixpkgs": ["nixpkgs"]},
                "locked": {
                    "lastModified": 1796314905,
                    "narHash": nar_hash,
                    "type": "tarball",
                    "url": url,
                },
                "original": {
                    "type": "tarball",
                    "url": "https://pkgs.superlogical.com/rex/nix/stable.tar.gz",
                },
            },
            "root": {"inputs": {name: name for name in updater.ALL_INPUTS}},
        },
        "root": "root",
        "version": 7,
    }


class LockChangeTests(unittest.TestCase):
    OLD_URL = "https://pkgs.superlogical.com/rex/nix/stable/1.0.1.tar.gz"
    NEW_URL = "https://pkgs.superlogical.com/rex/nix/stable/1.0.2.tar.gz"
    OLD_HASH = "sha256-XsMHbwTwIsvGv53ffvOh1uXjt6u3FiDJWQxrCCQEXO0="
    NEW_HASH = "sha256-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefgh="

    def describe(self, old: dict, new: dict) -> list[str]:
        with tempfile.TemporaryDirectory() as directory:
            old_path = Path(directory, "old.lock")
            new_path = Path(directory, "new.lock")
            old_path.write_text(json.dumps(old), encoding="utf-8")
            new_path.write_text(json.dumps(new), encoding="utf-8")
            return updater.describe_lock_changes(old_path, new_path)

    def test_tarball_url_change_is_a_direct_change(self):
        lines = self.describe(
            tarball_lock(self.OLD_URL, self.OLD_HASH),
            tarball_lock(self.NEW_URL, self.NEW_HASH),
        )
        direct = lines[1 : lines.index("All changed lock nodes:")]
        self.assertEqual(
            direct,
            [
                f"  rex: {self.OLD_URL} (sha256-XsMHbwTw)"
                f" -> {self.NEW_URL} (sha256-AbCdEfGh)"
            ],
        )
        self.assertNotIn("unlocked", "\n".join(lines))

    def test_tarball_same_url_new_hash_is_a_direct_change(self):
        lines = self.describe(
            tarball_lock(self.OLD_URL, self.OLD_HASH),
            tarball_lock(self.OLD_URL, self.NEW_HASH),
        )
        self.assertIn(
            f"  rex: {self.OLD_URL} (sha256-XsMHbwTw)"
            f" -> {self.OLD_URL} (sha256-AbCdEfGh)",
            lines,
        )
        self.assertNotIn("  no direct revision changes", lines)

    def test_github_rev_display_is_unchanged(self):
        node = {"locked": {"rev": "0123456789abcdef0123", "narHash": "sha256-x"}}
        self.assertEqual(updater.locked_summary(node), "0123456789ab")


if __name__ == "__main__":
    unittest.main()
