#!/usr/bin/env python3
"""
Benchmark the token stack: run the same tasks through `claude -p` with the
stack (a copy of your user settings, hooks, plugins and MCP servers) and
without it (the same copy minus the stack's plugins, hooks and MCP servers),
then compare the tokens and cost that Claude Code reports.

Real runs cost money, so the default is a dry run that only prints the
commands. Pass --run to execute them.

    python benchmark/benchmark_stack.py --tasks benchmark/tasks.example.json
    python benchmark/benchmark_stack.py --tasks my_tasks.json --repeat 3 --run --out results.json

Tasks file: a JSON list of {"name": ..., "prompt": ..., "cwd": optional dir}.
Run each task in a disposable checkout: the agent may edit files.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

CONFIGS = ("stack", "baseline")

# What the token stack adds to a user's Claude Code config. The baseline is the
# user's own config minus exactly these, so everything else (permissions, env,
# model, auth helper, unrelated plugins and MCP servers) is the same in both.
STACK_PLUGINS = ("context-mode", "caveman")
STACK_MCP_SERVERS = ("context-mode", "sigmap")
STACK_HOOK_RE = re.compile(r"caveman|context-mode", re.IGNORECASE)

DEFAULT_USER_SETTINGS = Path.home() / ".claude" / "settings.json"
DEFAULT_USER_CONFIG = Path.home() / ".claude.json"
DEFAULT_PLUGINS_DIR = Path.home() / ".claude" / "plugins"


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def strip_stack_settings(settings: dict) -> dict:
    """A copy of settings.json without the stack's hooks, plugins and statusline."""
    out = json.loads(json.dumps(settings))
    hooks = out.get("hooks")
    if isinstance(hooks, dict):
        for event, matchers in list(hooks.items()):
            kept = []
            for m in matchers if isinstance(matchers, list) else []:
                if not isinstance(m, dict) or not isinstance(m.get("hooks"), list):
                    kept.append(m)  # not a shape we understand: leave it alone
                    continue
                inner = [h for h in m["hooks"]
                         if not (isinstance(h, dict) and STACK_HOOK_RE.search(str(h.get("command", ""))))]
                if inner:
                    kept.append({**m, "hooks": inner})
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    plugins = out.get("enabledPlugins")
    if isinstance(plugins, dict):
        for key in plugins:
            if key.split("@")[0] in STACK_PLUGINS:
                plugins[key] = False
    status = out.get("statusLine")
    if isinstance(status, dict) and STACK_HOOK_RE.search(str(status.get("command", ""))):
        del out["statusLine"]
    return out


def user_mcp_servers(user_config: dict) -> dict:
    servers = user_config.get("mcpServers")
    return dict(servers) if isinstance(servers, dict) else {}


