"""Run with uv run --with tomlkit --python 3.14 python -B -m unittest discover -s tests."""

import importlib.util
import io
import json
import plistlib
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, mock_open, patch

import tomlkit

spec = importlib.util.spec_from_file_location(
    "apply_my_ai_settings", Path(__file__).resolve().parents[1] / "bin/apply_my_ai_settings.py"
)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.files = {
            app.AI_PROXY_CONFIG: json.dumps({
                "base_url": "https://gateway.example.test",
                "api_key": "test-new-key",
            }),
            app.CODEX_CONFIG: '# keep comment\nmodel = "keep-model"\n'
            '[model_providers.other]\nname = "keep-provider"\n'
            '[model_providers.aivac]\nenv_key = "OLD_ENV"\n'
            'experimental_bearer_token = "test-old-codex-key"\n',
            app.CLAUDE_SETTINGS: json.dumps({
                "enabledPlugins": {"keep-plugin": True},
                "env": {"KEEP": "keep-value", "ANTHROPIC_AUTH_TOKEN": "test-old-claude-key"},
            }),
            app.PI_MODELS: json.dumps({
                "providers": {"other": {"baseUrl": "https://other.example.test"}},
            }),
            app.PI_AUTH: '{"other": {"key": "test-saved-pi-key"}}',
            app.GROK_CONFIG: '# keep Grok comment\n[models]\ndefault = "old-model"\n'
            'temperature = 0.7\n[ui]\ntheme = "keep-theme"\n'
            '[model.other]\nmodel = "keep-model"\n'
            '[model.proxy]\napi_key = "test-old-grok-key"\nenv_key = "OLD_KEY"\n',
        }
        self.writes = []
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(Path, "is_file", lambda path: path in self.files).start()
        patch.object(Path, "exists", lambda path: path in self.files).start()
        patch.object(Path, "is_symlink", return_value=False).start()
        patch.object(Path, "read_text", lambda path: self.files[path]).start()
        patch.object(Path, "write_text", lambda path, text: self.write(path, text)).start()
        self.chmod = patch.object(Path, "chmod").start()
        self.mkdir = patch.object(Path, "mkdir").start()
        self.open = patch.object(Path, "open").start()
        self.os_chmod = patch.object(app.os, "chmod").start()
        self.unlink = patch.object(Path, "unlink", autospec=True).start()
        self.unlink.side_effect = lambda path: self.files.pop(path)
        self.plugin_check = patch.object(app, "ensure_pi_anthropic_plugin_absent", return_value=True).start()

    def write(self, path, text):
        self.files[path] = text
        self.writes.append(path)

    def run_gateway(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_gateway(state)
        return state

    def test_merge_and_rotation_preserve_unrelated_settings(self):
        self.assertEqual(self.run_gateway().failures, 0)
        codex = tomlkit.parse(self.files[app.CODEX_CONFIG])
        self.assertEqual(codex["model_provider"], "aivac")
        self.assertEqual(codex["model"], "keep-model")
        self.assertEqual(codex["model_providers"]["other"]["name"], "keep-provider")
        self.assertIn("# keep comment", self.files[app.CODEX_CONFIG])
        provider = codex["model_providers"]["aivac"]
        self.assertEqual(provider["name"], "AIVAC")
        self.assertEqual(provider["experimental_bearer_token"], "test-new-key")
        self.assertEqual(provider["base_url"], "https://gateway.example.test/v1")
        self.assertEqual(provider["wire_api"], "responses")
        self.assertFalse(provider["requires_openai_auth"])
        self.assertTrue(provider["supports_websockets"])
        self.assertNotIn("env_key", provider)
        claude = json.loads(self.files[app.CLAUDE_SETTINGS])
        self.assertEqual(claude["enabledPlugins"], {"keep-plugin": True})
        self.assertEqual(claude["env"], {
            "KEEP": "keep-value",
            "ANTHROPIC_BASE_URL": "https://gateway.example.test",
            "ANTHROPIC_AUTH_TOKEN": "test-new-key",
            "ANTHROPIC_API_KEY": "",
        })
        before = len(self.writes)
        self.assertEqual(self.run_gateway().failures, 0)
        self.assertEqual(len(self.writes), before)
        for secret in ("test-new-key", "test-old-codex-key", "test-old-claude-key"):
            self.assertNotIn(secret, self.output.getvalue())

    def test_dry_run_has_no_writes_or_secret_output(self):
        before = self.files.copy()
        self.assertEqual(self.run_gateway(dry_run=True).failures, 0)
        self.assertEqual(before, self.files)
        self.chmod.assert_not_called()
        self.mkdir.assert_not_called()
        self.open.assert_not_called()
        self.unlink.assert_not_called()
        for secret in ("test-new-key", "test-old-codex-key", "test-old-claude-key"):
            self.assertNotIn(secret, self.output.getvalue())

    def test_invalid_input_leaves_both_configs_untouched(self):
        for value in (None, [], {}, {"api_key": ""}, {"api_key": 123},
                      {"api_key": "YOUR_GATEWAY_KEY"},
                      {"api_key": "test-new-key", "base_url": "file:///tmp/gateway"},
                      {"api_key": "test-new-key", "base_url": "https://user:secret@host"},
                      {"api_key": "test-new-key", "base_url": "https://host?key=secret"},
                      {"api_key": "test-new-key", "base_url": "https://host:invalid"}):
            with self.subTest(value=value):
                self.files[app.AI_PROXY_CONFIG] = json.dumps(value)
                before = self.files.copy()
                self.assertEqual(self.run_gateway().failures, 1)
                self.assertEqual(self.files, before)
        self.assertEqual(self.writes, [])

    def test_unreadable_or_malformed_proxy_file(self):
        for error in (FileNotFoundError(), PermissionError(), UnicodeDecodeError("utf8", b"x", 0, 1, "invalid")):
            with patch.object(Path, "read_text", side_effect=error):
                self.assertEqual(self.run_gateway().failures, 1)
        self.files[app.AI_PROXY_CONFIG] = '{"api_key": "test-new-key", invalid}'
        self.assertEqual(self.run_gateway().failures, 1)
        self.assertEqual(self.writes, [])
        self.assertNotIn("test-new-key", self.output.getvalue())

    def test_url_suffixes(self):
        for suffix in ("", "/", "/v1", "/v1/"):
            self.files[app.AI_PROXY_CONFIG] = json.dumps({
                "api_key": "test-new-key", "base_url": "https://gateway.example.test" + suffix,
            })
            self.assertEqual(self.run_gateway().failures, 0)
            codex = tomlkit.parse(self.files[app.CODEX_CONFIG])
            self.assertEqual(codex["model_providers"]["aivac"]["base_url"], "https://gateway.example.test/v1")
            claude = json.loads(self.files[app.CLAUDE_SETTINGS])
            self.assertEqual(claude["env"]["ANTHROPIC_BASE_URL"], "https://gateway.example.test")

    def test_codex_model_settings_preserve_provider_without_leaking_token(self):
        before = tomlkit.parse(self.files[app.CODEX_CONFIG])
        with redirect_stdout(self.output):
            state = app.State(False)
            app.setting_codex_model(state)
        self.assertEqual(state.failures, 0)
        config = tomlkit.parse(self.files[app.CODEX_CONFIG])
        self.assertEqual(config["model"], "gpt-6.3-astra")
        self.assertEqual(config["model_reasoning_effort"], "high")
        self.assertEqual(config["model_providers"], before["model_providers"])
        self.assertNotIn("test-old-codex-key", self.output.getvalue())

    def test_missing_claude_settings_created_privately(self):
        self.files.pop(app.CLAUDE_SETTINGS)
        stream = io.StringIO()
        self.open.return_value.__enter__.return_value = stream
        with redirect_stdout(self.output):
            result = app.ensure_entry(
                app.State(False), app.CLAUDE_SETTINGS, ["env", "ANTHROPIC_AUTH_TOKEN"],
                "test-new-key", "claude", sensitive=True, create=True,
            )
        self.assertTrue(result)
        self.open.assert_called_once_with("x", encoding="utf-8")
        self.assertEqual(json.loads(stream.getvalue())["env"]["ANTHROPIC_AUTH_TOKEN"], "test-new-key")
        if not app.WINDOWS:
            self.os_chmod.assert_called_once_with(app.CLAUDE_SETTINGS, 0o600)
        self.assertNotIn("test-new-key", self.output.getvalue())

    def test_bad_claude_config_is_preserved(self):
        for text in ("[]", '{"env": invalid}'):
            self.files[app.CLAUDE_SETTINGS] = text
            self.assertEqual(self.run_gateway().failures, 1)
            self.assertEqual(self.files[app.CLAUDE_SETTINGS], text)

    def test_pi_builtin_overrides_and_auth_clearing(self):
        with redirect_stdout(self.output):
            app.setting_pi_gateway(app.State(False), "https://gateway.example.test", "test-new-key")
        providers = json.loads(self.files[app.PI_MODELS])["providers"]
        self.assertEqual(providers["other"], {"baseUrl": "https://other.example.test"})
        self.assertEqual(providers["openai"], {
            "baseUrl": "https://gateway.example.test/v1", "apiKey": "test-new-key",
        })
        self.assertEqual(providers["xai"], {
            "baseUrl": "https://gateway.example.test/v1", "apiKey": "test-new-key",
        })
        self.assertEqual(providers["anthropic"], {
            "baseUrl": "https://gateway.example.test", "apiKey": "test-new-key",
            "authHeader": True, "headers": {"x-api-key": ""},
        })
        self.assertEqual(self.files[app.PI_AUTH], "{}\n")
        self.unlink.assert_not_called()
        for private in ("test-new-key", "test-saved-pi-key", "gateway.example.test"):
            self.assertNotIn(private, self.output.getvalue())

    def test_pi_dry_run_keeps_credentials(self):
        state = self.run_gateway(dry_run=True)
        self.assertEqual(state.failures, 0)
        self.assertIn(app.PI_AUTH, self.files)
        self.assertIn("all saved provider credentials", self.output.getvalue())
        self.unlink.assert_not_called()

    def test_missing_pi_auth_is_created(self):
        self.files.pop(app.PI_AUTH)
        self.assertEqual(self.run_gateway().failures, 0)
        self.assertEqual(self.files[app.PI_AUTH], "{}\n")
        self.assertIn(f"created {app.PI_AUTH}", self.output.getvalue())

    def test_missing_pi_auth_dry_run_reports_creation(self):
        self.files.pop(app.PI_AUTH)
        self.assertEqual(self.run_gateway(dry_run=True).failures, 0)
        self.assertNotIn(app.PI_AUTH, self.files)
        self.assertIn(f"create {app.PI_AUTH}", self.output.getvalue())

    def test_pi_key_syntax_is_literal(self):
        with redirect_stdout(self.output):
            app.setting_pi_gateway(app.State(False), "https://gateway.example.test", "!${TEST_KEY}$suffix")
        providers = json.loads(self.files[app.PI_MODELS])["providers"]
        for name in ("openai", "xai", "anthropic"):
            self.assertEqual(providers[name]["apiKey"], "$!$${TEST_KEY}$$suffix")

    def test_missing_pi_models_created_before_auth_clearing(self):
        self.files.pop(app.PI_MODELS)

        @contextmanager
        def open_file(path, mode, encoding):
            self.assertEqual((path, mode, encoding), (app.PI_MODELS, "x", "utf-8"))
            stream = io.StringIO()
            yield stream
            self.files[path] = stream.getvalue()

        def write(path, text):
            if path == app.PI_AUTH:
                providers = json.loads(self.files[app.PI_MODELS])["providers"]
                self.assertEqual(set(providers), {"openai", "xai", "anthropic"})
            self.write(path, text)

        with patch.object(Path, "open", open_file), patch.object(Path, "write_text", write):
            self.assertEqual(self.run_gateway().failures, 0)
        if not app.WINDOWS:
            self.os_chmod.assert_called_once_with(app.PI_MODELS, 0o600)
        self.assertEqual(self.files[app.PI_AUTH], "{}\n")
        self.unlink.assert_not_called()

    def test_failed_pi_write_keeps_credentials(self):
        def write(path, text):
            if path == app.PI_MODELS and '"anthropic"' in text:
                raise PermissionError("test-secret-error")
            self.write(path, text)

        with patch.object(Path, "write_text", write):
            self.assertEqual(self.run_gateway().failures, 1)
        self.assertIn(app.PI_AUTH, self.files)
        self.unlink.assert_not_called()
        self.assertNotIn("test-secret-error", self.output.getvalue())

    def test_malformed_pi_models_keeps_credentials(self):
        self.files[app.PI_MODELS] = '{"providers": invalid}'
        self.assertEqual(self.run_gateway().failures, 1)
        self.assertEqual(self.files[app.PI_MODELS], '{"providers": invalid}')
        self.assertIn(app.PI_AUTH, self.files)
        self.unlink.assert_not_called()

    def test_auth_clearing_failure_is_reported_without_contents(self):
        def write(path, text):
            if path == app.PI_AUTH:
                raise PermissionError("test-saved-pi-key")
            self.write(path, text)

        with patch.object(Path, "write_text", write):
            self.assertEqual(self.run_gateway().failures, 1)
        self.assertIn(app.PI_AUTH, self.files)
        self.assertNotIn("test-saved-pi-key", self.output.getvalue())

    def test_pi_auth_is_read_without_leaking_credentials(self):
        reads = []

        def read(path):
            reads.append(path)
            return self.files[path]

        with patch.object(Path, "read_text", read):
            self.assertEqual(self.run_gateway().failures, 0)
        self.assertIn(app.PI_AUTH, reads)
        self.assertEqual(self.files[app.PI_AUTH], "{}\n")
        self.unlink.assert_not_called()
        self.assertNotIn("test-saved-pi-key", self.output.getvalue())

    def test_pi_plugin_failure_preserves_auth(self):
        self.plugin_check.return_value = False
        self.run_gateway()
        self.plugin_check.assert_called_once()
        self.unlink.assert_not_called()
        self.assertIn(app.PI_AUTH, self.files)

    def test_grok_routes_all_model_tasks_through_proxy(self):
        self.assertEqual(self.run_gateway().failures, 0)
        config = tomlkit.parse(self.files[app.GROK_CONFIG])
        self.assertEqual(config["model"]["proxy"], {
            "name": "AIVAC",
            "model": "grok-4.6",
            "base_url": "https://gateway.example.test/v1",
            "api_key": "test-new-key",
            "api_backend": "responses",
            "supports_backend_search": True,
        })
        for purpose in ("default", "web_search", "session_summary", "image_description"):
            self.assertEqual(config["models"][purpose], "proxy")
        self.assertEqual(config["models"]["temperature"], 0.7)
        self.assertEqual(config["ui"]["theme"], "keep-theme")
        self.assertEqual(config["model"]["other"]["model"], "keep-model")
        self.assertIn("# keep Grok comment", self.files[app.GROK_CONFIG])
        for value in ("test-new-key", "test-old-grok-key", "gateway.example.test"):
            self.assertNotIn(value, self.output.getvalue())

    def test_grok_model_and_key_rotation(self):
        self.assertEqual(self.run_gateway().failures, 0)
        proxy = json.loads(self.files[app.AI_PROXY_CONFIG])
        proxy.update(grok_model="grok-custom-alias", api_key="test-rotated-key")
        self.files[app.AI_PROXY_CONFIG] = json.dumps(proxy)
        self.assertEqual(self.run_gateway().failures, 0)
        config = tomlkit.parse(self.files[app.GROK_CONFIG])
        self.assertEqual(config["model"]["proxy"]["model"], "grok-custom-alias")
        self.assertEqual(config["model"]["proxy"]["api_key"], "test-rotated-key")
        self.assertNotIn("test-rotated-key", self.output.getvalue())

    def test_invalid_grok_model_prevents_gateway_changes(self):
        for value in (None, "", "two words", 7, [], {}):
            with self.subTest(value=value):
                proxy = json.loads(self.files[app.AI_PROXY_CONFIG])
                proxy["grok_model"] = value
                self.files[app.AI_PROXY_CONFIG] = json.dumps(proxy)
                before = self.files.copy()
                self.assertEqual(self.run_gateway().failures, 1)
                self.assertEqual(self.files, before)
        self.unlink.assert_not_called()

    def test_missing_grok_config_created_privately(self):
        self.files.pop(app.GROK_CONFIG)

        @contextmanager
        def open_file(path, mode, encoding):
            self.assertEqual((path, mode, encoding), (app.GROK_CONFIG, "x", "utf-8"))
            stream = io.StringIO()
            yield stream
            self.files[path] = stream.getvalue()

        with patch.object(Path, "open", open_file):
            self.assertEqual(self.run_gateway().failures, 0)
        config = tomlkit.parse(self.files[app.GROK_CONFIG])
        self.assertEqual(config["models"]["web_search"], "proxy")
        self.assertEqual(config["model"]["proxy"]["api_key"], "test-new-key")
        if not app.WINDOWS:
            self.os_chmod.assert_called_once_with(app.GROK_CONFIG, 0o600)

    def test_missing_grok_config_dry_run_does_not_create_it(self):
        self.files.pop(app.GROK_CONFIG)
        self.assertEqual(self.run_gateway(dry_run=True).failures, 0)
        self.assertNotIn(app.GROK_CONFIG, self.files)
        self.open.assert_not_called()
        self.mkdir.assert_not_called()
        self.chmod.assert_not_called()

    def test_malformed_grok_config_is_preserved(self):
        self.files[app.GROK_CONFIG] = '[model.proxy\napi_key = "test-old-grok-key"'
        before = self.files[app.GROK_CONFIG]
        self.assertEqual(self.run_gateway().failures, 1)
        self.assertEqual(self.files[app.GROK_CONFIG], before)
        self.assertNotIn("test-old-grok-key", self.output.getvalue())

    def test_failed_grok_model_write_preserves_model_selections(self):
        def write(path, text):
            if path == app.GROK_CONFIG:
                raise PermissionError("test-private-detail")
            self.write(path, text)

        before = self.files[app.GROK_CONFIG]
        with patch.object(Path, "write_text", write):
            self.assertEqual(self.run_gateway().failures, 1)
        self.assertEqual(self.files[app.GROK_CONFIG], before)
        self.assertNotIn("test-private-detail", self.output.getvalue())


class PiPluginTests(unittest.TestCase):
    listing = "User packages:\n  npm:pi-anthropic-oauth\n    /example/plugin\n"

    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(app, "WINDOWS", False).start()
        self.which = patch.object(app.shutil, "which", return_value="/example/pi.sh").start()
        self.run = patch.object(app.subprocess, "run").start()
        self.output = io.StringIO()

    def result(self, stdout="", returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout, "private-error-detail")

    def check(self, dry_run=False):
        self.state = app.State(dry_run)
        with redirect_stdout(self.output):
            return app.ensure_pi_anthropic_plugin_absent(self.state)

    def test_absent_plugin_is_not_uninstalled(self):
        self.run.return_value = self.result("User packages:\n  npm:pi-anthropic-oauth-other\n")
        self.assertTrue(self.check())
        self.run.assert_called_once_with(
            ["/example/pi.sh", "list"], capture_output=True, text=True, timeout=180
        )

    def test_windows_skips_plugin_commands(self):
        with patch.object(app, "WINDOWS", True):
            for dry_run in (False, True):
                self.assertTrue(self.check(dry_run=dry_run))
                self.assertEqual(self.state.failures, 0)
        self.which.assert_not_called()
        self.run.assert_not_called()

    def test_installed_plugin_is_uninstalled_and_verified(self):
        self.run.side_effect = [self.result(self.listing), self.result(), self.result()]
        self.assertTrue(self.check())
        self.assertEqual(self.run.call_args_list, [
            call(["/example/pi.sh", "list"], capture_output=True, text=True, timeout=180),
            call(["/example/pi.sh", "uninstall", "npm:pi-anthropic-oauth"], capture_output=True, text=True, timeout=180),
            call(["/example/pi.sh", "list"], capture_output=True, text=True, timeout=180),
        ])

    def test_dry_run_only_lists(self):
        self.run.return_value = self.result(self.listing)
        self.assertTrue(self.check(dry_run=True))
        self.assertEqual(self.run.call_count, 1)
        self.assertIn("WOULD", self.output.getvalue())
        self.assertIn("pi.sh uninstall npm:pi-anthropic-oauth", self.output.getvalue())

    def test_list_failure_prevents_uninstall(self):
        self.run.return_value = self.result(returncode=1)
        self.assertFalse(self.check())
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.state.failures, 1)
        self.assertNotIn("private-error-detail", self.output.getvalue())

    def test_uninstall_failure_is_reported(self):
        self.run.side_effect = [self.result(self.listing), self.result(returncode=1)]
        self.assertFalse(self.check())
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(self.state.failures, 1)

    def test_successful_exit_without_removal_is_failure(self):
        self.run.side_effect = [self.result(self.listing), self.result(), self.result(self.listing)]
        self.assertFalse(self.check())
        self.assertEqual(self.state.failures, 1)
        self.assertIn("still installed", self.output.getvalue())

    def test_missing_command_is_reported(self):
        self.which.return_value = None
        self.assertFalse(self.check())
        self.assertEqual(self.state.failures, 1)
        self.run.assert_not_called()

    def test_timeout_is_reported_without_command_output(self):
        self.run.side_effect = subprocess.TimeoutExpired("pi.sh", 180, output="private-output")
        self.assertFalse(self.check())
        self.assertEqual(self.state.failures, 1)
        self.assertNotIn("private-output", self.output.getvalue())


