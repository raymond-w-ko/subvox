# Local AI settings

`bin/apply_my_ai_settings.py` configures Codex, Claude Code, Pi, and Grok Build to use CLIProxyAPI,
in addition to its existing model, MCP server, and plugin settings.

Store the gateway URL and key in `~/.config/ai/proxy.json`, outside this repository:

```json
{
  "base_url": "https://gateway.example.test",
  "api_key": "YOUR_GATEWAY_KEY",
  "grok_model": "grok-4.6"
}
```

Replace the placeholder in a local editor. On Unix, use directory permissions
`700` and file permissions `600`. Do not commit this file.
`grok_model` is optional and defaults to `grok-4.6`. Set it to the Grok model ID
exposed by your gateway. The selected model must support hosted search and image
input to handle all configured Grok Build tasks.

Preview and apply from the repository root:

```sh
./bin/apply_my_ai_settings.py --dry-run
./bin/apply_my_ai_settings.py
```

The Codex model step writes `model = "gpt-6.3-astra"` and
`model_reasoning_effort = "high"` to `~/.codex/config.toml`, preserving unrelated
settings. The config file must already exist.

The Codex auto-compact step pins the point where Codex compacts a conversation.
It sets the top-level `model_auto_compact_token_limit` in `~/.codex/config.toml`
to `400000` tokens (an integer; the constant is `CODEX_AUTO_COMPACT_TOKEN_LIMIT`).
It also sets the top-level `model_context_window` to `872000` tokens (an
integer; the constant is `CODEX_MODEL_CONTEXT_WINDOW`), so that the limit
applies (see the cap below). The file must already exist. Other keys, comments, and formatting are kept. Its
diff is hidden and writes use permissions `600` on Unix, because the file holds
the gateway key. A stored `400000.0` or `"400000"` is rewritten as the integer; the same goes
for the window.
The step does not set `model_auto_compact_token_limit_scope`. Its default,
`total`, counts the full active context against the limit. The other value,
`body_after_prefix`, counts only the tokens added after the context that a
compaction carries forward.

With the `total` scope, Codex caps the limit at 90% of the model context window.
The `body_after_prefix` scope has no such cap. It applies the limit to the
tokens after the prefix, and the usable context window stays a separate hard
limit. The model catalog of
codex 0.177.3 gives `gpt-6.3-astra` a window of 272000 tokens (maximum 872000).
Without a `model_context_window`, the cap is 244800, and `400000` does not
apply. So the step sets `model_context_window` to `872000`, the maximum for
`gpt-6.3-astra`. Codex clamps a larger value to the model's maximum window. The
cap is then 784800, and Codex compacts at `400000`, like Claude Code. A
`model_context_window` of at least 444445 keeps the cap above `400000`; a
smaller value, such as one in a profile file, lowers it.
These settings beat the value in `config.toml`: a selected profile file
`~/.codex/<name>.config.toml` (`codex --profile <name>`), a trusted project's
`.codex/config.toml`, and `-c model_auto_compact_token_limit=...` flags. No
environment variable sets it. A legacy `[profiles.<name>]` table cannot set it,
because codex ignores the key there. The step warns about each of these that it
finds in `config.toml` and the profile files next to it: the key in a profile
file, a scope other than `total`, a `model_context_window` in a profile file
that lowers the cap (only in a file whose scope is `total` or unset; the step
owns the window in `config.toml`, so it does not warn about it there), and the key in a legacy profile table. It does not remove them. A warning names
only where the setting is, never its value. Restart Codex to apply it.

The fff steps remove the `fff` MCP server: `mcp_servers.fff` from
`~/.codex/config.toml` (an emptied `mcp_servers` table goes too) and
`mcpServers.fff` from `~/.claude.json`. Other servers and settings are kept. A
missing file or entry is already fine. Comments before the next table and CRLF
line endings are kept. Both files can hold credentials, so their diffs are hidden
and writes use permissions `600` on Unix. Restart running sessions after a removal.
The `fff-mcp` binary is left in place.

