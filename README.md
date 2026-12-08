# AI Token Stack

Token optimization stack for **Claude Code**: one tool per token source, so no two tools compete for the same output or the same file reads.

| Tool | Job | What it compresses | Savings | Requires |
|------|-----|--------------------|---------|---------|
| **Context-Mode** | Shell / tool output | Sandboxes tool calls, keeps summaries, session persistence | ~98% on tool output | Node.js 22.5+ |
| **SigMap** | Code navigation | Ranks files by relevance (TF-IDF), serves signatures instead of whole files | ~97% on codebase queries | None (binary) |
| **Caveman** | AI responses | Drops filler, hedging, pleasantries | 65-75% output tokens | Node.js |
| **ast-grep** | Structural search | AST-pattern queries instead of reading whole files | 60-85% on search context | None (npm binary) |
| **AI Engineering Coach** | Advice | Detects token-waste patterns, recommends fixes | advisory | VS Code extension |

Nothing in the stack needs Rust or the MSVC compiler, so it installs completely on locked-down corporate machines.

### Removed from the stack

Each of these did a job one of the tools above already does. Running two tools on the same job adds per-session overhead (more MCP tool definitions, more hooks on every call) without adding savings, and their hooks can conflict.

| Removed | Overlapped with | Note |
|---------|-----------------|------|
| RTK, tokf | Context-Mode | shell-output compression; both also needed MSVC |
| LeanCTX | SigMap, Context-Mode | file-read caching plus shell/read hooks; needed MSVC |
| codebase-memory-mcp | SigMap | code graph; needed a C/C++ compiler |
| Repomix (MCP) + caveman-shrink | SigMap | whole-repo packing; caveman-shrink only proxied the Repomix MCP |

Re-running the installer unwires them (hooks and MCP entries) if an earlier version installed them; the binaries stay on disk. Repomix is still used by the CI pipeline optimizer, see below.

---

## Why This Matters

Token reduction does not improve AI reasoning directly — but it has significant indirect benefits:

| Benefit | Explanation |
|---------|-------------|
| **Extends effective context window** | Fewer tokens consumed per operation = more room for actual work before hitting limits. A 200K context window effectively behaves larger. |
| **Longer sessions without compaction** | AI tools compact context when the window fills. Less token waste = compaction happens later = the AI retains more conversation and file history. |
| **Better output quality** | Less context wasted on verbose shell output or boilerplate prose = more budget for actual code, files, and reasoning. |
| **Lower cost** | Direct reduction in API token consumption — meaningful at scale or on paid plans. |
| **Faster responses** | Fewer output tokens from Caveman = the AI generates less text = responses arrive faster. |

Think of it as **noise reduction** — same signal, less waste. The AI spends its context budget on what matters instead of on `git status` boilerplate and filler prose.

---


## How Each Tool Works

### SigMap

Extracts function and class signatures from a codebase and ranks files by relevance using TF-IDF scoring. Feeds only the most relevant code context instead of entire files.

- Run: `sigmap --mcp` — MCP server with 9 on-demand tools
- 31 languages, zero npm dependencies (prebuilt binary)
- ~97% reduction on codebase queries

### Context-Mode

MCP server that sandboxes external tool calls (shell, API, logs) in isolated subprocesses, storing only summaries and metadata in SQLite. Adds session persistence on top of output compression.

- Requires Node.js 22.5+
- ~98% reduction on tool output
- Verification: `/context-mode:ctx-doctor` in Claude Code

### Caveman

Rules injected at session start make Claude answer tersely: no filler, hedging or pleasantries, code unchanged.