class ClaudePluginRemovalTests(unittest.TestCase):
    plugin_id = "fable-advisor@fable-advisor"

    def setUp(self):
        self.addCleanup(patch.stopall)
        self.query = patch.object(app, "claude_json", return_value=[]).start()
        self.run = patch.object(app, "claude_run", return_value=True).start()
        self.output = io.StringIO()
        self.plugin = {"id": self.plugin_id, "scope": "user", "enabled": True}

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.ensure_claude_plugin_absent(state, self.plugin_id)
        return state

    def test_absent_plugin_does_not_run_uninstall(self):
        self.assertEqual(self.apply().failures, 0)
        self.query.assert_called_once_with("plugin", "list")
        self.run.assert_not_called()

    def test_installed_or_disabled_plugin_is_uninstalled_and_verified(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.plugin["enabled"] = enabled
                self.query.reset_mock()
                self.run.reset_mock()
                self.query.side_effect = [[self.plugin], []]
                self.assertEqual(self.apply().failures, 0)
                self.run.assert_called_once_with(
                    "plugin", "uninstall", self.plugin_id, "--scope", "user"
                )
                self.assertEqual(self.query.call_args_list, [call("plugin", "list")] * 2)

    def test_project_and_unrelated_plugins_are_not_removed(self):
        self.query.return_value = [
            {"id": self.plugin_id, "scope": "project"},
            {"id": "codex@openai-codex", "scope": "user"},
        ]
        self.assertEqual(self.apply().failures, 0)
        self.run.assert_not_called()

    def test_dry_run_only_queries_and_reports_uninstall(self):
        self.query.return_value = [self.plugin]
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.query.assert_called_once_with("plugin", "list")
        self.run.assert_not_called()
        self.assertIn(f"claude plugin uninstall {self.plugin_id} --scope user", self.output.getvalue())
        self.assertNotIn("FIXED", self.output.getvalue())

    def test_successful_exit_without_removal_is_failure(self):
        self.query.return_value = [self.plugin]
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.query.call_count, 2)
        self.assertIn("still installed after uninstall", self.output.getvalue())
        self.assertNotIn("FIXED", self.output.getvalue())

    def test_uninstall_nonzero_exit_is_failure(self):
        self.query.return_value = [self.plugin]
        self.run.return_value = False
        self.assertEqual(self.apply().failures, 1)
        self.query.assert_called_once_with("plugin", "list")
        self.assertNotIn("FIXED", self.output.getvalue())

    def test_query_errors_prevent_uninstall(self):
        for error in (OSError(), RuntimeError(), ValueError(),
                      subprocess.TimeoutExpired("claude", 60)):
            with self.subTest(error=type(error)):
                self.query.side_effect = error
                self.assertEqual(self.apply().failures, 1)
                self.run.assert_not_called()

    def test_malformed_listing_is_failure(self):
        for listing in (None, {}, "invalid", [None]):
            with self.subTest(listing=listing):
                self.query.return_value = listing
                self.assertEqual(self.apply().failures, 1)
                self.run.assert_not_called()

    def test_uninstall_and_verification_errors_are_reported(self):
        self.query.return_value = [self.plugin]
        self.run.side_effect = subprocess.TimeoutExpired("claude", 180)
        self.assertEqual(self.apply().failures, 1)
        self.run.side_effect = None
        self.query.side_effect = [[self.plugin], RuntimeError("verification failed")]
        self.assertEqual(self.apply().failures, 1)
        self.assertNotIn("FIXED", self.output.getvalue())

    def test_settings_remove_fable_without_reinstalling_it(self):
        with patch.object(app, "ensure_claude_plugin") as install:
            state = app.State(False)
            with redirect_stdout(self.output):
                app.setting_claude_plugins(state)
        self.assertEqual(state.failures, 0)
        self.assertIn(self.plugin_id, app.CLAUDE_UNINSTALL_PLUGINS)
        self.assertNotIn(self.plugin_id, [entry[0] for entry in app.CLAUDE_PLUGINS])
        install.assert_called_once_with(state, "codex@openai-codex", "openai-codex", "openai/codex-plugin-cc")


