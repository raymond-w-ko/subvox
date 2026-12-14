#!/usr/bin/env -S uv run --script
#
# /// script
# requires-python = ">=3.14"
# dependencies = ["tomlkit"]
# ///
"""
apply my AI agent settings to the local machine.

Each "setting" is a small check-and-fix step. It prints one colored status
line so it is obvious what was already fine, what was changed, and what
could not be fixed. TOML and JSON config files are merged in place: only
the keys a setting owns are touched, everything else in the file is kept
(tomlkit preserves comments and formatting).

usage:
    apply_my_ai_settings.py            # check and fix
    apply_my_ai_settings.py --dry-run  # check only, never write

Gateway setup: put base_url and api_key in ~/.config/ai/proxy.json.
See docs/ai-settings.md for details.
"""

from __future__ import annotations

import argparse
import difflib
import getpass
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import tomlkit

HOME = Path.home()
# this script lives in subvox/bin, so the repo root is one level up
SUBVOX_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = SUBVOX_ROOT / "ai" / "skills"
CODEX_CONFIG = HOME / ".codex" / "config.toml"
CLAUDE_CONFIG = HOME / ".claude.json"
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
CLAUDE_INSTALLED_PLUGINS = HOME / ".claude" / "plugins" / "installed_plugins.json"
GROK_CONFIG = Path(os.environ.get("GROK_HOME") or HOME / ".grok").expanduser() / "config.toml"
PI_MODELS = HOME / ".pi" / "agent" / "models.json"
PI_AUTH = HOME / ".pi" / "agent" / "auth.json"
AI_PROXY_CONFIG = HOME / ".config" / "ai" / "proxy.json"
# (plugin id, marketplace name, github repo), managed through `claude plugin`
CLAUDE_PLUGINS = [
    ("codex@openai-codex", "openai-codex", "openai/codex-plugin-cc"),
    # ("fable-advisor@fable-advisor", "fable-advisor", "raymond-w-ko/fable-advisor"),
]
CLAUDE_UNINSTALL_PLUGINS = ["fable-advisor@fable-advisor"]
CLAUDE_AUTO_COMPACT_WINDOW = 400000
CODEX_AUTO_COMPACT_TOKEN_LIMIT = 400000
# the max_context_window of gpt-6.3-astra; codex caps the limit above at 90% of the window
CODEX_MODEL_CONTEXT_WINDOW = 872000
# 100 years; not 0: older Claude Code turned off transcripts with it, current versions reject it
CLAUDE_CLEANUP_PERIOD_DAYS = 36500
WINDOWS = os.name == "nt"
# the system folder of Claude Code managed settings (managed-settings.json and managed-settings.d/)
if WINDOWS:
    CLAUDE_MANAGED_SETTINGS_DIR = Path(r"C:\Program Files\ClaudeCode")
elif sys.platform == "darwin":
    CLAUDE_MANAGED_SETTINGS_DIR = Path("/Library/Application Support/ClaudeCode")
else:
    CLAUDE_MANAGED_SETTINGS_DIR = Path("/etc/claude-code")
# where else Claude Code reads managed policy (see claude_managed_policies)
CLAUDE_POLICY_DOMAIN = "com.anthropic.claudecode"
CLAUDE_MANAGED_PREFERENCES = Path("/Library/Managed Preferences")
CLAUDE_POLICY_KEY = r"SOFTWARE\Policies\ClaudeCode"
WSL_WINDOWS_MANAGED_SETTINGS_DIR = Path("/mnt/c/Program Files/ClaudeCode")
WSL_REG_EXE = Path("/mnt/c/Windows/System32/reg.exe")
# a policy source that is not there, unlike None, a source that cannot be read
ABSENT = object()
FFF_REPO = "dmtrKovalenko/fff"
FFF_MCP_NAME = "fff-mcp.exe" if WINDOWS else "fff-mcp"
# upstream's installer defaults to ~/.local/bin; on unix ~/bin is where the
# other hand-installed binaries live, so keep it there
FFF_MCP_DIR = HOME / ".local" / "bin" if WINDOWS else HOME / "bin"
FFF_MCP_BIN = FFF_MCP_DIR / FFF_MCP_NAME
FFF_MCP_ENV = {"FFF_MCP_IDLE_TIMEOUT_SECS": "0"}
# the self-contained one-line command from the README of microsoft/playwright-mcp:
# npx fetches and caches the package, so npx on PATH is a hard requirement.
# --isolated keeps the browser profile in memory, so sessions do not share or
# lock a profile on disk; --headless opens no window
PLAYWRIGHT_MCP_ARGS = ["@playwright/mcp@latest", "--isolated", "--headless"]
# NixOS has no /opt/google/chrome/chrome, the default `chrome` channel, and the
# browsers that Playwright downloads usually do not run there, so use the
# system browser; the /run/current-system path survives Nix rebuilds
NIXOS_MARKER = Path("/etc/NIXOS")
NIXOS_SYSTEM_BIN = Path("/run/current-system/sw/bin")
NIXOS_BROWSERS = ["chromium", "google-chrome-stable"]

# --- colors -----------------------------------------------------------------

# assume a modern terminal that understands ANSI colors, even on Windows
USE_COLOR = os.environ.get("NO_COLOR") is None


def paint(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def ok(msg: str) -> None:
    print(f"  {paint('32', 'OK   ')} {msg}")


def fixed(msg: str) -> None:
    print(f"  {paint('33', 'FIXED')} {msg}")


def would(msg: str) -> None:
    print(f"  {paint('35', 'WOULD')} {msg}")


def warn(msg: str) -> None:
    print(f"  {paint('1;33', 'WARN ')} {msg}")


def fail(msg: str) -> None:
    print(f"  {paint('31', 'FAIL ')} {msg}")


def info(msg: str) -> None:
    print(f"  {paint('36', 'INFO ')} {msg}")


def header(msg: str) -> None:
    print(paint("1;36", f"== {msg}"))


def show_diff(path: Path, old: str, new: str) -> None:
    """Print a unified diff of a file rewrite, colored like git diff."""
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"{path} (before)",
        tofile=f"{path} (after)",
    )
    for line in lines:
        line = line.rstrip("\n")
        if line.startswith(("+++", "---")):
            print(paint("1", f"        {line}"))
        elif line.startswith("@@"):
            print(paint("36", f"        {line}"))
        elif line.startswith("+"):
            print(paint("32", f"        {line}"))
        elif line.startswith("-"):
            print(paint("31", f"        {line}"))
        else:
            print(f"        {line}")


# --- state ------------------------------------------------------------------


class State:
    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run
        self.failures = 0
        self.warnings = 0
        # set by setting_fff_mcp_binary, consumed by the MCP config settings
        self.fff_mcp_bin: Path | None = None
        # computed once by playwright_mcp_args, shared by the codex and claude steps
        self.playwright_mcp_args: list[str] | None = None

    def warn(self, msg: str) -> None:
        self.warnings += 1
        warn(msg)

    def fail(self, msg: str) -> None:
        self.failures += 1
        fail(msg)


# --- file merge helpers -----------------------------------------------------


def to_toml_value(value: Any, top: bool = True) -> Any:
    """Convert plain Python data into tomlkit items.

    The top-level dict becomes a real table (`[mcp_servers.fff]`) and nested
    dicts become inline tables (`env = { ... }`), matching what codex writes.
    """
    if isinstance(value, dict):
        table = tomlkit.table() if top else tomlkit.inline_table()
        for key, item in value.items():
            table[key] = to_toml_value(item, top=False)
        return table
    if isinstance(value, list):
        array = tomlkit.array()
        for item in value:
            array.append(to_toml_value(item, top=False))
        return array
    return value


