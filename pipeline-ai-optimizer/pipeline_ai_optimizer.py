#!/usr/bin/env python3
"""
Claude API Pipeline Token Optimizer
Compatible with Jenkins and GitHub Actions.

Usage:
    python pipeline_ai_optimizer.py --task code_review --input <file_or_dir> [--diff <diff_file>]
    python pipeline_ai_optimizer.py --task user_story  --input <story_file>

Environment variables required:
    ANTHROPIC_API_KEY   - Claude API key

Optional:
    REPOMIX_AVAILABLE   - set to "1" if repomix is installed (npm install -g repomix)
    RTK_AVAILABLE       - set to "1" if rtk is installed
    MAX_TOKENS          - override max response tokens (default: 16000)
    EFFORT_LEVEL        - low/medium/high/xhigh/max (default: high)

Auto-detected tools (no env var needed):
    ast-grep            - semantic function extraction from diffs
    (token counts come from the API's free count_tokens endpoint; chars/4 offline)

Exit codes:
    0 success, 1 critical issues (--fail-on-critical) or bad configuration,
    2 the API call failed, Claude declined the request, or (--fail-on-critical)
      the review can't be trusted: diff or reply truncated, no review JSON,
      or a missing/malformed 'issues' list.
"""

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Optional

import anthropic

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_API_FAILURE = 2

# ---------------------------------------------------------------------------
# Caveman compression rules
# Loaded from installed Caveman SKILL.md at startup; falls back to built-in.
# ---------------------------------------------------------------------------
_CAVEMAN_RULES_BUILTIN = (
    "RESPONSE COMPRESSION RULES (apply to all output):\n"
    "- Drop filler words: just, really, basically, actually, simply, very, quite\n"
    "- Drop pleasantries: certainly, sure, of course, happy to, great question\n"
    "- Drop hedging: it seems, it appears, it looks like, you might want to\n"
    "- Use fragments where meaning is clear\n"
    "- Short synonyms: big not extensive, fix not implement a solution for, use not utilize\n"
    "- Lead with the finding, not the preamble\n"
    "- Technical terms stay exact. Code blocks unchanged."
)


def _load_caveman_rules(base_dir: Path = Path(__file__).resolve().parent.parent) -> str:
    """Load fresh compression rules from installed Caveman SKILL.md if present."""
    candidates = [
        base_dir / "caveman" / "skills" / "caveman" / "SKILL.md",
        base_dir / ".agents" / "skills" / "caveman" / "SKILL.md",
        base_dir / "caveman" / "plugins" / "caveman" / "skills" / "caveman" / "SKILL.md",
    ]
    for path in candidates:
        if path.exists():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"## Rules\s*\n(.*?)(?=\n## |\Z)", text, re.DOTALL)
                if m:
                    rules = m.group(1).strip()
                    if "Drop" in rules and ("filler" in rules or "articles" in rules):
                        return "RESPONSE COMPRESSION RULES (apply to all output):\n" + rules
            except OSError:
                pass
    return _CAVEMAN_RULES_BUILTIN


CAVEMAN_COMPRESSION_RULES = _load_caveman_rules()

# ---------------------------------------------------------------------------
# System prompts per task type
# ---------------------------------------------------------------------------
SYSTEM_PROMPTS = {
    "code_review": (
        "You are an expert code reviewer. Analyze the provided code changes and produce "
        "a structured review.\n\n"
        "Output format (JSON):\n"
        '{"summary": "one-sentence overall assessment",\n'
        ' "issues": [{"severity": "critical|major|minor", "file": "...", "line": "...", '
        '"problem": "...", "fix": "..."}],\n'
        ' "positives": ["..."],\n'
        ' "approved": true|false}\n\n'
        "Severity guide: critical=blocks merge, major=should fix, minor=optional.\n"
        + CAVEMAN_COMPRESSION_RULES
    ),
    "user_story": (
        "You are an expert agile analyst. Analyze the provided user story and produce "
        "a structured evaluation.\n\n"
        "Output format (JSON):\n"
        '{"summary": "one-sentence assessment",\n'
        ' "invest_score": {"independent": 1-5, "negotiable": 1-5, "valuable": 1-5, '
        '"estimable": 1-5, "small": 1-5, "testable": 1-5},\n'
        ' "acceptance_criteria_gaps": ["..."],\n'
        ' "risks": ["..."],\n'
        ' "suggested_refinements": ["..."],\n'
        ' "ready_for_sprint": true|false}\n\n'
        + CAVEMAN_COMPRESSION_RULES
    ),
    "generic": (
        "You are a senior software engineer. Analyze the provided content and give "
        "concise, actionable feedback.\n\n"
        + CAVEMAN_COMPRESSION_RULES
    ),
}

# ---------------------------------------------------------------------------
# Model constants
# ---------------------------------------------------------------------------
_MODEL_HAIKU  = "claude-haiku-5-5"
_MODEL_SONNET = "claude-sonnet-5-5"
_MODEL_OPUS   = "claude-opus-5-5"

# On a policy decline these models re-run the request on a fallback model
# inside the same call. Haiku has no server-side fallback.
_SERVER_FALLBACK_MODELS = frozenset({_MODEL_SONNET, _MODEL_OPUS})
_SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"

# ---------------------------------------------------------------------------
# Runtime settings (validated up front so a typo fails before the API call)
# ---------------------------------------------------------------------------
DEFAULT_MAX_TOKENS = 16_000
MAX_OUTPUT_TOKENS = 128_000
DEFAULT_EFFORT = "high"
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_CONTEXT_CHARS = 80_000


def read_settings(env: Mapping[str, str]) -> tuple[int, str]:
    """Return (max_tokens, effort) from env. Raises ValueError on bad values."""
    raw_tokens = env.get("MAX_TOKENS", str(DEFAULT_MAX_TOKENS))
    try:
        max_tokens = int(raw_tokens)
    except ValueError:
        raise ValueError(f"MAX_TOKENS must be an integer, got {raw_tokens!r}") from None
    if not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:
        raise ValueError(f"MAX_TOKENS must be between 1 and {MAX_OUTPUT_TOKENS}, got {max_tokens}")

    effort = env.get("EFFORT_LEVEL", DEFAULT_EFFORT).strip().lower()
    if effort not in VALID_EFFORTS:
        raise ValueError(f"EFFORT_LEVEL must be one of {', '.join(VALID_EFFORTS)}, got {effort!r}")
    return max_tokens, effort

