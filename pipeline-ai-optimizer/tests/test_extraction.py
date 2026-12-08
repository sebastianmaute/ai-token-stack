"""Changed-code extraction: Python ast, ast-grep, hunk windows, stale trees."""

import json
import subprocess
from argparse import Namespace
from types import SimpleNamespace

import pipeline_ai_optimizer as pao
from conftest import write
from diff_samples import DIFF, PY_SRC


def _sg_result(stdout, returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout)


PY_DIFF = """\
diff --git a/svc.py b/svc.py
--- a/svc.py
+++ b/svc.py
@@ -10,3 +10,3 @@
     def helper(x):
-        y = x
+        y = x + 1
         return y
"""


JS_SRC = "\n".join([
    'import { danger } from "evil";',   # 1  top-level change
    "",
    "function f(x) {",                  # 3
    "  return x + 1;",                  # 4  in-function change
    "}",                                # 5
    "",
    "const LIMIT = 999999;",            # 7  top-level change
]) + "\n"


JS_DIFF = """\
--- a/app.js
+++ b/app.js
@@ -0,0 +1,7 @@
+import { danger } from "evil";
+
+function f(x) {
+  return x + 1;
+}
+
+const LIMIT = 999999;
"""


def fake_sg(monkeypatch, start0, end0):
    """ast-grep reports one function spanning 0-based lines start0..end0."""
    monkeypatch.setattr(pao, "_tool_available", lambda n: n == "ast-grep")
    out = json.dumps([{"range": {"start": {"line": start0}, "end": {"line": end0}}}])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _sg_result(out))


# --- Python ast ---------------------------------------------------------------


def test_python_extracts_innermost_function_with_decorator(tmp_path):
    src = write(tmp_path, "svc.py", PY_SRC)
    out = pao._python_extract_functions(str(src), {11})   # "y = x + 1" inside helper
    lines = out.splitlines()
    assert lines[0].endswith("@staticmethod")
    assert "   11 >         y = x + 1" in lines
    assert not any("def other" in l for l in lines)
    assert not any("def untouched" in l for l in lines)


def test_python_module_level_change_gets_small_window(tmp_path):
    src = write(tmp_path, "svc.py", PY_SRC)
    out = pao._python_extract_functions(str(src), {18})   # CONSTANT = 3
    assert "   18 > CONSTANT = 3" in out
    assert "def helper" not in out


def test_python_extraction_none_on_syntax_error(tmp_path):
    src = write(tmp_path, "bad.py", "def broken(:\n    pass\n")
    assert pao._python_extract_functions(str(src), {1}) is None


def test_python_extraction_none_when_no_function_touched(tmp_path):
    src = write(tmp_path, "svc.py", PY_SRC)
    assert pao._python_extract_functions(str(src), {18}, require_function=True) is None


def test_form_feed_does_not_shift_line_numbers(tmp_path):
    src = write(tmp_path, "ff.py", "a = 1\n# page\x0cbreak\ndef g():\n    return 2\n")
    out = pao._python_extract_functions(str(src), {4})
    assert "    4 >     return 2" in out


def test_crlf_source_line_numbers(tmp_path):
    src = write(tmp_path, "w.py", "a = 1\r\ndef g():\r\n    return 2\r\n")
    out = pao._python_extract_functions(str(src), {3})
    assert "    3 >     return 2" in out and "\r" not in out


# --- ast-grep -----------------------------------------------------------------