The fff-mcp install step is disabled in `SETTINGS`. When enabled, it keeps `~/bin/fff-mcp` (`~/.local/bin/fff-mcp.exe` on Windows)
at the newest stable release of [dmtrKovalenko/fff](https://github.com/dmtrKovalenko/fff).
It lists releases with `gh release list --json`, so the lookup uses the `gh` login
instead of the anonymous API rate limit, skips drafts, prereleases, and nightly
tags, and orders the remaining tags by semver rather than publish date. When the
installed binary is missing, or `fff-mcp --version` reports something older than
that release, it downloads the `fff-mcp-<target>` asset with `gh release download`,
verifies the published `.sha256`, and swaps it into place, replacing an older
binary or a symlink to a local build. Linux uses the static musl build so the same
binary also runs on NixOS. An installed version equal to or newer than the latest
stable release is kept. Dry runs only report the download. The step then runs an
MCP `initialize` handshake and registers the path with Codex and Claude Code.

The Playwright steps make this script the one source of the Playwright MCP setup. They register
Microsoft's [Playwright MCP server](https://github.com/microsoft/playwright-mcp) with the one-line
command from its README, `npx @playwright/mcp@latest`, plus two flags: `--isolated` keeps the
browser profile in memory, so sessions do not share or lock a profile on disk, and `--headless`
opens no window. npx downloads and caches the package, so nothing else is installed. Codex gets
`[mcp_servers.playwright]` in `~/.codex/config.toml` with `command = "npx"` and
`args = ["@playwright/mcp@latest", "--isolated", "--headless"]`. Claude Code gets the user-scope
entry `mcpServers.playwright` in `~/.claude.json` with the same command and arguments, the entry
that `claude mcp add -s user playwright -- npx @playwright/mcp@latest --isolated --headless` writes.
On native Windows, the Claude entry runs `cmd /c npx ...` with the same arguments, because `npx`
is a `.cmd` script there; Codex finds `npx.cmd` itself. `command` is plain `npx`, found on PATH,
so it survives Nix rebuilds. Both files must already exist. Each entry is replaced as a whole,
so extra arguments added by hand are removed. No startup timeout is set: the Codex default of
30 seconds covers the first run, which downloads the package. npx is a hard requirement: the
script checks for `npx` on PATH before any step, and without it prints a failure and exits with
status 1. It then changes no file, also in a dry run.

On NixOS (detected by `/etc/NIXOS`), the default browser of the server, the `chrome` channel at
`/opt/google/chrome/chrome`, is not there, and browsers that Playwright downloads usually do not
run. So both entries also get `--executable-path /run/current-system/sw/bin/chromium`. That path
is a symlink that follows the current system, so it survives Nix rebuilds. If it is missing, the
script warns and uses `/run/current-system/sw/bin/google-chrome-stable` instead. If that is
missing too, it warns and leaves the flag out.

Before that, a step removes `[mcp_servers.playwright_chrome]` from `~/.codex/config.toml`, a
hand-made duplicate of the playwright entry, in the same way as the fff steps. A missing file or
entry is already fine.

The gateway step reads `base_url` and `api_key` and applies:

- `~/.codex/config.toml`: selects `cliproxyapi` and replaces its provider table
  with the Responses API endpoint, `experimental_bearer_token` containing the
  local key, `requires_openai_auth = false`, and `supports_websockets = true`.
  It removes the old `env_key`
  reference, so no shell export is needed. Codex's config must already exist.
- `~/.claude/settings.json`: merges `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`,
  and an empty `ANTHROPIC_API_KEY` into `env`, preserving other settings and
  environment variables. The file is created if missing. Writes use permissions
  `600` on Unix because this file contains the plaintext key. Codex config writes
  also use `600` on Unix.
- `~/.pi/agent/models.json`: replaces the `openai`, `xai`, and `anthropic` provider
  overrides with the gateway URL and key, preserving other providers. Builtin
  model lists and capabilities remain available. OpenAI and xAI use `/v1`; Anthropic
  uses the root URL with bearer authentication and an empty `x-api-key` header.
  Pi key syntax is escaped so keys are treated literally, not as commands or
  environment references. The file is created if missing and uses permissions
  `600` on Unix. It is ignored by Git because Home Manager links `~/.pi` into
  this repository.
- `~/.pi/agent/auth.json`: removes the entire file after the Pi provider
  overrides succeed and the conflicting plugin is confirmed absent (the plugin
  check is skipped on Windows), because
  saved credentials take precedence over proxy keys.
  This removes saved credentials for **all Pi providers**, not just OpenAI, xAI,
  and Anthropic. Dry runs only report the removal; failed Pi overrides leave the
  auth file intact. Plugin command failures also preserve the auth file. The
  script never reads or displays its contents.
- `~/.grok/config.toml` (or `$GROK_HOME/config.toml`): creates or replaces
  `[model.proxy]` with the selected Grok model, gateway `/v1` URL, and plaintext
  key. It uses `api_backend = "responses"` and enables `supports_backend_search`.
  The `[models]` selections for default inference, web search, session summaries,
  and image descriptions all use `proxy`. Other model entries and unrelated
  settings are preserved. Writes use permissions `600` on Unix and hide values
  and diffs. Changing the local key or `grok_model` and rerunning updates this
  model entry. No Grok plugin, shell export, or credential-file deletion is needed.

The script runs `pi.sh list` and, when `npm:pi-anthropic-oauth` is installed,
runs `pi.sh uninstall npm:pi-anthropic-oauth` and verifies removal with another
`pi.sh list`. Its provider override conflicts with the proxy configuration.
Dry runs only list packages and report the planned uninstall. `pi.sh` must be
on PATH; package command output is not echoed because it can contain local data.
On Windows, the script skips `pi.sh` discovery, listing, and uninstalling.
Pi model overrides and auth-file removal still run.

The Claude plugin step keeps the Codex plugin installed and updated. Fable
Advisor is commented out in the install list and is explicitly uninstalled when
`fable-advisor@fable-advisor` is installed at user scope, including when disabled.
The script uses `claude plugin uninstall ... --scope user` and queries the plugin
list again to verify removal. Dry runs only report the planned uninstall. The
Fable Advisor marketplace, project-scoped installations, and unrelated plugins
are left intact. Restart Claude Code after removal to unload the plugin.

The agents-md step enables Claude Code's built-in `agents-md` mod, which loads
`AGENTS.md` files as project instructions. It runs independently of the gateway
step. Claude Code 2.1.x ships the mod off behind the GrowthBook flag
`tengu_agents_md_mod`, and gateway users never fetch GrowthBook, so the script
writes `cachedGrowthBookFeatures.tengu_agents_md_mod = true` into
`~/.claude.json`, sets `enabledPlugins["agents-md@builtin"]` to `true`, and sets
`pluginConfigs["agents-md@builtin"].options.instructionFiles` to
`claude-md-and-agents-md` in `~/.claude/settings.json`. A later Claude Code run
that fetches GrowthBook may overwrite the cached flag; rerun the script to
re-seed it. That mode loads every `AGENTS.md` beside `CLAUDE.md`; a file
`CLAUDE.md` already `@`-imports is not loaded twice. Project
`.claude/settings.json` is not read for this option. The mode applies at the
next context build (new conversation, `/clear`, or compaction). Verify with
`claude -p --tools "" --strict-mcp-config` in a repository holding only an
`AGENTS.md`.

The auto-compact step pins the point where Claude Code compacts a conversation.
It sets the top-level `autoCompactWindow` in `~/.claude/settings.json` to
`400000` tokens (an integer; the constant is `CLAUDE_AUTO_COMPACT_WINDOW`). The
file is created if missing, and other keys are kept. Its diff is hidden and
writes use permissions `600` on Unix, because the file holds the gateway key.
Two settings beat this value. A per-model
`modelSettings.<model>.autoCompactWindow`, which `/autocompact` writes in the same
file, applies to that model. The environment variable
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` beats both. The step warns about each override
that it finds in the settings file or the script's environment, but it does not
remove it. A warning names only where the override is, never its value. A stored
`400000.0` is rewritten as the integer `400000`. Restart Claude Code to apply it.

The transcript retention step keeps Claude Code session transcripts for 100
years. Claude Code deletes transcripts older than `cleanupPeriodDays` (default
30 days) when it starts. The step sets the top-level `cleanupPeriodDays` in
`~/.claude/settings.json` to `36500` (the constant is
`CLAUDE_CLEANUP_PERIOD_DAYS`), with the same file handling as the auto-compact
step. It does not use `0`: older Claude Code versions turned off transcripts
with it, and current versions reject it, because the value must be a positive
integer. Project, local, and `--settings` values merge with the user value by
the longest period, so they cannot shorten it.

A value in a managed policy source may beat it. The step reads each source
read-only and warns when it sets `cleanupPeriodDays`. A warning names only the
source, never its value, and the step removes nothing. A source that is there
but cannot be read or parsed gives a warning too; a missing source gives none.
The sources are:

- All platforms: `managed-settings.json` and `managed-settings.d/*.json` in
  `/etc/claude-code` (Linux and WSL), `/Library/Application Support/ClaudeCode`
  (macOS), or `C:\Program Files\ClaudeCode` (Windows). Hidden drop-in files are
  skipped, as Claude Code ignores them.
- macOS: the `com.anthropic.claudecode` managed preferences, in
  `/Library/Managed Preferences/com.anthropic.claudecode.plist` and
  `/Library/Managed Preferences/<user>/com.anthropic.claudecode.plist`, read
  with `plistlib`.
- Windows: the JSON `Settings` value under
  `HKLM\SOFTWARE\Policies\ClaudeCode` and `HKCU\SOFTWARE\Policies\ClaudeCode`,
  read with `winreg`.
- WSL: the Windows policy, which Claude Code reads when the Windows policy turns
  on `wslInheritsWindowsSettings`. The step reads the files in
  `/mnt/c/Program Files/ClaudeCode`, and the two registry values with
  `/mnt/c/Windows/System32/reg.exe query` (5-second limit). When `reg.exe` is
  missing, the registry is skipped. A `reg.exe` error message in a language
  other than English shows as "cannot read".

The warnings say "may override it", because the sources have a priority order
and a later drop-in file can replace an earlier value. Server-managed settings
of an organization, and HIPAA or ZDR organizations, can also limit retention;
the script cannot see those.

Codex has no session-retention setting. Codex 0.173.0 does not delete old
rollouts in `~/.codex/sessions` or `~/.codex/archived_sessions` by age; a
thread is deleted only on an explicit delete request. `[history] max_bytes`
trims only the prompt history `~/.codex/history.jsonl`, so the script does not
set it.

The shell step makes the Claude Code Bash tool run bash. Without
`CLAUDE_CODE_SHELL`, Claude Code uses `$SHELL` when it is bash or zsh, and
otherwise the first zsh, then bash, that it finds. Fish is not supported, so a
fish or zsh user gets zsh. The step sets `env.CLAUDE_CODE_SHELL` in
`~/.claude/settings.json` to the `bash` found on PATH. The path is not resolved
to its real target, so a package manager upgrade that moves the binary does not
break it. A value that already runs as bash is kept, even when it differs from
the PATH one, so a hand-picked bash survives reruns. A value that is not bash
(zsh, sh, a missing file) is replaced. "Runs as bash" means `<path> -c` prints
a non-empty `$BASH_VERSION`. The step fails when PATH has no working bash. It is
skipped on Windows, where Claude Code uses Git Bash. Restart Claude Code to
apply it.

The skills step directly links every skill directory containing `SKILL.md`
under `ai/skills/` into `~/.codex/skills` (or `$CODEX_HOME/skills`),
`~/.agents/skills`, and `~/.claude/skills`. No shell or PowerShell helper is
needed. On Windows, creating symbolic links requires Developer Mode or an
account with symlink privileges; failures are reported without replacing entries.

Before linking, the script removes dangling symlinks directly inside each target
skill directory, including links left behind by removed skills. It does not
recurse into skill directories or delete real files, real directories, or valid
links. A dangling link for a current skill is removed and recreated with the
correct target. Correct links are counted; existing files, directories, and links
pointing elsewhere are preserved and reported as warnings. Directories without
`SKILL.md` are skipped with a warning. `claude-subagent` and `fable-subagent` are
skipped for the Claude target because they spawn Claude. Dry runs report cleanup
and linking without creating directories, removing links, or writing files.

Use builtin `openai` for GPT models, builtin `xai` for Grok models, and builtin
`anthropic` for Claude models.
Pi default model selections are not changed. Restart Pi after applying.

Missing, malformed, empty, or placeholder keys fail the gateway step without
changing gateway configurations or removing Pi credentials. Invalid URLs also
fail before gateway edits. Other settings still run. All edits to Codex config,
Claude settings, Pi models, and Grok config
hide old values and file diffs, including during dry runs, so unrelated changes
cannot expose credentials in diff context. After key rotation or a URL change,
run the script again and restart the clients. The old `secrets.json` file is no
longer read; existing copies are left untouched.

Use the gateway root URL. A trailing slash or `/v1` is accepted: the script adds
`/v1` for Codex and uses the root for Claude. HTTP and HTTPS are supported;
URLs with embedded credentials, query strings, or fragments are rejected.

Codex documents `experimental_bearer_token` as a
[direct bearer token](https://developers.openai.com/codex/config-reference/).
This setup uses it intentionally to keep key loading independent of the shell.
All four client configuration files contain a plaintext copy of the key.

Grok Build's [custom model settings](https://docs.x.ai/build/settings/reference#toml-values)
select the protocol and endpoint independently of the model provider. Using
`responses` does not select OpenAI: the gateway routes the configured Grok model
ID. Hosted search requires a CLIProxyAPI version and upstream Grok account that
support it; the script configures this capability but does not make live requests
to verify it. Restart Grok Build after applying. Explicit command-line or
environment model overrides can still supersede these config defaults.
