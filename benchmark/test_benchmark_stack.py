import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import benchmark_stack as bs  # noqa: E402


def write_tasks(tmp_path, tasks):
    p = tmp_path / "tasks.json"
    p.write_text(json.dumps(tasks), encoding="utf-8")
    return str(p)


def user_args(tmp_path):
    s, c = user_files(tmp_path)
    return ["--user-settings", str(s), "--user-config", str(c),
            "--plugins-dir", str(tmp_path / "no-plugins")]


def reply(input_tokens=1000, output_tokens=200, cost=0.05, is_error=False):
    return json.dumps({"type": "result", "is_error": is_error, "result": "done",
                       "total_cost_usd": cost, "num_turns": 3, "duration_ms": 1200,
                       "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}})


# --- tasks file ---------------------------------------------------------------

def test_load_tasks_validates_entries(tmp_path):
    with pytest.raises(ValueError, match="'name' and 'prompt'"):
        bs.load_tasks(write_tasks(tmp_path, [{"name": "x"}]))
    with pytest.raises(ValueError, match="non-empty"):
        bs.load_tasks(write_tasks(tmp_path, []))
    with pytest.raises(ValueError, match="not a directory"):
        bs.load_tasks(write_tasks(tmp_path, [{"name": "x", "prompt": "p", "cwd": str(tmp_path / "no")}]))


def test_example_tasks_file_loads():
    tasks = bs.load_tasks(str(Path(__file__).parent / "tasks.example.json"))
    assert len(tasks) == 3


# --- configs: same user config in both, baseline minus the stack -----------

USER_SETTINGS = {
    "permissions": {"allow": ["Bash(git *)"]},
    "env": {"HTTPS_PROXY": "http://proxy"},
    "model": "claude-sonnet-5-5",
    "hooks": {
        "SessionStart": [{"hooks": [{"type": "command", "command": "node caveman-activate.js"},
                                    {"type": "command", "command": "mimir brief show"}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "node context-mode/hook.mjs"}]}],
    },
    "enabledPlugins": {"context-mode@context-mode": True, "superpowers@x": True},
    "statusLine": {"type": "command", "command": "pwsh caveman-statusline.ps1"},
}


def test_strip_stack_settings_keeps_everything_else():
    out = bs.strip_stack_settings(USER_SETTINGS)
    assert out["permissions"] == USER_SETTINGS["permissions"]
    assert out["env"] == USER_SETTINGS["env"] and out["model"] == "claude-sonnet-5-5"
    assert out["hooks"] == {"SessionStart": [{"hooks": [{"type": "command", "command": "mimir brief show"}]}]}
    assert out["enabledPlugins"] == {"context-mode@context-mode": False, "superpowers@x": True}
    assert "statusLine" not in out
    assert USER_SETTINGS["enabledPlugins"]["context-mode@context-mode"] is True   # input untouched


def user_files(tmp_path, settings=USER_SETTINGS, servers=None):
    s = tmp_path / "settings.json"
    s.write_text(json.dumps(settings), encoding="utf-8")
    c = tmp_path / "claude.json"
    c.write_text(json.dumps({"oauthAccount": {"x": 1},
                             "mcpServers": servers or {"sigmap": {}, "mimir": {}, "context-mode": {}}}),
                 encoding="utf-8")
    return s, c


def test_prepare_configs_is_symmetric_except_the_stack(tmp_path):
    s, c = user_files(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    args = bs.prepare_configs(s, c, work)
    for name in bs.CONFIGS:
        a = args[name]
        assert a[:2] == ["--setting-sources", "project,local"] and "--strict-mcp-config" in a
    def mcp(name):
        return json.loads(Path(args[name][args[name].index("--mcp-config") + 1]).read_text())["mcpServers"]
    assert set(mcp("stack")) == {"sigmap", "mimir", "context-mode"}
    assert set(mcp("baseline")) == {"mimir"}
    stack_settings = json.loads(Path(args["stack"][args["stack"].index("--settings") + 1]).read_text())
    assert stack_settings == USER_SETTINGS
    assert "oauthAccount" not in json.dumps(mcp("stack"))      # only mcpServers is copied


def test_prepare_configs_without_user_files(tmp_path):
    args = bs.prepare_configs(tmp_path / "none.json", tmp_path / "none2.json", tmp_path)
    assert set(args) == set(bs.CONFIGS)


def test_build_command_appends_config_and_model():
    cmd = bs.build_command(bs.Task("t", "do it"), ["--settings", "x.json"], "claude-sonnet-5-5")
    assert cmd[:3] == ["claude", "-p", "do it"]
    assert "--output-format" in cmd and "json" in cmd
    assert cmd[-4:] == ["--settings", "x.json", "--model", "claude-sonnet-5-5"]


# --- parsing ----------------------------------------------------------------------

def test_parse_result_reads_usage_and_cost():
    r = bs.parse_result("t", "stack", 0, reply(1000, 200, 0.05), "")
    assert r.ok and r.cost_usd == 0.05 and r.turns == 3 and r.total_tokens == 1200


def test_parse_result_flags_errors_and_garbage():
    assert not bs.parse_result("t", "stack", 0, reply(is_error=True), "").ok
    bad = bs.parse_result("t", "stack", 1, "not json", "auth failed")
    assert not bad.ok and "auth failed" in bad.error
    assert not bs.parse_result("t", "stack", 0, "[1]", "").ok


# --- run + summary -------------------------------------------------------------

def fake_runner(per_config):
    calls = []

    def run(cmd, cwd):
        calls.append(cmd)
        config = "baseline" if any("baseline.settings" in c for c in cmd) else "stack"
        return 0, per_config[config], ""
    run.calls = calls
    return run


def test_main_runs_both_configs_and_reports_savings(tmp_path, capsys):
    runner = fake_runner({"baseline": reply(4000, 1000, 0.20), "stack": reply(1500, 500, 0.08)})
    out = tmp_path / "r.json"
    code = bs.main(["--tasks", write_tasks(tmp_path, [{"name": "a", "prompt": "p"}]),
                    "--repeat", "2", "--run", "--out", str(out), *user_args(tmp_path)], runner=runner)
    assert code == 0
    assert len(runner.calls) == 4
    printed = capsys.readouterr().out
    assert "60.0% tokens, 60.0% cost saved" in printed
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["summary"]["total"]["baseline"]["tokens"] == 5000
    assert len(saved["runs"]) == 4


def test_failed_run_excluded_and_exit_code_2(tmp_path, capsys):
    runner = fake_runner({"baseline": reply(4000, 1000, 0.2), "stack": reply(is_error=True)})
    code = bs.main(["--tasks", write_tasks(tmp_path, [{"name": "a", "prompt": "p"}]), "--run",
                    *user_args(tmp_path)], runner=runner)
    assert code == 2
    summary = bs.summarize([bs.parse_result("a", "stack", 0, reply(is_error=True), "")])
    assert summary["tasks"]["a"]["stack"]["tokens"] is None
    assert "tokens_saved_pct" not in summary["total"]


def test_runner_exception_becomes_failed_result():
    def boom(cmd, cwd):
        raise subprocess.TimeoutExpired(cmd, 1)
    results = bs.run_all([bs.Task("a", "p")], {"stack": [], "baseline": []}, 1, None, boom,
                         lambda m: None)
    assert [r.ok for r in results] == [False, False]
    assert "TimeoutExpired" in results[0].error


# --- dry run is the default ----------------------------------------------------

def test_dry_run_prints_commands_and_never_calls_runner(tmp_path, capsys):
    def never(cmd, cwd):
        raise AssertionError("runner must not be called in a dry run")
    code = bs.main(["--tasks", write_tasks(tmp_path, [{"name": "a", "prompt": "p"}]),
                    *user_args(tmp_path)], runner=never)
    out = capsys.readouterr().out
    assert code == 0
    assert "Dry run: 2 billed" in out and "--strict-mcp-config" in out
    assert not list(Path(tempfile.gettempdir()).glob("bench-stack-*/baseline.settings.json"))


def test_unreadable_user_config_exits_1(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("[1]", encoding="utf-8")
    code = bs.main(["--tasks", write_tasks(tmp_path, [{"name": "a", "prompt": "p"}]),
                    "--user-settings", str(bad), "--user-config", str(bad)])
    assert code == 1


def test_bad_tasks_file_exits_1(tmp_path, capsys):
    assert bs.main(["--tasks", str(tmp_path / "missing.json")]) == 1


def test_repeat_must_be_positive(tmp_path):
    with pytest.raises(SystemExit):
        bs.parse_args(["--tasks", "x", "--repeat", "0"])


# --- second review -------------------------------------------------------------

def fake_plugin(tmp_path, key="context-mode@context-mode"):
    plugins = tmp_path / "plugins"
    root = plugins / "cache" / "cm"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(
        {"name": "context-mode", "mcpServers": {"context-mode": {
            "command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/start.mjs"]}}}), encoding="utf-8")
    (plugins / "installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {key: [{"scope": "user", "installPath": str(root)}]}}), encoding="utf-8")
    return plugins, root


def test_stack_config_gets_the_plugin_mcp_server_baseline_does_not(tmp_path):
    plugins, root = fake_plugin(tmp_path)
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"enabledPlugins": {"context-mode@context-mode": True}}), encoding="utf-8")
    c = tmp_path / "claude.json"
    c.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    bs.prepare_configs(s, c, work, plugins)
    stack = json.loads((work / "stack.mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    base = json.loads((work / "baseline.mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    name = "plugin_context-mode_context-mode"
    assert stack[name]["args"] == [f"{root.as_posix()}/start.mjs"]
    assert set(stack) == {name, "other"} and set(base) == {"other"}


def test_disabled_or_missing_plugin_adds_nothing(tmp_path):
    plugins, _ = fake_plugin(tmp_path)
    assert bs.stack_plugin_mcp_servers({"enabledPlugins": {"context-mode@context-mode": False}}, plugins) == {}
    assert bs.stack_plugin_mcp_servers({"enabledPlugins": {"caveman@caveman": True}}, plugins) == {}
    assert bs.stack_plugin_mcp_servers({"enabledPlugins": {"context-mode@context-mode": True}}, None) == {}


def test_strip_keeps_hook_entries_it_does_not_understand():
    settings = {"hooks": {"Stop": ["odd", {"matcher": "x"}, {"hooks": ["str", {"command": "caveman-x"}]}]}}
    out = bs.strip_stack_settings(settings)
    assert out["hooks"]["Stop"] == ["odd", {"matcher": "x"}, {"hooks": ["str"]}]


def test_config_dir_keeps_the_copies(tmp_path, capsys):
    keep = tmp_path / "keep"
    rc = bs.main(["--tasks", write_tasks(tmp_path, [{"name": "t", "prompt": "p"}]),
                  "--config-dir", str(keep)] + user_args(tmp_path))
    assert rc == 0
    assert (keep / "stack.settings.json").is_file() and (keep / "baseline.mcp.json").is_file()
    assert "kept in --config-dir" in capsys.readouterr().out


def test_plugin_lookup_survives_odd_installed_plugins(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "installed_plugins.json").write_text('{"plugins": ["not", "a", "dict"]}', encoding="utf-8")
    assert bs.stack_plugin_mcp_servers({"enabledPlugins": {"context-mode@context-mode": True}}, plugins) == {}


def test_dry_run_names_the_added_plugin_servers(tmp_path, capsys):
    plugins, _ = fake_plugin(tmp_path)
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"enabledPlugins": {"context-mode@context-mode": True}}), encoding="utf-8")
    rc = bs.main(["--tasks", write_tasks(tmp_path, [{"name": "t", "prompt": "p"}]),
                  "--user-settings", str(s), "--user-config", str(tmp_path / "none.json"),
                  "--plugins-dir", str(plugins)])
    assert rc == 0
    assert "plugin_context-mode_context-mode" in capsys.readouterr().out
