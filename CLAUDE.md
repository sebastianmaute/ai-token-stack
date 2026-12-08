# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Two independent deliverables (licensed EUPL-1.2):

1. **Windows installer/verifier for a Claude Code token-optimization stack** (`install-token-stack-claude.ps1`, `verify-token-stack-claude.ps1`). It installs one third-party tool per job (Context-Mode: shell/tool output; SigMap: code navigation; Caveman: response style; ast-grep: structural search CLI) and wires them into Claude Code's `~/.claude/settings.json` hooks and MCP config. RTK, tokf, LeanCTX, codebase-memory-mcp, Repomix MCP and caveman-shrink were dropped as duplicates; the installer unwires them if an older version installed them. No tool source code lives here — only `caveman/` is cloned next to the script at install time. Licence: EUPL-1.2.
2. **`pipeline-ai-optimizer/`** — a standalone Python wrapper that calls the Claude API from CI (GitHub Actions / Jenkins) for `code_review`, `user_story`, or `generic` tasks, applying the subset of token-saving techniques that work without Claude Code.

There is no build system or linter. Tests are pytest suites under `pipeline-ai-optimizer/tests` and `benchmark/`, plus PowerShell behaviour tests under `tests-installer/`. `.github/workflows/ci.yml` runs all three on every push and PR (pytest on Linux, `tests-installer` under PowerShell 5.1 and 7 on Windows); actions there are pinned to commit SHAs and updated by Dependabot.

## Commands

```powershell
# Installer (idempotent; safe to re-run)
.\install-token-stack-claude.ps1
.\install-token-stack-claude.ps1 -SkipClone
.\install-token-stack-claude.ps1 -ClaudeDesktop       # MCP-only wiring into %APPDATA%\Claude\claude_desktop_config.json

# Verifier: prints [PASS]/[SKIP]/[FAIL] per component
.\verify-token-stack-claude.ps1 [-ClaudeDesktop]

# Installer/verifier helper tests (load the functions, use temp files; run under both editions)
powershell -NoProfile -ExecutionPolicy Bypass -File tests-installer\run.ps1
pwsh -NoProfile -ExecutionPolicy Bypass -File tests-installer\run.ps1
```

```bash
# Pipeline optimizer (needs ANTHROPIC_API_KEY)
pip install -r pipeline-ai-optimizer/requirements.txt
python pipeline-ai-optimizer/pipeline_ai_optimizer.py --task code_review --input . --diff changes.diff --ci github --fail-on-critical
python pipeline-ai-optimizer/pipeline_ai_optimizer.py --task user_story --input story.md --model auto
```

