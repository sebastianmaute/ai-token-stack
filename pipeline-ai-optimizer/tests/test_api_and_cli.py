"""Model routing, settings, Claude call, CI output and the CLI entry point."""
import json
from types import SimpleNamespace

import httpx2 as httpx
import pytest

import anthropic
import pipeline_ai_optimizer as pao

from conftest import FakeClient, make_message


# --- models / routing --------------------------------------------------------

def test_models_are_current_generation():
    assert pao._MODEL_HAIKU == "claude-haiku-5-5"
    assert pao._MODEL_SONNET == "claude-sonnet-5-5"
    assert pao._MODEL_OPUS == "claude-opus-5-5"


@pytest.mark.parametrize("task,tokens,expected", [
    ("user_story", 50_000, "claude-haiku-5-5"),
    ("code_review", 2_999, "claude-haiku-5-5"),
    ("code_review", 3_000, "claude-sonnet-5-5"),
    ("code_review", 19_999, "claude-sonnet-5-5"),
    ("code_review", 20_000, "claude-opus-5-5"),
])
def test_select_model_auto(task, tokens, expected):
    assert pao._select_model(task, tokens, "auto") == expected


def test_select_model_explicit_passthrough():
    assert pao._select_model("code_review", 10, "claude-opus-4-8") == "claude-opus-4-8"


# --- settings ----------------------------------------------------------------

def test_read_settings_defaults():
    assert pao.read_settings({}) == (16000, "high")


def test_read_settings_overrides():
    assert pao.read_settings({"MAX_TOKENS": "4096", "EFFORT_LEVEL": "XHIGH"}) == (4096, "xhigh")


@pytest.mark.parametrize("env", [
    {"MAX_TOKENS": "lots"},
    {"MAX_TOKENS": "0"},
    {"MAX_TOKENS": "200000"},
    {"EFFORT_LEVEL": "extreme"},
])
def test_read_settings_rejects_invalid(env):
    with pytest.raises(ValueError):
        pao.read_settings(env)


# --- caveman rules -----------------------------------------------------------

def test_caveman_rules_loaded_from_skill_file(tmp_path):
    skill = tmp_path / "caveman" / "skills" / "caveman" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Caveman\n## Rules\n- Drop filler words\n- Drop articles\n## Other\nx",
                     encoding="utf-8")
    rules = pao._load_caveman_rules(tmp_path)
    assert rules.startswith("RESPONSE COMPRESSION RULES")
    assert "Drop filler words" in rules and "## Other" not in rules


def test_caveman_rules_builtin_when_absent(tmp_path):
    assert pao._load_caveman_rules(tmp_path) is pao._CAVEMAN_RULES_BUILTIN


# --- call_claude -------------------------------------------------------------

def test_call_claude_opus_uses_server_side_fallback():
    client = FakeClient(make_message('{"summary": "ok"}'))
    reply = pao.call_claude("code_review", "ctx", "focus on auth", "claude-opus-5-5",
                            client=client, max_tokens=1000, effort="high")
    assert reply.text == '{"summary": "ok"}'
    assert reply.stop_reason == "end_turn"
    call = client.beta.messages.calls[0]
    assert client.messages.calls == []
    assert call["fallbacks"] == "default"
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_config"] == {"effort": "high"}
    assert call["max_tokens"] == 1000
    assert call["messages"][0]["content"] == "focus on auth\n\nctx"
    assert "expert code reviewer" in call["system"]


def test_call_claude_haiku_uses_plain_endpoint_without_fallbacks():
    client = FakeClient(make_message("hi", model="claude-haiku-5-5"))
    pao.call_claude("user_story", "ctx", model="claude-haiku-5-5",
                    client=client, max_tokens=100, effort="low")
    assert client.beta.messages.calls == []
    call = client.messages.calls[0]
    assert "fallbacks" not in call and "betas" not in call
    assert call["messages"][0]["content"] == "ctx"


