"""Token counting and the CLI's usage/savings output."""

import json
from types import SimpleNamespace

import pipeline_ai_optimizer as pao
from conftest import FakeClient, make_message


class _CountingMessages:
    def __init__(self, tokens=None, error=None):
        self.tokens, self.error, self.calls = tokens, error, []

    def count_tokens(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return SimpleNamespace(input_tokens=self.tokens)


class CountingClient(FakeClient):
    """FakeClient whose count_tokens returns 1 token per 4 chars of everything sent."""

    def __init__(self, message):
        super().__init__(message)
        self.count_calls = []
        self.messages.count_tokens = self._count

    def _count(self, **kw):
        self.count_calls.append(kw)
        sent = kw.get("system", "") + "".join(m["content"] for m in kw["messages"])
        return SimpleNamespace(input_tokens=len(sent) // 4)


def run(tmp_path, monkeypatch, *extra):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (tmp_path / "in.md").write_text("x" * 4000, encoding="utf-8")
    review = json.dumps({"summary": "s", "issues": [], "approved": True})
    client = CountingClient(make_message(review))
    monkeypatch.setattr(pao, "make_client", lambda: client)
    out = tmp_path / "r.json"
    code = pao.main(["--input", str(tmp_path / "in.md"), "--output", str(out), *extra])
    return code, client, json.loads(out.read_text(encoding="utf-8"))



# --- token counting -----------------------------------------------------------


def test_count_tokens_approximates():
    assert pao.count_tokens("a" * 40) == 10
    assert pao.count_tokens("") == 1


def test_count_context_tokens_uses_api():
    client = SimpleNamespace(messages=_CountingMessages(tokens=4321))
    assert pao.count_context_tokens("hello", "claude-opus-5-5", client) == (4321, "count_tokens-api")
    call = client.messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["messages"] == [{"role": "user", "content": "hello"}]


def test_count_context_tokens_falls_back_on_error():
    client = SimpleNamespace(messages=_CountingMessages(error=RuntimeError("down")))
    assert pao.count_context_tokens("a" * 40, "claude-opus-5-5", client) == (10, "approx(chars/4)")


def test_count_context_tokens_without_client_approximates():
    assert pao.count_context_tokens("a" * 40, "claude-opus-5-5", None) == (10, "approx(chars/4)")



# --- CLI output ---------------------------------------------------------------


def test_input_tokens_count_the_request_as_sent(tmp_path, monkeypatch):
    code, client, result = run(tmp_path, monkeypatch, "--instruction", "be brief")
    assert code == 0
    stats = result["stats"]
    assert stats["token_counter"] == "count_tokens-api"
    assert stats["input_tokens"] > stats["context_tokens"]          # system prompt included
    request_count = next(c for c in client.count_calls if "system" in c)
    sent = client.messages.calls[0] if client.messages.calls else client.beta.messages.calls[0]
    assert request_count["system"] == sent["system"]
    assert request_count["messages"] == sent["messages"]           # same user message, instruction included
    assert request_count["thinking"] == sent["thinking"]
    assert request_count["output_config"] == sent["output_config"]


def test_one_client_is_shared_by_counting_and_the_request(tmp_path, monkeypatch):
    made = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (tmp_path / "in.md").write_text("hello", encoding="utf-8")
    client = CountingClient(make_message(json.dumps({"issues": [], "approved": True})))

    def factory():
        made.append(client)
        return client
    monkeypatch.setattr(pao, "make_client", factory)
    assert pao.main(["--input", str(tmp_path / "in.md")]) == 0
    assert len(made) == 1
    assert client.count_calls and (client.messages.calls or client.beta.messages.calls)


def test_offline_counts_fall_back_to_estimates(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (tmp_path / "in.md").write_text("x" * 4000, encoding="utf-8")
    stats = pao._prepare(pao.parse_args(["--input", str(tmp_path / "in.md")]), None, "high")[1]
    assert stats["token_counter"] == "approx(chars/4)"
    assert stats["input_tokens"] > stats["context_tokens"] > 0


def test_request_count_failure_falls_back_and_marks_approx():
    calls = []

    def count_tokens(**kw):
        calls.append(kw)
        if "system" in kw:
            raise RuntimeError("down")
        return SimpleNamespace(input_tokens=7)
    client = SimpleNamespace(messages=SimpleNamespace(count_tokens=count_tokens))
    body = pao.request_body("code_review", "ctx", "", "high")
    tokens, counter = pao.count_request_tokens(body, "claude-opus-5-5", client)
    assert counter == "approx(chars/4)" and tokens > 1