- Claude Code: SessionStart, SubagentStart, UserPromptSubmit and SessionEnd hooks from its plugin (standalone in `settings.json` only if the plugin can't be installed); `/caveman` toggles the mode
- Claude Desktop: say "caveman mode" in chat (no hooks there)
- 65-75% fewer output tokens

### ast-grep

Semantic code search using tree-sitter ASTs. Instead of reading whole files, the AI queries symbols and patterns directly.

- Query: `ast-grep run --pattern 'fn $NAME($$$) { $$$ }' -l rust ./src` finds all Rust functions
- 40+ languages; installed from npm (`@ast-grep/cli`) as a prebuilt binary, command `ast-grep` (also `sg`, but on Linux that name is shadow-utils' switch-group command)
- 60-85% reduction on search context vs raw file reads
- Complements SigMap (SigMap ranks files by relevance; ast-grep queries inside them)

### AI Engineering Coach

VS Code extension (Microsoft, MIT) that analyses AI coding session logs across Claude, Copilot, Codex, and OpenCode. Read-only, local-processing only, zero telemetry.

Three sections — **Observe** (dashboard, session timeline, heatmaps), **Measure** (token budget, output volume, patterns), **Improve** (45 editable anti-pattern rules, context health scoring, skill recommendations) — plus an XP-based **Level Up** progression system.

Unlike the other tools, Coach does not compress anything — it tells you *where* you are wasting tokens, then recommends which stack tool to apply. Coach's built-in rule set explicitly references Caveman for verbose-prompt detection, making it a natural entry point for new users.

- Install it yourself as a VS Code extension; the Claude Code installer doesn't install it
- Repo: https://github.com/microsoft/AI-Engineering-Coach

---

## Expected Token Savings

Token sources in a typical coding session and the tool that covers each:

| Token source | ~% of session | Tool | Reduction |
|--------------|---------------|------|-----------|
| AI responses | ~35% | Caveman | 65-75% |
| File reads / codebase context | ~35% | SigMap + ast-grep | 60-97% |
| Shell / tool output | ~15% | Context-Mode | up to ~98% |
| Your messages | ~15% | none | — |

The per-tool figures are the upstream projects' own claims. Real savings depend on the session: prose-heavy work (reviews, explanations) gains most from Caveman, test- and log-heavy work from Context-Mode. To measure instead of estimate, use `/context-mode:ctx-stats` in a session, or run the benchmark below.

### Measuring it: `benchmark/benchmark_stack.py`

Runs the same tasks through `claude -p` twice. Both runs load a copy of your own user settings and MCP servers (so permissions, env, model and unrelated plugins are identical); the **baseline** copy has the stack removed: the Context-Mode and Caveman plugins, hooks and statusline, and the `sigmap` / `context-mode` MCP servers. `--strict-mcp-config` most likely hides plugin MCP servers, so the stack copy adds the MCP servers of the enabled stack plugins (read from `~/.claude/plugins`), under the names Claude Code gives plugin servers. Before trusting `--run` numbers, start one interactive session with the stack flags from the dry run (`--config-dir` keeps the files) and check with `/mcp` that Context-Mode's tools load exactly once. It reports the tokens and cost Claude Code bills for each. ast-grep is a CLI on PATH and can't be switched off this way.

```bash
python benchmark/benchmark_stack.py --tasks benchmark/tasks.example.json            # dry run: prints the commands
python benchmark/benchmark_stack.py --tasks benchmark/tasks.example.json --config-dir bench-cfg   # keep the config copies so the printed commands can be pasted (they hold your settings)
python benchmark/benchmark_stack.py --tasks my_tasks.json --repeat 3 --run --out results.json
```

Real runs are billed, so nothing runs without `--run`. Tasks are a JSON list of `{name, prompt, cwd?}`; run them in a disposable checkout, because the agent may edit files. Agent runs vary, so use `--repeat 3` or more before trusting a difference. Tests: `python -m pytest benchmark`.

---

## CI/CD Pipeline Integration

The tools above are designed for **Claude Code** sessions. The pipeline optimizer is separate: it still uses Repomix and RTK when they are present on a CI agent, because there they don't compete with anything. When invoking the Claude API directly from a CI/CD pipeline (Jenkins, GitHub Actions), use the **Pipeline AI Optimizer** — a standalone wrapper that applies the subset of techniques available without Claude Code.

| Technique | Tool | Saving |
|---|---|---|
| Caveman compression rules in system prompt | Built-in (syncs from `caveman/skills/caveman/SKILL.md` if present) | ~65-75% output tokens |
| Semantic function extraction from diffs | Python `ast` (exact) or ast-grep — sends only changed functions, and only the removed lines of the diff for those files | 85-98% fewer input tokens |
| Repo context packing | Repomix `--compress` — fallback when no diff is provided | ~70% on repo context |
| Diff filtering | RTK — on agents where RTK is pre-installed, when no changed function could be extracted | ~60-80% on diff |
| Accurate token budgeting | API `count_tokens` endpoint — replaces chars/4 approximation | Correctness |
| Multi-model routing | `--model auto` — haiku/sonnet/opus by context size | Up to 15× cost reduction |
| Optimised thinking depth | `claude-opus-5-5` + `effort: high` + adaptive thinking | Optimal quality/cost ratio |

The GitHub Actions workflow installs `repomix` and ast-grep (`@ast-grep/cli`) at runtime; `rtk` is used when the agent has it. No pre-configured agent image is needed. Every tool degrades gracefully: if an install fails, the pipeline continues with the next fallback in the chain.

Supports tasks: `code_review`, `user_story`, `generic`.  
Compatible with GitHub Actions (`pipeline-ai-optimizer/.github/workflows/claude-review.yml`) and Jenkins (`--ci jenkins`; no `Jenkinsfile` ships yet).

**→ [pipeline-ai-optimizer/README.md](pipeline-ai-optimizer/README.md)**

---
## Prerequisites

Install these before running the setup script:

- **Windows 10 1803+ or Windows 11**
- **[Git for Windows](https://git-scm.com/download/win)** — to clone the Caveman repo
- **[Node.js >= 18](https://nodejs.org)** — for Caveman and ast-grep; **22.5+** for Context-Mode
- **Internet access** — for npm and the SigMap binary download

---

## Get Started

- **[Claude Code setup guide](README-claude.md)** — for Claude Code CLI / desktop app (and Claude Desktop via `-ClaudeDesktop`)

---

## License

[EUPL-1.2](https://interoperable-europe.ec.europa.eu/collection/eupl/eupl-text-eupl-12) (European Union Public Licence v1.2) — see [LICENSE](LICENSE).

The third-party tools the installer downloads keep their own licences.
