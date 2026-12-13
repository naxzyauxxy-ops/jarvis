import sys
import textwrap

import pytest

from jarvis.tasks.claude_code import build_argv, describe_event, run


def test_build_argv_guardrails():
    argv = build_argv("claude", {"permission_mode": "acceptEdits", "max_budget_usd": 2.5, "allowed_tools": ["Read", "Bash(git *)"],
                                 "model": "opus"})
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--max-budget-usd") + 1] == "2.50"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Bash(git *)"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--model" in argv


def test_describe_events():
    lines, st = describe_event({"type": "system", "subtype": "init", "session_id": "abcdef123", "model": "m", "cwd": "/w"})
    assert st["session_id"] == "abcdef123" and "abcdef12" in lines[0]
    lines, _ = describe_event({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Looking at the code"}, {"type": "tool_use", "name": "Bash", "input": {"command": "pytest"}}]}})
    assert lines == ["💬 Looking at the code", "🔧 Bash pytest"]
    _, st = describe_event({"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "total_cost_usd": 0.42, "num_turns": 3})
    assert st["done"] and not st["is_error"] and st["cost"] == 0.42
    _, st = describe_event({"type": "result", "subtype": "error_max_budget_usd", "is_error": False})
    assert st["is_error"]


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shebang fake CLI")
async def test_run_with_fake_cli(tmp_path, monkeypatch):
    fake = tmp_path / "claude"
    fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent("""
        import json, os, sys
        prompt = sys.stdin.read()
        assert "-p" in sys.argv and "ANTHROPIC_API_KEY" not in os.environ
        print(json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "m", "cwd": os.getcwd()}))
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working on: " + prompt}]}}))
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "All tests pass.", "total_cost_usd": 0.1, "num_turns": 2}))
    """))
    fake.chmod(0o755)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-be-removed")
    lines = []
    res = await run("fix the bug", tmp_path, {"cli_path": str(fake), "timeout_min": 1}, "", lines.append)
    assert res["result"] == "All tests pass." and not res["is_error"] and res["exit_code"] == 0
    assert any("working on: fix the bug" in ln for ln in lines)


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shebang fake CLI")
async def test_task_manager_workspace_confinement(config, tmp_path):
    from jarvis.events import EventBus
    from jarvis.tasks.manager import TaskManager

    ws = tmp_path / "ws"
    ws.mkdir()
    config.set("claude_code.workspace", str(ws))
    tm = TaskManager(config, EventBus())
    assert tm.resolve_workspace(None) == ws.resolve()
    with pytest.raises(ValueError):
        tm.resolve_workspace("../")
    with pytest.raises(ValueError):
        tm.resolve_workspace(str(tmp_path))
