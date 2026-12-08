"""build_context: fallbacks, compressors, size cap, savings stats."""

import subprocess
import sys
from argparse import Namespace
from types import SimpleNamespace

import pipeline_ai_optimizer as pao
from conftest import write
from diff_samples import DIFF, DELETED_THEN_ADDED, TWO_FILE_DIFF, PY_SRC


def _args(**kw):
    base = {"input": ".", "diff": None}
    base.update(kw)
    return Namespace(**base)


ESCAPING_DIFF = """\
--- a/../outside.txt
+++ b/../outside.txt
@@ -0,0 +1,1 @@
+secret
"""


# --- external compressors -----------------------------------------------------


def test_repomix_skipped_unless_enabled(tmp_path):
    assert pao.compress_with_repomix(str(tmp_path)) is None


def test_repomix_compresses_and_reads_packed_output(tmp_path, monkeypatch):
    monkeypatch.setenv("REPOMIX_AVAILABLE", "1")
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        out_path = cmd[cmd.index("--output") + 1]
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("PACKED")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert pao.compress_with_repomix(str(tmp_path)) == "PACKED"
    assert "--compress" in seen[0]


def test_repomix_missing_binary_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("REPOMIX_AVAILABLE", "1")

    def boom(*a, **kw):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", boom)
    assert pao.compress_with_repomix(str(tmp_path)) is None


def test_rtk_skipped_unless_enabled(tmp_path):
    assert pao.compress_diff_with_rtk(str(tmp_path / "x.diff")) is None


def test_rtk_returns_stdout(tmp_path, monkeypatch):
    monkeypatch.setenv("RTK_AVAILABLE", "1")
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="small"))
    assert pao.compress_diff_with_rtk("x.diff") == "small"


def test_build_context_rtk_only_when_no_file_extracted(tmp_path, monkeypatch):
    diff = write(tmp_path, "c.diff", DIFF)
    monkeypatch.setattr(pao, "compress_diff_with_rtk", lambda p: "compressed")
    ctx, stats = pao.build_context(_args(input=str(tmp_path), diff=str(diff)))
    assert "(rtk-compressed)" in ctx
    assert stats["method"] == "rtk"


def test_build_context_prefers_repomix_over_readme(tmp_path, monkeypatch):
    write(tmp_path, "README.md", "# Project")
    monkeypatch.setattr(pao, "compress_with_repomix", lambda p: "PACKED")
    ctx, stats = pao.build_context(_args(input=str(tmp_path)))
    assert "repomix-packed" in ctx and "## README" not in ctx
    assert stats["method"] == "repomix"


def test_rtk_output_with_invalid_utf8_is_decoded_with_replacement_chars(tmp_path, monkeypatch):
    """A real child process writes non-UTF-8 bytes: decoding must not raise."""
    # "python proxy cat <diff>" runs ./proxy as the fake rtk
    (tmp_path / "proxy").write_text(
        "import sys\nsys.stdout.buffer.write(b'diff \\xff\\xfe latin-1 \\xe9\\n')\n", encoding="utf-8")
    diff = write(tmp_path, "c.diff", "--- a/x\n+++ b/x\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RTK_AVAILABLE", "1")
    monkeypatch.setattr(pao, "_tool_cmd", lambda name: sys.executable)
    out = pao.compress_diff_with_rtk(str(diff))
    assert out is not None and out.startswith("diff ") and "�" in out


# --- size cap and truncation --------------------------------------------------


def test_truncate_to_budget_leaves_short_text():
    assert pao.truncate_to_budget("abc", max_chars=10) == ("abc", False)


def test_truncate_to_budget_cuts_at_newline_near_limit():
    text = ("x" * 95) + "\n" + ("y" * 50)
    out, truncated = pao.truncate_to_budget(text, max_chars=100)
    assert truncated
    assert out.startswith("x" * 95)
    assert "y" not in out
    assert out.endswith("[... truncated to fit context budget ...]")


def test_build_context_flags_truncation(tmp_path, monkeypatch):
    big = write(tmp_path, "big.txt", "z" * 200)
    monkeypatch.setattr(pao, "MAX_CONTEXT_CHARS", 100)
    ctx, stats = pao.build_context(_args(input=str(big)))
    assert stats["truncated"] is True
    assert len(ctx) < 200


def test_savings_ignore_truncation(tmp_path, monkeypatch):
    big = write(tmp_path, "big.txt", "z" * 1000)
    monkeypatch.setattr(pao, "MAX_CONTEXT_CHARS", 100)
    _, stats = pao.build_context(_args(input=str(big)))
    assert stats["truncated_chars"] > 0
    assert stats["context_chars"] > stats["compressed_chars"]
    assert stats["savings_pct"] <= 0  # wrapper markup only; the cut is not a saving