def get_path(doc: Any, keys: list[str]) -> Any:
    node = doc
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def set_path(doc: Any, keys: list[str], value: Any, make_table: Callable[[], Any]) -> None:
    node = doc
    for key in keys[:-1]:
        if key not in node or not isinstance(node[key], dict):
            node[key] = make_table()
        node = node[key]
    node[keys[-1]] = value


def unwrap(value: Any) -> Any:
    """Turn tomlkit containers into plain Python data for comparison."""
    return value.unwrap() if hasattr(value, "unwrap") else value


def is_sensitive(path: Path) -> bool:
    """Files whose diffs are hidden and which are written with mode 600."""
    # Even unrelated edits can include credentials in unified diff context;
    # ~/.claude.json holds the env values of MCP servers.
    return path in (CODEX_CONFIG, CLAUDE_CONFIG, CLAUDE_SETTINGS, PI_MODELS, GROK_CONFIG)


def ensure_entry(
    state: State,
    path: Path,
    keys: list[str],
    desired: Any,
    label: str,
    *,
    sensitive: bool = False,
    create: bool = False,
) -> bool:
    """Make sure `keys` in the TOML or JSON file at `path` equals `desired`.

    `desired` may be a scalar or a dict. A dict entry is replaced as a whole
    so stale keys go away; the rest of the file is left untouched.
    """
    dotted = ".".join(keys)
    sensitive = sensitive or is_sensitive(path)
    exists = path.is_file()
    if not exists and not create:
        state.fail(f"{label}: {path} does not exist")
        return False

    is_toml = path.suffix == ".toml"
    try:
        text = path.read_text() if exists else ("" if is_toml else "{}\n")
        doc = tomlkit.parse(text) if is_toml else json.loads(text)
    except (OSError, ValueError, tomlkit.exceptions.ParseError):
        state.fail(f"{label}: cannot read or parse {path}")
        return False
    if not isinstance(doc, dict):
        state.fail(f"{label}: expected an object in {path}")
        return False

    current = unwrap(get_path(doc, keys))
    # the type check stops 400000.0 == 400000 and True == 1 from counting as correct
    if type(current) is type(desired) and current == desired:
        ok(f"{label}: {dotted} already correct in {path}")
        return True

    if is_toml:
        set_path(doc, keys, to_toml_value(desired), tomlkit.table)
        new_text = tomlkit.dumps(doc)
    else:
        set_path(doc, keys, desired, dict)
        new_text = json.dumps(doc, indent=2) + "\n"

    if state.dry_run:
        would(f"{label}: set {dotted} in {path}")
    else:
        try:
            if not exists:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as stream:
                    if sensitive and not WINDOWS:
                        os.chmod(path, 0o600)
                    stream.write(new_text)
            else:
                if sensitive and not WINDOWS:
                    path.chmod(0o600)
                path.write_text(new_text)
        except OSError:
            state.fail(f"{label}: cannot write {path}")
            return False
        fixed(f"{label}: set {dotted} in {path}")
    if sensitive:
        info(f"{label}: values and diff hidden (contains credentials)")
    else:
        info(f"{label}: {dotted} was {current!r}")
        show_diff(path, text, new_text)
    return True


def table_trivia(table: Any) -> str:
    """Comments and blank lines at the end of a TOML table, as text.

    tomlkit attaches a comment that sits before a table header to the end of
    the table above it, so this text belongs to whatever follows the table.
    Blank lines before the first comment are left out, because the item in
    front of a removed table already ends with its own separator.
    """
    body = table.value.body
    end = len(body)
    while end and isinstance(body[end - 1][1], (tomlkit.items.Comment, tomlkit.items.Whitespace, tomlkit.items.Null)):
        end -= 1
    if end == len(body) and end and isinstance(body[-1][1], tomlkit.items.Table):
        # a sub-table such as [mcp_servers.fff.env] holds the trailing text
        return table_trivia(body[-1][1])
    lines = "".join(item.as_string() for _, item in body[end:]).splitlines(keepends=True)
    while lines and not lines[0].strip():
        lines.pop(0)
    return "".join(lines)


def remove_toml_key(owner: Any, key: str) -> None:
    """Delete `key` from a tomlkit document or table.

    A removed table takes its trailing comments with it in tomlkit, so they
    are put back in its place.
    """
    if isinstance(owner, tomlkit.container.OutOfOrderTableProxy):
        # a table split around other tables, such as [mcp_servers.a] ...
        # [other] ... [mcp_servers.b]: remove the key from the parts that hold it
        parts = [part for part in getattr(owner, "_tables", []) if key in part]
        for part in parts:
            remove_toml_key(part, key)
        if parts:
            return
    container = owner if isinstance(owner, tomlkit.container.Container) else getattr(owner, "value", None)
    slots = []
    if isinstance(container, tomlkit.container.Container):
        slots = [
            (i, table_trivia(item))
            for i, (k, item) in enumerate(container.body)
            if k is not None and k.key == key and isinstance(item, tomlkit.items.Table)
        ]
    del owner[key]
    for i, trivia in slots:
        # tomlkit leaves a Null placeholder in the slot of a removed key
        if trivia and isinstance(container.body[i][1], tomlkit.items.Null):
            container.body[i] = (None, tomlkit.items.Whitespace(trivia))


def ensure_absent(state: State, path: Path, keys: list[str], label: str) -> bool:
    """Make sure `keys` is not in the TOML or JSON file at `path`.

    Only the entry at `keys` is removed; the rest of the file is left
    untouched. In TOML, parent tables that become empty are removed too.
    Comments in front of the next table and line endings are kept. A missing
    file has nothing to remove. Returns True when the entry was present, so
    it was removed (or would be, in a dry run).
    """
    dotted = ".".join(keys)
    sensitive = is_sensitive(path)
    if not path.is_file():
        ok(f"{label}: {dotted} already absent, {path} does not exist")
        return False

    is_toml = path.suffix == ".toml"
    try:
        # newline="" keeps CRLF line endings, which tomlkit preserves
        text = path.read_text(newline="")
        doc = tomlkit.parse(text) if is_toml else json.loads(text)
    except (OSError, ValueError, tomlkit.exceptions.ParseError):
        state.fail(f"{label}: cannot read or parse {path}")
        return False
    if not isinstance(doc, dict):
        state.fail(f"{label}: expected an object in {path}")
        return False

    # parents[i] is the container that holds keys[i]
    parents = [doc]
    for key in keys[:-1]:
        node = parents[-1].get(key)
        if not isinstance(node, dict):
            break
        parents.append(node)
    if len(parents) < len(keys) or keys[-1] not in parents[-1]:
        ok(f"{label}: {dotted} already absent from {path}")
        return False

    if is_toml:
        remove_toml_key(parents[-1], keys[-1])
        # drop tables that only held the removed entry, such as mcp_servers;
        # look each one up again, since a split table is a fresh view each time
        for depth in range(len(keys) - 1, 0, -1):
            table = get_path(doc, keys[:depth])
            if not isinstance(table, dict) or table:
                break
            remove_toml_key(get_path(doc, keys[: depth - 1]), keys[depth - 1])
        new_text = tomlkit.dumps(doc)
    else:
        del parents[-1][keys[-1]]
        new_text = json.dumps(doc, indent=2) + "\n"
        if "\r\n" in text:
            new_text = new_text.replace("\n", "\r\n")

    if state.dry_run:
        would(f"{label}: remove {dotted} from {path}")
    else:
        try:
            if sensitive and not WINDOWS:
                path.chmod(0o600)
            path.write_text(new_text, newline="")
        except OSError:
            state.fail(f"{label}: cannot write {path}")
            return False
        fixed(f"{label}: removed {dotted} from {path}")
    if sensitive:
        info(f"{label}: diff hidden (contains credentials)")
    else:
        show_diff(path, text, new_text)
    return True