def test_call_claude_reports_refusal_and_served_model():
    client = FakeClient(make_message("", stop_reason="refusal", category="cyber",
                                     model="claude-opus-4-8"))
    reply = pao.call_claude("generic", "ctx", model="claude-opus-5-5", client=client,
                            max_tokens=100, effort="high")
    assert reply.stop_reason == "refusal"
    assert reply.refusal_category == "cyber"
    assert reply.model == "claude-opus-4-8"


# --- CI output ---------------------------------------------------------------

def test_github_annotations_escape_data_and_properties(capsys):
    pao.emit_github_annotations({"issues": [
        {"severity": "critical", "file": "a,b:c.py", "line": 3,
         "problem": "100% broken\nsecond line", "fix": "patch"},
        {"severity": "major", "problem": "no file"},
        {"severity": "minor", "file": "x.py", "line": "", "problem": "p"},
    ]})
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "::error file=a%2Cb%3Ac.py,line=3::100%25 broken%0Asecond line — Fix: patch"
    assert out[1] == "::warning::no file"
    assert out[2] == "::notice file=x.py::p"


def test_jenkins_summary_lists_critical(capsys):
    pao.emit_jenkins_summary({"approved": False, "summary": "bad", "issues": [
        {"severity": "critical", "file": "a.py", "line": 1, "problem": "sql injection"},
        {"severity": "minor", "problem": "nit"},
    ]})
    out = capsys.readouterr().out
    assert "CODE REVIEW: REJECTED" in out
    assert "Issues: 2 total, 1 critical" in out
    assert "[a.py:1] sql injection" in out


def test_parse_json_reply_extracts_embedded_object():
    assert pao.parse_json_reply('Here:\n{"issues": []} trailing') == {"issues": []}
    assert pao.parse_json_reply("no json") == {}
    assert pao.parse_json_reply("{broken") == {}
    assert pao.parse_json_reply("[1, 2]") == {}


# --- main --------------------------------------------------------------------

REVIEW = {"summary": "s", "approved": False,
          "issues": [{"severity": "critical", "file": "a.py", "line": 1,
                      "problem": "p", "fix": "f"}]}


