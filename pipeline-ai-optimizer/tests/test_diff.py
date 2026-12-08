"""Unified diff parsing and compaction."""

import pipeline_ai_optimizer as pao
from conftest import write
from diff_samples import DIFF, DELETED_THEN_ADDED, TWO_FILE_DIFF


def added_lines(diff_path):
    """{file: set of added new-side line numbers} as parse_diff reads them."""
    return {path: set(added) for path, (added, _) in pao._diff_new_lines(str(diff_path)).items()}


# --- parsing ------------------------------------------------------------------


def test_parse_diff_tracks_added_line_numbers(tmp_path):
    diff = write(tmp_path, "c.diff", DIFF)
    assert added_lines(diff) == {"src/app.py": {2, 3}}


def test_parse_diff_ignores_deleted_files_and_no_newline_marker(tmp_path):
    diff = write(tmp_path, "c.diff", DELETED_THEN_ADDED)
    assert added_lines(diff) == {"keep.py": {6}}


def test_diff_paths_with_spaces_are_parsed(tmp_path):
    diff = write(tmp_path, "c.diff", "--- a/my file.py\t\n+++ b/my file.py\t\n@@ -1,1 +1,1 @@\n-a\n+b\n")
    assert added_lines(diff) == {"my file.py": {1}}
    out = pao.compact_diff((tmp_path / "c.diff").read_text(), covered={"my file.py"})
    assert "+b" not in out and "-a" in out


def test_added_line_starting_with_plus_plus_is_not_a_header(tmp_path):
    diff = write(tmp_path, "c.diff",
                 "--- a/x.c\n+++ b/x.c\n@@ -1,1 +1,3 @@\n a\n+++ i;\n+b\n")
    assert added_lines(diff) == {"x.c": {2, 3}}
    out = pao.compact_diff((tmp_path / "c.diff").read_text(), covered={"x.c"})
    assert "+++ i;" not in out and "+b" not in out


# --- compact_diff: covered files keep only removed lines ----------------------


def test_compact_diff_keeps_only_removed_lines_for_covered_files():
    additions_only = "@@ -20,0 +21,1 @@\n+        added = True\n"
    diff = TWO_FILE_DIFF.replace("diff --git a/missing.txt", additions_only + "diff --git a/missing.txt")
    assert additions_only in diff                    # the sample still has that anchor
    out = pao.compact_diff(diff, covered={"svc.py"})
    assert "-        y = x" in out and "-        return 3" in out
    assert "+        y = x + 1" not in out
    assert "@@ -10,3 +10,3 @@" in out and "@@ -14,2 +14,2 @@" in out
    assert "@@ -20,0 +21,1 @@" not in out          # additions-only hunk dropped
    assert "added = True" not in out
    assert "         return y" not in out           # context lines dropped
    # uncovered file keeps its full diff
    assert "-old text" in out and "+new text" in out


def test_compact_diff_without_git_headers():
    plain = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n-a\n+b\n c\n"
    assert pao.compact_diff(plain, covered={"x.py"}) == "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n-a"