class SkillSymlinkTests(unittest.TestCase):
    """Use an in-memory filesystem; never touch the user's skill directories."""

    def setUp(self):
        self.home = Path("/test-home")
        self.source = Path("/test-repo/ai/skills")
        self.targets = [self.home / name / "skills" for name in (".codex", ".agents", ".claude")]
        self.directories = {self.source}
        self.files = set()
        self.links = {}
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(app, "HOME", self.home).start()
        patch.object(app, "SKILLS_DIR", self.source).start()
        patch.dict(app.os.environ, {"CODEX_HOME": ""}).start()
        patch.object(Path, "iterdir", lambda path: self.iterdir(path)).start()
        patch.object(Path, "exists", lambda path: self.exists(path)).start()
        patch.object(Path, "is_dir", lambda path: path in self.directories).start()
        patch.object(Path, "is_file", lambda path: path in self.files).start()
        patch.object(Path, "is_symlink", lambda path: path in self.links).start()
        patch.object(Path, "resolve", lambda path: self.links.get(path, path)).start()
        patch.object(Path, "stat", lambda path: self.stat(path)).start()
        self.mkdir = patch.object(Path, "mkdir", autospec=True).start()
        self.mkdir.side_effect = lambda path, **kwargs: self.directories.add(path)
        self.unlink = patch.object(Path, "unlink", autospec=True).start()
        self.unlink.side_effect = lambda path: self.links.pop(path)
        self.symlink = patch.object(Path, "symlink_to", autospec=True).start()
        self.symlink.side_effect = lambda path, source, **kwargs: self.links.update({path: source})
        self.run = patch.object(app.subprocess, "run").start()

    def exists(self, path):
        resolved = self.links.get(path, path)
        return resolved in self.directories or resolved in self.files

    def stat(self, path):
        if not self.exists(path):
            raise FileNotFoundError(str(path))
        return object()

    def iterdir(self, path):
        if path not in self.directories:
            raise FileNotFoundError(str(path))
        return iter(entry for entry in self.directories | self.files | self.links.keys()
                    if entry.parent == path)

    def add_skill(self, name="review", manifest=True):
        source = self.source / name
        self.directories.add(source)
        if manifest:
            self.files.add(source / "SKILL.md")
        return source

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_skill_symlinks(state)
        self.run.assert_not_called()
        return state

    def test_links_all_targets_and_is_idempotent(self):
        source = self.add_skill()
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.links, {target / source.name: source for target in self.targets})
        self.assertEqual(self.symlink.call_count, 3)
        self.assertEqual(self.apply().warnings, 0)
        self.assertEqual(self.symlink.call_count, 3)
        self.symlink.assert_called_with(self.targets[-1] / source.name, source, target_is_directory=True)

    def test_codex_home_override(self):
        source = self.add_skill()
        with patch.dict(app.os.environ, {"CODEX_HOME": "/custom-codex"}):
            self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.links[Path("/custom-codex/skills/review")], source)
        self.assertNotIn(self.targets[0], self.directories)

    def test_skip_missing_manifest_and_claude_subagents(self):
        self.add_skill("no-manifest", manifest=False)
        for name in ("claude-subagent", "fable-subagent"):
            self.add_skill(name)
        state = self.apply()
        self.assertEqual(state.warnings, 1)
        self.assertEqual(len(self.links), 4)
        self.assertFalse(any(path.parent == self.targets[2] for path in self.links))

    def test_removes_deleted_skills_and_repairs_current_skill(self):
        source = self.add_skill()
        self.directories.update(self.targets)
        stale = self.targets[0] / "removed-skill"
        broken_current = self.targets[0] / source.name
        self.links.update({stale: self.source / "removed-skill",
                           broken_current: Path("/old-checkout/review")})
        self.assertEqual(self.apply().failures, 0)
        self.assertNotIn(stale, self.links)
        self.assertEqual(self.links[broken_current], source)
        self.assertCountEqual(self.unlink.call_args_list, [call(stale), call(broken_current)])

    def test_preserves_real_entries_valid_foreign_links_and_nested_links(self):
        source = self.add_skill()
        self.directories.update(self.targets)
        local_dir = self.targets[0] / source.name
        local_file = self.targets[1] / source.name
        foreign_link = self.targets[2] / source.name
        foreign_source = Path("/other-skills/review")
        self.directories.update({local_dir, foreign_source})
        self.files.add(local_file)
        self.links[foreign_link] = foreign_source
        nested = local_dir / "nested-broken-link"
        self.links[nested] = Path("/missing")
        before = self.links.copy()
        self.assertEqual(self.apply().warnings, 3)
        self.assertEqual(self.links, before)
        self.unlink.assert_not_called()
        self.symlink.assert_not_called()

    def test_dry_run_reports_cleanup_and_relink_without_mutation(self):
        self.add_skill()
        self.directories.add(self.targets[0])
        broken = self.targets[0] / "review"
        self.links[broken] = Path("/missing")
        before = self.links.copy()
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(self.links, before)
        self.assertIn("remove broken symlink", self.output.getvalue())
        self.assertEqual(self.output.getvalue().count("skills: link "), 3)
        self.mkdir.assert_not_called()
        self.unlink.assert_not_called()
        self.symlink.assert_not_called()

    def test_missing_source_does_not_clean_targets(self):
        self.directories.remove(self.source)
        self.assertEqual(self.apply().failures, 1)
        self.mkdir.assert_not_called()
        self.unlink.assert_not_called()
        self.symlink.assert_not_called()

    def test_link_failure_does_not_stop_other_targets(self):
        self.add_skill()
        self.symlink.side_effect = [PermissionError("symlink privilege required"), None, None]
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.symlink.call_count, 3)

    def test_unlink_failure_preserves_broken_link(self):
        self.add_skill()
        self.directories.add(self.targets[0])
        broken = self.targets[0] / "review"
        self.links[broken] = Path("/missing")
        self.unlink.side_effect = PermissionError("cannot unlink")
        state = self.apply()
        self.assertEqual(state.failures, 1)
        self.assertEqual(self.links[broken], Path("/missing"))
        self.assertEqual(self.symlink.call_count, 2)

    def test_stat_permission_error_is_not_treated_as_dangling(self):
        self.directories.add(self.targets[0])
        self.links[self.targets[0] / "inaccessible"] = Path("/private")
        with patch.object(Path, "stat", side_effect=PermissionError("cannot stat")):
            self.assertEqual(self.apply().failures, 1)
        self.unlink.assert_not_called()