@pytest.fixture
def run_main(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    story = tmp_path / "in.md"
    story.write_text("content", encoding="utf-8")

    def _run(reply, *extra):
        calls = []

        def fake_call(task, context, extra_instruction="", model=pao._MODEL_OPUS, **kw):
            calls.append({"task": task, "model": model, **kw})
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr(pao, "call_claude", fake_call)
        code = pao.main(["--input", str(story), *extra])
        return code, calls

    return _run


def _reply(payload, stop_reason="end_turn", model="claude-opus-5-5"):
    text = json.dumps(payload) if isinstance(payload, dict) else payload
    return pao.ClaudeReply(text=text, stop_reason=stop_reason, model=model)


def test_main_writes_output_and_fails_on_critical(run_main, tmp_path):
    out = tmp_path / "result.json"
    code, calls = run_main(_reply(REVIEW), "--output", str(out), "--fail-on-critical")
    assert code == 1
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["summary"] == "s"
    assert result["model"] == "claude-opus-5-5"
    assert result["stats"]["method"] == "raw"
    assert calls[0]["max_tokens"] == 16000 and calls[0]["effort"] == "high"


def test_main_passes_without_fail_flag(run_main, capsys):
    code, _ = run_main(_reply(REVIEW))
    assert code == 0
    assert json.loads(capsys.readouterr().out)["approved"] is False


def test_main_github_mode_writes_step_summary(run_main, tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code, _ = run_main(_reply(REVIEW), "--ci", "github")
    assert code == 0
    assert "::error file=a.py,line=1::p — Fix: f" in capsys.readouterr().out
    text = summary.read_text(encoding="utf-8")
    assert "## Claude Code Review" in text and "**Issues:** 1" in text


def test_main_auto_model_routes_small_input_to_haiku(run_main):
    _, calls = run_main(_reply({"summary": "x"}), "--model", "auto")
    assert calls[0]["model"] == "claude-haiku-5-5"


def test_main_refusal_exits_with_api_failure_and_records_error(run_main, tmp_path):
    out = tmp_path / "r.json"
    reply = pao.ClaudeReply(text="", stop_reason="refusal", model="claude-opus-5-5",
                            refusal_category="cyber")
    code, _ = run_main(reply, "--output", str(out))
    assert code == pao.EXIT_API_FAILURE
    assert "refused" in json.loads(out.read_text(encoding="utf-8"))["error"]


def test_main_max_tokens_stop_is_flagged(run_main, capsys):
    code, _ = run_main(_reply('{"summary": "partial"', stop_reason="max_tokens"))
    captured = capsys.readouterr()
    assert code == 0
    assert json.loads(captured.out)["stats"]["output_truncated"] is True
    assert "MAX_TOKENS" in captured.err


def test_main_api_error_exits_cleanly(run_main, capsys):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.APIConnectionError(request=request)
    code, _ = run_main(err)
    assert code == pao.EXIT_API_FAILURE
    assert "ERROR" in capsys.readouterr().err


def test_main_rejects_bad_settings(run_main, monkeypatch, capsys):
    monkeypatch.setenv("EFFORT_LEVEL", "extreme")
    code, calls = run_main(_reply(REVIEW))
    assert code == 1 and calls == []
    assert "EFFORT_LEVEL" in capsys.readouterr().err


def test_main_requires_api_key(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert pao.main(["--input", str(tmp_path)]) == 1
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


# --- console encoding (Windows agents default to cp1252) ---------------------

def test_help_text_is_ascii(capsys):
    with pytest.raises(SystemExit):
        pao.parse_args(["--help"])
    capsys.readouterr().out.encode("ascii")


def test_utf8_streams_reconfigures_stdout_and_stderr(monkeypatch):
    calls = []

    class Stream:
        def __init__(self, name):
            self.name = name

        def reconfigure(self, **kw):
            calls.append((self.name, kw))

    monkeypatch.setattr(pao.sys, "stdout", Stream("out"))
    monkeypatch.setattr(pao.sys, "stderr", Stream("err"))
    pao.use_utf8_console()
    assert calls == [("out", {"encoding": "utf-8", "errors": "replace"}),
                     ("err", {"encoding": "utf-8", "errors": "replace"})]


def test_utf8_streams_tolerates_streams_without_reconfigure(monkeypatch):
    monkeypatch.setattr(pao.sys, "stdout", object())
    pao.use_utf8_console()


# --- review findings: malformed / unreadable replies -------------------------

def test_parse_json_reply_skips_braces_in_prose():
    text = 'Use `{x}` then:\n```json\n{"summary": "real", "issues": []}\n```'
    assert pao.parse_json_reply(text) == {"summary": "real", "issues": []}


def test_parse_json_reply_prefers_json_fence():
    text = ('{"summary": "first", "issues": [], "approved": true, "positives": []}\n'
            '```json\n{"summary": "fenced", "issues": []}\n```')
    assert pao.parse_json_reply(text)["summary"] == "fenced"


@pytest.mark.parametrize("issues", ["none", None, ["x", {"severity": "critical", "problem": "p"}], 5])
def test_main_tolerates_malformed_issues(run_main, tmp_path, issues):
    out = tmp_path / "r.json"
    code, _ = run_main(_reply({"summary": "s", "issues": issues}), "--output", str(out),
                       "--ci", "github")
    result = json.loads(out.read_text(encoding="utf-8"))
    assert all(isinstance(i, dict) for i in result["issues"])
    assert code == pao.EXIT_OK


def test_main_writes_result_even_if_ci_output_fails(run_main, tmp_path, monkeypatch):
    out = tmp_path / "r.json"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "missing-dir" / "s.md"))
    code, _ = run_main(_reply(REVIEW), "--output", str(out), "--ci", "github")
    assert out.exists()
    assert code == 0


def test_main_fail_on_critical_fails_when_review_truncated(run_main, tmp_path):
    out = tmp_path / "r.json"
    code, _ = run_main(_reply('{"summary": "partial", "issues": [', stop_reason="max_tokens"),
                       "--output", str(out), "--fail-on-critical")
    assert code == pao.EXIT_API_FAILURE
    assert "truncated" in json.loads(out.read_text(encoding="utf-8"))["error"]


def test_main_fail_on_critical_fails_when_no_review_json(run_main):
    code, _ = run_main(_reply("I could not review this."), "--fail-on-critical")
    assert code == pao.EXIT_API_FAILURE


def test_main_unreadable_review_without_gate_still_exits_ok(run_main):
    code, _ = run_main(_reply("I could not review this."))
    assert code == pao.EXIT_OK


def test_main_records_stop_reason(run_main, capsys):
    run_main(_reply(REVIEW))
    assert json.loads(capsys.readouterr().out)["stats"]["stop_reason"] == "end_turn"


def test_main_rejects_missing_input(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert pao.main(["--input", str(tmp_path / "nope")]) == pao.EXIT_FAILURE
    assert "--input" in capsys.readouterr().err


def test_main_rejects_missing_diff(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert pao.main(["--input", str(tmp_path), "--diff", str(tmp_path / "x.diff")]) == pao.EXIT_FAILURE
    assert "--diff" in capsys.readouterr().err


def test_main_rejects_output_in_missing_directory(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    out = tmp_path / "no-such-dir" / "result.json"
    assert pao.main(["--input", str(tmp_path), "--output", str(out)]) == pao.EXIT_FAILURE
    assert "--output directory" in capsys.readouterr().err


def test_main_rejects_output_that_is_a_directory(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert pao.main(["--input", str(tmp_path), "--output", str(tmp_path)]) == pao.EXIT_FAILURE
    assert "not a directory" in capsys.readouterr().err


def test_normalize_review_leaves_non_string_severity_alone():
    out = pao.normalize_review({"issues": [{"severity": None}, {"severity": ["Critical"]}, {"problem": "p"}]})
    assert out["issues"] == [{"severity": None}, {"severity": ["Critical"]}, {"problem": "p"}]


@pytest.mark.parametrize("severity", [None, ["Critical"], {"level": "critical"}, 1, "blocker", "critical!", ""])
def test_gate_fails_on_unknown_severity(run_main, severity):
    review = {"summary": "s", "approved": True, "issues": [{"severity": severity, "problem": "p"}]}
    code, _ = run_main(_reply(review), "--fail-on-critical")
    assert code == pao.EXIT_API_FAILURE


@pytest.mark.parametrize("suffix", ["/", "\\"])
def test_main_rejects_output_with_trailing_separator(monkeypatch, tmp_path, capsys, suffix):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    out = str(tmp_path / "no-such-dir") + suffix
    assert pao.main(["--input", str(tmp_path), "--output", out]) == pao.EXIT_FAILURE
    assert "--output" in capsys.readouterr().err
    assert not (tmp_path / "no-such-dir").exists()


@pytest.mark.parametrize("severity", ["Critical", "CRITICAL", " critical "])
def test_gate_matches_critical_severity_in_any_case(run_main, tmp_path, severity):
    out = tmp_path / "result.json"
    review = {"summary": "s", "approved": False,
              "issues": [{"severity": severity, "file": "a.py", "line": 1, "problem": "p"}]}
    code, _ = run_main(_reply(review), "--output", str(out), "--fail-on-critical")
    assert code == pao.EXIT_FAILURE
    assert json.loads(out.read_text(encoding="utf-8"))["issues"][0]["severity"] == "critical"


def test_main_drops_error_key_written_by_claude(run_main, tmp_path):
    out = tmp_path / "result.json"
    code, _ = run_main(_reply({"summary": "s", "issues": [], "approved": True, "error": "none"}),
                       "--output", str(out), "--fail-on-critical")
    assert code == pao.EXIT_OK
    assert "error" not in json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("exc_factory,expected", [
    (lambda r, resp: anthropic.AuthenticationError("bad key", response=resp, body=None), "authentication"),
    (lambda r, resp: anthropic.NotFoundError("nope", response=resp, body=None), "not found"),
    (lambda r, resp: anthropic.RateLimitError("slow", response=resp, body=None), "rate limited"),
    (lambda r, resp: anthropic.InternalServerError("boom", response=resp, body=None), "API returned"),
    (lambda r, resp: anthropic.APIResponseValidationError(response=resp, body=None), "API error"),
])
def test_main_maps_api_errors(run_main, capsys, exc_factory, expected):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(500, request=request)
    code, _ = run_main(exc_factory(request, response))
    assert code == pao.EXIT_API_FAILURE
    assert expected in capsys.readouterr().err


def test_main_jenkins_mode_prints_summary(run_main, capsys):
    code, _ = run_main(_reply(REVIEW), "--ci", "jenkins")
    assert code == 0
    assert "CODE REVIEW: REJECTED" in capsys.readouterr().out


# --- API usage tracking --------------------------------------------------------

def test_call_claude_returns_api_usage():
    client = FakeClient(make_message("x", usage=SimpleNamespace(
        input_tokens=1500, output_tokens=420, cache_read_input_tokens=100,
        cache_creation_input_tokens=None)))
    reply = pao.call_claude("generic", "ctx", model="claude-opus-5-5", client=client,
                            max_tokens=100, effort="high")
    assert reply.usage == {"input_tokens": 1500, "output_tokens": 420,
                           "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0}


def test_call_claude_tolerates_missing_usage():
    client = FakeClient(make_message("x", usage=None))
    reply = pao.call_claude("generic", "ctx", model="claude-opus-5-5", client=client,
                            max_tokens=100, effort="high")
    assert reply.usage == {}


def test_main_records_usage_and_savings_estimate(run_main, capsys):
    usage = {"input_tokens": 1800, "output_tokens": 350,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    run_main(pao.ClaudeReply(text=json.dumps(REVIEW), stop_reason="end_turn",
                             model="claude-opus-5-5", usage=usage))
    captured = capsys.readouterr()
    stats = json.loads(captured.out)["stats"]
    assert stats["usage"] == usage
    assert {"baseline_tokens_est", "tokens_saved_est", "baseline_chars"} <= stats.keys()
    assert "API usage: 1,800 in / 350 out" in captured.err


def test_main_records_usage_on_refusal(run_main, tmp_path):
    out = tmp_path / "r.json"
    reply = pao.ClaudeReply(text="", stop_reason="refusal", model="claude-opus-5-5",
                            usage={"input_tokens": 10, "output_tokens": 0,
                                   "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0})
    run_main(reply, "--output", str(out))
    assert json.loads(out.read_text(encoding="utf-8"))["stats"]["usage"]["input_tokens"] == 10


# --- second review: pick the review object, fail closed, bounded scan ----------

def test_parse_json_reply_skips_quoted_config_fence_before_review():
    text = ('The PR changes:\n```json\n{"name": "pkg", "version": "1"}\n```\n'
            'Review:\n```json\n{"summary": "ok", "issues": []}\n```')
    assert pao.parse_json_reply(text) == {"summary": "ok", "issues": []}


def test_parse_json_reply_skips_unfenced_snippet_before_review():
    text = 'Config {"debug": true} is risky. {"summary": "s", "approved": false}'
    assert pao.parse_json_reply(text) == {"summary": "s", "approved": False}


def test_parse_json_reply_accepts_user_story_result():
    text = 'x {"invest_score": {"small": 3}} y'
    assert pao.parse_json_reply(text, task="user_story") == {"invest_score": {"small": 3}}
    assert pao.parse_json_reply(text, task="code_review") == {}


def test_parse_json_reply_ignores_objects_without_result_keys():
    assert pao.parse_json_reply('Config {"debug": true} only.') == {}


def test_parse_json_reply_truncated_review_does_not_leak_issue_dict():
    text = '{"summary": "s", "issues": [{"severity": "critical", "problem": "p"}, {"sev'
    assert pao.parse_json_reply(text) == {}


def test_parse_json_reply_is_fast_on_brace_heavy_text():
    import time
    text = "{" * 200_000 + ' {"summary": "late"}'
    start = time.perf_counter()
    pao.parse_json_reply(text)
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("issues,expected", [
    ("none", 2), (5, 2), (["critical: SQL injection"], 2), ([], 0),
])
def test_gate_treats_malformed_issues_as_unreadable(run_main, issues, expected, capsys):
    code, _ = run_main(_reply({"summary": "s", "issues": issues}), "--fail-on-critical")
    assert code == expected
    if expected:
        assert "malformed" in capsys.readouterr().err


def test_main_writes_result_before_ci_output(run_main, tmp_path, monkeypatch):
    out = tmp_path / "r.json"

    def boom(*a, **kw):
        raise RuntimeError("ci output failed")

    monkeypatch.setattr(pao, "emit_ci_output", boom)
    with pytest.raises(RuntimeError):
        run_main(_reply(REVIEW), "--output", str(out), "--ci", "github")
    assert json.loads(out.read_text(encoding="utf-8"))["summary"] == "s"


def test_main_api_failure_writes_error_result(run_main, tmp_path):
    out = tmp_path / "r.json"
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    code, _ = run_main(anthropic.APIConnectionError(request=request), "--output", str(out))
    result = json.loads(out.read_text(encoding="utf-8"))
    assert code == pao.EXIT_API_FAILURE
    assert "could not reach" in result["error"]
    assert "baseline_chars" in result["stats"]


# --- third review: per-task result keys, best object, gate needs issues -------

def test_parse_prefers_real_review_over_quoted_fixture():
    text = ('The test fixture {"summary": "ok", "issues": []} is fine. Review: '
            '{"summary": "bad", "approved": false, '
            '"issues": [{"severity": "critical", "problem": "p"}]}')
    assert pao.parse_json_reply(text)["summary"] == "bad"


def test_parse_generic_task_never_merges_json():
    assert pao.parse_json_reply('{"summary": "x", "issues": []}', task="generic") == {}


def test_parse_user_story_requires_story_keys():
    assert pao.parse_json_reply('{"summary": "x"}', task="user_story") == {}
    story = '{"summary": "x", "invest_score": {"small": 3}}'
    assert pao.parse_json_reply(story, task="user_story")["invest_score"] == {"small": 3}


def test_parse_code_review_requires_review_keys():
    assert pao.parse_json_reply('{"summary": "only prose summary"}') == {}


def test_parse_skips_large_non_result_object_without_exhausting_cap():
    lock = "{" + ", ".join(f'"pkg{i}": {{"version": "1.{i}"}}' for i in range(300)) + "}"
    text = f"Lockfile: {lock}\nReview: " + '{"summary": "s", "issues": []}'
    assert pao.parse_json_reply(text) == {"summary": "s", "issues": []}


def test_parse_finds_review_nested_in_wrapper_object():
    text = '{"review": {"summary": "s", "issues": []}}'
    assert pao.parse_json_reply(text) == {"summary": "s", "issues": []}


@pytest.mark.parametrize("payload", [{"summary": "s", "approved": True},
                                     {"summary": "s", "issues": None}])
def test_gate_requires_issues_list(run_main, payload):
    code, _ = run_main(_reply(payload), "--fail-on-critical")
    assert code == pao.EXIT_API_FAILURE


def test_gate_passes_clean_review(run_main):
    code, _ = run_main(_reply({"summary": "s", "approved": True, "issues": []}),
                       "--fail-on-critical")
    assert code == pao.EXIT_OK