def _plugin_root(plugins_dir: Path, plugin_key: str) -> Optional[Path]:
    """Install path of an installed plugin ("name@marketplace"), or None."""
    installed = _read_json(plugins_dir / "installed_plugins.json")
    plugins = installed.get("plugins", installed)
    entries = plugins.get(plugin_key) if isinstance(plugins, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("installPath"):
            return Path(entry["installPath"])
    return None


def stack_plugin_mcp_servers(settings: dict, plugins_dir: Optional[Path]) -> dict:
    """MCP servers that the enabled stack plugins provide, named as Claude Code
    names plugin servers ("plugin_<plugin>_<server>"), so their tools keep the
    names the plugin's hooks point at (mcp__plugin_context-mode_context-mode__*).

    --strict-mcp-config presumably ignores every MCP source but --mcp-config,
    plugin servers included, so the stack config lists them itself. Unverified
    without a real session: check once with /mcp (see README) before trusting
    --run numbers. Only ${CLAUDE_PLUGIN_ROOT} is expanded."""
    if plugins_dir is None:
        return {}
    servers: dict = {}
    enabled = settings.get("enabledPlugins")
    for key, on in (enabled.items() if isinstance(enabled, dict) else []):
        if on is not True or key.split("@")[0] not in STACK_PLUGINS:
            continue
        plugin = key.split("@")[0]
        root = _plugin_root(plugins_dir, key)
        if root is None:
            continue
        for manifest in (root / ".mcp.json", root / ".claude-plugin" / "plugin.json"):
            found = _read_json(manifest).get("mcpServers")
            if isinstance(found, dict):
                text = json.dumps(found).replace("${CLAUDE_PLUGIN_ROOT}", root.as_posix())
                for name, server in json.loads(text).items():
                    servers.setdefault(f"plugin_{plugin}_{name}", server)
    return servers


def prepare_configs(user_settings: Path, user_config: Path, workdir: Path,
                    plugins_dir: Optional[Path] = None) -> dict[str, list[str]]:
    """Write the settings and MCP files for both configs; return their extra args.

    Both configs ignore the real user settings and MCP sources and load a copy
    instead, so the only difference between them is the stack itself. Project
    settings (.claude/settings.json in the task cwd) apply to both. The stack
    config also gets the MCP servers of the enabled stack plugins."""
    settings = _read_json(user_settings)
    servers = user_mcp_servers(_read_json(user_config))
    plugin_servers = stack_plugin_mcp_servers(settings, plugins_dir)
    variants = {
        "stack": (settings, {**plugin_servers, **servers}),
        "baseline": (strip_stack_settings(settings),
                     {k: v for k, v in servers.items() if k not in STACK_MCP_SERVERS}),
    }
    args = {}
    for name, (cfg, mcp) in variants.items():
        settings_file = workdir / f"{name}.settings.json"
        mcp_file = workdir / f"{name}.mcp.json"
        settings_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        mcp_file.write_text(json.dumps({"mcpServers": mcp}, indent=2), encoding="utf-8")
        args[name] = ["--setting-sources", "project,local", "--settings", str(settings_file),
                      "--strict-mcp-config", "--mcp-config", str(mcp_file)]
    return args

USAGE_KEYS = ("input_tokens", "output_tokens",
              "cache_read_input_tokens", "cache_creation_input_tokens")
RUN_TIMEOUT_S = 1800


@dataclass(frozen=True)
class Task:
    name: str
    prompt: str
    cwd: Optional[str] = None


@dataclass(frozen=True)
class RunResult:
    task: str
    config: str
    ok: bool
    cost_usd: float = 0.0
    turns: int = 0
    duration_ms: int = 0
    usage: dict = field(default_factory=dict)
    error: str = ""

    @property
    def total_tokens(self) -> int:
        return sum(self.usage.get(k, 0) for k in USAGE_KEYS)


Runner = Callable[[list[str], Optional[str]], tuple[int, str, str]]


def load_tasks(path: str) -> list[Task]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError("tasks file must be a non-empty JSON list")
    tasks = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict) or not item.get("name") or not item.get("prompt"):
            raise ValueError(f"task {i} needs 'name' and 'prompt'")
        cwd = item.get("cwd")
        if cwd is not None and not Path(cwd).is_dir():
            raise ValueError(f"task {item['name']!r}: cwd {cwd!r} is not a directory")
        tasks.append(Task(str(item["name"]), str(item["prompt"]), cwd))
    return tasks


def build_command(task: Task, config_args: list[str], model: Optional[str]) -> list[str]:
    cmd = ["claude", "-p", task.prompt, "--output-format", "json",
           "--no-session-persistence", *config_args]
    if model:
        cmd += ["--model", model]
    return cmd