def test_token_estimate_ignores_truncation():
    stats = {"baseline_chars": 1000, "context_chars": 1000, "compressed_chars": 100}
    est = pao.estimate_token_savings(stats, input_tokens=25)
    assert est == {"baseline_tokens_est": 250, "tokens_saved_est": 0}


def test_truncated_context_falls_back_to_full_diff_first(tmp_path, monkeypatch):
    body = "".join(f"x{i} = {i}\n" for i in range(400))
    write(tmp_path, "m.py", body)
    diff_lines = ["--- a/m.py", "+++ b/m.py", "@@ -1,400 +1,400 @@"]
    diff_lines += [f"-x{i} = 0" for i in range(400)] + [f"+x{i} = {i}" for i in range(400)]
    diff = write(tmp_path, "c.diff", "\n".join(diff_lines) + "\n")
    monkeypatch.setattr(pao, "MAX_CONTEXT_CHARS", 6000)
    ctx, stats = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert stats["truncated"]
    assert ctx.startswith("## Git Diff")
    assert "+x0 = 0" in ctx                      # added lines survive the cut


def test_diff_larger_than_cap_is_flagged_and_fails_the_gate(tmp_path, monkeypatch):
    write(tmp_path, "m.py", "x = 1\n")
    diff = write(tmp_path, "c.diff", "--- a/m.py\n+++ b/m.py\n@@ -1,1 +1,400 @@\n-x = 0\n"
                 + "".join(f"+y{i} = {i}\n" for i in range(400)))
    monkeypatch.setattr(pao, "MAX_CONTEXT_CHARS", 2000)
    _, stats = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert stats["changes_truncated"] is True
    reply = pao.ClaudeReply(text='{"issues": [], "approved": true}', stop_reason="end_turn", model="m")
    problem = pao._gate_problem({"issues": [], "approved": True}, reply, stats)
    assert problem and "truncated" in problem


def test_cut_of_changed_code_only_is_not_a_lost_change(tmp_path, monkeypatch):
    body = "".join(f"x{i} = {i}\n" for i in range(400))
    write(tmp_path, "m.py", body)
    diff_lines = ["--- a/m.py", "+++ b/m.py", "@@ -1,2 +1,2 @@", "-x0 = 9", "+x0 = 0", " x1 = 1"]
    diff = write(tmp_path, "c.diff", "\n".join(diff_lines) + "\n")
    monkeypatch.setattr(pao, "MAX_CONTEXT_CHARS", 300)
    ctx, stats = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert stats["truncated"] and not stats["changes_truncated"]
    assert "+x0 = 0" in ctx


# --- savings baseline and estimates -------------------------------------------


def test_build_context_baseline_is_diff_plus_full_changed_files(tmp_path):
    body = "".join(f"filler line {i}\n" for i in range(500))
    full = "line1\nnew2\nnew3\nline4\n" + body
    write(tmp_path, "src/app.py", full)
    diff = write(tmp_path, "c.diff", DIFF)
    ctx, stats = pao.build_context(_args(input=str(tmp_path), diff=str(diff)))
    assert stats["baseline"] == "diff+changed-files"
    assert stats["baseline_chars"] == len(DIFF) + len(full)
    assert stats["compressed_chars"] == len(ctx)
    assert stats["savings_pct"] > 50
    assert "original_chars" not in stats


def test_build_context_baseline_skips_missing_and_deleted_files(tmp_path):
    write(tmp_path, "keep.py", "\n".join(f"x{i}" for i in range(10)))
    diff = write(tmp_path, "c.diff", DELETED_THEN_ADDED)
    _, stats = pao.build_context(_args(input=str(tmp_path), diff=str(diff)))
    keep_len = len((tmp_path / "keep.py").read_text(encoding="utf-8"))
    assert stats["baseline_chars"] == len(DELETED_THEN_ADDED) + keep_len


def test_build_context_baseline_counts_files_with_only_removed_lines(tmp_path):
    """A file the diff only removes lines from is still one Claude would read in full."""
    write(tmp_path, "r.py", "a\nc\n")
    removal_only = "--- a/r.py\n+++ b/r.py\n@@ -1,3 +1,2 @@\n a\n-b\n c\n"
    diff = write(tmp_path, "c.diff", removal_only)
    _, stats = pao.build_context(_args(input=str(tmp_path), diff=str(diff)))
    assert stats["baseline"] == "diff+changed-files"
    assert stats["baseline_chars"] == len(removal_only) + len("a\nc\n")