# --- settings ---------------------------------------------------------------


def setting_gateway(state: State) -> None:
    header("AIVAC: codex, claude, pi, and grok")
    try:
        proxy = json.loads(AI_PROXY_CONFIG.read_text())
    except (OSError, ValueError):
        state.fail(f"gateway: cannot read or parse {AI_PROXY_CONFIG}")
        return
    key = proxy.get("api_key") if isinstance(proxy, dict) else None
    if (
        not isinstance(key, str)
        or not key
        or any(c.isspace() for c in key)
        or key == "YOUR_GATEWAY_KEY"
    ):
        state.fail(f"gateway: set a non-empty api_key string in {AI_PROXY_CONFIG}")
        return
    base_url = proxy.get("base_url")
    try:
        if (
            not isinstance(base_url, str)
            or not base_url
            or any(c.isspace() for c in base_url)
        ):
            raise ValueError
        url = urlsplit(base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            raise ValueError
        url.port  # Validate an explicit port before changing either client.
    except ValueError:
        state.fail(f"gateway: set base_url to an HTTP(S) root URL in {AI_PROXY_CONFIG}")
        return
    base_url = base_url.rstrip("/")
    if base_url.endswith("/v1"):
        base_url = base_url[:-3]

    grok_model = proxy.get("grok_model", "grok-4.6")
    if (
        not isinstance(grok_model, str)
        or not grok_model
        or any(c.isspace() for c in grok_model)
    ):
        state.fail(f"gateway: set grok_model to a model ID in {AI_PROXY_CONFIG}")
        return

    if ensure_entry(
        state,
        CODEX_CONFIG,
        ["model_providers", "aivac"],
        {
            "name": "AIVAC",
            "base_url": base_url + "/v1",
            "wire_api": "responses",
            "experimental_bearer_token": key,
            "requires_openai_auth": False,
            "supports_websockets": True,
        },
        "codex",
        sensitive=True,
    ):
        ensure_entry(
            state,
            CODEX_CONFIG,
            ["model_provider"],
            "aivac",
            "codex",
            sensitive=True,
        )

    for name, value in {
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
    }.items():
        if not ensure_entry(
            state,
            CLAUDE_SETTINGS,
            ["env", name],
            value,
            "claude",
            sensitive=True,
            create=True,
        ):
            break

    setting_pi_gateway(state, base_url, key)
    setting_grok_gateway(state, base_url, key, grok_model)


def setting_grok_gateway(state: State, base_url: str, key: str, model: str) -> None:
    if not ensure_entry(
        state,
        GROK_CONFIG,
        ["model", "proxy"],
        {
            "name": "AIVAC",
            "model": model,
            "base_url": base_url + "/v1",
            "api_key": key,
            "api_backend": "responses",
            "supports_backend_search": True,
        },
        "grok",
        create=True,
    ):
        return

    for purpose in ("default", "web_search", "session_summary", "image_description"):
        if not ensure_entry(
            state, GROK_CONFIG, ["models", purpose], "proxy", "grok", create=True
        ):
            return


def setting_pi_gateway(state: State, base_url: str, key: str) -> None:
    # Pi interprets $ references and leading ! commands in apiKey strings.
    pi_key = key.replace("$", "$$")
    if pi_key.startswith("!"):
        pi_key = "$" + pi_key
    for provider, desired in {
        "openai": {"baseUrl": base_url + "/v1", "apiKey": pi_key},
        "xai": {"baseUrl": base_url + "/v1", "apiKey": pi_key},
        "anthropic": {
            "baseUrl": base_url,
            "apiKey": pi_key,
            "authHeader": True,
            "headers": {"x-api-key": ""},
        },
    }.items():
        if not ensure_entry(
            state,
            PI_MODELS,
            ["providers", provider],
            desired,
            "pi",
            create=True,
        ):
            return

    if not ensure_pi_anthropic_plugin_absent(state):
        return

    # Stored credentials take precedence over the gateway keys in models.json.
    auth_exists = PI_AUTH.exists() or PI_AUTH.is_symlink()
    auth_is_empty = False
    if PI_AUTH.is_file():
        try:
            auth_is_empty = json.loads(PI_AUTH.read_text()) == {}
        except (OSError, ValueError):
            pass
    try:
        if auth_is_empty:
            ok(f"pi: {PI_AUTH} already contains an empty object")
        elif state.dry_run:
            action = "replace" if auth_exists else "create"
            would(f"pi: {action} {PI_AUTH} with an empty object (all saved provider credentials)")
        else:
            PI_AUTH.write_text("{}\n")
            if not WINDOWS:
                PI_AUTH.chmod(0o600)
            action = "cleared" if auth_exists else "created"
            fixed(f"pi: {action} {PI_AUTH} (all saved provider credentials)")
    except OSError:
        state.fail(f"pi: cannot clear {PI_AUTH}")


def ensure_pi_anthropic_plugin_absent(state: State) -> bool:
    if WINDOWS:
        info("pi: skipping pi.sh plugin check on Windows")
        return True

    plugin = "npm:pi-anthropic-oauth"
    binary = shutil.which("pi.sh")
    if binary is None:
        state.fail("pi: pi.sh is not on PATH; cannot check conflicting plugin")
        return False

    def run(*args: str) -> str:
        proc = subprocess.run(
            [binary, *args], capture_output=True, text=True, timeout=180
        )
        if proc.returncode != 0:
            raise RuntimeError(f"pi.sh {' '.join(args)} failed (exit {proc.returncode})")
        return proc.stdout

    def installed() -> bool:
        return plugin in {line.strip() for line in run("list").splitlines()}

    try:
        if not installed():
            ok(f"pi: {plugin} already absent")
            return True
        if state.dry_run:
            would(f"pi.sh uninstall {plugin}")
            return True
        run("uninstall", plugin)
        if installed():
            state.fail(f"pi: {plugin} still installed after uninstall")
            return False
    except RuntimeError as error:
        state.fail(str(error))
        return False
    except (OSError, subprocess.TimeoutExpired):
        state.fail("pi: package command could not complete")
        return False
    fixed(f"pi: uninstalled {plugin} (restart pi to unload)")
    return True


# --- fff-mcp release download ------------------------------------------------

# (major, minor, patch, 1 for a release / 0 for a prerelease). Tuple order
# matches semver precedence closely enough: a prerelease sorts below the
# release it precedes, and build metadata is ignored.
Version = tuple[int, int, int, int]

VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?")


def parse_version(text: str) -> Version | None:
    """Parse "v0.11.0" or "0.11.1-nightly.e3f694a"; None if not a version."""
    match = VERSION_RE.fullmatch(text.strip())
    if match is None:
        return None
    major, minor, patch, prerelease, _build = match.groups()
    return (int(major), int(minor), int(patch), 0 if prerelease else 1)


def fff_mcp_target() -> str | None:
    """Rust target triple used in the upstream release asset names."""
    machine = platform.machine().lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine)
    if arch is None:
        return None
    if WINDOWS:
        return f"{arch}-pc-windows-msvc"
    if sys.platform == "darwin":
        return f"{arch}-apple-darwin"
    if sys.platform.startswith("linux"):
        # the static musl build runs on any distro, including NixOS without nix-ld
        return f"{arch}-unknown-linux-musl"
    return None