class ClaudeShellTests(unittest.TestCase):
    bash = "/usr/local/bin/bash"

    def setUp(self):
        self.files = {
            app.CLAUDE_SETTINGS: json.dumps({"env": {"KEEP": "keep-value"}}),
        }
        self.writes = []
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(app, "WINDOWS", False).start()
        patch.object(Path, "is_file", lambda path: path in self.files).start()
        patch.object(Path, "read_text", lambda path: self.read(path)).start()
        patch.object(Path, "write_text", lambda path, text: self.write(path, text)).start()
        patch.object(Path, "chmod").start()
        self.which = patch.object(app.shutil, "which", return_value=self.bash).start()
        self.working = {self.bash, "/bin/bash"}
        patch.object(app, "is_working_bash", lambda path: path in self.working).start()

    def read(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text
        self.writes.append(path)

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_claude_shell(state)
        return state

    def shell(self):
        return json.loads(self.files[app.CLAUDE_SETTINGS])["env"].get("CLAUDE_CODE_SHELL")

    def test_sets_bash_from_path_and_keeps_other_env(self):
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.shell(), self.bash)
        env = json.loads(self.files[app.CLAUDE_SETTINGS])["env"]
        self.assertEqual(env["KEEP"], "keep-value")
        self.which.assert_called_once_with("bash")
        before = len(self.writes)
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(len(self.writes), before)

    def test_keeps_an_existing_working_bash(self):
        self.files[app.CLAUDE_SETTINGS] = json.dumps({"env": {"CLAUDE_CODE_SHELL": "/bin/bash"}})
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.writes, [])
        self.which.assert_not_called()

    def test_replaces_a_value_that_is_not_bash(self):
        for value in ("/usr/bin/zsh", "/missing/bash", "", 7):
            with self.subTest(value=value):
                self.files[app.CLAUDE_SETTINGS] = json.dumps({"env": {"CLAUDE_CODE_SHELL": value}})
                self.assertEqual(self.apply().failures, 0)
                self.assertEqual(self.shell(), self.bash)

    def test_missing_settings_file_is_created(self):
        self.files.pop(app.CLAUDE_SETTINGS)
        stream = io.StringIO()
        with patch.object(Path, "open") as opened, patch.object(Path, "mkdir"), patch.object(app.os, "chmod"):
            opened.return_value.__enter__.return_value = stream
            self.assertEqual(self.apply().failures, 0)
        self.assertEqual(json.loads(stream.getvalue())["env"]["CLAUDE_CODE_SHELL"], self.bash)

    def test_no_usable_bash_is_a_failure_without_writes(self):
        self.which.return_value = None
        self.assertEqual(self.apply().failures, 1)
        self.which.return_value = "/usr/bin/not-bash"
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.writes, [])

    def test_dry_run_and_windows_do_not_write(self):
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        with patch.object(app, "WINDOWS", True):
            self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.shell())

    def test_malformed_settings_are_preserved(self):
        self.files[app.CLAUDE_SETTINGS] = '{"env": invalid}'
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.writes, [])


class ClaudeAutoCompactTests(unittest.TestCase):
    def setUp(self):
        self.files = {
            app.CLAUDE_SETTINGS: json.dumps({
                "env": {"ANTHROPIC_AUTH_TOKEN": "test-secret-token"},
                "enabledPlugins": {"keep-plugin": True},
            }),
        }
        self.writes = []
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(app, "WINDOWS", False).start()
        patch.dict(app.os.environ, {}, clear=False).start()
        app.os.environ.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
        patch.object(Path, "is_file", lambda path: path in self.files).start()
        patch.object(Path, "read_text", lambda path: self.read(path)).start()
        patch.object(Path, "write_text", lambda path, text: self.write(path, text)).start()
        self.chmod = patch.object(Path, "chmod").start()

    def read(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text
        self.writes.append(path)

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_claude_autocompact(state)
        return state

    def settings(self):
        return json.loads(self.files[app.CLAUDE_SETTINGS])

    def test_sets_int_window_and_keeps_other_keys_privately(self):
        self.assertEqual(self.apply().failures, 0)
        settings = self.settings()
        self.assertEqual(settings["autoCompactWindow"], 400000)
        self.assertIs(type(settings["autoCompactWindow"]), int)
        self.assertEqual(settings["enabledPlugins"], {"keep-plugin": True})
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], "test-secret-token")
        self.chmod.assert_called_with(0o600)
        self.assertNotIn("test-secret-token", self.output.getvalue())

    def test_already_set_is_a_no_op(self):
        self.files[app.CLAUDE_SETTINGS] = json.dumps({"autoCompactWindow": 400000})
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.writes, [])

    def test_other_values_are_replaced(self):
        for value in ("auto", "400000", 200000):
            with self.subTest(value=value):
                self.files[app.CLAUDE_SETTINGS] = json.dumps({"autoCompactWindow": value})
                self.assertEqual(self.apply().failures, 0)
                self.assertEqual(self.settings()["autoCompactWindow"], 400000)

    def test_missing_settings_file_is_created_privately(self):
        self.files.pop(app.CLAUDE_SETTINGS)
        stream = io.StringIO()
        with (
            patch.object(Path, "open") as opened,
            patch.object(Path, "mkdir"),
            patch.object(app.os, "chmod") as os_chmod,
        ):
            opened.return_value.__enter__.return_value = stream
            self.assertEqual(self.apply().failures, 0)
        self.assertEqual(json.loads(stream.getvalue()), {"autoCompactWindow": 400000})
        os_chmod.assert_called_once_with(app.CLAUDE_SETTINGS, 0o600)

    def test_dry_run_does_not_write(self):
        before = self.files[app.CLAUDE_SETTINGS]
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.files[app.CLAUDE_SETTINGS], before)
        self.files.pop(app.CLAUDE_SETTINGS)
        with patch.object(Path, "open") as opened, patch.object(Path, "mkdir") as mkdir:
            self.assertEqual(self.apply(dry_run=True).failures, 0)
        opened.assert_not_called()
        mkdir.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_overrides_are_reported_without_values_and_kept(self):
        self.files[app.CLAUDE_SETTINGS] = json.dumps({
            "autoCompactWindow": 400000,
            "modelSettings": {
                "opus": {"autoCompactWindow": {"token": "test-secret-object"}},
                "haiku": {"autoCompactWindow": "test-secret-string"},
                "sonnet": {"other": 1},
            },
            "env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "test-secret-settings-env"},
        })
        app.os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "test-secret-process-env"
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 4))
        self.assertEqual(self.writes, [])
        output = self.output.getvalue()
        self.assertIn("modelSettings.opus.autoCompactWindow", output)
        self.assertIn("modelSettings.haiku.autoCompactWindow", output)
        self.assertIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW in the environment", output)
        self.assertIn("env.CLAUDE_CODE_AUTO_COMPACT_WINDOW in the settings", output)
        self.assertNotIn("sonnet", output)
        self.assertNotIn("test-secret", output)

    def test_equal_float_is_rewritten_as_int(self):
        self.files[app.CLAUDE_SETTINGS] = '{"autoCompactWindow": 400000.0}'
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.writes, [app.CLAUDE_SETTINGS])
        self.assertIs(type(self.settings()["autoCompactWindow"]), int)

    def test_malformed_settings_are_preserved(self):
        self.files[app.CLAUDE_SETTINGS] = '{"autoCompactWindow": invalid}'
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.writes, [])

    def test_step_runs_after_agents_md(self):
        index = app.SETTINGS.index(app.setting_claude_agents_md)
        self.assertIs(app.SETTINGS[index + 1], app.setting_claude_autocompact)