# ---------------------------------------------------------------------------
# Tool availability (lazy, cached per process)
# ---------------------------------------------------------------------------

def _tool_path(name: str) -> Optional[str]:
    """Full path of a tool on PATH, or None. Goes through shutil.which so npm's
    .cmd shims are found on Windows (subprocess.run alone doesn't resolve them)."""
    return shutil.which(name)


def _tool_cmd(name: str) -> str:
    return _tool_path(name) or name


@lru_cache(maxsize=None)
def _tool_available(name: str) -> bool:
    """Return True if `name --version` exits 0."""
    try:
        r = subprocess.run([_tool_cmd(name), "--version"], capture_output=True, timeout=5)
        return r.returncode == 0
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False

# ---------------------------------------------------------------------------
# Token counting -- the API's count_tokens endpoint, else chars/4
# ---------------------------------------------------------------------------

COUNTER_API = "count_tokens-api"
COUNTER_APPROX = "approx(chars/4)"


def count_tokens(text: str) -> int:
    """Offline chars/4 approximation."""
    return max(1, len(text) // 4)


def count_context_tokens(text: str, model: str,
                         client: Optional[anthropic.Anthropic]) -> tuple[int, str]:
    """Exact token count for model's tokenizer via the free count_tokens
    endpoint; falls back to chars/4 when there's no client or the call fails
    (counting must never block the review). Returns (tokens, counter label)."""
    if client is None:
        return count_tokens(text), COUNTER_APPROX
    try:
        result = client.messages.count_tokens(
            model=model, messages=[{"role": "user", "content": text}],
        )
        return result.input_tokens, COUNTER_API
    except Exception as e:  # noqa: BLE001 -- any failure falls back to the estimate
        print(f"[optimizer] WARNING: count_tokens failed ({type(e).__name__}); "
              "using chars/4 estimate", file=sys.stderr)
        return count_tokens(text), COUNTER_APPROX


def make_client() -> anthropic.Anthropic:
    return anthropic.Anthropic()

# ---------------------------------------------------------------------------
# Model routing
# ---------------------------------------------------------------------------

def _select_model(task: str, token_count: int, model_arg: str) -> str:
    """Return model to use. 'auto' routes by task + estimated context size."""
    if model_arg != "auto":
        return model_arg
    if task == "user_story" or token_count < 3_000:
        return _MODEL_HAIKU
    if token_count < 20_000:
        return _MODEL_SONNET
    return _MODEL_OPUS

# ---------------------------------------------------------------------------
# Compression helpers (RTK, repomix, truncation)
# ---------------------------------------------------------------------------

def compress_with_repomix(path: str) -> Optional[str]:
    """Pack a directory with repomix if available. Returns packed text or None."""
    if os.environ.get("REPOMIX_AVAILABLE") != "1":
        return None
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tmp:
            tmp_path = tmp.name
        result = subprocess.run(
            # --compress keeps signatures and structure and drops function bodies
            [_tool_cmd("repomix"), "--compress", "--output", tmp_path, path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        if result.returncode == 0:
            return Path(tmp_path).read_text(encoding="utf-8", errors="replace")
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
    return None


def compress_diff_with_rtk(diff_path: str) -> Optional[str]:
    """Filter a git diff through rtk if available. Returns compressed text or None."""
    if os.environ.get("RTK_AVAILABLE") != "1":
        return None
    try:
        result = subprocess.run(
            [_tool_cmd("rtk"), "proxy", "cat", diff_path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return None


def truncate_to_budget(text: str, max_chars: Optional[int] = None) -> tuple[str, bool]:
    """Hard-cap context to avoid hitting API limits. Returns (text, was_truncated)."""
    if max_chars is None:
        max_chars = MAX_CONTEXT_CHARS
    if len(text) <= max_chars:
        return text, False
    truncated = text[:max_chars]
    last_newline = truncated.rfind("\n")
    if last_newline > max_chars * 0.9:
        truncated = truncated[:last_newline]
    return truncated + "\n\n[... truncated to fit context budget ...]", True

# ---------------------------------------------------------------------------
# ast-grep semantic extraction
# ---------------------------------------------------------------------------

_EXT_TO_ASTGREP_LANG: dict[str, str] = {
    "py": "python",  "pyw": "python",
    "js": "javascript", "mjs": "javascript", "cjs": "javascript",
    "ts": "typescript",
    "tsx": "tsx",    "jsx": "javascript",
    "rs": "rust",
    "go": "go",
    "java": "java",
    "cs": "c-sharp",
    "rb": "ruby",
    "c":  "c",       "h":   "c",
    "cpp": "cpp",    "cc":  "cpp",  "cxx": "cpp",  "hpp": "cpp",
    "swift": "swift",
    "kt": "kotlin",
    "php": "php",
}

# Per-language patterns that capture entire callable definitions (header + body).
# Python and Ruby use multiline syntax not suitable for single-line patterns,
# and C# has none yet; they fall back to hunk-context extraction.
_TS_PATTERNS = ["function $NAME($$$) { $$$ }", "const $NAME = ($$$) => { $$$ }", "$NAME($$$) { $$$ }"]

_ASTGREP_PATTERNS: dict[str, list[str]] = {
    "rust":       ["fn $NAME($$$) { $$$ }", "fn $NAME($$$) -> $RET { $$$ }"],
    "go":         ["func $NAME($$$) { $$$ }", "func $NAME($$$) $RET { $$$ }",
                   "func ($R $T) $NAME($$$) { $$$ }"],
    "javascript": ["function $NAME($$$) { $$$ }", "const $NAME = ($$$) => { $$$ }",
                   "$NAME($$$) { $$$ }"],
    "typescript": _TS_PATTERNS,
    "tsx":        _TS_PATTERNS,
    "java":       ["$RET $NAME($$$) { $$$ }", "void $NAME($$$) { $$$ }"],
    "c":          ["$RET $NAME($$$) { $$$ }"],
    "cpp":        ["$RET $NAME($$$) { $$$ }"],
    "swift":      ["func $NAME($$$) { $$$ }", "func $NAME($$$) -> $RET { $$$ }"],
    "kotlin":     ["fun $NAME($$$) { $$$ }", "fun $NAME($$$): $RET { $$$ }"],
    "php":        ["function $NAME($$$) { $$$ }"],
}


def _lines(text: str) -> list[str]:
    """Split on LF / CRLF only, like git and ast. str.splitlines() also splits
    on form feeds and other separators, which shifts line numbers."""
    lines = [l[:-1] if l.endswith("\r") else l for l in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _read_lines(path: str) -> list[str]:
    return _lines(Path(path).read_text(encoding="utf-8", errors="replace"))


def _diff_path(header: str) -> str:
    """Path from a '+++ b/<path>' header; git appends a TAB when it has spaces."""
    return header[6:].rstrip("\t")


_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class FileDiff:
    """One file of a unified diff. path is the new path (None for a deleted
    file); lines are (kind, raw line) with kind "h" (file header), "@" (hunk
    header) or the line's own prefix "+", "-", " ", "\\"; added maps new line
    numbers (1-based) to their text."""
    path: Optional[str] = None
    lines: list[tuple[str, str]] = field(default_factory=list)
    added: dict[int, str] = field(default_factory=dict)
    context: dict[int, str] = field(default_factory=dict)  # unchanged lines, same numbering


def parse_diff(diff_text: str) -> list[FileDiff]:
    """Split a unified diff into files. Hunk bodies are read by the counts in
    their @@ header, so an added line that looks like a header ("+++ i;" from
    "++ i;") stays a source line."""
    files: list[FileDiff] = []
    old_left = new_left = 0
    new_no = 0
    for raw in _lines(diff_text):
        if old_left > 0 or new_left > 0:
            kind = raw[:1] if raw[:1] in ("+", "-", "\\") else " "
            if kind == "+":
                new_no += 1
                files[-1].added[new_no] = raw[1:]
                new_left -= 1
            elif kind == "-":
                old_left -= 1
            elif kind == " ":
                new_no += 1
                files[-1].context[new_no] = raw[1:]
                old_left -= 1
                new_left -= 1
            files[-1].lines.append((kind, raw))
            continue
        if raw.startswith("\\") and files:
            files[-1].lines.append(("\\", raw))  # "\ No newline" after a hunk's last line
            continue
        m = _HUNK_RE.match(raw)
        if m and files:
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            new_left = int(m.group(3)) if m.group(3) is not None else 1
            new_no = int(m.group(2)) - 1
            files[-1].lines.append(("@", raw))
            continue
        starts = raw.startswith("diff --git ") or (
            raw.startswith("--- ") and (not files or any(k == "@" or l.startswith("+++ ") for k, l in files[-1].lines)))
        if starts or not files:
            files.append(FileDiff())
        if raw.startswith("+++ "):
            # "+++ /dev/null" marks a deleted file: nothing to extract.
            files[-1].path = _diff_path(raw) if raw.startswith("+++ b/") else None
        files[-1].lines.append(("h", raw))
    return files


def _diff_new_lines(diff_path: str) -> dict[str, tuple[dict[int, str], dict[int, str]]]:
    """{relative_filepath: (added lines, every new-side line the diff shows)}."""
    result: dict[str, tuple[dict[int, str], dict[int, str]]] = {}
    for f in parse_diff(_read(Path(diff_path))):
        if f.path is not None:
            added, shown = result.setdefault(f.path, ({}, {}))
            added.update(f.added)
            shown.update(f.context)
            shown.update(f.added)
    return result


# "ast-grep", not "sg": on Linux "sg" is also shadow-utils' switch-group command.
ASTGREP_BIN = "ast-grep"


def _astgrep_extract_functions(file_path: str, changed_lines: set[int]) -> Optional[str]:
    """Use ast-grep to find function bodies overlapping changed_lines.
    Returns annotated source lines (numbered, change-marked) or None."""
    if not _tool_available(ASTGREP_BIN):
        return None

    ext  = Path(file_path).suffix.lstrip(".").lower()
    lang = _EXT_TO_ASTGREP_LANG.get(ext)
    if not lang or lang not in _ASTGREP_PATTERNS:
        return None

    try:
        file_lines = _read_lines(file_path)
    except OSError:
        return None

    matched_indices: set[int] = set()
    # The source goes in on stdin, never as a path argument: the path comes from
    # the diff (a PR author picks it), and on Windows the npm ast-grep.cmd shim
    # runs through cmd.exe, which would execute "&", "|" etc. in that name.
    source = "\n".join(file_lines)

    for pattern in _ASTGREP_PATTERNS[lang]:
        try:
            r = subprocess.run(
                [_tool_cmd(ASTGREP_BIN), "run", "--lang", lang, "--pattern", pattern, "--json", "--stdin"],
                input=source, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
            if r.returncode != 0 or not r.stdout.strip():
                continue

            # ast-grep may output a JSON array or NDJSON depending on version
            try:
                matches = json.loads(r.stdout)
                if not isinstance(matches, list):
                    matches = [matches]
            except json.JSONDecodeError:
                matches = []
                for line_str in r.stdout.strip().splitlines():
                    try:
                        matches.append(json.loads(line_str))
                    except json.JSONDecodeError:
                        pass

            for match in matches:
                try:
                    start = match["range"]["start"]["line"]  # 0-indexed
                    end   = match["range"]["end"]["line"]    # 0-indexed
                    # Overlap check: function spans lines start+1..end+1 (1-indexed)
                    if any(start + 1 <= ln <= end + 1 for ln in changed_lines):
                        matched_indices.update(range(start, end + 1))
                except (KeyError, TypeError):
                    pass
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            break

    if not matched_indices:
        return None
    # Changes outside any matched function (imports, constants, fields) must
    # still be shown: the diff section drops added lines for covered files.
    for line_no in changed_lines:
        if line_no - 1 not in matched_indices:
            matched_indices.update(_window(line_no, _MODULE_WINDOW, len(file_lines)))
    return _render_lines(file_lines, matched_indices, changed_lines)


def _render_lines(file_lines: list[str], indices: set[int], changed_lines: set[int]) -> str:
    """Numbered source lines (0-based indices), '>' on changed lines, '...' at gaps."""
    out: list[str] = []
    prev = -2
    for i in sorted(idx for idx in indices if 0 <= idx < len(file_lines)):
        if i > prev + 1 and prev >= 0:
            out.append("     ...")
        marker = " >" if (i + 1) in changed_lines else "  "
        out.append(f"{i + 1:5d}{marker} {file_lines[i]}")
        prev = i
    return "\n".join(out)


def _window(line_no: int, window: int, n: int) -> range:
    """0-based indices of the lines within ±window of 1-based line_no."""
    return range(max(0, line_no - 1 - window), min(n, line_no + window))


def _hunk_context_extract(file_path: str, changed_lines: set[int], window: int = 60) -> str:
    """Fallback: extract ±window lines around each changed line."""
    try:
        file_lines = _read_lines(file_path)
    except OSError:
        return ""
    indices: set[int] = set()
    for line_no in changed_lines:
        indices.update(_window(line_no, window, len(file_lines)))
    return _render_lines(file_lines, indices, changed_lines)


_PY_EXTENSIONS = (".py", ".pyw")
_MODULE_WINDOW = 3  # lines of context around a change outside any function


def _python_function_spans(source: str) -> Optional[list[tuple[int, int]]]:
    """(first, last) 1-based line spans of every function, decorators included.
    None if the source doesn't parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    spans = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            spans.append((first, node.end_lineno or node.lineno))
    return spans


def _python_extract_functions(file_path: str, changed_lines: set[int],
                              require_function: bool = False) -> Optional[str]:
    """Innermost enclosing function for each changed line (exact, via the ast
    module); module-level changes get a ±3-line window. None if the file
    doesn't parse, or if require_function and no change is inside a function."""
    try:
        source = Path(file_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    spans = _python_function_spans(source)
    if spans is None:
        return None
    file_lines = _lines(source)
    indices: set[int] = set()
    in_function = False
    for line_no in changed_lines:
        enclosing = [s for s in spans if s[0] <= line_no <= s[1]]
        if enclosing:
            first, last = min(enclosing, key=lambda s: s[1] - s[0])
            indices.update(range(first - 1, last))
            in_function = True
        else:
            indices.update(_window(line_no, _MODULE_WINDOW, len(file_lines)))
    if require_function and not in_function:
        return None
    return _render_lines(file_lines, indices, changed_lines)


def _contained_file(base_dir: Path, rel_path: str) -> Optional[Path]:
    """base_dir/rel_path if it is an existing file inside base_dir, else None.
    A crafted diff ("../x", absolute paths) must not read files outside --input."""
    base = base_dir.resolve()
    path = (base / rel_path).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        return None
    return path


def _matches_diff(path: Path, added: Mapping[int, str]) -> bool:
    """False unless every given new-side line of the diff (added, plus context
    where known) is on disk, unchanged, at its line number. Otherwise the
    working tree doesn't match the diff, and the file must keep its full diff
    (Changed Code would show other code)."""
    try:
        lines = _read_lines(str(path))
    except OSError:
        return False
    return all(n <= len(lines) and lines[n - 1] == text for n, text in added.items())


def _extract_file(path: Path, changed_lines: set[int]) -> tuple[Optional[str], str]:
    """(extract, method) for one changed file: exact Python functions, then
    ast-grep for other languages, then ±60-line windows."""
    if path.suffix.lower() in _PY_EXTENSIONS:
        extract = _python_extract_functions(str(path), changed_lines, require_function=True)
        if extract:
            return extract, "python-ast"
    else:
        extract = _astgrep_extract_functions(str(path), changed_lines)
        if extract:
            return extract, "ast-grep"
    return (_hunk_context_extract(str(path), changed_lines) or None), "hunk-context"


def extract_changed_context(diff_path: str, base_dir: str) -> Optional[tuple[str, str, set[str]]]:
    """Extract only the functions/sections containing changes from diff.
    Returns (extracted_text, method_label, covered_paths), or None if nothing
    could be extracted. covered_paths are the diff paths whose new code is shown."""
    parts: list[str] = []
    methods_used: set[str] = set()
    covered: set[str] = set()

    for rel_path, (added, shown) in _diff_new_lines(diff_path).items():
        abs_path = _contained_file(Path(base_dir), rel_path)
        # Context lines too: a stale tree can hold the same "}" or blank line
        # at an added line's number by coincidence.
        if abs_path is None or not _matches_diff(abs_path, shown):
            continue
        changed_lines = set(added)
        extract, method = _extract_file(abs_path, changed_lines)
        if not extract:
            continue
        kind = "hunk context" if method == "hunk-context" else "semantic extract"
        parts.append(f"### {rel_path} ({kind})\n\n```\n{extract}\n```")
        methods_used.add(method)
        covered.add(rel_path)

    if not parts:
        return None
    semantic = sorted(methods_used - {"hunk-context"})
    return "\n\n".join(parts), "+".join(semantic) or "hunk-context", covered


def _removed_lines_only(f: FileDiff) -> list[str]:
    """File header, plus each hunk header that has removed lines, plus those lines."""
    out: list[str] = []
    pending_header: Optional[str] = None
    for kind, line in f.lines:
        if kind == "h":
            out.append(line)
        elif kind == "@":
            pending_header = line
        elif kind == "-":
            if pending_header:
                out.append(pending_header)
                pending_header = None
            out.append(line)
    return out


def compact_diff(diff_text: str, covered: set[str]) -> str:
    """The diff minus what Changed Code already shows: for covered files only
    removed lines remain (added lines are marked '>' there); other files keep
    their full diff."""
    out: list[str] = []
    for f in parse_diff(diff_text):
        out.extend(_removed_lines_only(f) if f.path in covered else [l for _, l in f.lines])
    return "\n".join(out)

# ---------------------------------------------------------------------------
# Context builder
# ---------------------------------------------------------------------------

def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _changed_files_chars(diff_path: str, base_dir: Path) -> int:
    """Total size of the full current versions of the files a diff touches."""
    total = 0
    for rel_path in _diff_new_lines(diff_path):
        path = _contained_file(base_dir, rel_path)
        if path is not None:
            total += len(_read(path))
    return total


def _diff_part(diff_path: str, covered: set[str]) -> tuple[str, str]:
    """Return (markdown section, method) for the diff. When Changed Code shows
    some files, their added lines aren't repeated here; otherwise the full
    diff is sent (RTK-compressed if available)."""
    if covered:
        compact = compact_diff(_read(Path(diff_path)), covered)
        return ("## Removed Lines\n\nAdded and changed lines are marked `>` in Changed Code "
                "below; this lists removed lines, plus the full diff of any file not shown "
                f"there.\n\n```diff\n{compact}\n```"), "raw"
    compressed = compress_diff_with_rtk(diff_path)
    if compressed:
        return f"## Git Diff (rtk-compressed)\n\n```diff\n{compressed}\n```", "rtk"
    return f"## Git Diff\n\n```diff\n{_read(Path(diff_path))}\n```", "raw"


def _directory_part(input_path: Path,
                    diff_path: Optional[str]) -> tuple[Optional[str], str, set[str]]:
    """Return (markdown section or None, method, covered diff paths) for a directory."""
    extracted = extract_changed_context(diff_path, str(input_path)) if diff_path else None
    if extracted:
        text, method, covered = extracted
        return f"## Changed Code ({method})\n\n{text}", method, covered
    packed = compress_with_repomix(str(input_path))
    if packed:
        return f"## Repository Context (repomix-packed)\n\n{packed}", "repomix", set()
    readme = input_path / "README.md"
    if readme.exists():
        return f"## README\n\n{_read(readme)}", "raw", set()
    return None, "raw", set()


def _combine_methods(first: str, second: str) -> str:
    if first == "raw":
        return second
    return first if second == "raw" else f"{first}+{second}"


def build_context(args: argparse.Namespace) -> tuple[str, dict]:
    """Build compressed context from inputs. Returns (context_text, stats).

    Savings are measured against what you would send without this tool:
    the raw diff plus the full current text of every changed file (baseline
    "diff+changed-files"; "diff+input" for a single-file input). Without a diff
    the baseline is the input itself ("input"). Savings use the context before
    the MAX_CONTEXT_CHARS cut, so truncation never counts as a saving; the cut
    is reported separately as truncated_chars.
    """
    input_path = Path(args.input)
    parts: list[str] = []
    method = "raw"
    baseline_chars = 0

    # The directory part is built first: it decides how much of the diff to repeat.
    dir_section, dir_method, covered = None, "raw", set()
    if input_path.is_dir():
        dir_section, dir_method, covered = _directory_part(input_path, args.diff)

    if args.diff:
        section, method = _diff_part(args.diff, covered)
        if covered and len(section) + 2 + len(dir_section or "") > MAX_CONTEXT_CHARS:
            # Too big: the cap would cut Changed Code, where the added lines now
            # are. Send the full diff first instead, so they survive the cut.
            section, method = _diff_part(args.diff, set())
        parts.append(section)
        baseline_chars += len(_read(Path(args.diff)))

    if input_path.is_dir():
        if dir_section:
            parts.append(dir_section)
        method = _combine_methods(method, dir_method)
        if args.diff:
            baseline_chars += _changed_files_chars(args.diff, input_path)
    elif input_path.is_file():
        content = _read(input_path)
        parts.append(f"## Input: {input_path.name}\n\n```\n{content}\n```")
        baseline_chars += len(content)

    full_context = "\n\n".join(parts)
    context, truncated = truncate_to_budget(full_context)
    if not (args.diff or input_path.is_file()):
        # A directory without a diff has nothing smaller to compare with.
        baseline_chars = len(full_context)
    stats: dict = {
        "method": method,
        "baseline": _baseline_label(bool(args.diff), input_path),
        "baseline_chars": baseline_chars,
        "context_chars": len(full_context),
        "compressed_chars": len(context),
    }
    if truncated:
        stats["truncated"] = True
        stats["truncated_chars"] = len(full_context) - len(context)
    if args.diff:
        # The diff section comes first; if it didn't survive whole, some
        # changed lines never reach the model.
        stats["changes_truncated"] = section not in context
        if stats["changes_truncated"]:
            log(f"WARNING: the diff is larger than MAX_CONTEXT_CHARS={MAX_CONTEXT_CHARS:,}; "
                "some changed lines were cut and won't be reviewed")
    stats["savings_pct"] = round(
        100.0 * (1 - stats["context_chars"] / max(1, stats["baseline_chars"])), 1
    )
    return context, stats


def _baseline_label(has_diff: bool, input_path: Path) -> str:
    if not has_diff:
        return "input"
    return "diff+input" if input_path.is_file() else "diff+changed-files"


def estimate_token_savings(stats: dict, input_tokens: int) -> dict:
    """Convert char counts to tokens using the counted context's tokens/char.

    tokens_saved_est is signed like savings_pct: negative means the tool sent
    more than the baseline (small files, where section headers outweigh the cut).
    Truncated-away text is excluded, as in savings_pct.
    """
    tokens_per_char = input_tokens / max(1, stats["compressed_chars"])
    baseline_tokens = round(stats["baseline_chars"] * tokens_per_char)
    context_tokens = round(stats.get("context_chars", stats["compressed_chars"]) * tokens_per_char)
    return {"baseline_tokens_est": baseline_tokens,
            "tokens_saved_est": baseline_tokens - context_tokens}


# ---------------------------------------------------------------------------
# Claude API call
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ClaudeReply:
    text: str
    stop_reason: Optional[str]
    model: str
    refusal_category: Optional[str] = None
    usage: Mapping[str, int] = field(default_factory=dict)


_USAGE_FIELDS = ("input_tokens", "output_tokens",
                 "cache_read_input_tokens", "cache_creation_input_tokens")


def _usage_dict(usage: object) -> dict:
    """Token counts the API billed for this call; {} if the response has none."""
    if usage is None:
        return {}
    return {name: getattr(usage, name, None) or 0 for name in _USAGE_FIELDS}


def request_body(task: str, context: str, extra_instruction: str, effort: str) -> dict:
    """Everything sent to the API except model and max_tokens. Shared by the
    request and the token count, so the count is of exactly what is sent."""
    user_message = f"{extra_instruction}\n\n{context}" if extra_instruction else context
    return {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "system": SYSTEM_PROMPTS.get(task, SYSTEM_PROMPTS["generic"]),
        "messages": [{"role": "user", "content": user_message}],
    }


def count_request_tokens(body: dict, model: str,
                         client: Optional[anthropic.Anthropic]) -> tuple[int, str]:
    """Input tokens of the whole request (system prompt included), as billed.
    Falls back to chars/4 of the system prompt and message."""
    approx = count_tokens(body["system"] + "".join(m["content"] for m in body["messages"]))
    if client is None:
        return approx, COUNTER_APPROX
    try:
        return client.messages.count_tokens(model=model, **body).input_tokens, COUNTER_API
    except Exception as e:  # noqa: BLE001 -- counting must never block the review
        print(f"[optimizer] WARNING: count_tokens failed ({type(e).__name__}); "
              "using chars/4 estimate", file=sys.stderr)
        return approx, COUNTER_APPROX


def call_claude(
    task: str,
    context: str,
    extra_instruction: str = "",
    model: str = _MODEL_OPUS,
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    effort: str = DEFAULT_EFFORT,
    client: Optional[anthropic.Anthropic] = None,
) -> ClaudeReply:
    """Stream one request and return the text plus why generation stopped."""
    client = client or anthropic.Anthropic()
    request = {"model": model, "max_tokens": max_tokens,
               **request_body(task, context, extra_instruction, effort)}

    if model in _SERVER_FALLBACK_MODELS:
        stream = client.beta.messages.stream(
            **request, betas=[_SERVER_FALLBACK_BETA], fallbacks="default",
        )
    else:
        stream = client.messages.stream(**request)
    with stream as s:
        response = s.get_final_message()

    stop_details = getattr(response, "stop_details", None)
    return ClaudeReply(
        text="\n".join(b.text for b in response.content if b.type == "text"),
        stop_reason=response.stop_reason,
        model=getattr(response, "model", None) or model,
        refusal_category=getattr(stop_details, "category", None),
        usage=_usage_dict(getattr(response, "usage", None)),
    )


_JSON_FENCE = re.compile(r"```json\s*\n(.*?)\n\s*```", re.DOTALL)


# Only a '{' followed by a key or '}' can start a JSON object; skipping the
# rest, and capping failed decodes, keeps the scan linear on brace-heavy replies.
_OBJECT_START = re.compile(r'\{\s*["}]')
_MAX_FAILED_DECODES = 200
_MAX_NESTING = 4

# An object is a task's result only if it has one of the identifying keys;
# among several, the one with most schema keys wins (ties: the last one, since
# quoted snippets usually come before the answer). "generic" has no schema.
_TASK_ID_KEYS = {
    "code_review": frozenset({"issues", "approved"}),
    "user_story": frozenset({"invest_score", "ready_for_sprint"}),
}
_TASK_SCHEMA_KEYS = {
    "code_review": frozenset({"summary", "issues", "positives", "approved"}),
    "user_story": frozenset({"summary", "invest_score", "acceptance_criteria_gaps",
                             "risks", "suggested_refinements", "ready_for_sprint"}),
}


def _matching_dicts(value: object, id_keys: frozenset, depth: int = 0):
    """Yield result-shaped dicts in a decoded JSON value, outermost first."""
    if isinstance(value, dict):
        if id_keys & value.keys():
            yield value
            return
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return
    if depth < _MAX_NESTING:
        for child in children:
            yield from _matching_dicts(child, id_keys, depth + 1)


def _result_candidates(text: str, id_keys: frozenset) -> list[dict]:
    """All result-shaped objects in text. A successfully decoded object is
    skipped as a whole (its nested '{' are not rescanned)."""
    decoder = json.JSONDecoder()
    found: list[dict] = []
    failures, pos = 0, 0
    while failures < _MAX_FAILED_DECODES:
        match = _OBJECT_START.search(text, pos)
        if match is None:
            break
        try:
            value, end = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            failures += 1
            pos = match.start() + 1
            continue
        found.extend(_matching_dicts(value, id_keys))
        pos = end
    return found


def _best(candidates: list[dict], schema_keys: frozenset) -> dict:
    if not candidates:
        return {}
    ranked = max(enumerate(candidates), key=lambda ic: (len(schema_keys & ic[1].keys()), ic[0]))
    return ranked[1]


def parse_json_reply(text: str, task: str = "code_review") -> dict:
    """Return the task's result object from Claude's reply, or {}.

    ```json fences are searched first, then the whole text. Objects without
    one of the task's identifying keys (quoted config, a test fixture without
    a verdict, one issue from a truncated review) are ignored. The generic
    task has no prescribed JSON, so nothing is merged for it.
    """
    id_keys = _TASK_ID_KEYS.get(task)
    if id_keys is None:
        return {}
    schema_keys = _TASK_SCHEMA_KEYS[task]
    fenced = [c for block in _JSON_FENCE.findall(text) for c in _result_candidates(block, id_keys)]
    return _best(fenced, schema_keys) or _best(_result_candidates(text, id_keys), schema_keys)


SEVERITIES = ("critical", "major", "minor")


def malformed_issue_count(parsed: dict) -> int:
    """How many entries normalize_review would drop from 'issues'."""
    issues = parsed.get("issues")
    if issues is None:
        return 0
    if not isinstance(issues, list):
        return 1
    return sum(1 for i in issues if not isinstance(i, dict))


def normalize_review(parsed: dict) -> dict:
    """Return a copy whose 'issues' is a list of dicts, string severities
    stripped and lower-cased ("Critical" must still gate; non-string ones are
    left as sent), whatever Claude sent. Under --fail-on-critical,
    _gate_problem fails on any severity outside SEVERITIES. Claude's own
    'error' key is dropped: only this script reports errors."""
    clean = {k: v for k, v in parsed.items() if k != "error"}
    if "issues" not in clean:
        return clean
    issues = clean["issues"] if isinstance(clean["issues"], list) else []
    return {**clean, "issues": [_normalize_issue(i) for i in issues if isinstance(i, dict)]}


def _normalize_issue(issue: dict) -> dict:
    if not isinstance(issue.get("severity"), str):
        return dict(issue)   # null/list/number: left as sent (never "critical" anyway)
    return {**issue, "severity": issue["severity"].strip().lower()}


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _gh_escape_data(value: object) -> str:
    return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _gh_escape_property(value: object) -> str:
    return _gh_escape_data(value).replace(":", "%3A").replace(",", "%2C")


def emit_github_annotations(review: dict) -> None:
    """Print GitHub Actions workflow commands for inline PR annotations."""
    for issue in review.get("issues", []):
        severity = issue.get("severity", "minor")
        level = "error" if severity == "critical" else "warning" if severity == "major" else "notice"
        props = []
        if issue.get("file"):
            props.append(f"file={_gh_escape_property(issue['file'])}")
            if issue.get("line") not in (None, ""):
                props.append(f"line={_gh_escape_property(issue['line'])}")
        message = _gh_escape_data(issue.get("problem", ""))
        if issue.get("fix"):
            message += f" — Fix: {_gh_escape_data(issue['fix'])}"
        prop_str = f" {','.join(props)}" if props else ""
        print(f"::{level}{prop_str}::{message}")


def emit_jenkins_summary(review: dict) -> None:
    """Print a plain-text summary for Jenkins console."""
    approved = review.get("approved", False)
    issues   = review.get("issues", [])
    critical = [i for i in issues if i.get("severity") == "critical"]
    print(f"\n{'='*60}")
    print(f"CODE REVIEW: {'APPROVED' if approved else 'REJECTED'}")
    print(f"Issues: {len(issues)} total, {len(critical)} critical")
    print(f"Summary: {review.get('summary', '')}")
    if critical:
        print("\nCRITICAL ISSUES:")
        for i in critical:
            print(f"  [{i.get('file','')}:{i.get('line','')}] {i.get('problem','')}")
    print(f"{'='*60}\n")


def write_github_step_summary(task: str, result: dict, raw_response: str, model: str) -> None:
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_file:
        return
    lines = [
        f"\n## Claude {task.replace('_', ' ').title()}\n\n",
        f"**Summary:** {result.get('summary', raw_response[:500])}\n\n",
    ]
    if task == "code_review":
        lines.append(
            f"**Issues:** {len(result.get('issues', []))} | "
            f"**Approved:** {result.get('approved', 'N/A')} | "
            f"**Model:** {model}\n"
        )
    try:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError as e:
        log(f"WARNING: could not write GITHUB_STEP_SUMMARY ({e}); result file is unaffected")


def emit_ci_output(ci: str, task: str, result: dict, raw_response: str, model: str) -> None:
    if ci == "github":
        if task == "code_review":
            emit_github_annotations(result)
        write_github_step_summary(task, result, raw_response, model)
    elif ci == "jenkins" and task == "code_review":
        emit_jenkins_summary(result)


def write_result(result: dict, output: Optional[str]) -> None:
    output_json = json.dumps(result, indent=2)
    if output:
        Path(output).write_text(output_json, encoding="utf-8")
        log(f"Result written to {output}")
    else:
        print(output_json)


def use_utf8_console() -> None:
    """Windows agents default to cp1252; Claude's text can contain any Unicode."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def log(msg: str) -> None:
    print(f"[optimizer] {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Claude API pipeline token optimizer")
    parser.add_argument(
        "--task", choices=["code_review", "user_story", "generic"],
        default="code_review", help="Analysis task type",
    )
    parser.add_argument("--input", required=True,
                        help="File or directory to analyze")
    parser.add_argument("--diff", default=None,
                        help="Git diff file (code review)")
    parser.add_argument("--instruction", default="",
                        help="Extra instruction prepended to user message")
    parser.add_argument("--output", default=None,
                        help="Write JSON result to file (otherwise printed to stdout)")
    parser.add_argument("--ci", choices=["github", "jenkins", "none"], default="none",
                        help="CI system for native output format")
    parser.add_argument("--fail-on-critical", action="store_true",
                        help="Exit 1 if critical issues found (code_review only)")
    parser.add_argument(
        "--model", default=_MODEL_OPUS,
        help=(
            f"Model to use, or 'auto' to route by context size + task. "
            f"auto: <3K tokens or user_story -> haiku, <20K -> sonnet, else -> opus. "
            f"(default: {_MODEL_OPUS})"
        ),
    )
    return parser.parse_args(argv)


def _prepare(args: argparse.Namespace, client: Optional[anthropic.Anthropic],
             effort: str) -> tuple[str, dict, str]:
    """Build context and stats, log them, and pick the model.

    context_tokens (the context alone) drive routing and the savings estimate;
    input_tokens count the whole request as sent, system prompt included, so
    they match the billed usage.input_tokens."""
    log(f"Building context for task={args.task}...")
    context, stats = build_context(args)

    # Models of one generation share a tokenizer, so counting with the
    # default model is exact for whichever model 'auto' picks.
    count_model = _MODEL_OPUS if args.model == "auto" else args.model
    token_count, token_counter = count_context_tokens(context, count_model, client)
    body = request_body(args.task, context, args.instruction, effort)
    input_tokens, request_counter = count_request_tokens(body, count_model, client)
    if request_counter != token_counter:
        token_counter = COUNTER_APPROX   # one call failed: don't claim the numbers are exact
    caveman_source = "skill-file" if CAVEMAN_COMPRESSION_RULES is not _CAVEMAN_RULES_BUILTIN else "built-in"
    stats.update(context_tokens=token_count, input_tokens=input_tokens, token_counter=token_counter,
                 caveman_rules=caveman_source, **estimate_token_savings(stats, token_count))

    log(
        f"Context: {stats['compressed_chars']:,} chars "
        f"(~{token_count:,} tokens; request ~{input_tokens:,} [{token_counter}]), "
        f"baseline ({stats['baseline']}): ~{stats['baseline_tokens_est']:,} tokens, "
        f"saved: ~{stats['tokens_saved_est']:,} ({stats['savings_pct']}%), "
        f"method: {stats['method']}, caveman: {caveman_source}"
    )
    return context, stats, _select_model(args.task, token_count, args.model)


def _request(args, context: str, model: str, max_tokens: int, effort: str,
             client: Optional[anthropic.Anthropic] = None,
             ) -> tuple[Optional[ClaudeReply], Optional[str]]:
    """Call Claude. Returns (reply, None), or (None, error message) on API failure."""
    log(f"Calling Claude API (model={model}, effort={effort})...")
    try:
        return call_claude(args.task, context, args.instruction, model,
                           max_tokens=max_tokens, effort=effort, client=client), None
    except anthropic.AuthenticationError:
        return None, "authentication failed -- check ANTHROPIC_API_KEY"
    except anthropic.NotFoundError as e:
        return None, f"model or endpoint not found ({model}): {e.message}"
    except anthropic.RateLimitError:
        return None, "still rate limited after SDK retries"
    except anthropic.APIStatusError as e:
        return None, f"API returned {e.status_code}: {e.message}"
    except anthropic.APIConnectionError:
        return None, "could not reach the Anthropic API"
    except anthropic.APIError as e:  # e.g. a response that fails validation
        return None, f"API error: {e}"


def _check_paths(args: argparse.Namespace) -> Optional[str]:
    if not Path(args.input).exists():
        return f"--input path does not exist: {args.input}"
    if args.diff and not Path(args.diff).is_file():
        return f"--diff file does not exist: {args.diff}"
    if args.output and (Path(args.output).is_dir() or args.output.endswith(("/", "\\"))):
        return f"--output must be a file path, not a directory: {args.output}"
    if args.output and not Path(args.output).resolve().parent.is_dir():
        return f"--output directory does not exist: {Path(args.output).parent}"
    return None


def _gate_problem(raw_parsed: dict, reply: ClaudeReply,
                  stats: Optional[Mapping] = None) -> Optional[str]:
    """Why the review can't be trusted for --fail-on-critical, or None."""
    if stats and stats.get("changes_truncated"):
        return "The diff was truncated to fit the context budget, so not every change was reviewed; failing the gate"
    if reply.stop_reason == "max_tokens":
        return "Review was truncated at MAX_TOKENS; failing the gate"
    if not raw_parsed:
        return "Review could not be read (no review JSON found); failing the gate"
    if not isinstance(raw_parsed.get("issues"), list):
        return "Review has no 'issues' list, so critical issues can't be checked; failing the gate"
    if malformed_issue_count(raw_parsed):
        return "Review has malformed 'issues' entries; failing the gate"
    if any("severity" in i and not (isinstance(i["severity"], str)
                                    and i["severity"].strip().lower() in SEVERITIES)
           for i in raw_parsed["issues"]):
        return ("Review has an issue whose 'severity' is not one of "
                f"{'/'.join(SEVERITIES)}; failing the gate")
    return None


def _finish(args, reply: ClaudeReply, stats: dict, max_tokens: int) -> int:
    """Turn Claude's reply into the result file, CI output and an exit code."""
    stats["stop_reason"] = reply.stop_reason
    stats["usage"] = dict(reply.usage)
    if reply.usage:
        log(f"API usage: {reply.usage['input_tokens']:,} in / {reply.usage['output_tokens']:,} out "
            f"(cache read {reply.usage['cache_read_input_tokens']:,})")
    result: dict = {"raw": reply.text, "stats": stats, "model": reply.model}
    if reply.stop_reason == "refusal":
        result["error"] = f"Claude refused the request (category: {reply.refusal_category})"
        log(f"ERROR: {result['error']}")
        write_result(result, args.output)
        return EXIT_API_FAILURE
    if reply.stop_reason == "max_tokens":
        stats["output_truncated"] = True
        log(f"WARNING: response hit MAX_TOKENS={max_tokens}; output may be incomplete")

    raw_parsed = parse_json_reply(reply.text, args.task)
    if malformed_issue_count(raw_parsed):
        log(f"WARNING: dropped {malformed_issue_count(raw_parsed)} malformed 'issues' entries")
    parsed = normalize_review(raw_parsed)
    gated = args.fail_on_critical and args.task == "code_review"
    problem = _gate_problem(raw_parsed, reply, stats) if gated else None
    if problem:
        result["error"] = problem
        log(f"ERROR: {problem}")

    # Our own keys win over any same-named keys Claude puts in its JSON.
    result = {**parsed, **result}
    write_result(result, args.output)  # before CI output, so a CI hiccup can't lose it
    emit_ci_output(args.ci, args.task, result, reply.text, reply.model)

    if problem:
        return EXIT_API_FAILURE
    if gated and any(i.get("severity") == "critical" for i in result.get("issues", [])):
        log("FAILING: critical issue(s) found")
        return EXIT_FAILURE
    return EXIT_OK


def main(argv: Optional[list[str]] = None) -> int:
    use_utf8_console()
    args = parse_args(argv)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        log("ERROR: ANTHROPIC_API_KEY not set")
        return EXIT_FAILURE
    path_error = _check_paths(args)
    if path_error:
        log(f"ERROR: {path_error}")
        return EXIT_FAILURE
    try:
        max_tokens, effort = read_settings(os.environ)
    except ValueError as e:
        log(f"ERROR: {e}")
        return EXIT_FAILURE

    client = make_client()
    context, stats, model = _prepare(args, client, effort)
    reply, api_error = _request(args, context, model, max_tokens, effort, client)
    if reply is None:
        log(f"ERROR: {api_error}")
        write_result({"error": api_error, "stats": stats, "model": model}, args.output)
        return EXIT_API_FAILURE
    return _finish(args, reply, stats, max_tokens)


if __name__ == "__main__":
    sys.exit(main())