def installed_fff_mcp_version(binary: Path) -> str | None:
    """Version string reported by `fff-mcp --version`, or None if unusable."""
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return None
    try:
        proc = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=SUBVOX_ROOT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    # the output looks like "fff-mcp 0.11.0 (95fd777c2529fc7b4d7572dabff64cc07268f2c5)"
    words = proc.stdout.split()
    if proc.returncode != 0 or len(words) < 2:
        return None
    return words[1]


def gh_json(args: list[str]) -> Any:
    """Run a `gh` command that prints JSON and return the parsed value."""
    if shutil.which("gh") is None:
        raise RuntimeError("gh is not installed")
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {error}") from error
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()
        raise RuntimeError(f"gh {' '.join(args[:2])}: {detail[-1] if detail else f'exit {proc.returncode}'}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"gh {' '.join(args[:2])} printed invalid JSON: {error}") from error


def latest_fff_mcp_release(target: str) -> tuple[str, str]:
    """Newest stable upstream release that ships fff-mcp for target: (tag, asset).

    `gh` makes the API calls with the logged-in token, so they are not subject
    to the anonymous rate limit. Releases are ordered by semver rather than by
    publish date, so a backported patch of an older minor never wins.
    """
    releases = gh_json(
        [
            "release",
            "list",
            "--repo",
            FFF_REPO,
            "--exclude-drafts",
            "--exclude-pre-releases",
            "--limit",
            "50",
            "--json",
            "tagName",
        ]
    )
    stable: list[tuple[Version, str]] = []
    for release in releases:
        tag = release.get("tagName", "")
        version = parse_version(tag)
        # tags such as "nightly" or "0.11.1-nightly.e3f694a" are never stable,
        # whatever the prerelease flag says
        if version is not None and version[3] == 1:
            stable.append((version, tag))
    if not stable:
        raise RuntimeError(f"{FFF_REPO} has no stable release")
    stable.sort(reverse=True)
    wanted = f"fff-mcp-{target}" + (".exe" if WINDOWS else "")
    # a stable release missing our asset is a broken release, so only look a few back
    for _version, tag in stable[:3]:
        release = gh_json(["release", "view", tag, "--repo", FFF_REPO, "--json", "assets"])
        names = {asset["name"] for asset in release.get("assets", [])}
        if wanted in names and f"{wanted}.sha256" in names:
            return tag, wanted
        executables = sorted(n for n in names if n.startswith("fff-mcp-") and not n.endswith(".sha256"))
        info(f"{tag} has no {wanted}; executables: {', '.join(executables) or 'none'}")
    raise RuntimeError(f"no recent stable release of {FFF_REPO} ships {wanted}")


def download_fff_mcp(tag: str, asset: str, dest: Path) -> None:
    """Download asset from release tag, verify its sha256, and install it at dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # download next to dest so the final os.replace stays on one filesystem
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".fff-mcp-") as tmp:
        try:
            subprocess.run(
                [
                    "gh",
                    "release",
                    "download",
                    tag,
                    "--repo",
                    FFF_REPO,
                    "--pattern",
                    asset,
                    "--pattern",
                    f"{asset}.sha256",
                    "--dir",
                    tmp,
                    "--clobber",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"gh release download: {error.stderr.strip()}") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"gh release download: {error}") from error
        downloaded = Path(tmp) / asset
        # the .sha256 file is "<hex>  <asset name>"
        expected = (Path(tmp) / f"{asset}.sha256").read_text().split()[0].lower()
        actual = hashlib.sha256(downloaded.read_bytes()).hexdigest()
        if actual != expected:
            raise RuntimeError(f"sha256 mismatch for {asset}: expected {expected}, got {actual}")
        downloaded.chmod(0o755)
        # replaces an older binary or a symlink to a local build in one step
        os.replace(downloaded, dest)


def check_fff_mcp_handshake(state: State, binary: Path) -> None:
    """Speak enough MCP to make sure the binary actually starts and answers."""
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "apply_my_ai_settings", "version": "0"},
        },
    }
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
            timeout=10,
            # fff-mcp refuses to start in $HOME to avoid over-indexing, so run
            # the smoke test from the subvox checkout instead
            cwd=SUBVOX_ROOT,
            env={**os.environ, **FFF_MCP_ENV},
        )
        first_line = proc.stdout.splitlines()[0] if proc.stdout else ""
        response = json.loads(first_line) if first_line else {}
    except subprocess.TimeoutExpired:
        # a server that ignores stdin EOF and idles is still a working server
        response = None
    except (OSError, json.JSONDecodeError, IndexError) as error:
        state.fail(f"MCP initialize handshake failed: {error}")
        return

    if response is None:
        ok("MCP server started (handshake timed out waiting for exit, treated as alive)")
        return
    server = response.get("result", {}).get("serverInfo", {})
    if not server:
        state.fail(f"MCP initialize returned no serverInfo: {first_line[:200]}")
        return
    ok(f"MCP initialize handshake works ({server.get('name')} {server.get('version')})")


def setting_fff_mcp_binary(state: State) -> None:
    header("fff-mcp binary")
    binary = FFF_MCP_BIN
    installed = installed_fff_mcp_version(binary)
    if installed is None and (binary.is_symlink() or binary.exists()):
        state.warn(f"{binary} exists but does not report a version, it will be replaced")
    elif binary.is_symlink():
        info(f"{binary} is a symlink to {binary.resolve()}")

    # a missing binary is a failure; a binary that merely cannot be checked
    # against upstream right now is a warning
    report = state.warn if installed else state.fail
    target = fff_mcp_target()
    wanted: tuple[str, str] | None = None
    if target is None:
        report(f"upstream ships no fff-mcp build for {sys.platform}/{platform.machine()}")
    else:
        try:
            wanted = latest_fff_mcp_release(target)
        except RuntimeError as error:
            report(f"could not look up the latest fff-mcp release: {error}")

    if wanted is not None:
        tag, asset = wanted
        latest = parse_version(tag)
        current = parse_version(installed) if installed else None
        if installed and current is None:
            state.warn(f"{binary} reports version {installed!r}, which is not a version")
        if current is not None and latest is not None and current >= latest:
            if current == latest:
                ok(f"{binary} is {installed}, the latest stable release ({tag})")
            else:
                info(f"{binary} is {installed}, ahead of the latest stable release {tag}, keeping it")
        elif state.dry_run:
            replacing = f", replacing {installed}" if installed else ""
            would(f"download {asset} from {FFF_REPO} {tag} to {binary}{replacing}")
        else:
            try:
                download_fff_mcp(tag, asset, binary)
            except RuntimeError as error:
                state.fail(f"download of {FFF_REPO} {tag} failed: {error}")
            else:
                was = installed
                installed = installed_fff_mcp_version(binary)
                replaced = f" (replaced {was})" if was else ""
                fixed(f"downloaded {asset} from {FFF_REPO} {tag} to {binary}, sha256 verified{replaced}")

    if installed is None:
        if state.dry_run and wanted is not None:
            # let the MCP config steps preview the path the download will create
            info("skipping the MCP handshake until the binary is downloaded")
            state.fff_mcp_bin = binary
            return
        state.fail(f"no usable fff-mcp at {binary}")
        return
    ok(f"{binary} is executable, version {installed}")
    state.fff_mcp_bin = binary
    check_fff_mcp_handshake(state, binary)


def setting_codex_fff_mcp(state: State) -> None:
    header("codex: fff MCP server")
    if state.fff_mcp_bin is None:
        state.fail("codex: skipped, no usable fff-mcp binary")
        return
    ensure_entry(
        state,
        CODEX_CONFIG,
        ["mcp_servers", "fff"],
        {"command": str(state.fff_mcp_bin), "env": FFF_MCP_ENV},
        "codex",
    )


def setting_claude_fff_mcp(state: State) -> None:
    header("claude: fff MCP server")
    if state.fff_mcp_bin is None:
        state.fail("claude: skipped, no usable fff-mcp binary")
        return
    ensure_entry(
        state,
        CLAUDE_CONFIG,
        ["mcpServers", "fff"],
        {
            "type": "stdio",
            "command": str(state.fff_mcp_bin),
            "args": [],
            "env": FFF_MCP_ENV,
        },
        "claude",
    )


def setting_codex_fff_mcp_absent(state: State) -> None:
    header("codex: remove fff MCP server")
    if ensure_absent(state, CODEX_CONFIG, ["mcp_servers", "fff"], "codex") and not state.dry_run:
        info("codex: restart running codex sessions to unload fff")


def setting_claude_fff_mcp_absent(state: State) -> None:
    header("claude: remove fff MCP server")
    if ensure_absent(state, CLAUDE_CONFIG, ["mcpServers", "fff"], "claude") and not state.dry_run:
        info("claude: restart running claude sessions to unload fff")


def playwright_mcp_args(state: State) -> list[str]:
    """The npx arguments of the Playwright MCP server, the same for Codex and Claude.

    On NixOS, `--executable-path` points at the first browser of
    NIXOS_BROWSERS in the system profile. If none is there, it warns and
    leaves the flag out, so the server falls back to its default browser.
    """
    if state.playwright_mcp_args is None:
        args = list(PLAYWRIGHT_MCP_ARGS)
        if not WINDOWS and NIXOS_MARKER.exists():
            browsers = [NIXOS_SYSTEM_BIN / name for name in NIXOS_BROWSERS]
            found = next((path for path in browsers if path.exists()), None)
            if found is None:
                state.warn(
                    f"playwright: NixOS, but no browser at {' or '.join(map(str, browsers))}; "
                    "no --executable-path, so the server looks for its default browser"
                )
            else:
                if found != browsers[0]:
                    state.warn(f"playwright: {browsers[0]} not found, using {found}")
                args += ["--executable-path", str(found)]
        state.playwright_mcp_args = args
    return list(state.playwright_mcp_args)


def setting_codex_playwright_chrome_absent(state: State) -> None:
    """Remove `[mcp_servers.playwright_chrome]`, a hand-made duplicate of the playwright entry."""
    header("codex: remove playwright_chrome MCP server")
    if ensure_absent(state, CODEX_CONFIG, ["mcp_servers", "playwright_chrome"], "codex") and not state.dry_run:
        info("codex: restart running codex sessions to unload playwright_chrome")


def setting_codex_playwright_mcp(state: State) -> None:
    """Register the Playwright MCP server with Codex as `npx @playwright/mcp@latest ...`.

    Plain `npx` is resolved on PATH, so it survives Nix rebuilds; on Windows
    codex finds `npx.cmd` itself. No `startup_timeout_sec`: the codex default
    of 30 seconds covers the first run, which downloads the package.
    """
    header("codex: playwright MCP server")
    ensure_entry(
        state,
        CODEX_CONFIG,
        ["mcp_servers", "playwright"],
        {"command": "npx", "args": playwright_mcp_args(state)},
        "codex",
    )


def setting_claude_playwright_mcp(state: State) -> None:
    """Register the Playwright MCP server with Claude Code at user scope.

    The entry is what `claude mcp add -s user playwright -- npx @playwright/mcp@latest ...`
    writes. On native Windows, `npx` is a `.cmd` script, so Claude Code starts it
    through `cmd /c`.
    """
    header("claude: playwright MCP server")
    npx_args = playwright_mcp_args(state)
    command, args = ("cmd", ["/c", "npx", *npx_args]) if WINDOWS else ("npx", npx_args)
    ensure_entry(
        state,
        CLAUDE_CONFIG,
        ["mcpServers", "playwright"],
        {"type": "stdio", "command": command, "args": args, "env": {}},
        "claude",
    )


def setting_codex_model(state: State) -> None:
    header("codex: model")
    for key, value in {
        "model": "gpt-6.3-astra",
        "model_reasoning_effort": "high",
    }.items():
        ensure_entry(state, CODEX_CONFIG, [key], value, "codex")


def setting_codex_autocompact(state: State) -> None:
    """Pin the Codex auto-compact limit to CODEX_AUTO_COMPACT_TOKEN_LIMIT tokens.

    The top-level model_auto_compact_token_limit in ~/.codex/config.toml is the
    user value. A selected ~/.codex/<name>.config.toml profile, a trusted
    project's .codex/config.toml, and `-c` flags beat it. With the default
    scope, total, codex also caps the limit at 90% of the model context window.
    So the step also sets the top-level model_context_window to
    CODEX_MODEL_CONTEXT_WINDOW, the largest window of gpt-6.3-astra (codex
    clamps it to the model's max_context_window); a profile with a smaller
    model_context_window lowers the cap again. A legacy [profiles.<name>] table
    cannot set the limit: codex ignores the key there. Overrides found in these
    files are reported, not removed.
    """
    header("codex: auto-compact limit")
    for key, value in {
        "model_auto_compact_token_limit": CODEX_AUTO_COMPACT_TOKEN_LIMIT,
        "model_context_window": CODEX_MODEL_CONTEXT_WINDOW,
    }.items():
        if not ensure_entry(state, CODEX_CONFIG, [key], value, "codex"):
            return
    profiles = sorted(path for path in CODEX_CONFIG.parent.glob("*.config.toml") if path != CODEX_CONFIG)
    # report only where an override is, never its value: config.toml holds a bearer token
    for path in [CODEX_CONFIG, *profiles]:
        try:
            doc = tomlkit.parse(path.read_text()).unwrap()
        except (OSError, ValueError, tomlkit.exceptions.ParseError):
            state.warn(f"codex: cannot read or parse {path} to look for overrides")
            continue
        if path != CODEX_CONFIG and "model_auto_compact_token_limit" in doc:
            state.warn(f"codex: model_auto_compact_token_limit in {path} overrides it when that profile is selected")
        total_scope = doc.get("model_auto_compact_token_limit_scope", "total") == "total"
        if not total_scope:
            state.warn(f"codex: model_auto_compact_token_limit_scope in {path} changes what counts against it")
        # only the total scope caps the limit at 90% of the window; the step sets
        # the window in config.toml itself (a dry run leaves the old value there)
        window = doc.get("model_context_window") if path != CODEX_CONFIG else None
        if total_scope and window is not None and not (type(window) is int and window * 9 // 10 >= CODEX_AUTO_COMPACT_TOKEN_LIMIT):
            state.warn(f"codex: model_context_window in {path} caps it at 90% of that window")
        legacy = doc.get("profiles") if path == CODEX_CONFIG else None
        if isinstance(legacy, dict):
            for name, options in legacy.items():
                if isinstance(options, dict) and "model_auto_compact_token_limit" in options:
                    state.warn(f"codex: profiles.{name}.model_auto_compact_token_limit in {path} is ignored by codex")


def claude_bin() -> str:
    # on Windows `claude` is a .cmd shim, which subprocess only finds via which()
    found = shutil.which("claude")
    if not found:
        raise RuntimeError("claude is not on PATH")
    return found


def claude_json(*args: str) -> Any:
    """Run `claude <args> --json` and return the parsed output."""
    proc = subprocess.run(
        [claude_bin(), *args, "--json"], capture_output=True, text=True, timeout=60
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude {' '.join(args)} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def claude_run(*args: str) -> bool:
    """Run a mutating `claude` command, echoing its last output line.

    `claude plugin` exits 0 even when it reports a failure, so callers must
    verify the result with `claude_json` instead of trusting the exit code.
    """
    proc = subprocess.run([claude_bin(), *args], capture_output=True, text=True, timeout=180)
    output = (proc.stdout + proc.stderr).strip().splitlines()
    if output:
        info(output[-1])
    return proc.returncode == 0


def ensure_claude_plugin(state: State, plugin_id: str, marketplace: str, repo: str) -> None:
    """Install or update a plugin the way these would inside claude code:

        /plugin marketplace add <repo>
        /plugin install <plugin_id>

    `claude plugin marketplace add` and `claude plugin install` write the
    `extraKnownMarketplaces` and `enabledPlugins` entries to settings.json
    themselves, so nothing is edited by hand here. When the plugin is already
    installed, the marketplace and plugin are updated to the latest release.

    A marketplace name comes from its marketplace.json, so a fork keeps the
    upstream name. When the known marketplace points at a different repo (e.g.
    upstream instead of the fork), the plugin is uninstalled and the marketplace
    removed and re-added from `repo` before installing.
    """
    header(f"claude: plugin {plugin_id}")

    def known_marketplaces() -> dict[str, dict[str, Any]]:
        return {m["name"]: m for m in claude_json("plugin", "marketplace", "list")}

    def known_repos() -> dict[str, str]:
        return {name: m.get("repo", "") for name, m in known_marketplaces().items()}

    def marketplace_sha() -> str | None:
        """HEAD of the marketplace checkout, i.e. the commit an install would fetch."""
        location = known_marketplaces().get(marketplace, {}).get("installLocation")
        if not location:
            return None
        proc = subprocess.run(
            ["git", "-C", location, "rev-parse", "HEAD"], capture_output=True, text=True
        )
        return proc.stdout.strip() or None

    try:
        repos = known_repos()
    except (OSError, RuntimeError, json.JSONDecodeError, KeyError) as error:
        state.fail(f"cannot query claude marketplaces: {error}")
        return

    if marketplace in repos and repos[marketplace] != repo:
        stale = repos[marketplace]
        if state.dry_run:
            would(f"claude plugin uninstall {plugin_id} --scope user")
            would(f"claude plugin marketplace remove {marketplace}  # was {stale}")
            would(f"claude plugin marketplace add {repo}")
            would(f"claude plugin install {plugin_id} --scope user -y")
            return
        claude_run("plugin", "uninstall", plugin_id, "--scope", "user")
        claude_run("plugin", "marketplace", "remove", marketplace)
        repos = known_repos()
        if marketplace in repos:
            state.fail(f"marketplace {marketplace} ({stale}) still present after remove")
            return
        fixed(f"removed marketplace {marketplace} ({stale}) and its plugin")
    marketplaces = set(repos)

    if marketplace not in marketplaces:
        if state.dry_run:
            would(f"claude plugin marketplace add {repo}")
        else:
            claude_run("plugin", "marketplace", "add", repo)
            marketplaces = {m["name"] for m in claude_json("plugin", "marketplace", "list")}
            if marketplace not in marketplaces:
                state.fail(f"marketplace {marketplace} still missing after add")
                return
            fixed(f"added marketplace {marketplace}")
    elif state.dry_run:
        ok(f"marketplace {marketplace} is known to claude")
    else:
        claude_run("plugin", "marketplace", "update", marketplace)
        ok(f"marketplace {marketplace} refreshed")

    def installed() -> dict[str, Any] | None:
        for plugin in claude_json("plugin", "list"):
            if plugin.get("id") == plugin_id and plugin.get("scope") == "user":
                return plugin
        return None

    def installed_sha() -> str | None:
        """`claude plugin list --json` omits the commit, so read the registry file."""
        try:
            entries = json.loads(CLAUDE_INSTALLED_PLUGINS.read_text())["plugins"][plugin_id]
        except (OSError, ValueError, KeyError):
            return None
        for entry in entries:
            if entry.get("scope") == "user":
                return entry.get("gitCommitSha")
        return None

    plugin = installed()
    if plugin is None:
        if state.dry_run:
            would(f"claude plugin install {plugin_id} --scope user -y")
            return
        claude_run("plugin", "install", plugin_id, "--scope", "user", "-y")
        plugin = installed()
        if plugin is None:
            state.fail(f"{plugin_id} still not installed after install")
            return
        fixed(f"installed {plugin_id} {plugin.get('version')} (user scope)")
    elif state.dry_run:
        ok(f"{plugin_id} {plugin.get('version')} installed (user scope)")
        head, current = marketplace_sha(), installed_sha()
        if head and current and head != current:
            would(f"reinstall {plugin_id} (marketplace cache at {head[:12]}, installed {current[:12]})")
    else:
        before = plugin.get("version")
        claude_run("plugin", "update", plugin_id, "--scope", "user", "-y")
        plugin = installed() or plugin
        after = plugin.get("version")
        # `claude plugin update` only compares version strings, so a fork that
        # changes code without bumping plugin.json looks up to date. Compare the
        # installed commit against the refreshed marketplace checkout instead.
        head, current = marketplace_sha(), installed_sha()
        if after != before:
            fixed(f"updated {plugin_id} {before} -> {after} (restart claude to apply)")
        elif head and current and head != current:
            claude_run("plugin", "uninstall", plugin_id, "--scope", "user")
            claude_run("plugin", "install", plugin_id, "--scope", "user", "-y")
            plugin = installed()
            if plugin is None:
                state.fail(f"{plugin_id} missing after reinstall")
                return
            current = installed_sha()
            if current != head:
                state.fail(f"{plugin_id} still at {current} after reinstall, expected {head}")
                return
            fixed(f"reinstalled {plugin_id} at {head[:12]} (restart claude to apply)")
        else:
            ok(f"{plugin_id} {after} is the latest version")

    if plugin.get("enabled"):
        ok(f"{plugin_id} is enabled")
    elif state.dry_run:
        would(f"claude plugin enable {plugin_id}")
    else:
        claude_run("plugin", "enable", plugin_id)
        plugin = installed() or plugin
        if plugin.get("enabled"):
            fixed(f"enabled {plugin_id}")
        else:
            state.fail(f"{plugin_id} still disabled after enable")


def ensure_claude_plugin_absent(state: State, plugin_id: str) -> None:
    """Remove a previously managed user plugin, leaving its marketplace intact."""
    header(f"claude: remove plugin {plugin_id}")

    def installed() -> bool:
        plugins = claude_json("plugin", "list")
        if not isinstance(plugins, list) or any(not isinstance(plugin, dict) for plugin in plugins):
            raise ValueError("expected a plugin list")
        return any(
            plugin.get("id") == plugin_id and plugin.get("scope") == "user"
            for plugin in plugins
        )

    try:
        if not installed():
            ok(f"{plugin_id} already absent (user scope)")
            return
        if state.dry_run:
            would(f"claude plugin uninstall {plugin_id} --scope user")
            return
        if not claude_run("plugin", "uninstall", plugin_id, "--scope", "user"):
            state.fail(f"cannot uninstall {plugin_id} (user scope)")
            return
        if installed():
            state.fail(f"{plugin_id} still installed after uninstall (user scope)")
            return
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        state.fail(f"cannot check or uninstall {plugin_id} (user scope)")
        return
    fixed(f"uninstalled {plugin_id} (user scope; restart claude to apply)")


def setting_claude_plugins(state: State) -> None:
    for plugin_id in CLAUDE_UNINSTALL_PLUGINS:
        ensure_claude_plugin_absent(state, plugin_id)
    for plugin_id, marketplace, repo in CLAUDE_PLUGINS:
        ensure_claude_plugin(state, plugin_id, marketplace, repo)


def setting_claude_agents_md(state: State) -> None:
    """Enable agents-md@builtin, a mod that ships inside Claude Code.
    Its option is read only from user, --settings, or managed settings, never a project's .claude/settings.json.
    claude-md-and-agents-md loads AGENTS.md beside CLAUDE.md and deduplicates @-imported files.
    The change applies at the next context build: new conversation, /clear, or compaction.
    The mod is behind the GrowthBook flag tengu_agents_md_mod (default off); GrowthBook is not fetched for gateway users, so the script seeds the flag in the disk cache ~/.claude.json.
    A future Claude Code release may drop the gate, at which point the seed is harmless.
    """
    header("claude: built-in agents-md mod")
    # built-in mods are gated on a GrowthBook flag; gateway users never fetch it, so seed the disk cache
    if not ensure_entry(
        state,
        CLAUDE_CONFIG,
        ["cachedGrowthBookFeatures", "tengu_agents_md_mod"],
        True,
        "claude",
        sensitive=True,
    ):
        return
    if not ensure_entry(
        state,
        CLAUDE_SETTINGS,
        ["enabledPlugins", "agents-md@builtin"],
        True,
        "claude",
        create=True,
    ):
        return
    ensure_entry(
        state,
        CLAUDE_SETTINGS,
        ["pluginConfigs", "agents-md@builtin", "options", "instructionFiles"],
        "claude-md-and-agents-md",
        "claude",
        create=True,
    )


def setting_claude_autocompact(state: State) -> None:
    """Pin the Claude Code auto-compact window to CLAUDE_AUTO_COMPACT_WINDOW tokens.

    The top-level autoCompactWindow in ~/.claude/settings.json is the global value.
    A per-model modelSettings.<model>.autoCompactWindow (written by /autocompact)
    beats it, and the env var CLAUDE_CODE_AUTO_COMPACT_WINDOW beats both. Those
    overrides are reported, not removed.
    """
    header("claude: auto-compact window")
    if not ensure_entry(
        state,
        CLAUDE_SETTINGS,
        ["autoCompactWindow"],
        CLAUDE_AUTO_COMPACT_WINDOW,
        "claude",
        create=True,
    ):
        return
    try:
        doc = json.loads(CLAUDE_SETTINGS.read_text())
    except (OSError, ValueError):
        # a missing file was only reported by a dry run; nothing overrides it yet
        doc = {}
    # report only where an override is, never its value: the file holds credentials
    models = get_path(doc, ["modelSettings"])
    if isinstance(models, dict):
        for model, options in models.items():
            if isinstance(options, dict) and "autoCompactWindow" in options:
                where = f"modelSettings.{model}" if isinstance(model, str) else "a modelSettings entry"
                state.warn(f"claude: {where}.autoCompactWindow overrides it for that model")
    if "CLAUDE_CODE_AUTO_COMPACT_WINDOW" in os.environ:
        state.warn("claude: CLAUDE_CODE_AUTO_COMPACT_WINDOW in the environment overrides it")
    if get_path(doc, ["env", "CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) is not None:
        state.warn("claude: env.CLAUDE_CODE_AUTO_COMPACT_WINDOW in the settings overrides it")


def read_policy_document(where: str, read: Callable[[], Any]) -> tuple[str, Any]:
    """Run `read` and return (where, document); the document is None when it fails.

    A failed read or parse never stops the script: the caller warns instead.
    """
    try:
        return where, read()
    except Exception:  # plistlib, json, winreg, and file errors differ; all mean "cannot read"
        return where, None


def managed_settings_files(folder: Path) -> list[Path]:
    """managed-settings.json, then managed-settings.d/*.json in name order, as Claude Code reads them.

    Hidden files are skipped, as Claude Code ignores them.
    """
    try:
        drop_ins = sorted(
            path for path in (folder / "managed-settings.d").glob("*.json") if not path.name.startswith(".")
        )
    except OSError:
        drop_ins = []
    return [path for path in [folder / "managed-settings.json", *drop_ins] if path.is_file()]


def is_wsl() -> bool:
    """True inside Windows Subsystem for Linux."""
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        with open("/proc/version", encoding="utf-8") as stream:
            return "microsoft" in stream.read().lower()
    except OSError:
        return False


def read_windows_registry_policy(hive: str) -> Any:
    """The Settings value under <hive>\\SOFTWARE\\Policies\\ClaudeCode as a document, or ABSENT."""
    import winreg  # only on Windows

    root = winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER
    try:
        with winreg.OpenKey(root, CLAUDE_POLICY_KEY) as key:
            value, kind = winreg.QueryValueEx(key, "Settings")
    except FileNotFoundError:
        return ABSENT
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        raise ValueError("Settings is not a string")
    return json.loads(value)


def read_wsl_registry_policy(hive: str) -> Any:
    """The same Settings value, read from WSL with the read-only `reg.exe query`, or ABSENT."""
    if not WSL_REG_EXE.is_file():
        return ABSENT
    result = subprocess.run(
        [str(WSL_REG_EXE), "query", f"{hive}\\{CLAUDE_POLICY_KEY}", "/v", "Settings"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        cwd=WSL_REG_EXE.parent,
        timeout=5,
    )
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    if result.returncode != 0:
        if "unable to find" in output.lower():
            return ABSENT
        raise OSError("reg.exe query failed")
    for line in output.splitlines():
        match = re.match(r"\s*Settings\s+REG_(?:EXPAND_)?SZ\s+(.*)$", line)
        if match:
            return json.loads(match.group(1))
    raise ValueError("Settings is not a string")


def claude_managed_policies() -> list[tuple[str, Any]]:
    """Each Claude Code managed policy source present on this machine, as (where, document).

    The document is None when the source is there but cannot be read or parsed.
    Linux, macOS, and Windows: the managed settings files in CLAUDE_MANAGED_SETTINGS_DIR.
    macOS: also the com.anthropic.claudecode managed preferences plists, for the
    device and for this user. Windows: also the Settings value in the HKLM and HKCU
    registry keys. WSL: also the Windows policy (the files in C:\\Program Files\\ClaudeCode
    and the HKLM and HKCU values, read with reg.exe), which Claude Code reads when
    the Windows policy turns on wslInheritsWindowsSettings.
    """
    files = managed_settings_files(CLAUDE_MANAGED_SETTINGS_DIR)
    if is_wsl():
        files += managed_settings_files(WSL_WINDOWS_MANAGED_SETTINGS_DIR)
    found = [read_policy_document(str(path), lambda path=path: json.loads(path.read_text())) for path in files]
    if sys.platform == "darwin":
        plists = [CLAUDE_MANAGED_PREFERENCES / f"{CLAUDE_POLICY_DOMAIN}.plist"]
        try:
            user = getpass.getuser()
        except Exception:  # no user name; the per-user plist cannot be found
            user = ""
        if user and "/" not in user and user not in (".", ".."):
            plists.append(CLAUDE_MANAGED_PREFERENCES / user / f"{CLAUDE_POLICY_DOMAIN}.plist")
        for path in plists:
            if path.is_file():
                found.append(read_policy_document(str(path), lambda path=path: plistlib.loads(path.read_bytes())))
    registry = read_windows_registry_policy if WINDOWS else read_wsl_registry_policy if is_wsl() else None
    if registry is not None:
        for hive in ("HKLM", "HKCU"):
            where, doc = read_policy_document(f"{hive}\\{CLAUDE_POLICY_KEY}", lambda hive=hive: registry(hive))
            if doc is not ABSENT:
                found.append((where, doc))
    return found


def setting_claude_cleanup_period(state: State) -> None:
    """Keep Claude Code transcripts for CLAUDE_CLEANUP_PERIOD_DAYS days (100 years).

    The top-level cleanupPeriodDays in ~/.claude/settings.json is the user value.
    Claude Code deletes transcripts older than it at startup (default 30 days).
    0 is not used: older versions turned off transcripts with it, and current
    versions reject it (the value must be a positive integer). Project, local,
    and --settings values merge with it by the longest period, so they cannot
    shorten it. A value in a managed policy source (see claude_managed_policies)
    may beat it; those are reported, never with their value, and not removed.
    Managed settings from an organization's server, and HIPAA or ZDR
    organizations, can also limit it; the script cannot see those.
    """
    header("claude: transcript retention")
    if not ensure_entry(
        state,
        CLAUDE_SETTINGS,
        ["cleanupPeriodDays"],
        CLAUDE_CLEANUP_PERIOD_DAYS,
        "claude",
        create=True,
    ):
        return
    # report only where an override is, never its value
    for where, doc in claude_managed_policies():
        if doc is None:
            state.warn(f"claude: cannot read or parse {where} to look for overrides")
        elif isinstance(doc, dict) and "cleanupPeriodDays" in doc:
            state.warn(f"claude: managed policy {where} sets cleanupPeriodDays, which may override it")


def is_working_bash(path: str) -> bool:
    """True when `path` runs as bash; zsh, sh, and fish do not set BASH_VERSION."""
    try:
        proc = subprocess.run(
            [path, "-c", 'printf %s "$BASH_VERSION"'],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def setting_claude_shell(state: State) -> None:
    """Make the Claude Code Bash tool run bash, not zsh.

    Without CLAUDE_CODE_SHELL, Claude Code uses $SHELL when it is bash or zsh,
    and otherwise the first zsh, then bash, it finds. So a fish or zsh user
    gets zsh. The bash path comes from PATH and is not resolved: a package
    manager can move the real binary on upgrade, but the PATH entry stays.
    """
    header("claude: Bash tool shell")
    if WINDOWS:
        info("claude: skipped on Windows, Claude Code uses Git Bash there")
        return

    try:
        doc = json.loads(CLAUDE_SETTINGS.read_text())
        current = get_path(doc, ["env", "CLAUDE_CODE_SHELL"])
    except (OSError, ValueError):
        # ensure_entry reports a file it cannot parse
        current = None
    if isinstance(current, str) and current and is_working_bash(current):
        ok(f"claude: env.CLAUDE_CODE_SHELL is {current}, a working bash")
        return
    if current is not None:
        info(f"claude: env.CLAUDE_CODE_SHELL {current!r} is not a working bash, replacing it")

    bash = shutil.which("bash")
    if bash is None:
        state.fail("claude: bash is not on PATH")
        return
    if not is_working_bash(bash):
        state.fail(f"claude: {bash} does not run as bash")
        return
    info(f"claude: using {bash}")
    ensure_entry(
        state,
        CLAUDE_SETTINGS,
        ["env", "CLAUDE_CODE_SHELL"],
        bash,
        "claude",
        create=True,
    )


def setting_skill_symlinks(state: State) -> None:
    """Link shared skills and remove dangling links in each target's top level."""
    header("skills: symlink shared skills into codex, agents, and claude")
    try:
        sources = sorted(SKILLS_DIR.iterdir())
    except OSError as error:
        state.fail(f"skills: cannot read {SKILLS_DIR}: {error}")
        return

    skills = []
    for source in sources:
        if not source.is_dir():
            continue
        if not (source / "SKILL.md").is_file():
            state.warn(f"skills: {source} has no SKILL.md")
            continue
        skills.append(source)

    claude_target = HOME / ".claude" / "skills"
    targets = [
        Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser() / "skills",
        HOME / ".agents" / "skills",
        claude_target,
    ]
    for target in dict.fromkeys(targets):
        try:
            if not state.dry_run:
                target.mkdir(parents=True, exist_ok=True)
            entries = sorted(target.iterdir()) if target.exists() else []
        except OSError as error:
            state.fail(f"skills: cannot access {target}: {error}")
            continue

        removed = set()
        for entry in entries:
            if not entry.is_symlink():
                continue
            try:
                try:
                    entry.stat()
                except FileNotFoundError:
                    # Unlink only the dangling link, never its target or real entries.
                    if state.dry_run:
                        would(f"skills: remove broken symlink {entry}")
                    else:
                        entry.unlink()
                        fixed(f"skills: removed broken symlink {entry}")
                    removed.add(entry)
            except OSError as error:
                state.fail(f"skills: cannot check or remove {entry}: {error}")

        existing = 0
        for source in skills:
            if target == claude_target and source.name in ("claude-subagent", "fable-subagent"):
                info(f"skills: skipped Claude subagent skill {source.name} for {target}")
                continue
            dest = target / source.name
            try:
                # Dry runs must model cleanup without changing the filesystem.
                if dest not in removed and (dest.exists() or dest.is_symlink()):
                    if dest.is_symlink() and dest.resolve() == source.resolve():
                        existing += 1
                    else:
                        state.warn(f"skills: keeping existing {dest}; expected a symlink to {source}")
                    continue
                if state.dry_run:
                    would(f"skills: link {dest} -> {source}")
                else:
                    dest.symlink_to(source, target_is_directory=True)
                    fixed(f"skills: linked {dest} -> {source}")
            except OSError as error:
                state.fail(f"skills: cannot link {dest}: {error}")
        ok(f"skills: {target}: {existing} already linked")


SETTINGS: list[Callable[[State], None]] = [
    # fff-mcp is uninstalled; the install steps are kept for a later return
    # setting_fff_mcp_binary,
    setting_codex_model,
    setting_codex_autocompact,
    # setting_codex_fff_mcp,
    # setting_claude_fff_mcp,
    setting_codex_fff_mcp_absent,
    setting_claude_fff_mcp_absent,
    setting_codex_playwright_chrome_absent,
    setting_codex_playwright_mcp,
    setting_claude_playwright_mcp,
    setting_gateway,
    setting_claude_plugins,
    setting_claude_agents_md,
    setting_claude_autocompact,
    setting_claude_cleanup_period,
    setting_claude_shell,
    setting_skill_symlinks,
]


# --- main -------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="report what would change without writing any file",
    )
    args = parser.parse_args(argv)

    # the Playwright MCP server runs through npx, so without it nothing is applied
    if shutil.which("npx") is None:
        fail("npx not found on PATH; install Node.js, which provides npx, then run again")
        fail("no settings applied, no file changed")
        return 1

    state = State(dry_run=args.dry_run)
    for setting in SETTINGS:
        setting(state)

    print()
    if state.failures:
        fail(f"{state.failures} setting(s) could not be applied")
        return 1
    done = "dry run complete" if state.dry_run else "all settings applied"
    if state.warnings:
        warn(f"{done} with {state.warnings} warning(s)")
    else:
        ok(done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
