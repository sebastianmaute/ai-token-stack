# Pipeline AI Optimizer

Token-optimized Claude API wrapper for CI/CD pipelines. Compatible with **Jenkins** and **GitHub Actions**.

Use this when invoking the Claude API directly from a pipeline (code review, user story analysis, etc.) rather than through Claude Code. The stack tools that require Claude Code (SigMap, Context-Mode, Caveman's hooks) are not available here — this wrapper applies the techniques that work with raw API calls.

---

## Token optimization applied

| Technique | How | Saving |
|---|---|---|
| Caveman compression rules | Injected into system prompt — drops filler/hedging/pleasantries from Claude's prose | ~65-75% output tokens |
| Changed-function extraction | Only the functions a diff touches are sent: exact boundaries for Python (stdlib `ast`), ast-grep for JS/TS/TSX/Go/Rust/Java/C/C++/Swift/Kotlin/PHP, else a ±60-line window | 85-98% vs diff + changed files |
| No duplicated diff | For files shown in Changed Code, the diff section keeps only removed lines (added lines are already marked `>`) | ~half the diff |
| Repomix packing | Packs directory context with `repomix --compress` (signatures, no bodies) if installed; only used without a diff | ~70%+ on repo context |
| RTK diff filtering | Filters the git diff if `rtk` installed and no file could be extracted | ~60-80% on diff |
| Exact token count | Free `count_tokens` API endpoint; chars/4 if it fails | correct routing and stats |
| Hard context cap | 80K char truncation before API call | prevents token limit errors |
| `effort: high` + adaptive thinking | `claude-opus-5-5` with `output_config={effort: high}` | optimal quality/cost ratio |
| Model routing | `--model auto`: Haiku 5.5 / Sonnet 5.5 / Opus 5.5 by task and context size | up to 40x cheaper on small inputs |
| Refusal fallback | Opus/Sonnet requests send `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`) so a policy decline is retried on a fallback model in the same call | fewer failed runs |

---

## Files

```
pipeline-ai-optimizer/
├── pipeline_ai_optimizer.py  # Core script — preprocessing + Claude API call
├── requirements.txt          # pip dependencies (anthropic only)
├── requirements-dev.txt      # + pytest, pytest-cov
├── tests/                    # pytest suite (no network)
└── .github/workflows/
    └── claude-review.yml     # Example GitHub Actions workflow
```

---

## Usage

```bash
pip install -r requirements.txt

# Code review
python pipeline_ai_optimizer.py \
  --task code_review \
  --input . \
  --diff changes.diff \
  --ci github \
  --fail-on-critical

# User story analysis
python pipeline_ai_optimizer.py \
  --task user_story \
  --input story.md
```

### Arguments

| Argument | Default | Description |
|---|---|---|
| `--task` | `code_review` | `code_review`, `user_story`, or `generic` |
| `--input` | required | File or directory to analyze |
| `--diff` | — | Git diff file (code review) |
| `--instruction` | — | Extra instruction prepended to the user message |
| `--model` | `claude-opus-5-5` | Model ID, or `auto` to route by task and context size |
| `--ci` | `none` | `github` (annotations + step summary) or `jenkins` (console summary) |
| `--output` | stdout | Write JSON result to file |
| `--fail-on-critical` | off | Exit 1 if critical issues found |

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | yes | Anthropic API key |
| `REPOMIX_AVAILABLE` | no | Set to `1` if repomix is installed |
| `RTK_AVAILABLE` | no | Set to `1` if rtk is installed |
| `EFFORT_LEVEL` | no | `low/medium/high/xhigh/max` (default: `high`) |
| `MAX_TOKENS` | no | Max response tokens incl. thinking, 1-128000 (default: `16000`) |

---

Invalid `MAX_TOKENS` / `EFFORT_LEVEL` values fail fast before any API call.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Critical issues found (`--fail-on-critical`), or bad configuration (missing key, invalid env var, `--input`/`--diff` path not found) |
| `2` | API call failed, Claude declined the request, or (with `--fail-on-critical`) the review can't be trusted: the diff was cut by the 80K-char cap (`stats.changes_truncated`), truncated at `MAX_TOKENS`, no review JSON, no `issues` list, or malformed `issues` entries. The result JSON gets an `error` field, shown in the PR comment. |