class ClaudeCleanupPeriodTests(unittest.TestCase):
    managed_dir = Path("/managed-test")

    def setUp(self):
        self.files = {
            app.CLAUDE_SETTINGS: json.dumps({
                "env": {"ANTHROPIC_AUTH_TOKEN": "test-secret-token"},
                "autoCompactWindow": 400000,
            }),
        }
        self.writes = []
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(app, "WINDOWS", False).start()
        patch.object(app, "CLAUDE_MANAGED_SETTINGS_DIR", self.managed_dir).start()
        patch.object(Path, "is_file", lambda path: path in self.files).start()
        patch.object(Path, "read_text", lambda path: self.read(path)).start()
        patch.object(Path, "write_text", lambda path, text: self.write(path, text)).start()
        patch.object(Path, "read_bytes", lambda path: self.read(path)).start()
        patch.object(Path, "glob", lambda path, pattern: self.glob(path, pattern)).start()
        self.chmod = patch.object(Path, "chmod").start()
        # a plain Linux machine unless a test says otherwise
        patch.object(app, "USE_COLOR", False).start()
        patch.dict(app.os.environ, {}, clear=False).start()
        patch.object(app.sys, "platform", "linux").start()
        self.real_is_wsl = app.is_wsl
        patch.object(app, "is_wsl", lambda: False).start()
        self.run = patch.object(app.subprocess, "run", side_effect=AssertionError("unexpected run")).start()

    def read(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text
        self.writes.append(path)

    def glob(self, path, pattern):
        self.assertEqual(pattern, "*.json")
        return iter([file for file in self.files if file.parent == path and file.suffix == ".json"])

    def warnings_of(self, state):
        lines = [line for line in self.output.getvalue().splitlines() if "WARN" in line]
        self.assertEqual(len(lines), state.warnings)
        self.assertNotIn("test-secret", self.output.getvalue())
        return lines

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_claude_cleanup_period(state)
        return state

    def settings(self):
        return json.loads(self.files[app.CLAUDE_SETTINGS])

    def test_retention_is_100_years_and_never_zero(self):
        self.assertEqual(app.CLAUDE_CLEANUP_PERIOD_DAYS, 36500)

    def test_sets_int_period_and_keeps_other_keys_privately(self):
        self.assertEqual(self.apply().failures, 0)
        settings = self.settings()
        self.assertEqual(settings["cleanupPeriodDays"], 36500)
        self.assertIs(type(settings["cleanupPeriodDays"]), int)
        self.assertEqual(settings["autoCompactWindow"], 400000)
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], "test-secret-token")
        self.chmod.assert_called_with(0o600)
        self.assertNotIn("test-secret-token", self.output.getvalue())

    def test_already_set_is_a_no_op(self):
        self.files[app.CLAUDE_SETTINGS] = json.dumps({"cleanupPeriodDays": 36500})
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))
        self.assertEqual(self.writes, [])

    def test_other_values_are_replaced(self):
        for value in (0, 30, "36500", 36500.0):
            with self.subTest(value=value):
                self.files[app.CLAUDE_SETTINGS] = json.dumps({"cleanupPeriodDays": value})
                self.assertEqual(self.apply().failures, 0)
                self.assertEqual(self.settings()["cleanupPeriodDays"], 36500)
                self.assertIs(type(self.settings()["cleanupPeriodDays"]), int)

    def test_missing_settings_file_is_created_privately(self):
        self.files.pop(app.CLAUDE_SETTINGS)
        stream = io.StringIO()
        with (
            patch.object(Path, "open") as opened,
            patch.object(Path, "mkdir"),
            patch.object(app.os, "chmod") as os_chmod,
        ):
            opened.return_value.__enter__.return_value = stream
            self.assertEqual(self.apply().failures, 0)
        self.assertEqual(json.loads(stream.getvalue()), {"cleanupPeriodDays": 36500})
        os_chmod.assert_called_once_with(app.CLAUDE_SETTINGS, 0o600)

    def test_dry_run_does_not_write(self):
        before = self.files[app.CLAUDE_SETTINGS]
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.files[app.CLAUDE_SETTINGS], before)
        self.assertIn("set cleanupPeriodDays", self.output.getvalue())
        self.files.pop(app.CLAUDE_SETTINGS)
        with patch.object(Path, "open") as opened, patch.object(Path, "mkdir") as mkdir:
            self.assertEqual(self.apply(dry_run=True).failures, 0)
        opened.assert_not_called()
        mkdir.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_managed_files_are_reported_without_values_and_kept(self):
        main = self.managed_dir / "managed-settings.json"
        drop_in = self.managed_dir / "managed-settings.d"
        self.files.update({
            main: json.dumps({"cleanupPeriodDays": "test-secret-main"}),
            drop_in / "10-retention.json": json.dumps({"cleanupPeriodDays": "test-secret-drop-in"}),
            drop_in / "20-other.json": json.dumps({"other": "test-secret-other"}),
            drop_in / "30-broken.json": "{invalid",
            drop_in / ".40-hidden.json": json.dumps({"cleanupPeriodDays": "test-secret-hidden"}),
            drop_in / ".50-hidden-broken.json": "{invalid",
        })
        before = dict(self.files)
        state = self.apply()
        self.assertEqual(state.failures, 0)
        self.assertEqual(self.writes, [app.CLAUDE_SETTINGS])
        for path in before:
            if path != app.CLAUDE_SETTINGS:
                self.assertEqual(self.files[path], before[path])
        self.assertEqual(self.warnings_of(state), [
            f"  WARN  claude: managed policy {main} sets cleanupPeriodDays, which may override it",
            f"  WARN  claude: managed policy {drop_in / '10-retention.json'} sets cleanupPeriodDays, which may override it",
            f"  WARN  claude: cannot read or parse {drop_in / '30-broken.json'} to look for overrides",
        ])

    def test_hidden_drop_ins_are_skipped(self):
        drop_in = self.managed_dir / "managed-settings.d"
        self.files[drop_in / ".hidden.json"] = json.dumps({"cleanupPeriodDays": 1})
        self.assertEqual(app.managed_settings_files(self.managed_dir), [])

    def test_linux_reads_no_plist_or_registry(self):
        self.files[app.CLAUDE_MANAGED_PREFERENCES / f"{app.CLAUDE_POLICY_DOMAIN}.plist"] = b"test-secret"
        self.assertEqual(app.claude_managed_policies(), [])
        self.run.assert_not_called()

    def test_macos_managed_preferences_are_checked(self):
        patch.object(app.sys, "platform", "darwin").start()
        patch.object(app.getpass, "getuser", return_value="tester").start()
        device = app.CLAUDE_MANAGED_PREFERENCES / f"{app.CLAUDE_POLICY_DOMAIN}.plist"
        user = app.CLAUDE_MANAGED_PREFERENCES / "tester" / f"{app.CLAUDE_POLICY_DOMAIN}.plist"
        self.files[device] = plistlib.dumps({"cleanupPeriodDays": 7, "model": "test-secret-model"}, fmt=plistlib.FMT_BINARY)
        self.files[user] = b"test-secret-not-a-plist"
        state = self.apply()
        self.assertEqual(state.failures, 0)
        self.assertEqual(self.warnings_of(state), [
            f"  WARN  claude: managed policy {device} sets cleanupPeriodDays, which may override it",
            f"  WARN  claude: cannot read or parse {user} to look for overrides",
        ])

    def test_macos_without_plists_or_user_name_warns_nothing(self):
        patch.object(app.sys, "platform", "darwin").start()
        patch.object(app.getpass, "getuser", side_effect=OSError("no user")).start()
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))

    def fake_winreg(self, values):
        """A stand-in winreg module; `values` maps a hive constant to (value, kind) or an exception."""
        hklm, hkcu, reg_sz, reg_expand_sz, reg_dword = "HKLM", "HKCU", 1, 2, 4

        @contextmanager
        def open_key(root, key):
            self.assertEqual(key, r"SOFTWARE\Policies\ClaudeCode")
            if isinstance(values.get(root), Exception):
                raise values[root]
            if root not in values:
                raise FileNotFoundError(key)
            yield root

        def query(key, name):
            self.assertEqual(name, "Settings")
            return values[key]

        module = type(app)("winreg")
        module.HKEY_LOCAL_MACHINE, module.HKEY_CURRENT_USER = hklm, hkcu
        module.REG_SZ, module.REG_EXPAND_SZ, module.REG_DWORD = reg_sz, reg_expand_sz, reg_dword
        module.OpenKey, module.QueryValueEx = open_key, query
        return module

    def test_windows_registry_is_checked(self):
        patch.object(app, "WINDOWS", True).start()
        cases = {
            "both set": ({
                "HKLM": ('{"cleanupPeriodDays": "test-secret-hklm"}', 1),
                "HKCU": ('{"cleanupPeriodDays": "test-secret-hkcu"}', 2),
            }, ["HKLM:may", "HKCU:may"]),
            "absent": ({}, []),
            "other keys": ({"HKLM": ('{"model": "test-secret"}', 1)}, []),
            "unreadable": ({
                "HKLM": PermissionError("test-secret-denied"),
                "HKCU": (4, 4),
            }, ["HKLM:cannot", "HKCU:cannot"]),
            "bad json": ({"HKLM": ("test-secret{", 1)}, ["HKLM:cannot"]),
        }
        for name, (values, expected) in cases.items():
            with self.subTest(name), patch.dict(app.sys.modules, {"winreg": self.fake_winreg(values)}):
                self.output = io.StringIO()
                state = self.apply()
                self.assertEqual(state.failures, 0)
                found = []
                for line in self.warnings_of(state):
                    hive = "HKLM" if "HKLM\\SOFTWARE" in line else "HKCU"
                    found.append(f"{hive}:{'may' if 'sets cleanupPeriodDays' in line else 'cannot'}")
                self.assertEqual(found, expected)
        self.run.assert_not_called()

    def reg_exe(self, results):
        """subprocess.run for reg.exe; `results` maps a hive to (exit code, stdout) or an exception."""
        def run(args, **kwargs):
            self.assertEqual(args[0], str(app.WSL_REG_EXE))
            self.assertEqual(args[1], "query")
            self.assertEqual(args[3:], ["/v", "Settings"])
            self.assertEqual(kwargs["timeout"], 5)
            hive, key = args[2].split("\\", 1)
            self.assertEqual(key, r"SOFTWARE\Policies\ClaudeCode")
            result = results.get(hive, (1, "ERROR: The system was unable to find the specified registry key or value.\r\n"))
            if isinstance(result, Exception):
                raise result
            code, out = result
            return subprocess.CompletedProcess(args, code, out.encode(), b"")
        return run

    def test_wsl_reads_windows_policy(self):
        patch.object(app, "is_wsl", lambda: True).start()
        self.files[app.WSL_REG_EXE] = b""
        windows = app.WSL_WINDOWS_MANAGED_SETTINGS_DIR / "managed-settings.json"
        self.files[windows] = json.dumps({"cleanupPeriodDays": "test-secret-file"})
        hklm = (
            "\r\nHKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\ClaudeCode\r\n"
            '    Settings    REG_SZ    {"cleanupPeriodDays": 1, "x": "test-secret"}\r\n\r\n'
        )
        self.run.side_effect = self.reg_exe({"HKLM": (0, hklm), "HKCU": (1, "ERROR: Access is denied.")})
        state = self.apply()
        self.assertEqual(state.failures, 0)
        self.assertEqual(self.warnings_of(state), [
            f"  WARN  claude: managed policy {windows} sets cleanupPeriodDays, which may override it",
            "  WARN  claude: managed policy HKLM\\SOFTWARE\\Policies\\ClaudeCode sets cleanupPeriodDays, which may override it",
            r"  WARN  claude: cannot read or parse HKCU\SOFTWARE\Policies\ClaudeCode to look for overrides",
        ])

    def test_wsl_registry_failures_do_not_crash(self):
        patch.object(app, "is_wsl", lambda: True).start()
        self.files[app.WSL_REG_EXE] = b""
        self.run.side_effect = self.reg_exe({
            "HKLM": subprocess.TimeoutExpired("reg.exe", 5),
            "HKCU": (0, "no settings value here"),
        })
        state = self.apply()
        self.assertEqual(state.failures, 0)
        self.assertEqual(len(self.warnings_of(state)), 2)
        self.output = io.StringIO()
        self.run.side_effect = self.reg_exe({"HKLM": OSError("cannot spawn")})
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 1))

    def test_wsl_without_reg_exe_or_policy_warns_nothing(self):
        patch.object(app, "is_wsl", lambda: True).start()
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))
        self.run.assert_not_called()
        self.files[app.WSL_REG_EXE] = b""
        self.run.side_effect = self.reg_exe({})
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))
        self.assertEqual(self.run.call_count, 2)

    def test_is_wsl(self):
        is_wsl = self.real_is_wsl
        app.os.environ.pop("WSL_DISTRO_NAME", None)
        with patch.dict(app.os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}):
            self.assertTrue(is_wsl())
        with patch("builtins.open", mock_open(read_data="Linux version 6.6.87.2-microsoft-standard-WSL2")):
            self.assertTrue(is_wsl())
        with patch("builtins.open", mock_open(read_data="Linux version 6.18.65")):
            self.assertFalse(is_wsl())
        with patch("builtins.open", side_effect=OSError("no /proc")):
            self.assertFalse(is_wsl())
        with patch.object(app.sys, "platform", "darwin"), patch.dict(app.os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}):
            self.assertFalse(is_wsl())

    def test_malformed_settings_are_preserved(self):
        self.files[app.CLAUDE_SETTINGS] = '{"cleanupPeriodDays": invalid}'
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.writes, [])

    def test_step_runs_after_autocompact(self):
        index = app.SETTINGS.index(app.setting_claude_autocompact)
        self.assertIs(app.SETTINGS[index + 1], app.setting_claude_cleanup_period)


