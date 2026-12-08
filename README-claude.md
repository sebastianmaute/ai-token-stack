# AI Token Stack — Claude Code

← [Back to main README](README.md) · Licence: [EUPL-1.2](LICENSE)

Setup guide for **Claude Code** (CLI and desktop app), and **Claude Desktop** via `-ClaudeDesktop`.

---

## Prerequisites

- **Windows 10 1803+ or Windows 11**
- **[Git for Windows](https://git-scm.com/download/win)**
- **[Node.js >= 22.5](https://nodejs.org)** (an LTS release; Node 18 and 20 are end-of-life)
- **Internet access** (npm registry, GitHub)

No Rust, no VS Build Tools: every tool is Node.js-based or a prebuilt binary.

---

## Setup

```powershell
git clone https://github.com/sebastianmaute/ai-token-stack.git
cd ai-token-stack
.\install-token-stack-claude.ps1
```

Then **restart Claude Code completely** (quit and relaunch — closing a tab is not enough).

### Options

| Flag | Effect |
|------|--------|
| `-SkipClone` | Skip cloning the Caveman repo (use when re-running) |
| `-ClaudeDesktop` | Register MCP servers in `%APPDATA%\Claude\claude_desktop_config.json` instead; no hooks (Desktop has none) |

The script is **idempotent** — re-running is safe. Steps that already completed are skipped automatically.

---

## What the Script Does

```
[1]  Locate Git                        abort with clear message if missing
[2]  Check Node.js >= 22.5             abort if missing or too old
[3]  PowerShell execution policy       RemoteSigned for CurrentUser if Restricted
[4]  Back up config                    settings.json + ~/.claude.json (or Desktop config)
                                       -> *.pre-tokenstack-backup, first run only
[5]  Unwire dropped tools              rtk / lean-ctx / tokf hook uninstallers if present
                                       (non-interactive), then removes any hook still running
                                       them, and the repomix, caveman-shrink, lean-ctx and
                                       codebase-memory MCP entries (user and project scope)
[6]  Clone / pull caveman              skipped with -SkipClone
[7]  Install Caveman                   upstream node installer (plugin + hooks), PowerShell
                                       fallback if Node can't spawn
[8]  Install SigMap                    prebuilt binary to ~/.local/bin, registered as MCP
[9]  Install Context-Mode              Claude Code plugin (MCP + hooks); Desktop or failed
                                       plugin install: npm MCP server only
[10] Install ast-grep                  npm @ast-grep/cli (prebuilt; commands sg, ast-grep)
```

### Why only four tools

Earlier versions also installed RTK, tokf, LeanCTX, codebase-memory-mcp, Repomix (as an MCP server) and caveman-shrink. Each one duplicated a job another tool already does: RTK, tokf and LeanCTX's shell hook compete with Context-Mode for shell output, and LeanCTX, codebase-memory-mcp and Repomix compete with SigMap for code navigation. Two tools on one job add MCP tool definitions and hook calls to every session without adding savings. Step 5 removes their wiring; the binaries stay installed until you remove them (see [Uninstalling](#uninstalling)).

---

## Verifying the Installation

After restarting Claude Code, run the verification script:

```powershell
.\verify-token-stack-claude.ps1            # or -ClaudeDesktop
```

It prints `[PASS]` / `[SKIP]` / `[FAIL]` per component, with a fix for each failure:

```
  Caveman
    flag   [PASS] active, mode: full
    hooks  [PASS] provided by the caveman plugin
    files  [PASS] All hook files present in ~/.claude/hooks/

  SigMap
    binary [PASS] sigmap.exe present at ...
    MCP    [PASS] sigmap registered

  Context-Mode
    plugin [PASS] context-mode enabled as Claude Code plugin (MCP + hooks)

  ast-grep
    binary [PASS] ast-grep 0.x.x

  Dropped tools (RTK, tokf, LeanCTX, codebase-memory, Repomix MCP, caveman-shrink)
    MCP    [PASS] none registered
    hooks  [PASS] no RTK / LeanCTX / tokf hooks in settings.json

  Results: 10 passed  0 skipped  0 failed
```

If Context-Mode runs only as an MCP server (no plugin), the verifier reports the missing hooks as `[FAIL]`, because shell output is then not sandboxed automatically.

### Manual spot-checks inside Claude Code

| Check | What to do | Expected result |
|-------|-----------|-----------------|
| Caveman | Type `/caveman` | Terse response, no pleasantries |
| SigMap, Context-Mode | Run `/mcp` | `sigmap` and `context-mode` connected |
| Context-Mode | Run `/context-mode:ctx-stats` | Context saved this session |
| ast-grep | `ast-grep run --pattern 'console.log($A)' .` in a terminal | Matches listed |

---

## Hook Layout in settings.json

```
statusLine                      -> caveman-statusline.ps1 (PowerShell fallback, or when the plugin
                                   can't be installed; only if no statusLine was set)
```

Caveman's hooks (SessionStart, SubagentStart, UserPromptSubmit, SessionEnd) come with its Claude Code plugin. Only if the plugin isn't enabled after the install are standalone `caveman-activate.js` / `caveman-mode-tracker.js` / `caveman-stats.js` hooks written into `settings.json` instead; never both, because each would fire twice (the installer removes leftover standalone ones once the plugin is in, and the verifier fails if both are present). Context-Mode's hooks come with its Claude Code plugin and live in the plugin, not in `settings.json`. SigMap and ast-grep add none.

---

## Uninstalling

```powershell
# Caveman
cd caveman
node installer/install.js --uninstall    # older checkouts: node bin/install.js --uninstall

# SigMap
Remove-Item "$env:USERPROFILE\.local\bin\sigmap.exe" -Force
claude mcp remove sigmap

# Context-Mode
claude plugin uninstall context-mode@context-mode
npm uninstall -g context-mode            # only if installed as an MCP server
claude mcp remove context-mode

# ast-grep
npm uninstall -g @ast-grep/cli

# Binaries of tools dropped from the stack (if an earlier version installed them)
cargo uninstall rtk lean-ctx tokf
npm uninstall -g repomix caveman-shrink
# codebase-memory-mcp: delete %LOCALAPPDATA%\Programs\codebase-memory-mcp

# Restore config from the backups the installer made on its first run
Copy-Item "$env:USERPROFILE\.claude\settings.json.pre-tokenstack-backup" `
          "$env:USERPROFILE\.claude\settings.json" -Force
Copy-Item "$env:USERPROFILE\.claude.json.pre-tokenstack-backup" `
          "$env:USERPROFILE\.claude.json" -Force
```

---

## Troubleshooting

**Caveman flag file missing after restart**
The `.caveman-active` flag is written by the `SessionStart` hook when Claude Code launches. If it's missing, Claude Code was not fully restarted — close all Claude Code windows and relaunch.

**Caveman hooks FAIL: `package.json` sets `"type": "module"`**
Without the Caveman plugin, its hooks run as CommonJS scripts from `~/.claude/hooks`. A `package.json` there with `"type": "module"` makes Node load them as ES modules, and one that isn't a valid JSON object makes Node refuse to load them; either way they all fail, so the installer doesn't wire them and re-running it changes nothing. Install the plugin (`claude plugin install caveman@caveman`), or move that `package.json` and your own ES-module hooks into a subfolder, then re-run with `-SkipClone`.

**Caveman statusline badge not showing**
```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force
```
Then restart Claude Code.

**Installer stops at "Node.js ... is too old" / verifier `node [FAIL]`**
The stack needs Node.js 22.5 or later (an LTS release). Install it from nodejs.org, open a new terminal, and re-run with `-SkipClone`.

**"Dropped tools" check fails**
A hook or MCP entry from an older install is still present. Re-run the installer (step 5 removes it), or run the tool's own uninstaller: `rtk init -g --uninstall`, `lean-ctx uninstall`, `tokf hook uninstall --global`, `claude mcp remove <name>`.