def test_build_context_baseline_for_single_file_is_its_content(tmp_path):
    story = write(tmp_path, "story.md", "As a user I want X")
    _, stats = pao.build_context(_args(input=str(story)))
    assert stats["baseline"] == "input"
    assert stats["baseline_chars"] == len("As a user I want X")


def test_build_context_baseline_without_diff_is_what_was_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(pao, "compress_with_repomix", lambda p: "PACKED" * 100)
    _, stats = pao.build_context(_args(input=str(tmp_path)))
    assert stats["baseline"] == "input"
    assert stats["baseline_chars"] == stats["compressed_chars"]
    assert stats["savings_pct"] == 0


def test_estimate_token_savings_scales_counted_tokens():
    stats = {"baseline_chars": 10_000, "compressed_chars": 2_000}
    assert pao.estimate_token_savings(stats, input_tokens=500) == {
        "baseline_tokens_est": 2500, "tokens_saved_est": 2000}


def test_estimate_token_savings_handles_empty_context():
    assert pao.estimate_token_savings({"baseline_chars": 0, "compressed_chars": 0}, 1) == {
        "baseline_tokens_est": 0, "tokens_saved_est": 0}


def test_token_estimate_is_signed_like_savings_pct():
    stats = {"baseline_chars": 100, "context_chars": 400, "compressed_chars": 400}
    assert pao.estimate_token_savings(stats, 100) == {"baseline_tokens_est": 25,
                                                      "tokens_saved_est": -75}


def test_baseline_label_for_diff_with_file_input(tmp_path):
    src = write(tmp_path, "app.py", "x = 1\n")
    diff = write(tmp_path, "c.diff", DIFF)
    _, stats = pao.build_context(_args(input=str(src), diff=str(diff)))
    assert stats["baseline"] == "diff+input"
    assert stats["baseline_chars"] == len(DIFF) + len("x = 1\n")


# --- path containment ---------------------------------------------------------


def test_diff_paths_outside_input_are_not_read(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    write(tmp_path, "outside.txt", "TOP SECRET\n")
    diff = write(tmp_path, "c.diff", ESCAPING_DIFF)
    ctx, stats = pao.build_context(_args(input=str(repo), diff=str(diff)))
    assert "TOP SECRET" not in ctx
    assert stats["baseline_chars"] == len(ESCAPING_DIFF)


# --- build_context ------------------------------------------------------------


def test_build_context_single_file(tmp_path):
    story = write(tmp_path, "story.md", "As a user I want X")
    ctx, stats = pao.build_context(_args(input=str(story)))
    assert "## Input: story.md" in ctx
    assert "As a user I want X" in ctx
    assert stats["method"] == "raw"


def test_build_context_diff_plus_hunk_extraction(tmp_path):
    write(tmp_path, "src/app.py", "line1\nnew2\nnew3\nline4\n")
    diff = write(tmp_path, "c.diff", DIFF)
    ctx, stats = pao.build_context(_args(input=str(tmp_path), diff=str(diff)))
    assert "## Removed Lines" in ctx and "-old" in ctx
    assert "+new2" not in ctx                       # shown once, as "> new2"
    assert "## Changed Code (hunk-context)" in ctx
    assert stats["method"] == "hunk-context"


def test_build_context_directory_falls_back_to_readme(tmp_path):
    write(tmp_path, "README.md", "# Project")
    ctx, stats = pao.build_context(_args(input=str(tmp_path)))
    assert "## README" in ctx
    assert stats["method"] == "raw"


def test_build_context_sends_removed_lines_instead_of_full_diff(tmp_path):
    write(tmp_path, "svc.py", PY_SRC)
    diff = write(tmp_path, "c.diff", TWO_FILE_DIFF)
    ctx, stats = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert "## Removed Lines" in ctx
    assert "+        y = x + 1" not in ctx                     # added line only once, in context
    assert ctx.count("y = x + 1") == 1
    assert "+new text" in ctx                                  # uncovered file still complete
    assert stats["method"] == "python-ast"


def test_build_context_keeps_full_diff_when_nothing_extracted(tmp_path):
    diff = write(tmp_path, "c.diff", TWO_FILE_DIFF)
    ctx, _ = pao.build_context(Namespace(input=str(tmp_path / "empty"), diff=str(diff)))
    assert "## Git Diff" in ctx and "+        y = x + 1" in ctx