class CodexAutoCompactTests(unittest.TestCase):
    config = (
        '# keep comment\nmodel = "gpt-6.3-astra"\n\n'
        '[model_providers.aivac]\nexperimental_bearer_token = "test-secret-token"\n'
    )

    def setUp(self):
        self.files = {app.CODEX_CONFIG: self.config}
        self.writes = []
        self.output = io.StringIO()
        self.addCleanup(patch.stopall)
        patch.object(app, "WINDOWS", False).start()
        patch.object(Path, "is_file", lambda path: path in self.files).start()
        patch.object(Path, "read_text", lambda path: self.read(path)).start()
        patch.object(Path, "write_text", lambda path, text: self.write(path, text)).start()
        patch.object(Path, "glob", lambda path, pattern: self.glob(path, pattern)).start()
        self.chmod = patch.object(Path, "chmod").start()

    def read(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text
        self.writes.append(path)

    def glob(self, folder, pattern):
        self.assertEqual((folder, pattern), (app.CODEX_CONFIG.parent, "*.config.toml"))
        return iter([path for path in self.files if path.parent == folder and path.name.endswith(".config.toml")])

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_codex_autocompact(state)
        return state

    def doc(self):
        return tomlkit.parse(self.files[app.CODEX_CONFIG])

    def test_sets_int_limit_and_keeps_other_keys_privately(self):
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))
        text = self.files[app.CODEX_CONFIG]
        self.assertTrue(text.startswith('# keep comment\nmodel = "gpt-6.3-astra"\n'))
        doc = self.doc()
        self.assertEqual(doc["model_auto_compact_token_limit"], 400000)
        self.assertIs(type(doc.unwrap()["model_auto_compact_token_limit"]), int)
        self.assertEqual(doc["model_context_window"], 872000)
        self.assertIs(type(doc.unwrap()["model_context_window"]), int)
        self.assertEqual(doc["model_providers"]["aivac"]["experimental_bearer_token"], "test-secret-token")
        # top-level keys, not ones inside the provider table
        self.assertNotIn("model_auto_compact_token_limit", doc["model_providers"]["aivac"])
        self.assertNotIn("model_context_window", doc["model_providers"]["aivac"])
        self.chmod.assert_called_with(0o600)
        self.assertNotIn("test-secret-token", self.output.getvalue())

    def test_window_constant_lifts_the_cap_above_the_limit(self):
        self.assertGreaterEqual(app.CODEX_MODEL_CONTEXT_WINDOW * 9 // 10, app.CODEX_AUTO_COMPACT_TOKEN_LIMIT)

    def test_already_set_is_a_no_op(self):
        self.files[app.CODEX_CONFIG] = "model_auto_compact_token_limit = 400000\nmodel_context_window = 872000\n"
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.writes, [])

    def test_other_values_are_replaced(self):
        for value in ('"400000"', "200000", "400000.0", "true"):
            with self.subTest(value=value):
                self.files[app.CODEX_CONFIG] = f"model_auto_compact_token_limit = {value}\nmodel_context_window = 872000\n"
                self.assertEqual(self.apply().failures, 0)
                self.assertEqual(
                    self.files[app.CODEX_CONFIG],
                    "model_auto_compact_token_limit = 400000\nmodel_context_window = 872000\n",
                )

    def test_stale_windows_are_replaced_without_a_warning(self):
        for value in ("272000", '"872000"', "872000.0", "1000000"):
            with self.subTest(value=value):
                self.output = io.StringIO()
                self.files[app.CODEX_CONFIG] = f"model_auto_compact_token_limit = 400000\nmodel_context_window = {value}\n"
                state = self.apply()
                self.assertEqual((state.failures, state.warnings), (0, 0))
                self.assertEqual(
                    self.files[app.CODEX_CONFIG],
                    "model_auto_compact_token_limit = 400000\nmodel_context_window = 872000\n",
                )

    def test_missing_config_fails_without_creating_it(self):
        self.files.pop(app.CODEX_CONFIG)
        with patch.object(Path, "open") as opened, patch.object(Path, "mkdir") as mkdir:
            self.assertEqual(self.apply().failures, 1)
        opened.assert_not_called()
        mkdir.assert_not_called()

    def test_dry_run_does_not_write(self):
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.files[app.CODEX_CONFIG], self.config)
        output = self.output.getvalue()
        self.assertIn("set model_auto_compact_token_limit in", output)
        self.assertIn("set model_context_window in", output)

    def test_dry_run_does_not_warn_about_the_window_it_would_replace(self):
        self.files[app.CODEX_CONFIG] = "model_auto_compact_token_limit = 400000\nmodel_context_window = 272000\n"
        state = self.apply(dry_run=True)
        self.assertEqual((state.failures, state.warnings), (0, 0))
        self.assertEqual(self.writes, [])

    def test_malformed_config_is_preserved(self):
        self.files[app.CODEX_CONFIG] = "model_auto_compact_token_limit = \n"
        self.assertEqual(self.apply().failures, 1)
        self.assertEqual(self.writes, [])

    def test_overrides_are_reported_without_values_and_kept(self):
        work = app.CODEX_CONFIG.parent / "work.config.toml"
        self.files[app.CODEX_CONFIG] = (
            "model_auto_compact_token_limit = 400000\nmodel_context_window = 872000\n"
            'model_auto_compact_token_limit_scope = "body_after_prefix"\n'
            "[profiles.fast]\nmodel_auto_compact_token_limit = 123456\n"
            "[profiles.plain]\nmodel = \"other\"\n"
        )
        self.files[work] = "model_auto_compact_token_limit = 123456\nmodel_context_window = 272000\n"
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 4))
        self.assertEqual(self.writes, [])
        output = self.output.getvalue()
        self.assertIn(f"model_auto_compact_token_limit in {work} overrides it", output)
        self.assertIn(f"model_auto_compact_token_limit_scope in {app.CODEX_CONFIG}", output)
        self.assertIn(f"model_context_window in {work} caps it", output)
        self.assertIn("profiles.fast.model_auto_compact_token_limit", output)
        self.assertNotIn("plain", output)
        for value in ("123456", "272000", "body_after_prefix"):
            self.assertNotIn(value, output)

    def test_harmless_neighbors_are_not_reported(self):
        work = app.CODEX_CONFIG.parent / "work.config.toml"
        self.files[app.CODEX_CONFIG] = 'model_auto_compact_token_limit_scope = "total"\n'
        self.files[work] = 'model = "gpt-6.3-astra"\nmodel_context_window = 500000\n'
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))

    def test_small_or_odd_profile_context_windows_are_reported(self):
        work = app.CODEX_CONFIG.parent / "work.config.toml"
        for value in ("444444", '"500000"', "500000.0"):
            with self.subTest(value=value):
                self.output = io.StringIO()
                self.files[work] = f"model_context_window = {value}\n"
                self.assertEqual(self.apply().warnings, 1)
                self.assertIn(f"model_context_window in {work} caps it", self.output.getvalue())
        self.files[work] = "model_context_window = 444445\n"
        self.assertEqual(self.apply().warnings, 0)

    def test_small_profile_window_with_total_scope_is_reported(self):
        work = app.CODEX_CONFIG.parent / "work.config.toml"
        self.files[work] = 'model_auto_compact_token_limit_scope = "total"\nmodel_context_window = 272000\n'
        self.assertEqual(self.apply().warnings, 1)
        self.assertIn(f"model_context_window in {work} caps it", self.output.getvalue())

    def test_body_after_prefix_scope_has_no_window_cap(self):
        # this scope skips the 90% cap; only the scope itself is reported
        work = app.CODEX_CONFIG.parent / "work.config.toml"
        self.files[work] = 'model_auto_compact_token_limit_scope = "body_after_prefix"\nmodel_context_window = 272000\n'
        self.assertEqual(self.apply().warnings, 1)
        output = self.output.getvalue()
        self.assertIn(f"model_auto_compact_token_limit_scope in {work}", output)
        self.assertNotIn("caps it", output)

    def test_unreadable_profile_is_reported(self):
        work = app.CODEX_CONFIG.parent / "work.config.toml"
        self.files[work] = "model_auto_compact_token_limit = \n"
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 1))
        self.assertIn(f"cannot read or parse {work}", self.output.getvalue())

    def test_step_runs_after_codex_model(self):
        index = app.SETTINGS.index(app.setting_codex_model)
        self.assertIs(app.SETTINGS[index + 1], app.setting_codex_autocompact)