If the response hits `MAX_TOKENS`, a warning is logged and `stats.output_truncated` is set; `stats.stop_reason` is always recorded. The result file is written before any CI output, so a CI-side failure can't lose it.

---

## Tests

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt   # .venv/bin on Linux/macOS
.venv/Scripts/python -m pytest                                     # all tests, no network or API key needed
.venv/Scripts/python -m pytest tests/test_context.py -k hunk_extraction # single test
.venv/Scripts/python -m pytest --cov=pipeline_ai_optimizer --cov-report=term-missing
```

---

## Output format

`code_review` returns JSON:
```json
{
  "summary": "one-sentence assessment",
  "issues": [
    {"severity": "critical|major|minor", "file": "...", "line": "...", "problem": "...", "fix": "..."}
  ],
  "positives": ["..."],
  "approved": true,
  "stats": {
    "method": "hunk-context",
    "baseline": "diff+changed-files",
    "baseline_chars": 34172, "compressed_chars": 5868, "savings_pct": 82.8,
    "context_tokens": 1467, "input_tokens": 1702, "token_counter": "count_tokens-api",
    "baseline_tokens_est": 8543, "tokens_saved_est": 7076,
    "usage": {"input_tokens": 1702, "output_tokens": 912,
              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    "stop_reason": "end_turn"
  }
}
```

**How savings are measured.** The baseline is what you would send without this tool:

| `baseline` | When | Baseline text |
|---|---|---|
| `diff+changed-files` | `--diff` with a directory `--input` | raw diff + full current text of each changed file inside `--input` |
| `diff+input` | `--diff` with a file `--input` | raw diff + that file |
| `input` | no `--diff` | the input file, or for a directory the context as built (savings 0: nothing smaller to compare with) |

`savings_pct` compares the context *before* the 80K-char cap with the baseline, so content cut by the cap never counts as a saving; the cut is reported separately as `truncated_chars`. If the cut reaches the diff itself, `changes_truncated` is set and a warning is logged, because some changes were not reviewed. `tokens_saved_est` converts the same char counts to tokens using the counted context's tokens per char (`token_counter`: `count_tokens-api`, or `approx(chars/4)` if the count call failed). Both are signed: a negative value means the tool sent more than the baseline (tiny files, where section headers outweigh the reduction). `context_tokens` counts the context alone and drives `--model auto` routing and the savings estimate; `input_tokens` counts the whole request as sent (system prompt and `--instruction` included), so it matches the billed `usage.input_tokens`. `usage` is what the API actually billed.

Every changed line reaches the model: a file's added lines are dropped from the diff only when Changed Code shows all of them, and if the context would exceed the 80K cap the full diff is sent first instead, so the cut can't remove them.

Diff paths that resolve outside `--input` (`../x`, absolute paths) are ignored, so a crafted diff can't make the tool read or send other files.

**How the reply is parsed.** Claude's text is kept in `raw`; its JSON is merged into the result only if it is the task's result object: `code_review` needs `issues` or `approved`, `user_story` needs `invest_score` or `ready_for_sprint`, and `generic` is never merged. ```` ```json ```` blocks are searched first. When several objects qualify (e.g. a quoted test fixture and the real review), the one with the most schema keys wins, and the last one on a tie.

`user_story` returns JSON with INVEST scoring + gaps + risks.

---

## Jenkins setup

1. Add `ANTHROPIC_API_KEY` in **Manage Jenkins → Credentials** as Secret text
2. Add a stage that runs the command from [Usage](#usage) with `--ci jenkins` (no `Jenkinsfile` ships yet)
3. Agent needs: `python3`, `pip` — `anthropic` is installed per-run

## GitHub Actions setup

1. Add `ANTHROPIC_API_KEY` in **Repo → Settings → Secrets → Actions**
2. Copy the `pipeline-ai-optimizer/` folder to your repo's root (the workflow runs `pipeline-ai-optimizer/pipeline_ai_optimizer.py` and installs `pipeline-ai-optimizer/requirements.txt`), and `pipeline-ai-optimizer/.github/workflows/claude-review.yml` into your repo's `.github/workflows/`
3. Runner needs: nothing extra — Python and pip are installed automatically

---

## License

EUPL-1.2, like the rest of this repository: see [LICENSE](../LICENSE).
