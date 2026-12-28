"""Offline system check using the production gateway, MCP and OpenCode binary."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from core import model, opencode, server
from core.tools import Tools


def check(home):
    from evolution.optimize import optimize_anything
    from evolution.runner import run
    if not callable(optimize_anything):
        raise RuntimeError("GEPA недоступна")
    if run("def total(a, b): return a + b", "total", [17, 25], {})["value"] != 42:
        raise RuntimeError("Ошибка изолированного исполнения Python")
    # Check that sandbox-exec actually denies a connection to a listening local port.
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        work = Path(tmp)
        repository = work / "code"
        repository.mkdir()
        (repository / "test.py").write_text("def example():\n    return 42\n")
        state = work / "state"
        state.mkdir()
        tools = Tools(state, "analyst", repository, lambda *args, **kwargs: None)
        if "example" not in str(tools.call("repo_analyze", {"path": "test.py"})):
            raise RuntimeError("Ошибка статического анализа")
        config = json.loads((opencode.ROOT / "config/settings.example.json").read_text())
        observed = []

        def local_model(config, payload):
            data = json.loads(payload)
            available = [t["function"]["name"] for t in data.get("tools", [])]
            message = {"role": "assistant", "content": "Локальная проверка завершена."}
            if available:
                results = [m for m in data["messages"] if m["role"] == "tool"]
                if not results:
                    name, args = "skill", {"name": "schedule"}
                elif len(results) == 1:
                    if "schedule_list" not in str(results):
                        raise RuntimeError("OpenCode не загрузил навык schedule")
                    name, args = "work_schedule_list", {}
                else:
                    if "timezone" not in str(results[-1]):
                        raise RuntimeError("Нет ответа от планировщика")
                    observed.append("ok")
                    name = None
                if name:
                    if name not in available:
                        raise ValueError(f"Недоступен инструмент {name}")
                    message.update(content=None, tool_calls=[{
                        "id": f"call_{len(results)}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }])
            return {"model": "internal", "id": "chatcmpl-demo", "choices": [{
                "index": 0, "message": message,
                "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
            }]}

        print("Проверка с тестовой моделью и пустым расписанием…", flush=True)
        with patch.dict(os.environ, HARNESS_HOME=str(state)), patch.object(model, "corporate", local_model):
            with server.serve(config, tools, lambda *args, **kwargs: None) as (port, token):
                probe = subprocess.run(model.sandbox() + [
                    sys.executable, "-IB", "-c",
                    "import socket, sys, errno\n"
                    "code = socket.socket().connect_ex(('127.0.0.1', int(sys.argv[1])))\n"
                    "sys.exit(0 if code in (errno.EPERM, errno.EACCES) else 1)", str(port),
                ])
                if probe.returncode:
                    raise RuntimeError("Проверка сетевой изоляции не пройдена")
                result = opencode.run(state, "analyst", port, token, "Покажи расписание")
                if result or not observed:
                    raise RuntimeError("Ошибка проверки OpenCode и MCP")
        print("OK · OpenCode, Skill Seekers, GEPA (импорт), изолированный Python, Schedule и MCP")
        return 0