class FffMcpRemovalTests(unittest.TestCase):
    codex = (
        '# keep comment\nmodel = "keep-model"\n\n'
        '[mcp_servers.fff]\ncommand = "/home/test/bin/fff-mcp"\n'
        'env = { FFF_MCP_IDLE_TIMEOUT_SECS = "0" }\n\n'
        '[model_providers.aivac]\n# keep provider comment\n'
        'experimental_bearer_token = "test-codex-key"\n'
    )
    claude = {
        "numStartups": 7,
        "mcpServers": {
            "fff": {"type": "stdio", "command": "/home/test/bin/fff-mcp"},
            "other": {"command": "/other", "env": {"OTHER_TOKEN": "test-claude-mcp-secret"}},
        },
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.codex_path = Path(tmp.name) / "config.toml"
        self.claude_path = Path(tmp.name) / ".claude.json"
        patch.object(app, "CODEX_CONFIG", self.codex_path).start()
        patch.object(app, "CLAUDE_CONFIG", self.claude_path).start()
        self.put(self.codex_path, self.codex)
        self.put(self.claude_path, json.dumps(self.claude))
        self.output = io.StringIO()

    def put(self, path, text):
        path.write_bytes(text.encode())
        path.chmod(0o644)

    def get(self, path):
        return path.read_bytes().decode()

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_codex_fff_mcp_absent(state)
            app.setting_claude_fff_mcp_absent(state)
        return state

    def remove_codex(self, text):
        self.put(self.codex_path, text)
        state = app.State(False)
        with redirect_stdout(self.output):
            self.assertTrue(app.ensure_absent(state, self.codex_path, ["mcp_servers", "fff"], "codex"))
        self.assertEqual(state.failures, 0)
        return self.get(self.codex_path)

    def assert_secrets_hidden(self):
        for secret in ("test-codex-key", "test-claude-mcp-secret", "OTHER_TOKEN"):
            self.assertNotIn(secret, self.output.getvalue())

    def test_removes_entries_and_keeps_other_content(self):
        self.assertEqual(self.apply().failures, 0)
        text = self.get(self.codex_path)
        codex = tomlkit.parse(text)
        self.assertNotIn("mcp_servers", codex)
        self.assertNotIn("fff", text)
        self.assertEqual(codex["model"], "keep-model")
        self.assertEqual(codex["model_providers"]["aivac"]["experimental_bearer_token"], "test-codex-key")
        self.assertIn("# keep comment", text)
        self.assertIn("# keep provider comment", text)
        claude_text = self.get(self.claude_path)
        self.assertEqual(json.loads(claude_text), {
            "numStartups": 7,
            "mcpServers": {"other": self.claude["mcpServers"]["other"]},
        })
        self.assertTrue(claude_text.startswith('{\n  "numStartups"'))
        self.assertTrue(claude_text.endswith("}\n"))
        self.assertIn("restart running codex sessions", self.output.getvalue())
        self.assertIn("restart running claude sessions", self.output.getvalue())

    def test_empty_json_mcp_servers_is_kept(self):
        self.put(self.claude_path, json.dumps({"mcpServers": {"fff": {"command": "/fff"}}}))
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(json.loads(self.get(self.claude_path)), {"mcpServers": {}})

    def test_credentials_are_hidden_and_files_kept_private(self):
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                self.assertEqual(self.apply(dry_run).failures, 0)
                self.assert_secrets_hidden()
                self.assertIn("diff hidden", self.output.getvalue())
        if not app.WINDOWS:
            for path in (self.codex_path, self.claude_path):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_sibling_servers_are_kept(self):
        self.put(self.codex_path, self.codex + '\n[mcp_servers.keep]\ncommand = "/keep"\n')
        self.assertEqual(self.apply().failures, 0)
        codex = tomlkit.parse(self.get(self.codex_path))
        self.assertEqual(codex["mcp_servers"].unwrap(), {"keep": {"command": "/keep"}})
        self.assertEqual(json.loads(self.get(self.claude_path))["mcpServers"], {"other": self.claude["mcpServers"]["other"]})

    def test_crlf_line_endings_are_kept(self):
        text = self.codex.replace("\n", "\r\n")
        self.assertEqual(self.remove_codex(text), text.replace(
            '[mcp_servers.fff]\r\ncommand = "/home/test/bin/fff-mcp"\r\n'
            'env = { FFF_MCP_IDLE_TIMEOUT_SECS = "0" }\r\n\r\n', ""))
        self.put(self.claude_path, json.dumps(self.claude, indent=2).replace("\n", "\r\n") + "\r\n")
        self.assertEqual(self.apply().failures, 0)
        claude_text = self.get(self.claude_path)
        self.assertNotIn("fff", claude_text)
        self.assertEqual(claude_text.count("\n"), claude_text.count("\r\n"))

    def test_comments_before_the_next_table_are_kept(self):
        head = '# keep comment\nmodel = "keep-model"\n\n'
        fff = '[mcp_servers.fff]\ncommand = "/fff"\n'
        cases = {
            "comment directly before next table": (
                head + fff + '# about other\n[other]\nkey = 1\n',
                head + '# about other\n[other]\nkey = 1\n'),
            "blank lines around comments": (
                head + fff + '\n# about other\n\n# more\n[other]\nkey = 1\n',
                head + '# about other\n\n# more\n[other]\nkey = 1\n'),
            "fff with a sub-table": (
                head + fff + '\n[mcp_servers.fff.env]\nA = "0"\n\n# about other\n[other]\nkey = 1\n',
                head + '# about other\n[other]\nkey = 1\n'),
            "fff as the last table": (
                head + fff + '\n# tail comment\n',
                head + '# tail comment\n'),
            "sibling server follows": (
                head + fff + '# about keep\n[mcp_servers.keep]\ncommand = "/keep"\n',
                head + '# about keep\n[mcp_servers.keep]\ncommand = "/keep"\n'),
            "mcp_servers split around another table": (
                fff + '# about other\n[other]\nkey = 1\n[mcp_servers.keep]\ncommand = "/keep"\n',
                '# about other\n[other]\nkey = 1\n[mcp_servers.keep]\ncommand = "/keep"\n'),
        }
        for name, (before, after) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.remove_codex(before), after)

    def test_already_absent_is_not_rewritten(self):
        self.assertEqual(self.apply().failures, 0)
        self.output = io.StringIO()
        before = {path: (self.get(path), path.stat().st_mtime_ns) for path in (self.codex_path, self.claude_path)}
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(before, {path: (self.get(path), path.stat().st_mtime_ns) for path in before})
        self.assertIn("already absent", self.output.getvalue())
        self.assertNotIn("restart", self.output.getvalue())

    def test_missing_files_are_not_failures(self):
        missing = Path(self.codex_path.parent) / "missing"
        with patch.object(app, "CODEX_CONFIG", missing / "config.toml"), \
                patch.object(app, "CLAUDE_CONFIG", missing / ".claude.json"):
            self.assertEqual(self.apply().failures, 0)
        self.assertFalse(missing.exists())

    def test_dry_run_writes_nothing(self):
        before = {path: (self.get(path), path.stat().st_mode) for path in (self.codex_path, self.claude_path)}
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(before, {path: (self.get(path), path.stat().st_mode) for path in before})
        self.assertIn("remove mcpServers.fff", self.output.getvalue())
        self.assertNotIn("restart", self.output.getvalue())

    def test_malformed_configs_are_preserved(self):
        for path, keys, text in (
            (self.codex_path, ["mcp_servers", "fff"], '[mcp_servers.fff\ncommand = "/fff"\n'),
            (self.claude_path, ["mcpServers", "fff"], '{"mcpServers": {"fff": x}}'),
            (self.claude_path, ["mcpServers", "fff"], '[{"mcpServers": {"fff": {}}}]'),
        ):
            with self.subTest(path=path.name, text=text):
                self.put(path, text)
                state = app.State(False)
                with redirect_stdout(self.output):
                    self.assertFalse(app.ensure_absent(state, path, keys, "test"))
                self.assertEqual(state.failures, 1)
                self.assertEqual(self.get(path), text)

    def test_settings_remove_fff_instead_of_installing_it(self):
        self.assertIn(app.setting_codex_fff_mcp_absent, app.SETTINGS)
        self.assertIn(app.setting_claude_fff_mcp_absent, app.SETTINGS)
        for setting in (app.setting_fff_mcp_binary, app.setting_codex_fff_mcp, app.setting_claude_fff_mcp):
            self.assertNotIn(setting, app.SETTINGS)