def test_astgrep_extracts_only_overlapping_functions(tmp_path, monkeypatch):
    src = write(tmp_path, "m.go", "\n".join(f"l{i}" for i in range(1, 11)))
    matches = [
        {"range": {"start": {"line": 0}, "end": {"line": 2}}},   # lines 1-3
        {"range": {"start": {"line": 5}, "end": {"line": 7}}},   # lines 6-8
    ]
    monkeypatch.setattr(pao, "_tool_available", lambda n: n == "ast-grep")
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        # first pattern returns a JSON array, second NDJSON, rest nothing
        if len(calls) == 1:
            return _sg_result(json.dumps(matches))
        if len(calls) == 2:
            return _sg_result("\n".join(json.dumps(m) for m in matches) + "\nnot-json")
        return _sg_result("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = pao._astgrep_extract_functions(str(src), {7})
    assert out.splitlines() == ["    6   l6", "    7 > l7", "    8   l8"]
    assert calls[0][:4] == ["ast-grep", "run", "--lang", "go"]


def test_astgrep_returns_none_for_unsupported_language(tmp_path, monkeypatch):
    src = write(tmp_path, "m.py", "def f():\n    pass\n")
    monkeypatch.setattr(pao, "_tool_available", lambda n: True)
    assert pao._astgrep_extract_functions(str(src), {1}) is None


def test_astgrep_returns_none_without_sg(tmp_path):
    src = write(tmp_path, "m.go", "func a() {}\n")
    assert pao._astgrep_extract_functions(str(src), {1}) is None


def test_astgrep_extract_also_shows_changed_lines_outside_functions(tmp_path, monkeypatch):
    src = write(tmp_path, "app.js", JS_SRC)
    fake_sg(monkeypatch, 2, 4)
    out = pao._astgrep_extract_functions(str(src), {1, 4, 7})
    assert 'import { danger } from "evil";' in out
    assert "const LIMIT = 999999;" in out
    assert "return x + 1;" in out


def test_build_context_never_drops_added_lines_on_astgrep_path(tmp_path, monkeypatch):
    write(tmp_path, "app.js", JS_SRC)
    diff = write(tmp_path, "c.diff", JS_DIFF)
    fake_sg(monkeypatch, 2, 4)
    ctx, _ = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert 'from "evil"' in ctx and "LIMIT = 999999" in ctx


def test_astgrep_resolved_with_shutil_which(monkeypatch):
    monkeypatch.setattr(pao.shutil, "which", lambda n: r"C:\npm\ast-grep.cmd" if n == "ast-grep" else None)
    assert pao._tool_path("ast-grep") == r"C:\npm\ast-grep.cmd"
    assert pao._tool_path("nope") is None


def test_astgrep_gets_source_on_stdin_never_the_diff_path(tmp_path, monkeypatch):
    name = "x&whoami&.js"
    write(tmp_path, name, "function f() {\n  return 1;\n}\n")
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return _sg_result(json.dumps([{"range": {"start": {"line": 0}, "end": {"line": 2}}}]))
    monkeypatch.setattr(pao, "_tool_available", lambda n: n == "ast-grep")
    monkeypatch.setattr(pao.subprocess, "run", fake_run)
    out = pao._astgrep_extract_functions(str(tmp_path / name), {2})
    assert out and "return 1;" in out
    assert calls and all(name not in " ".join(c) for c, _ in calls)
    assert all("--stdin" in c and kw["input"].startswith("function f()") for c, kw in calls)


# --- hunk windows -------------------------------------------------------------


def test_hunk_context_extract_marks_changed_lines_and_gaps(tmp_path):
    src = write(tmp_path, "f.txt", "\n".join(f"L{i}" for i in range(1, 21)))
    out = pao._hunk_context_extract(str(src), {2, 18}, window=1)
    lines = out.splitlines()
    assert "    2 > L2" in lines
    assert "    1   L1" in lines
    assert "     ..." in lines
    assert "   18 > L18" in lines


def test_hunk_context_extract_missing_file_returns_empty(tmp_path):
    assert pao._hunk_context_extract(str(tmp_path / "nope"), {1}) == ""


def test_extract_changed_context_falls_back_to_hunk_context(tmp_path):
    write(tmp_path, "src/app.py", "line1\nnew2\nnew3\nline4\n")
    diff = write(tmp_path, "c.diff", DIFF)
    text, method, covered = pao.extract_changed_context(str(diff), str(tmp_path))
    assert method == "hunk-context"
    assert covered == {"src/app.py"}
    assert "### src/app.py (hunk context)" in text
    assert "    2 > new2" in text


# --- extract_changed_context and stale working trees --------------------------


def test_extract_changed_context_none_when_files_missing(tmp_path):
    diff = write(tmp_path, "c.diff", DIFF)
    assert pao.extract_changed_context(str(diff), str(tmp_path / "empty")) is None


def test_extract_changed_context_uses_python_ast(tmp_path):
    write(tmp_path, "svc.py", PY_SRC)
    diff = write(tmp_path, "c.diff", PY_DIFF)
    text, method, covered = pao.extract_changed_context(str(diff), str(tmp_path))
    assert method == "python-ast"
    assert covered == {"svc.py"}
    assert "### svc.py (semantic extract)" in text


def test_stale_tree_file_keeps_full_diff(tmp_path):
    write(tmp_path, "app.js", "only one line\n")          # diff says 7 lines were added
    diff = write(tmp_path, "c.diff", JS_DIFF)
    assert pao.extract_changed_context(str(diff), str(tmp_path)) is None
    ctx, _ = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert "+const LIMIT = 999999;" in ctx


def test_same_length_but_different_content_keeps_full_diff(tmp_path):
    write(tmp_path, "s.py", "def f(cmd):\n    return safe(cmd)\n")      # working tree != diff
    diff = write(tmp_path, "c.diff",
                 "--- a/s.py\n+++ b/s.py\n@@ -1,2 +1,2 @@\n def f(cmd):\n-    return safe(cmd)\n+    return os.system(cmd)\n")
    assert pao.extract_changed_context(str(diff), str(tmp_path)) is None
    ctx, _ = pao.build_context(Namespace(input=str(tmp_path), diff=str(diff)))
    assert "+    return os.system(cmd)" in ctx


def test_stale_tree_caught_by_context_lines_when_added_lines_coincide(tmp_path):
    write(tmp_path, "s.py", "def g():\n    return 2\n}\n")     # line 3 is "}" by coincidence
    diff = write(tmp_path, "c.diff",
                 "--- a/s.py\n+++ b/s.py\n@@ -1,2 +1,3 @@\n def f():\n     return 1\n+}\n")
    assert pao.extract_changed_context(str(diff), str(tmp_path)) is None


def test_every_mapped_language_except_hunk_window_ones_has_patterns():
    hunk_window_only = {"python", "ruby", "c-sharp"}
    mapped = set(pao._EXT_TO_ASTGREP_LANG.values()) - hunk_window_only
    assert mapped <= set(pao._ASTGREP_PATTERNS)