def parse_result(task: str, config: str, code: int, stdout: str, stderr: str) -> RunResult:
    """Turn `claude -p --output-format json` output into a RunResult."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return RunResult(task, config, False, error=(stderr or stdout).strip()[:300] or f"exit {code}")
    if not isinstance(data, dict):
        return RunResult(task, config, False, error="unexpected JSON output")
    usage_raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    usage = {k: int(usage_raw.get(k) or 0) for k in USAGE_KEYS}
    failed = code != 0 or bool(data.get("is_error"))
    return RunResult(
        task, config, not failed,
        cost_usd=float(data.get("total_cost_usd") or 0.0),
        turns=int(data.get("num_turns") or 0),
        duration_ms=int(data.get("duration_ms") or 0),
        usage=usage,
        error=str(data.get("result", ""))[:300] if failed else "",
    )


def default_runner(cmd: list[str], cwd: Optional[str]) -> tuple[int, str, str]:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=RUN_TIMEOUT_S)
    return p.returncode, p.stdout, p.stderr


def run_all(tasks: list[Task], config_args: dict[str, list[str]], repeat: int,
            model: Optional[str], runner: Runner, log: Callable[[str], None]) -> list[RunResult]:
    """Run every task under every config; configs alternate so drift hits both."""
    results = []
    for rep in range(repeat):
        for task in tasks:
            for config in CONFIGS:
                log(f"[{rep + 1}/{repeat}] {task.name} / {config} ...")
                try:
                    code, out, err = runner(build_command(task, config_args[config], model), task.cwd)
                    result = parse_result(task.name, config, code, out, err)
                except (OSError, subprocess.TimeoutExpired) as e:
                    result = RunResult(task.name, config, False, error=f"{type(e).__name__}: {e}")
                if not result.ok:
                    log(f"    failed: {result.error}")
                results.append(result)
    return results


def summarize(results: list[RunResult]) -> dict:
    """Mean tokens / cost per task and config over successful runs, plus totals."""
    summary: dict = {"tasks": {}, "total": {}}
    for task in dict.fromkeys(r.task for r in results):
        row = {}
        for config in CONFIGS:
            ok = [r for r in results if r.task == task and r.config == config and r.ok]
            row[config] = {
                "runs": len(ok),
                "tokens": round(statistics.mean(r.total_tokens for r in ok)) if ok else None,
                "cost_usd": round(statistics.mean(r.cost_usd for r in ok), 4) if ok else None,
            }
        summary["tasks"][task] = row
    for config in CONFIGS:
        rows = [row[config] for row in summary["tasks"].values()]
        complete = all(r["runs"] for r in rows)
        summary["total"][config] = {
            "tokens": sum(r["tokens"] for r in rows) if complete else None,
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 4) if complete else None,
        }
    base, stack = summary["total"]["baseline"], summary["total"]["stack"]
    if base["tokens"] and stack["tokens"] is not None:
        summary["total"]["tokens_saved_pct"] = round(100 * (1 - stack["tokens"] / base["tokens"]), 1)
    if base["cost_usd"] and stack["cost_usd"] is not None:
        summary["total"]["cost_saved_pct"] = round(100 * (1 - stack["cost_usd"] / base["cost_usd"]), 1)
    return summary


def format_table(summary: dict) -> str:
    def cell(v, fmt):
        return "-" if v is None else format(v, fmt)
    lines = [f"{'task':<28} {'baseline tok':>13} {'stack tok':>11} {'baseline $':>11} {'stack $':>9}"]
    rows = list(summary["tasks"].items()) + [("TOTAL", summary["total"])]
    for name, row in rows:
        b, s = row["baseline"], row["stack"]
        lines.append(f"{name[:28]:<28} {cell(b['tokens'], ','):>13} {cell(s['tokens'], ','):>11} "
                     f"{cell(b['cost_usd'], '.4f'):>11} {cell(s['cost_usd'], '.4f'):>9}")
    total = summary["total"]
    if "tokens_saved_pct" in total:
        lines.append(f"\nstack vs baseline: {total['tokens_saved_pct']}% tokens, "
                     f"{total.get('cost_saved_pct', '-')}% cost saved")
    return "\n".join(lines)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Compare Claude Code token use with and without the stack.")
    p.add_argument("--tasks", required=True, help="JSON list of {name, prompt, cwd?}")
    p.add_argument("--repeat", type=int, default=1, help="runs per task and config (default 1)")
    p.add_argument("--model", default=None, help="model for both configs (default: claude's default)")
    p.add_argument("--out", default=None, help="write raw results + summary JSON here")
    p.add_argument("--user-settings", default=str(DEFAULT_USER_SETTINGS),
                   help="user settings.json to copy into both configs (default: ~/.claude/settings.json)")
    p.add_argument("--user-config", default=str(DEFAULT_USER_CONFIG),
                   help="file with the user's mcpServers (default: ~/.claude.json)")
    p.add_argument("--plugins-dir", default=str(DEFAULT_PLUGINS_DIR),
                   help="Claude Code plugins dir, for the stack plugins' MCP servers "
                        "(default: ~/.claude/plugins)")
    p.add_argument("--config-dir", default=None,
                   help="write the config copies here and keep them, so dry-run commands can "
                        "be pasted (they contain your settings: delete them afterwards)")
    p.add_argument("--run", action="store_true",
                   help="actually run claude (billed); without it, print the commands only")
    args = p.parse_args(argv)
    if args.repeat < 1:
        p.error("--repeat must be >= 1")
    return args


def main(argv: Optional[list[str]] = None, runner: Runner = default_runner) -> int:
    args = parse_args(argv)
    try:
        tasks = load_tasks(args.tasks)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    # The config copies hold the user's settings (env may contain secrets):
    # keep them in a private temp dir and delete them afterwards.
    with tempfile.TemporaryDirectory(prefix="bench-stack-") as tmp:
        workdir = Path(args.config_dir) if args.config_dir else Path(tmp)
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            config_args = prepare_configs(Path(args.user_settings), Path(args.user_config), workdir,
                                          Path(args.plugins_dir))
        except (OSError, ValueError, AttributeError) as e:
            print(f"error: cannot read user config: {e}", file=sys.stderr)
            return 1
        if not args.run:
            return _dry_run(tasks, config_args, args, workdir)
        results = run_all(tasks, config_args, args.repeat, args.model, runner,
                          lambda m: print(m, file=sys.stderr))
    summary = summarize(results)
    print(format_table(summary))
    if args.out:
        Path(args.out).write_text(json.dumps(
            {"summary": summary, "runs": [r.__dict__ | {"total_tokens": r.total_tokens} for r in results]},
            indent=2), encoding="utf-8")
    return 0 if all(r.ok for r in results) else 2


def _dry_run(tasks: list[Task], config_args: dict[str, list[str]], args: argparse.Namespace,
             workdir: Path) -> int:
    print(f"Dry run: {len(tasks) * len(CONFIGS) * args.repeat} billed `claude -p` runs "
          "would be made. Add --run to execute them.")
    print("Both configs load a copy of your user settings and MCP servers; the baseline "
          f"drops the {', '.join(STACK_PLUGINS)} plugins/hooks and the "
          f"{', '.join(STACK_MCP_SERVERS)} MCP servers.")
    print("The config files below are kept in --config-dir." if args.config_dir else
          "The temp config files below are deleted when this exits; pass --config-dir to keep them.")
    stack_mcp = _read_json(workdir / "stack.mcp.json").get("mcpServers", {})
    added = sorted(n for n in stack_mcp if n.startswith("plugin_"))
    if added:
        print(f"Plugin MCP servers added to the stack config: {', '.join(added)}. Before trusting "
              "--run numbers, check once with /mcp in a session started with the stack flags that "
              "their tools load exactly once.")
    print()
    for task in tasks:
        for config in CONFIGS:
            print(f"# {task.name} / {config}" + (f"  (cwd: {task.cwd})" if task.cwd else ""))
            print(subprocess.list2cmdline(build_command(task, config_args[config], args.model)))
    return 0

if __name__ == "__main__":
    sys.exit(main())