class PlaywrightMcpTests(unittest.TestCase):
    codex = (
        '# keep comment\nmodel = "keep-model"\n\n'
        '[model_providers.aivac]\nexperimental_bearer_token = "test-codex-key"\n'
    )
    claude = {
        "numStartups": 7,
        "mcpServers": {"other": {"command": "/other", "env": {"OTHER_TOKEN": "test-claude-mcp-secret"}}},
    }
    args = ["@playwright/mcp@latest", "--isolated", "--headless"]
    codex_entry = {"command": "npx", "args": args}
    claude_entry = {"type": "stdio", "command": "npx", "args": args, "env": {}}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.codex_path = Path(tmp.name) / "config.toml"
        self.claude_path = Path(tmp.name) / ".claude.json"
        patch.object(app, "CODEX_CONFIG", self.codex_path).start()
        patch.object(app, "CLAUDE_CONFIG", self.claude_path).start()
        patch.object(app, "WINDOWS", False).start()
        # a plain Linux host by default, also when the tests run on NixOS
        self.nixos = Path(tmp.name) / "NIXOS"
        self.system_bin = Path(tmp.name) / "sw" / "bin"
        patch.object(app, "NIXOS_MARKER", self.nixos).start()
        patch.object(app, "NIXOS_SYSTEM_BIN", self.system_bin).start()
        self.codex_path.write_text(self.codex)
        self.claude_path.write_text(json.dumps(self.claude, indent=2) + "\n")
        self.output = io.StringIO()

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_codex_playwright_mcp(state)
            app.setting_claude_playwright_mcp(state)
        return state

    def make_nixos(self, *browsers):
        self.nixos.touch()
        self.system_bin.mkdir(parents=True)
        for name in browsers:
            (self.system_bin / name).touch()

    def written_args(self):
        codex = tomlkit.parse(self.codex_path.read_text())["mcp_servers"]["playwright"].unwrap()
        claude = json.loads(self.claude_path.read_text())["mcpServers"]["playwright"]
        self.assertEqual(codex["command"], "npx")
        self.assertEqual(claude["command"], "npx")
        self.assertEqual(codex["args"], claude["args"])
        return codex["args"]

    def snapshot(self):
        return {path: (path.read_text(), path.stat().st_mtime_ns) for path in (self.codex_path, self.claude_path)}

    def run_main(self, argv, npx):
        which = lambda name: npx if name == "npx" else None
        with patch.object(app.shutil, "which", side_effect=which), redirect_stdout(self.output):
            return app.main(argv)

    def test_both_entries_written_and_other_content_kept(self):
        self.assertEqual(self.apply().failures, 0)
        text = self.codex_path.read_text()
        codex = tomlkit.parse(text)
        self.assertEqual(codex["mcp_servers"]["playwright"].unwrap(), self.codex_entry)
        self.assertIn(
            '[mcp_servers.playwright]\ncommand = "npx"\n'
            'args = ["@playwright/mcp@latest", "--isolated", "--headless"]\n', text)
        self.assertEqual(codex["model"], "keep-model")
        self.assertEqual(codex["model_providers"]["aivac"]["experimental_bearer_token"], "test-codex-key")
        self.assertIn("# keep comment", text)
        self.assertEqual(json.loads(self.claude_path.read_text()), {
            "numStartups": 7,
            "mcpServers": {**self.claude["mcpServers"], "playwright": self.claude_entry},
        })
        for secret in ("test-codex-key", "test-claude-mcp-secret"):
            self.assertNotIn(secret, self.output.getvalue())
        if app.os.name != "nt":
            for path in (self.codex_path, self.claude_path):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_stale_entries_are_replaced(self):
        self.codex_path.write_text(self.codex + '[mcp_servers.playwright]\ncommand = "/old/npx"\nargs = []\n')
        self.claude_path.write_text(json.dumps({"mcpServers": {"playwright": {"command": "npx", "args": ["-y"]}}}))
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(tomlkit.parse(self.codex_path.read_text())["mcp_servers"]["playwright"].unwrap(), self.codex_entry)
        self.assertEqual(json.loads(self.claude_path.read_text())["mcpServers"]["playwright"], self.claude_entry)

    def test_linux_args(self):
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))
        self.assertEqual(self.written_args(), self.args)

    def test_nixos_uses_system_chromium(self):
        self.make_nixos("chromium", "google-chrome-stable")
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 0))
        self.assertEqual(self.written_args(), [*self.args, "--executable-path", str(self.system_bin / "chromium")])

    def test_nixos_without_chromium_falls_back_to_chrome(self):
        self.make_nixos("google-chrome-stable")
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 1))
        self.assertEqual(
            self.written_args(), [*self.args, "--executable-path", str(self.system_bin / "google-chrome-stable")])
        self.assertIn(f"{self.system_bin / 'chromium'} not found", self.output.getvalue())

    def test_nixos_without_a_browser_leaves_the_flag_out(self):
        self.make_nixos()
        state = self.apply()
        self.assertEqual((state.failures, state.warnings), (0, 1))
        self.assertEqual(self.written_args(), self.args)
        self.assertIn("no --executable-path", self.output.getvalue())

    def test_windows_claude_runs_npx_through_cmd(self):
        # Windows never counts as NixOS, even with a marker file
        self.make_nixos("chromium")
        with patch.object(app, "WINDOWS", True):
            self.assertEqual(self.apply().failures, 0)
        self.assertEqual(json.loads(self.claude_path.read_text())["mcpServers"]["playwright"], {
            "type": "stdio", "command": "cmd", "args": ["/c", "npx", *self.args], "env": {},
        })
        self.assertEqual(tomlkit.parse(self.codex_path.read_text())["mcp_servers"]["playwright"].unwrap(), self.codex_entry)

    def test_already_correct_is_a_no_op(self):
        self.assertEqual(self.apply().failures, 0)
        before = self.snapshot()
        self.output = io.StringIO()
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.output.getvalue().count("already correct"), 2)

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(before, self.snapshot())
        self.assertIn("set mcp_servers.playwright", self.output.getvalue())
        self.assertIn("set mcpServers.playwright", self.output.getvalue())

    def test_missing_configs_fail_without_creating_them(self):
        self.codex_path.unlink()
        self.claude_path.unlink()
        self.assertEqual(self.apply().failures, 2)
        self.assertFalse(self.codex_path.exists())
        self.assertFalse(self.claude_path.exists())

    def test_missing_npx_aborts_before_any_setting(self):
        for argv in ([], ["--dry-run"]):
            with self.subTest(argv=argv):
                setting = Mock()
                before = self.snapshot()
                with patch.object(app, "SETTINGS", [setting, app.setting_codex_playwright_mcp]):
                    self.assertEqual(self.run_main(argv, npx=None), 1)
                setting.assert_not_called()
                self.assertEqual(before, self.snapshot())
                self.assertIn("npx not found on PATH", self.output.getvalue())

    def test_npx_on_path_runs_the_settings(self):
        with patch.object(app, "SETTINGS", [app.setting_codex_playwright_mcp, app.setting_claude_playwright_mcp]):
            self.assertEqual(self.run_main([], npx="/usr/bin/npx"), 0)
        self.assertIn("playwright", json.loads(self.claude_path.read_text())["mcpServers"])
        self.assertIn("playwright", tomlkit.parse(self.codex_path.read_text())["mcp_servers"])

    def test_steps_run_after_fff_removal(self):
        index = app.SETTINGS.index(app.setting_claude_fff_mcp_absent)
        self.assertEqual(
            app.SETTINGS[index + 1:index + 4],
            [
                app.setting_codex_playwright_chrome_absent,
                app.setting_codex_playwright_mcp,
                app.setting_claude_playwright_mcp,
            ],
        )


class PlaywrightChromeRemovalTests(unittest.TestCase):
    chrome = (
        '[mcp_servers.playwright_chrome]\ncommand = "pnpm"\n'
        'args = ["dlx", "@playwright/mcp@0.0.80", "--headless", "--isolated", '
        '"--executable-path", "/run/current-system/sw/bin/chromium", "--viewport-size", "1280x900"]\n'
        'enabled = false\n\n'
    )
    head = '# keep comment\nmodel = "keep-model"\n\n'
    tail = (
        '[mcp_servers.playwright]\ncommand = "npx"\nargs = ["@playwright/mcp@latest"]\n\n'
        '[model_providers.aivac]\nexperimental_bearer_token = "test-codex-key"\n'
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.codex_path = Path(tmp.name) / "config.toml"
        patch.object(app, "CODEX_CONFIG", self.codex_path).start()
        self.codex_path.write_text(self.head + self.chrome + self.tail)
        self.output = io.StringIO()

    def apply(self, dry_run=False):
        state = app.State(dry_run)
        with redirect_stdout(self.output):
            app.setting_codex_playwright_chrome_absent(state)
        return state

    def snapshot(self):
        return self.codex_path.read_text(), self.codex_path.stat().st_mtime_ns

    def test_removes_only_playwright_chrome(self):
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(self.codex_path.read_text(), self.head + self.tail)
        self.assertNotIn("test-codex-key", self.output.getvalue())
        self.assertIn("restart running codex sessions to unload playwright_chrome", self.output.getvalue())

    def test_absent_is_a_no_op(self):
        self.codex_path.write_text(self.head + self.tail)
        before = self.snapshot()
        self.assertEqual(self.apply().failures, 0)
        self.assertEqual(before, self.snapshot())
        self.assertIn("mcp_servers.playwright_chrome already absent", self.output.getvalue())
        self.assertNotIn("restart", self.output.getvalue())

    def test_missing_config_is_not_a_failure(self):
        self.codex_path.unlink()
        self.assertEqual(self.apply().failures, 0)
        self.assertFalse(self.codex_path.exists())

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.apply(dry_run=True).failures, 0)
        self.assertEqual(before, self.snapshot())
        self.assertIn("remove mcp_servers.playwright_chrome", self.output.getvalue())
        self.assertNotIn("restart", self.output.getvalue())


class WorkingBashTests(unittest.TestCase):
    def test_only_bash_counts(self):
        cases = [
            (subprocess.CompletedProcess([], 0, "5.2.37(1)-release", ""), True),
            (subprocess.CompletedProcess([], 0, "", ""), False),  # zsh or sh
            (subprocess.CompletedProcess([], 1, "5.2", ""), False),
            (FileNotFoundError(), False),
            (subprocess.TimeoutExpired("bash", 10), False),
        ]
        for result, expected in cases:
            with self.subTest(result=result):
                effect = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with patch.object(app.subprocess, "run", **effect):
                    self.assertEqual(app.is_working_bash("/some/shell"), expected)

    def test_real_shells(self):
        bash = app.shutil.which("bash")
        if bash:
            self.assertTrue(app.is_working_bash(bash))
        zsh = app.shutil.which("zsh")
        if zsh:
            self.assertFalse(app.is_working_bash(zsh))


if __name__ == "__main__":
    unittest.main()