Optional env vars for the optimizer: `REPOMIX_AVAILABLE=1`, `RTK_AVAILABLE=1`, `EFFORT_LEVEL` (default `high`), `MAX_TOKENS` (default `16000`); both are validated by `read_settings()` before any API call. ast-grep is auto-detected via `ast-grep --version` (never `sg`: on Linux that name is also shadow-utils' switch-group command). Token counts come from the API's `count_tokens` endpoint (chars/4 fallback); tests replace `make_client` so they never hit the network.

```bash
# Tests (pytest, no network/API key; external tools and the Anthropic client are faked)
cd pipeline-ai-optimizer
python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest                                  # all
.venv/Scripts/python -m pytest tests/test_api_and_cli.py -k refusal   # single test
```

Test conventions: `tests/conftest.py` stubs `_tool_available` to report no tools and clears optional env vars for every test; patch `subprocess.run` or `pao._tool_available` to simulate a tool. `call_claude(..., client=FakeClient(make_message(...)))` injects a fake Anthropic client; `main(argv)` takes an argv list. Shared diff and source samples live in `tests/diff_samples.py` (`from diff_samples import ...`); add new ones there instead of copying them into a test module.

`benchmark/benchmark_stack.py` compares `claude -p` token use with the stack (`stack`) and without it (`baseline`). Both configs load a copy of the user's settings and MCP servers via `--setting-sources project,local --settings <copy> --strict-mcp-config --mcp-config <copy>`; the baseline copy is `strip_stack_settings` + MCP minus `STACK_MCP_SERVERS`, so only the stack differs. `--strict-mcp-config` presumably also hides plugin MCP servers, so the stack copy adds those of the enabled stack plugins (`stack_plugin_mcp_servers`, read from `--plugins-dir`), named `plugin_<plugin>_<server>` so their tool names match what the plugin's hooks reference. Unverified: the dry run says to check once with `/mcp`. `--config-dir` keeps the copies so dry-run commands can be pasted. It dry-runs unless given `--run`, because real runs are billed; tests inject a fake runner (`main(argv, runner=...)`). Run its tests with the pipeline venv: `pipeline-ai-optimizer/.venv/Scripts/python -m pytest benchmark`.

## Installer architecture

- Must run on **Windows PowerShell 5.1 as well as 7+** (`#Requires -Version 5.1`, `Set-StrictMode -Version Latest`, `$ErrorActionPreference = "Stop"`). Don't use PS7-only features such as `ConvertFrom-Json -AsHashtable`; the `ConvertTo-Hashtable` helper exists for this reason.
- Structured as numbered `STEP N` blocks, each beginning with `Write-Step`. Output goes through `Write-Ok` / `Write-Skip` / `Write-Info` / `Write-Warn`, and external commands go through `Invoke-Tool` (it checks exit codes and prints a FAILED/Hint block; for required steps) or `Invoke-Native` (optional steps: returns the exit code, shows the output instead of returning it, and keeps native stderr from throwing on PS 5.1 under `$ErrorActionPreference = "Stop"`). Settings code must tolerate any JSON shape under StrictMode: check `-is [System.Collections.IDictionary]` and `.Contains()` before reading a key (see `Test-HookPresent`). New steps should use the same helpers and stay idempotent, so a step that already completed is skipped.
- No step needs Rust or MSVC (ast-grep comes from npm `@ast-grep/cli`), so the stack installs fully on corporate machines where GPO blocks winget. Keep it that way: one tool per job, Node.js or prebuilt binaries only. The minimum is Node.js 22.5 (`$MIN_NODE` in STEP 2: the oldest supported LTS line, and what Context-Mode needs); the verifier's Context-Mode check and the READMEs state the same number.
- The dropped-tool lists live in two places that must match: `$DROPPED_MCP_SERVERS` / `$DROPPED_HOOK_UNINSTALLS` in the installer and `$DROPPED_MCP_SERVERS` / `$DROPPED_HOOK_PATTERN` in the verifier.
- `ConvertTo-Hashtable` must test `GetType() -eq [System.Management.Automation.PSCustomObject]`, not `-is [PSCustomObject]`: the latter also matches pipeline-wrapped strings and numbers and turned `["--mcp"]` into `[{"Length":5}]` in rewritten configs. It builds `[ordered]` dictionaries so the user's key order survives: test with `-is [System.Collections.IDictionary]` and `.Contains()`, never `[hashtable]` / `.ContainsKey()`. `Write-JsonConfig` writes UTF-8 without a BOM on PS 5.1 too.
- Unwiring dropped tools: their uninstallers run with empty stdin (a confirmation prompt can't hang the script), then `Remove-DroppedHooks` deletes any `settings.json` hook still matching `$DROPPED_HOOK_PATTERN` (the tool must be the program run, directly or via `cmd /c` / `npx` / `env`, or the first non-option argument of node/bash/pwsh, with each interpreter's own value-taking options; a hook that only passes the name as an argument or in a `-c`/`-Command` body is kept), and `Remove-McpServers` removes dropped servers from user scope and every `projects.<path>.mcpServers`.
- `-ClaudeDesktop` branches throughout: Desktop has no hooks, so only MCP servers are written (`Add-DesktopMcpServer`). In Claude Code mode, some MCP servers are written straight into `~/.claude.json` (`Add-UserMcpServer`) instead of via `claude mcp add`, because `claude mcp add` mis-parses flag-style args such as `--mcp` even after `--`. Without the SigMap binary, SigMap is registered as `cmd /c npx -y sigmap --mcp` (npx is `npx.cmd`, which Node's `spawn` can't start), and the verifier accepts that (`Test-McpServerViaNpx`).
- `settings.json` (or the Desktop config) and `~/.claude.json` are backed up to `*.pre-tokenstack-backup` on the first run only (later runs keep that pristine copy). All JSON config edits go through `Read-JsonConfig` / `Write-JsonConfig`: an unparseable file is never rewritten.
- Caveman: the upstream installer is `installer/install.js` (`bin/install.js` in old checkouts), run without `--with-hooks` so it wires standalone `settings.json` hooks only when its plugin install fails. The PowerShell fallback mirrors that: plugin first (what counts is whether the plugin is enabled afterwards, not the install's exit code), then standalone hooks for upstream's four events (`$cavemanHooks`, via `Add-CommandHook`) only without it, or leftovers removed (`Remove-CommandHooks`) once it's in. Without the plugin it copies every script in `src/hooks` (the helper set changes upstream), with it only the statusline script; it never replaces a foreign `hooks\package.json`, which sets the module system for every `.js` hook there, and if that file says `"type": "module"` or isn't a valid JSON object (checked strictly, as Node does) it wires no standalone hooks and removes old ones (they are CommonJS and would throw); the verifier reports that case with its own fix hint, since re-running can't fix it. The verifier parses `hooks.*[].hooks[].command` (`Get-HookCommands`), never the raw file text, and checks the same four events.
- Context-Mode is installed as a Claude Code plugin (`mksglu/context-mode`), which brings its hooks; only Claude Desktop or a failed plugin install falls back to an npm MCP server without hooks.
- All paths come from `$PSScriptRoot`, `$env:USERPROFILE`, `$env:LOCALAPPDATA` and `$env:APPDATA`. Never hardcode usernames.
- When you add or change a tool, update `verify-token-stack-claude.ps1` (`Show-Result` calls) and the tool tables in `README.md` / `README-claude.md` to match.

## Pipeline optimizer architecture (`pipeline_ai_optimizer.py`)

Flow: `main()` → `build_context()` → `call_claude()` → CI output (`emit_github_annotations` / `emit_jenkins_summary`, plus `GITHUB_STEP_SUMMARY`).

- **Context fallback chain** in `build_context`: for a directory input with a diff, `extract_changed_context` sends only the changed functions (`.py`: stdlib `ast`; other languages: ast-grep; else a ±60-line hunk window) and returns the covered paths. The diff section is then built by `_diff_part`: for covered files `compact_diff` keeps only removed lines (added lines are already marked `>`); with nothing covered it sends the full diff, RTK-compressed if available. All diff reading goes through `parse_diff`, which reads hunk bodies by their `@@` counts (an added `++ x` line is not a header). Invariant: a file is only `covered` if every changed line is rendered (extractors add a ±3 window for changes outside functions) and every added line's text matches the working tree at its line number (`_matches_diff`; a stale tree keeps the full diff). If the compacted context would exceed the cap, `build_context` sends the full diff first instead. A diff that alone exceeds the cap is cut: `stats.changes_truncated` is set, a warning is logged, and `--fail-on-critical` fails the gate. Line splitting goes through `_lines` (LF/CRLF only), never `str.splitlines()`. Without a diff it uses `repomix --compress`, then the README. Everything is then hard-capped at 80K chars by `truncate_to_budget`. Every external tool is optional; failures must fall through to the next fallback, never abort. Tools are run through `_tool_cmd` (`shutil.which`), so npm's `.cmd` shims are found on Windows agents. A `.cmd` shim runs through `cmd.exe`, which executes metacharacters in its arguments, so never pass diff-derived data (file paths from a PR) as an argument: ast-grep gets the source on `--stdin`.
- **Savings stats**: `build_context` measures `savings_pct` from `context_chars` (before the 80K cap; the cut is `truncated_chars`) against `baseline_chars`: `diff+changed-files`, `diff+input` (file input), or `input` (no diff). `estimate_token_savings` converts with the counted tokens-per-char; both values are signed. `ClaudeReply.usage` carries the API's billed tokens into `stats.usage`. The workflow's PR comment reads `tokens_saved_est`, `savings_pct`, `baseline`, `method`, `usage`. Diff paths are resolved through `_contained_file`, which rejects anything outside `--input`.
- **Reply parsing**: `parse_json_reply(text, task)` uses per-task identifying keys (`code_review`: `issues`/`approved`; `user_story`: `invest_score`/`ready_for_sprint`; `generic`: never merged), searches ```json fences first, skips past each decoded object (only failed decodes count toward the 200 cap), and picks the candidate with the most schema keys (last on ties). Under `--fail-on-critical`, `_gate_problem` also requires `issues` to be a list.
- **Caveman rules** are injected into each system prompt (`SYSTEM_PROMPTS`). `_load_caveman_rules()` tries to read `## Rules` from a sibling `caveman/` checkout's `SKILL.md` and otherwise uses `_CAVEMAN_RULES_BUILTIN`.
- **Model routing**: `--model` defaults to Opus; `--model auto` routes by task and token count (user_story or <3K → Haiku, <20K → Sonnet, else Opus). Model IDs are constants `_MODEL_HAIKU/_SONNET/_OPUS` (current generation: `claude-*-5-5`). Every request sends adaptive thinking + `output_config.effort`, so don't route to a model that rejects those (Haiku 4.5 does).
- **API call**: `call_claude` streams and returns a `ClaudeReply` (text, stop_reason, serving model, refusal category). Opus/Sonnet go through `client.beta.messages.stream` with `fallbacks="default"`; Haiku has no server-side fallback and uses the plain endpoint. `main` maps outcomes to exit codes: 0 ok, 1 critical issues or bad config, 2 API failure, refusal, or (under `--fail-on-critical`) an unreadable/truncated review. `normalize_review` coerces `issues` to a list of dicts, lower-cases each string `severity` (so `"Critical"` still gates; under `--fail-on-critical` any severity other than critical/major/minor fails the gate) and drops any `error` key Claude wrote, so treat Claude's JSON as untrusted everywhere downstream.
- `code_review` output is JSON (`summary`, `issues[{severity, file, line, problem, fix}]`, `positives`, `approved`, `stats`). `pipeline-ai-optimizer/.github/workflows/claude-review.yml` parses this shape to post the PR comment, so keep the two in sync.

## Known doc gaps

No `pipeline-ai-optimizer/Jenkinsfile` exists yet; the READMEs say so rather than linking one.
